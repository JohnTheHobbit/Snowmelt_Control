"""
Test helpers: make the app importable on a dev machine without Pi
hardware or optional packages, and build a ControlLogic on mock sensors.
"""

import sys
import types
import tempfile
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

# Stub paho-mqtt if it is not installed (only the client class is referenced)
try:
    import paho.mqtt.client  # noqa: F401
except ImportError:
    paho = types.ModuleType('paho')
    paho_mqtt = types.ModuleType('paho.mqtt')
    paho_client = types.ModuleType('paho.mqtt.client')

    class _FakeClient:
        def __init__(self, *a, **kw):
            self.published = []

        def publish(self, topic, payload=None, retain=False):
            self.published.append((topic, payload, retain))

        def __getattr__(self, name):
            return lambda *a, **kw: None

    paho_client.Client = _FakeClient
    paho.mqtt = paho_mqtt
    paho_mqtt.client = paho_client
    sys.modules.update({'paho': paho, 'paho.mqtt': paho_mqtt,
                        'paho.mqtt.client': paho_client})

import yaml  # noqa: E402

CONFIG = yaml.safe_load((PROJECT_DIR / 'config.yaml').read_text(encoding='utf-8'))


def make_control(tmpdir: str = None, persistence=None, **kwargs):
    """Build ControlLogic with mock sensors, mock GPIO and a temp metrics DB."""
    import control as control_mod
    from sensors import MockSensorManager
    from relays import RelayManager
    from control import ControlLogic

    tmpdir = tmpdir or tempfile.mkdtemp(prefix='snowmelt_test_')
    sensors = MockSensorManager(CONFIG['sensors'])
    relays = RelayManager(CONFIG['relays'])
    # Keep the metrics DB out of the project directory
    orig_file = control_mod.__file__
    control_mod.__file__ = str(Path(tmpdir) / 'control.py')
    try:
        ctl = ControlLogic(sensors, relays, CONFIG['setpoints'],
                           CONFIG['eco_schedule'], persistence=persistence, **kwargs)
    finally:
        control_mod.__file__ = orig_file
    return ctl


def age_readings(ctl, seconds: float):
    """Pretend the last good sensor readings were taken `seconds` earlier."""
    ctl._last_good = {k: (temp, at - seconds) for k, (temp, at) in ctl._last_good.items()}
