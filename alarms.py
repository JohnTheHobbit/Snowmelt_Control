"""
Snowmelt Control System - Alarms
Detects heating that is not working. Alarm only: never changes equipment.
"""

from typing import Optional


class HeatingProgress:
    """Flags a system that has been heating for a whole window without warming up"""

    def __init__(self, window_minutes: float, min_rise_f: float = 2.0):
        self.window = float(window_minutes) * 60  # 0 disables the alarm
        self.min_rise = float(min_rise_f)
        self._base_temp: Optional[float] = None
        self._since: Optional[float] = None
        self.stalled_minutes: Optional[int] = None  # None = no alarm

    def update(self, heating: bool, temp: Optional[float], now: float):
        """Call every control pass. `now` is a monotonic time in seconds."""
        if not heating or temp is None or self.window <= 0:
            self._base_temp = self._since = self.stalled_minutes = None
            return
        if self._base_temp is None or temp >= self._base_temp + self.min_rise:
            # Heating just started, or it is making progress: start a new window
            self._base_temp, self._since, self.stalled_minutes = temp, now, None
            return
        elapsed = now - self._since
        self.stalled_minutes = int(elapsed // 60) if elapsed >= self.window else None
