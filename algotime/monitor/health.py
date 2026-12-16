"""Heartbeat, feed-stall detection and the end-of-day summary."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Callable, Optional

from .config import MonitorConfig
from .journal import Journal


class Health:
    def __init__(self, cfg: MonitorConfig, journal: Journal, notify: Callable[[str], None]) -> None:
        self.cfg, self.journal, self.notify = cfg, journal, notify
        self.last_heartbeat: Optional[datetime] = None
        self.stalled = False
        saved = journal.get_state("summary_sent_for", "")
        self.summary_sent_for: Optional[date] = date.fromisoformat(saved) if saved else None   # survives restarts
        self.signals_today = 0

    def in_session(self, now: datetime) -> bool:
        return self.cfg.calendar.in_session(now)

    def tick(self, now: datetime, last_bar_ts: Optional[datetime], feed_ok: bool, failures: int) -> None:
        if self.in_session(now):
            if self.last_heartbeat is None or now - self.last_heartbeat >= timedelta(minutes=self.cfg.heartbeat_minutes):
                self.last_heartbeat = now
                last = f"{last_bar_ts + timedelta(minutes=1):%H:%M}" if last_bar_ts else "none yet"
                self.notify(f"alive {now:%H:%M}, last bar {last}, {self.signals_today} signals, "
                            f"feed {'OK' if feed_ok and not self.stalled else 'DEGRADED'}")
            # the feed is late when the last COMPLETED minute bar is older than stall_minutes
            after_open = now - datetime.combine(now.date(), self.cfg.feed.session_open) >= timedelta(minutes=self.cfg.feed.stall_minutes + 1)
            ref = (last_bar_ts + timedelta(minutes=1)) if last_bar_ts else None
            late = after_open and (ref is None or now - ref > timedelta(minutes=self.cfg.feed.stall_minutes))
            if late and not self.stalled:
                self.stalled = True
                self.journal.add_event("stall", f"last bar {ref}", now)
                if ref is not None:
                    self.notify(f"FEED STALLED {now:%H:%M}: last completed 1-minute bar {ref:%H:%M}; "
                                f"retrying with backoff (failures {failures})")
                else:
                    self.notify(f"FEED STALLED {now:%H:%M}: no 1-minute bar received yet; "
                                f"retrying with backoff (failures {failures})")
            elif not late and self.stalled:
                self.stalled = False
                self.journal.add_event("recovered", f"last bar {ref}", now)
                self.notify(f"FEED RECOVERED {now:%H:%M}: bars flowing again (last {ref:%H:%M})")
        target = self.cfg.calendar.summary_date(now)      # yesterday on a 24x7 market
        if now.time() >= self.cfg.summary_time and self.summary_sent_for != target:
            self.summary_sent_for = target
            self.journal.set_state("summary_sent_for", target.isoformat())
            self.notify(self.daily_summary(target))

    def daily_summary(self, d: date) -> str:
        sigs = self.journal.signals_on(d)
        sent = [s for s in sigs if s["alert_sent"]]
        suppressed = [s for s in sigs if s["decision"] == "SUPPRESSED"]
        approved = [s for s in sigs if s["decision"] == "APPROVE"]
        rejected = [s for s in sigs if s["decision"] == "REJECT"]
        outs = self.journal.outcomes_on(d)
        pnl = self.journal.realised_on(d)
        lines = [f"Daily summary {d:%a %d-%b-%Y}",
                 f"signals {len(sigs)} | alerts {len(sent)} | approved {len(approved)} | rejected {len(rejected)}"
                 f" | outcomes {len(outs)} | realised ₹{pnl:,.0f}"]
        for s in sent:
            lines.append(f"  #{s['id']} {s['strategy']} {s['side']} {s['signal_ts'][11:16]} -> {s['decision'] or 'no reply'}")
        for o in outs:
            lines.append(f"  outcome #{o['signal_id']} {o['exit_reason']} {o['R']:+.2f}R ₹{o['realised_inr']:+,.0f}"
                         f" MAE {o['MAE_pts']:.0f} MFE {o['MFE_pts']:.0f}")
        if suppressed:
            lines.append("suppressed:")
            for s in suppressed:
                lines.append(f"  {s['strategy']} {s['side']} {s['signal_ts'][11:16]}: {s['guards_json']}")
        stalls = self.journal.events_on(d, "stall")
        if stalls:
            lines.append(f"feed stalls: {len(stalls)}")
        return "\n".join(lines)
