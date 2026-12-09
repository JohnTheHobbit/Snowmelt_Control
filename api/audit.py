"""
Audit log for API write attempts (applied, dry-run, rejected, denied).
Stored in SQLite next to the application.
"""

import json
import logging
import sqlite3
import time
from contextlib import contextmanager
from threading import Lock
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL    NOT NULL,
    principal TEXT    NOT NULL,
    role      TEXT    NOT NULL,
    method    TEXT    NOT NULL,
    path      TEXT    NOT NULL,
    payload   TEXT,
    outcome   TEXT    NOT NULL,   -- applied | dry_run | rejected | denied | locked | rate_limited | error
    detail    TEXT,
    before    TEXT,
    after     TEXT,
    ref       TEXT                -- caller's reference (X-Audit-Ref), e.g. an issue id
)
"""

RETENTION_DAYS = 365


class AuditLog:
    def __init__(self, db_path: str):
        self._db_path = db_path
        self._lock = Lock()
        try:
            with self._connect() as conn:
                conn.execute(_SCHEMA)
                cols = {r[1] for r in conn.execute("PRAGMA table_info(audit_log)")}
                if 'ref' not in cols:  # databases created before v2.2 references
                    conn.execute("ALTER TABLE audit_log ADD COLUMN ref TEXT")
                conn.execute("CREATE INDEX IF NOT EXISTS audit_ts ON audit_log(ts)")
                conn.execute("DELETE FROM audit_log WHERE ts < ?",
                             (time.time() - RETENTION_DAYS * 86400,))
            logger.info(f"Audit log initialized: {db_path}")
        except Exception as e:
            logger.error(f"Failed to initialize audit log: {e}")

    @contextmanager
    def _connect(self):
        """Connection that commits on success and always closes"""
        conn = sqlite3.connect(self._db_path, timeout=5)
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def record(self, principal: str, role: str, method: str, path: str,
               payload: Any, outcome: str, detail: Optional[str] = None,
               before: Any = None, after: Any = None, ref: Optional[str] = None):
        row = (time.time(), principal, role, method, path,
               _dump(payload), outcome, detail, _dump(before), _dump(after), ref)
        try:
            with self._lock, self._connect() as conn:
                conn.execute(
                    "INSERT INTO audit_log (ts, principal, role, method, path, payload,"
                    " outcome, detail, before, after, ref) VALUES (?,?,?,?,?,?,?,?,?,?,?)", row)
        except Exception as e:
            logger.error(f"Failed to write audit record: {e}")
        log = logger.warning if outcome == 'applied' else logger.info
        log(f"AUDIT {principal}({role}) {method} {path} -> {outcome}"
            + (f" [ref {ref}]" if ref else "") + (f": {detail}" if detail else ""))

    def recent(self, limit: int = 50, principal: Optional[str] = None) -> List[Dict]:
        limit = max(1, min(int(limit), 500))
        sql = ("SELECT id, ts, principal, role, method, path, payload, outcome, detail,"
               " before, after, ref FROM audit_log")
        args: list = []
        if principal:
            sql += " WHERE principal = ?"
            args.append(principal)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        try:
            with self._connect() as conn:
                rows = conn.execute(sql, args).fetchall()
        except Exception as e:
            logger.error(f"Failed to read audit log: {e}")
            return []
        keys = ('id', 'ts', 'principal', 'role', 'method', 'path', 'payload',
                'outcome', 'detail', 'before', 'after', 'ref')
        out = []
        for r in rows:
            d = dict(zip(keys, r))
            for k in ('payload', 'before', 'after'):
                if d[k]:
                    try:
                        d[k] = json.loads(d[k])
                    except ValueError:
                        pass
            out.append(d)
        return out


def _dump(value: Any) -> Optional[str]:
    if value is None:
        return None
    try:
        return json.dumps(value, default=str)
    except Exception:
        return str(value)
