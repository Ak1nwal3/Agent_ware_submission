"""M5 handlers: quote, invoice/receipt logging, question, cancel, reschedule. Called from pipeline._run after decide().
Same sequence as booking: render in code -> self_check -> act -> audit -> label -> mark_read. The LLM never writes a
customer sentence or a price (rule 2); there is no payment tool (rule 4); recipient = header sender (rule 3)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from backoffice.contracts.db import Booking, Document, Quote, Thread
from backoffice.contracts.llm_steps import ActResult, Classification, Decision, Extraction, SelfCheckResult
from backoffice.contracts.tools import ActionBlocked

from . import act as A, owner_text as OT
from .audit import audit
from .blocked import blocked_text, calendar_hold, is_pause_like, sheets_hold
from .scheduling import (choose_slot, is_day_only, local, render_answer_email, render_cancel_email,
                         render_offer_question, render_quote_email, render_reschedule_email, render_time_question,
                         duration_min, in_hours)
from .selfcheck import self_check

KINDS = {"send_quote", "log_document", "answer_question", "cancel_booking", "reschedule"}
# backstop for the LLM flag: text asking to use new/changed bank details (rule 4)
PAY_RX = re.compile(r"(?:new|updated?|changed?|different)\s+(?:bank|account|payment|banking)\s*(?:details|number|info)|"
                    r"bank details (?:have |has )?changed|\b(?:IBAN|sort code)\b|change(?:d)? (?:of )?(?:bank|account) ", re.I)
_PAUSED = "paused; mail left unread for retry after Resume"


@dataclass
class Out:
    decision: Decision
    result: ActResult | None = None  # None: pipeline continues with `decision` (clarify / ask_owner)
    check: SelfCheckResult | None = None
    offer: list = field(default_factory=list)
    svc: object = None
    booking_id: int | None = None
    picked: datetime | None = None
    extra: dict | None = None


def _ask(d: Decision, why: str) -> Decision:
    return Decision(action="ask_owner", proposed=d.proposed, reason=why, needs_owner_because=why, flags=d.flags)


def _clarify(d: Decision, q: str) -> Decision:
    return Decision(action="clarify", proposed="clarify", reason="clarify", clarifying_question=q, flags=d.flags)


def handle(ctx: A.Ctx, cls: Classification, ext: Extraction, d: Decision) -> Out:
    try:
        if ctx.tools.store.is_paused():
            return Out(d, ActResult(outcome="paused", detail=_PAUSED))
    except Exception:
        pass
    fn = {"send_quote": _quote, "log_document": _document, "answer_question": _question,
          "cancel_booking": _cancel, "reschedule": _reschedule}[d.proposed]
    return fn(ctx, cls, ext, d)


def _check(ctx: A.Ctx, body: str, items=(), slot=None) -> SelfCheckResult:
    chk = self_check(ctx.item, ctx.tools, to=ctx.item.sender, body=body, line_items=items, slot=slot)
    audit(ctx.tools, ctx.item, "self_check:" + ("pass" if chk.passed else "fail"), "", chk.model_dump_json(),
          "; ".join(chk.issues) or "all checks passed", ctx.flags)
    return chk


def _failed_check(d: Decision, chk: SelfCheckResult) -> Out:
    return Out(_ask(d, "self-check failed: " + ("; ".join(chk.issues) or "tone/other")), check=chk)


def _send_or_result(ctx: A.Ctx, subject: str, body: str, what: str) -> ActResult | None:
    """None = sent. Otherwise the final ActResult (customer mail not sent, owner told)."""
    try:
        A._send(ctx, subject, body, what)
        return None
    except ActionBlocked as b:
        if is_pause_like(b.reason):
            return ActResult(outcome="paused", detail="paused")
        ctx.alert(f"{what} to {ctx.who} blocked: {blocked_text(b.reason)}", "Email not sent")
        return ActResult(outcome="failed", detail=blocked_text(b.reason))
    except Exception:
        ctx.alert(f"{what} to {ctx.who} could not be sent after one retry.", "Email not sent")
        return ActResult(outcome="failed", detail="send failed twice")


def _sheet(ctx: A.Ctx, tab: str, row: list, what: str) -> str | None:
    """Append one row. Failure never rolls anything back: the owner is told. Returns the row ref or None."""
    try:
        ref = ctx.retry("sheets.append_row", lambda: ctx.tools.sheets.append_row(tab, row), {"tab": tab, "row": row},
                        f"log {what} to the spreadsheet")
    except Exception as e:
        if isinstance(e, ActionBlocked) and sheets_hold(e.reason):
            return None  # Sheets switched off on purpose: the tool_blocked audit row is the record, no owner alert
        why = blocked_text(e.reason) if isinstance(e, ActionBlocked) else type(e).__name__
        ctx.alert(f"The {what} was handled, but the spreadsheet row failed ({why}). It is saved in my records.",
                  "Spreadsheet row failed")
        return None
    s = ctx.tools.store
    try:
        url = s.kv_get("sheets_url")
        if url and not s.kv_get("sheets_told"):
            ctx.to_owner(OT.sheets_created(url))
            s.kv_set("sheets_told", "1")
    except Exception:
        pass
    return str(ref or "")


def _upd(ctx: A.Ctx, b: Booking) -> None:
    """store.update_booking with an audit row (rule 10); re-raises so callers keep their alerts."""
    try:
        ctx.tools.store.update_booking(b)
    except Exception as e:
        audit(ctx.tools, ctx.item, "tool_error", "store.update_booking", type(e).__name__, f"booking {b.id} {b.status}", ctx.flags)
        raise
    audit(ctx.tools, ctx.item, "tool_call", "store.update_booking", f"booking {b.id} {b.status}", "update booking", ctx.flags)


def _cell(v, n: int = 100):
    return OT.esc(v, n) if isinstance(v, str) else v


# ---------------------------------------------------------------- quote
def _quote(ctx: A.Ctx, cls: Classification, ext: Extraction, d: Decision) -> Out:
    cfg, t, it = ctx.tools.config, ctx.tools, ctx.item
    wanted = [(li.name, li.quantity) for li in ext.items] or [(ext.service or "", 1)]
    lines = []
    for n, q in wanted:
        s = cfg.find_service(n)
        if s is None or not 1 <= q <= 20:
            return Out(_ask(d, "unknown item or bad quantity"))
        lines.append((s, q))
    subject, body, items, total = render_quote_email(cfg, ext.client_name, lines)
    chk = _check(ctx, body, items)
    if not chk.passed:
        return _failed_check(d, chk)
    if (r := _send_or_result(ctx, subject, body, "Quote")) is not None:
        return Out(d, r, chk)
    A._label(ctx, "backoffice/quote")
    A._mark_read(ctx)
    now = t.clock.now()
    tid = None
    try:
        th = t.store.get_thread(it.thread_id) if it.thread_id else None
        if it.thread_id:  # not waiting_client: only the quote chaser may follow up
            th = th or Thread(gmail_thread_id=it.thread_id, last_activity=now)
            th.client_id, th.type, th.status, th.last_activity = ctx.client_id or th.client_id, "quote", "done", now
            tid = t.store.upsert_thread(th)
        q = Quote(client_id=ctx.client_id, thread_id=tid, status="sent", sent_at=now, total=total,
                  items=[{"name": s.name, "quantity": n, "price": s.price} for s, n in lines])
        q.id = t.store.upsert_quote(q)
        audit(t, it, "tool_call", "store.upsert_quote", f"quote {q.id}", "record quote", ctx.flags)
    except Exception as e:
        audit(t, it, "tool_error", "store.upsert_quote", type(e).__name__, "record quote", ctx.flags)
        ctx.alert(f"A quote was emailed to {ctx.who} but could not be recorded, so I cannot chase it.")
        return Out(d, ActResult(outcome="acted", detail="quote sent; not recorded"), chk)
    desc = "; ".join(f"{s.name} x{n} @ {s.price:g}" for s, n in lines)
    ref = _sheet(ctx, "quotes", [now.date().isoformat(), q.id, _cell(it.sender, 80), desc, total, "sent",
                                 _cell(it.thread_id or "", 60)], "quote")
    if ref:
        try:
            q.sheets_row = ref
            t.store.upsert_quote(q)
        except Exception:
            pass
    return Out(d, ActResult(outcome="acted", detail=f"quote sent, total {total:,.0f}"), chk)


# ---------------------------------------------------------------- invoice / receipt
def _document(ctx: A.Ctx, cls: Classification, ext: Extraction, d: Decision) -> Out:
    cfg, t, it = ctx.tools.config, ctx.tools, ctx.item
    kind = "receipt" if cls.type == "receipt" else "invoice"
    now = t.clock.now()
    src = f"{it.id}:{(it.attachments[0].name if it.attachments else 'body')[:60]}"
    doc = Document(type=kind, vendor=OT.esc(ext.vendor, 100), amount=float(ext.amount or 0),
                   date=ext.document_date or "", source_id=src)
    # cells are short extracted fields only, never the body
    # shortcut: Sheets first because Store has no update_document to save sheets_row afterwards (needs a contract change)
    doc.sheets_row = _sheet(ctx, "receipts" if kind == "receipt" else "invoices",
                            [now.date().isoformat(), kind, doc.vendor, doc.amount, _cell(ext.currency or cfg.currency, 10),
                             _cell(ext.document_date or "", 20), _cell(ext.invoice_number or "", 40),
                             _cell(it.sender, 80), _cell(it.id, 60)], kind) or ""
    try:
        doc.id = t.store.add_document(doc)
        audit(t, it, "tool_call", "store.add_document", f"document {doc.id}", f"log {kind}", ctx.flags)
    except Exception as e:
        audit(t, it, "tool_error", "store.add_document", type(e).__name__, f"log {kind}", ctx.flags)
        ctx.alert(f"Could not record a {kind} from {ctx.who} in my records. The spreadsheet may have the row.",
                  "Something failed")
        return Out(d, ActResult(outcome="failed", detail="document not stored"))
    A._label(ctx, f"backoffice/{kind}")
    A._mark_read(ctx)  # never replies to the sender, never pays
    return Out(d, ActResult(outcome="acted", detail=f"{kind} logged"))


# ---------------------------------------------------------------- question
def _question(ctx: A.Ctx, cls: Classification, ext: Extraction, d: Decision) -> Out:
    cfg = ctx.tools.config
    topics = set(ext.question_topics)
    if not topics:
        return Out(_ask(d, "question topic not covered by the config"))
    one = cfg.find_service(ext.service or "") if ext.service else None
    body, items = render_answer_email(cfg, ext.client_name, topics, [one] if one else cfg.services)
    if not body:
        return Out(_ask(d, "question topic not covered by the config"))
    chk = _check(ctx, body, items)
    if not chk.passed:
        return _failed_check(d, chk)
    if (r := _send_or_result(ctx, "Re: " + (ctx.item.subject[:100] or "your question"), body, "Answer")) is not None:
        return Out(d, r, chk)
    A._label(ctx, "backoffice/question")
    A._mark_read(ctx)
    return Out(d, ActResult(outcome="acted", detail="answered from config"), chk)


# ---------------------------------------------------------------- cancel / reschedule
def _own_booking(ctx: A.Ctx, ext: Extraction, d: Decision):
    """(booking, None) or (None, Out). Only THIS sender's own upcoming bookings are candidates (rule 3)."""
    cfg, t = ctx.tools.config, ctx.tools
    if not ctx.client_id:
        return None, Out(_ask(d, "sender is not a known client"))
    now = t.clock.now()
    try:
        cands = [b for b in t.store.list_bookings(client_id=ctx.client_id)
                 if b.status in ("confirmed", "moved") and local(cfg, b.end) > now]
    except Exception:
        return None, Out(_ask(d, "bookings could not be read"))
    if not cands:
        return None, Out(_ask(d, "no upcoming booking found for this sender"))
    if len(cands) > 1 and ext.original_start is not None:
        o = local(cfg, ext.original_start)
        day_only = is_day_only(cfg, ext.original_start)
        m = [b for b in cands if local(cfg, b.start).date() == o.date()
             and (day_only or local(cfg, b.start).strftime("%H:%M") == o.strftime("%H:%M"))]
        cands = m or cands
    if len(cands) == 1:
        return cands[0], None
    cands.sort(key=lambda b: b.start)
    lst = "; ".join(f"{b.service} on {local(cfg, b.start).strftime('%a %d %b at %H:%M')}" for b in cands[:5])
    return None, Out(_clarify(d, f"You have more than one upcoming booking with us: {lst}. Which one do you mean?"))


