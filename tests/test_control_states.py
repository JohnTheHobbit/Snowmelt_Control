"""Control state labels recover from a sensor error while in the deadband.

Regression: at startup the first control pass can run before the sensor
thread's first read, flagging ERROR. If the temperature then sits between
the low and high setpoints, the ERROR label used to stay until a setpoint
was crossed, although the sensor was fine.
"""

import unittest

from _stubs import make_control
from control import SystemState


class DeadbandRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.ctl = make_control()

    def tearDown(self):
        self.ctl.relays.cleanup() if hasattr(self.ctl.relays, 'cleanup') else None

    def test_dhw_error_clears_in_deadband(self):
        self.ctl.set_dhw_enabled(True)
        self.ctl.sensors.set_mock_temperature('dhw_tank', None)
        self.ctl.update()
        self.assertEqual(self.ctl.state.dhw_state, SystemState.ERROR)

        sp = self.ctl.state.eco_setpoints if self.ctl.state.eco_active \
            else self.ctl.state.dhw_setpoints
        self.ctl.sensors.set_mock_temperature('dhw_tank', (sp.low_temp + sp.high_temp) / 2)
        self.ctl.update()
        self.assertEqual(self.ctl.state.dhw_state, SystemState.IDLE)
        self.assertFalse(self.ctl.relays.get_relay('dhw_pump').auto_state)

    def test_dhw_heating_kept_in_deadband(self):
        self.ctl.set_dhw_enabled(True)
        sp = self.ctl.state.dhw_setpoints
        self.ctl.state.eco_enabled = False
        self.ctl.sensors.set_mock_temperature('dhw_tank', sp.low_temp - 1)
        self.ctl.update()
        self.assertEqual(self.ctl.state.dhw_state, SystemState.HEATING)
        self.ctl.sensors.set_mock_temperature('dhw_tank', (sp.low_temp + sp.high_temp) / 2)
        self.ctl.update()
        self.assertEqual(self.ctl.state.dhw_state, SystemState.HEATING)
        self.assertTrue(self.ctl.relays.get_relay('dhw_pump').auto_state)

    def test_snowmelt_error_clears_in_deadband(self):
        self.ctl.set_snowmelt_enabled(True)
        self.ctl.sensors.set_mock_temperature('glycol_return', None)
        self.ctl.update()
        self.assertEqual(self.ctl.state.snowmelt_state, SystemState.ERROR)

        sp = self.ctl.state.glycol_setpoints
        self.ctl.sensors.set_mock_temperature('glycol_return', (sp.low_temp + sp.high_temp) / 2)
        self.ctl.update()
        self.assertEqual(self.ctl.state.snowmelt_state, SystemState.BYPASS)
        self.assertFalse(self.ctl.relays.get_relay('primary_pump').auto_state)


if __name__ == '__main__':
    unittest.main()
