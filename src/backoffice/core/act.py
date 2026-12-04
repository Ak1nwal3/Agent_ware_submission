"""Step 4: act or ask the owner. Every tool call is audited. Retry once, then alert; never half-send."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from backoffice.contracts.actions import (Action, BookArgs, MailboxArgs, RescheduleArgs, SendReplyArgs,
                                          SheetsRowArgs)
from backoffice.contracts.config import Service
from backoffice.contracts.llm_steps import ActResult, Classification, Decision, Extraction
from backoffice.contracts.tools import ActionBlocked

from . import executor as X
from .audit import audit
from .executor import Ctx  # noqa: F401  (moved to executor; re-exported)
from .blocked import blocked_text, is_pause_like, sheets_hold
from . import owner_text as OT
from .owner_text import safe_text  # noqa: F401  (re-exported)
from .safety import redact_secrets
from .scheduling import choose_slot, clean_name, local, render_booking_email, render_reschedule_email


def _send(ctx: Ctx, subject: str, body: str, reason: str, *, reply_type: str = "answer", items=(), slot=None) -> Any:
    it = ctx.item  # recipient is ALWAYS the header sender (rule 3)
    o = X.execute(Action(kind="send_reply", origin=ctx.origin, provenance=f"gmail:{it.id}", input_id=ctx.key_id,
                         part=ctx.part, args=SendReplyArgs(reply_type=reply_type, to=it.sender, subject=subject, body=body,
                                            thread_id=it.thread_id, line_items=list(items), slot=slot)),
                  ctx.tools, ctx=ctx, reason=reason)
    return X.unwrap(o).result.get("message_id")


def _mailbox(ctx: Ctx, **kw) -> None:
    X.execute(Action(kind="mailbox", origin=ctx.origin, input_id=ctx.item.id,
                     args=MailboxArgs(message_id=ctx.item.id, **kw)), ctx.tools, ctx=ctx)


def _label(ctx: Ctx, label: str) -> None:
    _mailbox(ctx, label=label)


def _mark_handled(ctx: Ctx) -> None:
    _mailbox(ctx, mark_read=True)


def run_book(ctx: Ctx, args: BookArgs):
    it = ctx.item
    return X.execute(Action(kind="book", origin=ctx.origin, provenance=f"gmail:{it.id}", input_id=ctx.key_id,
                            part=ctx.part, args=args), ctx.tools, ctx=ctx)


def check_text(o) -> str:
    return "blocked by self-check: " + ("; ".join(o.reasons) or "tone")


def finish_booking(ctx: Ctx, o, args: BookArgs) -> ActResult:
    """Post-steps of a booking the executor ran (also used by approvals): label, mark read, quote won, owner notice."""
    t, it = ctx.tools, ctx.item
    if (r := o.result.get("act")) is not None:
        return r
    if o.status in ("refused", "queued") and o.check is not None:  # the executor's own self-check refused it
        return ActResult(outcome="failed", detail=check_text(o))
    X.unwrap(o)  # a calendar hold (or an unexpected refusal) propagates to the caller as before
    _label(ctx, "backoffice/booking")
    _mark_handled(ctx)
    # the booking row and the Clients-sheet row are executor steps (store_booking, sheets_sync)
    try:  # a booked client's open quote is won: stops chasing and feeds the weekly count
        for q in t.store.list_quotes("sent"):
            if q.client_id == ctx.client_id and ctx.client_id:
                q.status = "won"
                t.store.upsert_quote(q)
                audit(t, it, "tool_call", "store.upsert_quote", f"quote {q.id} won", "booking confirmed", ctx.flags)
    except Exception:
        pass  # cosmetic: never affects the booking
    if args.notify:  # to_owner audits and swallows failures: the booking is done, never rolled back for a notice
        svc = t.config.find_service(args.service)
        if svc is not None:
            ctx.to_owner(OT.booking_notice(t.config, svc, it.sender, (args.start, args.end), args.client_name))
    return ActResult(outcome="acted", detail=f"booked {args.service}")


def act_booking(ctx: Ctx, svc: Service, slot: tuple[datetime, datetime], subject: str, body: str,
                client_name: str | None, notify: bool = True, items=()) -> ActResult:
    args = BookArgs(service=svc.name, start=slot[0], end=slot[1], client_name=client_name, subject=subject, body=body,
                    line_items=[(n, float(p)) for n, p in items], notify=notify, to=ctx.item.sender,
                    thread_id=ctx.item.thread_id, client_id=ctx.client_id or None)
    return finish_booking(ctx, run_book(ctx, args), args)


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
            ref = str(X.unwrap(_sheet(ctx, SheetsRowArgs(tab="clients", row=row))).result.get("ref") or "")
            c.sheets_row = "" if ref.startswith("null:") or ref.endswith("!?") else ref  # never keep a "null:..." / "Clients!?" placeholder
            t.store.upsert_client(c)
            return
        for col, v in zip("ABCDEF", row):
            X.unwrap(_sheet(ctx, SheetsRowArgs(tab="clients", op="update_cell", column=col, value=v,
                                               row_ref=c.sheets_row)))
    except Exception as e:  # tool errors were audited by ctx.call; store errors were not, so audit here (rule 10)
        if isinstance(e, ActionBlocked) and sheets_hold(e.reason):
            return  # Sheets switched off on purpose: the tool_blocked audit row is the record, no alert
        try:
            audit(t, ctx.item, "tool_error", "sync_client_row", type(e).__name__, "client row sync; booking stands", ctx.flags)
        except Exception:
            pass


def _sheet(ctx: Ctx, args: SheetsRowArgs, reason: str = "sync client row"):
    return X.execute(Action(kind="sheets_row", origin=ctx.origin, input_id=ctx.key_id, args=args), ctx.tools,
                     ctx=ctx, reason=reason)


def act_clarify(ctx: Ctx, subject: str, body: str) -> ActResult:
    try:
        _send(ctx, subject, body, "one clarifying question", reply_type="clarify")
    except ActionBlocked as b:
        if is_pause_like(b.reason):
            return ActResult(outcome="paused", detail="paused")
        ctx.alert(f"Question to {ctx.who} blocked: {blocked_text(b.reason)}", "Email not sent")
        return ActResult(outcome="failed", detail=blocked_text(b.reason))
    except Exception:
        ctx.alert(f"Question to {ctx.who} could not be sent after one retry.", "Email not sent")
        return ActResult(outcome="failed", detail="send failed twice")
    _mark_handled(ctx)
    return ActResult(outcome="clarified", detail="asked one question")


def build_ask_args(ctx: Ctx, proposed: str, ext: Extraction | None, picked: datetime | None,
                   extra: dict | None) -> BookArgs | RescheduleArgs | None:
    """The exact action Approve will run, fixed NOW (exec-p3 decision 4), rendered in code with live prices. None =
    nothing executable (Approve only marks handled; Edit still sends the owner's text)."""
    t, it, cfg = ctx.tools, ctx.item, ctx.tools.config
    if proposed == "confirm_booking":
        svc = cfg.find_service(ext.service or "") if ext and ext.service else None
        if svc is None or {"unknown_item", "invalid_date"} & set(ctx.flags):
            return None
        e2 = ext.model_copy(update={"requested_start": picked, "requested_end": None}) if picked is not None else ext
        slot = choose_slot(cfg, t.calendar, e2, t.clock.now())  # may raise ActionBlocked (calendar off): callers decide
        if slot is None:
            return None
        subject, body, items = render_booking_email(cfg, svc, slot[0], slot[1], ext.client_name)
        return BookArgs(service=svc.name, start=slot[0], end=slot[1], client_name=ext.client_name, subject=subject,
                        body=body, line_items=[(n, float(p)) for n, p in items], notify=False, to=it.sender,
                        thread_id=it.thread_id, client_id=ctx.client_id or None)
    if proposed == "reschedule" and picked is not None and (extra or {}).get("booking_id"):
        from . import records as R  # lazy: records imports this module
        return R.build_reschedule_args(ctx, extra["booking_id"], ext.client_name if ext else None, picked)
    return None


def act_ask_owner(ctx: Ctx, decision: Decision, cls: Classification, ext: Extraction | None,
                  subject: str | None = None, snippet: str = "", picked: datetime | None = None,
                  extra: dict | None = None) -> ActResult:
    from . import approvals as AP  # lazy: approvals imports this module
    t, it = ctx.tools, ctx.item
    why = decision.needs_owner_because or decision.reason
    ctx.verdict = decision.model_copy(update={"action": "ask_owner"})  # this path only asks, whatever the caller passed
    if picked is not None:  # the slot the customer picked from OUR offer, held in OUR thread row
        ext = (ext or Extraction()).model_copy(update={"requested_start": picked, "requested_end": None})
    subj = subject if subject is not None else it.subject
    ask = X.AskInfo(
        summary=OT.esc(f"{cls.type} from {ctx.who}: {(ext.service if ext and ext.service else subj)[:40]}", 160),
        reason=safe_text(decision.reason or why), why=why, type=cls.type, proposed=decision.proposed,
        snippet=redact_secrets(snippet)[:300], flags=list(ctx.flags), holding_note=ctx.holding_note,
        holding_sent=ctx.holding_sent, picked_slot=picked is not None, message_id=it.id, subject=subj[:200],
        client_name=ext.client_name if ext else None, service=ext.service if ext else None,
        requested_start=ext.requested_start if ext else None, requested_end=ext.requested_end if ext else None,
        extra=dict(extra or {}), part=ctx.part, auth=it.auth, auth_detail=it.auth_detail,
        reply_to_header=it.reply_to if it.reply_to and it.reply_to != it.sender.strip().lower() else "")
    try:
        args = build_ask_args(ctx, decision.proposed, ext, picked, extra)
    except Exception:  # calendar off / lookup failed: nothing executable, the owner decides
        args = None
    try:
        ap = None
        if args is not None:
            o = X.execute(Action(kind=args.kind, origin=ctx.origin, provenance=f"gmail:{it.id}", input_id=ctx.key_id,
                                 part=ctx.part, args=args), t, ctx=ctx, reason=why, ask=ask)
            if o.status == "queued" and o.approval_id:
                ap = o.approval_id
        if ap is None:  # nothing executable (complaint, discount, unknown item, no free slot ...)
            row = AP.create(ctx, None, ask)
            AP.announce(ctx, row, AP.card_text(t, row))
            ap = row.id
    except Exception as e:
        audit(t, it, "tool_error", "store.add_approval", str(e), "create approval", ctx.flags)
        ctx.alert(f"Could not record an approval for {ctx.who}: {OT.esc(why)}", "Something failed")
        return ActResult(outcome="failed", detail="approval not stored")
    _label(ctx, "backoffice/needs-owner")
    return ActResult(outcome="asked_owner", approval_id=ap, detail=why)


def act_holding_reply(ctx: Ctx, subject: str, body: str) -> None:
    """Send the fixed holding email. Never raises; records a code in ctx for the owner message."""
    try:
        _send(ctx, subject, body, "holding reply (complaint/refund)", reply_type="holding")
        ctx.holding_sent, ctx.holding_note = True, "sent"
    except ActionBlocked as b:
        ctx.holding_note = f"failed: {blocked_text(b.reason)}"
    except Exception:
        ctx.holding_note = "failed: send failed twice"


def act_ignore(ctx: Ctx) -> ActResult:
    _label(ctx, "backoffice/spam")
    return ActResult(outcome="ignored", detail="spam labelled, no reply")


def act_blocked(ctx: Ctx, why: str) -> ActResult:
    """exec-p4 blocklist / no-reply sender: label + mark read, never a reply, holding mail or owner card."""
    _label(ctx, "backoffice/blocked")
    _mark_handled(ctx)
    return ActResult(outcome="ignored", detail=f"blocked sender: {why}")


def act_stop(ctx: Ctx) -> ActResult:
    """Rule 7 stop-on-no: mark the mail read, send nothing, no label."""
    _mark_handled(ctx)
    return ActResult(outcome="ignored", detail="client said no; no reply sent")


def act_triage(ctx: Ctx, summary: str) -> ActResult:
    ctx.to_owner(OT.triage(f"{ctx.item.source} {ctx.item.id}", summary))
    return ActResult(outcome="acted", detail="triage summary sent to owner")
