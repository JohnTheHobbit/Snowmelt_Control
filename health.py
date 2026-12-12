"""
Snowmelt Control System - Health Assessment
Rolls control, sensor, relay, MQTT and host diagnostics into a single
ok / degraded / fault verdict with machine-readable reasons, so agents
can triage without parsing logs.
"""

import os
import shutil
import time
from pathlib import Path
from typing import Dict, List, Optional

from control import SystemState

SENSOR_STALE_SECONDS = 60          # no valid reading for this long -> degraded
LOOP_STALE_MULTIPLIER = 3          # control loop older than N x poll interval -> fault
CPU_TEMP_WARN_C = 75.0
DISK_FREE_WARN_PCT = 10.0
RECENT_LOOP_ERROR_SECONDS = 600

# Sensors the control logic depends on, per system
CRITICAL_SENSORS = {
    'snowmelt': ['glycol_return'],
    'dhw': ['dhw_tank'],
}


def _read_float(path: str, scale: float = 1.0) -> Optional[float]:
    try:
        with open(path) as f:
            return round(float(f.read().split()[0]) / scale, 1)
    except Exception:
        return None


def host_info() -> Dict:
    """Pi host vitals; fields are None where unavailable (e.g. dev machine)"""
    info = {
        'cpu_temp_c': _read_float('/sys/class/thermal/thermal_zone0/temp', 1000.0),
        'uptime_seconds': _read_float('/proc/uptime'),
        'load_avg': None,
        'disk_free_pct': None,
        'disk_free_gb': None,
        'throttled': None,
    }
    try:
        info['load_avg'] = [round(x, 2) for x in os.getloadavg()]
    except (AttributeError, OSError):
        pass
    try:
        du = shutil.disk_usage(Path(__file__).parent)
        info['disk_free_pct'] = round(du.free / du.total * 100, 1)
        info['disk_free_gb'] = round(du.free / 1e9, 2)
    except Exception:
        pass
    return info


