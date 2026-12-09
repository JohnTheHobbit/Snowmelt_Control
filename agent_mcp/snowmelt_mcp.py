#!/usr/bin/env python3
"""
Snowmelt Control - MCP server for AI agents (stdio transport, stdlib only)

Runs on the agent host (e.g. Paperclip) and wraps the Pi's REST API.
The token's role decides which tools exist: at startup the server calls
/api/v1/whoami and only registers tools the role may use, so an observer
agent never sees write tools.

Environment:
  SNOWMELT_API_URL   e.g. http://snowmelt.boydclan.org:8088   (required)
  SNOWMELT_TOKEN     bearer token from scripts/make_token.py  (required)
  SNOWMELT_CA_FILE   CA bundle if the API uses TLS with a private CA (optional)
  SNOWMELT_TIMEOUT   HTTP timeout seconds (default 10)

Run:  python snowmelt_mcp.py
"""

import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

SERVER_NAME = 'snowmelt-control'
SERVER_VERSION = '1.0.0'
SUPPORTED_PROTOCOLS = ['2025-06-18', '2025-03-26', '2024-11-05']
ROLES = ['observer', 'diagnostician', 'operator', 'maintainer']

INSTRUCTIONS = """\
Snowmelt & domestic hot water (DHW) controller on a Raspberry Pi.
Start with get_health: status ok/degraded/fault plus machine-readable reasons.
Temperatures are °F. Write tools accept dry_run=true: use it first to validate.
HTTP 423 means a human locked remote control at the touchscreen: do not retry,
report it. Manual relay overrides always expire (ttl_minutes) back to auto.
Escalate to a human for any 'fault' you cannot clear with your role's tools."""

DRY_RUN = {'type': 'boolean', 'description': 'Validate only; do not apply', 'default': False}


def _schema(props: Optional[Dict] = None, required: Optional[List[str]] = None) -> Dict:
    return {'type': 'object', 'properties': props or {}, 'required': required or [],
            'additionalProperties': False}


