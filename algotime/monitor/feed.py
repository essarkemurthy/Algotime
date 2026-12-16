"""
Breeze poller and bar builder.

`BarBuilder` turns 1-minute bars into strategy-size bars and closes a bucket
only when it is complete (every minute present) or provably over (a later bar
arrived, or the clock passed its close plus a grace period). A bucket closed
with holes is flagged incomplete: it stays in the indicator series, no signal
may fire on it.

`BreezeSource` is the only module that talks to the broker, and it only READS
(historical 1-minute bars, the option chain, the customer-details probe).
"""
from __future__ import annotations

import logging
import os
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Callable, Dict, Iterable, List, Optional, Protocol, Tuple
from zoneinfo import ZoneInfo

from strategies.common import Bar
from .calendar import session_end
from .config import FeedConfig
from .types import Bar1m, Bar5m

log = logging.getLogger("monitor.feed")
IST = ZoneInfo("Asia/Kolkata")

AUTH_ERROR_MARKERS = ("session key is expired", "session expired", "resource not available",
                      "public key does not exist", "invalid session", "authentication", "unauthori",
                      "api session", "session token", "not logged in")


class FeedError(Exception):
    pass


class AuthError(FeedError):
    """The broker rejected the session: the operator must paste a fresh token."""


def is_auth_error(text: str) -> bool:
    t = (text or "").lower()
    return any(m in t for m in AUTH_ERROR_MARKERS)


# ── bar builder ───────────────────────────────────────────────────────────────

