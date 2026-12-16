"""algotime.monitor tests (pytest). Synthetic data only; the 20-day historical
parity test lives in test_monitor_parity_db.py (skips without DB_URL)."""
from __future__ import annotations

import random
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest

from algotime.monitor import guards as G
from algotime.monitor.config import GuardConfig, MonitorConfig, OptionConfig, load_config
from algotime.monitor.engine import Engine
from algotime.monitor.feed import AuthError, BarBuilder, FeedConfig, FeedError, Poller, rows_to_bars
from algotime.monitor.health import Health
from algotime.monitor.journal import Journal
from algotime.monitor.notify import CommandRouter, LogTransport, Notifier, format_alert
from algotime.monitor.options import Quote, build_suggestion, format_line, quotes_from_rows, unavailable
from algotime.monitor.registry import (LoadedStrategy, OrbCprAdapter, OrbxAdapter, StrategyRefused,
                                       hypothesis_overrides, ledger_rows, load_strategy)
from algotime.monitor.types import FAILED, LONG, SHORT, UNVALIDATED, Bar1m
from scripts.replay import replay
from strategies import orb_cpr_nifty as OC
from strategies import orbx_nifty as OX
from tests.monitor_fixtures import StubAdapter, gen_day, gen_history, mk_sig, stub_strategy, write_ledger

D = date(2026, 3, 10)           # a Tuesday


def cfg_no_options() -> MonitorConfig:
    c = MonitorConfig()
    c.options.enabled = False
    return c


def run_day(engine: Engine, bars, d: date):
    engine.start_day(d)
    outs = []
    for b in bars:
        outs += engine.on_1m([b], b.ts + timedelta(minutes=1))
    engine.end_day(datetime.combine(d, time(15, 30)))
    return outs


# ── bar builder / partial data ───────────────────────────────────────────────

class TestBarBuilder:
    def test_complete_bucket_aggregates_like_resample(self):
        bb = BarBuilder(5)
        bars = gen_day(D, 100.0, random.Random(1))[:5]
        out = bb.add(bars, now=datetime.combine(D, time(9, 20)))
        assert len(out) == 1 and out[0].complete
        b = out[0].bar
        assert b.ts == datetime.combine(D, time(9, 15))
        assert b.open == bars[0].open and b.close == bars[-1].close
        assert b.high == max(x.high for x in bars) and b.low == min(x.low for x in bars)

    def test_bucket_not_closed_until_complete_or_proven_over(self):
        bb = BarBuilder(5)
        bars = gen_day(D, 100.0, random.Random(2))
        assert bb.add(bars[:4], now=datetime.combine(D, time(9, 19, 30))) == []        # 4 of 5 minutes
        assert bb.pending == [datetime.combine(D, time(9, 15))]
        out = bb.add([bars[4]], now=datetime.combine(D, time(9, 20, 5)))
        assert len(out) == 1 and out[0].complete

    def test_missing_minute_flags_incomplete_when_later_bar_arrives(self):
        bb = BarBuilder(5)
        bars = gen_day(D, 100.0, random.Random(3))
        holed = bars[:2] + bars[3:5]                      # 09:17 missing
        assert bb.add(holed, now=datetime.combine(D, time(9, 20))) == []   # not full, nothing later yet
        out = bb.add([bars[5]], now=datetime.combine(D, time(9, 21)))      # 09:20 bar proves 09:15 over
        assert len(out) == 1
        assert not out[0].complete and out[0].present == 4
        assert out[0].missing == (datetime.combine(D, time(9, 17)),)

    def test_missing_minute_flags_incomplete_on_grace_timeout(self):
        bb = BarBuilder(5, grace_seconds=90)
        bars = gen_day(D, 100.0, random.Random(4))
        assert bb.add(bars[:4], now=datetime.combine(D, time(9, 20, 30))) == []   # 09:19 never comes
        out = bb.add([], now=datetime.combine(D, time(9, 21, 31)))
        assert len(out) == 1 and not out[0].complete

    def test_pre_open_and_post_close_minutes_ignored(self):
        bb = BarBuilder(5)
        extra = [Bar1m(datetime.combine(D, time(9, 9)), 1, 1, 1, 1),
                 Bar1m(datetime.combine(D, time(15, 30)), 1, 1, 1, 1)]
        assert bb.add(extra, now=datetime.combine(D, time(15, 40))) == [] and bb.pending == []

    def test_last_bucket_sizes(self):
        assert len(BarBuilder(15).expected_minutes(datetime.combine(D, time(15, 15)))) == 15
        assert len(BarBuilder(30).expected_minutes(datetime.combine(D, time(15, 15)))) == 15

    def test_no_signal_on_incomplete_bar(self):
        j = Journal()
        eng = Engine(cfg_no_options(), [stub_strategy(fire_k=1)], j, Notifier(LogTransport()), datetime.now)
        bars = gen_day(D, 100.0, random.Random(5))
        holed = [b for b in bars if b.ts != datetime.combine(D, time(9, 22))]   # hole inside bar k=1
        outs = run_day(eng, holed, D)
        assert len(outs) == 1 and not outs[0].sent and "incomplete_bar" in outs[0].guards
        assert len(eng.incomplete_bars) == 1 and j.events_on(D, "incomplete_bar")


