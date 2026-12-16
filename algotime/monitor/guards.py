"""Alert guards. Every threshold comes from config.yaml (GuardConfig). A
triggered guard suppresses the alert and is written to the journal and the log;
the daily summary lists suppressed signals and why."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import List, Optional

from .config import GuardConfig
from .types import MonitorSignal

G_PAUSED = "paused"
G_DAILY_LOSS = "daily_loss_limit"
G_MAX_ALERTS = "max_alerts_per_day"
G_CUTOFF = "cutoff"
G_FIRST_BARS = "first_bars"
G_RISK = "risk_cap"
G_GAP = "gap"
G_COOLDOWN = "cooldown"
G_STALE = "stale_restart"
ALL_GUARDS = (G_PAUSED, G_DAILY_LOSS, G_MAX_ALERTS, G_CUTOFF, G_FIRST_BARS, G_RISK, G_GAP, G_COOLDOWN, G_STALE)


@dataclass
class GuardContext:
    sig: MonitorSignal
    now: datetime
    bar_minutes: int
    alerts_today: int = 0
    realised_inr: float = 0.0
    last_alert_ts: Optional[datetime] = None      # close time of the last alerted bar today
    last_exit_ts: Optional[datetime] = None       # exit time of the last tracked outcome today
    spread_max_loss_inr: Optional[float] = None   # from the option suggestion, when quotes exist
    paused: bool = False
    min_bar_override: Optional[int] = None        # from the hypothesis file (monitor.min_bar_index)
    restarted: bool = False                       # signal found while rebuilding after a restart


@dataclass
class GuardResult:
    triggered: List[str] = field(default_factory=list)
    risk_inr: float = 0.0
    notes: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.triggered


class Guards:
    def __init__(self, cfg: GuardConfig, lot_size: int) -> None:
        self.cfg, self.lot = cfg, lot_size

    def index_risk_inr(self, sig: MonitorSignal) -> float:
        """Stop distance x one lot of the index: the lot-equivalent risk."""
        return sig.stop_dist * self.lot

    def evaluate(self, ctx: GuardContext) -> GuardResult:
        c, s = self.cfg, ctx.sig
        res = GuardResult()
        if ctx.paused:
            res.triggered.append(G_PAUSED)
        if ctx.realised_inr <= -abs(c.daily_loss_limit_inr):
            res.triggered.append(G_DAILY_LOSS)
            res.notes.append(f"realised {ctx.realised_inr:,.0f} <= -{c.daily_loss_limit_inr:,.0f}")
        if ctx.alerts_today >= c.max_alerts_per_day:
            res.triggered.append(G_MAX_ALERTS)
        if s.signal_ts.time() > c.cutoff:
            res.triggered.append(G_CUTOFF)
        min_bar = c.min_bar_index if ctx.min_bar_override is None else ctx.min_bar_override
        if s.bar_index < min_bar:
            res.triggered.append(G_FIRST_BARS)
        risk = self.index_risk_inr(s)
        if ctx.spread_max_loss_inr is not None:
            risk = max(risk, ctx.spread_max_loss_inr)
        res.risk_inr = risk
        if risk > c.risk_cap_inr:
            res.triggered.append(G_RISK)
            res.notes.append(f"risk {risk:,.0f} > cap {c.risk_cap_inr:,.0f}")
        if s.atr > 0 and abs(s.gap_points) > c.gap_atr_max * s.atr:
            res.triggered.append(G_GAP)
            res.notes.append(f"|gap| {abs(s.gap_points):.1f} > {c.gap_atr_max:g} x ATR {s.atr:.1f}")
        window = timedelta(minutes=c.cooldown_bars * ctx.bar_minutes)
        for ref in (ctx.last_alert_ts, ctx.last_exit_ts):
            if ref is not None and timedelta(0) <= (s.signal_ts - ref) < window:
                res.triggered.append(G_COOLDOWN)
                break
        if ctx.restarted and (ctx.now - s.signal_ts) > timedelta(minutes=c.stale_restart_minutes):
            res.triggered.append(G_STALE)
        return res
