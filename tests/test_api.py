"""Phase 2 tests: agent API roles, guardrails, overrides, health."""

import json
import os
import tempfile
import time
import unittest
import urllib.request
import urllib.error
from datetime import datetime, timedelta

from _stubs import age_readings, make_control
from api import ApiServer, AuditLog, TokenStore
from api.auth import hash_token
import health as health_mod
from health import HealthMonitor
from relays import EquipmentMode

TOKENS = {role: f'tok-{role}' for role in ('observer', 'diagnostician', 'operator', 'maintainer')}

# (method, path, body, minimum role)
MATRIX = [
    ('GET', '/api/v1', None, 'observer'),
    ('GET', '/api/v1/whoami', None, 'observer'),
    ('GET', '/api/v1/health', None, 'observer'),
    ('GET', '/api/v1/state', None, 'observer'),
    ('GET', '/api/v1/sensors', None, 'observer'),
    ('GET', '/api/v1/relays', None, 'observer'),
    ('GET', '/api/v1/setpoints', None, 'observer'),
    ('GET', '/api/v1/limits', None, 'observer'),
    ('GET', '/api/v1/metrics', None, 'observer'),
    ('GET', '/api/v1/diagnostics', None, 'diagnostician'),
    ('GET', '/api/v1/logs?lines=5', None, 'diagnostician'),
    ('GET', '/api/v1/audit', None, 'diagnostician'),
    ('POST', '/api/v1/sensors/bus-reset?dry_run=true', None, 'operator'),
    ('PUT', '/api/v1/systems/snowmelt', {'enabled': True, 'dry_run': True}, 'operator'),
    ('PUT', '/api/v1/setpoints/dhw', {'high_temp': 130, 'dry_run': True}, 'operator'),
    ('PUT', '/api/v1/eco-schedule', {'start': '22:00', 'dry_run': True}, 'operator'),
    ('POST', '/api/v1/shutdown-timer', {'hours': 1, 'minutes': 0, 'dry_run': True}, 'operator'),
    ('DELETE', '/api/v1/shutdown-timer?dry_run=1', None, 'operator'),
    ('PUT', '/api/v1/relays/dhw_pump/mode', {'mode': 'on', 'ttl_minutes': 5, 'dry_run': True}, 'maintainer'),
    ('POST', '/api/v1/service/restart?dry_run=true', None, 'maintainer'),
]
ORDER = ['observer', 'diagnostician', 'operator', 'maintainer']


class ApiTestBase(unittest.TestCase):
    def setUp(self):
        # Host vitals depend on the dev machine (disk, CPU temp) - neutralize
        orig_host = health_mod.host_info
        health_mod.host_info = lambda: {k: None for k in orig_host()}
        self.addCleanup(setattr, health_mod, 'host_info', orig_host)
        self.tmp = tempfile.mkdtemp(prefix='snowmelt_api_')
        self.ctl = make_control(self.tmp)
        self.ctl.update()
        self.log_file = os.path.join(self.tmp, 'control.log')
        with open(self.log_file, 'w') as f:
            f.write("2026-12-09 10:00:00 - sensors - INFO - Sensor read ok\n"
                    "2026-12-09 10:00:01 - sensors - WARNING - DHW Tank: CRC check failed\n"
                    "2026-12-09 10:00:02 - mqtt - ERROR - auth failed password=hunter2\n")
        tokens = TokenStore([{'name': f'agent-{r}', 'role': r, 'sha256': hash_token(t)}
                             for r, t in TOKENS.items()])
        self.health = HealthMonitor(self.ctl, self.ctl.sensors, self.ctl.relays, None, 5,
                                    mqtt_expected=False)
        self.audit = AuditLog(os.path.join(self.tmp, 'audit.db'))
        self.api = ApiServer(self.ctl, self.ctl.sensors, self.ctl.relays, self.health, tokens,
                             self.audit, {'max_override_minutes': 30,
                                          'write_rate_limit_per_minute': 50},
                             log_file=self.log_file)

    def call(self, method, path, body=None, role='maintainer', token=None):
        headers = {}
        tok = token if token is not None else TOKENS.get(role)
        if tok:
            headers['Authorization'] = f'Bearer {tok}'
        raw = json.dumps(body).encode() if body is not None else b''
        return self.api.handle(method, path, headers, raw)