# ── poller ───────────────────────────────────────────────────────────────────

class FakeSource:
    def __init__(self, bars, fail=None):
        self.bars, self.fail, self.calls = bars, fail, 0

    def fetch_1m(self, a, b):
        self.calls += 1
        if self.fail:
            raise self.fail
        return [x for x in self.bars if a <= x.ts <= b]

    def fetch_chain(self, expiry, right):
        return []


class TestPoller:
    def test_in_progress_minute_is_dropped_and_no_duplicates(self):
        bars = gen_day(D, 100.0, random.Random(6))
        now = [datetime.combine(D, time(9, 20, 15))]
        p = Poller(FakeSource(bars), FeedConfig(), lambda: now[0])
        r = p.poll(D)
        assert [b.ts.time() for b in r.bars] == [time(9, 15), time(9, 16), time(9, 17), time(9, 18), time(9, 19)]
        now[0] = datetime.combine(D, time(9, 21, 2))
        r2 = p.poll(D)
        assert [b.ts.time() for b in r2.bars] == [time(9, 20)]
        assert p.last_bar_ts == datetime.combine(D, time(9, 20))

    def test_backoff_and_auth_error(self):
        now = datetime.combine(D, time(10, 0))
        p = Poller(FakeSource([], fail=FeedError("boom")), FeedConfig(backoff_seconds=[30, 60, 120]), lambda: now)
        r = p.poll(D)
        assert r.error == "boom" and not r.auth_error and p.next_poll_at == now + timedelta(seconds=30)
        p.poll(D)
        p.poll(D)
        p.poll(D)
        assert p.failures == 4 and p.next_poll_at == now + timedelta(seconds=120)
        p2 = Poller(FakeSource([], fail=AuthError("Session key is expired")), FeedConfig(), lambda: now)
        assert p2.poll(D).auth_error

    def test_rows_to_bars_parses_breeze_shapes(self):
        rows = [{"datetime": "2026-03-10 09:15:00", "open": "1", "high": "2", "low": "0.5", "close": "1.5",
                 "volume": "0"},
                {"datetime": "2026-03-10T09:16:00", "open": 1, "high": 2, "low": 0.5, "close": 1.5}]
        assert [b.ts.time() for b in rows_to_bars(rows)] == [time(9, 15), time(9, 16)]


# ── no lookahead ─────────────────────────────────────────────────────────────

