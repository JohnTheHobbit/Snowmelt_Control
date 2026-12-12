"""Alarms, health and shutdown timer over MQTT, local override expiry, glycol delta T."""

import json
import unittest
from datetime import datetime, timedelta
from unittest import mock

from _stubs import age_readings, make_control
from alarms import HeatingProgress
import health as health_mod
from health import HealthMonitor
from mqtt_integration import MQTTIntegration
from relays import EquipmentMode


class FakeClient:
    def __init__(self):
        self.sent = []

    def publish(self, topic, payload=None, retain=False):
        self.sent.append((topic, payload))

    def last(self, topic):
        return next((p for t, p in reversed(self.sent) if t == topic), None)

    def count(self, topic):
        return sum(1 for t, _ in self.sent if t == topic)


class Msg:
    def __init__(self, topic, payload):
        self.topic, self.payload = topic, payload.encode()


def ignore_host(test):
    """Keep the test machine's own disk and CPU out of the health result"""
    vitals = {k: None for k in health_mod.host_info()}
    patcher = mock.patch.object(health_mod, 'host_info', lambda: vitals)
    patcher.start()
    test.addCleanup(patcher.stop)


class HeatingProgressTests(unittest.TestCase):
    def test_raise_and_clear(self):
        p = HeatingProgress(30, 2)
        p.update(True, 120, 0)
        p.update(True, 121.5, 29 * 60)
        self.assertIsNone(p.stalled_minutes)
        p.update(True, 119, 31 * 60)
        self.assertEqual(p.stalled_minutes, 31)
        p.update(True, 122, 32 * 60)  # risen 2 F: progress again
        self.assertIsNone(p.stalled_minutes)
        p.update(True, 122, 63 * 60)
        self.assertEqual(p.stalled_minutes, 31)
        p.update(False, 122, 64 * 60)
        self.assertIsNone(p.stalled_minutes)

    def test_slow_progress_and_disabled(self):
        p = HeatingProgress(30, 2)
        for i in range(10):  # 2 F every 25 min
            p.update(True, 60 + 2 * i, i * 25 * 60)
            self.assertIsNone(p.stalled_minutes)
        off = HeatingProgress(0)
        off.update(True, 60, 0)
        off.update(True, 60, 1e6)
        self.assertIsNone(off.stalled_minutes)


class ControlTests(unittest.TestCase):
    def setUp(self):
        ignore_host(self)
        self.ctl = make_control()
        self.health = HealthMonitor(self.ctl, self.ctl.sensors, self.ctl.relays,
                                    None, 5, mqtt_expected=False)

    def codes(self):
        return {r['code'] for r in self.health.health()['reasons']}

    def test_glycol_delta(self):
        self.ctl.sensors.set_mock_temperature('glycol_supply', 80)
        self.ctl.sensors.set_mock_temperature('glycol_return', 65.5)
        self.ctl.update()
        self.assertEqual(self.ctl.get_state().glycol_loop_delta_t, 14.5)
        self.ctl.sensors.set_mock_temperature('glycol_supply', None)
        age_readings(self.ctl, 60)
        self.ctl.update()
        self.assertIsNone(self.ctl.get_state().glycol_loop_delta_t)

    def test_not_warming_reported_without_touching_equipment(self):
        self.ctl.state.eco_enabled = False
        self.ctl.sensors.set_mock_temperature('dhw_tank', 100)
        self.ctl.update()
        self.assertNotIn('dhw_not_warming', self.codes())
        self.ctl._progress['dhw']._since -= 31 * 60
        self.ctl.update()
        self.assertIn('dhw_not_warming', self.codes())
        self.assertTrue(self.ctl.relays.get_relay('dhw_pump').is_energized)

    def test_local_override_expires_after_limit(self):
        relay = self.ctl.relays.get_relay('glycol_pump')
        for mode in (EquipmentMode.ON, EquipmentMode.OFF):
            self.ctl.set_equipment_mode('glycol_pump', mode, source='touchscreen')
            left = relay.get_state().override_expires_at - datetime.now()
            self.assertAlmostEqual(left.total_seconds(), 4 * 3600, delta=5)
            relay._override_expires_at = datetime.now() - timedelta(seconds=1)
            self.ctl.update()
            self.assertEqual(relay.mode, EquipmentMode.AUTO)

    def test_zero_hours_means_no_expiry(self):
        self.ctl.manual_override_hours = 0
        self.ctl.set_equipment_mode('glycol_pump', EquipmentMode.ON)
        self.assertIsNone(self.ctl.relays.get_relay('glycol_pump').get_state().override_expires_at)


