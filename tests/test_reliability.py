"""Restart persistence, sensor hold/age-out, watchdog and MQTT reconnect."""

import os
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from _stubs import age_readings, make_control
import paho.mqtt.client as paho_client
import yaml

import main
import sensors
from control import SystemState
from mqtt_integration import MQTTIntegration
from setpoint_persistence import SetpointPersistence


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.file = Path(tempfile.mkdtemp(prefix='snowmelt_state_')) / 'state.yaml'

    def boot(self):
        return make_control(persistence=SetpointPersistence(self.file))

    def test_enable_flags_survive_restart(self):
        ctl = self.boot()
        ctl.set_snowmelt_enabled(True)
        ctl.set_dhw_enabled(False)
        ctl.set_eco_enabled(False)
        ctl.shutdown()
        s = self.boot().get_state()
        self.assertEqual((s.snowmelt_enabled, s.dhw_enabled, s.eco_enabled), (True, False, False))

    def test_old_state_file_keeps_defaults(self):
        self.file.write_text('glycol_high_temp: 75.0\nremote_locked: true\n')
        s = self.boot().get_state()
        self.assertEqual((s.snowmelt_enabled, s.dhw_enabled, s.eco_enabled), (False, True, True))
        self.assertEqual(s.glycol_setpoints.high_temp, 75.0)
        self.assertTrue(s.remote_locked)
        self.assertFalse(s.shutdown_timer_enabled)

    def test_running_timer_restored(self):
        ctl = self.boot()
        ctl.set_snowmelt_enabled(True)
        ctl.start_shutdown_timer(2, 0)
        ctl.shutdown()
        ctl = self.boot()
        self.assertEqual(ctl.get_state().shutdown_timer_duration_minutes, 120)
        self.assertAlmostEqual(ctl.get_shutdown_timer_remaining(), 7200, delta=10)
        ctl.update()
        self.assertTrue(ctl.get_state().snowmelt_enabled)

    def test_timer_expired_while_off(self):
        ended = (datetime.now() - timedelta(minutes=5)).isoformat(timespec='seconds')
        self.file.write_text(yaml.safe_dump({
            'snowmelt_enabled': True, 'shutdown_timer_end': ended, 'shutdown_timer_minutes': 60}))
        ctl = self.boot()
        pump = ctl.relays.get_relay('glycol_pump')
        with mock.patch.object(pump, '_set_physical_state') as relay:
            ctl.update()
            relay.assert_not_called()  # the pump never started
        self.assertFalse(ctl.get_state().snowmelt_enabled)
        ctl.shutdown()
        saved = yaml.safe_load(self.file.read_text())
        self.assertFalse(saved['snowmelt_enabled'])
        self.assertIsNone(saved['shutdown_timer_end'])

    def test_unreadable_timer_leaves_snowmelt_off(self):
        self.file.write_text('snowmelt_enabled: true\nshutdown_timer_end: garbage\n')
        self.assertFalse(self.boot().get_state().snowmelt_enabled)


class SensorHoldTests(unittest.TestCase):
    def setUp(self):
        self.ctl = make_control()
        self.ctl.state.eco_enabled = False
        self.low = self.ctl.state.dhw_setpoints.low_temp
        self.pump = self.ctl.relays.get_relay('dhw_pump')
        self.ctl.sensors.set_mock_temperature('dhw_tank', self.low - 1)
        self.ctl.update()
        self.ctl.sensors.set_mock_temperature('dhw_tank', self.low + 2)  # heating, in deadband
        self.ctl.update()
        self.assertTrue(self.pump.is_energized)

    def test_brief_failure_keeps_heating_then_safe_mode(self):
        self.ctl.sensors.set_mock_temperature('dhw_tank', None)
        self.ctl.update()
        self.assertTrue(self.pump.is_energized)
        self.assertEqual(self.ctl.state.dhw_tank_temp, self.low + 2)
        age_readings(self.ctl, 31)
        self.ctl.update()
        self.assertFalse(self.pump.is_energized)
        self.assertEqual(self.ctl.state.dhw_state, SystemState.ERROR)

    def test_frozen_sensor_thread_goes_to_safe_mode(self):
        frozen = self.ctl.sensors.read_all()  # still flagged valid
        for r in frozen.values():
            r.read_at -= 31
        self.ctl.sensors.read_all = lambda: frozen
        self.ctl._last_good.clear()
        self.ctl.update()
        self.assertFalse(self.pump.is_energized)
        self.assertEqual(self.ctl.state.dhw_state, SystemState.ERROR)


class PlausibilityTests(unittest.TestCase):
    def read(self, raw):
        s = sensors.TemperatureSensor('28-x', 'X')
        s.device_path = os.path.join(tempfile.mkdtemp(), 'w1_slave')
        Path(s.device_path).write_text(f'25 04 : crc=45 YES\n25 04 t={raw}\n')
        return s.read_temperature()

    def test_values(self):
        self.assertTrue(self.read(66312).valid)
        self.assertIsNotNone(self.read(66312).read_at)
        self.assertTrue(self.read(-10125).valid)
        self.assertTrue(self.read(85062).valid)  # genuine reading next to the power-on value
        for raw in (85000, 126000, -56000):
            self.assertFalse(self.read(raw).valid, raw)


class WatchdogTests(unittest.TestCase):
    def run_loop(self, update):
        ctl = mock.Mock()
        calls = []

        def step():
            calls.append(1)
            if len(calls) == 3:
                main.shutdown_event.set()
            update()
        ctl.update = step
        self.addCleanup(main.shutdown_event.clear)
        with mock.patch.object(main, 'sd_notify') as notify:
            main.control_loop(ctl, 0.001)
        return notify.call_count

    def test_ping_only_after_success(self):
        self.assertEqual(self.run_loop(lambda: None), 3)

    def test_no_ping_when_failing(self):
        def boom():
            raise RuntimeError('x')
        with self.assertLogs('main', 'ERROR'):
            self.assertEqual(self.run_loop(boom), 0)

    def test_no_socket_is_noop(self):
        with mock.patch.dict(os.environ):
            os.environ.pop('NOTIFY_SOCKET', None)
            main.sd_notify('WATCHDOG=1')


@unittest.skipUnless(hasattr(paho_client, 'MQTTv311'), 'paho-mqtt not installed')
class MqttReconnectTests(unittest.TestCase):
    def test_connects_when_broker_appears_later(self):
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        m = MQTTIntegration({'broker': '127.0.0.1', 'port': port}, make_control())
        m.connect()  # nothing is listening yet: must not raise
        self.addCleanup(m.disconnect)
        time.sleep(0.3)
        self.assertFalse(m.connected)

        server = socket.create_server(('127.0.0.1', port))
        self.addCleanup(server.close)

        def broker():
            conn, _ = server.accept()
            self.addCleanup(conn.close)
            conn.recv(1024)
            conn.sendall(b'\x20\x02\x00\x00')  # CONNACK, accepted
            try:
                while conn.recv(4096):
                    pass
            except OSError:
                pass
        threading.Thread(target=broker, daemon=True).start()
        deadline = time.time() + 15
        while not m.connected and time.time() < deadline:
            time.sleep(0.1)
        self.assertTrue(m.connected)


if __name__ == '__main__':
    unittest.main()
