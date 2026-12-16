#!/usr/bin/env python3
"""
scripts/replay.py - replay historical days through the SAME monitor engine.

    python scripts/replay.py --date 2023-05-18 --strategy orbx15
    python scripts/replay.py --from 2024-01-01 --to 2024-01-31 --strategy orbx15 --strategy pcl15
    python scripts/replay.py --date 2023-05-18 --strategy orbx15 --allow-failed   # a FAILED strategy, replay only

1-minute bars come from the `nifty_1m` table (DB_URL in .env) or --csv
(ts,open,high,low,close,volume). The feed is replaced by an in-memory source,
the clock by each bar's time, Telegram by the log: alerts are written to
logs/replay_<tag>.log and printed. No order endpoint is imported.

--allow-failed lets a FAILED strategy be replayed for research (the live
monitor still refuses it); its alerts are tagged [FAILED].
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv            # noqa: E402
load_dotenv(ROOT / ".env")

from algotime.monitor.config import load_config, MonitorConfig      # noqa: E402
from algotime.monitor.engine import Engine, Outcome                   # noqa: E402
from algotime.monitor.feed import DbHistory                           # noqa: E402
from algotime.monitor.journal import Journal                          # noqa: E402
from algotime.monitor.notify import LogTransport, Notifier            # noqa: E402
from algotime.monitor.registry import ADAPTERS, LoadedStrategy, StrategyRefused, hypothesis_overrides, \
    ledger_status, load_strategy                                      # noqa: E402
from algotime.monitor.types import Bar1m, FAILED                      # noqa: E402

log = logging.getLogger("replay")


class ReplayClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


def load_csv(path: str) -> List[Bar1m]:
    import pandas as pd
    df = pd.read_csv(path)
    ts = pd.to_datetime(df["ts"])
    if getattr(ts.dt, "tz", None) is not None:
        ts = ts.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    return [Bar1m(t.to_pydatetime(), float(r.open), float(r.high), float(r.low), float(r.close),
                  int(getattr(r, "volume", 0) or 0)) for t, r in zip(ts, df.itertuples(index=False))]


def load_for_replay(name: str, cfg: MonitorConfig, allow_failed: bool) -> LoadedStrategy:
    try:
        return load_strategy(name, ROOT / cfg.hypotheses_dir, ROOT / cfg.ledger_path)
    except StrategyRefused as exc:
        if not allow_failed or "FAILED" not in str(exc):
            raise
        key = name.lower().replace("-", "_")
        ad = ADAPTERS[key]()
        ad.status = FAILED
        log.warning("replaying FAILED strategy %s (research only; the live monitor refuses it)", ad.hypothesis)
        return LoadedStrategy(adapter=ad, status=FAILED,
                              overrides=hypothesis_overrides(ROOT / cfg.hypotheses_dir / f"{ad.hypothesis}.md"))


def replay(bars: List[Bar1m], days: List[date], strategies: List[LoadedStrategy], cfg: MonitorConfig,
           journal: Optional[Journal] = None, transport: Optional[LogTransport] = None,
           auto_approve: bool = False) -> Dict[date, List[Outcome]]:
    """Drive the engine day by day. History for day d = every bar before d in `bars`."""
    journal = journal or Journal(":memory:")
    transport = transport or LogTransport()
    first = min(days)
    clock = ReplayClock(datetime.combine(first, cfg.feed.session_open))
    engine = Engine(cfg, strategies, journal, Notifier(transport), clock, chain=None)
    by_day: Dict[date, List[Bar1m]] = {}
    for b in bars:
        by_day.setdefault(b.ts.date(), []).append(b)
    results: Dict[date, List[Outcome]] = {}
    for d in sorted(days):
        hist = [b for b in bars if b.ts.date() < d]
        engine.load_history(hist, exclude=d)
        engine.start_day(d)
        clock.now = datetime.combine(d, cfg.feed.session_open)
        outs: List[Outcome] = []
        for b in by_day.get(d, []):
            clock.now = b.ts + timedelta(minutes=1)          # the bar is complete one minute after it opens
            new = engine.on_1m([b], clock.now)
            outs.extend(new)
            if auto_approve:
                for o in new:
                    if o.sent:
                        engine.decide(o.signal_id, "APPROVE", clock.now)
        clock.now = datetime.combine(d, cfg.feed.session_close)
        engine.end_day(clock.now)
        results[d] = outs
    return results


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date")
    ap.add_argument("--from", dest="d0")
    ap.add_argument("--to", dest="d1")
    ap.add_argument("--strategy", action="append", default=[])
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--csv", help="1-minute bars CSV instead of the nifty_1m table")
    ap.add_argument("--warmup-days", type=int, default=120, help="calendar days of history before the first day")
    ap.add_argument("--allow-failed", action="store_true")
    ap.add_argument("--auto-approve", action="store_true", help="track outcomes as if every alert were approved")
    ap.add_argument("--no-options", action="store_true", default=True, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    if args.date:
        d0 = d1 = date.fromisoformat(args.date)
    elif args.d0:
        d0, d1 = date.fromisoformat(args.d0), date.fromisoformat(args.d1 or args.d0)
    else:
        ap.error("--date or --from/--to is required")
    if not args.strategy:
        ap.error("--strategy is required")

    cfg = load_config(args.config if Path(args.config).exists() else None)
    cfg.options.enabled = False                      # no live quotes in a replay
    tag = f"{d0:%Y%m%d}" + (f"_{d1:%Y%m%d}" if d1 != d0 else "")
    logp = ROOT / "logs" / f"replay_{tag}.log"
    logp.parent.mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
                        handlers=[logging.FileHandler(logp, encoding="utf-8"), logging.StreamHandler(sys.stdout)])
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    logging.getLogger("monitor.engine").setLevel(logging.INFO)

    strategies = [load_for_replay(n, cfg, args.allow_failed) for n in args.strategy]
    hist_from = d0 - timedelta(days=args.warmup_days)
    if args.csv:
        bars = [b for b in load_csv(args.csv) if hist_from <= b.ts.date() <= d1]
    else:
        if not os.environ.get("DB_URL"):
            log.error("DB_URL not set and no --csv given")
            return 2
        bars = DbHistory(os.environ["DB_URL"]).nifty_1m(hist_from, d1)
    days = sorted({b.ts.date() for b in bars if d0 <= b.ts.date() <= d1 and b.ts.date().weekday() < 5})
    if not days:
        log.error("no sessions between %s and %s", d0, d1)
        return 2
    log.info("replay %s..%s: %d sessions, %d warm-up bars, strategies %s", d0, d1, len(days),
             sum(1 for b in bars if b.ts.date() < d0), [s.id for s in strategies])
    transport = LogTransport()
    res = replay(bars, days, strategies, cfg, transport=transport, auto_approve=args.auto_approve)
    n_sent = sum(1 for outs in res.values() for o in outs if o.sent)
    n_sup = sum(1 for outs in res.values() for o in outs if not o.sent)
    log.info("done: %d alerts, %d suppressed; log %s", n_sent, n_sup, logp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
