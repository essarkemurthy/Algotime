"""Shared value types for the monitor."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any, Dict, Optional, Tuple

from strategies.common import Bar  # the strategies' bar type (ts = bar OPEN, naive IST)

LONG, SHORT = "LONG", "SHORT"

# Strategy status tags, read from hypotheses/ledger.md (registry.ledger_status).
UNVALIDATED = "UNVALIDATED"
PASSED_GATES = "PASSED_GATES"
FAILED = "FAILED"


@dataclass(frozen=True)
class Bar1m:
    ts: datetime          # minute OPEN time, naive IST
    open: float
    high: float
    low: float
    close: float
    volume: int = 0


@dataclass(frozen=True)
class Bar5m:
    """A strategy-size bar built from 1-minute bars. `complete` is True only when
    every expected 1-minute bar of the bucket arrived; a bar with holes is still
    carried in the indicator series (that is what a resampled backtest would
    see) but no signal may fire on it."""
    bar: Bar
    expected: int
    present: int
    missing: Tuple[datetime, ...] = ()

    @property
    def complete(self) -> bool:
        return self.present == self.expected and not self.missing

    @property
    def ts(self) -> datetime:
        return self.bar.ts


@dataclass(frozen=True)
class MonitorSignal:
    """Strategy-neutral view of a module Signal, as the guards and the alert need it.

    `signal_ts` is the CLOSE time of the signal bar (what the module reports);
    `entry_ref` is the reference price for "entry at next bar open" (the signal
    bar's close: the real open is unknown when the alert goes out)."""
    strategy: str              # registry id, e.g. "orbx15"
    hypothesis: str            # ledger id, e.g. "ORBX-15"
    status: str                # UNVALIDATED | PASSED_GATES
    trade_date: date
    direction: str
    signal_ts: datetime
    bar_index: int             # k of the signal bar within the session (0-based)
    signal_close: float
    entry_ref: float
    stop_dist: float
    target_r: float
    be_trigger_r: Optional[float]
    time_exit: time
    atr: float
    day_open: float
    prev_close: float
    details: Dict[str, Any] = field(default_factory=dict)
    raw: Any = field(default=None, compare=False, repr=False)

    @property
    def sgn(self) -> float:
        return 1.0 if self.direction == LONG else -1.0

    @property
    def stop(self) -> float:
        return self.entry_ref - self.sgn * self.stop_dist

    @property
    def target(self) -> float:
        return self.entry_ref + self.sgn * self.stop_dist * self.target_r

    @property
    def gap_points(self) -> float:
        return self.day_open - self.prev_close

    def key(self) -> str:
        """Dedupe key: one alert per strategy per bar."""
        return f"{self.strategy}|{self.signal_ts:%Y-%m-%d %H:%M}"
