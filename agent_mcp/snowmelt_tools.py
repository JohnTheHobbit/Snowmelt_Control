"""
Snowmelt Control - MCP tool core (stdlib only, no MCP SDK needed)

Tool table, REST client and role-based routing. snowmelt_mcp.py exposes this
through the official MCP SDK; keeping the logic here means it can be tested
anywhere, with or without the SDK installed.
"""

import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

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


class ToolSpec(NamedTuple):
    name: str
    role: str           # minimum role
    description: str
    schema: Dict        # JSON Schema for arguments
    method: str         # HTTP method
    path: str           # path template under /api/v1; {var} taken from arguments
    kind: str           # 'query': args -> query string; 'body': args -> JSON body

    @property
    def read_only(self) -> bool:
        return self.method == 'GET'

    @property
    def destructive(self) -> bool:
        return self.name in DESTRUCTIVE_TOOLS

    @property
    def idempotent(self) -> bool:
        return self.method in ('GET', 'PUT', 'DELETE')


TOOLS: List[ToolSpec] = [
    ToolSpec('get_health', 'observer',
             'Overall health: status ok|degraded|fault with reasons (codes like sensor_invalid, '
             'dhw_error, control_loop_stale, manual_override, mqtt_disconnected).',
             _schema(), 'GET', '/health', 'query'),
    ToolSpec('get_state', 'observer', 'Full control state: enables, states, temperatures, '
             'setpoints, eco mode, shutdown timer, remote lock.', _schema(), 'GET', '/state', 'query'),
    ToolSpec('get_sensors', 'observer', 'Current temperature readings with validity and errors.',
             _schema(), 'GET', '/sensors', 'query'),
    ToolSpec('get_relays', 'observer',
             'Relay (pump/valve) modes, physical states and any override expiry.',
             _schema(), 'GET', '/relays', 'query'),
    ToolSpec('get_setpoints', 'observer', 'Setpoints, eco schedule and the hard limits for each.',
             _schema(), 'GET', '/setpoints', 'query'),
    ToolSpec('get_metrics', 'observer', 'Runtime metrics: snowmelt session/30-day/year, DHW cycles.',
             _schema(), 'GET', '/metrics', 'query'),
    ToolSpec('describe_api', 'observer', 'REST endpoint catalog available to this token.',
             _schema(), 'GET', '', 'query'),

    ToolSpec('get_diagnostics', 'diagnostician',
             'Raw diagnostics: control loop timing/errors, per-sensor failure counters and last '
             'errors, 1-Wire bus reset history, relay overrides, MQTT link, Pi host vitals.',
             _schema(), 'GET', '/diagnostics', 'query'),
    ToolSpec('tail_logs', 'diagnostician', 'Tail the application log (secrets redacted).',
             _schema({'lines': {'type': 'integer', 'minimum': 1, 'maximum': 500, 'default': 100},
                      'level': {'type': 'string',
                                'enum': ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']},
                      'contains': {'type': 'string',
                                   'description': 'Case-insensitive substring filter'}}),
             'GET', '/logs', 'query'),
    ToolSpec('get_audit', 'diagnostician',
             'Recent API write attempts by all agents (who, what, outcome).',
             _schema({'limit': {'type': 'integer', 'minimum': 1, 'maximum': 500, 'default': 50},
                      'principal': {'type': 'string', 'description': 'Filter by token name'}}),
             'GET', '/audit', 'query'),
    ToolSpec('reset_sensor_bus', 'diagnostician',
             'Reload the 1-Wire kernel modules to recover failed temperature sensors. '
             'Rate limited (5 min cooldown). Use when get_diagnostics shows all sensors failing.',
             _schema({'dry_run': DRY_RUN}), 'POST', '/sensors/bus-reset', 'body'),

    ToolSpec('set_system_enabled', 'operator', 'Enable or disable the snowmelt, dhw or eco system.',
             _schema({'system': {'type': 'string', 'enum': ['snowmelt', 'dhw', 'eco']},
                      'enabled': {'type': 'boolean'}, 'dry_run': DRY_RUN}, ['system', 'enabled']),
             'PUT', '/systems/{system}', 'body'),
    ToolSpec('set_setpoint', 'operator',
             'Set high temperature and/or delta T for glycol, dhw or eco. Heating starts at '
             'high-delta and stops at high. Limits enforced server-side (see get_setpoints).',
             _schema({'group': {'type': 'string', 'enum': ['glycol', 'dhw', 'eco']},
                      'high_temp': {'type': 'number'}, 'delta_t': {'type': 'number'},
                      'dry_run': DRY_RUN}, ['group']),
             'PUT', '/setpoints/{group}', 'body'),
    ToolSpec('set_eco_schedule', 'operator', 'Set eco (reduced DHW) schedule, 24h HH:MM.',
             _schema({'start': {'type': 'string', 'pattern': '^[0-2][0-9]:[0-5][0-9]$'},
                      'end': {'type': 'string', 'pattern': '^[0-2][0-9]:[0-5][0-9]$'},
                      'dry_run': DRY_RUN}),
             'PUT', '/eco-schedule', 'body'),
    ToolSpec('start_shutdown_timer', 'operator', 'Turn snowmelt off automatically after a delay.',
             _schema({'hours': {'type': 'integer', 'minimum': 0, 'maximum': 24},
                      'minutes': {'type': 'integer', 'minimum': 0, 'maximum': 59},
                      'dry_run': DRY_RUN}, ['hours', 'minutes']),
             'POST', '/shutdown-timer', 'body'),
    ToolSpec('cancel_shutdown_timer', 'operator', 'Cancel the snowmelt shutdown timer.',
             _schema({'dry_run': DRY_RUN}), 'DELETE', '/shutdown-timer', 'body'),

    ToolSpec('override_relay', 'maintainer',
             'Force a pump/valve ON or OFF for ttl_minutes (then it reverts to auto), or set auto. '
             'Relays: glycol_pump, primary_pump, bypass_valve, dhw_pump. Bypasses control logic - '
             'use for diagnosis only.',
             _schema({'relay': {'type': 'string'},
                      'mode': {'type': 'string', 'enum': ['auto', 'on', 'off']},
                      'ttl_minutes': {'type': 'integer', 'minimum': 1, 'maximum': 30},
                      'dry_run': DRY_RUN}, ['relay', 'mode']),
             'PUT', '/relays/{relay}/mode', 'body'),
    ToolSpec('restart_service', 'maintainer',
             'Restart the snowmelt control service (not the Pi). The API is unavailable for '
             '~10-20 s.',
             _schema({'dry_run': DRY_RUN}), 'POST', '/service/restart', 'body'),
]

DESTRUCTIVE_TOOLS = {'override_relay', 'restart_service', 'set_system_enabled'}

# Listed only while the role is unknown (API unreachable or token rejected)
CONNECTION_STATUS = ToolSpec(
    'connection_status', 'observer',
    'Why only read tools are listed: the API could not be reached or the token was rejected.',
    _schema(), 'GET', '', 'local')


class SnowmeltClient:
    """Blocking REST client for the Pi API. Never raises on HTTP/network errors."""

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
            return 0, {'error': 'unreachable',
                       'message': f'Cannot reach snowmelt API at {self.base}: {e}'}


class ToolRouter:
    """Role discovery, role-filtered tool list and tool -> REST call mapping."""

    def __init__(self, client: SnowmeltClient):
        self.client = client
        self.role: Optional[str] = None
        self.identity: Dict = {}
        self.identity_error: Optional[str] = None

    # Retried on every list/call until it succeeds, so a Pi that was offline
    # at agent start still gets full tools once reachable.
    def ensure_role(self) -> Optional[str]:
        if not self.role:
            status, body = self.client.request('GET', '/whoami')
            if status == 200 and isinstance(body, dict) and body.get('role') in ROLES:
                self.role, self.identity, self.identity_error = body['role'], body, None
            else:
                msg = body.get('message', body) if isinstance(body, dict) else body
                self.identity_error = f'HTTP {status}: {msg}'
        return self.role

    def instructions(self) -> str:
        self.ensure_role()
        return INSTRUCTIONS + (f'\nYour role: {self.role}.' if self.role else
                               f'\nAPI not reachable yet: {self.identity_error}')

    def allowed(self) -> List[ToolSpec]:
        if not self.ensure_role():
            return [t for t in TOOLS if t.role == 'observer'] + [CONNECTION_STATUS]
        rank = ROLES.index(self.role)
        return [t for t in TOOLS if ROLES.index(t.role) <= rank]

    def call(self, name: str, args: Optional[Dict]) -> Tuple[Dict, bool]:
        """Run a tool. Returns (result payload, is_error)."""
        spec = next((t for t in self.allowed() if t.name == name), None)
        if name == CONNECTION_STATUS.name:
            return {'role': self.role, 'identity': self.identity,
                    'error': self.identity_error}, False
        if spec is None:
            if not any(t.name == name for t in TOOLS):
                return {'error': 'unknown_tool', 'message': f"Unknown tool '{name}'"}, True
            msg = (f"Tool '{name}' requires a higher role than '{self.role}'" if self.role else
                   f"Role unknown ({self.identity_error}); call connection_status")
            return {'error': 'not_permitted', 'message': msg}, True

        args = dict(args or {})
        unknown = set(args) - set(spec.schema['properties'])
        if unknown:
            return {'error': 'invalid', 'message': f'Unknown arguments: {sorted(unknown)}'}, True
        missing = [k for k in spec.schema['required'] if k not in args]
        if missing:
            return {'error': 'invalid', 'message': f'Missing arguments: {missing}'}, True

        path = spec.path
        for var in [p[1:-1] for p in path.split('/') if p.startswith('{')]:
            path = path.replace('{' + var + '}', urllib.parse.quote(str(args.pop(var)), safe=''))
        if spec.kind == 'query':
            status, body = self.client.request(spec.method, path, query=args)
        else:
            dry = args.pop('dry_run', False)
            status, body = self.client.request(spec.method, path,
                                               query={'dry_run': 'true'} if dry else None,
                                               body=args or None)
        result = {'http_status': status, **(body if isinstance(body, dict) else {'data': body})}
        return result, not (200 <= status < 300)


def to_json(obj: Any) -> str:
    return json.dumps(obj, indent=2, default=str)
