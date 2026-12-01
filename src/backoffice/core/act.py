"""Step 4: act or ask the owner. Every tool call is audited. Retry once, then alert; never half-send."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parseaddr
from typing import Any, Callable

from backoffice.contracts.config import Service
from backoffice.contracts.db import Approval, Booking
from backoffice.contracts.llm_steps import ActResult, Classification, Decision, Extraction
from backoffice.contracts.pipeline import InboundItem, OutboundAction, Toolbox
from backoffice.contracts.tools import ActionBlocked, CalendarEvent

from .audit import audit
from .blocked import blocked_text, calendar_hold, is_pause_like, sheets_hold
from . import owner_buttons as OB, owner_focus, owner_text as OT
from .owner_text import safe_text  # noqa: F401  (re-exported)
from .scheduling import clean_name, local


@dataclass
class Ctx:
    item: InboundItem
    tools: Toolbox
    flags: list[str] = field(default_factory=list)
    client_id: int = 0
    outbound: list[OutboundAction] = field(default_factory=list)
    owner_alert: str | None = None
    holding_note: str = ""  # code: "" | "already" | "failed: <reason>"
    holding_sent: bool = False
    owner_res: Any = None  # SendResult of the last owner message (its sid maps swipe-replies to tasks)

    @property
    def who(self) -> str:
        return OT.esc(self.item.sender, 80)

    def call(self, name: str, fn: Callable[[], Any], args: dict, reason: str) -> Any:
        try:
            res = fn()
        except ActionBlocked as b:  # a guard decision, not a tool failure: keep failure counts honest
            audit(self.tools, self.item, "tool_blocked", name, f"{type(b).__name__}: {b}",
                  f"{reason} (blocked: {b.reason})", self.flags)
            raise
        except Exception as e:
            audit(self.tools, self.item, "tool_error", name, f"{type(e).__name__}: {e}", reason, self.flags)
            raise
        audit(self.tools, self.item, "tool_call", name, "ok" if res is None else str(res), reason, self.flags)
        self.outbound.append(OutboundAction(tool=name, args=args, result=None if res is None else str(res)))
        return res

    def retry(self, name, fn, args, reason):
        """One retry on tool failure; ActionBlocked is a decision, never retried."""
        try:
            return self.call(name, fn, args, reason)
        except ActionBlocked:
            raise
        except Exception:
            return self.call(name, fn, args, reason + " (retry)")

    def alert(self, text: str, title: str = "Needs your attention") -> None:
        self.to_owner(OT.alert(title, text))

    def to_owner(self, text: str, buttons=None) -> None:
        self.owner_alert = text
        try:
            self.owner_res = self.call("owner.send", lambda: OB.send(self.tools.owner, text, buttons), {"text": text}, "owner alert")
        except Exception:
            pass  # already audited; nothing more we can do

    def soft(self, name, fn, args, reason) -> None:
        try:
            self.call(name, fn, args, reason)
        except Exception:
            pass  # audited by call(); the customer email already left, so do not roll back


def _send(ctx: Ctx, subject: str, body: str, reason: str) -> Any:
    it = ctx.item  # recipient is ALWAYS the header sender (rule 3)
    args = {"to": it.sender, "subject": subject, "body": body, "thread_id": it.thread_id}
    return ctx.retry("gmail.send", lambda: ctx.tools.gmail.send(**args), args, reason)


def _label(ctx: Ctx, label: str) -> None:
    mid = ctx.item.id
    ctx.soft("gmail.add_label", lambda: ctx.tools.gmail.add_label(mid, label), {"id": mid, "label": label},
             f"label {label}")


def _mark_read(ctx: Ctx) -> None:
    mid = ctx.item.id
    ctx.soft("gmail.mark_read", lambda: ctx.tools.gmail.mark_read(mid), {"id": mid}, "mark handled")


def act_booking(ctx: Ctx, svc: Service, slot: tuple[datetime, datetime], subject: str, body: str,
                client_name: str | None, notify: bool = True) -> ActResult:
    t, it = ctx.tools, ctx.item
    ev = CalendarEvent(title=f"{svc.name} - {clean_name(client_name)}", start=slot[0], end=slot[1])
    try:
        eid = ctx.retry("calendar.create_event", lambda: t.calendar.create_event(ev),
                        {"event": ev.model_dump(mode="json")}, "book the slot")
    except ActionBlocked as b:
        if calendar_hold(b.reason):  # calendar switched off / not connected: the caller turns this into an owner ask
            raise
        if is_pause_like(b.reason):
            return ActResult(outcome="paused", detail="paused; mail left unread for retry after Resume")
        ctx.alert(f"Booking for {ctx.who} failed: {blocked_text(b.reason)}", "Booking failed")
        return ActResult(outcome="failed", detail=blocked_text(b.reason))
    except Exception as e:
        ctx.alert(f"Booking for {ctx.who} failed: calendar error ({type(e).__name__}). Nothing was sent.", "Booking failed")
        return ActResult(outcome="failed", detail="calendar error")

    try:
        _send(ctx, subject, body, "confirmation email")
    except Exception as e:
        paused = isinstance(e, ActionBlocked) and is_pause_like(e.reason)
        rolled = _rollback(ctx, eid) or _rollback(ctx, eid)  # one retry
        if paused and rolled:
            return ActResult(outcome="paused", detail="paused before send; event rolled back")
        if paused:  # "failed" so poll_once does not reprocess and double-book on Resume
            ctx.alert(f"Paused mid-booking for {ctx.who}: calendar event {eid} could not be cancelled. Please remove it.", "Booking failed")
            return ActResult(outcome="failed", detail="paused; rollback failed")
        why = blocked_text(e.reason) if isinstance(e, ActionBlocked) else "send failed twice"
        ctx.alert(f"Confirmation to {ctx.who} could not be sent ({why}). "
                  + ("The calendar event was cancelled." if rolled else f"WARNING: calendar event {eid} is still on the calendar."), "Email not sent")
        return ActResult(outcome="failed", detail=why)

    _label(ctx, "backoffice/booking")
    _mark_read(ctx)
    try:
        t.store.add_booking(Booking(client_id=ctx.client_id, service=svc.name, start=slot[0], end=slot[1],
                                    calendar_event_id=str(eid)))
        audit(t, it, "tool_call", "store.add_booking", "ok", "record booking", ctx.flags)
    except Exception as e:
        audit(t, it, "tool_error", "store.add_booking", str(e), "record booking", ctx.flags)
        ctx.alert(f"Booking for {ctx.who} was made and emailed but could not be recorded (event {eid}).")
    n = clean_name(client_name)
    if n == "there":  # fall back to the From display name; still untrusted data, only reaches a cell via the formula guard
        n = clean_name(parseaddr(it.sender)[0])
    sync_client_row(ctx, ctx.client_id, "" if n == "there" else n)
    try:  # a booked client's open quote is won: stops chasing and feeds the weekly count
        for q in t.store.list_quotes("sent"):
            if q.client_id == ctx.client_id and ctx.client_id:
                q.status = "won"
                t.store.upsert_quote(q)
                audit(t, it, "tool_call", "store.upsert_quote", f"quote {q.id} won", "booking confirmed", ctx.flags)
    except Exception:
        pass  # cosmetic: never affects the booking
    if notify:  # to_owner audits and swallows failures: the booking is done, never rolled back for a notice
        ctx.to_owner(OT.booking_notice(t.config, svc, it.sender, slot, client_name))
    return ActResult(outcome="acted", detail=f"booked {svc.name}")


def sync_client_row(ctx: Ctx, client_id: int | None, name: str = "") -> None:
    """One Clients-tab row per client, all values from the store (code). Never raises, never blocks a booking:
    Sheets/pause failures are audited by ctx.retry (rule 10). No bulk backfill: rows appear on the next booking event."""
    t = ctx.tools
    try:
        c = t.store.get_client(client_id) if client_id else None
        if c is None:
            return
        if name and not c.name:  # never overwrite an existing name
            c.name = name
            t.store.upsert_client(c)
        now = t.clock.now()
        live = [b for b in t.store.list_bookings(client_id) if b.status != "cancelled"]
        past = [b.start for b in live if b.start <= now]
        row = [c.name, c.email, len(live), local(t.config, max(past)).strftime("%Y-%m-%d") if past else "",
               ", ".join(dict.fromkeys(b.service for b in sorted(live, key=lambda b: b.start))),
               local(t.config, now).strftime("%Y-%m-%d %H:%M")]
        if not c.sheets_row:
            ref = ctx.retry("sheets.append_row", lambda: t.sheets.append_row("clients", row), {"tab": "clients", "row": row},
                            "sync client row")
            ref = str(ref or "")
            c.sheets_row = "" if ref.startswith("null:") or ref.endswith("!?") else ref  # never keep a "null:..." / "Clients!?" placeholder
            t.store.upsert_client(c)
            return
        for col, v in zip("ABCDEF", row):
            ctx.retry("sheets.update_cell", lambda col=col, v=v: t.sheets.update_cell("clients", c.sheets_row, col, v),
                      {"tab": "clients", "column": col}, "sync client row")
    except Exception as e:  # tool errors were audited by ctx.call; store errors were not, so audit here (rule 10)
        if isinstance(e, ActionBlocked) and sheets_hold(e.reason):
            return  # Sheets switched off on purpose: the tool_blocked audit row is the record, no alert
        try:
            audit(t, ctx.item, "tool_error", "sync_client_row", type(e).__name__, "client row sync; booking stands", ctx.flags)
        except Exception:
            pass


def _rollback(ctx: Ctx, eid: Any) -> bool:
    try:
        ctx.call("calendar.cancel_event", lambda: ctx.tools.calendar.cancel_event(eid), {"event_id": str(eid)}, "rollback: no half-send")
        return True
    except Exception:
        return False


def act_clarify(ctx: Ctx, subject: str, body: str) -> ActResult:
    try:
        _send(ctx, subject, body, "one clarifying question")
    except ActionBlocked as b:
        if is_pause_like(b.reason):
            return ActResult(outcome="paused", detail="paused")
        ctx.alert(f"Question to {ctx.who} blocked: {blocked_text(b.reason)}", "Email not sent")
        return ActResult(outcome="failed", detail=blocked_text(b.reason))
    except Exception:
        ctx.alert(f"Question to {ctx.who} could not be sent after one retry.", "Email not sent")
        return ActResult(outcome="failed", detail="send failed twice")
    _mark_read(ctx)
    return ActResult(outcome="clarified", detail="asked one question")


def act_ask_owner(ctx: Ctx, decision: Decision, cls: Classification, ext: Extraction | None,
                  subject: str | None = None, snippet: str = "", picked: datetime | None = None,
                  extra: dict | None = None) -> ActResult:
    t, it = ctx.tools, ctx.item
    why = decision.needs_owner_because or decision.reason
    if picked is not None:  # the slot the customer picked from OUR offer; no end, Approve recomputes it
        ext = (ext or Extraction()).model_copy(update={"requested_start": picked, "requested_end": None})
    subj = subject if subject is not None else it.subject
    summary = OT.esc(f"{cls.type} from {ctx.who}: {(ext.service if ext and ext.service else subj)[:40]}", 160)
    try:
        aid = t.store.add_approval(Approval(
            kind="action", action_proposed=summary, reason=safe_text(decision.reason or why),
            payload={"proposed": decision.proposed, "sender": it.sender, "thread_id": it.thread_id,
                     "type": cls.type, "flags": list(ctx.flags),
                     "message_id": it.id, "subject": subj[:200],
                     "service": ext.service if ext else None,
                     "requested_start": ext.requested_start.isoformat() if ext and ext.requested_start else None,
                     "requested_end": ext.requested_end.isoformat() if ext and ext.requested_end else None,
                     "client_name": ext.client_name if ext else None, "holding_sent": ctx.holding_sent,
                     **({"picked_slot": True} if picked is not None else {}), **(extra or {})},
            input_id=it.id, created_at=t.clock.now()))
    except Exception as e:
        audit(t, it, "tool_error", "store.add_approval", str(e), "create approval", ctx.flags)
        ctx.alert(f"Could not record an approval for {ctx.who}: {OT.esc(why)}", "Something failed")
        return ActResult(outcome="failed", detail="approval not stored")
    audit(t, it, "tool_call", "store.add_approval", f"approval {aid}", why, ctx.flags)
    # matches approvals._execute: only a known service with no unknown_item/invalid_date flag can auto-run
    can = (decision.proposed == "confirm_booking" and bool(ext and ext.service and t.config.find_service(ext.service))
           and not {"unknown_item", "invalid_date"} & set(ctx.flags)) or (
        decision.proposed == "reschedule" and picked is not None and bool(extra and extra.get("booking_id")))
    ctx.to_owner(OT.approval_request(t.config, aid, cls.type, it.sender, ext, ctx.flags, why, snippet,
                                     ctx.holding_note, can, picked is not None), OB.task(aid))
    r = ctx.owner_res
    if getattr(r, "status", "") == "sent":  # queued sends have no sid: swipe falls back to focus/ids
        owner_focus.remember_sid(t.store, getattr(r, "message_id", ""), aid)
    _label(ctx, "backoffice/needs-owner")
    return ActResult(outcome="asked_owner", approval_id=aid, detail=why)


def act_holding_reply(ctx: Ctx, subject: str, body: str) -> None:
    """Send the fixed holding email. Never raises; records a code in ctx for the owner message."""
    try:
        _send(ctx, subject, body, "holding reply (complaint/refund)")
        ctx.holding_sent, ctx.holding_note = True, "sent"
    except ActionBlocked as b:
        ctx.holding_note = f"failed: {blocked_text(b.reason)}"
    except Exception:
        ctx.holding_note = "failed: send failed twice"


def act_ignore(ctx: Ctx) -> ActResult:
    _label(ctx, "backoffice/spam")
    return ActResult(outcome="ignored", detail="spam labelled, no reply")


def act_stop(ctx: Ctx) -> ActResult:
    """Rule 7 stop-on-no: mark the mail read, send nothing, no label."""
    _mark_read(ctx)
    return ActResult(outcome="ignored", detail="client said no; no reply sent")


def act_triage(ctx: Ctx, summary: str) -> ActResult:
    ctx.to_owner(OT.triage(f"{ctx.item.source} {ctx.item.id}", summary))
    return ActResult(outcome="acted", detail="triage summary sent to owner")