class TestNoLookahead:
    def _signals(self, bars, strat):
        eng = Engine(cfg_no_options(), [strat], Journal(), Notifier(LogTransport()), datetime.now)
        eng.load_history(gen_history(date(2026, 1, 5), 40, seed=11), exclude=D)
        outs = run_day(eng, bars, D)
        return [(o.sig.signal_ts, o.sig.direction, o.sig.stop_dist, o.sig.entry_ref) for o in outs]

    def test_mutating_future_bars_does_not_change_earlier_signal(self):
        base = None
        for seed in range(12, 40):                       # find a synthetic trending day on which ORBX fires
            bars = gen_day(D, 20000.0, random.Random(seed), drift=1.5)
            ad = OrbxAdapter()
            ad.status = UNVALIDATED
            base = self._signals(bars, LoadedStrategy(ad, UNVALIDATED, {}))
            if base:
                break
        assert base, "no synthetic day produced an ORBX signal"
        sig_ts = base[0][0]
        mutated = [b if b.ts < sig_ts else Bar1m(b.ts, b.open, b.high + 500, b.low - 500, b.close - 300, 0)
                   for b in bars]
        ad2 = OrbxAdapter()
        ad2.status = UNVALIDATED
        after = self._signals(mutated, LoadedStrategy(ad2, UNVALIDATED, {}))
        assert after[0] == base[0]

    def test_signal_only_sees_completed_bars(self):
        """The stub records the bar index on every call: no call happens before
        the bucket's last minute has been delivered."""
        ad = StubAdapter(fire_k=3)
        ad.status = UNVALIDATED
        eng = Engine(cfg_no_options(), [LoadedStrategy(ad, UNVALIDATED, {})], Journal(),
                     Notifier(LogTransport()), datetime.now)
        bars = gen_day(D, 100.0, random.Random(13))
        eng.start_day(D)
        for b in bars[:19]:                 # through 09:33 -> buckets 09:15, 09:20, 09:25 closed; 09:30 open
            eng.on_1m([b], b.ts + timedelta(minutes=1))
        assert ad.calls == [0, 1, 2]
        eng.on_1m([bars[19]], bars[19].ts + timedelta(minutes=1))   # 09:34 completes the 09:30 bucket
        assert ad.calls == [0, 1, 2, 3]


# ── dedupe / restart ─────────────────────────────────────────────────────────

class TestDedupeRestart:
    def test_restart_mid_session_produces_no_duplicate_alert(self, tmp_path):
        jpath = tmp_path / "j.sqlite"
        bars = gen_day(D, 100.0, random.Random(14))
        t1 = LogTransport()
        eng = Engine(cfg_no_options(), [stub_strategy(fire_k=4)], Journal(jpath), Notifier(t1), datetime.now)
        eng.start_day(D)
        for b in bars[:40]:                                 # through 09:54: the k=4 bar (09:35) fired
            eng.on_1m([b], b.ts + timedelta(minutes=1))
        assert len(t1.sent) == 1
        t2 = LogTransport()                                 # restart: fresh engine, same journal, rebuild morning
        eng2 = Engine(cfg_no_options(), [stub_strategy(fire_k=4)], Journal(jpath), Notifier(t2),
                      lambda: datetime.combine(D, time(9, 55)))
        eng2.start_day(D, restarted=True)
        eng2.on_1m(bars[:40], datetime.combine(D, time(9, 55)))
        assert t2.sent == []
        assert len(Journal(jpath).signals_on(D)) == 1

    def test_stale_signal_after_restart_is_journaled_not_sent(self):
        bars = gen_day(D, 100.0, random.Random(15))
        t = LogTransport()
        eng = Engine(cfg_no_options(), [stub_strategy(fire_k=4)], Journal(), Notifier(t),
                     lambda: datetime.combine(D, time(11, 0)))
        eng.start_day(D, restarted=True)
        outs = eng.on_1m(bars[:60], datetime.combine(D, time(11, 0)))
        assert len(outs) == 1 and not outs[0].sent and G.G_STALE in outs[0].guards and t.sent == []

    def test_journal_dedupe_key_is_unique(self):
        j = Journal()
        sig = mk_sig()
        assert not j.has_key(sig.key())
        j.record_signal(sig, datetime.now(), [], None, None, True, "x")
        assert j.has_key(sig.key())
        with pytest.raises(Exception):
            j.record_signal(sig, datetime.now(), [], None, None, True, "x")


