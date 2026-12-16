"""
Strategy registry and ledger gating.

A strategy may be loaded only if it has `hypotheses/<ID>.md` and a row in
`hypotheses/ledger.md`. Its status is read from that row: FAILED refuses to
load, PASSED_GATES and UNVALIDATED load and tag every alert. Nothing here changes
or loosens a gate.

The signal logic is NOT re-implemented: each adapter calls the module's own
pure per-bar function (`DayState.on_bar` / `find_signal`) and only translates
the module's Signal into the strategy-neutral MonitorSignal the guards need.
"""
from __future__ import annotations

import importlib
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from strategies.common import Bar
from .config import ROOT
from .types import FAILED, PASSED_GATES, UNVALIDATED, MonitorSignal


class StrategyRefused(Exception):
    """Raised when a strategy may not be loaded (FAILED, unregistered, no hypothesis file)."""


# ── ledger ────────────────────────────────────────────────────────────────────

def _status_word(cell: str) -> str:
    c = cell.upper()
    if "FAIL" in c:
        return FAILED
    if "PASS" in c:
        return PASSED_GATES
    return UNVALIDATED


def ledger_rows(ledger_path: Path) -> Dict[str, str]:
    """{hypothesis id: status} from the markdown tables in ledger.md. The id is
    the leading token of the `id` cell (e.g. 'ORBX-15 (2026-11-26): ...' -> 'ORBX-15')."""
    out: Dict[str, str] = {}
    if not ledger_path.exists():
        return out
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s.startswith("|"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if len(cells) < 3 or cells[0].lower() in ("family", "") or set(cells[0]) <= set("-: "):
            continue
        m = re.match(r"([A-Za-z0-9][A-Za-z0-9\-_]*)", cells[1])
        if not m:
            continue
        out[m.group(1).upper()] = _status_word(cells[2])
    return out


def ledger_status(hypothesis: str, ledger_path: Path) -> Optional[str]:
    return ledger_rows(ledger_path).get(hypothesis.upper())


def hypothesis_overrides(path: Path) -> Dict[str, str]:
    """`monitor.<key>: <value>` lines in a hypothesis file, e.g. `monitor.min_bar_index: 0`
    lets a strategy alert inside the first three bars of the session."""
    out: Dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\s*[-*]?\s*monitor\.([a-z_]+)\s*:\s*(.+?)\s*$", line, re.I)
        if m:
            out[m.group(1).lower()] = m.group(2)
    return out


# ── adapters ──────────────────────────────────────────────────────────────────

class StrategyAdapter:
    """Base: subclasses bind one strategy module. `features` and `on_bar` call the
    module's own functions; the engine owns the rolling sessions."""
    id: str = ""
    hypothesis: str = ""
    module_name: str = ""
    alerts_per_day: int = 1

    def __init__(self, params: Any = None) -> None:
        self.module = importlib.import_module(self.module_name)
        self.params = params if params is not None else self.module.Params()
        self.bar_minutes: int = self.params.bar_minutes
        self.status: str = UNVALIDATED

    def prepare(self, df_1m: pd.DataFrame) -> Dict[date, List[Bar]]:
        return self.module.prepare(df_1m, self.params)

    def features(self, sessions: Dict[date, List[Bar]]) -> Dict[date, Any]:
        return self.module.daily_features(sessions, self.params)

    def new_day(self, trade_date: date) -> Any:
        raise NotImplementedError

    def on_bar(self, state: Any, feats_today: Any, bar: Bar, k: int) -> Optional[MonitorSignal]:
        raise NotImplementedError

    def _mk(self, sig: Any, k: int, *, stop_dist: float, target_r: float, be_trigger_r: Optional[float],
            details: Dict[str, Any]) -> MonitorSignal:
        p = self.params
        return MonitorSignal(strategy=self.id, hypothesis=self.hypothesis, status=self.status,
                             trade_date=sig.trade_date, direction=sig.direction, signal_ts=sig.signal_ts,
                             bar_index=k, signal_close=sig.signal_close, entry_ref=sig.signal_close,
                             stop_dist=stop_dist, target_r=target_r, be_trigger_r=be_trigger_r,
                             time_exit=p.time_exit, atr=sig.atr, day_open=sig.day_open,
                             prev_close=sig.prev_close, details=details, raw=sig)


class OrbxAdapter(StrategyAdapter):
    id, hypothesis, module_name = "orbx15", "ORBX-15", "strategies.orbx_nifty"

    def new_day(self, trade_date: date) -> Any:
        return self.module.DayState(trade_date, None, self.params)

    def on_bar(self, state, feats_today, bar, k):
        state.feats = feats_today        # recomputed through bar k; earlier values never change (Wilder is causal)
        sig = state.on_bar(bar, k)
        if sig is None:
            return None
        return self._mk(sig, k, stop_dist=sig.stop_dist, target_r=self.params.target_r,
                        be_trigger_r=self.params.be_trigger_r,
                        details={"or_high": sig.or_high, "or_low": sig.or_low, "adx": sig.adx, "rsi": sig.rsi})


class OrbCprAdapter(StrategyAdapter):
    id, hypothesis, module_name = "orb_cpr15", "ORB-CPR-15", "strategies.orb_cpr_nifty"

    def prepare(self, df_1m):
        S = self.module
        return S.split_sessions(S.resample_5m(df_1m, self.params), self.params)

    def new_day(self, trade_date: date) -> Any:
        return self.module.DayState(trade_date, None, self.params)

    def on_bar(self, state, feats_today, bar, k):
        state.feats = feats_today
        sig = state.on_bar(bar)
        if sig is None:
            return None
        return self._mk(sig, k, stop_dist=sig.stop_dist, target_r=self.params.target_r,
                        be_trigger_r=self.params.be_trigger_r,
                        details={"or_high": sig.or_high, "or_low": sig.or_low, "cpr_top": sig.cpr_top,
                                 "cpr_bottom": sig.cpr_bottom, "cpr_width_pct": sig.cpr_width_pct})


class _PclState:
    def __init__(self) -> None:
        self.day_open = None
        self.day_type = None
        self.or_range = None
        self.prev: Optional[Bar] = None
        self.fired = 0
        self.plan_skips: Counter = Counter()


class PclAdapter(StrategyAdapter):
    """PCL-15 fires on `find_signal`, the same function `simulate_day` calls. The
    backtest re-arms after a trade's exit bar; the monitor reports the first
    setup of the day only (re-entry depends on an exit the monitor does not
    simulate). Stop/targets come from `plan_levels` with the signal close as the
    entry proxy (the backtest uses the next bar's open)."""
    id, hypothesis, module_name = "pcl15", "PCL-15", "strategies.pcl_nifty"

    def new_day(self, trade_date: date) -> Any:
        return _PclState()

    def on_bar(self, state: _PclState, f, bar, k):
        P, p = self.module, self.params
        if f is None:
            return None
        if k == 0 or state.day_open is None:
            state.day_open = bar.open
            state.day_type = P.day_type_of(bar.open, bar, f, p)
            state.or_range = bar.high - bar.low
            state.prev = bar
            return None
        prev, state.prev = state.prev, bar
        t_close = bar.close_time(p.bar_minutes)
        if t_close > p.signal_end or t_close <= p.signal_start or state.fired >= self.alerts_per_day:
            return None
        sig = P.find_signal(bar, prev, k, state.day_type, f, p, state.day_open, state.or_range)
        if sig is None:
            return None
        plan, why = P.plan_levels(sig, bar.close, f, p)
        if plan is None:
            state.plan_skips[why] += 1
            return None
        stop, risk, t1, t2 = plan
        state.fired += 1
        return self._mk(sig, k, stop_dist=risk, target_r=abs(t2 - bar.close) / risk, be_trigger_r=None,
                        details={"level": sig.level, "level_type": sig.level_type, "day_type": sig.day_type,
                                 "t1": t1, "t2": t2, "adx": sig.adx, "rsi": sig.rsi})


ADAPTERS: Dict[str, type] = {a.id: a for a in (OrbxAdapter, OrbCprAdapter, PclAdapter)}


@dataclass
class LoadedStrategy:
    adapter: StrategyAdapter
    status: str
    overrides: Dict[str, str]

    @property
    def id(self) -> str:
        return self.adapter.id


def load_strategy(name: str, hypotheses_dir: Path = ROOT / "hypotheses",
                  ledger_path: Path = ROOT / "hypotheses" / "ledger.md", params: Any = None) -> LoadedStrategy:
    key = name.lower().replace("-", "_")
    if key not in ADAPTERS:
        raise StrategyRefused(f"{name}: not in the registry ({', '.join(sorted(ADAPTERS))})")
    adapter: StrategyAdapter = ADAPTERS[key](params)
    hyp_file = Path(hypotheses_dir) / f"{adapter.hypothesis}.md"
    if not hyp_file.exists():
        raise StrategyRefused(f"{name}: no hypothesis file {hyp_file}")
    status = ledger_status(adapter.hypothesis, Path(ledger_path))
    if status is None:
        raise StrategyRefused(f"{name}: {adapter.hypothesis} has no row in {ledger_path}")
    if status == FAILED:
        raise StrategyRefused(f"{name}: {adapter.hypothesis} is FAILED in the ledger; it may not be loaded for alerts")
    adapter.status = status
    return LoadedStrategy(adapter=adapter, status=status, overrides=hypothesis_overrides(hyp_file))
