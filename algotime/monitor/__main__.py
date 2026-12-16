"""
python -m algotime.monitor --strategy orbx15 [--strategy pcl15] --config config.yaml [--dry-run]

Live loop: on NSE trading days connect to Breeze (explicit login; SESSION
EXPIRED goes to Telegram when the token is dead), seed indicators from history,
rebuild today's bars, then poll 1-minute bars every 30 s from 09:15 to 15:30,
feed completed strategy bars to the engine, track approved outcomes, heartbeat,
and send the 15:35 summary. Restart-safe: signals already in the journal are
never re-alerted; signals found while rebuilding that are older than
guards.stale_restart_minutes are journaled as suppressed.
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

from .calendar import is_trading_day, next_trading_day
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


def warmup_window(today: date, sessions: int) -> date:
    return today - timedelta(days=int(sessions * 7 / 5) + 10)


class LiveRunner:
    def __init__(self, cfg: MonitorConfig, strategies, dry_run: bool, history: str) -> None:
        self.cfg, self.dry = cfg, dry_run
        self.clock = datetime.now
        self.journal = Journal(cfg.journal_file)
        if dry_run or not cfg.telegram_bot_token:
            if not dry_run:
                log.warning("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set: alerts go to the log only")
            self.transport = LogTransport()
        else:
            self.transport = TelegramTransport(cfg.telegram_bot_token, cfg.telegram_chat_id)
        self.notifier = Notifier(self.transport)
        self.source = BreezeSource(cfg.symbol, cfg.exchange)
        chain = ChainFetcher(self.source.fetch_chain, cfg.options, cfg.holidays)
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
    def connect(self) -> bool:
        now = self.clock()
        if self.next_connect_try and now < self.next_connect_try:
            return False
        try:
            acct = self.source.connect()
            log.info("Breeze session OK (%s)", acct)
            self.next_connect_try = None
            return True
        except AuthError as exc:
            log.error("Breeze login failed: %s", exc)
            if self.session_alerted_for != now.date():
                self.session_alerted_for = now.date()
                self.notifier.info(f"SESSION EXPIRED {now:%H:%M}: {exc}\nPaste today's token "
                                   f"({BreezeSource.LOGIN_URL}) into .env; the monitor retries every 2 minutes.")
            self.next_connect_try = now + timedelta(minutes=2)
            return False

    def bootstrap(self, today: date) -> None:
        d0 = warmup_window(today, self.cfg.feed.warmup_sessions)
        bars = []
        if self.history == "db" and os.environ.get("DB_URL"):
            try:
                bars = DbHistory(os.environ["DB_URL"]).candles(self.cfg.symbol, d0, today - timedelta(days=1))
                log.info("history from DB candles: %d bars from %s", len(bars), d0)
            except Exception as exc:
                log.warning("DB history failed (%s); falling back to Breeze", exc)
        if not bars:
            bars = self.source.fetch_1m(datetime.combine(d0, self.cfg.feed.session_open),
                                        datetime.combine(today, self.cfg.feed.session_open))
            log.info("history from Breeze: %d bars from %s", len(bars), d0)
        self.engine.load_history(bars, exclude=today)
        now = self.clock()
        restarted = now.time() > (datetime.combine(today, self.cfg.feed.session_open) + timedelta(minutes=2)).time()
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

    # ── main loop ────────────────────────────────────────────────────────────
    def run(self) -> int:
        f = self.cfg.feed
        log.info("monitor up: symbol=%s strategies=%s dry_run=%s journal=%s", self.cfg.symbol,
                 [s.id for s in self.engine.strategies], self.dry, self.journal.path)
        while True:
            now = self.clock()
            today = now.date()
            if not is_trading_day(today, self.cfg.holidays) or now.time() >= self.cfg.summary_time:
                nxt = next_trading_day(today, self.cfg.holidays) if (not is_trading_day(today, self.cfg.holidays)
                                                                    or now.time() >= self.cfg.summary_time) else today
                if self.day == today and not self.day_ended:
                    self.engine.end_day(now)
                    self.day_ended = True
                self.health.tick(now, self.poller.last_bar_ts, True, self.poller.failures)
                self.handle_updates()
                wake = datetime.combine(nxt, f.session_open) - timedelta(minutes=10)
                log.info("off-session; next session %s, sleeping", nxt)
                self._sleep_until(wake)
                continue
            if now.time() < (datetime.combine(today, f.session_open) - timedelta(minutes=5)).time():
                self.handle_updates()
                self._sleep_until(datetime.combine(today, f.session_open) - timedelta(minutes=5))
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
                    self.source._api = None
                    continue
                except Exception as exc:
                    log.exception("bootstrap failed: %s", exc)
                    _time.sleep(30)
                    continue
                self.day, self.day_ended = today, False
            if f.session_open <= now.time() and self.poller.due():
                res = self.poller.poll(today)
                if res.auth_error:
                    self.engine.last_poll_error = res.error
                    self.source._api = None
                    self.session_alerted_for = None if self.session_alerted_for != today else today
                    self.connect()
                elif res.error:
                    self.engine.last_poll_error = res.error
                    log.warning("poll failed (%d in a row): %s", self.poller.failures, res.error)
                else:
                    self.engine.last_poll_error = None
                    outs = self.engine.on_1m(res.bars, self.clock())
                    self.health.signals_today += len(outs)
            if now.time() >= f.session_close and not self.day_ended:
                self.engine.end_day(now)
                self.day_ended = True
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
    ap.add_argument("--history", choices=("db", "breeze"), default="db",
                    help="where the indicator warm-up history comes from (db falls back to breeze)")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)

    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    cfg = load_config(args.config if Path(args.config).exists() else None)
    setup_logging(cfg.log_path, args.verbose)
    names = args.strategy or cfg.strategies
    if not names:
        log.error("no strategy given (--strategy or config strategies:)")
        return 2
    strategies = load_strategies(names, cfg)
    if not strategies:
        log.error("no strategy could be loaded; nothing to monitor")
        return 2
    try:
        return LiveRunner(cfg, strategies, args.dry_run, args.history).run()
    except KeyboardInterrupt:
        log.info("stopped by operator")
        return 0


if __name__ == "__main__":
    sys.exit(main())