# ── guards ───────────────────────────────────────────────────────────────────

class TestGuards:
    def setup_method(self):
        self.g = G.Guards(GuardConfig(), lot_size=65)
        self.now = datetime(2026, 3, 10, 9, 51)

    def ctx(self, **kw):
        base = dict(sig=mk_sig(), now=self.now, bar_minutes=5)
        base.update(kw)
        return G.GuardContext(**base)

    def test_clean_signal_passes(self):
        assert self.g.evaluate(self.ctx()).ok

    def test_daily_loss_limit(self):
        assert G.G_DAILY_LOSS not in self.g.evaluate(self.ctx(realised_inr=-3749)).triggered
        assert G.G_DAILY_LOSS in self.g.evaluate(self.ctx(realised_inr=-3750)).triggered

    def test_max_alerts(self):
        assert G.G_MAX_ALERTS not in self.g.evaluate(self.ctx(alerts_today=1)).triggered
        assert G.G_MAX_ALERTS in self.g.evaluate(self.ctx(alerts_today=2)).triggered

    def test_cutoff_1400(self):
        ok = mk_sig(signal_ts=datetime(2026, 3, 10, 14, 0))
        late = mk_sig(signal_ts=datetime(2026, 3, 10, 14, 5))
        assert G.G_CUTOFF not in self.g.evaluate(self.ctx(sig=ok)).triggered
        assert G.G_CUTOFF in self.g.evaluate(self.ctx(sig=late)).triggered

    def test_first_bars_and_hypothesis_override(self):
        early = mk_sig(bar_index=2)
        assert G.G_FIRST_BARS in self.g.evaluate(self.ctx(sig=early)).triggered
        assert G.G_FIRST_BARS not in self.g.evaluate(self.ctx(sig=mk_sig(bar_index=3))).triggered
        assert G.G_FIRST_BARS not in self.g.evaluate(self.ctx(sig=early, min_bar_override=0)).triggered

    def test_risk_cap_index_and_spread(self):
        assert G.G_RISK not in self.g.evaluate(self.ctx(sig=mk_sig(stop_dist=35))).triggered      # 2,275
        assert G.G_RISK in self.g.evaluate(self.ctx(sig=mk_sig(stop_dist=36))).triggered          # 2,340
        assert G.G_RISK in self.g.evaluate(self.ctx(spread_max_loss_inr=2301)).triggered
        assert G.G_RISK not in self.g.evaluate(self.ctx(spread_max_loss_inr=2300)).triggered

    def test_gap_guard(self):
        small = mk_sig(day_open=20099.0, prev_close=20000.0, atr=100.0)
        big = mk_sig(day_open=20101.0, prev_close=20000.0, atr=100.0)
        assert G.G_GAP not in self.g.evaluate(self.ctx(sig=small)).triggered
        assert G.G_GAP in self.g.evaluate(self.ctx(sig=big)).triggered
        assert G.G_GAP in self.g.evaluate(self.ctx(sig=mk_sig(day_open=19899.0, prev_close=20000.0))).triggered

    def test_cooldown_after_alert_and_after_exit(self):
        s = mk_sig(signal_ts=datetime(2026, 3, 10, 10, 0))
        t = lambda h, m: datetime(2026, 3, 10, h, m)
        assert G.G_COOLDOWN in self.g.evaluate(self.ctx(sig=s, last_alert_ts=t(9, 50))).triggered
        assert G.G_COOLDOWN not in self.g.evaluate(self.ctx(sig=s, last_alert_ts=t(9, 45))).triggered
        assert G.G_COOLDOWN in self.g.evaluate(self.ctx(sig=s, last_exit_ts=t(9, 55))).triggered
        assert G.G_COOLDOWN not in self.g.evaluate(self.ctx(sig=s, last_exit_ts=t(9, 45))).triggered

    def test_paused(self):
        assert G.G_PAUSED in self.g.evaluate(self.ctx(paused=True)).triggered

    def test_engine_logs_suppression_instead_of_alerting(self):
        t = LogTransport()
        j = Journal()
        eng = Engine(cfg_no_options(), [stub_strategy(fire_k=4, stop_dist=80.0)], j, Notifier(t), datetime.now)
        outs = run_day(eng, gen_day(D, 100.0, random.Random(16)), D)
        assert len(outs) == 1 and not outs[0].sent and G.G_RISK in outs[0].guards
        assert t.sent == [] and j.signals_on(D)[0]["decision"] == "SUPPRESSED"

    def test_config_values_drive_guards(self, tmp_path):
        p = tmp_path / "c.yaml"
        p.write_text("guards:\n  max_alerts_per_day: 5\n  cutoff: '13:30'\n  risk_cap_inr: 5000\n"
                     "options:\n  lot_size: 75\n", encoding="utf-8")
        c = load_config(str(p), env={})
        assert c.guards.max_alerts_per_day == 5 and c.guards.cutoff == time(13, 30)
        assert c.guards.risk_cap_inr == 5000 and c.options.lot_size == 75
        g = G.Guards(c.guards, c.options.lot_size)
        assert g.evaluate(G.GuardContext(sig=mk_sig(stop_dist=60), now=self.now, bar_minutes=5)).ok


