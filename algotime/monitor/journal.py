"""SQLite journal: every signal (sent or suppressed), the operator's decision,
tracked outcomes, reported P&L and runtime state. Stdlib only."""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from .types import MonitorSignal

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,                 -- when the monitor saw it
    trade_date TEXT NOT NULL,
    strategy TEXT NOT NULL,
    status TEXT NOT NULL,
    side TEXT NOT NULL,
    signal_ts TEXT NOT NULL,          -- close time of the signal bar
    bar_index INTEGER,
    entry_ref REAL, stop REAL, target REAL, risk_pts REAL,
    option_legs_json TEXT, spread REAL,
    guards_json TEXT,
    decision TEXT,                    -- NULL (awaiting) | APPROVE | REJECT | SNOOZE | SUPPRESSED
    decision_ts TEXT,
    alert_sent INTEGER NOT NULL DEFAULT 0,
    message_id TEXT,
    text TEXT,
    dedupe_key TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS outcomes (
    signal_id INTEGER PRIMARY KEY,
    entry_ts TEXT, entry_price REAL,
    exit_ts TEXT, exit_price REAL, exit_reason TEXT,
    R REAL, MAE_pts REAL, MFE_pts REAL, realised_inr REAL
);
CREATE TABLE IF NOT EXISTS pnl_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, trade_date TEXT, realised_inr REAL
);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, trade_date TEXT, kind TEXT, text TEXT
);
"""


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat(sep=" ", timespec="seconds") if dt else None


class Journal:
    def __init__(self, path: Union[str, Path] = ":memory:") -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = str(path)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # ── signals ──────────────────────────────────────────────────────────────
    def has_key(self, key: str) -> bool:
        return self.db.execute("SELECT 1 FROM signals WHERE dedupe_key=?", (key,)).fetchone() is not None

    def record_signal(self, sig: MonitorSignal, now: datetime, guards: List[str], option: Optional[dict],
                      decision: Optional[str], alert_sent: bool, text: str = "",
                      message_id: Optional[str] = None) -> int:
        cur = self.db.execute(
            "INSERT INTO signals (ts, trade_date, strategy, status, side, signal_ts, bar_index, entry_ref, stop,"
            " target, risk_pts, option_legs_json, spread, guards_json, decision, decision_ts, alert_sent,"
            " message_id, text, dedupe_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_iso(now), sig.trade_date.isoformat(), sig.strategy, sig.status, sig.direction, _iso(sig.signal_ts),
             sig.bar_index, sig.entry_ref, sig.stop, sig.target, sig.stop_dist,
             json.dumps(option) if option else None, (option or {}).get("spread_points"),
             json.dumps(guards), decision, _iso(now) if decision else None, int(alert_sent),
             message_id, text, sig.key()))
        self.db.commit()
        return int(cur.lastrowid)

    def set_decision(self, signal_id: int, decision: str, now: datetime) -> bool:
        cur = self.db.execute("UPDATE signals SET decision=?, decision_ts=? WHERE id=?",
                              (decision, _iso(now), signal_id))
        self.db.commit()
        return cur.rowcount > 0

    def set_message_id(self, signal_id: int, message_id: str) -> None:
        self.db.execute("UPDATE signals SET message_id=? WHERE id=?", (message_id, signal_id))
        self.db.commit()

    def signal(self, signal_id: int) -> Optional[sqlite3.Row]:
        return self.db.execute("SELECT * FROM signals WHERE id=?", (signal_id,)).fetchone()

    def signals_on(self, d: date) -> List[sqlite3.Row]:
        return self.db.execute("SELECT * FROM signals WHERE trade_date=? ORDER BY id", (d.isoformat(),)).fetchall()

    def alerts_sent_on(self, d: date) -> List[sqlite3.Row]:
        return self.db.execute("SELECT * FROM signals WHERE trade_date=? AND alert_sent=1 ORDER BY id",
                               (d.isoformat(),)).fetchall()

    def last_alert_ts(self, d: date) -> Optional[datetime]:
        r = self.db.execute("SELECT signal_ts FROM signals WHERE trade_date=? AND alert_sent=1 "
                            "ORDER BY signal_ts DESC LIMIT 1", (d.isoformat(),)).fetchone()
        return datetime.fromisoformat(r[0]) if r else None

    def approved_without_outcome(self, d: date) -> List[sqlite3.Row]:
        return self.db.execute(
            "SELECT s.* FROM signals s LEFT JOIN outcomes o ON o.signal_id = s.id "
            "WHERE s.trade_date=? AND s.decision='APPROVE' AND o.signal_id IS NULL ORDER BY s.id",
            (d.isoformat(),)).fetchall()

    # ── outcomes ─────────────────────────────────────────────────────────────
    def record_outcome(self, signal_id: int, entry_ts: datetime, entry_price: float, exit_ts: datetime,
                       exit_price: float, exit_reason: str, r: float, mae: float, mfe: float,
                       realised_inr: float) -> None:
        self.db.execute("INSERT OR REPLACE INTO outcomes VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (signal_id, _iso(entry_ts), entry_price, _iso(exit_ts), exit_price, exit_reason,
                         r, mae, mfe, realised_inr))
        self.db.commit()

    def outcomes_on(self, d: date) -> List[sqlite3.Row]:
        return self.db.execute(
            "SELECT o.*, s.strategy, s.side FROM outcomes o JOIN signals s ON s.id=o.signal_id "
            "WHERE s.trade_date=? ORDER BY o.signal_id", (d.isoformat(),)).fetchall()

    def last_exit_ts(self, d: date) -> Optional[datetime]:
        r = self.db.execute("SELECT o.exit_ts FROM outcomes o JOIN signals s ON s.id=o.signal_id "
                            "WHERE s.trade_date=? ORDER BY o.exit_ts DESC LIMIT 1", (d.isoformat(),)).fetchone()
        return datetime.fromisoformat(r[0]) if r and r[0] else None

    # ── P&L ──────────────────────────────────────────────────────────────────
    def add_pnl_report(self, d: date, realised_inr: float, now: datetime) -> None:
        self.db.execute("INSERT INTO pnl_reports (ts, trade_date, realised_inr) VALUES (?,?,?)",
                        (_iso(now), d.isoformat(), realised_inr))
        self.db.commit()

    def realised_on(self, d: date) -> float:
        """The operator's latest /pnl report for the day wins; otherwise the sum of
        tracked outcomes (index points x lot, i.e. a lot-equivalent, not option P&L)."""
        r = self.db.execute("SELECT realised_inr FROM pnl_reports WHERE trade_date=? ORDER BY id DESC LIMIT 1",
                            (d.isoformat(),)).fetchone()
        if r is not None:
            return float(r[0])
        r = self.db.execute("SELECT COALESCE(SUM(o.realised_inr), 0) FROM outcomes o JOIN signals s "
                            "ON s.id=o.signal_id WHERE s.trade_date=?", (d.isoformat(),)).fetchone()
        return float(r[0] or 0.0)

    # ── state / events ───────────────────────────────────────────────────────
    def get_state(self, key: str, default: Optional[str] = None) -> Optional[str]:
        r = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return r[0] if r else default

    def set_state(self, key: str, value: Any) -> None:
        self.db.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?,?)", (key, str(value)))
        self.db.commit()

    def add_event(self, kind: str, text: str, now: datetime) -> None:
        self.db.execute("INSERT INTO events (ts, trade_date, kind, text) VALUES (?,?,?,?)",
                        (_iso(now), now.date().isoformat(), kind, text))
        self.db.commit()

    def events_on(self, d: date, kind: Optional[str] = None) -> List[sqlite3.Row]:
        if kind:
            return self.db.execute("SELECT * FROM events WHERE trade_date=? AND kind=? ORDER BY id",
                                   (d.isoformat(), kind)).fetchall()
        return self.db.execute("SELECT * FROM events WHERE trade_date=? ORDER BY id", (d.isoformat(),)).fetchall()

    # ── reports ──────────────────────────────────────────────────────────────
    def weekly_rows(self, d0: date, d1: date) -> Dict[str, Any]:
        sigs = self.db.execute("SELECT * FROM signals WHERE trade_date BETWEEN ? AND ? ORDER BY id",
                               (d0.isoformat(), d1.isoformat())).fetchall()
        outs = self.db.execute("SELECT o.*, s.strategy FROM outcomes o JOIN signals s ON s.id=o.signal_id "
                               "WHERE s.trade_date BETWEEN ? AND ?", (d0.isoformat(), d1.isoformat())).fetchall()
        return {"signals": [dict(r) for r in sigs], "outcomes": [dict(r) for r in outs]}
