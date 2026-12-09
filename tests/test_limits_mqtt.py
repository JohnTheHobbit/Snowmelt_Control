"""Phase 1 tests: setpoint limits, control validation, MQTT setpoint parsing."""

import json
import unittest

from _stubs import make_control  # noqa: F401  (also sets up sys.path / stubs)
import limits
from mqtt_integration import MQTTIntegration


class LimitsTests(unittest.TestCase):
    def test_in_range_ok(self):
        limits.validate_setpoint('dhw', 130, 10)

    def test_out_of_range_rejected(self):
        for args in (('dhw', 200, 10), ('dhw', 130, -5), ('glycol', 40, 10),
                     ('eco', 120, 'abc'), ('nope', 100, 10), ('dhw', float('nan'), 10)):
            with self.assertRaises(ValueError, msg=args):
                limits.validate_setpoint(*args)

    def test_hhmm(self):
        self.assertEqual(limits.validate_hhmm('22:00'), '22:00')
        for bad in ('24:00', '7:00', '22:60', 'abc', None):
            with self.assertRaises(ValueError):
                limits.validate_hhmm(bad)

    def test_overrides(self):
        saved = dict(limits.LIMITS)
        try:
            limits.load_overrides({'dhw_high': {'max': 150}, 'bogus': {}})
            self.assertEqual(limits.get('dhw_high').max, 150)
            self.assertEqual(limits.get('dhw_high').min, 100)
        finally:
            limits.LIMITS.clear()
            limits.LIMITS.update(saved)


class ControlValidationTests(unittest.TestCase):
    def setUp(self):
        self.ctl = make_control()

    def test_setter_rejects_and_keeps_old_value(self):
        before = self.ctl.get_state().dhw_setpoints
        with self.assertRaises(ValueError):
            self.ctl.set_dhw_setpoints(250, 10)
        self.assertEqual(self.ctl.get_state().dhw_setpoints, before)

    def test_bad_schedule_rejected(self):
        with self.assertRaises(ValueError):
            self.ctl.set_eco_schedule('25:00', '06:00')

    def test_hx_delta_zero_reading(self):
        self.ctl.sensors.set_mock_temperature('heat_exchanger_in', 32.0)
        self.ctl.sensors.set_mock_temperature('heat_exchanger_out', 32.0)
        self.ctl.update()
        self.assertEqual(self.ctl.get_state().hx_delta_t, 0.0)


class MqttSetpointTests(unittest.TestCase):
    def setUp(self):
        self.ctl = make_control()
        self.mqtt = MQTTIntegration({'broker': 'localhost'}, self.ctl)

    def test_ha_number_topic_plain_value(self):
        """Bug #1: HA number entities publish a plain number per field."""
        self.mqtt._handle_setpoint_command('dhw_high', '140')
        self.mqtt._handle_setpoint_command('dhw_delta', '8')
        sp = self.ctl.get_state().dhw_setpoints
        self.assertEqual((sp.high_temp, sp.delta_t), (140.0, 8.0))

    def test_legacy_json_topic(self):
        self.mqtt._handle_setpoint_command('glycol', json.dumps({'high_temp': 80, 'delta_t': 12}))
        sp = self.ctl.get_state().glycol_setpoints
        self.assertEqual((sp.high_temp, sp.delta_t), (80.0, 12.0))

    def test_partial_json_keeps_other_field(self):
        before = self.ctl.get_state().eco_setpoints.delta_t
        self.mqtt._handle_setpoint_command('eco', json.dumps({'high': 120}))
        sp = self.ctl.get_state().eco_setpoints
        self.assertEqual((sp.high_temp, sp.delta_t), (120.0, before))

    def test_out_of_range_ignored(self):
        before = self.ctl.get_state().dhw_setpoints
        self.mqtt._handle_setpoint_command('dhw_high', '999')
        self.mqtt._handle_setpoint_command('dhw_high', 'garbage')
        self.assertEqual(self.ctl.get_state().dhw_setpoints, before)

    def test_eco_schedule(self):
        self.mqtt._handle_setpoint_command('eco_schedule', json.dumps({'start': '21:30', 'end': '05:15'}))
        st = self.ctl.get_state()
        self.assertEqual((st.eco_start, st.eco_end), ('21:30', '05:15'))

    def test_discovery_uses_limits(self):
        self.mqtt.client = __import__('paho.mqtt.client', fromlist=['Client']).Client()
        self.mqtt._publish_discovery()
        published = getattr(self.mqtt.client, 'published', None)
        if published is None:
            self.skipTest('real paho installed; discovery capture not available')
        cfg = next(json.loads(p) for t, p, _ in published if t.endswith('/number/snowmelt/dhw_high/config'))
        self.assertEqual(cfg['max'], limits.get('dhw_high').max)


if __name__ == '__main__':
    unittest.main()