class BarBuilder:
    def __init__(self, bar_minutes: int, session_open: time = time(9, 15),
                 session_close: time = time(15, 30), grace_seconds: int = 90) -> None:
        self.n = bar_minutes
        self.open_t, self.close_t, self.grace = session_open, session_close, grace_seconds
        self._buckets: Dict[datetime, Dict[datetime, Bar1m]] = {}
        self._closed: set = set()
        self._seen: set = set()

    # bucket boundaries -------------------------------------------------------
    def bucket_of(self, ts: datetime) -> Optional[datetime]:
        anchor = datetime.combine(ts.date(), self.open_t)
        off = int((ts - anchor).total_seconds() // 60)
        if off < 0 or ts.time() >= self.close_t:
            return None
        b = anchor + timedelta(minutes=(off // self.n) * self.n)
        return b if b.time() < self.close_t else None

    def expected_minutes(self, bucket: datetime) -> List[datetime]:
        end = min(bucket + timedelta(minutes=self.n), session_end(bucket.date(), self.close_t))
        return [bucket + timedelta(minutes=i) for i in range(int((end - bucket).total_seconds() // 60))]

    # feeding -----------------------------------------------------------------
    def add(self, bars: Iterable[Bar1m], now: Optional[datetime] = None) -> List[Bar5m]:
        latest: Optional[datetime] = None
        for b in bars:
            if b.ts in self._seen:
                continue
            bk = self.bucket_of(b.ts)
            if bk is None or bk in self._closed:
                continue
            self._seen.add(b.ts)
            self._buckets.setdefault(bk, {})[b.ts] = b
            latest = b.ts if latest is None or b.ts > latest else latest
        return self._close_ready(latest, now)

    def _close_ready(self, latest: Optional[datetime], now: Optional[datetime]) -> List[Bar5m]:
        out: List[Bar5m] = []
        for bk in sorted(self._buckets):
            exp = self.expected_minutes(bk)
            have = self._buckets[bk]
            end = bk + timedelta(minutes=len(exp))
            full = all(m in have for m in exp)
            later_bar = latest is not None and latest >= end
            timed_out = now is not None and now >= end + timedelta(seconds=self.grace)
            if full or later_bar or timed_out:
                out.append(self._emit(bk, exp))
        return out

    def flush(self) -> List[Bar5m]:
        """Close every open bucket (end of session / end of replay day)."""
        out = [self._emit(bk, self.expected_minutes(bk)) for bk in sorted(self._buckets)]
        return out

    def _emit(self, bk: datetime, exp: List[datetime]) -> Bar5m:
        have = self._buckets.pop(bk)
        self._closed.add(bk)
        mins = sorted(have)
        o, c = have[mins[0]].open, have[mins[-1]].close
        h, l = max(x.high for x in have.values()), min(x.low for x in have.values())
        v = sum(x.volume for x in have.values())
        missing = tuple(m for m in exp if m not in have)
        return Bar5m(bar=Bar(bk, float(o), float(h), float(l), float(c), int(v)),
                     expected=len(exp), present=len(have), missing=missing)

    @property
    def pending(self) -> List[datetime]:
        return sorted(self._buckets)


# ── sources ───────────────────────────────────────────────────────────────────

class FeedSource(Protocol):
    def fetch_1m(self, from_dt: datetime, to_dt: datetime) -> List[Bar1m]: ...
    def fetch_chain(self, expiry: Optional[date], right: str) -> List[dict]: ...


def _parse_dt(raw) -> Optional[datetime]:
    if not raw:
        return None
    s = str(raw)[:19]
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def rows_to_bars(rows: Iterable[dict]) -> List[Bar1m]:
    out: List[Bar1m] = []
    for r in rows:
        ts = _parse_dt(r.get("datetime"))
        try:
            if ts is None:
                continue
            out.append(Bar1m(ts, float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]),
                             int(float(r.get("volume") or 0))))
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda b: b.ts)
    return out


class BreezeSource:
    """Read-only Breeze client. Credentials come from the environment
    (BREEZE_API_KEY / BREEZE_API_SECRET / BREEZE_SESSION_TOKEN)."""

    CHUNK_DAYS = 2          # Breeze caps a response at ~1000 rows and keeps the NEWEST; 2 days of 1m bars fit
    LOGIN_URL = "https://api.icicidirect.com/apiuser/home"

    def __init__(self, symbol: str = "NIFTY", exchange: str = "NSE", api_factory: Optional[Callable] = None,
                 env: Optional[Dict[str, str]] = None, sleep: Callable[[float], None] = _time.sleep) -> None:
        self.symbol, self.exchange = symbol, exchange
        self._env = env
        self._api = None
        self._factory = api_factory or self._default_factory
        self._sleep = sleep
        self.account: str = ""

    def _creds(self) -> Tuple[str, str, str]:
        env = self._env if self._env is not None else os.environ
        if self._env is None:
            try:
                from dotenv import load_dotenv
                load_dotenv(override=True)        # the token is replaced in .env every morning
            except Exception:
                pass
            env = os.environ
        return env.get("BREEZE_API_KEY", ""), env.get("BREEZE_API_SECRET", ""), env.get("BREEZE_SESSION_TOKEN", "")

    @staticmethod
    def _default_factory(api_key: str):
        try:
            from trade_engine import master_cache
            master_cache.install()                # avoid the flaky SecurityMaster.zip download at import
        except Exception:
            pass
        from breeze_connect import BreezeConnect
        return BreezeConnect(api_key=api_key)

    def connect(self) -> str:
        """Explicit login step. Returns the account name; raises AuthError when
        the stored session is dead (tokens expire at midnight)."""
        key, secret, token = self._creds()
        if not (key and secret and token):
            raise AuthError("BREEZE_API_KEY / BREEZE_API_SECRET / BREEZE_SESSION_TOKEN missing in .env")
        try:
            api = self._factory(key)
            api.generate_session(api_secret=secret, session_token=token)
            resp = api.get_customer_details(api_session=token)
        except Exception as exc:
            raise AuthError(f"login failed: {exc}") from exc
        if not resp or resp.get("Status") != 200:
            raise AuthError(str((resp or {}).get("Error") or "authentication rejected"))
        self._api = api
        self.account = (resp.get("Success") or {}).get("idirect_user_name", "")
        return self.account

    @property
    def connected(self) -> bool:
        return self._api is not None

    def _call(self, fn: Callable, **kw) -> dict:
        if self._api is None:
            raise FeedError("not connected")
        try:
            resp = fn(**kw)
        except Exception as exc:
            if is_auth_error(str(exc)):
                self._api = None
                raise AuthError(str(exc)) from exc
            raise FeedError(str(exc)) from exc
        if not isinstance(resp, dict):
            raise FeedError("unexpected response")
        if resp.get("Status") != 200:
            err = str(resp.get("Error") or f"status {resp.get('Status')}")
            if is_auth_error(err):
                self._api = None
                raise AuthError(err)
            raise FeedError(err)
        return resp

    @staticmethod
    def _bdt(dt: datetime) -> str:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    def fetch_1m(self, from_dt: datetime, to_dt: datetime) -> List[Bar1m]:
        rows: List[dict] = []
        cursor = from_dt
        while cursor < to_dt:
            end = min(cursor + timedelta(days=self.CHUNK_DAYS), to_dt)
            resp = self._call(self._api.get_historical_data_v2, interval="1minute",
                              from_date=self._bdt(cursor), to_date=self._bdt(end),
                              stock_code=self.symbol, exchange_code=self.exchange, product_type="cash",
                              expiry_date="", right="", strike_price="")
            rows.extend(resp.get("Success") or [])
            cursor = end + timedelta(minutes=1)
            if cursor < to_dt:
                self._sleep(0.5)
        return rows_to_bars(rows)

    def fetch_chain(self, expiry: Optional[date], right: str) -> List[dict]:
        from trade_engine.symbols import SymbolBuilder
        resp = self._call(self._api.get_option_chain_quotes, stock_code=self.symbol, exchange_code="NFO",
                          product_type="options", expiry_date=SymbolBuilder.breeze_dt(expiry) if expiry else "",
                          right=right, strike_price="0")
        return resp.get("Success") or []


# ── poller ────────────────────────────────────────────────────────────────────

@dataclass
class PollResult:
    bars: List[Bar1m] = field(default_factory=list)
    error: Optional[str] = None
    auth_error: bool = False


class Poller:
    """Pulls today's 1-minute bars since the last one seen (with a short overlap),
    drops the minute still in progress, and backs off after failures."""

    def __init__(self, source: FeedSource, cfg: FeedConfig, clock: Callable[[], datetime]) -> None:
        self.src, self.cfg, self.clock = source, cfg, clock
        self.last_bar_ts: Optional[datetime] = None
        self.failures = 0
        self.next_poll_at: Optional[datetime] = None
        self._seen: set = set()

    def due(self) -> bool:
        return self.next_poll_at is None or self.clock() >= self.next_poll_at

    def _schedule(self, ok: bool) -> None:
        if ok:
            self.failures = 0
            delay = self.cfg.poll_seconds
        else:
            self.failures += 1
            seq = self.cfg.backoff_seconds or [self.cfg.poll_seconds]
            delay = seq[min(self.failures - 1, len(seq) - 1)]
        self.next_poll_at = self.clock() + timedelta(seconds=delay)

    def poll(self, trade_date: Optional[date] = None) -> PollResult:
        now = self.clock()
        d = trade_date or now.date()
        start = datetime.combine(d, self.cfg.session_open)
        if self.last_bar_ts is not None and self.last_bar_ts.date() == d:
            start = max(start, self.last_bar_ts - timedelta(minutes=5))
        try:
            bars = self.src.fetch_1m(start, now)
        except AuthError as exc:
            self._schedule(False)
            return PollResult(error=str(exc), auth_error=True)
        except Exception as exc:
            self._schedule(False)
            return PollResult(error=str(exc))
        cutoff = now.replace(second=0, microsecond=0)        # the current minute is still forming
        fresh = [b for b in bars if b.ts < cutoff and b.ts.date() == d and b.ts not in self._seen]
        for b in fresh:
            self._seen.add(b.ts)
            if self.last_bar_ts is None or b.ts > self.last_bar_ts:
                self.last_bar_ts = b.ts
        self._schedule(True)
        return PollResult(bars=fresh)

    def reset_day(self) -> None:
        self.last_bar_ts, self._seen, self.failures, self.next_poll_at = None, set(), 0, None


# ── history from the repo's PostgreSQL store ──────────────────────────────────

class DbHistory:
    """1-minute NIFTY bars from PostgreSQL: `candles` (symbol/interval, kept
    current by the dashboard's candle sync) for live warm-up, `nifty_1m` (the
    backtest table) for replay."""

    def __init__(self, db_url: str) -> None:
        self.url = db_url

    def _rows(self, sql: str, params: tuple) -> List[Bar1m]:
        import psycopg2
        conn = psycopg2.connect(self.url)
        try:
            cur = conn.cursor()
            cur.execute(sql, params)
            out: List[Bar1m] = []
            for ts, o, h, l, c, v in cur.fetchall():
                if getattr(ts, "tzinfo", None) is not None:
                    ts = ts.astimezone(IST).replace(tzinfo=None)
                out.append(Bar1m(ts, float(o), float(h), float(l), float(c), int(v or 0)))
            return out
        finally:
            conn.close()

    def candles(self, symbol: str, d0: date, d1: date) -> List[Bar1m]:
        return self._rows(
            "SELECT ts, open, high, low, close, volume FROM candles WHERE symbol=%s AND \"interval\"='1m' "
            "AND ts >= %s AND ts < %s::date + INTERVAL '1 day' ORDER BY ts", (symbol, d0, d1))

    def nifty_1m(self, d0: date, d1: date) -> List[Bar1m]:
        return self._rows("SELECT ts, open, high, low, close, volume FROM nifty_1m WHERE ts >= %s "
                          "AND ts < %s::date + INTERVAL '1 day' ORDER BY ts", (d0, d1))
