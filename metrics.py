"""
Snowmelt Control System - Runtime Metrics Module
Tracks equipment runtime in SQLite with session, rolling, and yearly summaries.

Snowmelt: session / 30-day / yearly totals (enabled, heating, bypass/idle)
DHW:      today / 7-day / 30-day windows (heating runtime, cycles, avg per cycle)
"""

import sqlite3
import logging
from datetime import datetime, timedelta
from typing import Dict

logger = logging.getLogger(__name__)

_DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS runtime_daily (
    date    TEXT NOT NULL,
    system  TEXT NOT NULL,
    enabled_seconds REAL    DEFAULT 0,
    heating_seconds REAL    DEFAULT 0,
    bypass_seconds  REAL    DEFAULT 0,
    idle_seconds    REAL    DEFAULT 0,
    cycles          INTEGER DEFAULT 0,
    PRIMARY KEY (date, system)
)
"""

SYSTEMS = ('snowmelt', 'dhw')
_FIELDS  = ('enabled', 'heating', 'bypass', 'idle', 'cycles')


def format_duration(seconds: float) -> str:
    """Convert seconds to a concise human-readable string."""
    if seconds < 60:
        return "< 1m"
    total_minutes = int(seconds / 60)
    hours   = total_minutes // 60
    minutes = total_minutes % 60
    if hours == 0:
        return f"{minutes}m"
    if hours >= 100:
        return f"{hours}h"
    return f"{hours}h {minutes}m"


def _avg_per_cycle(heating_seconds: float, cycles: int) -> str:
    """Format average heating time per cycle, or '—' if no cycles recorded."""
    if cycles <= 0:
        return "—"
    return format_duration(heating_seconds / cycles)


class MetricsTracker:
    """Tracks runtime metrics for snowmelt and DHW systems using SQLite."""

    # Flush pending data to DB every N record_interval calls
    _FLUSH_EVERY = 12  # ~60 s at the default 5-second control loop interval

    def __init__(self, db_path: str):
        self._db_path = db_path

        # In-memory accumulators — reset to zero on each startup (current session)
        self._session: Dict[str, Dict] = {
            s: {f: 0 if f == 'cycles' else 0.0 for f in _FIELDS}
            for s in SYSTEMS
        }
        # Data accumulated since the last SQLite write
        self._pending: Dict[str, Dict] = {
            s: {f: 0 if f == 'cycles' else 0.0 for f in _FIELDS}
            for s in SYSTEMS
        }
        # Previous state per system — used to detect heating cycle starts
        self._prev_state: Dict[str, object] = {s: None for s in SYSTEMS}

        self._call_count = 0

        try:
            conn = sqlite3.connect(db_path)
            conn.execute(_DB_SCHEMA)
            # Migrate older databases that may not have the cycles column
            try:
                conn.execute("ALTER TABLE runtime_daily ADD COLUMN cycles INTEGER DEFAULT 0")
            except sqlite3.OperationalError:
                pass  # column already exists
            conn.commit()
            conn.close()
            logger.info(f"Metrics database initialized: {db_path}")
        except Exception as e:
            logger.error(f"Failed to initialize metrics database: {e}")

    def record_interval(self, system: str, state, enabled: bool, seconds: float):
        """Accumulate elapsed seconds for a system/state combination.

        Uses a lazy import of SystemState to avoid a circular import at module
        load time (metrics.py would otherwise create a cycle with control.py).
        """
        from control import SystemState  # lazy import — avoids circular dependency

        if system not in SYSTEMS or seconds <= 0:
            return

        # Detect a new heating cycle: state just transitioned into HEATING
        if state == SystemState.HEATING and self._prev_state[system] != SystemState.HEATING:
            self._session[system]['cycles'] += 1
            self._pending[system]['cycles'] += 1
        self._prev_state[system] = state

        if enabled:
            self._session[system]['enabled'] += seconds
            self._pending[system]['enabled'] += seconds

        if state == SystemState.HEATING:
            self._session[system]['heating'] += seconds
            self._pending[system]['heating'] += seconds
        elif state == SystemState.BYPASS:
            self._session[system]['bypass'] += seconds
            self._pending[system]['bypass'] += seconds
        elif state == SystemState.IDLE and enabled:
            self._session[system]['idle'] += seconds
            self._pending[system]['idle'] += seconds

        self._call_count += 1
        if self._call_count >= self._FLUSH_EVERY:
            self._call_count = 0
            self._write_pending()

    def _write_pending(self):
        """Flush the pending in-memory totals to SQLite."""
        today = datetime.now().strftime('%Y-%m-%d')
        try:
            conn = sqlite3.connect(self._db_path)
            for system in SYSTEMS:
                p = self._pending[system]
                if all(v == 0 for v in p.values()):
                    continue  # nothing new to write
                conn.execute(
                    "INSERT OR IGNORE INTO runtime_daily (date, system) VALUES (?, ?)",
                    (today, system)
                )
                conn.execute(
                    """UPDATE runtime_daily
                          SET enabled_seconds = enabled_seconds + ?,
                              heating_seconds = heating_seconds + ?,
                              bypass_seconds  = bypass_seconds  + ?,
                              idle_seconds    = idle_seconds    + ?,
                              cycles          = cycles          + ?
                        WHERE date = ? AND system = ?""",
                    (p['enabled'], p['heating'], p['bypass'], p['idle'],
                     p['cycles'], today, system)
                )
            conn.commit()
            conn.close()
            # Reset pending counters after a successful write
            for system in SYSTEMS:
                self._pending[system] = {
                    f: 0 if f == 'cycles' else 0.0 for f in _FIELDS
                }
        except Exception as e:
            logger.error(f"Failed to write metrics to database: {e}")

    def _query_period(self, system: str, since: str, exact_date: bool = False) -> Dict:
        """Query aggregated totals for a system from a given date onwards.

        If exact_date=True, only returns data for the single date in `since`.
        Pending (not-yet-written) data for today is always included.
        """
        result = {f: 0 if f == 'cycles' else 0.0 for f in _FIELDS}
        try:
            conn = sqlite3.connect(self._db_path)
            if exact_date:
                row = conn.execute(
                    """SELECT SUM(enabled_seconds), SUM(heating_seconds),
                              SUM(bypass_seconds),  SUM(idle_seconds), SUM(cycles)
                         FROM runtime_daily
                        WHERE system = ? AND date = ?""",
                    (system, since)
                ).fetchone()
            else:
                row = conn.execute(
                    """SELECT SUM(enabled_seconds), SUM(heating_seconds),
                              SUM(bypass_seconds),  SUM(idle_seconds), SUM(cycles)
                         FROM runtime_daily
                        WHERE system = ? AND date >= ?""",
                    (system, since)
                ).fetchone()
            conn.close()
            if row:
                result['enabled'] = (row[0] or 0.0)
                result['heating'] = (row[1] or 0.0)
                result['bypass']  = (row[2] or 0.0)
                result['idle']    = (row[3] or 0.0)
                result['cycles']  = int(row[4] or 0)
        except Exception as e:
            logger.error(f"Failed to read metrics from database: {e}")

        # Add today's pending data (not yet written)
        today = datetime.now().strftime('%Y-%m-%d')
        if exact_date and since != today:
            pass  # querying a past day — no pending data to add
        else:
            p = self._pending[system]
            result['enabled'] += p['enabled']
            result['heating'] += p['heating']
            result['bypass']  += p['bypass']
            result['idle']    += p['idle']
            result['cycles']  += p['cycles']

        return result

    def get_formatted_summary(self) -> Dict:
        """Return formatted metrics for display.

        Returns a dict with separate snowmelt and dhw sections:
        {
          'snowmelt': {
            'session': {'enabled': str, 'heating': str, 'bypass': str},
            '30days':  {'enabled': str, 'heating': str, 'bypass': str},
            'year':    {'enabled': str, 'heating': str, 'bypass': str},
          },
          'dhw': {
            'today':  {'heating': str, 'cycles': str, 'avg_per_cycle': str},
            '7days':  {'heating': str, 'cycles': str, 'avg_per_cycle': str},
            '30days': {'heating': str, 'cycles': str, 'avg_per_cycle': str},
          }
        }
        """
        now = datetime.now()
        today_str    = now.strftime('%Y-%m-%d')
        days7_str    = (now - timedelta(days=7)).strftime('%Y-%m-%d')
        days30_str   = (now - timedelta(days=30)).strftime('%Y-%m-%d')
        year_str     = now.strftime('%Y-01-01')

        # ── Snowmelt: session (in-memory) + DB periods ──────────────────────
        sm_session = self._session['snowmelt']
        sm_30days  = self._query_period('snowmelt', days30_str)
        sm_year    = self._query_period('snowmelt', year_str)

        def fmt_sm(data):
            return {
                'enabled': format_duration(data['enabled']),
                'heating': format_duration(data['heating']),
                'bypass':  format_duration(data['bypass']),
            }

        snowmelt = {
            'session': fmt_sm(sm_session),
            '30days':  fmt_sm(sm_30days),
            'year':    fmt_sm(sm_year),
        }

        # ── DHW: today / 7-day / 30-day windows ─────────────────────────────
        dhw_today  = self._query_period('dhw', today_str, exact_date=True)
        dhw_7days  = self._query_period('dhw', days7_str)
        dhw_30days = self._query_period('dhw', days30_str)

        def fmt_dhw(data):
            return {
                'heating':       format_duration(data['heating']),
                'cycles':        str(data['cycles']),
                'avg_per_cycle': _avg_per_cycle(data['heating'], data['cycles']),
            }

        dhw = {
            'today':  fmt_dhw(dhw_today),
            '7days':  fmt_dhw(dhw_7days),
            '30days': fmt_dhw(dhw_30days),
        }

        return {'snowmelt': snowmelt, 'dhw': dhw}

    def flush(self):
        """Force-write all pending data to SQLite (call on clean shutdown)."""
        self._write_pending()
        logger.info("Metrics flushed to database on shutdown")