# ── feed failure / health ────────────────────────────────────────────────────

class TestHealth:
    def test_stall_and_recovery_messages_exactly_once(self):
        t = LogTransport()
        h = Health(MonitorConfig(), Journal(), t.send)
        t0 = datetime.combine(D, time(10, 0))
        h.tick(t0, t0 - timedelta(minutes=1), True, 0)                   # fresh bar -> heartbeat only
        for m in range(1, 8):                                              # bars stop; 7 ticks
            h.tick(t0 + timedelta(minutes=m), t0 - timedelta(minutes=1), False, m)
        assert sum(1 for s, _ in t.sent if s.startswith("FEED STALLED")) == 1
        h.tick(t0 + timedelta(minutes=8), t0 + timedelta(minutes=7), True, 0)
        h.tick(t0 + timedelta(minutes=9), t0 + timedelta(minutes=8), True, 0)
        assert sum(1 for s, _ in t.sent if s.startswith("FEED RECOVERED")) == 1

    def test_heartbeat_every_30_minutes_and_summary_once(self):
        t = LogTransport()
        h = Health(MonitorConfig(), Journal(), t.send)
        for m in range(0, 61, 5):
            now = datetime.combine(D, time(10, 0)) + timedelta(minutes=m)
            h.tick(now, now - timedelta(minutes=1), True, 0)
        assert sum(1 for s, _ in t.sent if s.startswith("alive")) == 3   # 10:00, 10:30, 11:00
        for m in (0, 1, 2):
            now = datetime.combine(D, time(15, 35)) + timedelta(minutes=m)
            h.tick(now, datetime.combine(D, time(15, 29)), True, 0)
        assert sum(1 for s, _ in t.sent if s.startswith("Daily summary")) == 1

    def test_session_expired_sent_once_per_retry_window(self, tmp_path):
        from algotime.monitor.__main__ import LiveRunner
        c = MonitorConfig()
        c.journal_path = str(tmp_path / "j.sqlite")
        r = LiveRunner(c, [stub_strategy()], dry_run=True, history="breeze")

        class Dead:
            connected = False
            LOGIN_URL = "x"

            def connect(self):
                raise AuthError("Session key is expired.")

        r.source = Dead()
        assert r.connect() is False
        assert r.connect() is False          # inside the 2-minute retry window: no second message
        assert sum(1 for s, _ in r.transport.sent if s.startswith("SESSION EXPIRED")) == 1


