"""Shared helpers for the monitor tests: synthetic 1-minute data, a stub
strategy that fires deterministically, and a temporary hypotheses dir/ledger."""
from __future__ import annotations

import random
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Dict, List

from algotime.monitor.registry import LoadedStrategy, StrategyAdapter
from algotime.monitor.types import LONG, UNVALIDATED, Bar1m, MonitorSignal
from strategies.common import Bar


def minutes(d: date, start=time(9, 15), end=time(15, 29)) -> List[datetime]:
    t = datetime.combine(d, start)
    out = []
    while t.time() <= end:
        out.append(t)
        t += timedelta(minutes=1)
    return out


def gen_day(d: date, start_price: float, rng: random.Random, drift: float = 0.0, vol: float = 2.0,
            open_vol_mult: float = 1.0) -> List[Bar1m]:
    """Random-walk minutes; `open_vol_mult` makes the first 15 minutes noisier (a real open is)."""
    bars, px = [], start_price
    for ts in minutes(d):
        v = vol * (open_vol_mult if ts.time() < time(9, 30) else 1.0)
        o = px
        c = o + drift + rng.gauss(0, v)
        h = max(o, c) + abs(rng.gauss(0, v / 2))
        l = min(o, c) - abs(rng.gauss(0, v / 2))
        bars.append(Bar1m(ts, round(o, 2), round(h, 2), round(l, 2), round(c, 2), 0))
        px = c
    return bars


def trading_days(d0: date, n: int) -> List[date]:
    out, d = [], d0
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def gen_history(d0: date, n_days: int, seed: int = 7, start_price: float = 20000.0,
                drift_fn=None, open_vol_mult: float = 1.0) -> List[Bar1m]:
    rng = random.Random(seed)
    bars: List[Bar1m] = []
    px = start_price
    for i, d in enumerate(trading_days(d0, n_days)):
        drift = drift_fn(i, rng) if drift_fn else rng.choice([-0.6, -0.2, 0.0, 0.2, 0.6])
        day = gen_day(d, px, rng, drift=drift, open_vol_mult=open_vol_mult)
        bars.extend(day)
        px = day[-1].close + rng.gauss(0, 30)      # overnight gap
    return bars


class StubAdapter(StrategyAdapter):
    """Fires one signal per day at `fire_k` (bar index), direction LONG, stop 20 pts."""
    id, hypothesis, module_name = "stub", "STUB-1", "strategies.orbx_nifty"

    def __init__(self, fire_k: int = 4, stop_dist: float = 20.0, direction: str = LONG):
        super().__init__()
        self.fire_k, self.stop_dist, self.direction = fire_k, stop_dist, direction
        self.calls: List[int] = []

    def features(self, sessions):
        return {d: True for d in sessions}

    def new_day(self, trade_date):
        return {"fired": False}

    def on_bar(self, state, feats_today, bar: Bar, k: int):
        self.calls.append(k)
        if state["fired"] or k != self.fire_k:
            return None
        state["fired"] = True
        return MonitorSignal(strategy=self.id, hypothesis=self.hypothesis, status=self.status,
                             trade_date=bar.ts.date(), direction=self.direction,
                             signal_ts=bar.ts + timedelta(minutes=self.bar_minutes), bar_index=k,
                             signal_close=bar.close, entry_ref=bar.close, stop_dist=self.stop_dist, target_r=1.5,
                             be_trigger_r=1.0, time_exit=time(15, 15), atr=100.0, day_open=bar.open,
                             prev_close=bar.open, details={})


def stub_strategy(**kw) -> LoadedStrategy:
    ad = StubAdapter(**kw)
    ad.status = UNVALIDATED
    return LoadedStrategy(adapter=ad, status=UNVALIDATED, overrides={})


def write_ledger(tmp: Path, rows: Dict[str, str]) -> Path:
    """rows: {hypothesis id: status cell text}. Creates <ID>.md for each too."""
    hyp = tmp / "hypotheses"
    hyp.mkdir(parents=True, exist_ok=True)
    lines = ["# ledger", "", "| family | id | status | data | variants | verdict |", "|---|---|---|---|---|---|"]
    for hid, status in rows.items():
        lines.append(f"| fam | {hid} (spec) | {status} | none | 0 | - |")
        (hyp / f"{hid}.md").write_text(f"# Hypothesis {hid}\n\nStatus: {status}\n", encoding="utf-8")
    (hyp / "ledger.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return hyp


def mk_sig(**kw) -> MonitorSignal:
    base = dict(strategy="stub", hypothesis="STUB-1", status=UNVALIDATED, trade_date=date(2026, 3, 10),
                direction=LONG, signal_ts=datetime(2026, 3, 10, 9, 50), bar_index=6, signal_close=20000.0,
                entry_ref=20000.0, stop_dist=20.0, target_r=1.5, be_trigger_r=1.0, time_exit=time(15, 15),
                atr=100.0, day_open=20000.0, prev_close=20000.0, details={})
    base.update(kw)
    return MonitorSignal(**base)