# name -> (min role, description, input schema, http method, path template, kind)
# kind: 'query' maps args to query string, 'body' to JSON body; path vars use {name}
TOOLS: List[Tuple[str, str, str, Dict, str, str, str]] = [
    ('get_health', 'observer',
     'Overall health: status ok|degraded|fault with reasons (codes like sensor_invalid, '
     'dhw_error, control_loop_stale, manual_override, mqtt_disconnected).',
     _schema(), 'GET', '/health', 'query'),
    ('get_state', 'observer', 'Full control state: enables, states, temperatures, setpoints, '
     'eco mode, shutdown timer, remote lock.', _schema(), 'GET', '/state', 'query'),
    ('get_sensors', 'observer', 'Current temperature readings with validity and errors.',
     _schema(), 'GET', '/sensors', 'query'),
    ('get_relays', 'observer', 'Relay (pump/valve) modes, physical states and any override expiry.',
     _schema(), 'GET', '/relays', 'query'),
    ('get_setpoints', 'observer', 'Setpoints, eco schedule and the hard limits for each.',
     _schema(), 'GET', '/setpoints', 'query'),
    ('get_metrics', 'observer', 'Runtime metrics: snowmelt session/30-day/year, DHW cycles.',
     _schema(), 'GET', '/metrics', 'query'),
    ('describe_api', 'observer', 'REST endpoint catalog available to this token.',
     _schema(), 'GET', '', 'query'),

    ('get_diagnostics', 'diagnostician',
     'Raw diagnostics: control loop timing/errors, per-sensor failure counters and last errors, '
     '1-Wire bus reset history, relay overrides, MQTT link, Pi host vitals.',
     _schema(), 'GET', '/diagnostics', 'query'),
    ('tail_logs', 'diagnostician', 'Tail the application log (secrets redacted).',
     _schema({'lines': {'type': 'integer', 'minimum': 1, 'maximum': 500, 'default': 100},
              'level': {'type': 'string', 'enum': ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']},
              'contains': {'type': 'string', 'description': 'Case-insensitive substring filter'}}),
     'GET', '/logs', 'query'),
    ('get_audit', 'diagnostician', 'Recent API write attempts by all agents (who, what, outcome).',
     _schema({'limit': {'type': 'integer', 'minimum': 1, 'maximum': 500, 'default': 50},
              'principal': {'type': 'string', 'description': 'Filter by token name'}}),
     'GET', '/audit', 'query'),
    ('reset_sensor_bus', 'diagnostician',
     'Reload the 1-Wire kernel modules to recover failed temperature sensors. '
     'Rate limited (5 min cooldown). Use when get_diagnostics shows all sensors failing.',
     _schema({'dry_run': DRY_RUN}), 'POST', '/sensors/bus-reset', 'body'),

    ('set_system_enabled', 'operator', 'Enable or disable the snowmelt, dhw or eco system.',
     _schema({'system': {'type': 'string', 'enum': ['snowmelt', 'dhw', 'eco']},
              'enabled': {'type': 'boolean'}, 'dry_run': DRY_RUN}, ['system', 'enabled']),
     'PUT', '/systems/{system}', 'body'),
    ('set_setpoint', 'operator',
     'Set high temperature and/or delta T for glycol, dhw or eco. Heating starts at '
     'high-delta and stops at high. Limits enforced server-side (see get_setpoints).',
     _schema({'group': {'type': 'string', 'enum': ['glycol', 'dhw', 'eco']},
              'high_temp': {'type': 'number'}, 'delta_t': {'type': 'number'},
              'dry_run': DRY_RUN}, ['group']),
     'PUT', '/setpoints/{group}', 'body'),
    ('set_eco_schedule', 'operator', 'Set eco (reduced DHW) schedule, 24h HH:MM.',
     _schema({'start': {'type': 'string', 'pattern': '^[0-2][0-9]:[0-5][0-9]$'},
              'end': {'type': 'string', 'pattern': '^[0-2][0-9]:[0-5][0-9]$'},
              'dry_run': DRY_RUN}),
     'PUT', '/eco-schedule', 'body'),
    ('start_shutdown_timer', 'operator', 'Turn snowmelt off automatically after a delay.',
     _schema({'hours': {'type': 'integer', 'minimum': 0, 'maximum': 24},
              'minutes': {'type': 'integer', 'minimum': 0, 'maximum': 59},
              'dry_run': DRY_RUN}, ['hours', 'minutes']),
     'POST', '/shutdown-timer', 'body'),
    ('cancel_shutdown_timer', 'operator', 'Cancel the snowmelt shutdown timer.',
     _schema({'dry_run': DRY_RUN}), 'DELETE', '/shutdown-timer', 'body'),

    ('override_relay', 'maintainer',
     'Force a pump/valve ON or OFF for ttl_minutes (then it reverts to auto), or set auto. '
     'Relays: glycol_pump, primary_pump, bypass_valve, dhw_pump. Bypasses control logic - '
     'use for diagnosis only.',
     _schema({'relay': {'type': 'string'},
              'mode': {'type': 'string', 'enum': ['auto', 'on', 'off']},
              'ttl_minutes': {'type': 'integer', 'minimum': 1, 'maximum': 30},
              'dry_run': DRY_RUN}, ['relay', 'mode']),
     'PUT', '/relays/{relay}/mode', 'body'),
    ('restart_service', 'maintainer',
     'Restart the snowmelt control service (not the Pi). The API is unavailable for ~10-20 s.',
     _schema({'dry_run': DRY_RUN}), 'POST', '/service/restart', 'body'),
]

WRITE_TOOLS = {t[0] for t in TOOLS if t[4] != 'GET'}
DESTRUCTIVE_TOOLS = {'override_relay', 'restart_service', 'set_system_enabled'}


class SnowmeltClient:
    def __init__(self, base_url: str, token: str, ca_file: Optional[str] = None,
                 timeout: float = 10.0):
        self.base = base_url.rstrip('/') + '/api/v1'
        self.token = token
        self.timeout = timeout
        self.ssl_ctx = ssl.create_default_context(cafile=ca_file) if ca_file else None

    def request(self, method: str, path: str, query: Optional[Dict] = None,
                body: Optional[Dict] = None) -> Tuple[int, Any]:
        url = self.base + path
        if query:
            url += '?' + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            'Authorization': f'Bearer {self.token}', 'Content-Type': 'application/json',
            'Accept': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.ssl_ctx) as r:
                return r.status, json.loads(r.read() or b'{}')
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read() or b'{}')
            except ValueError:
                payload = {'error': 'http_error', 'message': str(e)}
            finally:
                e.close()
            return e.code, payload
        except (urllib.error.URLError, OSError, ValueError) as e:
            return 0, {'error': 'unreachable', 'message': f'Cannot reach snowmelt API at {self.base}: {e}'}