def _cancel(ctx: A.Ctx, cls: Classification, ext: Extraction, d: Decision) -> Out:
    cfg, t, it = ctx.tools.config, ctx.tools, ctx.item
    b, out = _own_booking(ctx, ext, d)
    if b is None:
        return out
    if not b.calendar_event_id:
        return Out(_ask(d, "booking has no calendar event id"))
    subject, body = render_cancel_email(cfg, ext.client_name, b.service, b.start)
    chk = _check(ctx, body)
    if not chk.passed:
        return _failed_check(d, chk)
    try:
        ctx.retry("calendar.cancel_event", lambda: t.calendar.cancel_event(b.calendar_event_id),
                  {"event_id": b.calendar_event_id}, "cancel the booking the sender asked to cancel")
    except ActionBlocked as e:
        if calendar_hold(e.reason):
            raise  # calendar switched off: pipeline turns this into an owner ask, approvals into a retry notice
        if is_pause_like(e.reason):
            return Out(d, ActResult(outcome="paused", detail=_PAUSED), chk)
        ctx.alert(f"Cancel for {ctx.who} failed: {blocked_text(e.reason)}", "Cancel failed")
        return Out(d, ActResult(outcome="failed", detail=blocked_text(e.reason)), chk)
    except Exception as e:
        ctx.alert(f"Cancel for {ctx.who} failed: calendar error ({type(e).__name__}). Nothing was sent.", "Cancel failed")
        return Out(d, ActResult(outcome="failed", detail="calendar error"), chk)
    try:
        b.status = "cancelled"
        _upd(ctx, b)
    except Exception:
        ctx.alert(f"The booking of {ctx.who} was removed from the calendar but my records could not be updated.")
    else:
        A.sync_client_row(ctx, b.client_id)
    if (r := _send_or_result(ctx, subject, body, "Cancellation confirmation")) is not None:
        if r.outcome == "paused":  # other failures were already alerted in _send_or_result
            ctx.alert(f"The booking of {ctx.who} ({b.service}) was cancelled, but the confirmation email was held by Pause. "
                      "Please tell them after Resume.", "Cancel not confirmed")
        return Out(d, ActResult(outcome="failed", detail=f"cancelled; {r.detail}"), chk)  # no rollback: their own request
    A._label(ctx, "backoffice/cancel")
    A._mark_read(ctx)
    ctx.to_owner(OT.cancel_notice(cfg, it.sender, b.service, b.start))
    return Out(d, ActResult(outcome="acted", detail=f"cancelled {b.service}"), chk)


