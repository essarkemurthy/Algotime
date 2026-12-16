"""
Telegram transport, alert formatting and the reply/command router.

Transport is stdlib urllib (no new dependency). `LogTransport` stands in for
replay, dry runs and tests. Replies: inline buttons Approve / Reject / Snooze 15m
(callback data `approve:<id>` etc.) and the commands /pnl <inr>, /status,
/pause, /resume, /levels. Approve only RECORDS that the operator took the trade;
nothing here touches an order.
"""
from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional, Protocol, Tuple

from .guards import GuardResult
from .options import Suggestion, format_line
from .types import MonitorSignal

log = logging.getLogger("monitor.notify")

Buttons = List[List[Tuple[str, str]]]        # rows of (label, callback_data)
DECISION_BUTTONS: Callable[[int], Buttons] = lambda sid: [[("Approve", f"approve:{sid}"), ("Reject", f"reject:{sid}"),
                                                          ("Snooze 15m", f"snooze:{sid}")]]


class Transport(Protocol):
    def send(self, text: str, buttons: Optional[Buttons] = None) -> Optional[str]: ...
    def updates(self) -> List[dict]: ...


class LogTransport:
    """Writes every message to the log and keeps them in memory (replay / tests)."""

    def __init__(self, logger: Optional[logging.Logger] = None) -> None:
        self.sent: List[Tuple[str, Optional[Buttons]]] = []
        self.queued_updates: List[dict] = []
        self.log = logger or log

    def send(self, text: str, buttons: Optional[Buttons] = None) -> Optional[str]:
        self.sent.append((text, buttons))
        if buttons:
            text = text + "\n" + "  ".join(f"[{lbl}]" for row in buttons for lbl, _ in row)
        self.log.info("ALERT>>\n%s", text)
        return str(len(self.sent))

    def updates(self) -> List[dict]:
        out, self.queued_updates = self.queued_updates, []
        return out


class TelegramTransport:
    API = "https://api.telegram.org/bot{token}/{method}"

    def __init__(self, token: str, chat_id: str, timeout: float = 10.0) -> None:
        if not (token and chat_id):
            raise ValueError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required")
        self.token, self.chat_id, self.timeout = token, str(chat_id), timeout
        self.offset: Optional[int] = None

    def _post(self, method: str, payload: dict) -> Optional[dict]:
        url = self.API.format(token=self.token, method=method)
        data = json.dumps(payload).encode()
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = json.loads(r.read().decode() or "{}")
            if not body.get("ok"):
                log.warning("telegram %s: %s", method, body.get("description"))
                return None
            return body.get("result")
        except Exception as exc:
            log.warning("telegram %s failed: %s", method, exc)
            return None

    def send(self, text: str, buttons: Optional[Buttons] = None) -> Optional[str]:
        payload: Dict = {"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": [[{"text": lbl, "callback_data": cb} for lbl, cb in row]
                                                           for row in buttons]}
        res = self._post("sendMessage", payload)
        return str(res.get("message_id")) if res else None

    def updates(self) -> List[dict]:
        payload: Dict = {"timeout": 0, "allowed_updates": ["message", "callback_query"]}
        if self.offset is not None:
            payload["offset"] = self.offset
        res = self._post("getUpdates", payload) or []
        out: List[dict] = []
        for u in res:
            self.offset = max(self.offset or 0, int(u["update_id"]) + 1)
            cb = u.get("callback_query")
            if cb:
                if str(cb.get("message", {}).get("chat", {}).get("id")) != self.chat_id:
                    continue
                out.append({"update_id": u["update_id"], "callback": cb.get("data", ""),
                            "callback_id": cb.get("id"), "message_id": cb.get("message", {}).get("message_id")})
                self._post("answerCallbackQuery", {"callback_query_id": cb.get("id")})
            msg = u.get("message")
            if msg and str(msg.get("chat", {}).get("id")) == self.chat_id and msg.get("text"):
                out.append({"update_id": u["update_id"], "text": msg["text"]})
        return out


# ── formatting ───────────────────────────────────────────────────────────────

def _pts(x: float) -> str:
    return f"{x:+.0f} pts"