class RoleMatrixTests(ApiTestBase):
    def test_matrix(self):
        for method, path, body, min_role in MATRIX:
            for role in ORDER:
                status, resp = self.call(method, path, dict(body) if body else None, role)
                allowed = ORDER.index(role) >= ORDER.index(min_role)
                with self.subTest(method=method, path=path, role=role):
                    if allowed:
                        self.assertIn(status, (200, 202), resp)
                    else:
                        self.assertEqual(status, 403, resp)
                        self.assertEqual(resp['required_role'], min_role)

    def test_unauthenticated(self):
        self.assertEqual(self.call('GET', '/api/v1/health', token='')[0], 401)
        self.assertEqual(self.call('GET', '/api/v1/health', token='wrong')[0], 401)
        self.assertEqual(self.call('GET', '/api/v1/ping', token='')[0], 200)

    def test_catalog_filtered_by_role(self):
        _, obs = self.call('GET', '/api/v1', role='observer')
        _, mnt = self.call('GET', '/api/v1', role='maintainer')
        self.assertTrue(all(e['role'] == 'observer' for e in obs['endpoints']))
        self.assertGreater(len(mnt['endpoints']), len(obs['endpoints']))

    def test_not_found_and_method(self):
        self.assertEqual(self.call('GET', '/api/v1/nope')[0], 404)
        self.assertEqual(self.call('DELETE', '/api/v1/health')[0], 405)


class WriteGuardrailTests(ApiTestBase):
    def test_setpoint_apply_and_audit(self):
        status, resp = self.call('PUT', '/api/v1/setpoints/dhw', {'high_temp': 140}, 'operator')
        self.assertEqual(status, 200, resp)
        self.assertEqual(self.ctl.get_state().dhw_setpoints.high_temp, 140.0)
        entry = self.audit.recent(1)[0]
        self.assertEqual((entry['outcome'], entry['principal']), ('applied', 'agent-operator'))
        self.assertEqual(entry['after']['high_temp'], 140.0)

    def test_out_of_range_rejected(self):
        before = self.ctl.get_state().dhw_setpoints
        status, resp = self.call('PUT', '/api/v1/setpoints/dhw', {'high_temp': 200}, 'operator')
        self.assertEqual(status, 400)
        self.assertEqual(self.ctl.get_state().dhw_setpoints, before)
        self.assertEqual(self.audit.recent(1)[0]['outcome'], 'rejected')

    def test_dry_run_does_not_mutate(self):
        before = self.ctl.get_state().glycol_setpoints
        status, resp = self.call('PUT', '/api/v1/setpoints/glycol?dry_run=true',
                                 {'high_temp': 85}, 'operator')
        self.assertEqual(status, 200)
        self.assertTrue(resp['dry_run'])
        self.assertFalse(resp['applied'])
        self.assertEqual(self.ctl.get_state().glycol_setpoints, before)
        self.assertEqual(self.audit.recent(1)[0]['outcome'], 'dry_run')

    def test_lockout(self):
        self.ctl.set_remote_locked(True)
        status, resp = self.call('PUT', '/api/v1/systems/snowmelt', {'enabled': True}, 'maintainer')
        self.assertEqual(status, 423)
        self.assertFalse(self.ctl.get_state().snowmelt_enabled)
        # reads and dry runs still work
        self.assertEqual(self.call('GET', '/api/v1/health', role='observer')[0], 200)
        self.assertEqual(self.call('PUT', '/api/v1/systems/snowmelt?dry_run=1',
                                   {'enabled': True})[0], 200)
        self.assertEqual(self.audit.recent(2)[1]['outcome'], 'locked')

    def test_denied_write_is_audited(self):
        self.call('PUT', '/api/v1/systems/dhw', {'enabled': False}, 'observer')
        self.assertEqual(self.audit.recent(1)[0]['outcome'], 'denied')

    def test_rate_limit(self):
        self.api.write_rate_limit = 2
        for _ in range(2):
            self.assertEqual(self.call('PUT', '/api/v1/systems/eco', {'enabled': True})[0], 200)
        status, resp = self.call('PUT', '/api/v1/systems/eco', {'enabled': True})
        self.assertEqual(status, 429)
        self.assertGreater(resp['retry_after'], 0)

    def test_validation_errors(self):
        self.assertEqual(self.call('PUT', '/api/v1/systems/snowmelt', {'enabled': 'yes'})[0], 400)
        self.assertEqual(self.call('PUT', '/api/v1/systems/nope', {'enabled': True})[0], 404)
        self.assertEqual(self.call('PUT', '/api/v1/setpoints/dhw', {})[0], 400)
        self.assertEqual(self.call('PUT', '/api/v1/eco-schedule', {'start': '25:00'})[0], 400)
        self.assertEqual(self.call('POST', '/api/v1/shutdown-timer', {'hours': 0, 'minutes': 0})[0], 400)
        self.assertEqual(self.api.handle('PUT', '/api/v1/systems/eco',
                                         {'Authorization': 'Bearer tok-maintainer'}, b'[1]')[0], 400)


