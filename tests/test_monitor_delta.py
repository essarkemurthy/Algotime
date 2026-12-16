"""Bitcoin provision: Delta Exchange read-only client, 24x7 calendar, midnight
bar buckets, crypto config, levels-only engine mode. No network."""
import hashlib
import hmac
import json
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from algotime.monitor import delta                                    # noqa: E402
from algotime.monitor.calendar import MIDNIGHT_CLOSE, MarketCalendar, session_end   # noqa: E402
from algotime.monitor.config import load_config                        # noqa: E402
from algotime.monitor.delta import DeltaSource, from_epoch_s, sign, to_epoch_s   # noqa: E402
from algotime.monitor.engine import Engine                             # noqa: E402
from algotime.monitor.feed import AuthError, BarBuilder, FeedError, Poller   # noqa: E402
from algotime.monitor.health import Health                             # noqa: E402
from algotime.monitor.journal import Journal                           # noqa: E402
from algotime.monitor.notify import LogTransport, Notifier             # noqa: E402
from algotime.monitor.types import Bar1m                               # noqa: E402

ENV = {"DELTA_API_KEY": "key-1234abcd", "DELTA_API_SECRET": "s3cret", "DELTA_BASE_URL": "https://unit.test"}


class FakeHttp:
    """Records requests; answers from a dict of path -> (status, headers, body)."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, req, timeout):
        path = req.full_url.split("://", 1)[1].split("/", 1)[1].split("?", 1)[0]
        self.calls.append(req)
        status, headers, body = self.routes["/" + path]
        body = body(req) if callable(body) else body
        return status, headers, json.dumps(body) if not isinstance(body, str) else body


def candle_rows(start: datetime, n: int):
    return [{"time": to_epoch_s(start + timedelta(minutes=i)), "open": 100 + i, "high": 101 + i,
             "low": 99 + i, "close": 100.5 + i, "volume": 10} for i in range(n)]


# ── signing ──────────────────────────────────────────────────────────────────

def test_signature_prehash_and_hex():
    sig = sign("s3cret", "GET", "1700000000", "/v2/wallet/balances", "", "")
    exp = hmac.new(b"s3cret", b"GET1700000000/v2/wallet/balances", hashlib.sha256).hexdigest()
    assert sig == exp
    sig_q = sign("s3cret", "GET", "1700000000", "/v2/orders", "?product_id=1&state=open")
    assert sig_q == hmac.new(b"s3cret", b"GET1700000000/v2/orders?product_id=1&state=open",
                             hashlib.sha256).hexdigest()


def test_auth_headers_sent_only_when_needed():
    http = FakeHttp({"/v2/wallet/balances": (200, {}, {"success": True, "result": [{"asset_symbol": "INR"}]}),
                     "/v2/history/candles": (200, {}, {"success": True, "result": []})})
    src = DeltaSource("BTCUSD", env=ENV, opener=http, clock=lambda: 1700000000.4, sleep=lambda s: None)
    src._get("/v2/history/candles", {"resolution": "1m", "symbol": "BTCUSD", "start": 1, "end": 2})
    assert "Api-key" not in http.calls[0].headers and "Signature" not in http.calls[0].headers
    assert http.calls[0].headers["User-agent"].startswith("algotime-monitor")
    src._get("/v2/wallet/balances", auth=True)
    h = http.calls[1].headers
    assert h["Api-key"] == "key-1234abcd" and h["Timestamp"] == "1700000000"
    assert h["Signature"] == sign("s3cret", "GET", "1700000000", "/v2/wallet/balances")


def test_auth_required_without_keys():
    src = DeltaSource("BTCUSD", env={}, opener=FakeHttp({}))
    with pytest.raises(AuthError):
        src._get("/v2/wallet/balances", auth=True)


# ── read-only guarantees ─────────────────────────────────────────────────────

def test_only_allowed_paths():
    src = DeltaSource("BTCUSD", env=ENV, opener=FakeHttp({}))
    for bad in ("/v2/orders", "/v2/orders/batch", "/v2/positions/margin", "/v2/orders/leverage"):
        with pytest.raises(FeedError):
            src._get(bad)


def test_delta_module_has_no_write_verbs():
    src = (ROOT / "algotime" / "monitor" / "delta.py").read_text(encoding="utf-8")
    assert 'method="GET"' in src
    for verb in ('method="POST"', 'method="PUT"', 'method="DELETE"', "/v2/orders", "positions/margin"):
        assert verb not in src, verb


# ── errors ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("status,body", [
    (401, {"success": False, "error": {"code": "invalid_api_key"}}),
    (200, {"success": False, "error": {"code": "Signature Mismatch"}}),
    (401, {"error": "SignatureExpired", "message": "your signature has expired"}),
    (403, {"error": "UnauthorizedApiAccess", "message": "Api Key not authorised to access this endpoint"}),
    (200, {"success": False, "error": {"code": "ip_not_whitelisted_for_api_key"}}),
])
def test_auth_errors_map_to_autherror(status, body):
    http = FakeHttp({"/v2/wallet/balances": (status, {}, body)})
    src = DeltaSource("BTCUSD", env=ENV, opener=http)
    with pytest.raises(AuthError):
        src._get("/v2/wallet/balances", auth=True)


def test_rate_limit_is_feed_error_with_reset():
    http = FakeHttp({"/v2/history/candles": (429, {"X-RATE-LIMIT-RESET": "12345"}, {"error": "rate limit"})})
    src = DeltaSource("BTCUSD", env=ENV, opener=http)
    with pytest.raises(FeedError) as ei:
        src._get("/v2/history/candles", {"resolution": "1m"})
    assert "429" in str(ei.value) and "12345" in str(ei.value)


def test_success_false_is_feed_error_not_auth():
    http = FakeHttp({"/v2/products": (200, {}, {"success": False, "error": {"code": "bad_params"}})})
    src = DeltaSource("BTCUSD", env=ENV, opener=http)
    with pytest.raises(FeedError):
        src._get("/v2/products")


# ── candles ──────────────────────────────────────────────────────────────────

def test_epoch_roundtrip_is_ist():
    ts = datetime(2026, 12, 17, 9, 15)
    assert from_epoch_s(to_epoch_s(ts)) == ts
    assert to_epoch_s(datetime(1970, 1, 1, 5, 30)) == 0           # IST = UTC+5:30


def test_fetch_1m_chunks_and_dedupes():
    start = datetime(2026, 12, 15, 0, 0)
    seen = []

    def body(req):
        q = dict(p.split("=") for p in req.full_url.split("?", 1)[1].split("&"))
        s, e = int(q["start"]), int(q["end"])
        seen.append((s, e))
        # exchange returns inclusive bounds -> the boundary minute shows up twice
        n = (e - s) // 60 + 1
        return {"success": True, "result": candle_rows(from_epoch_s(s), n)}

    http = FakeHttp({"/v2/history/candles": (200, {}, body)})
    src = DeltaSource("BTCUSD", env=ENV, opener=http, sleep=lambda s: None)
    bars = src.fetch_1m(start, start + timedelta(minutes=3000))
    assert len(seen) == 2                                       # 1999-minute chunks
    assert all(e - s <= (delta.MAX_CANDLES - 1) * 60 for s, e in seen)
    assert len(bars) == 3001 and len({b.ts for b in bars}) == 3001
    assert bars[0].ts == start and bars[-1].ts == start + timedelta(minutes=3000)
    assert [b.ts for b in bars] == sorted(b.ts for b in bars)


def test_rows_to_bars_skips_garbage():
    rows = [{"time": to_epoch_s(datetime(2026, 1, 1)), "open": "1", "high": "2", "low": "0.5", "close": "1.5"},
            {"time": "x"}, {}]
    bars = delta.rows_to_bars(rows)
    assert len(bars) == 1 and bars[0].volume == 0


def test_connect_reports_product_and_masked_key():
    product = {"symbol": "BTCUSD", "contract_value": "0.001", "contract_type": "perpetual_futures",
               "underlying_asset": {"symbol": "BTC"}, "settling_asset": {"symbol": "INR"}}
    http = FakeHttp({"/v2/products": (200, {}, {"success": True, "result": [product]}),
                     "/v2/wallet/balances": (200, {}, {"success": True, "result": [{"asset_symbol": "INR"}]})})
    src = DeltaSource("BTCUSD", env=ENV, opener=http)
    label = src.connect()
    assert src.connected and "****abcd" in label and "key-1234abcd" not in label
    assert "settles INR" in label and src.product["contract_value"] == "0.001"


def test_connect_without_key_is_public_only():
    product = {"symbol": "BTCUSD", "contract_value": "0.001"}
    http = FakeHttp({"/v2/products": (200, {}, {"success": True, "result": [product]})})
    src = DeltaSource("BTCUSD", env={"DELTA_BASE_URL": "https://unit.test"}, opener=http)
    label = src.connect()
    assert "public candles only" in label and len(http.calls) == 1


def test_connect_dead_key_raises():
    product = {"symbol": "BTCUSD"}
    http = FakeHttp({"/v2/products": (200, {}, {"success": True, "result": [product]}),
                     "/v2/wallet/balances": (401, {}, {"success": False, "error": {"code": "invalid_api_key"}})})
    src = DeltaSource("BTCUSD", env=ENV, opener=http)
    with pytest.raises(AuthError):
        src.connect()
    assert not src.connected


def test_connect_unknown_symbol():
    http = FakeHttp({"/v2/products": (200, {}, {"success": True, "result": [{"symbol": "ETHUSD"}]})})
    with pytest.raises(FeedError):
        DeltaSource("BTCUSD", env=ENV, opener=http).connect()


# ── 24x7 calendar and midnight buckets ───────────────────────────────────────

def test_crypto_calendar():
    cal = MarketCalendar("crypto", (), time(0, 0), MIDNIGHT_CLOSE, time(0, 5))
    sat = date(2026, 12, 19)
    assert cal.is_trading_day(sat) and cal.next_trading_day(sat) == date(2026, 12, 20)
    assert cal.session_close(sat) == datetime(2026, 12, 20, 0, 0)
    assert cal.summary_at(sat) == datetime(2026, 12, 20, 0, 5)
    assert cal.summary_date(datetime(2026, 12, 20, 0, 6)) == sat
    assert cal.in_session(datetime(2026, 12, 19, 23, 59, 30))
    assert cal.sessions_back(sat, 3) == [date(2026, 12, 18), date(2026, 12, 17), date(2026, 12, 16)]


def test_nse_calendar_unchanged():
    cal = MarketCalendar("nse", (date(2026, 11, 10),))
    assert not cal.is_trading_day(date(2026, 11, 10)) and not cal.is_trading_day(date(2026, 12, 19))
    assert cal.next_trading_day(date(2026, 12, 18)) == date(2026, 12, 21)
    assert cal.summary_at(date(2026, 12, 18)) == datetime(2026, 12, 18, 15, 35)
    assert cal.summary_date(datetime(2026, 12, 18, 15, 40)) == date(2026, 12, 18)
    assert session_end(date(2026, 12, 18), time(15, 30)) == datetime(2026, 12, 18, 15, 30)


def test_barbuilder_last_bucket_before_midnight_is_full():
    bb = BarBuilder(5, time(0, 0), MIDNIGHT_CLOSE, 90)
    d = datetime(2026, 12, 19, 23, 55)
    assert bb.expected_minutes(d) == [d + timedelta(minutes=i) for i in range(5)]
    assert bb.bucket_of(datetime(2026, 12, 19, 23, 59)) == d
    bars = [Bar1m(d + timedelta(minutes=i), 1, 2, 0.5, 1.5, 1) for i in range(5)]
    out = bb.add(bars, now=datetime(2026, 12, 19, 23, 59, 30))
    assert len(out) == 1 and out[0].complete and out[0].ts == d
    assert bb.bucket_of(datetime(2026, 12, 20, 0, 0)) == datetime(2026, 12, 20, 0, 0)


def test_poller_from_midnight():
    class Src:
        def __init__(self):
            self.asked = []

        def fetch_1m(self, a, b):
            self.asked.append((a, b))
            return [Bar1m(datetime(2026, 12, 19, 0, i), 1, 1, 1, 1, 0) for i in range(3)]

    cfg = load_config(str(ROOT / "config.btc.example.yaml"), env={})
    src = Src()
    p = Poller(src, cfg.feed, lambda: datetime(2026, 12, 19, 0, 2, 30))
    res = p.poll()
    assert src.asked[0][0] == datetime(2026, 12, 19, 0, 0)
    assert [b.ts.minute for b in res.bars] == [0, 1]          # 00:02 is still forming


# ── config and engine ────────────────────────────────────────────────────────

def test_btc_example_config_loads():
    cfg = load_config(str(ROOT / "config.btc.example.yaml"), env={})
    assert cfg.is_crypto and cfg.exchange == "DELTA" and cfg.symbol == "BTCUSD"
    assert cfg.feed.session_close == MIDNIGHT_CLOSE and cfg.feed.session_open == time(0, 0)
    assert cfg.options.enabled is False and cfg.strategies == [] and cfg.levels_enabled
    assert cfg.calendar.continuous and cfg.inr_per_point == pytest.approx(0.09)


def test_bad_market_rejected(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("market: forex\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(str(p), env={})


def test_nse_example_config_defaults_unchanged():
    cfg = load_config(str(ROOT / "config.example.yaml"), env={})
    assert cfg.market == "nse" and cfg.inr_per_point == 1.0 and not cfg.calendar.continuous
    assert cfg.feed.session_close == time(15, 30)


def _btc_day(d: date, base: float):
    out = []
    for i in range(1440):
        px = base + i * 0.5
        out.append(Bar1m(datetime.combine(d, time(0, 0)) + timedelta(minutes=i), px, px + 5, px - 5, px + 1, 3))
    return out


def test_levels_only_engine_sets_prev_day_levels(tmp_path):
    cfg = load_config(str(ROOT / "config.btc.example.yaml"), env={})
    cfg.journal_path = str(tmp_path / "j.sqlite")
    transport = LogTransport()
    eng = Engine(cfg, [], Journal(cfg.journal_file), Notifier(transport), lambda: datetime(2026, 12, 19, 0, 1))
    hist = _btc_day(date(2026, 12, 17), 90000) + _btc_day(date(2026, 12, 18), 90500)
    eng.load_history(hist, exclude=date(2026, 12, 19))
    assert set(eng.sessions[5]) == {date(2026, 12, 17), date(2026, 12, 18)}
    assert len(eng.sessions[5][date(2026, 12, 18)]) == 288                  # 24h / 5m
    eng.start_day(date(2026, 12, 19))
    assert eng.levels.levels["PDH"] == pytest.approx(90500 + 1439 * 0.5 + 5)
    assert eng.levels.levels["PDL"] == pytest.approx(90500 - 5)
    # a cross of PDL fires one BTCUSD level message and no setup alert
    d = datetime(2026, 12, 19, 0, 0)
    outs = eng.on_1m([Bar1m(d, 90600, 90610, 90590, 90600, 1),
                      Bar1m(d + timedelta(minutes=1), 90600, 90600, 90400, 90400, 1)])
    assert outs == []
    assert any("BTCUSD crossed below PDL" in m for m, _ in transport.sent)


def test_health_summary_for_previous_day_on_24x7(tmp_path):
    cfg = load_config(str(ROOT / "config.btc.example.yaml"), env={})
    cfg.journal_path = str(tmp_path / "j.sqlite")
    sent = []
    h = Health(cfg, Journal(cfg.journal_file), sent.append)
    h.tick(datetime(2026, 12, 20, 0, 6), datetime(2026, 12, 20, 0, 4), True, 0)
    summaries = [m for m in sent if m.startswith("Daily summary")]
    assert len(summaries) == 1 and "19-Dec-2026" in summaries[0]
    h.tick(datetime(2026, 12, 20, 0, 7), datetime(2026, 12, 20, 0, 5), True, 0)
    assert len([m for m in sent if m.startswith("Daily summary")]) == 1


def test_main_refuses_without_strategy_or_levels(tmp_path, monkeypatch):
    from algotime.monitor import __main__ as m
    p = tmp_path / "c.yaml"
    p.write_text("market: crypto\nexchange: DELTA\nsymbol: BTCUSD\nlevels_enabled: false\n"
                 f"log_path: {(tmp_path / 'l.log').as_posix()}\n", encoding="utf-8")
    assert m.main(["--config", str(p), "--dry-run"]) == 2


def test_make_source_picks_delta_for_crypto():
    from algotime.monitor.__main__ import make_source
    cfg = load_config(str(ROOT / "config.btc.example.yaml"), env={})
    assert isinstance(make_source(cfg), DeltaSource)


def test_levels_quiet_on_restart_rebuild(tmp_path):
    cfg = load_config(str(ROOT / "config.btc.example.yaml"), env={})
    cfg.journal_path = str(tmp_path / "j.sqlite")
    transport = LogTransport()
    now = datetime(2026, 12, 19, 6, 0)
    eng = Engine(cfg, [], Journal(cfg.journal_file), Notifier(transport), lambda: now)
    eng.load_history(_btc_day(date(2026, 12, 18), 90500), exclude=date(2026, 12, 19))
    eng.start_day(date(2026, 12, 19), restarted=True)
    d = datetime(2026, 12, 19, 0, 0)
    old = [Bar1m(d, 90600, 90610, 90590, 90600, 1), Bar1m(d + timedelta(minutes=1), 90600, 90600, 90400, 90400, 1)]
    fresh = [Bar1m(now - timedelta(minutes=2), 90400, 90400, 90390, 90395, 1),
             Bar1m(now - timedelta(minutes=1), 90395, 91000, 90395, 91000, 1)]       # up through PDL (fired), CPR bottom and P
    eng.on_1m(old + fresh, now)
    texts = [m for m, _ in transport.sent]
    assert not any("crossed below PDL" in m for m in texts)        # 6 hours old: journaled quiet
    assert "PDL" in eng.levels.fired
    assert any("LEVEL 05:59" in m and "crossed above P " in m for m in texts)   # fresh crosses are announced
    assert not any("crossed above PDL" in m for m in texts)        # one message per level per day


def test_summary_not_resent_after_restart(tmp_path):
    cfg = load_config(str(ROOT / "config.btc.example.yaml"), env={})
    cfg.journal_path = str(tmp_path / "j.sqlite")
    j = Journal(cfg.journal_file)
    sent = []
    Health(cfg, j, sent.append).tick(datetime(2026, 12, 20, 0, 6), None, True, 0)
    assert sum(m.startswith("Daily summary") for m in sent) == 1
    sent2 = []
    Health(cfg, Journal(cfg.journal_file), sent2.append).tick(datetime(2026, 12, 20, 2, 0), None, True, 0)
    assert not any(m.startswith("Daily summary") for m in sent2)