# ── options ──────────────────────────────────────────────────────────────────

def chain_rows(strikes, right="Call", bid_ask=None, ltp=None):
    rows = []
    for s in strikes:
        q = (bid_ask or {}).get(s)
        r = {"strike_price": str(s), "right": right, "expiry_date": "17-Mar-2026", "ltp": str((ltp or {}).get(s, 0))}
        if q:
            r["best_bid_price"], r["best_offer_price"] = str(q[0]), str(q[1])
        rows.append(r)
    return rows


class TestOptions:
    def test_legs_for_hand_computed_fixture(self):
        quotes = {20000: Quote(20000, 120.0, 120.5, 120.2, False), 20150: Quote(20150, 60.0, 60.5, 60.2, False)}
        s = build_suggestion(LONG, 20010.0, quotes, date(2026, 3, 17), OptionConfig())
        assert s.ok and s.right == "CE" and s.long_strike == 20000 and s.short_strike == 20150
        assert s.debit_ask == pytest.approx(120.5 - 60.0)               # long ask - short bid
        assert s.debit_mid == pytest.approx(120.25 - 60.25)
        assert s.max_loss_inr == pytest.approx(60.5 * 65)
        assert s.premium_stop == pytest.approx(60.5 * 0.6)
        assert s.spread_points == pytest.approx(0.5 + 0.5)             # 1.0 pt = 1.7% of the debit: not wide
        assert not s.wide and not s.stale
        line = format_line(s)
        assert "BUY 20,000 CE" in line and "SELL 20,150 CE" in line and "max loss" in line

    def test_short_signal_uses_puts_below_atm(self):
        quotes = {20000: Quote(20000, 100.0, 101.0, 100.5, False), 19850: Quote(19850, 50.0, 51.0, 50.5, False)}
        s = build_suggestion(SHORT, 19990.0, quotes, date(2026, 3, 17), OptionConfig())
        assert s.ok and s.right == "PE" and s.long_strike == 20000 and s.short_strike == 19850

    def test_wide_spread_flag(self):
        quotes = {20000: Quote(20000, 110.0, 130.0, 120.0, False), 20150: Quote(20150, 55.0, 65.0, 60.0, False)}
        s = build_suggestion(LONG, 20000.0, quotes, date(2026, 3, 17), OptionConfig())
        assert s.wide and "WIDE SPREAD" in s.note

    def test_stale_flag(self):
        quotes = {20000: Quote(20000, 120.0, 122.0, 121.0, False), 20150: Quote(20150, 60.0, 61.0, 60.5, False)}
        now = datetime(2026, 3, 10, 10, 0)
        s = build_suggestion(LONG, 20000.0, quotes, date(2026, 3, 17), OptionConfig(),
                             fetched_at=now - timedelta(seconds=200), now=now)
        assert s.stale

    def test_unavailable_fallback_and_alert_still_goes(self):
        s = build_suggestion(LONG, 20000.0, {}, None, OptionConfig())
        assert not s.ok and s.note.startswith("OPTION QUOTES UNAVAILABLE")
        text = format_alert(mk_sig(), unavailable(LONG, "chain failed"), G.GuardResult(), 65)
        assert "OPTION QUOTES UNAVAILABLE" in text and text.startswith("[UNVALIDATED]")

    def test_quotes_from_rows_falls_back_to_ltp(self):
        q = quotes_from_rows(chain_rows([20000, 20050], bid_ask={20000: (1, 2)}, ltp={20050: 9}), "CE")
        assert q[20000].bid == 1 and not q[20000].from_ltp
        assert q[20050].bid == 9 and q[20050].ask == 9 and q[20050].from_ltp
        assert quotes_from_rows(chain_rows([20000], right="Put"), "CE") == {}


# ── alert text / journal / router ────────────────────────────────────────────

