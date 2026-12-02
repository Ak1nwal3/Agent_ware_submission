"""Owner decisions on stored approvals. Everything goes through self-check and the send gate (rules 5, 6, 11, 12).
Never raises. shortcut: Approve only executes confirm_booking; other types are closed, the owner uses Edit to reply."""
from __future__ import annotations

import json
from datetime import datetime

from backoffice.contracts.db import Approval, Client, Thread
from backoffice.contracts.llm_steps import ActResult, Extraction
from backoffice.contracts.pipeline import InboundItem, Toolbox
from backoffice.contracts.tools import ActionBlocked

from . import act as A
from . import records as R
from .audit import audit
from .blocked import STALE_KEY, STALE_TEXT, blocked_text, calendar_hold, is_pause_like
from .scheduling import (choose_slot, is_day_only, local, render_booking_email, render_clarify_email,
                         render_offer_question, render_owner_reply_email, render_slot_declined_email)
from . import executor as X
from .executor import run_self_check


def is_stale(approval: Approval, tools: Toolbox) -> bool:
    """True when the approval belongs to the previous Google account (kv google_stale_approvals, JSON id list)."""
    try:
        ids = json.loads(tools.store.kv_get(STALE_KEY) or "[]")
        return isinstance(ids, list) and approval.id in ids
    except Exception:
        return False


def _stale_audit(approval: Approval, tools: Toolbox, tag: str) -> None:
    p = approval.payload
    item = InboundItem(id=p.get("message_id") or approval.input_id, source="email", sender=p.get("sender") or "",
                       subject=p.get("subject", ""), thread_id=p.get("thread_id"), received_at=tools.clock.now())
    try:
        audit(tools, item, f"{tag}:{approval.id}:stale", "", "refused: belongs to the previous account",
              "nothing sent; the email came to the previous Google account", ())
    except Exception:
        pass


def execute_approval(approval: Approval, tools: Toolbox, edit_text: str | None = None) -> ActResult:
    if is_stale(approval, tools):  # before any tool call: nothing is sent, no event is made in the new calendar
        _stale_audit(approval, tools, "owner_approve_refused")
        return ActResult(outcome="failed", detail=STALE_TEXT)
    try:
        r = _execute(approval, tools, edit_text)
        if r.outcome == "paused" and r.detail == X._LIMIT:  # rate limit: the approval stays pending, not "paused"
            return ActResult(outcome="failed", detail=r.detail)
        return r
    except ActionBlocked as b:  # a service was switched off / not connected before or between tool calls
        if calendar_hold(b.reason):
            return ActResult(outcome="failed", detail=blocked_text(b.reason) + " Switch it on, then approve again.")
        if is_pause_like(b.reason):
            return ActResult(outcome="paused", detail=blocked_text(b.reason))
        return ActResult(outcome="failed", detail=blocked_text(b.reason))
    except Exception as e:
        return ActResult(outcome="failed", detail=f"error: {type(e).__name__}")


def _dt(v):
    return datetime.fromisoformat(v) if v else None


def _execute(ap: Approval, tools: Toolbox, edit_text: str | None) -> ActResult:
    p, cfg = ap.payload, tools.config
    sender = p.get("sender") or ""
    item = InboundItem(id=p.get("message_id") or ap.input_id, source="email", sender=sender,
                       subject=p.get("subject", ""), thread_id=p.get("thread_id"), received_at=tools.clock.now())
    ctx = A.Ctx(item, tools, flags=list(p.get("flags", [])), origin="owner", input_id=f"approval:{ap.id}")
    tag = f"{'owner_edited' if edit_text is not None else 'owner_approved'}:{ap.id}"
    audit(tools, item, tag, "", f"proposed={p.get('proposed')}", "owner decision", ctx.flags)
    if not sender:
        return ActResult(outcome="failed", detail="approval has no stored sender")

    if (got := X.resume_unfinished(tools, ctx.key_id, ctx)) is not None:  # crashed earlier run: resume, never re-decide
        ok = all(o.status == "done" for o in got[1])
        if not ok and any(o.status == "refused" and o.reasons[:1] == ["in_progress"] for o in got[1]):
            return ActResult(outcome="failed", detail="Still finishing an earlier attempt, try again in a few minutes.")
        if not ok and any(o.status == "refused" and o.reasons[:1] in (["paused"], ["rate_limited"]) for o in got[1]):
            return ActResult(outcome="paused", detail="Held for now; reply to this approval again to finish it.")
        note = " Your edit was not sent." if ok and edit_text is not None else ""
        return ActResult(outcome="acted" if ok else "failed",
                         detail=("Resumed the interrupted action." + note) if ok else "The interrupted action could not be finished.")

    if edit_text is not None:
        subject, body = render_owner_reply_email(cfg, edit_text)
        chk = run_self_check(item, tools, to=sender, body=body, flags=ctx.flags, ok_reason="owner reply checked")
        if not chk.passed:
            return ActResult(outcome="failed", detail="blocked by self-check: " + ("; ".join(chk.issues) or "tone"))
        try:
            A._send(ctx, subject, body, "owner-written reply", check=chk)
        except ActionBlocked as b:
            return ActResult(outcome="paused" if is_pause_like(b.reason) else "failed", detail=blocked_text(b.reason))
        except Exception:
            return ActResult(outcome="failed", detail="send failed twice")
        A._mark_handled(ctx)
        return ActResult(outcome="acted", detail="Your reply was sent.")

    if p.get("proposed") == "reschedule":
        r = R.execute_reschedule(ctx, p, sender, p.get("client_name"), _dt(p.get("requested_start")))
        if r.detail == "__taken__":  # taken since the pick: offer again, never move to another time
            svc = cfg.find_service(next((b.service for b in tools.store.list_bookings() if b.id == p.get("booking_id")), "") or "")
            st = _dt(p.get("requested_start"))
            if svc is None or st is None:
                return ActResult(outcome="failed", detail="This request cannot be moved automatically.")
            return _reoffer(ctx, ap, svc, Extraction(service=svc.name, client_name=p.get("client_name"), requested_start=st),
                            sender, p.get("booking_id"))
        return r
    if p.get("proposed") != "confirm_booking":
        return ActResult(outcome="acted", detail="Marked handled. Nothing was sent.")

    svc = cfg.find_service(p.get("service") or "")
    if svc is None or {"unknown_item", "invalid_date"} & set(ctx.flags):
        return ActResult(outcome="failed", detail="This request cannot be booked automatically.")
    ext = Extraction(service=svc.name, client_name=p.get("client_name"),
                     requested_start=_dt(p.get("requested_start")), requested_end=_dt(p.get("requested_end")))
    slot = choose_slot(cfg, tools.calendar, ext, tools.clock.now())
    if slot is None and ext.requested_start is not None and not is_day_only(cfg, ext.requested_start):
        return _reoffer(ctx, ap, svc, ext, sender)  # taken since the pick: offer again, never book another time
    if slot is None:
        return ActResult(outcome="failed", detail="No free slot is left for this request.")
    subject, body, items = render_booking_email(cfg, svc, slot[0], slot[1], ext.client_name)
    chk = run_self_check(item, tools, to=sender, body=body, line_items=items, slot=slot, flags=ctx.flags)
    if not chk.passed:
        return ActResult(outcome="failed", detail="blocked by self-check: " + ("; ".join(chk.issues) or "tone"))
    try:
        ctx.client_id = tools.store.upsert_client(Client(email=sender))
    except Exception:
        pass
    r = A.act_booking(ctx, svc, slot, subject, body, ext.client_name, notify=False, check=chk)  # owner just approved
    if r.outcome == "acted":
        r.detail = f"Booked {svc.name} on {slot[0].strftime('%a %d %b %H:%M')} and emailed them."
    return r