def _reschedule(ctx: A.Ctx, cls: Classification, ext: Extraction, d: Decision) -> Out:
    cfg, t, it = ctx.tools.config, ctx.tools, ctx.item
    b, out = _own_booking(ctx, ext, d)
    if b is None:
        return out
    svc = cfg.find_service(b.service)  # the booking's service, never the email's
    if svc is None or not b.calendar_event_id:
        return Out(_ask(d, "booking service or calendar event is not usable"))
    st, now = ext.requested_start, t.clock.now()
    if st is None:
        return Out(_clarify(d, f"What day and time would you like to move your {svc.name} to?"), svc=svc)
    day_only = is_day_only(cfg, st)
    s = local(cfg, st)
    if day_only or not in_hours(cfg, s, s + timedelta(minutes=duration_min(cfg, svc))):
        q = render_time_question(cfg, t.calendar, svc, s.replace(hour=0, minute=0) if day_only else s, now)
        return Out(_clarify(d, q), svc=svc)
    slot = choose_slot(cfg, t.calendar, ext.model_copy(update={"service": svc.name}), now)
    if slot is None:  # taken: offer again, linked to this booking so the pick is recognised as a reschedule
        q, offer = render_offer_question(cfg, t.calendar, svc, s, now)
        return Out(_clarify(d, q), offer=offer, svc=svc, booking_id=b.id)
    try:
        th = t.store.get_thread(it.thread_id) if it.thread_id else None
    except Exception:
        th = None
    key = local(cfg, slot[0]).strftime("%Y%m%d%H%M")
    if th and th.offered_booking_id == b.id and any(local(cfg, o).strftime("%Y%m%d%H%M") == key for o in th.offered_slots):
        why = "customer picked an offered slot"
        audit(t, it, "slot_pick_matched", "", slot[0].isoformat(), why, ctx.flags)
        return Out(_ask(d, why), picked=slot[0], extra={"booking_id": b.id})
    subject, body, items = render_reschedule_email(cfg, svc, slot[0], slot[1], ext.client_name)
    chk = _check(ctx, body, items, slot)
    if not chk.passed:
        return _failed_check(d, chk)
    return Out(d, move_booking(ctx, b, svc, slot, subject, body, ext.client_name), chk)