class RelayOverrideTests(ApiTestBase):
    def test_on_requires_ttl(self):
        self.assertEqual(self.call('PUT', '/api/v1/relays/dhw_pump/mode', {'mode': 'on'})[0], 400)
        self.assertEqual(self.call('PUT', '/api/v1/relays/dhw_pump/mode',
                                   {'mode': 'on', 'ttl_minutes': 999})[0], 400)
        self.assertEqual(self.call('PUT', '/api/v1/relays/bogus/mode', {'mode': 'auto'})[0], 404)

    def test_override_applies_and_expires(self):
        status, resp = self.call('PUT', '/api/v1/relays/dhw_pump/mode', {'mode': 'on', 'ttl_minutes': 5})
        self.assertEqual(status, 200, resp)
        relay = self.ctl.relays.get_relay('dhw_pump')
        st = relay.get_state()
        self.assertEqual(st.mode, EquipmentMode.ON)
        self.assertTrue(st.is_energized)
        self.assertEqual(st.mode_source, 'agent:agent-maintainer')
        self.assertEqual(self.health.health()['status'], 'degraded')  # manual override flagged

        # Simulate expiry and let the control loop revert it
        relay._override_expires_at = datetime.now() - timedelta(seconds=1)
        self.ctl.update()
        st = relay.get_state()
        self.assertEqual(st.mode, EquipmentMode.AUTO)
        self.assertEqual(st.mode_source, 'override-expired')
        self.assertEqual(self.ctl.get_diagnostics()['expired_overrides'][-1]['relay'], 'dhw_pump')

    def test_local_override_has_no_expiry(self):
        self.ctl.set_equipment_mode('glycol_pump', EquipmentMode.ON)
        self.ctl.update()
        self.assertIsNone(self.ctl.relays.get_relay('glycol_pump').get_state().override_expires_at)
        self.assertEqual(self.ctl.relays.get_relay('glycol_pump').get_state().mode, EquipmentMode.ON)


