"""Parity on real data: 20 sampled historical sessions from `nifty_1m`, replayed
through the monitor engine, must yield exactly the backtest's signals. Skips
when DB_URL is not set or the table is unreachable."""
from __future__ import annotations

import os
import random
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from algotime.monitor.config import MonitorConfig
from algotime.monitor.feed import DbHistory
from algotime.monitor.registry import LoadedStrategy, OrbCprAdapter, OrbxAdapter
from algotime.monitor.types import UNVALIDATED
from scripts.replay import replay
from strategies import orb_cpr_nifty as OC
from strategies import orbx_nifty as OX

pytestmark = pytest.mark.skipif(not os.environ.get("DB_URL"), reason="DB_URL not set")

D0, D1 = date(2023, 1, 2), date(2024, 12, 31)      # sample window
WARM = date(2022, 10, 3)                           # series start shared by backtest and replay
N_DAYS = 20


@pytest.fixture(scope="module")
def bars():
    try:
        b = DbHistory(os.environ["DB_URL"]).nifty_1m(WARM, D1)
    except Exception as exc:        # pragma: no cover
        pytest.skip(f"nifty_1m unreachable: {exc}")
    if not b:
        pytest.skip("nifty_1m empty")
    return b


def _df(bars):
    return pd.DataFrame([(x.ts, x.open, x.high, x.low, x.close, x.volume) for x in bars],
                        columns=["ts", "open", "high", "low", "close", "volume"])


def _sample_days(bars):
    counts = {}
    for b in bars:
        if D0 <= b.ts.date() <= D1:
            counts[b.ts.date()] = counts.get(b.ts.date(), 0) + 1
    full = sorted(d for d, n in counts.items() if n >= 370 and d.weekday() < 5)
    return sorted(random.Random(2026).sample(full, N_DAYS))


@pytest.mark.parametrize("module,adapter_cls", [(OX, OrbxAdapter), (OC, OrbCprAdapter)])
def test_replay_matches_backtest_on_20_sampled_days(bars, module, adapter_cls):
    days = _sample_days(bars)
    P = module.Params()
    df = _df(bars)
    sessions = (module.prepare(df, P) if hasattr(module, "prepare")
                else module.split_sessions(module.resample_5m(df, P), P))
    feats = module.daily_features(sessions, P)
    trades, _ = module.run(sessions, feats, P, days=days)
    ref = sorted((t.trade_date, t.direction, t.signal_ts, round(t.stop_dist, 6)) for t in trades)

    ad = adapter_cls()
    ad.status = UNVALIDATED
    cfg = MonitorConfig()
    cfg.options.enabled = False
    res = replay(bars, days, [LoadedStrategy(ad, UNVALIDATED, {})], cfg)
    got = sorted((o.sig.trade_date, o.sig.direction, o.sig.signal_ts, round(o.sig.stop_dist, 6))
                 for outs in res.values() for o in outs)
    name = getattr(module, "NAME", getattr(module, "STRATEGY", "?"))
    print(f"\n{name}: {len(ref)} backtest signals on {N_DAYS} sampled days; replay produced {len(got)}")
    for row in got:
        print("  ", row)
    assert got == ref