class McpServer:
    def __init__(self, client: SnowmeltClient):
        self.client = client
        self.role: Optional[str] = None
        self.identity: Dict = {}
        self.identity_error: Optional[str] = None

    # Role discovery (retried until it succeeds, so a Pi that was offline at
    # agent start still gets full tools once reachable)
    def _ensure_role(self):
        if self.role:
            return
        status, body = self.client.request('GET', '/whoami')
        if status == 200 and body.get('role') in ROLES:
            self.role, self.identity, self.identity_error = body['role'], body, None
        else:
            self.identity_error = f"HTTP {status}: {body.get('message', body)}"

    def _allowed(self) -> List[Tuple]:
        self._ensure_role()
        if not self.role:
            return [t for t in TOOLS if t[1] == 'observer']
        rank = ROLES.index(self.role)
        return [t for t in TOOLS if ROLES.index(t[1]) <= rank]

    def tools_list(self) -> Dict:
        tools = []
        for name, role, desc, schema, method, _, _ in self._allowed():
            tools.append({
                'name': name,
                'description': f'{desc} [requires {role}]',
                'inputSchema': schema,
                'annotations': {
                    'readOnlyHint': method == 'GET',
                    'destructiveHint': name in DESTRUCTIVE_TOOLS,
                    'idempotentHint': method in ('GET', 'PUT', 'DELETE'),
                    'openWorldHint': False,
                },
            })
        if not self.role:
            tools.append({'name': 'connection_status',
                          'description': 'Why only read tools are listed: the API could not be '
                                         'reached or the token was rejected.',
                          'inputSchema': _schema(),
                          'annotations': {'readOnlyHint': True}})
        return {'tools': tools}

    def tools_call(self, name: str, args: Dict) -> Dict:
        if name == 'connection_status':
            self._ensure_role()
            return _text({'role': self.role, 'identity': self.identity, 'error': self.identity_error})
        spec = next((t for t in self._allowed() if t[0] == name), None)
        if spec is None:
            known = any(t[0] == name for t in TOOLS)
            msg = (f"Tool '{name}' requires a higher role than '{self.role}'" if known
                   else f"Unknown tool '{name}'")
            return _text({'error': 'not_permitted' if known else 'unknown_tool', 'message': msg}, True)
        _, _, _, schema, method, path, kind = spec
        args = dict(args or {})
        unknown = set(args) - set(schema['properties'])
        if unknown:
            return _text({'error': 'invalid', 'message': f'Unknown arguments: {sorted(unknown)}'}, True)
        missing = [k for k in schema['required'] if k not in args]
        if missing:
            return _text({'error': 'invalid', 'message': f'Missing arguments: {missing}'}, True)
        for var in [p[1:-1] for p in path.split('/') if p.startswith('{')]:
            path = path.replace('{' + var + '}', urllib.parse.quote(str(args.pop(var)), safe=''))
        if kind == 'query':
            status, body = self.client.request(method, path, query=args)
        else:
            dry = args.pop('dry_run', False)
            status, body = self.client.request(method, path, query={'dry_run': 'true'} if dry else None,
                                               body=args or None)
        result = {'http_status': status, **(body if isinstance(body, dict) else {'data': body})}
        return _text(result, is_error=not (200 <= status < 300))

    # JSON-RPC
    def handle(self, msg: Dict) -> Optional[Dict]:
        method, mid, params = msg.get('method'), msg.get('id'), msg.get('params') or {}
        if mid is None:  # notification
            return None
        try:
            if method == 'initialize':
                requested = params.get('protocolVersion')
                version = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
                self._ensure_role()
                instructions = INSTRUCTIONS + (f"\nYour role: {self.role}." if self.role else
                                               f"\nAPI not reachable yet: {self.identity_error}")
                result = {'protocolVersion': version,
                          'capabilities': {'tools': {'listChanged': False}},
                          'serverInfo': {'name': SERVER_NAME, 'version': SERVER_VERSION},
                          'instructions': instructions}
            elif method == 'ping':
                result = {}
            elif method == 'tools/list':
                result = self.tools_list()
            elif method == 'tools/call':
                result = self.tools_call(params.get('name'), params.get('arguments') or {})
            else:
                return {'jsonrpc': '2.0', 'id': mid,
                        'error': {'code': -32601, 'message': f'Method not found: {method}'}}
            return {'jsonrpc': '2.0', 'id': mid, 'result': result}
        except Exception as e:
            return {'jsonrpc': '2.0', 'id': mid, 'error': {'code': -32603, 'message': str(e)}}

    def serve_stdio(self):
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                _write({'jsonrpc': '2.0', 'id': None,
                        'error': {'code': -32700, 'message': 'Parse error'}})
                continue
            batch = msg if isinstance(msg, list) else [msg]
            responses = [r for r in (self.handle(m) for m in batch if isinstance(m, dict)) if r]
            if responses:
                _write(responses if isinstance(msg, list) else responses[0])


def _text(obj: Any, is_error: bool = False) -> Dict:
    return {'content': [{'type': 'text', 'text': json.dumps(obj, indent=2, default=str)}],
            'isError': is_error}


def _write(obj: Any):
    sys.stdout.write(json.dumps(obj) + '\n')
    sys.stdout.flush()


def main():
    url, token = os.environ.get('SNOWMELT_API_URL'), os.environ.get('SNOWMELT_TOKEN')
    if not url or not token:
        sys.stderr.write('SNOWMELT_API_URL and SNOWMELT_TOKEN must be set\n')
        sys.exit(2)
    client = SnowmeltClient(url, token, os.environ.get('SNOWMELT_CA_FILE'),
                            float(os.environ.get('SNOWMELT_TIMEOUT', '10')))
    McpServer(client).serve_stdio()


if __name__ == '__main__':
    main()
