"""
Rolling-state engine: keeps the strategy-size bar series (history + today),
recomputes the module's daily features on every completed bar, calls the
module's pure per-bar function once per bar, applies the guards, builds the
option suggestion and hands the alert to the notifier. Dedupes through the
journal (one alert per strategy per bar; a restart never re-alerts).
"""
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

import pandas as pd

from strategies.common import Bar, resample, split_sessions
from .config import MonitorConfig
from .feed import BarBuilder
from .guards import GuardContext, GuardResult, Guards
from .journal import Journal
from .levels import LevelMonitor
from .notify import Notifier, format_alert
from .options import ChainFetcher, Suggestion, build_suggestion, unavailable
from .registry import LoadedStrategy
from .tracker import OutcomeTracker
from .types import Bar1m, Bar5m, MonitorSignal

log = logging.getLogger("monitor.engine")

G_INCOMPLETE = "incomplete_bar"


@dataclass
class Outcome:
    """What the engine did with one module signal (for tests and replay logs)."""
    sig: MonitorSignal
    signal_id: int
    sent: bool
    guards: List[str] = field(default_factory=list)
    text: str = ""


class Engine:
    def __init__(self, cfg: MonitorConfig, strategies: List[LoadedStrategy], journal: Journal,
                 notifier: Notifier, clock: Callable[[], datetime], chain: Optional[ChainFetcher] = None,
                 levels: Optional[LevelMonitor] = None) -> None:
        self.cfg, self.strategies, self.journal, self.notifier, self.clock = cfg, strategies, journal, notifier, clock
        self.chain = chain
        self.lot = cfg.options.lot_size * cfg.inr_per_point       # rupees per point per lot-equivalent
        self.guards = Guards(cfg.guards, self.lot)
        self.tracker = OutcomeTracker(journal, notifier.info, self.lot)
        self.levels = levels or LevelMonitor(cfg.levels_enabled, notifier.info, cfg.symbol)
        self.sizes: Dict[int, List[LoadedStrategy]] = defaultdict(list)
        for s in strategies:
            self.sizes[s.adapter.bar_minutes].append(s)
        if not self.sizes:                 # levels/heartbeat-only mode: still build bars for the level monitor
            self.sizes[cfg.feed.bar_minutes] = []
        self.builders: Dict[int, BarBuilder] = {}
        self.sessions: Dict[int, Dict[date, List[Bar]]] = {n: {} for n in self.sizes}
        self.day_states: Dict[Tuple[str, date], Any] = {}
        self.today: Optional[date] = None
        self.restarted = False
        self.today_1m: List[Bar1m] = []
        self.outcomes: List[Outcome] = []
        self.incomplete_bars: List[Bar5m] = []
        self.paused = journal.get_state("paused", "0") == "1"
        self.last_poll_error: Optional[str] = None

    # ── lifecycle ────────────────────────────────────────────────────────────
    def load_history(self, bars_1m: List[Bar1m], exclude: Optional[date] = None) -> None:
        """Seed the strategy-size sessions from historical 1-minute bars (every
        session strictly before `exclude`, normally today)."""
        rows = [(b.ts, b.open, b.high, b.low, b.close, b.volume) for b in bars_1m if exclude is None or b.ts.date() != exclude]
        df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
        for n, strats in self.sizes.items():
            if not len(df):
                self.sessions[n] = {}
            elif strats:
                self.sessions[n] = strats[0].adapter.prepare(df)
            else:
                f = self.cfg.feed
                self.sessions[n] = split_sessions(resample(df, n, f.session_open, f.session_close), 1,
                                                  exclude_weekends=not self.cfg.is_crypto)
        log.info("history loaded: %s", {n: len(s) for n, s in self.sessions.items()})

    def start_day(self, d: date, restarted: bool = False) -> None:
        self.today, self.restarted = d, restarted
        self.today_1m = []
        f = self.cfg.feed
        self.builders = {n: BarBuilder(n, f.session_open, f.session_close, f.bucket_grace_seconds) for n in self.sizes}
        for n in self.sizes:
            self.sessions[n].pop(d, None)
        self.tracker.reset_day()
        # previous session's OHLC for the optional level alerts
        for n in sorted(self.sizes):
            prev_days = [x for x in self.sessions[n] if x < d]
            if prev_days:
                pb = self.sessions[n][max(prev_days)]
                self.levels.set_day(d, max(b.high for b in pb), min(b.low for b in pb), pb[-1].close)
                break

    def end_day(self, now: Optional[datetime] = None) -> None:
        now = now or self.clock()
        for n in sorted(self.builders):
            for b5 in self.builders[n].flush():
                self._on_bar(n, b5, now)
        self.tracker.end_day(now)
        self.restarted = False

    # ── bars ─────────────────────────────────────────────────────────────────
    def on_1m(self, bars: List[Bar1m], now: Optional[datetime] = None) -> List[Outcome]:
        now = now or self.clock()
        bars = sorted(bars, key=lambda b: b.ts)
        before = len(self.outcomes)
        if bars:
            self.today_1m.extend(bars)
        for n in sorted(self.builders):
            for b5 in self.builders[n].add(bars, now):
                self._on_bar(n, b5, now)
        if bars:
            self.tracker.on_1m(bars)
            quiet = now - timedelta(minutes=self.cfg.guards.stale_restart_minutes) if self.restarted else None
            self.levels.on_1m(bars, quiet_before=quiet)
        return self.outcomes[before:]

    def _on_bar(self, n: int, b5: Bar5m, now: datetime) -> None:
        d = self.today or b5.ts.date()
        series = self.sessions[n].setdefault(d, [])
        series.append(b5.bar)
        k = len(series) - 1
        if not b5.complete:
            self.incomplete_bars.append(b5)
            self.journal.add_event("incomplete_bar", f"{b5.ts:%H:%M} {n}m: {b5.present}/{b5.expected} minutes", now)
            log.warning("incomplete %dm bar %s: %d/%d minutes (missing %s) - no signal may fire on it",
                        n, b5.ts.strftime("%H:%M"), b5.present, b5.expected,
                        ",".join(m.strftime("%H:%M") for m in b5.missing))
        for ls in self.sizes[n]:
            ad = ls.adapter
            feats = ad.features(self.sessions[n])
            key = (ad.id, d)
            state = self.day_states.get(key)
            if state is None:
                state = self.day_states[key] = ad.new_day(d)
            try:
                sig = ad.on_bar(state, feats.get(d), b5.bar, k)
            except Exception as exc:                       # a module bug must not kill the monitor
                log.exception("%s on_bar failed: %s", ad.id, exc)
                continue
            if sig is not None:
                self._handle(ls, sig, b5, now)

    # ── signals ──────────────────────────────────────────────────────────────
    def _handle(self, ls: LoadedStrategy, sig: MonitorSignal, b5: Bar5m, now: datetime) -> None:
        if self.journal.has_key(sig.key()):
            log.info("duplicate %s - already journaled", sig.key())
            return
        d = sig.trade_date
        option: Optional[Suggestion] = None
        if self.cfg.options.enabled:
            option = self._suggest(sig, now)
        ctx = GuardContext(
            sig=sig, now=now, bar_minutes=ls.adapter.bar_minutes,
            alerts_today=len(self.journal.alerts_sent_on(d)), realised_inr=self.journal.realised_on(d),
            last_alert_ts=self.journal.last_alert_ts(d), last_exit_ts=self.journal.last_exit_ts(d),
            spread_max_loss_inr=(option.max_loss_inr if option and option.ok else None),
            paused=self.paused, restarted=self.restarted,
            min_bar_override=_int_or_none(ls.overrides.get("min_bar_index")))
        res: GuardResult = self.guards.evaluate(ctx)
        if not b5.complete:
            res.triggered.append(G_INCOMPLETE)
        text = format_alert(sig, option, res, self.lot, self.cfg.symbol)
        if res.triggered:
            sid = self.journal.record_signal(sig, now, res.triggered, option.as_dict() if option else None,
                                             "SUPPRESSED", False, text)
            log.info("suppressed %s %s %s: %s %s", sig.strategy, sig.direction, sig.signal_ts.strftime("%H:%M"),
                     ",".join(res.triggered), "; ".join(res.notes))
            self.outcomes.append(Outcome(sig, sid, False, list(res.triggered), text))
            return
        sid = self.journal.record_signal(sig, now, [], option.as_dict() if option else None, None, True, text)
        text = text.replace("Suppress if:", f"#{sid} | Suppress if:")
        mid = self.notifier.alert(text, sid)
        if mid:
            self.journal.set_message_id(sid, mid)
        self.tracker.register(sid, sig)
        log.info("ALERT #%d %s %s %s", sid, sig.strategy, sig.direction, sig.signal_ts.strftime("%H:%M"))
        self.outcomes.append(Outcome(sig, sid, True, [], text))

    def _suggest(self, sig: MonitorSignal, now: datetime) -> Suggestion:
        if self.chain is None:
            return unavailable(sig.direction, "no chain source")
        spot = self.today_1m[-1].close if self.today_1m else sig.signal_close
        try:
            quotes, expiry = self.chain.quotes(sig.direction, sig.trade_date)
        except Exception as exc:
            log.warning("option chain fetch failed: %s", exc)
            return unavailable(sig.direction, str(exc)[:80])
        return build_suggestion(sig.direction, spot, quotes, expiry, self.cfg.options, fetched_at=now, now=now)

    # ── operator actions ─────────────────────────────────────────────────────
    def decide(self, signal_id: int, decision: str, now: datetime) -> bool:
        ok = self.journal.set_decision(signal_id, decision, now)
        if ok and decision == "APPROVE":
            self.tracker.activate(signal_id)
        return ok

    def set_paused(self, paused: bool) -> None:
        self.paused = paused
        self.journal.set_state("paused", "1" if paused else "0")

    def status_text(self, now: datetime) -> str:
        d = now.date()
        sent = self.journal.alerts_sent_on(d)
        last = self.today_1m[-1].ts if self.today_1m else None
        strat = ", ".join(f"{s.id}[{s.status}]" for s in self.strategies) or "none"
        return (f"status {now:%H:%M}: {'PAUSED' if self.paused else 'active'} | strategies {strat}\n"
                f"last 1m bar {(last.strftime('%H:%M') if last else 'none')} | alerts today {len(sent)}"
                f" | realised \u20b9{self.journal.realised_on(d):,.0f} | tracking {len(self.tracker.active)}"
                f" | incomplete bars {len(self.incomplete_bars)}"
                + (f"\nlast feed error: {self.last_poll_error}" if self.last_poll_error else ""))

    def levels_text(self) -> str:
        return self.levels.text()


def _int_or_none(v: Optional[str]) -> Optional[int]:
    try:
        return int(v) if v is not None else None
    except ValueError:
        return None
