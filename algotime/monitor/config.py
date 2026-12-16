"""config.yaml loader. Everything a guard or the option builder compares against
lives here so nothing is hard-coded in the modules; secrets stay in .env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from datetime import date, time
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

ROOT = Path(__file__).resolve().parents[2]


def _time(v: Any, default: time) -> time:
    if v is None:
        return default
    if isinstance(v, time):
        return v
    h, m = str(v).split(":")[:2]
    if int(h) >= 24:                      # "24:00": a market that never closes (crypto)
        return time.max
    return time(int(h), int(m))


def _dates(vals: Optional[List[Any]]) -> List[date]:
    out: List[date] = []
    for v in vals or []:
        out.append(v if isinstance(v, date) else date.fromisoformat(str(v)))
    return out


@dataclass
class GuardConfig:
    daily_loss_limit_inr: float = 3750.0
    max_alerts_per_day: int = 2
    cutoff: time = time(14, 0)              # no alerts whose bar closes after this
    min_bar_index: int = 3                  # none in the first N bars unless the hypothesis says otherwise
    risk_cap_inr: float = 2300.0
    gap_atr_max: float = 1.0                # no alerts when |gap| > this x ATR(14)
    cooldown_bars: int = 3
    stale_restart_minutes: int = 10         # after a restart, signals older than this are journaled, not sent


@dataclass
class OptionConfig:
    enabled: bool = True
    lot_size: int = 65
    strike_step: int = 50
    width: int = 150                        # ATM +/- width for the short leg
    premium_stop_pct: float = 0.40
    wide_spread_pct: float = 0.03           # flag when bid-ask > 3% of the premium
    stale_seconds: int = 90                 # flag quotes fetched longer ago than this
    min_sessions_to_expiry: int = 1         # on expiry day use the next weekly


@dataclass
class FeedConfig:
    poll_seconds: int = 30
    bar_minutes: int = 5
    session_open: time = time(9, 15)
    session_close: time = time(15, 30)
    warmup_sessions: int = 60               # history sessions to seed indicators
    stall_minutes: int = 3
    backoff_seconds: List[int] = field(default_factory=lambda: [30, 60, 120, 300])
    bucket_grace_seconds: int = 90          # how long to wait for a late 1m bar before closing a bucket


@dataclass
class MonitorConfig:
    market: str = "nse"                     # nse | crypto (24x7 sessions, one per IST calendar day)
    symbol: str = "NIFTY"
    exchange: str = "NSE"                   # NSE (Breeze) | DELTA (Delta Exchange India, read-only REST)
    inr_per_point: float = 1.0              # rupees per index point per lot-equivalent (crypto: contract value x USDINR)
    strategies: List[str] = field(default_factory=list)
    holidays: List[date] = field(default_factory=list)
    journal_path: str = "data/monitor_journal.sqlite"
    log_path: str = "logs/monitor.log"
    heartbeat_minutes: int = 30
    summary_time: time = time(15, 35)
    levels_enabled: bool = False
    hypotheses_dir: str = "hypotheses"
    ledger_path: str = "hypotheses/ledger.md"
    guards: GuardConfig = field(default_factory=GuardConfig)
    options: OptionConfig = field(default_factory=OptionConfig)
    feed: FeedConfig = field(default_factory=FeedConfig)
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    @property
    def journal_file(self) -> Path:
        p = Path(self.journal_path)
        return p if p.is_absolute() else ROOT / p

    @property
    def is_crypto(self) -> bool:
        return self.market.lower() == "crypto"

    @property
    def calendar(self):
        from .calendar import MarketCalendar
        return MarketCalendar(self.market.lower(), tuple(self.holidays), self.feed.session_open,
                              self.feed.session_close, self.summary_time)


def _fill(dc_type, data: Dict[str, Any]):
    kwargs = {}
    for f in fields(dc_type):
        if f.name not in data:
            continue
        v = data[f.name]
        if f.type in ("time",) or isinstance(getattr(dc_type(), f.name, None), time):
            v = _time(v, getattr(dc_type(), f.name))
        kwargs[f.name] = v
    return dc_type(**kwargs)


def load_config(path: Optional[str] = None, env: Optional[Dict[str, str]] = None) -> MonitorConfig:
    data: Dict[str, Any] = {}
    if path:
        with open(path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    env = dict(os.environ if env is None else env)
    cfg = _fill(MonitorConfig, {k: v for k, v in data.items()
                                if k not in ("guards", "options", "feed", "holidays")})
    cfg.holidays = _dates(data.get("holidays"))
    cfg.guards = _fill(GuardConfig, data.get("guards") or {})
    cfg.options = _fill(OptionConfig, data.get("options") or {})
    cfg.feed = _fill(FeedConfig, data.get("feed") or {})
    cfg.market = str(cfg.market).lower()
    if cfg.market not in ("nse", "crypto"):
        raise ValueError(f"market must be nse or crypto, got {cfg.market!r}")
    cfg.exchange = str(cfg.exchange).upper()
    cfg.telegram_bot_token = env.get("TELEGRAM_BOT_TOKEN", "")
    cfg.telegram_chat_id = env.get("TELEGRAM_CHAT_ID", "")
    return cfg
