"""
Snowmelt Control System - Agent REST API server

Standard-library HTTP server (no extra dependencies on the Pi) running in a
daemon thread inside the snowmelt process. All routes live under /api/v1 and
require a bearer token except /api/v1/ping. GET /api/v1 returns an endpoint
catalog filtered to the caller's role so agents can discover capabilities.

Write guardrails: role check -> touchscreen lockout (423) -> per-token rate
limit (429) -> validation (400) -> apply. dry_run=true validates without
applying. Every write attempt is recorded in the audit log.
"""

import json
import logging
import os
import re
import ssl
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime, timedelta
from enum import Enum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit, parse_qs

import limits
from relays import EquipmentMode
from version import __version__
from health import relay_dict

from .auth import ROLES, ROLE_DESCRIPTIONS, Principal, TokenStore
from .audit import AuditLog

logger = logging.getLogger(__name__)

PREFIX = '/api/v1'
MAX_BODY_BYTES = 64 * 1024
MAX_LOG_LINES = 500
AUDIT_REF_RE = re.compile(r'[A-Za-z0-9._:-]{1,40}')
LOG_TAIL_BYTES = 2 * 1024 * 1024
LOG_LEVELS = ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']
_LOG_LEVEL_RE = re.compile(r' - (DEBUG|INFO|WARNING|ERROR|CRITICAL) - ')
_REDACT_RE = re.compile(r'(?i)(password|passwd|token|secret|api_key)(["\']?\s*[=:]\s*)(\S+)')
SYSTEMS = ('snowmelt', 'dhw', 'eco')


class ApiError(Exception):
    def __init__(self, status: int, error: str, message: str, **extra):
        super().__init__(message)
        self.status, self.error, self.message, self.extra = status, error, message, extra

    def body(self) -> Dict:
        return {'error': self.error, 'message': self.message, **self.extra}


@dataclass
class Route:
    method: str
    pattern: str
    role: str
    handler: Callable
    write: bool
    summary: str
    body: Optional[Dict] = None  # example body for the catalog

    def __post_init__(self):
        regex = re.sub(r'\{(\w+)\}', r'(?P<\1>[A-Za-z0-9_-]+)', self.pattern)
        self.regex = re.compile(f'^{PREFIX}{regex}$')


@dataclass
class Ctx:
    principal: Principal
    params: Dict[str, str]
    query: Dict[str, str]
    body: Dict[str, Any]
    dry_run: bool

    @property
    def source(self) -> str:
        return f"agent:{self.principal.name}"


