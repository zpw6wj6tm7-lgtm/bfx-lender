"""SQLite storage: state snapshots, the action log and interest earnings."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any

from .models import LedgerEntry

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (ts INTEGER NOT NULL, bot TEXT NOT NULL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS snapshots_bot_ts ON snapshots (bot, ts);
CREATE TABLE IF NOT EXISTS actions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, bot TEXT NOT NULL,
  kind TEXT NOT NULL, live INTEGER NOT NULL, ok INTEGER NOT NULL, detail TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS actions_bot_ts ON actions (bot, ts);
CREATE TABLE IF NOT EXISTS earnings (
  ledger_id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, currency TEXT NOT NULL,
  amount TEXT NOT NULL, balance TEXT, description TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS earnings_currency_ts ON earnings (currency, ts);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
SCHEMA_VERSION = "1"
DAY_MS = 86_400_000


def to_jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    raise TypeError(f"not JSON serialisable: {type(value).__name__}")


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=to_jsonable)


class Store:
    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._memory = sqlite3.connect(":memory:", check_same_thread=False) if self.path == ":memory:" else None
        with self._conn() as c:
            c.executescript(SCHEMA)
            c.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))

    def _conn(self) -> Any:
        if self._memory is not None:
            return _Shared(self._memory)
        conn = sqlite3.connect(self.path, timeout=15)
        conn.execute("PRAGMA journal_mode=WAL")
        return _Owned(conn)

    # ---- snapshots -------------------------------------------------------------------------

    def add_snapshot(self, bot: str, ts: int, data: dict[str, Any]) -> None:
        with self._conn() as c:
            c.execute("INSERT INTO snapshots (ts, bot, data) VALUES (?, ?, ?)", (ts, bot, dumps(data)))

    def latest_snapshot(self, bot: str) -> dict[str, Any] | None:
        with self._conn() as c:
            row = c.execute("SELECT data FROM snapshots WHERE bot = ? ORDER BY ts DESC LIMIT 1", (bot,)).fetchone()
        return json.loads(row[0]) if row else None

    def latest_good_snapshot(self, bot: str) -> dict[str, Any] | None:
        """The newest snapshot of a cycle that did not fail. A failed cycle read nothing, so its figures are empty."""
        with self._conn() as c:
            for (data,) in c.execute("SELECT data FROM snapshots WHERE bot = ? ORDER BY ts DESC", (bot,)):  # stops at the first
                d = json.loads(data)
                if d.get("status") != "error":
                    return d
        return None

    def series(self, bot: str, since_ts: int, fields: tuple[str, ...], max_points: int = 240) -> list[dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute("SELECT ts, data FROM snapshots WHERE bot = ? AND ts >= ? ORDER BY ts", (bot, since_ts)).fetchall()
        stride = max(1, len(rows) // max_points)
        out = []
        for ts, data in rows[::stride]:
            d = json.loads(data)
            if d.get("status") == "error":
                continue  # nothing was read: its zeros are not a balance of zero
            out.append({"ts": ts, **{f: d.get(f) for f in fields}})
        return out

    # ---- views: one large, replaceable blob per bot (kept out of the per-cycle snapshots) ------

    def set_view(self, bot: str, name: str, data: dict[str, Any]) -> None:
        with self._conn() as c:
            c.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (f"view:{name}:{bot}", dumps(data)))

    def get_view(self, bot: str, name: str) -> dict[str, Any] | None:
        with self._conn() as c:
            row = c.execute("SELECT value FROM meta WHERE key = ?", (f"view:{name}:{bot}",)).fetchone()
        return json.loads(row[0]) if row else None

    def prune(self, before_ts: int) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM snapshots WHERE ts < ?", (before_ts,))
            c.execute("DELETE FROM actions WHERE ts < ?", (before_ts,))

    # ---- actions ---------------------------------------------------------------------------

    def add_action(self, ts: int, bot: str, kind: str, live: bool, ok: bool, detail: dict[str, Any]) -> None:
        with self._conn() as c:
            c.execute("INSERT INTO actions (ts, bot, kind, live, ok, detail) VALUES (?, ?, ?, ?, ?, ?)", (ts, bot, kind, int(live), int(ok), dumps(detail)))

    def recent_actions(self, bot: str, limit: int = 40) -> list[dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute("SELECT ts, kind, live, ok, detail FROM actions WHERE bot = ? ORDER BY id DESC LIMIT ?", (bot, limit)).fetchall()
        return [{"ts": ts, "kind": kind, "live": bool(live), "ok": bool(ok), **json.loads(detail)} for ts, kind, live, ok, detail in rows]

    # ---- earnings --------------------------------------------------------------------------

    def upsert_earnings(self, entries: list[LedgerEntry]) -> int:
        rows = [(e.id, e.mts, e.currency, str(e.amount), None if e.balance is None else str(e.balance), e.description) for e in entries]
        with self._conn() as c:
            before = c.execute("SELECT COUNT(*) FROM earnings").fetchone()[0]
            c.executemany("INSERT OR IGNORE INTO earnings (ledger_id, ts, currency, amount, balance, description) VALUES (?, ?, ?, ?, ?, ?)", rows)
            return c.execute("SELECT COUNT(*) FROM earnings").fetchone()[0] - before

    def last_earning_ms(self, currency: str) -> int:
        with self._conn() as c:
            row = c.execute("SELECT MAX(ts) FROM earnings WHERE currency = ?", (currency,)).fetchone()
        return int(row[0] or 0)

    def daily_earnings(self, currency: str, days: int, now_ms: int | None = None) -> list[dict[str, Any]]:
        """One row per UTC day that had an interest payment, oldest first."""
        now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        since = (now_ms // DAY_MS - days + 1) * DAY_MS
        with self._conn() as c:
            rows = c.execute("SELECT ts, amount, balance FROM earnings WHERE currency = ? AND ts >= ? ORDER BY ts", (currency, since)).fetchall()
        by_day: dict[int, dict[str, Any]] = {}
        for ts, amount, balance in rows:
            day = ts // DAY_MS
            d = by_day.setdefault(day, {"day": day, "interest": Decimal(0), "balance": None})
            d["interest"] += Decimal(amount)
            if balance is not None:
                d["balance"] = Decimal(balance)  # balance after the day's last payment
        out = []
        for day in sorted(by_day):
            d = by_day[day]
            principal = d["balance"] - d["interest"] if d["balance"] is not None else None
            rate = d["interest"] / principal if principal is not None and principal > 0 else None
            out.append({"date": time.strftime("%Y-%m-%d", time.gmtime(day * 86_400)), "interest": d["interest"], "balance": d["balance"], "daily_rate": rate})
        return out

    def earnings_summary(self, currency: str, now_ms: int | None = None) -> dict[str, Any]:
        with self._conn() as c:
            total, count = c.execute("SELECT COALESCE(SUM(CAST(amount AS REAL)), 0), COUNT(*) FROM earnings WHERE currency = ?", (currency,)).fetchone()
        days = self.daily_earnings(currency, 30, now_ms)
        rates = [d["daily_rate"] for d in days if d["daily_rate"] is not None]
        return {
            "total": total,
            "payments": count,
            "interest_30d": sum((d["interest"] for d in days), Decimal(0)),
            "apr_30d": (sum(rates, Decimal(0)) / len(rates) * 365 * 100) if rates else None,
            "days_30d": len(days),
        }


class _Owned:
    """A connection opened for one block: commit on success, always close."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self) -> sqlite3.Connection:
        return self.conn

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            if exc_type is None:
                self.conn.commit()
            else:
                self.conn.rollback()
        finally:
            self.conn.close()


class _Shared(_Owned):
    """The in-memory database used by tests: one connection that stays open."""

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is None:
            self.conn.commit()
        else:
            self.conn.rollback()