def _reoffer(ctx: A.Ctx, ap: Approval, svc, ext: Extraction, sender: str, booking_id: int | None = None) -> ActResult:
    tools, item, p = ctx.tools, ctx.item, ap.payload
    now = tools.clock.now()
    q, offer = render_offer_question(tools.config, tools.calendar, svc, local(tools.config, ext.requested_start), now)
    body = render_clarify_email(tools.config, ext.client_name, q)
    chk = run_self_check(item, tools, to=sender, body=body, flags=ctx.flags, ok_reason="re-offer checked")
    if not chk.passed:
        return ActResult(outcome="failed", detail="blocked by self-check: " + ("; ".join(chk.issues) or "tone"))
    r = A.act_clarify(ctx, "Re: " + (p.get("subject", "")[:100] or "your message"), body, check=chk)
    if r.outcome == "clarified":
        r.detail = ("That time was taken, so I offered them new times." if offer
                    else "That time was taken and no free times were found, so I asked them for another time.")
        tid = p.get("thread_id")
        try:
            if tid:
                th = tools.store.get_thread(tid) or Thread(gmail_thread_id=tid, last_activity=now)
                th.offered_slots, th.offered_service = offer, (svc.name if offer else "")
                th.offered_booking_id = booking_id if offer else None
                th.status, th.last_activity = "waiting_client", now
                tools.store.upsert_thread(th)
        except Exception:
            pass
    return r


def reject_approval(ap: Approval, tools: Toolbox) -> ActResult:
    """Record the rejection, then (picked slots only) send one fixed polite email. Never raises."""
    try:
        try:
            tools.store.decide_approval(ap.id, "rejected", tools.clock.now())
        except Exception:
            return ActResult(outcome="failed", detail="not recorded")
        if is_stale(ap, tools):  # recorded as rejected, but the customer gets nothing from the new account
            _stale_audit(ap, tools, "owner_rejected")
            return ActResult(outcome="failed", detail=STALE_TEXT)
        p, cfg = ap.payload, tools.config
        sender = p.get("sender") or ""
        item = InboundItem(id=p.get("message_id") or ap.input_id, source="email", sender=sender,
                           subject=p.get("subject", ""), thread_id=p.get("thread_id"), received_at=tools.clock.now())
        ctx = A.Ctx(item, tools, flags=list(p.get("flags", [])), origin="owner", input_id=f"approval:{ap.id}")
        audit(tools, item, f"owner_rejected:{ap.id}", "", "picked slot declined", "owner decision", ctx.flags)
        st = _dt(p.get("requested_start"))
        if not sender or st is None:
            return ActResult(outcome="failed", detail="no stored sender or time")
        s = local(cfg, st)
        subject, body = render_slot_declined_email(cfg, p.get("client_name"), f"{s.strftime('%a %d %b')} at {s.strftime('%H:%M')}")
        chk = run_self_check(item, tools, to=sender, body=body, flags=ctx.flags, ok_reason="declined email checked")
        if not chk.passed:
            return ActResult(outcome="failed", detail="self-check failed")
        try:
            A._send(ctx, subject, body, "picked slot declined", check=chk)
        except ActionBlocked as b:
            return ActResult(outcome="paused" if is_pause_like(b.reason) else "failed", detail=blocked_text(b.reason))
        except Exception:
            return ActResult(outcome="failed", detail="send failed twice")
        A._mark_handled(ctx)
        return ActResult(outcome="acted", detail="declined email sent")
    except Exception as e:
        return ActResult(outcome="failed", detail=f"error: {type(e).__name__}")
