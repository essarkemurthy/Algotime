"""Session calendar helpers.

NSE: weekdays minus the holidays listed in config.yaml (the repo keeps no
holiday list; expiries are resolved from what Breeze lists). A weekday with no
1-minute bars by 09:30 is treated as a possible holiday at runtime.

Crypto (Delta Exchange): the market never closes, so a "session" is one IST
calendar day, 00:00 to 24:00; every date is a trading day and the daily summary
for day D goes out at summary_time on D+1. A session_close of "24:00" in
config.yaml is stored as `time.max` (MIDNIGHT_CLOSE).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Iterable, List

from strategies.orb_cpr_nifty import is_trading_day, pick_expiry, sessions_until  # noqa: F401 (re-exported)

MIDNIGHT_CLOSE = time.max          # config "24:00"
NSE, CRYPTO = "nse", "crypto"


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


def session_end(d: date, close_t: time) -> datetime:
    """The session close as a datetime; "24:00" is midnight of the next day."""
    if close_t == MIDNIGHT_CLOSE:
        return datetime.combine(d + timedelta(days=1), time(0, 0))
    return datetime.combine(d, close_t)


@dataclass(frozen=True)
class MarketCalendar:
    market: str = NSE
    holidays: tuple = ()
    open_t: time = time(9, 15)
    close_t: time = time(15, 30)
    summary_t: time = time(15, 35)

    @property
    def continuous(self) -> bool:
        return self.market == CRYPTO or self.close_t == MIDNIGHT_CLOSE

    def is_trading_day(self, d: date) -> bool:
        return True if self.market == CRYPTO else is_trading_day(d, set(self.holidays))

    def next_trading_day(self, d: date) -> date:
        return d + timedelta(days=1) if self.market == CRYPTO else next_trading_day(d, self.holidays)

    def session_open(self, d: date) -> datetime:
        return datetime.combine(d, self.open_t)

    def session_close(self, d: date) -> datetime:
        return session_end(d, self.close_t)

    def in_session(self, now: datetime) -> bool:
        d = now.date()
        return self.is_trading_day(d) and self.session_open(d) <= now < self.session_close(d)

    def summary_at(self, d: date) -> datetime:
        """When the daily summary for session `d` is due."""
        return datetime.combine(d + timedelta(days=1) if self.continuous else d, self.summary_t)

    def summary_date(self, now: datetime) -> date:
        """Which session a summary sent at `now` covers."""
        return now.date() - timedelta(days=1) if self.continuous else now.date()

    def sessions_back(self, today: date, n: int) -> List[date]:
        out: List[date] = []
        d = today
        while len(out) < n:
            d -= timedelta(days=1)
            if self.is_trading_day(d):
                out.append(d)
        return out
