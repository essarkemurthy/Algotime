"""Outcome tracking after an Approve: entry at the open of the bar after the
signal bar, then the strategy's exit rule (stop / target / breakeven / time
exit) evaluated on 1-minute bars until it fires or 15:15, with MAE/MFE in index
points. R and the rupee figure are lot-equivalents of the index move, not
option P&L."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Callable, Dict, List, Optional

from .journal import Journal
from .types import Bar1m, MonitorSignal

log = logging.getLogger("monitor.tracker")


@dataclass
class Track:
    signal_id: int
    sig: MonitorSignal
    entry_ts: Optional[datetime] = None
    entry: Optional[float] = None
    stop: float = 0.0
    target: float = 0.0
    be_level: Optional[float] = None
    be_armed: bool = False
    stop_is_be: bool = False
    mae: float = 0.0
    mfe: float = 0.0
    last_close: Optional[float] = None
    last_ts: Optional[datetime] = None


class OutcomeTracker:
    def __init__(self, journal: Journal, notify: Callable[[str], None], lot: int) -> None:
        self.journal, self.notify, self.lot = journal, notify, lot
        self.pending: Dict[int, MonitorSignal] = {}
        self.active: Dict[int, Track] = {}
        self.bars_today: List[Bar1m] = []

    def register(self, signal_id: int, sig: MonitorSignal) -> None:
        self.pending[signal_id] = sig

    def activate(self, signal_id: int) -> bool:
        sig = self.pending.pop(signal_id, None)
        if sig is None or signal_id in self.active:
            return False
        tr = Track(signal_id=signal_id, sig=sig)
        self.active[signal_id] = tr
        # catch up on bars already seen (approval usually comes after the entry bar opened)
        self._feed(tr, [b for b in self.bars_today if b.ts >= sig.signal_ts])
        return True

    def on_1m(self, bars: List[Bar1m]) -> None:
        self.bars_today.extend(bars)
        for tr in list(self.active.values()):
            self._feed(tr, [b for b in bars if b.ts >= tr.sig.signal_ts])

    def reset_day(self) -> None:
        self.bars_today, self.pending, self.active = [], {}, {}

    def _feed(self, tr: Track, bars: List[Bar1m]) -> None:
        s = tr.sig
        sgn = s.sgn
        for b in bars:
            if tr.signal_id not in self.active:
                return
            if tr.entry is None:
                tr.entry_ts, tr.entry = b.ts, b.open
                tr.stop = b.open - sgn * s.stop_dist
                tr.target = b.open + sgn * s.stop_dist * s.target_r
                tr.be_level = (b.open + sgn * s.stop_dist * s.be_trigger_r) if s.be_trigger_r else None
            tr.last_close, tr.last_ts = b.close, b.ts
            if b.ts.time() >= s.time_exit:
                self._exit(tr, b.ts, b.open, "time")
                return
            if tr.be_armed and not tr.stop_is_be:
                tr.stop, tr.stop_is_be = tr.entry, True
            adverse = (tr.entry - b.low) if sgn > 0 else (b.high - tr.entry)
            favorable = (b.high - tr.entry) if sgn > 0 else (tr.entry - b.low)
            tr.mae, tr.mfe = max(tr.mae, adverse), max(tr.mfe, favorable)
            hit_stop = (b.low <= tr.stop) if sgn > 0 else (b.high >= tr.stop)
            hit_target = (b.high >= tr.target) if sgn > 0 else (b.low <= tr.target)
            if hit_stop:
                self._exit(tr, b.ts, tr.stop, "be_stop" if tr.stop_is_be else "stop")
                return
            if hit_target:
                self._exit(tr, b.ts, tr.target, "target")
                return
            if tr.be_level is not None and ((b.high >= tr.be_level) if sgn > 0 else (b.low <= tr.be_level)):
                tr.be_armed = True

    def _exit(self, tr: Track, ts: datetime, price: float, reason: str) -> None:
        s = tr.sig
        pts = (price - tr.entry) * s.sgn
        r = pts / s.stop_dist if s.stop_dist else 0.0
        inr = pts * self.lot
        self.journal.record_outcome(tr.signal_id, tr.entry_ts, tr.entry, ts, price, reason, round(r, 3),
                                    round(tr.mae, 2), round(tr.mfe, 2), round(inr, 2))
        self.active.pop(tr.signal_id, None)
        self.notify(f"Outcome #{tr.signal_id} {s.strategy.upper()} {s.direction}: {reason.upper()} @ {price:,.1f}"
                    f" ({pts:+.1f} pts, {r:+.2f}R, ₹{inr:+,.0f} lot-eq) | MAE {tr.mae:.1f} MFE {tr.mfe:.1f}"
                    f" | in {tr.entry_ts:%H:%M} out {ts:%H:%M}")

    def end_day(self, now: datetime) -> None:
        for tr in list(self.active.values()):
            if tr.entry is not None and tr.last_close is not None:
                self._exit(tr, tr.last_ts or now, tr.last_close, "eod")
            else:
                self.active.pop(tr.signal_id, None)
