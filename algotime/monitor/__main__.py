"""
python -m algotime.monitor --strategy orbx15 [--strategy pcl15] --config config.yaml [--dry-run]
python -m algotime.monitor --config config.btc.yaml --dry-run          # Bitcoin provision, levels only

Live loop: on trading days connect to the feed (NSE: Breeze with an explicit
login, SESSION EXPIRED goes to Telegram when the token is dead; crypto: Delta
Exchange India read-only REST, the API key is probed once), seed indicators
from history, rebuild today's bars, then poll 1-minute bars every 30 s during
the session, feed completed strategy bars to the engine, track approved
outcomes, heartbeat, and send the daily summary. Restart-safe: signals already
in the journal are never re-alerted; signals found while rebuilding that are
older than guards.stale_restart_minutes are journaled as suppressed.

A 24x7 market (market: crypto) has one session per IST calendar day; the day
rolls over at midnight and the summary for it goes out at summary_time the
next morning.
"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import sys
import time as _time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import List, Optional

from .config import ROOT, MonitorConfig, load_config
from .engine import Engine
from .feed import AuthError, BreezeSource, DbHistory, Poller
from .health import Health
from .journal import Journal
from .notify import CommandRouter, LogTransport, Notifier, TelegramTransport
from .options import ChainFetcher
from .registry import StrategyRefused, load_strategy

log = logging.getLogger("monitor")


def setup_logging(path: str, verbose: bool = False) -> None:
    p = Path(path) if Path(path).is_absolute() else ROOT / path
    p.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s - %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fh = logging.handlers.RotatingFileHandler(p, maxBytes=5_000_000, backupCount=7, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    for noisy in ("urllib3", "breeze_connect", "APILogger"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def load_strategies(names: List[str], cfg: MonitorConfig):
    out = []
    for n in names:
        try:
            ls = load_strategy(n, ROOT / cfg.hypotheses_dir, ROOT / cfg.ledger_path)
        except StrategyRefused as exc:
            log.error("REFUSED %s", exc)
            continue
        log.info("loaded %s (%s) status=%s bar=%dm overrides=%s", ls.id, ls.adapter.hypothesis, ls.status,
                 ls.adapter.bar_minutes, ls.overrides or "-")
        out.append(ls)
    return out


def warmup_window(today: date, sessions: int, continuous: bool = False) -> date:
    if continuous:
        return today - timedelta(days=sessions + 1)
    return today - timedelta(days=int(sessions * 7 / 5) + 10)


def make_source(cfg: MonitorConfig):
    """The feed for this config: Breeze for NSE, the read-only Delta client for crypto."""
    if cfg.is_crypto or cfg.exchange == "DELTA":
        from .delta import DeltaSource
        return DeltaSource(cfg.symbol, cfg.exchange)
    return BreezeSource(cfg.symbol, cfg.exchange)


class LiveRunner:
    def __init__(self, cfg: MonitorConfig, strategies, dry_run: bool, history: str) -> None:
        self.cfg, self.dry = cfg, dry_run
        self.cal = cfg.calendar
        self.clock = datetime.now
        self.journal = Journal(cfg.journal_file)
        if dry_run or not cfg.telegram_bot_token:
            if not dry_run:
                log.warning("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set: alerts go to the log only")
            self.transport = LogTransport()
        else:
            self.transport = TelegramTransport(cfg.telegram_bot_token, cfg.telegram_chat_id)
        self.notifier = Notifier(self.transport)
        self.source = make_source(cfg)
        chain = ChainFetcher(self.source.fetch_chain, cfg.options, cfg.holidays) if cfg.options.enabled else None
        self.engine = Engine(cfg, strategies, self.journal, self.notifier, self.clock, chain=chain)
        self.poller = Poller(self.source, cfg.feed, self.clock)
        self.router = CommandRouter(self.engine, self.notifier, self.clock)
        self.health = Health(cfg, self.journal, self.notifier.info)
        self.history = history
        self.day: Optional[date] = None
        self.day_ended = False
        self.session_alerted_for: Optional[date] = None
        self.next_connect_try: Optional[datetime] = None

    # ── pieces ───────────────────────────────────────────────────────────────
    def _drop_session(self) -> None:
        if hasattr(self.source, "_api"):
            self.source._api = None
        elif hasattr(self.source, "_connected"):
            self.source._connected = False

    def connect(self) -> bool:
        now = self.clock()
        if self.next_connect_try and now < self.next_connect_try:
            return False
        try:
            acct = self.source.connect()
            log.info("%s session OK (%s)", self.cfg.exchange, acct)
            self.next_connect_try = None
            return True
        except AuthError as exc:
            log.error("%s login failed: %s", self.cfg.exchange, exc)
            if self.session_alerted_for != now.date():
                self.session_alerted_for = now.date()
                if self.cfg.is_crypto:
                    hint = ("Check DELTA_API_KEY / DELTA_API_SECRET in .env (read permission, IP whitelist, "
                            f"{self.source.LOGIN_URL})")
                else:
                    hint = f"Paste today's token ({BreezeSource.LOGIN_URL}) into .env"
                self.notifier.info(f"SESSION EXPIRED {now:%H:%M}: {exc}\n{hint}; the monitor retries every 2 minutes.")
            self.next_connect_try = now + timedelta(minutes=2)
            return False
        except Exception as exc:
            log.error("%s connect failed: %s", self.cfg.exchange, exc)
            self.next_connect_try = now + timedelta(minutes=2)
            return False

    def bootstrap(self, today: date) -> None:
        d0 = warmup_window(today, self.cfg.feed.warmup_sessions, self.cal.continuous)
        bars = []
        if self.history == "db" and os.environ.get("DB_URL") and not self.cfg.is_crypto:
            try:
                bars = DbHistory(os.environ["DB_URL"]).candles(self.cfg.symbol, d0, today - timedelta(days=1))
                log.info("history from DB candles: %d bars from %s", len(bars), d0)
            except Exception as exc:
                log.warning("DB history failed (%s); falling back to the feed", exc)
        if not bars:
            bars = self.source.fetch_1m(self.cal.session_open(d0), self.cal.session_open(today))
            log.info("history from %s: %d bars from %s", self.cfg.exchange, len(bars), d0)
        self.engine.load_history(bars, exclude=today)
        now = self.clock()
        restarted = now > self.cal.session_open(today) + timedelta(minutes=2)
        self.engine.start_day(today, restarted=restarted)
        self.poller.reset_day()
        self.health.signals_today = 0
        if restarted:
            log.info("mid-session start: rebuilding today's bars (no re-alert for journaled signals)")
            res = self.poller.poll(today)
            if res.bars:
                self.engine.on_1m(res.bars, now)
            self.engine.restarted = False

    def handle_updates(self) -> None:
        try:
            for u in self.transport.updates():
                self.router.handle(u)
            self.router.tick()
        except Exception as exc:
            log.warning("telegram update handling failed: %s", exc)

    def _end_day(self, now: datetime) -> None:
        if self.day is not None and not self.day_ended:
            self.engine.end_day(now)
            self.day_ended = True

    # ── main loop ────────────────────────────────────────────────────────────
    def run(self) -> int:
        cal = self.cal
        log.info("monitor up: market=%s %s/%s strategies=%s levels=%s dry_run=%s journal=%s", self.cfg.market,
                 self.cfg.exchange, self.cfg.symbol, [s.id for s in self.engine.strategies] or "none",
                 self.cfg.levels_enabled, self.dry, self.journal.path)
        while True:
            now = self.clock()
            today = now.date()
            if self.day is not None and today != self.day:          # calendar rolled over (midnight / next session)
                self._end_day(now)
            trading = cal.is_trading_day(today)
            open_dt, close_dt = cal.session_open(today), cal.session_close(today)
            if not trading or now >= cal.summary_at(today):
                self._end_day(now)
                self.health.tick(now, self.poller.last_bar_ts, True, self.poller.failures)
                self.handle_updates()
                nxt = cal.next_trading_day(today) if (not trading or now >= cal.summary_at(today)) else today
                wake = cal.session_open(nxt) - timedelta(minutes=10)
                log.info("off-session; next session %s, sleeping", nxt)
                self._sleep_until(wake)
                continue
            if now < open_dt - timedelta(minutes=5):
                self.health.tick(now, self.poller.last_bar_ts, True, self.poller.failures)
                self.handle_updates()
                self._sleep_until(open_dt - timedelta(minutes=5))
                continue
            if not self.source.connected and not self.connect():
                self.handle_updates()
                _time.sleep(5)
                continue
            if self.day != today:
                try:
                    self.bootstrap(today)
                except AuthError as exc:
                    log.error("bootstrap auth error: %s", exc)
                    self._drop_session()
                    continue
                except Exception as exc:
                    log.exception("bootstrap failed: %s", exc)
                    _time.sleep(30)
                    continue
                self.day, self.day_ended = today, False
            if open_dt <= now < close_dt and self.poller.due():
                res = self.poller.poll(today)
                if res.auth_error:
                    self.engine.last_poll_error = res.error
                    self._drop_session()
                    self.session_alerted_for = None if self.session_alerted_for != today else today
                    self.connect()
                elif res.error:
                    self.engine.last_poll_error = res.error
                    log.warning("poll failed (%d in a row): %s", self.poller.failures, res.error)
                else:
                    self.engine.last_poll_error = None
                    outs = self.engine.on_1m(res.bars, self.clock())
                    self.health.signals_today += len(outs)
            if now >= close_dt:
                self._end_day(now)
            self.health.tick(now, self.poller.last_bar_ts, self.engine.last_poll_error is None, self.poller.failures)
            self.handle_updates()
            _time.sleep(2)

    def _sleep_until(self, when: datetime, step: int = 60) -> None:
        while self.clock() < when:
            _time.sleep(min(step, max(1, (when - self.clock()).total_seconds())))
            self.handle_updates()


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m algotime.monitor", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--strategy", action="append", default=[], help="registry id (repeatable), e.g. orbx15")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--dry-run", action="store_true", help="log alerts instead of sending to Telegram")
    ap.add_argument("--history", choices=("db", "breeze", "feed"), default="db",
                    help="where the indicator warm-up history comes from (db falls back to the feed; "
                         "crypto always uses the feed)")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)

    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    cfg = load_config(args.config if Path(args.config).exists() else None)
    setup_logging(cfg.log_path, args.verbose)
    names = args.strategy or cfg.strategies
    strategies = load_strategies(names, cfg) if names else []
    if names and not strategies:
        log.error("no strategy could be loaded; nothing to monitor")
        return 2
    if not names and not cfg.levels_enabled:
        log.error("no strategy given (--strategy or config strategies:) and levels_enabled is false; nothing to do")
        return 2
    if not strategies:
        log.warning("no strategy loaded: running in levels/heartbeat-only mode (no setup alerts can fire)")
    try:
        return LiveRunner(cfg, strategies, args.dry_run, args.history).run()
    except KeyboardInterrupt:
        log.info("stopped by operator")
        return 0


if __name__ == "__main__":
    sys.exit(main())