def move_booking(ctx: A.Ctx, b: Booking, svc, slot, subject: str, body: str, client_name: str | None,
                 notify: bool = True) -> ActResult:
    """Move the calendar event, update the row, confirm by email. Send fails -> move back once, else tell the owner."""
    t, it, cfg = ctx.tools, ctx.item, ctx.tools.config
    old = (b.start, b.end, b.status, b.reminder_sent)
    try:
        ctx.retry("calendar.move_event", lambda: t.calendar.move_event(b.calendar_event_id, slot[0], slot[1]),
                  {"event_id": b.calendar_event_id, "start": slot[0].isoformat()}, "move the booking")
    except ActionBlocked as e:
        if calendar_hold(e.reason):
            raise  # calendar switched off: nothing was changed, the caller decides
        if is_pause_like(e.reason):
            return ActResult(outcome="paused", detail=_PAUSED)
        ctx.alert(f"Reschedule for {ctx.who} failed: {blocked_text(e.reason)}", "Reschedule failed")
        return ActResult(outcome="failed", detail=blocked_text(e.reason))
    except Exception as e:
        ctx.alert(f"Reschedule for {ctx.who} failed: calendar error ({type(e).__name__}). Nothing was sent.", "Reschedule failed")
        return ActResult(outcome="failed", detail="calendar error")

    def store_row(start, end, status, reminder) -> None:
        b.start, b.end, b.status, b.reminder_sent = start, end, status, reminder
        _upd(ctx, b)

    stored = True
    try:
        store_row(slot[0], slot[1], "moved", False)  # reminder fires again for the new time
    except Exception:
        stored = False
        ctx.alert(f"The booking of {ctx.who} was moved on the calendar but my records could not be updated.")
    if (r := _send_or_result(ctx, subject, body, "Reschedule confirmation")) is not None:
        def back() -> bool:
            try:
                ctx.call("calendar.move_event", lambda: t.calendar.move_event(b.calendar_event_id, old[0], old[1]),
                         {"event_id": b.calendar_event_id}, "rollback: no half-send")
                return True
            except Exception:
                return False
        rolled = back() or back()
        if rolled:
            try:
                store_row(*old)
            except Exception:
                pass
        if r.outcome == "paused" and rolled:
            return ActResult(outcome="paused", detail="paused before send; event moved back")
        if not rolled:
            ctx.alert(f"Confirmation to {ctx.who} was not sent and the event for {b.service} could not be moved back. "
                      "Please check the calendar.", "Reschedule failed")
        return ActResult(outcome="failed", detail=r.detail if rolled else "send failed; rollback failed")
    if stored:  # after the send succeeded, so a rolled-back move never reaches the sheet
        A.sync_client_row(ctx, b.client_id)
    A._label(ctx, "backoffice/reschedule")
    A._mark_read(ctx)
    if notify:
        ctx.to_owner(OT.reschedule_notice(cfg, it.sender, b.service, old[0], slot))
    return ActResult(outcome="acted", detail=f"moved {svc.name}")


