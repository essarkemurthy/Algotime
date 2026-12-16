"""NSE session calendar helpers. The repo keeps no holiday list (expiries are
resolved from what Breeze lists), so holidays come from config.yaml; a weekday
with no 1-minute bars by 09:30 is treated as a possible holiday at runtime."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Iterable

from strategies.orb_cpr_nifty import is_trading_day, pick_expiry, sessions_until  # noqa: F401 (re-exported)


def next_trading_day(d: date, holidays: Iterable[date] = ()) -> date:
    hs = set(holidays)
    n = d + timedelta(days=1)
    while not is_trading_day(n, hs):
        n += timedelta(days=1)
    return n


def in_session(now: datetime, open_t: time = time(9, 15), close_t: time = time(15, 30)) -> bool:
    return open_t <= now.time() < close_t


def session_bar_index(ts: datetime, bar_minutes: int, open_t: time = time(9, 15)) -> int:
    """0-based index of the bar that opens at `ts` within its session."""
    anchor = datetime.combine(ts.date(), open_t)
    return int((ts - anchor).total_seconds() // 60) // bar_minutes
