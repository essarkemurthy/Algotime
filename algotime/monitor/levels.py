"""Optional level-cross alerts (off by default): session VWAP, previous-day
high/low, floor pivot P/R1/S1 and the CPR edges. One message per level per day.
The index has no volume, so "VWAP" is the cumulative mean of the typical price,
the same stand-in the dashboard uses."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional

from strategies.pcl_nifty import pivot_levels
from .types import Bar1m


class LevelMonitor:
    def __init__(self, enabled: bool, notify: Callable[[str], None], symbol: str = "NIFTY") -> None:
        self.enabled, self.notify, self.symbol = enabled, notify, symbol
        self.levels: Dict[str, float] = {}
        self.fired: set = set()
        self._tp_sum = 0.0
        self._n = 0
        self._prev_close: Optional[float] = None
        self.day: Optional[date] = None

    def set_day(self, d: date, prev_high: float, prev_low: float, prev_close: float) -> None:
        pv = pivot_levels(prev_high, prev_low, prev_close)
        self.levels = {"PDH": prev_high, "PDL": prev_low, "P": pv["P"], "R1": pv["R1"], "S1": pv["S1"],
                       "CPR top": pv["CPR_TOP"], "CPR bottom": pv["CPR_BOTTOM"]}
        self.fired, self._tp_sum, self._n, self._prev_close, self.day = set(), 0.0, 0, None, d

    @property
    def vwap(self) -> Optional[float]:
        return self._tp_sum / self._n if self._n else None

    def on_1m(self, bars: List[Bar1m], quiet_before: Optional[datetime] = None) -> List[str]:
        """Feed 1-minute bars. Crossings on bars older than `quiet_before` (a
        restart rebuilding the day) are marked fired but not announced."""
        out: List[str] = []
        for b in bars:
            self._tp_sum += (b.high + b.low + b.close) / 3.0
            self._n += 1
            if self._prev_close is not None and self.enabled:
                lv = dict(self.levels)
                if self.vwap is not None:
                    lv["VWAP"] = self.vwap
                for name, level in lv.items():
                    if name in self.fired:
                        continue
                    if (self._prev_close - level) * (b.close - level) < 0:
                        side = "above" if b.close > level else "below"
                        msg = f"LEVEL {b.ts:%H:%M}: {self.symbol} crossed {side} {name} {level:,.1f} (close {b.close:,.1f})"
                        self.fired.add(name)
                        if quiet_before is not None and b.ts < quiet_before:
                            continue
                        out.append(msg)
                        self.notify(msg)
            self._prev_close = b.close
        return out

    def text(self) -> str:
        if not self.levels:
            return "Levels: not set yet (need the previous session)."
        lines = [f"Levels for {self.day:%d-%b}:"]
        lv = dict(self.levels)
        if self.vwap is not None:
            lv["VWAP"] = self.vwap
        for name, level in sorted(lv.items(), key=lambda kv: -kv[1]):
            lines.append(f"  {name:<10} {level:,.1f}{'  (crossed)' if name in self.fired else ''}")
        return "\n".join(lines)