class HealthMonitor:
    """Builds health/diagnostic reports from the running components"""

    def __init__(self, control, sensors, relays, mqtt=None, poll_interval: float = 5.0,
                 mqtt_expected: bool = True):
        self.control = control
        self.sensors = sensors
        self.relays = relays
        self.mqtt = mqtt
        self.poll_interval = poll_interval
        self.mqtt_expected = mqtt_expected
        self.process_started = time.time()

    def diagnostics(self) -> Dict:
        """Full raw diagnostic snapshot"""
        return {
            'time': time.time(),
            'process_started': self.process_started,
            'control': self.control.get_diagnostics(),
            'sensors': self.sensors.get_diagnostics(),
            'relays': {rid: _relay_dict(st) for rid, st in self.relays.get_all_states().items()},
            'mqtt': self.mqtt.get_diagnostics() if self.mqtt else
                    {'connected': False, 'configured': self.mqtt_expected},
            'host': host_info(),
            'remote_locked': self.control.remote_locked,
        }

    def health(self) -> Dict:
        """Assess health. status is the worst severity among reasons."""
        now = time.time()
        reasons: List[Dict] = []

        def add(severity: str, code: str, message: str, **extra):
            reasons.append({'severity': severity, 'code': code, 'message': message, **extra})

        diag = self.diagnostics()
        state = self.control.get_state()
        ctl, sen, host = diag['control'], diag['sensors'], diag['host']

        # Control loop liveness
        last = ctl['last_update']
        max_age = self.poll_interval * LOOP_STALE_MULTIPLIER
        if last is None:
            if now - ctl['started_at'] > max_age:
                add('fault', 'control_loop_not_running', 'Control loop has never completed an update')
        elif now - last > max_age:
            add('fault', 'control_loop_stale',
                f'Control loop last ran {int(now - last)}s ago (limit {int(max_age)}s)')
        if ctl['last_loop_error_time'] and now - ctl['last_loop_error_time'] < RECENT_LOOP_ERROR_SECONDS:
            add('degraded', 'control_loop_errors', f"Recent control loop error: {ctl['last_loop_error']}")

        # Sensor subsystem
        if not sen['read_thread_alive']:
            add('fault', 'sensor_thread_dead', 'Sensor read thread is not running')
        if sen['auto_reset_exhausted']:
            add('fault', 'onewire_reset_exhausted',
                '1-Wire bus auto-reset attempts exhausted; manual intervention required')
        elif sen['consecutive_all_failures'] > 0:
            add('degraded', 'all_sensors_failing',
                f"All sensors failing for {sen['consecutive_all_failures']} cycles")
        for sid, s in sen['sensors'].items():
            if not s['valid']:
                # Same grace as the control loop, so one bad read is not an alert
                if s['last_valid_time'] and now - s['last_valid_time'] <= self.control.sensor_max_age:
                    continue
                add('degraded', 'sensor_invalid', f"{s['name']} has no valid reading: {s['last_error']}",
                    sensor=sid)
            elif s['last_valid_time'] and now - s['last_valid_time'] > SENSOR_STALE_SECONDS:
                add('degraded', 'sensor_stale',
                    f"{s['name']} last valid {int(now - s['last_valid_time'])}s ago", sensor=sid)

        # System states
        for system, enabled, sys_state in (
            ('snowmelt', state.snowmelt_enabled, state.snowmelt_state),
            ('dhw', state.dhw_enabled, state.dhw_state),
        ):
            if enabled and sys_state == SystemState.ERROR:
                add('fault', f'{system}_error',
                    f"{system} is enabled but in ERROR (safe mode); critical sensor(s): "
                    f"{', '.join(CRITICAL_SENSORS[system])}", system=system)

        # Heating without warming up
        for system, label, where in (('snowmelt', 'Snowmelt', 'glycol return'),
                                     ('dhw', 'DHW', 'tank')):
            minutes = ctl['not_warming_minutes'][system]
            if minutes is not None:
                add('degraded', f'{system}_not_warming',
                    f"{label} heating for {minutes} min but the {where} temperature is not rising. "
                    f"Check pumps, water heaters and the sensor", system=system)

        # Manual overrides
        for rid, r in diag['relays'].items():
            if r['mode'] != 'auto':
                msg = f"{r['name']} manually forced {r['mode'].upper()} by {r['mode_source']}"
                msg += f" until {r['override_expires_at'][11:16]}" if r['override_expires_at'] \
                    else " (no expiry)"
                add('degraded', 'manual_override', msg, relay=rid)

        # MQTT
        if self.mqtt_expected and not diag['mqtt'].get('connected'):
            add('degraded', 'mqtt_disconnected', 'Not connected to MQTT broker (Home Assistant)')

        # Host
        if host['cpu_temp_c'] is not None and host['cpu_temp_c'] >= CPU_TEMP_WARN_C:
            add('degraded', 'cpu_hot', f"CPU temperature {host['cpu_temp_c']}°C")
        if host['disk_free_pct'] is not None and host['disk_free_pct'] < DISK_FREE_WARN_PCT:
            add('degraded', 'disk_low', f"Disk free {host['disk_free_pct']}%")

        if any(r['severity'] == 'fault' for r in reasons):
            status = 'fault'
        elif reasons:
            status = 'degraded'
        else:
            status = 'ok'

        return {
            'status': status,
            'reasons': reasons,
            'time': now,
            'snowmelt': {'enabled': state.snowmelt_enabled, 'state': state.snowmelt_state.value},
            'dhw': {'enabled': state.dhw_enabled, 'state': state.dhw_state.value},
            'eco_active': state.eco_active,
            'remote_locked': state.remote_locked,
            'mqtt_connected': diag['mqtt'].get('connected', False),
        }


def _relay_dict(st) -> Dict:
    return {
        'name': st.name,
        'relay_num': st.relay_num,
        'mode': st.mode.value,
        'energized': st.is_energized,
        'auto_state': st.auto_state,
        'override_expires_at': st.override_expires_at.isoformat(timespec='seconds')
                               if st.override_expires_at else None,
        'mode_source': st.mode_source,
        'description': st.description,
    }


relay_dict = _relay_dict