def jsonable(obj: Any) -> Any:
    """Convert dataclasses/enums/datetimes to JSON-friendly values"""
    if is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: jsonable(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, datetime):
        return obj.isoformat(timespec='seconds')
    if isinstance(obj, dict):
        return {k: jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [jsonable(v) for v in obj]
    return obj


def _is_true(value: Any) -> bool:
    return value is True or str(value).lower() in ('1', 'true', 'yes')


class ApiServer:
    def __init__(self, control, sensors, relays, health_monitor, tokens: TokenStore,
                 audit: AuditLog, api_config: Optional[Dict] = None,
                 log_file: Optional[str] = None):
        cfg = api_config or {}
        self.control = control
        self.sensors = sensors
        self.relays = relays
        self.health = health_monitor
        self.tokens = tokens
        self.audit = audit
        self.log_file = log_file
        self.bind = cfg.get('bind', '0.0.0.0')
        self.port = int(cfg.get('port', 8088))
        self.tls_cert = cfg.get('tls_cert')
        self.tls_key = cfg.get('tls_key')
        self.max_override_minutes = int(cfg.get('max_override_minutes', 30))
        self.write_rate_limit = int(cfg.get('write_rate_limit_per_minute', 20))
        self.service_name = cfg.get('service_name', 'snowmelt')
        self.allow_service_restart = bool(cfg.get('allow_service_restart', True))
        self._rate: Dict[str, deque] = {}
        self._rate_lock = threading.Lock()
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.routes: List[Route] = self._build_routes()

    # ------------------------------------------------------------------ routes
    def _build_routes(self) -> List[Route]:
        R = Route
        return [
            # observer
            R('GET', '', 'observer', self._catalog, False, 'Endpoint catalog for your role'),
            R('GET', '/whoami', 'observer', self._whoami, False, 'Your token name, role and granted roles'),
            R('GET', '/health', 'observer', self._get_health, False,
              'Overall status ok/degraded/fault with machine-readable reasons'),
            R('GET', '/state', 'observer', self._get_state, False, 'Full control state'),
            R('GET', '/sensors', 'observer', self._get_sensors, False, 'Current temperature readings'),
            R('GET', '/relays', 'observer', self._get_relays, False, 'Relay modes and physical states'),
            R('GET', '/setpoints', 'observer', self._get_setpoints, False,
              'Setpoints, eco schedule and allowed limits'),
            R('GET', '/limits', 'observer', self._get_limits, False, 'Hard setpoint limits'),
            R('GET', '/metrics', 'observer', self._get_metrics, False, 'Runtime metrics summary'),
            # diagnostician
            R('GET', '/diagnostics', 'diagnostician', self._get_diagnostics, False,
              'Raw diagnostics: control loop, per-sensor fault counters, 1-Wire bus, MQTT, host'),
            R('GET', '/logs', 'diagnostician', self._get_logs, False,
              f'Tail application log. Query: lines (<= {MAX_LOG_LINES}), level, contains'),
            R('GET', '/audit', 'diagnostician', self._get_audit, False,
              'Recent API write attempts. Query: limit, principal'),
            # operator (diagnostician is strictly read-only: every write starts here)
            R('POST', '/sensors/bus-reset', 'operator', self._post_bus_reset, True,
              'Queue a 1-Wire bus reset (kernel module reload). Rate limited.'),
            R('PUT', '/systems/{system}', 'operator', self._put_system, True,
              'Enable/disable snowmelt, dhw or eco', {'enabled': True}),
            R('PUT', '/setpoints/{group}', 'operator', self._put_setpoint, True,
              'Set glycol, dhw or eco setpoints (partial allowed, enforced limits)',
              {'high_temp': 130, 'delta_t': 10}),
            R('PUT', '/eco-schedule', 'operator', self._put_eco_schedule, True,
              'Set eco schedule (24h HH:MM)', {'start': '22:00', 'end': '05:00'}),
            R('POST', '/shutdown-timer', 'operator', self._post_shutdown_timer, True,
              'Start snowmelt shutdown delay timer', {'hours': 2, 'minutes': 0}),
            R('DELETE', '/shutdown-timer', 'operator', self._delete_shutdown_timer, True,
              'Cancel snowmelt shutdown delay timer'),
            # maintainer
            R('PUT', '/relays/{relay}/mode', 'maintainer', self._put_relay_mode, True,
              f'Set relay mode auto/on/off. on/off require ttl_minutes (1-{self.max_override_minutes}) '
              'and auto-revert to auto', {'mode': 'on', 'ttl_minutes': 10}),
            R('POST', '/service/restart', 'maintainer', self._post_service_restart, True,
              'Restart the snowmelt service (not the Pi)'),
        ]

    # ------------------------------------------------------------- dispatcher
    def handle(self, method: str, raw_path: str, headers, body: bytes) -> Tuple[int, Dict]:
        """Process one request; returns (status, json_body). Socket-free for testing."""
        url = urlsplit(raw_path)
        path = url.path.rstrip('/') or '/'
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}

        if path == f'{PREFIX}/ping' and method == 'GET':
            return 200, {'ok': True, 'service': 'snowmelt-control', 'version': __version__}

        principal = self.tokens.authenticate(headers.get('Authorization'))
        if principal is None:
            return 401, {'error': 'unauthorized',
                         'message': 'Missing or invalid bearer token'}

        route, params, path_matched = None, {}, False
        for r in self.routes:
            m = r.regex.match(path)
            if m:
                path_matched = True
                if r.method == method:
                    route, params = r, m.groupdict()
                    break
        if route is None:
            if path_matched:
                return 405, {'error': 'method_not_allowed', 'message': f'{method} not allowed on {path}'}
            return 404, {'error': 'not_found', 'message': f'No endpoint {path}. GET {PREFIX} for the catalog.'}

        payload: Dict[str, Any] = {}
        if body:
            try:
                payload = json.loads(body.decode('utf-8'))
            except (ValueError, UnicodeDecodeError):
                return 400, {'error': 'bad_json', 'message': 'Body must be a JSON object'}
            if not isinstance(payload, dict):
                return 400, {'error': 'bad_json', 'message': 'Body must be a JSON object'}
        dry_run = _is_true(query.get('dry_run')) or _is_true(payload.pop('dry_run', False))
        # Optional caller reference recorded with each write (e.g. the issue id behind it)
        ref = next((v for k, v in headers.items() if k.lower() == 'x-audit-ref'), None)
        if ref is not None and not AUDIT_REF_RE.fullmatch(ref):
            return 400, {'error': 'invalid', 'message':
                         'X-Audit-Ref must be 1-40 characters: letters, digits, . _ : -'}

        def audit(outcome, detail=None, before=None, after=None):
            if route.write:
                self.audit.record(principal.name, principal.role, method, path,
                                  payload or None, outcome if not (dry_run and outcome == 'applied')
                                  else 'dry_run', detail, before, after, ref)

        if not principal.has(route.role):
            audit('denied', f'requires {route.role}')
            return 403, {'error': 'forbidden', 'message': f'{route.role} role required',
                         'required_role': route.role, 'your_role': principal.role}

        if route.write and not dry_run:
            if self.control.remote_locked:
                audit('locked')
                return 423, {'error': 'locked',
                             'message': 'Remote agent control is locked at the touchscreen. '
                                        'Read-only and dry_run requests still work.'}
            retry = self._rate_limited(principal.name)
            if retry:
                audit('rate_limited')
                return 429, {'error': 'rate_limited', 'message': 'Too many write requests',
                             'retry_after': retry}

        ctx = Ctx(principal, params, query, payload, dry_run)
        try:
            result = route.handler(ctx)
        except ApiError as e:
            audit('rejected', e.message)
            return e.status, e.body()
        except (ValueError, TypeError, KeyError) as e:
            msg = str(e) if not isinstance(e, KeyError) else f'missing field {e}'
            audit('rejected', msg)
            return 400, {'error': 'invalid', 'message': msg}
        except Exception as e:
            logger.exception(f"API handler error {method} {path}")
            audit('error', str(e))
            return 500, {'error': 'internal', 'message': str(e)}

        if route.write:
            audit('applied', None, result.get('before'), result.get('after'))
            result.setdefault('dry_run', dry_run)
            result.setdefault('applied', not dry_run)
        return (202 if result.pop('_accepted', False) else 200), result

    def _rate_limited(self, name: str) -> int:
        now = time.time()
        with self._rate_lock:
            q = self._rate.setdefault(name, deque())
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= self.write_rate_limit:
                return int(60 - (now - q[0])) + 1
            q.append(now)
            return 0

    # ---------------------------------------------------------- read handlers
    def _catalog(self, ctx: Ctx) -> Dict:
        return {
            'service': 'snowmelt-control', 'version': __version__,
            'you': {'name': ctx.principal.name, 'role': ctx.principal.role},
            'roles': {r: ROLE_DESCRIPTIONS[r] for r in ROLES},
            'conventions': {
                'auth': 'Authorization: Bearer <token>',
                'dry_run': 'Add ?dry_run=true (or "dry_run": true in body) to validate a write '
                           'without applying it',
                'lockout': '423 = touchscreen has locked remote control',
                'units': 'Temperatures in °F; timestamps are epoch seconds unless ISO strings',
            },
            'endpoints': [
                {'method': r.method, 'path': PREFIX + r.pattern, 'role': r.role, 'write': r.write,
                 'summary': r.summary, **({'example_body': r.body} if r.body else {})}
                for r in self.routes if ctx.principal.has(r.role)
            ],
        }

    def _whoami(self, ctx: Ctx) -> Dict:
        return {'name': ctx.principal.name, 'role': ctx.principal.role,
                'granted_roles': ctx.principal.granted_roles,
                'remote_locked': self.control.remote_locked, 'version': __version__}

    def _get_health(self, ctx: Ctx) -> Dict:
        return self.health.health()

    def _get_state(self, ctx: Ctx) -> Dict:
        state = self.control.get_state()
        out = jsonable(state)
        for group in limits.SETPOINT_GROUPS:
            out[f'{group}_setpoints']['low_temp'] = getattr(state, f'{group}_setpoints').low_temp
        out['shutdown_timer_remaining_seconds'] = self.control.get_shutdown_timer_remaining()
        return out

    def _get_sensors(self, ctx: Ctx) -> Dict:
        diag = self.sensors.get_diagnostics()['sensors']
        out = {}
        for sid, reading in self.sensors.read_all().items():
            d = diag.get(sid, {})
            out[sid] = {
                'name': reading.name, 'address': reading.address, 'label': d.get('label'),
                'temperature_f': reading.temperature_f, 'temperature_c': reading.temperature_c,
                'valid': reading.valid, 'error': reading.error,
                'last_valid_time': d.get('last_valid_time'),
            }
        state = self.control.get_state()
        return {'sensors': out, 'hx_delta_t': state.hx_delta_t,
                'glycol_loop_delta_t': state.glycol_loop_delta_t}

    def _get_relays(self, ctx: Ctx) -> Dict:
        return {'relays': {rid: relay_dict(st) for rid, st in self.relays.get_all_states().items()}}

    def _setpoints_snapshot(self) -> Dict:
        s = self.control.get_state()
        out = {}
        for group in limits.SETPOINT_GROUPS:
            sp = getattr(s, f'{group}_setpoints')
            out[group] = {'high_temp': sp.high_temp, 'delta_t': sp.delta_t, 'low_temp': sp.low_temp}
        out['eco_schedule'] = {'start': s.eco_start, 'end': s.eco_end, 'enabled': s.eco_enabled,
                               'active': s.eco_active}
        return out

    def _get_setpoints(self, ctx: Ctx) -> Dict:
        return {**self._setpoints_snapshot(), 'limits': limits.as_dict()}

    def _get_limits(self, ctx: Ctx) -> Dict:
        return {'limits': limits.as_dict(), 'max_override_minutes': self.max_override_minutes}

    def _get_metrics(self, ctx: Ctx) -> Dict:
        return self.control.get_metrics_summary()

    def _get_diagnostics(self, ctx: Ctx) -> Dict:
        return self.health.diagnostics()

    def _get_audit(self, ctx: Ctx) -> Dict:
        return {'entries': self.audit.recent(int(ctx.query.get('limit', 50)),
                                             ctx.query.get('principal'))}

    def _get_logs(self, ctx: Ctx) -> Dict:
        lines = max(1, min(int(ctx.query.get('lines', 100)), MAX_LOG_LINES))
        level = ctx.query.get('level', 'DEBUG').upper()
        if level not in LOG_LEVELS:
            raise ValueError(f'level must be one of {LOG_LEVELS}')
        min_rank = LOG_LEVELS.index(level)
        contains = ctx.query.get('contains')
        if not self.log_file or not os.path.exists(self.log_file):
            raise ApiError(404, 'no_log_file', f'Log file not available: {self.log_file}')
        with open(self.log_file, 'rb') as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - LOG_TAIL_BYTES))
            text = f.read().decode('utf-8', errors='replace')
        candidates = text.splitlines()[1:] if size > LOG_TAIL_BYTES else text.splitlines()
        selected = []
        for line in reversed(candidates):
            m = _LOG_LEVEL_RE.search(line)
            if m and LOG_LEVELS.index(m.group(1)) < min_rank:
                continue
            if not m and min_rank > 0:
                continue  # continuation lines only shown when unfiltered
            if contains and contains.lower() not in line.lower():
                continue
            selected.append(_REDACT_RE.sub(r'\1\2***', line))
            if len(selected) >= lines:
                break
        return {'file': self.log_file, 'lines': list(reversed(selected))}

    # --------------------------------------------------------- write handlers
    def _post_bus_reset(self, ctx: Ctx) -> Dict:
        if ctx.dry_run:
            return {'would_apply': 'queue 1-Wire bus reset'}
        result = self.sensors.request_bus_reset()
        if not result['accepted']:
            raise ApiError(429, 'bus_reset_unavailable', f"Bus reset not queued: {result['reason']}",
                           retry_after=result['retry_after'])
        return {'_accepted': True, **result}

    def _put_system(self, ctx: Ctx) -> Dict:
        system = ctx.params['system']
        if system not in SYSTEMS:
            raise ApiError(404, 'not_found', f'Unknown system {system}; one of {list(SYSTEMS)}')
        enabled = ctx.body['enabled']
        if not isinstance(enabled, bool):
            raise ValueError('enabled must be true or false')
        before = getattr(self.control.get_state(), f'{system}_enabled')
        if ctx.dry_run:
            return {'before': {'enabled': before}, 'would_apply': {'enabled': enabled}}
        {'snowmelt': self.control.set_snowmelt_enabled, 'dhw': self.control.set_dhw_enabled,
         'eco': self.control.set_eco_enabled}[system](enabled)
        return {'before': {'enabled': before},
                'after': {'enabled': getattr(self.control.get_state(), f'{system}_enabled')}}

    def _put_setpoint(self, ctx: Ctx) -> Dict:
        group = ctx.params['group']
        if group not in limits.SETPOINT_GROUPS:
            raise ApiError(404, 'not_found', f'Unknown setpoint group {group}; '
                                             f'one of {list(limits.SETPOINT_GROUPS)}')
        if not ({'high_temp', 'delta_t'} & ctx.body.keys()):
            raise ValueError('Provide high_temp and/or delta_t')
        current = getattr(self.control.get_state(), f'{group}_setpoints')
        before = {'high_temp': current.high_temp, 'delta_t': current.delta_t}
        high = ctx.body.get('high_temp', current.high_temp)
        delta = ctx.body.get('delta_t', current.delta_t)
        if isinstance(high, bool) or isinstance(delta, bool):
            raise ValueError('Setpoints must be numbers')
        limits.validate_setpoint(group, high, delta)
        new = {'high_temp': float(high), 'delta_t': float(delta)}
        if ctx.dry_run:
            return {'before': before, 'would_apply': {**new, 'low_temp': new['high_temp'] - new['delta_t']}}
        {'glycol': self.control.set_glycol_setpoints, 'dhw': self.control.set_dhw_setpoints,
         'eco': self.control.set_eco_setpoints}[group](new['high_temp'], new['delta_t'])
        return {'before': before, 'after': self._setpoints_snapshot()[group]}

    def _put_eco_schedule(self, ctx: Ctx) -> Dict:
        state = self.control.get_state()
        before = {'start': state.eco_start, 'end': state.eco_end}
        start = limits.validate_hhmm(ctx.body.get('start', state.eco_start))
        end = limits.validate_hhmm(ctx.body.get('end', state.eco_end))
        if ctx.dry_run:
            return {'before': before, 'would_apply': {'start': start, 'end': end}}
        self.control.set_eco_schedule(start, end)
        return {'before': before, 'after': {'start': start, 'end': end}}

    def _post_shutdown_timer(self, ctx: Ctx) -> Dict:
        hours, minutes = ctx.body.get('hours', 0), ctx.body.get('minutes', 0)
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (hours, minutes)):
            raise ValueError('hours and minutes must be integers')
        total = hours * 60 + minutes
        if not (1 <= total <= 24 * 60) or hours < 0 or minutes < 0:
            raise ValueError('Timer must be between 1 minute and 24 hours')
        before = {'remaining_seconds': self.control.get_shutdown_timer_remaining()}
        if ctx.dry_run:
            return {'before': before, 'would_apply': {'minutes': total}}
        self.control.start_shutdown_timer(hours, minutes)
        return {'before': before,
                'after': {'remaining_seconds': self.control.get_shutdown_timer_remaining()}}

    def _delete_shutdown_timer(self, ctx: Ctx) -> Dict:
        before = {'remaining_seconds': self.control.get_shutdown_timer_remaining()}
        if ctx.dry_run:
            return {'before': before, 'would_apply': 'cancel timer'}
        self.control.cancel_shutdown_timer()
        return {'before': before, 'after': {'remaining_seconds': None}}

    def _put_relay_mode(self, ctx: Ctx) -> Dict:
        relay_id = ctx.params['relay']
        relay = self.relays.get_relay(relay_id)
        if relay is None:
            raise ApiError(404, 'not_found', f'Unknown relay {relay_id}; '
                                             f'one of {list(self.relays.relays)}')
        try:
            mode = EquipmentMode(str(ctx.body['mode']).lower())
        except ValueError:
            raise ValueError("mode must be 'auto', 'on' or 'off'")
        expires_at = None
        if mode != EquipmentMode.AUTO:
            ttl = ctx.body.get('ttl_minutes')
            if not isinstance(ttl, (int, float)) or isinstance(ttl, bool) \
                    or not (1 <= ttl <= self.max_override_minutes):
                raise ValueError(f'ttl_minutes (1-{self.max_override_minutes}) is required for '
                                 f'manual on/off overrides')
            expires_at = datetime.now() + timedelta(minutes=ttl)
        before = relay_dict(relay.get_state())
        if ctx.dry_run:
            return {'before': before, 'would_apply': {
                'mode': mode.value,
                'expires_at': expires_at.isoformat(timespec='seconds') if expires_at else None}}
        self.control.set_equipment_mode(relay_id, mode, expires_at=expires_at, source=ctx.source)
        return {'before': before, 'after': relay_dict(relay.get_state())}

    def _post_service_restart(self, ctx: Ctx) -> Dict:
        if not self.allow_service_restart:
            raise ApiError(403, 'disabled', 'Service restart is disabled in config (api.allow_service_restart)')
        cmd = ['sudo', 'systemctl', 'restart', self.service_name]
        if ctx.dry_run:
            return {'would_apply': ' '.join(cmd)}

        def _restart():
            time.sleep(1.0)  # let the HTTP response go out first
            logger.warning(f"Service restart requested by {ctx.source}")
            try:
                subprocess.run(cmd, check=True, timeout=30)
            except Exception as e:
                logger.error(f"Service restart failed: {e}")

        threading.Thread(target=_restart, daemon=True).start()
        return {'_accepted': True, 'message': f'Restarting {self.service_name} in ~1s'}

    # ---------------------------------------------------------------- server
    def start(self):
        app = self

        class Handler(BaseHTTPRequestHandler):
            server_version = f'SnowmeltAPI/{__version__}'
            sys_version = ''

            def _dispatch(self, method: str):
                try:
                    length = int(self.headers.get('Content-Length') or 0)
                except ValueError:
                    length = -1
                if length < 0 or length > MAX_BODY_BYTES:
                    status, payload = 413, {'error': 'too_large', 'message': 'Body too large'}
                else:
                    body = self.rfile.read(length) if length else b''
                    status, payload = app.handle(method, self.path, self.headers, body)
                data = json.dumps(payload, default=str).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'no-store')
                if status == 401:
                    self.send_header('WWW-Authenticate', 'Bearer')
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._dispatch('GET')

            def do_POST(self):
                self._dispatch('POST')

            def do_PUT(self):
                self._dispatch('PUT')

            def do_DELETE(self):
                self._dispatch('DELETE')

            def log_message(self, fmt, *args):
                logger.debug(f"API {self.client_address[0]} {fmt % args}")

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._httpd = Server((self.bind, self.port), Handler)
        scheme = 'http'
        if self.tls_cert and self.tls_key:
            ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            ctx.load_cert_chain(self.tls_cert, self.tls_key)
            self._httpd.socket = ctx.wrap_socket(self._httpd.socket, server_side=True)
            scheme = 'https'
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True,
                                        name='snowmelt-api')
        self._thread.start()
        logger.info(f"Agent API listening on {scheme}://{self.bind}:{self.port}{PREFIX}")

    @property
    def bound_port(self) -> int:
        return self._httpd.server_address[1] if self._httpd else self.port

    def stop(self):
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            logger.info("Agent API stopped")