class HealthAndDiagTests(ApiTestBase):
    def test_ok_then_sensor_fault(self):
        self.assertEqual(self.health.health()['status'], 'ok', self.health.health()['reasons'])
        self.ctl.set_dhw_enabled(True)
        self.ctl.sensors.set_mock_temperature('dhw_tank', None)
        age_readings(self.ctl, 60)  # past the hold time for the last good reading
        self.ctl.update()
        h = self.health.health()
        self.assertEqual(h['status'], 'fault')
        codes = {r['code'] for r in h['reasons']}
        self.assertIn('dhw_error', codes)
        self.assertIn('sensor_invalid', codes)

    def test_stale_loop_is_fault(self):
        self.ctl._last_update_epoch = time.time() - 600
        self.assertIn('control_loop_stale', {r['code'] for r in self.health.health()['reasons']})

    def test_logs_filter_and_redact(self):
        status, resp = self.call('GET', '/api/v1/logs?level=warning', role='diagnostician')
        self.assertEqual(status, 200)
        self.assertEqual(len(resp['lines']), 2)
        self.assertNotIn('hunter2', ' '.join(resp['lines']))
        status, resp = self.call('GET', '/api/v1/logs?contains=crc', role='diagnostician')
        self.assertEqual(len(resp['lines']), 1)

    def test_bus_reset_queues(self):
        status, resp = self.call('POST', '/api/v1/sensors/bus-reset', role='operator')
        self.assertEqual(status, 202, resp)

    def test_state_serializes(self):
        status, resp = self.call('GET', '/api/v1/state', role='observer')
        self.assertEqual(status, 200)
        json.dumps(resp)
        self.assertIn('low_temp', resp['dhw_setpoints'])


class AuditRefTests(ApiTestBase):
    def call_ref(self, ref, body=None):
        headers = {'Authorization': f"Bearer {TOKENS['operator']}", 'X-Audit-Ref': ref}
        return self.api.handle('PUT', '/api/v1/setpoints/dhw', headers,
                               json.dumps(body or {'high_temp': 130}).encode())

    def test_ref_recorded(self):
        status, _ = self.call_ref('BOYA-42')
        self.assertEqual(status, 200)
        self.assertEqual(self.audit.recent(1)[0]['ref'], 'BOYA-42')

    def test_bad_ref_rejected_before_change(self):
        before = self.ctl.state.dhw_setpoints.high_temp
        status, resp = self.call_ref('BOYA 42; drop', {'high_temp': 125})
        self.assertEqual(status, 400)
        self.assertEqual(self.ctl.state.dhw_setpoints.high_temp, before)

    def test_old_database_gets_ref_column(self):
        import sqlite3
        path = os.path.join(self.tmp, 'old_audit.db')
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,"
                     " principal TEXT NOT NULL, role TEXT NOT NULL, method TEXT NOT NULL,"
                     " path TEXT NOT NULL, payload TEXT, outcome TEXT NOT NULL, detail TEXT,"
                     " before TEXT, after TEXT)")
        conn.execute("INSERT INTO audit_log (ts, principal, role, method, path, outcome)"
                     " VALUES (?, 'old', 'operator', 'PUT', '/x', 'applied')", (time.time(),))
        conn.commit()
        conn.close()
        log = AuditLog(path)
        log.record('new', 'operator', 'PUT', '/y', None, 'applied', ref='BOYA-1')
        rows = log.recent(5)
        self.assertEqual([r['ref'] for r in rows], ['BOYA-1', None])


class LiveHttpTests(ApiTestBase):
    """Exercise the real socket server on an ephemeral port"""

    def test_over_http(self):
        self.api.bind, self.api.port = '127.0.0.1', 0
        self.api.start()
        try:
            base = f'http://127.0.0.1:{self.api.bound_port}/api/v1'
            req = urllib.request.Request(base + '/health',
                                         headers={'Authorization': f"Bearer {TOKENS['observer']}"})
            with urllib.request.urlopen(req, timeout=5) as r:
                self.assertEqual(r.status, 200)
                self.assertIn(json.load(r)['status'], ('ok', 'degraded', 'fault'))
            req = urllib.request.Request(base + '/systems/dhw', method='PUT',
                                         data=json.dumps({'enabled': False}).encode(),
                                         headers={'Authorization': f"Bearer {TOKENS['observer']}",
                                                  'Content-Type': 'application/json'})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(cm.exception.code, 403)
            cm.exception.close()
        finally:
            self.api.stop()


if __name__ == '__main__':
    unittest.main()
