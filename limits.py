"""
Snowmelt Control System - Setpoint Limits
Single source of truth for setpoint bounds. Used by the control logic
(enforcement), the GUI (spin box ranges), MQTT discovery (HA number
ranges) and the agent API.
"""

import logging
import re
from dataclasses import dataclass, asdict
from typing import Dict, Optional

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Limit:
    min: float
    max: float
    step: float


# Default hard bounds (°F). Override under `limits:` in config.yaml.
_DEFAULTS: Dict[str, Limit] = {
    'glycol_high':  Limit(50, 90, 5),
    'glycol_delta': Limit(5, 30, 1),
    'dhw_high':     Limit(100, 160, 5),
    'dhw_delta':    Limit(5, 20, 1),
    'eco_high':     Limit(100, 130, 1),
    'eco_delta':    Limit(5, 25, 1),
}

LIMITS: Dict[str, Limit] = dict(_DEFAULTS)

SETPOINT_GROUPS = ('glycol', 'dhw', 'eco')

_HHMM = re.compile(r'^([01]\d|2[0-3]):[0-5]\d$')


def load_overrides(config: Optional[Dict]):
    """Apply `limits:` overrides from config.yaml, e.g.
    limits:
      dhw_high: {min: 100, max: 150, step: 5}
    """
    if not config:
        return
    for name, values in config.items():
        if name not in _DEFAULTS or not isinstance(values, dict):
            logger.warning(f"Ignoring unknown limit override: {name}")
            continue
        base = _DEFAULTS[name]
        LIMITS[name] = Limit(
            float(values.get('min', base.min)),
            float(values.get('max', base.max)),
            float(values.get('step', base.step)),
        )
        logger.info(f"Limit override {name}: {LIMITS[name]}")


def get(name: str) -> Limit:
    return LIMITS[name]


def as_dict() -> Dict[str, Dict[str, float]]:
    return {k: asdict(v) for k, v in LIMITS.items()}


def validate_setpoint(group: str, high_temp: float, delta_t: float):
    """Raise ValueError if the setpoint pair is outside hard bounds."""
    if group not in SETPOINT_GROUPS:
        raise ValueError(f"Unknown setpoint group: {group}")
    for field, value in (('high', high_temp), ('delta', delta_t)):
        lim = LIMITS[f'{group}_{field}']
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{group}_{field} must be a number, got {value!r}")
        if value != value or not (lim.min <= value <= lim.max):  # NaN check
            raise ValueError(
                f"{group}_{field}={value} outside allowed range "
                f"{lim.min}-{lim.max}"
            )


def validate_hhmm(value: str) -> str:
    """Raise ValueError unless value is a 24-hour HH:MM string."""
    if not isinstance(value, str) or not _HHMM.match(value):
        raise ValueError(f"Time must be HH:MM (24-hour), got {value!r}")
    return value
