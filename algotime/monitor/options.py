"""
Option suggestion for an index signal: a debit vertical in the signal's
direction (buy ATM, sell ATM +/- width), one lot, from live Breeze option-chain
quotes on the nearest weekly expiry that is at least `min_sessions_to_expiry`
sessions away. Informational only: the validated quantity is the index signal.

Reuses `strategies.orb_cpr_nifty.plan_spread` for the leg arithmetic and
`pick_expiry` / `expiry_candidates_after` for the expiry roll.
"""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from strategies.orb_cpr_nifty import SpreadParams, plan_spread, sessions_until
from trade_engine.symbols import expiry_candidates_after, parse_breeze_expiry
from .config import OptionConfig
from .types import LONG

log = logging.getLogger("monitor.options")

UNAVAILABLE = "OPTION QUOTES UNAVAILABLE"


@dataclass
class Quote:
    strike: int
    bid: float
    ask: float
    ltp: float
    from_ltp: bool          # True when the chain had no bid/ask and ltp stood in for both


@dataclass
class Suggestion:
    ok: bool
    direction: str
    right: str = ""
    expiry: Optional[date] = None
    long_strike: int = 0
    short_strike: int = 0
    long_bid: float = 0.0
    long_ask: float = 0.0
    short_bid: float = 0.0
    short_ask: float = 0.0
    debit_mid: float = 0.0
    debit_ask: float = 0.0
    lot: int = 0
    max_loss_inr: float = 0.0
    premium_stop: float = 0.0
    spread_points: float = 0.0
    wide: bool = False
    stale: bool = False
    note: str = ""

    def as_dict(self) -> dict:
        d = asdict(self)
        d["expiry"] = self.expiry.isoformat() if self.expiry else None
        return d


def unavailable(direction: str, reason: str) -> Suggestion:
    return Suggestion(ok=False, direction=direction, note=f"{UNAVAILABLE}: {reason}")


def quotes_from_rows(rows: Iterable[dict], right: str) -> Dict[int, Quote]:
    """Breeze chain rows -> {strike: Quote} for one right ('CE'|'PE')."""
    want = "call" if right == "CE" else "put"
    out: Dict[int, Quote] = {}
    for r in rows:
        try:
            side = str(r.get("right", "")).lower()
            if want not in side:
                continue
            strike = int(float(r.get("strike_price") or 0))
            if strike <= 0:
                continue
            ltp = float(r.get("ltp") or 0)
            bid = float(r.get("best_bid_price") or 0)
            ask = float(r.get("best_offer_price") or 0)
            from_ltp = not (bid > 0 and ask > 0)
            if from_ltp:
                bid = ask = ltp
            out[strike] = Quote(strike, bid, ask, ltp, from_ltp)
        except (TypeError, ValueError):
            continue
    return out


def build_suggestion(direction: str, spot: float, quotes: Dict[int, Quote], expiry: Optional[date],
                     cfg: OptionConfig, fetched_at: Optional[datetime] = None,
                     now: Optional[datetime] = None) -> Suggestion:
    if not quotes or spot <= 0:
        return unavailable(direction, "empty chain")
    right = "CE" if direction == LONG else "PE"
    sp = SpreadParams(width=cfg.width, lot=cfg.lot_size, strike_step=cfg.strike_step,
                      stop_pct=cfg.premium_stop_pct, risk_cap_inr=float("inf"), max_debit=float("inf"))

    def q(strike: int) -> Tuple[float, float]:
        qq = quotes.get(strike)
        return (qq.bid, qq.ask) if qq else (float("nan"), float("nan"))

    plan = plan_spread(direction, spot, expiry or date.today(), q, sp)
    lq, sq = quotes.get(plan.long_strike), quotes.get(plan.short_strike)
    if lq is None or sq is None or not plan.ok:
        missing = [s for s in (plan.long_strike, plan.short_strike) if s not in quotes]
        return unavailable(direction, f"no quotes for strikes {missing or [plan.long_strike, plan.short_strike]}")
    debit_mid = (lq.bid + lq.ask) / 2.0 - (sq.bid + sq.ask) / 2.0
    debit_ask = plan.debit                                  # long ask - short bid (what you pay if you lift/hit)
    spread_pts = (lq.ask - lq.bid) + (sq.ask - sq.bid)
    ref = debit_mid if debit_mid > 0 else debit_ask
    wide = ref > 0 and spread_pts > cfg.wide_spread_pct * ref
    stale = bool(fetched_at and now and (now - fetched_at).total_seconds() > cfg.stale_seconds)
    note = []
    if lq.from_ltp or sq.from_ltp:
        note.append("bid/ask missing, ltp used")
    if wide:
        note.append("WIDE SPREAD")
    if stale:
        note.append("STALE QUOTES")
    return Suggestion(ok=True, direction=direction, right=right, expiry=expiry, long_strike=plan.long_strike,
                      short_strike=plan.short_strike, long_bid=lq.bid, long_ask=lq.ask, short_bid=sq.bid,
                      short_ask=sq.ask, debit_mid=round(debit_mid, 2), debit_ask=round(debit_ask, 2),
                      lot=cfg.lot_size, max_loss_inr=round(debit_ask * cfg.lot_size, 2),
                      premium_stop=round(debit_ask * (1.0 - cfg.premium_stop_pct), 2),
                      spread_points=round(spread_pts, 2), wide=wide, stale=stale, note="; ".join(note))


def format_line(s: Suggestion) -> str:
    if not s.ok:
        return f"Option: {s.note}"
    flags = f" | {s.note}" if s.note else ""
    return (f"Option: BUY {s.long_strike:,} {s.right} @ ~{s.debit_mid + (s.short_bid + s.short_ask) / 2:.1f}"
            f" (ask {s.long_ask:.1f}) / SELL {s.short_strike:,} {s.right} @ ~{(s.short_bid + s.short_ask) / 2:.1f}"
            f" (bid {s.short_bid:.1f}) {s.expiry:%d-%b} | net debit {s.debit_mid:.1f} mid / {s.debit_ask:.1f} ask"
            f" | max loss Rs {s.max_loss_inr:,.0f} | stop {s.premium_stop:.1f} (-{40 if s.premium_stop else 0}%)"
            f" | spread {s.spread_points:.1f} pts{flags}")


class ChainFetcher:
    """Nearest weekly expiry from what Breeze lists, rolled past expiry day."""

    def __init__(self, fetch_chain: Callable[[Optional[date], str], List[dict]], cfg: OptionConfig,
                 holidays: Iterable[date] = ()) -> None:
        self.fetch_chain, self.cfg, self.holidays = fetch_chain, cfg, list(holidays)

    def quotes(self, direction: str, today: date) -> Tuple[Dict[int, Quote], Optional[date]]:
        right = "CE" if direction == LONG else "PE"
        word = "call" if right == "CE" else "put"
        rows = self.fetch_chain(None, word)
        listed = next((d for d in (parse_breeze_expiry(r.get("expiry_date")) for r in rows) if d), None)
        if rows and listed is not None and sessions_until(today, listed, self.holidays) < self.cfg.min_sessions_to_expiry:
            for cand in expiry_candidates_after(listed):
                alt = self.fetch_chain(cand, word)
                if alt:
                    rows, listed = alt, cand
                    break
        return quotes_from_rows(rows, right), listed
