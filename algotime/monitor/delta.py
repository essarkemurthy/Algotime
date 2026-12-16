"""
Delta Exchange (India) read-only REST client for the Bitcoin provision.

Only GET requests, only to the paths in ALLOWED_PATHS (candles, products,
tickers, wallet balances for the credential probe). The client cannot place,
edit or cancel anything: there is no code path that signs a POST/PUT/DELETE,
and tests/test_monitor_no_orders.py fails if an order path is ever referenced.

Credentials (optional, .env):
    DELTA_API_KEY / DELTA_API_SECRET   read-permission key; used only for the
                                       balances probe in connect()
    DELTA_BASE_URL                     default https://api.india.delta.exchange
                                       (testnet: https://cdn-ind.testnet.deltaex.org)

Candles are a public endpoint, so the monitor can run on price data alone; the
key is probed when present so a dead or trade-only key is reported on start.

API facts assumed (docs.delta.exchange, read 2026-12-17):
  * signature = hex(HMAC-SHA256(secret, method + timestamp + path + query + body)),
    timestamp in epoch SECONDS, valid 5 s; headers api-key / timestamp / signature
    / User-Agent (missing UA -> CDN 403).
  * GET /v2/history/candles?resolution=1m&symbol=BTCUSD&start=<s>&end=<s>
    returns at most 2000 candles ({time, open, high, low, close, volume}).
  * Quota 20000 weight per 5-minute window; candles/products/tickers/balances
    weigh 3; a 429 carries X-RATE-LIMIT-RESET (ms left).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time as _time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple

from .feed import IST, AuthError, FeedError
from .types import Bar1m

log = logging.getLogger("monitor.delta")

DEFAULT_BASE_URL = "https://api.india.delta.exchange"
TESTNET_BASE_URL = "https://cdn-ind.testnet.deltaex.org"
USER_AGENT = "algotime-monitor/1.0 (read-only)"

ALLOWED_PATHS = frozenset({
    "/v2/history/candles",
    "/v2/products",
    "/v2/tickers",
    "/v2/wallet/balances",
})
MAX_CANDLES = 2000
CHUNK_MINUTES = MAX_CANDLES - 1

AUTH_ERROR_CODES = ("invalid_api_key", "signature mismatch", "signatureexpired", "unauthorizedapiaccess",
                    "ip_not_whitelisted", "unauthorized", "invalid_signature", "expired_signature")


def to_epoch_s(ts_ist_naive: datetime) -> int:
    return int(ts_ist_naive.replace(tzinfo=IST).timestamp())


def from_epoch_s(t: float) -> datetime:
    return datetime.fromtimestamp(float(t), tz=timezone.utc).astimezone(IST).replace(tzinfo=None)


def sign(secret: str, method: str, timestamp: str, path: str, query: str = "", body: str = "") -> str:
    """hex(HMAC-SHA256(secret, method + timestamp + path + query + body)); `query`
    includes its leading '?' (empty string when there is none)."""
    prehash = f"{method}{timestamp}{path}{query}{body}"
    return hmac.new(secret.encode("utf-8"), prehash.encode("utf-8"), hashlib.sha256).hexdigest()


def is_delta_auth_error(payload) -> bool:
    text = json.dumps(payload).lower() if not isinstance(payload, str) else payload.lower()
    return any(code in text for code in AUTH_ERROR_CODES)


def rows_to_bars(rows: List[dict]) -> List[Bar1m]:
    out: List[Bar1m] = []
    for r in rows or []:
        try:
            out.append(Bar1m(from_epoch_s(r["time"]), float(r["open"]), float(r["high"]), float(r["low"]),
                             float(r["close"]), int(float(r.get("volume") or 0))))
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda b: b.ts)
    # the exchange may return the same minute twice across chunk boundaries
    dedup: Dict[datetime, Bar1m] = {b.ts: b for b in out}
    return [dedup[k] for k in sorted(dedup)]


class DeltaSource:
    """Read-only Delta Exchange client implementing the monitor's FeedSource protocol."""

    LOGIN_URL = "https://www.delta.exchange/app/account/manageapikeys"

    def __init__(self, symbol: str = "BTCUSD", exchange: str = "DELTA", env: Optional[Dict[str, str]] = None,
                 opener: Optional[Callable] = None, clock: Callable[[], float] = _time.time,
                 sleep: Callable[[float], None] = _time.sleep) -> None:
        self.symbol, self.exchange = symbol, exchange
        self._env = env
        self._open = opener or self._urlopen
        self._clock, self._sleep = clock, sleep
        self._connected = False
        self.account: str = ""
        self.product: Dict = {}

    # ── credentials ──────────────────────────────────────────────────────────
    def _creds(self) -> Tuple[str, str, str]:
        env = self._env
        if env is None:
            try:
                from dotenv import load_dotenv
                load_dotenv(override=True)
            except Exception:
                pass
            env = os.environ
        return (env.get("DELTA_API_KEY", ""), env.get("DELTA_API_SECRET", ""),
                (env.get("DELTA_BASE_URL") or DEFAULT_BASE_URL).rstrip("/"))

    @staticmethod
    def masked_key(key: str) -> str:
        return ("*" * 4 + key[-4:]) if key else "(none)"

    # ── transport ────────────────────────────────────────────────────────────
    @staticmethod
    def _urlopen(req: urllib.request.Request, timeout: float):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, dict(resp.headers), resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers or {}), exc.read().decode("utf-8", "replace")

    def _get(self, path: str, params: Optional[Dict[str, object]] = None, auth: bool = False,
             timeout: float = 15.0) -> dict:
        if path not in ALLOWED_PATHS and not any(path.startswith(p + "/") for p in ("/v2/tickers",)):
            raise FeedError(f"path not allowed for the read-only monitor: {path}")
        key, secret, base = self._creds()
        query = ("?" + urllib.parse.urlencode(params, doseq=True)) if params else ""
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if auth:
            if not (key and secret):
                raise AuthError("DELTA_API_KEY / DELTA_API_SECRET missing in .env")
            ts = str(int(self._clock()))
            headers.update({"api-key": key, "timestamp": ts, "signature": sign(secret, "GET", ts, path, query)})
        req = urllib.request.Request(base + path + query, headers=headers, method="GET")
        try:
            status, resp_headers, text = self._open(req, timeout)
        except Exception as exc:
            raise FeedError(f"GET {path}: {exc}") from exc
        try:
            payload = json.loads(text) if text else {}
        except ValueError:
            payload = {"raw": text[:200]}
        if status == 429:
            reset = {k.lower(): v for k, v in resp_headers.items()}.get("x-rate-limit-reset", "?")
            raise FeedError(f"rate limited (429), reset in {reset} ms")
        if status in (401, 403) or is_delta_auth_error(payload):
            self._connected = False
            raise AuthError(f"GET {path} -> {status}: {json.dumps(payload)[:160]}")
        if status != 200 or (isinstance(payload, dict) and payload.get("success") is False):
            raise FeedError(f"GET {path} -> {status}: {json.dumps(payload)[:160]}")
        return payload

    # ── FeedSource protocol ──────────────────────────────────────────────────
    def connect(self) -> str:
        """Confirm the product is live; probe the key (if any) with the balances
        endpoint. Returns a label for the log; raises AuthError on a dead key."""
        key, _, base = self._creds()
        prod = self._get("/v2/products", {"contract_types": "perpetual_futures", "states": "live",
                                           "page_size": 500})
        rows = [p for p in (prod.get("result") or []) if p.get("symbol") == self.symbol]
        if not rows:
            raise FeedError(f"{self.symbol} is not a live perpetual on {base}")
        self.product = rows[0]
        label = (f"{self.symbol} live, contract {self.product.get('contract_value')} "
                 f"{self.product.get('underlying_asset', {}).get('symbol', '')}, "
                 f"settles {self.product.get('settling_asset', {}).get('symbol', '?')}")
        if key:
            bal = self._get("/v2/wallet/balances", auth=True)
            n = len(bal.get("result") or [])
            self.account = f"key {self.masked_key(key)} ({n} wallet rows)"
            label += f"; {self.account}"
        else:
            self.account = "public data only"
            label += "; no API key: public candles only"
        self._connected = True
        return label

    @property
    def connected(self) -> bool:
        return self._connected

    def fetch_1m(self, from_dt: datetime, to_dt: datetime) -> List[Bar1m]:
        rows: List[dict] = []
        cursor = from_dt
        while cursor < to_dt:
            end = min(cursor + timedelta(minutes=CHUNK_MINUTES), to_dt)
            resp = self._get("/v2/history/candles", {"resolution": "1m", "symbol": self.symbol,
                                                      "start": to_epoch_s(cursor), "end": to_epoch_s(end)})
            rows.extend(resp.get("result") or [])
            cursor = end + timedelta(minutes=1)
            if cursor < to_dt:
                self._sleep(0.25)
        return rows_to_bars(rows)

    def fetch_chain(self, expiry: Optional[date], right: str) -> List[dict]:
        """No option suggestion for the Bitcoin provision (options.enabled is
        false in config.btc.example.yaml); return nothing so the engine reports
        OPTION QUOTES UNAVAILABLE if it is ever asked."""
        return []

    def ticker(self) -> dict:
        resp = self._get(f"/v2/tickers/{self.symbol}")
        return resp.get("result") or {}