def format_alert(sig: MonitorSignal, option: Optional[Suggestion], guards: GuardResult, lot: int,
                 symbol: str = "NIFTY") -> str:
    """Plain text, <= 12 lines, first line carries the ledger status."""
    sgn = sig.sgn
    stop, target = sig.stop, sig.target
    risk_inr = sig.stop_dist * lot
    be = f"BE after +{sig.be_trigger_r:g}R" if sig.be_trigger_r else "no BE rule"
    lines = [
        f"[{sig.status}] {sig.strategy.upper()} {sig.direction}  {symbol}  {sig.signal_ts:%H:%M} bar close",
        f"Entry (next bar open): ~{sig.entry_ref:,.0f} | Stop: {stop:,.0f} ({_pts(-sgn * sig.stop_dist)})"
        f" | Target: {target:,.0f} ({_pts(sgn * sig.stop_dist * sig.target_r)})",
        f"R = {sig.stop_dist:.0f} pts = ₹{risk_inr:,.0f} per lot-equivalent | {be} | exit {sig.time_exit:%H:%M}",
        format_line(option) if option is not None else "Option: not requested",
    ]
    extra = ", ".join(f"{k} {v:.1f}" for k, v in sig.details.items() if isinstance(v, (int, float)) and k in ("adx", "rsi", "cpr_width_pct"))
    if extra:
        lines.append(f"Context: ATR {sig.atr:.0f} | gap {sig.gap_points:+.0f} | {extra}")
    trig = ", ".join(guards.triggered) if guards.triggered else "none triggered"
    lines.append(f"Suppress if: gap/risk guard ({trig})")
    return "\n".join(lines[:12])


class Notifier:
    def __init__(self, transport: Transport) -> None:
        self.t = transport

    def alert(self, text: str, signal_id: int) -> Optional[str]:
        return self.t.send(text, DECISION_BUTTONS(signal_id))

    def info(self, text: str) -> Optional[str]:
        return self.t.send(text)


# ── replies and commands ─────────────────────────────────────────────────────

class CommandRouter:
    """Turns Telegram updates into journal writes / engine toggles."""

    def __init__(self, engine, notifier: Notifier, clock: Callable[[], datetime]) -> None:
        self.engine, self.n, self.clock = engine, notifier, clock
        self.snoozed: List[Tuple[datetime, int]] = []

    def handle(self, upd: dict) -> None:
        now = self.clock()
        cb = upd.get("callback")
        if cb:
            action, _, sid_s = cb.partition(":")
            try:
                sid = int(sid_s)
            except ValueError:
                return
            if action == "approve":
                ok = self.engine.decide(sid, "APPROVE", now)
                self.n.info(f"Recorded: APPROVE #{sid}. Tracking the exit rule from 1-minute bars." if ok
                            else f"#{sid} not found")
            elif action == "reject":
                ok = self.engine.decide(sid, "REJECT", now)
                self.n.info(f"Recorded: REJECT #{sid}." if ok else f"#{sid} not found")
            elif action == "snooze":
                self.engine.decide(sid, "SNOOZE", now)
                self.snoozed.append((now + timedelta(minutes=15), sid))
                self.n.info(f"Snoozed #{sid} for 15 minutes.")
            return
        text = (upd.get("text") or "").strip()
        if not text.startswith("/"):
            return
        cmd, _, arg = text.partition(" ")
        cmd = cmd.lower().split("@")[0]
        if cmd == "/pnl":
            try:
                val = float(arg.replace(",", "").replace("₹", "").strip())
            except ValueError:
                self.n.info("Usage: /pnl 1200   (today's realised P&L in rupees, negative for a loss)")
                return
            self.engine.journal.add_pnl_report(now.date(), val, now)
            self.n.info(f"Recorded realised P&L for {now:%d-%b}: ₹{val:,.0f}")
        elif cmd == "/status":
            self.n.info(self.engine.status_text(now))
        elif cmd == "/pause":
            self.engine.set_paused(True)
            self.n.info("Paused: setups are journaled but not alerted. /resume to continue.")
        elif cmd == "/resume":
            self.engine.set_paused(False)
            self.n.info("Resumed.")
        elif cmd == "/levels":
            self.n.info(self.engine.levels_text())
        else:
            self.n.info("Commands: /pnl <inr>, /status, /pause, /resume, /levels")

    def tick(self) -> None:
        """Re-send snoozed alerts whose timer ran out."""
        now = self.clock()
        due = [(t, sid) for t, sid in self.snoozed if t <= now]
        self.snoozed = [(t, sid) for t, sid in self.snoozed if t > now]
        for _, sid in due:
            row = self.engine.journal.signal(sid)
            if row is not None and row["decision"] == "SNOOZE":
                self.n.alert("(snoozed reminder)\n" + (row["text"] or ""), sid)
