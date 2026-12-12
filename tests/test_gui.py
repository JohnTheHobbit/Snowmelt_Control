"""Touchscreen: idle return to the dashboard, alert banner, override label.

Needs no display, except on Windows where windows flash up briefly. Set SNOWMELT_SCREENSHOTS=<folder> to save each tab.
"""

import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

if sys.platform != 'win32':  # Qt's offscreen mode crashes on any QMessageBox on Windows
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from _stubs import make_control

try:
    from PyQt5.QtCore import Qt, QTimer
    from PyQt5.QtGui import QFont
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QApplication, QMessageBox
    import gui
except ImportError:
    gui = None

from relays import EquipmentMode

OK = {'status': 'ok', 'reasons': []}


@unittest.skipUnless(gui, 'PyQt5 not installed')
class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setStyle('Fusion')
        # Windows lacks the Pi's font; Verdana has nearly the same letter widths
        QFont.insertSubstitution('DejaVu Sans', 'Verdana')
        cls.app.setFont(QFont('DejaVu Sans', 11))

    def setUp(self):
        self.ctl = make_control()
        self.ctl.update()
        self.health = mock.Mock()
        self.health.health.return_value = OK
        self.win = gui.MainWindow(self.ctl, self.health, idle_return_minutes=0.01)  # 600 ms
        self.addCleanup(self.win.close)
        self.win.show()
        QTest.qWait(20)

    def test_returns_to_dashboard_when_idle(self):
        for tab in (self.win.equipment_tab, self.win.setpoints_tab, self.win.metrics_tab):
            self.win.tabs.setCurrentWidget(tab)
            self.win.idle_timer.start()
            QTest.qWait(300)
            self.assertIs(self.win.tabs.currentWidget(), tab)
            QTest.qWait(500)
            self.assertIs(self.win.tabs.currentWidget(), self.win.dashboard_tab)

    def test_touch_restarts_countdown(self):
        self.win.tabs.setCurrentWidget(self.win.setpoints_tab)
        self.win.idle_timer.start()
        for _ in range(4):  # 1.6 s in total, never 600 ms without a touch
            QTest.qWait(400)
            QTest.mouseClick(self.win.setpoints_tab.dhw_low_label, Qt.LeftButton)
            self.assertIs(self.win.tabs.currentWidget(), self.win.setpoints_tab)

    def test_idle_cancels_shutdown_dialog(self):
        self.win.tabs.setCurrentWidget(self.win.setpoints_tab)
        seen = []
        QTimer.singleShot(200, lambda: seen.append(QApplication.activeModalWidget()))
        # If the idle timer does not close it, fail rather than hang
        QTimer.singleShot(5000, lambda: [w.reject() for w in self.app.topLevelWidgets()
                                         if isinstance(w, QMessageBox)])
        self.win.idle_timer.start()
        with mock.patch.object(gui.subprocess, 'run') as run:
            start = datetime.now()
            self.win._on_shutdown_requested()
            self.assertLess(datetime.now() - start, timedelta(seconds=3))
            run.assert_not_called()
        self.assertIsInstance(seen[0], QMessageBox)
        self.assertIs(self.win.tabs.currentWidget(), self.win.dashboard_tab)

    def test_zero_turns_idle_return_off(self):
        win = gui.MainWindow(self.ctl, None, idle_return_minutes=0)
        self.addCleanup(win.close)
        self.assertFalse(win.idle_timer.isActive())

    def test_banner(self):
        banner = self.win.dashboard_tab.alert_banner
        self.win._update_health()
        self.assertFalse(banner.isVisible())
        self.health.health.return_value = {'status': 'fault', 'reasons': [
            {'severity': 'degraded', 'code': 'a', 'message': 'minor'},
            {'severity': 'fault', 'code': 'b', 'message': 'major'}]}
        self.win._update_health()
        self.assertTrue(banner.isVisible())
        self.assertEqual(banner.text(), 'major   (+1 more)')
        self.health.health.return_value = OK
        self.win._update_health()
        self.assertFalse(banner.isVisible())

    def test_override_label(self):
        row = self.win.equipment_tab
        self.win._on_equipment_mode_changed('dhw_pump', 'on')
        state = self.ctl.relays.get_relay('dhw_pump').get_state()
        self.assertEqual(state.mode_source, 'touchscreen')
        control = next(w for w in row.findChildren(gui.EquipmentControl)
                       if w.equipment_id == 'dhw_pump')
        control.update_state(state)
        self.assertEqual(control.override_label.text(),
                         f'Manual until {state.override_expires_at:%H:%M}')
        self.ctl.set_equipment_mode('dhw_pump', EquipmentMode.AUTO)
        control.update_state(self.ctl.relays.get_relay('dhw_pump').get_state())
        self.assertEqual(control.override_label.text(), '')

    def test_button_text_fits(self):
        self.win.tabs.setCurrentWidget(self.win.setpoints_tab)
        QTest.qWait(50)
        tab = self.win.setpoints_tab
        for btn in (tab.btn_restart, tab.btn_shutdown, tab.btn_agents):
            self.assertGreaterEqual(btn.width(), btn.minimumSizeHint().width(), btn.text())

    def test_dashboard_text_fits(self):
        """Widest realistic values, with both systems heating"""
        for sensor in ('glycol_supply', 'glycol_return', 'heat_exchanger_in', 'dhw_tank'):
            self.ctl.sensors.set_mock_temperature(sensor, 158.8)
        self.ctl.sensors.set_mock_temperature('heat_exchanger_out', 48.0)
        self.ctl.update()
        state = self.ctl.get_state()
        state.snowmelt_state = state.dhw_state = gui.SystemState.HEATING
        dash = self.win.dashboard_tab
        dash.timer_duration.set_duration(23, 45)
        dash.update_display(state)
        QTest.qWait(50)
        labels = [t.value_label for t in dash.findChildren(gui.TemperatureDisplay)]
        labels += [dash.timer_duration.duration_label, dash.snowmelt_status, dash.dhw_status,
                   dash.timer_countdown]
        for label in labels:
            need = label.fontMetrics().horizontalAdvance(label.text())
            self.assertGreaterEqual(label.contentsRect().width(), need, label.text())
        self.assertGreaterEqual(dash.timer_duration.width(),
                                dash.timer_duration.minimumSizeHint().width())

    @unittest.skipUnless(os.environ.get('SNOWMELT_SCREENSHOTS'), 'screenshots not requested')
    def test_screenshots(self):
        folder = os.environ['SNOWMELT_SCREENSHOTS']
        self.ctl.set_snowmelt_enabled(True)
        self.ctl.set_equipment_mode('dhw_pump', EquipmentMode.ON)
        self.ctl.start_shutdown_timer(6, 0)
        self.win.dashboard_tab.timer_duration.set_duration(23, 45)
        self.ctl.sensors.set_mock_temperature('glycol_return', -10.5)
        self.ctl.update()
        self.win.setpoints_tab.set_mqtt_host('192.168.1.201')
        self.health.health.return_value = {'status': 'fault', 'reasons': [
            {'severity': 'fault', 'code': 'x',
             'message': 'Snowmelt heating for 125 min but the glycol return temperature is not '
                        'rising. Check pumps, water heaters and the sensor'},
            {'severity': 'degraded', 'code': 'y', 'message': 'y'}]}
        for i in range(self.win.tabs.count()):
            self.win.tabs.setCurrentIndex(i)
            self.win._update_display()
            self.win._update_health()
            QTest.qWait(50)
            self.assertEqual((self.win.width(), self.win.height()), (1024, 600))
            self.win.grab().save(os.path.join(folder, f'tab{i}.png'))


if __name__ == '__main__':
    unittest.main()
