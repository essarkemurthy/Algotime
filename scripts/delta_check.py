#!/usr/bin/env python3
"""
scripts/delta_check.py - verify the Delta Exchange (India) credentials and the
BTCUSD contract the monitor would watch. Read-only: products, candles and the
wallet-balances probe; nothing is placed, and the key is printed masked.

    python scripts/delta_check.py                     # product spec + key probe + last 5 candles
    python scripts/delta_check.py --symbol ETHUSD
    python scripts/delta_check.py --csv data/btc_1m.csv --days 30   # dump 1m bars for scripts/replay.py --csv

Exit codes: 0 ok, 1 feed/product problem, 3 credentials rejected.
"""
from __future__ import annotations

import argparse
import csv
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv                       # noqa: E402
load_dotenv(ROOT / ".env")

from algotime.monitor.delta import DeltaSource, DEFAULT_BASE_URL   # noqa: E402
from algotime.monitor.feed import AuthError, FeedError             # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--symbol", default="BTCUSD")
    ap.add_argument("--csv", help="write 1-minute bars (ts,open,high,low,close,volume) to this file")
    ap.add_argument("--days", type=int, default=7, help="days of 1-minute history for --csv")
    args = ap.parse_args(argv)

    src = DeltaSource(args.symbol)
    key, _, base = src._creds()
    print(f"base url : {base}{'' if base == DEFAULT_BASE_URL else '  (non-default)'}")
    print(f"api key  : {DeltaSource.masked_key(key)}")
    try:
        label = src.connect()
    except AuthError as exc:
        print(f"CREDENTIALS REJECTED: {exc}")
        return 3
    except FeedError as exc:
        print(f"FEED PROBLEM: {exc}")
        return 1
    print(f"connect  : {label}")
    p = src.product
    print("product  :", {k: p.get(k) for k in ("id", "symbol", "contract_type", "state", "tick_size",
                                               "contract_value", "notional_type")})
    print("assets   :", {k: (p.get(k) or {}).get("symbol") for k in ("underlying_asset", "quoting_asset", "settling_asset")})
    try:
        t = src.ticker()
        print("ticker   :", {k: t.get(k) for k in ("mark_price", "close", "oi", "volume", "timestamp")})
    except FeedError as exc:
        print(f"ticker   : unavailable ({exc})")

    now = datetime.now().replace(second=0, microsecond=0)
    bars = src.fetch_1m(now - timedelta(minutes=10), now)
    print(f"candles  : {len(bars)} 1-minute bars in the last 10 minutes")
    for b in bars[-5:]:
        print(f"   {b.ts:%Y-%m-%d %H:%M}  O {b.open:,.1f}  H {b.high:,.1f}  L {b.low:,.1f}  C {b.close:,.1f}  V {b.volume}")
    if not bars:
        print("no candles returned: check the symbol and the base url")
        return 1

    if args.csv:
        start = (now - timedelta(days=args.days)).replace(hour=0, minute=0)
        hist = src.fetch_1m(start, now)
        out = Path(args.csv)
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["ts", "open", "high", "low", "close", "volume"])
            for b in hist:
                w.writerow([b.ts.strftime("%Y-%m-%d %H:%M:%S"), b.open, b.high, b.low, b.close, b.volume])
        print(f"csv      : {len(hist)} bars -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