class TestAlertAndJournal:
    def test_alert_format_12_lines_status_first(self):
        text = format_alert(mk_sig(), None, G.GuardResult(), 65)
        lines = text.splitlines()
        assert 1 <= len(lines) <= 12
        assert lines[0].startswith("[UNVALIDATED] STUB LONG  NIFTY  09:50 bar close")
        assert "Stop: 19,980 (-20 pts)" in lines[1] and "Target: 20,030 (+30 pts)" in lines[1]
        assert "R = 20 pts" in lines[2] and "BE after +1R" in lines[2] and "exit 15:15" in lines[2]
        assert "Suppress if:" in lines[-1]

    def test_approve_records_only_and_tracks_outcome(self):
        t = LogTransport()
        j = Journal()
        clock = [datetime.combine(D, time(9, 15))]
        eng = Engine(cfg_no_options(), [stub_strategy(fire_k=4, stop_dist=20.0)], j, Notifier(t), lambda: clock[0])
        router = CommandRouter(eng, eng.notifier, lambda: clock[0])
        bars = gen_day(D, 100.0, random.Random(17), drift=0.0, vol=3.0)
        eng.start_day(D)
        for b in bars[:30]:
            clock[0] = b.ts + timedelta(minutes=1)
            eng.on_1m([b], clock[0])
        sid = j.signals_on(D)[0]["id"]
        router.handle({"callback": f"approve:{sid}"})
        assert j.signal(sid)["decision"] == "APPROVE"
        for b in bars[30:]:
            clock[0] = b.ts + timedelta(minutes=1)
            eng.on_1m([b], clock[0])
        eng.end_day(datetime.combine(D, time(15, 30)))
        outs = j.outcomes_on(D)
        assert len(outs) == 1 and outs[0]["exit_reason"] in ("stop", "be_stop", "target", "time", "eod")
        assert any(s.startswith("Outcome #") for s, _ in t.sent)
        assert j.realised_on(D) == pytest.approx(outs[0]["realised_inr"])

    def test_pnl_report_overrides_tracked_pnl_and_commands(self):
        t = LogTransport()
        j = Journal()
        now = datetime.combine(D, time(11, 0))
        eng = Engine(cfg_no_options(), [stub_strategy()], j, Notifier(t), lambda: now)
        router = CommandRouter(eng, eng.notifier, lambda: now)
        router.handle({"text": "/pnl -1200"})
        assert j.realised_on(D) == -1200.0
        router.handle({"text": "/pause"})
        assert eng.paused and j.get_state("paused") == "1"
        router.handle({"text": "/resume"})
        assert not eng.paused
        router.handle({"text": "/status"})
        assert any(s.startswith("status") for s, _ in t.sent)
        router.handle({"text": "/levels"})
        assert any(s.startswith("Levels") for s, _ in t.sent)

    def test_snooze_resends_after_15_minutes(self):
        t = LogTransport()
        j = Journal()
        clock = [datetime.combine(D, time(10, 0))]
        eng = Engine(cfg_no_options(), [stub_strategy()], j, Notifier(t), lambda: clock[0])
        sid = j.record_signal(mk_sig(), clock[0], [], None, None, True, "ALERT TEXT")
        router = CommandRouter(eng, eng.notifier, lambda: clock[0])
        router.handle({"callback": f"snooze:{sid}"})
        n = len(t.sent)
        clock[0] += timedelta(minutes=14)
        router.tick()
        assert len(t.sent) == n
        clock[0] += timedelta(minutes=2)
        router.tick()
        assert len(t.sent) == n + 1 and "snoozed" in t.sent[-1][0]


# ── status gating / registry ─────────────────────────────────────────────────

