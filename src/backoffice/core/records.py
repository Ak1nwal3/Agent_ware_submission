"""M5 handlers: quote, invoice/receipt logging, question, cancel, reschedule. Called from pipeline._run after decide().
Same sequence as booking: render in code -> self_check -> act -> audit -> label -> mark_read. The LLM never writes a
customer sentence or a price (rule 2); there is no payment tool (rule 4); recipient = header sender (rule 3)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from backoffice.contracts.actions import Action, CancelArgs, RescheduleArgs, SheetsRowArgs
from backoffice.contracts.gates import blocked_by
from backoffice.contracts.db import Booking, Document, Quote, Thread
from backoffice.contracts.llm_steps import ActResult, Classification, Decision, Extraction, SelfCheckResult
from backoffice.contracts.tools import ActionBlocked

from . import act as A, owner_text as OT
from .audit import audit
from .blocked import blocked_text, calendar_hold, is_pause_like, sheets_hold
from .scheduling import (choose_slot, is_day_only, local, render_answer_email, render_cancel_email,
                         render_offer_question, render_quote_email, render_reschedule_email, render_time_question,
                         duration_min, in_hours, quote_names)
from . import executor as X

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
    return X.run_self_check(ctx.item, ctx.tools, to=ctx.item.sender, body=body, line_items=items, slot=slot,
                            flags=ctx.flags)


def _failed_check(d: Decision, chk: SelfCheckResult) -> Out:
    return Out(_ask(d, "self-check failed: " + ("; ".join(chk.issues) or "tone/other")), check=chk)


def _send_or_result(ctx: A.Ctx, subject: str, body: str, what: str, chk: SelfCheckResult, reply_type: str,
                    items=()) -> ActResult | None:
    """None = sent. Otherwise the final ActResult (customer mail not sent, owner told)."""
    try:
        A._send(ctx, subject, body, what, reply_type=reply_type, items=items)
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
        ref = X.unwrap(A._sheet(ctx, SheetsRowArgs(tab=tab, row=row), reason=f"log {what} to the spreadsheet")).result.get("ref")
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


def _cell(v, n: int = 100):
    return OT.esc(v, n) if isinstance(v, str) else v


# ---------------------------------------------------------------- quote
def _quote(ctx: A.Ctx, cls: Classification, ext: Extraction, d: Decision) -> Out:
    cfg, t, it = ctx.tools.config, ctx.tools, ctx.item
    wanted = quote_names(cfg, ext) or [("", 1)]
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
    if (r := _send_or_result(ctx, subject, body, "Quote", chk, "quote", items)) is not None:
        return Out(d, r, chk)
    return record_quote(ctx, d, lines, total, chk)


def record_quote(ctx: A.Ctx, d: Decision, lines, total: float, chk: SelfCheckResult) -> Out:
    """After a quote email left (alone, or as a section of one assembled email): label, thread, Quote row, sheet."""
    t, it = ctx.tools, ctx.item
    A._label(ctx, "backoffice/quote")
    A._mark_handled(ctx)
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
    A._label(ctx, "backoffice/blocked" if it.source == "email" and blocked_by(it.sender, cfg) else f"backoffice/{kind}")
    A._mark_handled(ctx)  # never replies to the sender, never pays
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
    if (r := _send_or_result(ctx, "Re: " + (ctx.item.subject[:100] or "your question"), body, "Answer", chk, "answer", items)) is not None:
        return Out(d, r, chk)
    A._label(ctx, "backoffice/question")
    A._mark_handled(ctx)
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
    o = X.execute(Action(kind="cancel", origin=ctx.origin, provenance=f"gmail:{it.id}", input_id=ctx.key_id,
                         args=CancelArgs(booking_id=b.id or 0, subject=subject, body=body, to=it.sender,
                                         thread_id=it.thread_id)), t, ctx=ctx)
    if (r := o.result.get("act")) is not None:
        return Out(d, r, chk)
    if o.status in ("refused", "queued") and o.check is not None:  # the executor's own self-check refused it
        return _failed_check(d, o.check)
    X.unwrap(o)  # calendar hold: the pipeline turns this into an owner ask, approvals into a retry notice
    A._label(ctx, "backoffice/cancel")
    A._mark_handled(ctx)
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
    return Out(d, move_booking(ctx, b, svc, slot, subject, body, ext.client_name, items=items), chk)


def run_move(ctx: A.Ctx, args: RescheduleArgs):
    return X.execute(Action(kind="reschedule", origin=ctx.origin, provenance=f"gmail:{ctx.item.id}", input_id=ctx.key_id,
                            args=args), ctx.tools, ctx=ctx)


def finish_move(ctx: A.Ctx, o, args: RescheduleArgs, b: Booking, notify: bool = True) -> ActResult:
    """Post-steps of a move the executor ran (also used by approvals)."""
    cfg, it = ctx.tools.config, ctx.item
    if (r := o.result.get("act")) is not None:
        return r
    if o.status in ("refused", "queued") and o.check is not None:
        return ActResult(outcome="failed", detail=A.check_text(o))
    X.unwrap(o)  # calendar hold: nothing was changed, the caller decides
    old = o.result["old"]
    if o.result["stored"]:  # after the send succeeded, so a rolled-back move never reaches the sheet
        A.sync_client_row(ctx, b.client_id)
    A._label(ctx, "backoffice/reschedule")
    A._mark_handled(ctx)
    if notify:
        ctx.to_owner(OT.reschedule_notice(cfg, it.sender, b.service, old[0], (args.start, args.end)))
    return ActResult(outcome="acted", detail=f"moved {b.service}")


def move_booking(ctx: A.Ctx, b: Booking, svc, slot, subject: str, body: str, client_name: str | None,
                 notify: bool = True, items=()) -> ActResult:
    """Move the calendar event, update the row, confirm by email. Send fails -> move back once, else tell the owner."""
    it = ctx.item
    args = RescheduleArgs(booking_id=b.id or 0, start=slot[0], end=slot[1], subject=subject, body=body, to=it.sender,
                          thread_id=it.thread_id, line_items=[(n, float(p)) for n, p in items])
    r = finish_move(ctx, run_move(ctx, args), args, b, notify)
    return r.model_copy(update={"detail": f"moved {svc.name}"}) if r.outcome == "acted" else r


def build_reschedule_args(ctx: A.Ctx, booking_id, name: str | None, new_start: datetime | None) -> RescheduleArgs | None:
    """The move the owner is asked to approve (a slot the customer picked from our offer). None = not movable (exec-p3:
    fixed at card time, re-validated by the executor at run time)."""
    t, cfg, it = ctx.tools, ctx.tools.config, ctx.item
    b = next((x for x in t.store.list_bookings() if x.id == booking_id), None) if booking_id else None
    cl = t.store.get_client(b.client_id) if b else None
    if b is None or b.status not in ("confirmed", "moved") or not cl or cl.email.strip().lower() != it.sender.strip().lower():
        return None
    svc = cfg.find_service(b.service)
    if svc is None or not b.calendar_event_id or new_start is None:
        return None
    slot = choose_slot(cfg, t.calendar, Extraction(service=svc.name, client_name=name, requested_start=new_start), t.clock.now())
    if slot is None:
        return None
    subject, body, items = render_reschedule_email(cfg, svc, slot[0], slot[1], name)
    return RescheduleArgs(booking_id=b.id or 0, start=slot[0], end=slot[1], subject=subject, body=body, to=it.sender,
                          thread_id=it.thread_id, line_items=[(n, float(p)) for n, p in items])