class MqttTests(unittest.TestCase):
    def setUp(self):
        ignore_host(self)
        self.ctl = make_control()
        self.ctl.update()
        self.m = MQTTIntegration({'broker': 'x'}, self.ctl)
        self.c = self.m.client = FakeClient()
        self.m._connected = True
        self.m.set_health_monitor(HealthMonitor(
            self.ctl, self.ctl.sensors, self.ctl.relays, self.m, 5))

    def send(self, topic, payload):
        self.m._on_message(None, None, Msg(topic, payload))

    def test_health_published_only_on_change(self):
        self.m._publish_state()
        self.m._publish_state()
        self.assertEqual(self.c.last('snowmelt/problem'), 'OFF', self.c.sent)
        self.assertEqual(self.c.last('snowmelt/health'), 'ok')
        self.assertEqual(self.c.count('snowmelt/health'), 1)

        self.send('snowmelt/dhw_pump/mode/set', 'on')
        self.m._publish_state()
        self.m._publish_state()
        self.assertEqual(self.c.last('snowmelt/health'), 'degraded')
        self.assertEqual(self.c.last('snowmelt/problem'), 'ON')
        self.assertEqual(self.c.count('snowmelt/health'), 2)
        attrs = json.loads(self.c.last('snowmelt/health/attributes'))
        self.assertEqual(attrs['codes'], ['manual_override'])
        self.assertIn('by home-assistant until', attrs['reasons'][0])

    def test_missing_temperature_is_none(self):
        self.ctl.sensors.set_mock_temperature('dhw_tank', None)
        age_readings(self.ctl, 60)
        self.ctl.update()
        self.m._publish_state()
        self.assertEqual(self.c.last('snowmelt/sensor/dhw_tank'), 'None')

    def test_shutdown_timer(self):
        topic = 'snowmelt/timer/shutdown'
        self.m._publish_state()
        self.assertEqual((self.c.last(topic), self.c.last(topic + '/end')), ('0', 'None'))
        self.send(topic + '/set', '240')
        self.assertAlmostEqual(self.ctl.get_shutdown_timer_remaining(), 240 * 60, delta=5)
        self.m._publish_state()
        self.assertEqual(self.c.last(topic), '240')
        self.assertIsNotNone(datetime.fromisoformat(self.c.last(topic + '/end')).tzinfo)
        for bad in ('-1', '1441', '2.5', 'abc', 'nan', 'inf', ''):
            self.send(topic + '/set', bad)
        self.assertEqual(self.m.get_diagnostics()['rejected_commands'], 7)
        self.assertAlmostEqual(self.ctl.get_shutdown_timer_remaining(), 240 * 60, delta=5)
        self.send(topic + '/set', '0')
        self.assertIsNone(self.ctl.get_shutdown_timer_remaining())

    def test_discovery(self):
        self.m._publish_discovery()
        configs = {t: json.loads(p) for t, p in self.c.sent}
        timer = configs['homeassistant/number/snowmelt/shutdown_timer/config']
        self.assertEqual((timer['min'], timer['max']), (0, 1440))
        self.assertEqual(timer['command_topic'], 'snowmelt/timer/shutdown/set')
        self.assertEqual(configs['homeassistant/binary_sensor/snowmelt/problem/config']
                         ['device_class'], 'problem')
        self.assertIn('homeassistant/sensor/snowmelt/glycol_loop_delta_t/config', configs)
        ids = [c['unique_id'] for c in configs.values()]
        self.assertEqual(len(ids), len(set(ids)))


if __name__ == '__main__':
    unittest.main()