class TestStatusGating:
    def test_real_ledger_parses_and_failed_refuses(self):
        rows = ledger_rows(Path("hypotheses/ledger.md"))
        assert rows["ORBX-15"] == FAILED and rows["PCL-15"] == FAILED and rows["ORB-CPR-15"] == FAILED
        with pytest.raises(StrategyRefused, match="FAILED"):
            load_strategy("orbx15")

    def test_unvalidated_loads_and_tags_alerts(self, tmp_path):
        hyp = write_ledger(tmp_path, {"ORBX-15": "UNVALIDATED (paper phase)", "PCL-15": "**FAIL**, frozen"})
        ls = load_strategy("orbx15", hyp, hyp / "ledger.md")
        assert ls.status == UNVALIDATED and ls.adapter.status == UNVALIDATED
        with pytest.raises(StrategyRefused):
            load_strategy("pcl15", hyp, hyp / "ledger.md")
        text = format_alert(mk_sig(strategy="orbx15", status=ls.status), None, G.GuardResult(), 65)
        assert text.startswith("[UNVALIDATED] ORBX15")

    def test_passed_gates_status_and_missing_pieces(self, tmp_path):
        hyp = write_ledger(tmp_path, {"ORBX-15": "PASSED gates 2027-01-01"})
        assert load_strategy("orbx15", hyp, hyp / "ledger.md").status == "PASSED_GATES"
        (hyp / "ORBX-15.md").unlink()
        with pytest.raises(StrategyRefused, match="hypothesis file"):
            load_strategy("orbx15", hyp, hyp / "ledger.md")
        with pytest.raises(StrategyRefused, match="not in the registry"):
            load_strategy("orb15_plain", hyp, hyp / "ledger.md")
        hyp2 = write_ledger(tmp_path / "b", {"OTHER-1": "UNVALIDATED"})
        (hyp2 / "ORBX-15.md").write_text("# x\n", encoding="utf-8")
        with pytest.raises(StrategyRefused, match="no row"):
            load_strategy("orbx15", hyp2, hyp2 / "ledger.md")

    def test_hypothesis_override_parsing(self, tmp_path):
        p = tmp_path / "H.md"
        p.write_text("# H\n\n## Monitor\n- monitor.min_bar_index: 0\n", encoding="utf-8")
        assert hypothesis_overrides(p) == {"min_bar_index": "0"}


# ── parity on synthetic data (always runs) ───────────────────────────────────

def _df(bars):
    import pandas as pd
    return pd.DataFrame([(b.ts, b.open, b.high, b.low, b.close, b.volume) for b in bars],
                        columns=["ts", "open", "high", "low", "close", "volume"])


class TestParitySynthetic:
    @pytest.mark.parametrize("module,adapter_cls,drifts,open_mult", [
        (OX, OrbxAdapter, (-2.0, -0.5, 0.0, 0.5, 2.0), 1.0),
        (OC, OrbCprAdapter, (-0.4, -0.15, 0.0, 0.15, 0.4), 3.0),     # ORB-CPR needs OR >= 0.2 ATR
    ])
    def test_replay_signals_equal_backtest_signals(self, module, adapter_cls, drifts, open_mult):
        bars = gen_history(date(2026, 1, 5), 45, seed=21, open_vol_mult=open_mult,
                           drift_fn=lambda i, rng: rng.choice(drifts))
        days = sorted({b.ts.date() for b in bars})
        test_days = days[-12:]
        P = module.Params()
        sessions = (module.prepare(_df(bars), P) if hasattr(module, "prepare")
                    else module.split_sessions(module.resample_5m(_df(bars), P), P))
        feats = module.daily_features(sessions, P)
        trades, _ = module.run(sessions, feats, P, days=test_days)
        ref = sorted((t.trade_date, t.direction, t.signal_ts, round(t.stop_dist, 6)) for t in trades)
        ad = adapter_cls()
        ad.status = UNVALIDATED
        res = replay(bars, test_days, [LoadedStrategy(ad, UNVALIDATED, {})], cfg_no_options())
        got = sorted((o.sig.trade_date, o.sig.direction, o.sig.signal_ts, round(o.sig.stop_dist, 6))
                     for outs in res.values() for o in outs)
        assert got == ref
        assert len(ref) > 0, "fixture produced no signals; strengthen the drift"