def execute_reschedule(ctx: A.Ctx, p: dict, sender: str, name: str | None, new_start: datetime | None) -> ActResult:
    """Owner approved a picked slot (approvals._execute). Re-checks everything; taken since -> None-like failure detail."""
    t, cfg = ctx.tools, ctx.tools.config
    bid = p.get("booking_id")
    b = next((x for x in t.store.list_bookings() if x.id == bid), None) if bid else None
    cl = t.store.get_client(b.client_id) if b else None
    if b is None or b.status not in ("confirmed", "moved") or not cl or cl.email.strip().lower() != sender.strip().lower():
        return ActResult(outcome="failed", detail="The booking is no longer available to move.")
    svc = cfg.find_service(b.service)
    if svc is None or not b.calendar_event_id or new_start is None:
        return ActResult(outcome="failed", detail="This request cannot be moved automatically.")
    if b.status == "moved" and local(cfg, b.start) == local(cfg, new_start):
        return ActResult(outcome="acted", detail="Already moved to that time. Nothing was changed.")
    ext = Extraction(service=svc.name, client_name=name, requested_start=new_start)
    slot = choose_slot(cfg, t.calendar, ext, t.clock.now())
    if slot is None:
        return ActResult(outcome="failed", detail="__taken__")
    subject, body, items = render_reschedule_email(cfg, svc, slot[0], slot[1], name)
    chk = _check(ctx, body, items, slot)
    if not chk.passed:
        return ActResult(outcome="failed", detail="blocked by self-check: " + ("; ".join(chk.issues) or "tone"))
    r = move_booking(ctx, b, svc, slot, subject, body, name, notify=False)
    if r.outcome == "acted":
        r.detail = f"Moved {svc.name} to {slot[0].strftime('%a %d %b %H:%M')} and emailed them."
    return r
