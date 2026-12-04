"""Owner decisions on stored approvals (exec-p3). An approval is a hash-bound record of the exact action the owner saw;
"yes" runs THAT action after the executor re-checks it against the current state. Never raises.
shortcut: Approve executes book / reschedule only; other types are closed, the owner uses Edit to reply."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime

from backoffice.contracts.actions import (Action, ApprovedAction, BookArgs, OwnerTaskPlan, RescheduleArgs, SendReplyArgs,
                                          bind)
from backoffice.contracts.db import Approval, Client, Thread
from backoffice.contracts.llm_steps import ActResult, Decision, Extraction
from backoffice.contracts.pipeline import InboundItem, Toolbox
from backoffice.contracts.tools import ActionBlocked

from . import act as A
from . import owner_buttons as OB, owner_focus, owner_text as OT
from . import records as R
from .audit import audit
from .blocked import STALE_KEY, STALE_TEXT, blocked_text, calendar_hold, is_pause_like
from .safety import redact_secrets
from .scheduling import (local, render_booking_email, render_cancel_email, render_clarify_email, render_offer_question,
                         render_owner_reply_email, render_reschedule_email, render_slot_declined_email)
from . import executor as X

ALREADY = "Already decided."
CLOSED = "Nothing is waiting on this approval now."  # a failed result that ends with this closed the approval
TAMPERED = "This approval no longer matches what I stored, so I did not run it. Please reject it."


class Tampered(Exception):
    """action_json no longer hashes to action_hash."""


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


def _h12(h: str) -> str:
    return (h or "")[:12]


def _dt(v):
    return datetime.fromisoformat(v) if v else None


def _newest_version(tools: Toolbox) -> int | None:
    try:
        vs = tools.store.list_config_versions()
        return max((v.id for v in vs if v.id is not None), default=None)
    except Exception:
        return None


# ------------------------------------------------------------------------------------------ bound records
def load_bound(ap: Approval) -> ApprovedAction:
    """The stored ApprovedAction, only if its text still hashes to action_hash (never read from payload)."""
    if not ap.action_hash or hashlib.sha256(ap.action_json.encode()).hexdigest() != ap.action_hash:
        raise Tampered(f"approval {ap.id}")
    return ApprovedAction.model_validate_json(ap.action_json)


def load_task_plan(ap: Approval) -> OwnerTaskPlan:
    """The owner-task plan the owner confirmed, only if it still hashes to action_hash."""
    if not ap.action_hash or hashlib.sha256(ap.action_json.encode()).hexdigest() != ap.action_hash:
        raise Tampered(f"approval {ap.id}")
    return OwnerTaskPlan.model_validate_json(ap.action_json)


def _display(aa: ApprovedAction, why: str, extra: dict | None = None, start=None, end=None) -> dict:
    """payload = display / legacy copy only: nothing ever executes from it once action_hash is set."""
    start = getattr(aa.args, "start", None) or aa.requested_start or start
    end = getattr(aa.args, "end", None) or aa.requested_end or end
    return {"proposed": aa.proposed, "sender": aa.reply_to, "thread_id": aa.thread_id, "type": aa.type,
            "flags": list(aa.flags), "message_id": aa.message_id, "subject": aa.subject, "service": aa.service,
            "requested_start": start.isoformat() if start else None, "requested_end": end.isoformat() if end else None,
            "client_name": aa.client_name, "holding_sent": aa.holding_sent, "why": why,
            **({"picked_slot": True} if aa.picked_slot else {}), **(extra or {})}


def _add(tools: Toolbox, item: InboundItem, aa: ApprovedAction, summary: str, reason: str, why: str,
         extra: dict | None = None, start=None, end=None, supersedes: int | None = None, flags=()) -> Approval:
    j, h = bind(aa)
    ap = Approval(kind="action", action_proposed=summary, reason=reason, payload=_display(aa, why, extra, start, end),
                  input_id=item.id, created_at=tools.clock.now(), action_json=j, action_hash=h,
                  config_version=_newest_version(tools), supersedes=supersedes)
    ap.id = tools.store.add_approval(ap)
    audit(tools, item, "tool_call", "store.add_approval", f"approval {ap.id} #{_h12(h)}", why, list(flags))
    return ap


def create(ctx: X.Ctx, args, ask: X.AskInfo) -> Approval:
    """Store a pending approval for `args` (None = nothing executable). The Approval holds what the owner will be shown."""
    it = ctx.item
    reply = (getattr(args, "to", "") if args is not None else "") or it.sender
    aa = ApprovedAction(
        proposed=ask.proposed or (args.kind if args is not None else ""), type=ask.type, args=args, reply_to=reply,
        thread_id=(args.thread_id if args is not None else it.thread_id), message_id=ask.message_id or it.id,
        subject=redact_secrets(ask.subject or it.subject[:200]), client_name=ask.client_name, service=ask.service,
        flags=list(ask.flags), picked_slot=ask.picked_slot, holding_sent=ask.holding_sent or ctx.holding_sent,
        holding_note=ask.holding_note or ctx.holding_note, snippet=redact_secrets(ask.snippet)[:300],
        requested_start=ask.requested_start, requested_end=ask.requested_end,
        booking_id=(ask.extra or {}).get("booking_id"), auth=ask.auth, auth_detail=ask.auth_detail[:200],
        reply_to_header=ask.reply_to_header[:254], part=ask.part)
    summary = ask.summary or OT.esc(f"{ask.type} from {ctx.who}", 160)
    return _add(ctx.tools, it, aa, summary, ask.reason or "needs the owner", ask.why or ask.reason, ask.extra,
                ask.requested_start, ask.requested_end, flags=ctx.flags)


def card_text(tools: Toolbox, ap: Approval, note: str = "") -> str:
    """The owner card, built ONLY from the stored ApprovedAction (the plain-language reason is display text)."""
    aa = load_bound(ap)
    a = aa.args
    svc_name = aa.service or (a.service if isinstance(a, BookArgs) else None)
    shown = getattr(a, "start", None)
    if shown is None and aa.type == "booking":  # nothing executable: show what the customer asked for (display copy)
        try:
            shown = aa.requested_start or _dt((ap.payload or {}).get("requested_start"))  # payload: legacy rows
        except Exception:
            shown = None
    ext = Extraction(service=svc_name, client_name=aa.client_name, requested_start=shown)
    why = (ap.payload or {}).get("why") or ap.reason
    text = OT.approval_request(tools.config, ap.id, aa.type, aa.reply_to, ext, aa.flags, why, aa.snippet,
                               aa.holding_note, a is not None, aa.picked_slot, aa.auth, aa.auth_detail,
                               aa.reply_to_header)
    return f"{note}\n\n{text}" if note else text


def announce(ctx: X.Ctx, ap: Approval, text: str, focus: bool = False) -> None:
    """Send the card, remember the sent sid for swipe replies; focus it when it replaces a card the owner was answering."""
    ctx.to_owner(text, OB.task(ap.id))
    if focus:
        owner_focus.set_focus(ctx.tools, ap.id)
    r = ctx.owner_res
    if getattr(r, "status", "") == "sent":  # queued sends have no sid: swipe falls back to focus/ids
        owner_focus.remember_sid(ctx.tools.store, getattr(r, "message_id", ""), ap.id)


def _set_executed(tools: Toolbox, approval_id: int, h: str) -> None:
    """Record what actually ran. A failure here never undoes or repeats the send: log, alert, continue."""
    try:
        tools.store.set_executed_hash(approval_id, h)
    except Exception as e:
        msg = f"Could not record what ran for approval #{approval_id}: {redact_secrets(str(e))}. The action itself was done."
        logging.getLogger(__name__).error(msg)
        try:
            X.notify_owner(tools, msg, reason="executed_hash write failed", swallow=True)
        except Exception:
            pass


# ------------------------------------------------------------------------------------------ run
def execute_approval(approval: Approval, tools: Toolbox, edit_text: str | None = None) -> ActResult:
    return execute_approved(approval.id, tools, edit_text=edit_text)


def execute_approved(approval_id: int, tools: Toolbox, *, edit_text: str | None = None) -> ActResult:
    """The only place an approval id becomes authority. Never raises."""
    try:
        ap = tools.store.get_approval(approval_id)
        if ap is None:
            return ActResult(outcome="failed", detail="No such approval.")
        if is_stale(ap, tools):  # before any tool call: nothing is sent, no event is made in the new calendar
            _stale_audit(ap, tools, "owner_approve_refused")
            return ActResult(outcome="failed", detail=STALE_TEXT)
        r = _run(ap, tools, edit_text, 0)
        if r.outcome == "paused" and r.detail == X._LIMIT:  # rate limit: the approval stays pending, not "paused"
            return ActResult(outcome="failed", detail=r.detail)
        return r
    except ActionBlocked as b:  # a service was switched off / not connected before or between tool calls
        _reopen_any(tools, approval_id)
        if calendar_hold(b.reason):
            return ActResult(outcome="failed", detail=blocked_text(b.reason) + " Switch it on, then approve again.")
        if is_pause_like(b.reason):
            return ActResult(outcome="paused", detail=blocked_text(b.reason))
        return ActResult(outcome="failed", detail=blocked_text(b.reason))
    except Exception as e:
        _reopen_any(tools, approval_id)
        return ActResult(outcome="failed", detail="I could not record your decision; nothing was sent. Please try again.")


def sender_of(ap: Approval) -> str:
    """The customer address of an action approval, for owner messages (bound row: from action_json)."""
    try:
        return load_bound(ap).reply_to
    except Exception:
        return (ap.payload or {}).get("sender", "")


def unfinished(tools: Toolbox, approval_id: int) -> bool:
    """A claimed approval whose run was interrupted: the next tap resumes it instead of saying "already decided"."""
    return bool(X.unfinished_rows(tools, f"approval:{approval_id}"))


def _reopen_any(tools: Toolbox, approval_id: int) -> None:
    """After an exception the claim must not strand the approval: back to pending unless a run is recorded."""
    try:
        cur = tools.store.get_approval(approval_id)
        if cur is not None and cur.decision in ("approved", "edited") and not X.ran(tools, f"approval:{approval_id}"):
            tools.store.reopen_approval(approval_id, cur.decision)
    except Exception:
        pass


def _item(ap: Approval, aa: ApprovedAction, tools: Toolbox) -> InboundItem:
    return InboundItem(id=aa.message_id or ap.input_id, source="email", sender=aa.reply_to, subject=aa.subject,
                       thread_id=aa.thread_id, received_at=tools.clock.now())


def _price_diffs(cfg, aa: ApprovedAction) -> list[tuple[str, float, float | None]]:
    out = []
    for name, price in getattr(aa.args, "line_items", None) or []:
        svc = cfg.find_service(name)
        if svc is None or svc.price != price:
            out.append((name, price, None if svc is None else svc.price))
    return out


def _run(ap: Approval, tools: Toolbox, edit_text: str | None, attempt: int) -> ActResult:
    if not ap.action_hash:  # legacy row: the first tap runs nothing, it issues a fresh bound card
        return _rebind(ap, tools)
    try:
        aa = load_bound(ap)
    except Exception:
        item = InboundItem(id=ap.input_id or f"approval:{ap.id}", source="email", subject="approval",
                           received_at=tools.clock.now())
        audit(tools, item, f"approval_tampered:{ap.id}", "", "refused: stored action does not match its hash",
              "nothing sent; no tool called", ())
        return ActResult(outcome="failed", detail=TAMPERED)
    item = _item(ap, aa, tools)
    ctx = A.Ctx(item, tools, flags=list(aa.flags), origin="owner", input_id=f"approval:{ap.id}", approval_id=ap.id,
                part=aa.part)
    cfg = tools.config

    if (got := X.resume_unfinished(tools, ctx.key_id, ctx)) is not None:  # crashed earlier run: resume, never re-decide
        ok = all(o.status == "done" for o in got[1])
        if not ok and any(o.status == "refused" and o.reasons[:1] == ["in_progress"] for o in got[1]):
            return ActResult(outcome="failed", detail="Still finishing an earlier attempt, try again in a few minutes.")
        if not ok and any(o.status == "refused" and o.reasons[:1] in (["paused"], ["rate_limited"]) for o in got[1]):
            return ActResult(outcome="paused", detail="Held for now; reply to this approval again to finish it.")
        if ok:
            tools.store.decide_approval_if_pending(ap.id, "approved", tools.clock.now())
            _set_executed(tools, ap.id, ap.action_hash)
        note = " Your edit was not sent." if ok and edit_text is not None else ""
        return ActResult(outcome="acted" if ok else "failed",
                         detail=("Resumed the interrupted action." + note) if ok else "The interrupted action could not be finished.")
    if ap.decision != "pending":
        return ActResult(outcome="failed", detail=ALREADY)

    if edit_text is None and (diffs := _price_diffs(cfg, aa)):
        return _supersede(ap, aa, ctx, diffs)

    if edit_text is None and aa.args is None and aa.proposed in ("confirm_booking", "reschedule"):
        return _held(ap, aa, ctx)  # nothing executable yet: try to prepare it, show a fresh card, run nothing

    claimed = "edited" if edit_text is not None else "approved"
    if not tools.store.decide_approval_if_pending(ap.id, claimed, tools.clock.now()):
        return ActResult(outcome="failed", detail=ALREADY)  # two "yes" at once, or chat and web: exactly one runs
    audit(tools, item, f"{'owner_edited' if edit_text is not None else 'owner_approved'}:{ap.id}", "",
          f"proposed={aa.proposed} hash={_h12(ap.action_hash)}", "owner decision", ctx.flags)

    def back(r: ActResult) -> ActResult:  # a refused or failed run: pending again, nothing is lost
        if tools.store.reopen_approval(ap.id, claimed):
            audit(tools, item, f"approval_reopened:{ap.id}", "", r.detail[:120], "run refused; owner can answer again", ctx.flags)
        return r

    if not aa.reply_to:
        return back(ActResult(outcome="failed", detail="approval has no stored sender"))
    if edit_text is not None:
        return _edit(ap, aa, ctx, edit_text, back)
    a = aa.args
    if a is None:
        return ActResult(outcome="acted", detail="Marked handled. Nothing was sent.")
    if isinstance(a, BookArgs):
        try:
            ctx.client_id = a.client_id or tools.store.upsert_client(Client(email=aa.reply_to))
        except Exception:
            pass
        o = A.run_book(ctx, a)
        if _price_refused(o) and attempt == 0:  # config changed since the check above: re-check once
            tools.store.reopen_approval(ap.id, claimed)
            return _run(tools.store.get_approval(ap.id), tools, edit_text, 1)
        if _slot_only_refused(o):
            svc = cfg.find_service(a.service)
            if svc is None:
                return back(ActResult(outcome="failed", detail="This request cannot be booked automatically."))
            r = _reoffer(ctx, ap, aa, svc, Extraction(service=svc.name, client_name=a.client_name,
                                                      requested_start=a.start), aa.reply_to)
            return r if r.outcome == "clarified" else back(r)
        r = A.finish_booking(ctx, o, a)
        if r.outcome == "acted":
            r.detail = f"Booked {a.service} on {a.start.strftime('%a %d %b %H:%M')} and emailed them."
            _set_executed(tools, ap.id, ap.action_hash)
        return r if r.outcome == "acted" else back(r)
    if isinstance(a, RescheduleArgs):
        b = tools.store.get_booking(a.booking_id)
        if b is None or b.status not in ("confirmed", "moved"):
            return back(ActResult(outcome="failed", detail="The booking is no longer available to move."))
        if b.status == "moved" and local(cfg, b.start) == local(cfg, a.start):
            _set_executed(tools, ap.id, ap.action_hash)  # done: the sweep must not reopen it
            return ActResult(outcome="acted", detail="Already moved to that time. Nothing was changed.")
        o = R.run_move(ctx, a)
        if _price_refused(o) and attempt == 0:
            tools.store.reopen_approval(ap.id, claimed)
            return _run(tools.store.get_approval(ap.id), tools, edit_text, 1)
        svc = cfg.find_service(b.service)
        if _slot_only_refused(o) and svc is not None:
            r = _reoffer(ctx, ap, aa, svc, Extraction(service=svc.name, client_name=aa.client_name,
                                                      requested_start=a.start), aa.reply_to, a.booking_id)
            return r if r.outcome == "clarified" else back(r)
        r = R.finish_move(ctx, o, a, b, notify=False)
        if r.outcome == "acted":
            r.detail = f"Moved {b.service} to {a.start.strftime('%a %d %b %H:%M')} and emailed them."
            _set_executed(tools, ap.id, ap.action_hash)
        return r if r.outcome == "acted" else back(r)
    o = X.execute(Action(kind=a.kind, origin="owner", provenance=f"approval:{ap.id}", input_id=ctx.key_id, args=a,
                         part=ctx.part), tools, ctx=ctx, reason="owner-approved action")
    if o.status != "done":
        return back(ActResult(outcome="failed", detail="; ".join(o.reasons) or "not done"))
    _set_executed(tools, ap.id, ap.action_hash)
    return ActResult(outcome="acted", detail="Done.")


def _price_refused(o) -> bool:
    return o.status == "refused" and o.check is not None and not o.check.price_matches_list


def _slot_only_refused(o) -> bool:
    c = o.check
    return (o.status == "refused" and c is not None and not c.slot_free and c.right_customer and c.price_matches_list
            and c.ai_disclosure_present and c.no_secrets_or_forbidden_recipients)


def _edit(ap: Approval, aa: ApprovedAction, ctx: A.Ctx, text: str, back) -> ActResult:
    """Decision (a): the owner's text goes to the stored header sender in one step, after the same checks."""
    tools = ctx.tools
    subject, body = render_owner_reply_email(tools.config, text)
    args = SendReplyArgs(reply_type="answer", to=aa.reply_to, subject=subject, body=body, thread_id=aa.thread_id)
    new_hash = bind(args)[1]
    audit(tools, ctx.item, f"owner_edit_run:{ap.id}", "", f"old {_h12(ap.action_hash)} new {_h12(new_hash)}",
          "owner-written reply", ctx.flags)
    o = X.execute(Action(kind="send_reply", origin="owner", provenance=f"approval:{ap.id}:edit", input_id=ctx.key_id,
                         args=args), tools, ctx=ctx, reason="owner-written reply")
    if o.status != "done":
        exc = o.result.get("exc")
        if isinstance(exc, ActionBlocked):
            return back(ActResult(outcome="paused" if is_pause_like(exc.reason) else "failed", detail=blocked_text(exc.reason)))
        if o.reasons[:1] in (["paused"], ["rate_limited"]):
            return back(ActResult(outcome="paused" if o.reasons[0] == "paused" else "failed",
                                  detail=X._PAUSED if o.reasons[0] == "paused" else X._LIMIT))
        return back(ActResult(outcome="failed", detail=("blocked by self-check: " + "; ".join(o.reasons)) if o.check is not None
                              else ("; ".join(o.reasons) or "send failed twice")))
    _set_executed(tools, ap.id, new_hash)
    A._mark_handled(ctx)
    return ActResult(outcome="acted", detail="Your reply was sent.")


# ------------------------------------------------------------------------------------------ price change, legacy
def _rerender(cfg, aa: ApprovedAction):
    """The same action with live prices, or None when the service is gone / no longer renders."""
    a = aa.args
    if not isinstance(a, BookArgs):
        return None
    svc = cfg.find_service(a.service)
    if svc is None:
        return None
    subject, body, items = render_booking_email(cfg, svc, a.start, a.end, aa.client_name)
    return a.model_copy(update={"subject": subject, "body": body, "line_items": [(n, float(p)) for n, p in items]})


def _supersede(ap: Approval, aa: ApprovedAction, ctx: A.Ctx, diffs) -> ActResult:
    """Price changed since the owner saw the card: nothing is sent; the old approval closes, a fresh card is issued."""
    tools, cfg, a = ctx.tools, ctx.tools.config, aa.args
    new_args = None
    if isinstance(a, RescheduleArgs):
        b = tools.store.get_booking(a.booking_id)
        svc = cfg.find_service(b.service) if b is not None else None
        if svc is not None:
            subject, body, items = render_reschedule_email(cfg, svc, a.start, a.end, aa.client_name)
            new_args = a.model_copy(update={"subject": subject, "body": body, "line_items": [(n, float(p)) for n, p in items]})
    else:
        new_args = _rerender(cfg, aa)
    what = "; ".join(f"{n}: {cfg.currency} {old:,.0f} -> " + (f"{cfg.currency} {new:,.0f}" if new is not None else "removed")
                     for n, old, new in diffs)
    if new_args is None:  # service gone: close it, tell the owner, no successor
        if tools.store.decide_approval_if_pending(ap.id, "superseded", tools.clock.now()):
            audit(tools, ctx.item, f"approval_superseded:{ap.id}", "", what, "service no longer on the price list", ctx.flags)
            return ActResult(outcome="failed", detail=f"{what}. That service is no longer on your price list, so nothing was sent. "
                                                      + CLOSED)
        return ActResult(outcome="failed", detail=ALREADY)
    new_aa = aa.model_copy(update={"args": new_args})
    new = _add(tools, ctx.item, new_aa, ap.action_proposed, ap.reason, (ap.payload or {}).get("why") or ap.reason,
               {k: v for k, v in (ap.payload or {}).items() if k in ("booking_id",)}, supersedes=ap.id, flags=ctx.flags)
    if not tools.store.decide_approval_if_pending(ap.id, "superseded", tools.clock.now()):
        tools.store.decide_approval_if_pending(new.id, "superseded", tools.clock.now())
        return ActResult(outcome="failed", detail=ALREADY)
    audit(tools, ctx.item, f"approval_superseded:{ap.id}", "", f"replaced by {new.id}: {what}", "price changed before yes", ctx.flags)
    announce(ctx, new, card_text(tools, new, f"{OT.WARN} The price changed ({what}). I sent nothing. Please check the new approval {new.id}; "
                                                f"your old one ({ap.id}) is closed."), focus=True)
    return ActResult(outcome="asked_owner", approval_id=new.id, detail=f"price changed: {what}")


def _held(ap: Approval, aa: ApprovedAction, ctx: A.Ctx) -> ActResult:
    """A booking/reschedule queued with nothing executable (calendar was off, no free slot). Approve never runs it: if it can
    be prepared now, the owner gets a fresh bound card showing the exact slot and price; otherwise it stays pending."""
    tools, cfg, p = ctx.tools, ctx.tools.config, ap.payload or {}
    if aa.proposed == "confirm_booking" and (cfg.find_service(aa.service or "") is None
                                             or {"unknown_item", "invalid_date"} & set(aa.flags)):
        return ActResult(outcome="failed", detail="This request cannot be booked automatically.")
    bid = aa.booking_id or p.get("booking_id")  # payload fallback: rows bound before the fields existed
    if aa.proposed == "reschedule" and not bid:
        return ActResult(outcome="failed", detail="This request cannot be moved automatically.")
    st = aa.requested_start or _dt(p.get("requested_start"))
    ext = Extraction(service=aa.service, client_name=aa.client_name, requested_start=st)
    try:
        args = A.build_ask_args(ctx, aa.proposed, ext, st if aa.picked_slot else None,
                                {"booking_id": bid} if bid else None)
    except ActionBlocked as b:  # calendar off / not connected: nothing changed, the owner can switch it on and tap again
        return ActResult(outcome="failed", detail=blocked_text(b.reason) + " Switch it on, then approve again.")
    if args is None:
        return ActResult(outcome="failed", detail="No free slot is left for this request.")
    new = _add(tools, ctx.item, aa.model_copy(update={"args": args}), ap.action_proposed, ap.reason,
               p.get("why") or ap.reason, {"booking_id": bid} if bid else None, supersedes=ap.id, flags=ctx.flags)
    if not tools.store.decide_approval_if_pending(ap.id, "superseded", tools.clock.now()):
        tools.store.decide_approval_if_pending(new.id, "superseded", tools.clock.now())
        return ActResult(outcome="failed", detail=ALREADY)
    audit(tools, ctx.item, f"approval_superseded:{ap.id}", "", f"replaced by {new.id}", "prepared after a hold", ctx.flags)
    announce(ctx, new, card_text(tools, new, f"I could not prepare approval {ap.id} before, but I can now. I sent nothing. "
                                             f"Please check approval {new.id} and answer {new.id}."), focus=True)
    return ActResult(outcome="asked_owner", approval_id=new.id, detail=f"prepared as {new.id}")


def _rebind(ap: Approval, tools: Toolbox) -> ActResult:
    """exec-p3 section 3: a pre-P3 approval has only loose payload. The first tap runs NOTHING: it issues a bound copy
    (same builder as the queue path, live prices) and closes the old one."""
    p = ap.payload or {}
    sender = (p.get("sender") or "").strip()
    item = InboundItem(id=p.get("message_id") or ap.input_id, source="email", sender=sender, subject=p.get("subject", ""),
                       thread_id=p.get("thread_id"), received_at=tools.clock.now())
    ctx = A.Ctx(item, tools, flags=list(p.get("flags", [])), origin="owner", input_id=f"approval:{ap.id}")
    if not sender:
        if tools.store.decide_approval_if_pending(ap.id, "superseded", tools.clock.now()):
            audit(tools, item, f"approval_rebound:{ap.id}", "", "cannot be re-bound: no stored sender", "closed", ctx.flags)
            return ActResult(outcome="failed", detail=f"Approval {ap.id} was created before my safety upgrade and I cannot "
                                                      "rebuild it. Please handle it by hand. " + CLOSED)
        return ActResult(outcome="failed", detail=ALREADY)
    try:
        ctx.client_id = tools.store.upsert_client(Client(email=sender))
    except Exception:
        pass
    ext = Extraction(service=p.get("service"), client_name=p.get("client_name"), requested_start=_dt(p.get("requested_start")),
                     requested_end=_dt(p.get("requested_end")))
    picked = ext.requested_start if p.get("picked_slot") else None
    try:
        args = A.build_ask_args(ctx, p.get("proposed") or "", ext, picked,
                                {"booking_id": p.get("booking_id")} if p.get("booking_id") else None)
    except Exception:  # calendar off ...: re-bound with nothing executable, the held path prepares it later
        args = None
    aa = ApprovedAction(proposed=p.get("proposed") or "", type=p.get("type") or "unclear", args=args, reply_to=sender,
                        thread_id=p.get("thread_id"), message_id=p.get("message_id") or ap.input_id,
                        subject=p.get("subject", "")[:200], client_name=p.get("client_name"), service=p.get("service"),
                        flags=list(p.get("flags", [])), picked_slot=bool(p.get("picked_slot")),
                        holding_sent=bool(p.get("holding_sent")), requested_start=ext.requested_start,
                        requested_end=ext.requested_end, booking_id=p.get("booking_id"))
    new = _add(tools, item, aa, ap.action_proposed, ap.reason, ap.reason,
               {k: p[k] for k in ("booking_id",) if k in p}, start=ext.requested_start, end=ext.requested_end,
               supersedes=ap.id, flags=ctx.flags)
    if not tools.store.decide_approval_if_pending(ap.id, "superseded", tools.clock.now()):
        tools.store.decide_approval_if_pending(new.id, "superseded", tools.clock.now())
        return ActResult(outcome="failed", detail=ALREADY)
    audit(tools, item, f"approval_rebound:{ap.id}", "", f"replaced by {new.id}", "pre-upgrade approval re-bound", ctx.flags)
    announce(ctx, new, card_text(tools, new, f"I upgraded my safety checks, so approval {ap.id} was refreshed as {new.id}. "
                                             f"Please check it and answer {new.id}."), focus=True)
    return ActResult(outcome="asked_owner", approval_id=new.id, detail=f"refreshed as {new.id}")


# ------------------------------------------------------------------------------------------ re-offer, reject
def _reoffer(ctx: A.Ctx, ap: Approval, aa: ApprovedAction, svc, ext: Extraction, sender: str,
             booking_id: int | None = None) -> ActResult:
    """The slot was taken since the owner saw the card (decision b): nothing is booked, the customer gets new times."""
    tools = ctx.tools
    now = tools.clock.now()
    ctx.verdict = X.question_verdict("slot taken after the owner's yes")
    q, offer = render_offer_question(tools.config, tools.calendar, svc, local(tools.config, ext.requested_start), now)
    body = render_clarify_email(tools.config, ext.client_name, q)
    r = A.act_clarify(ctx, "Re: " + (aa.subject[:100] or "your message"), body)
    if r.outcome == "clarified":
        r.detail = ("That time was taken, so I offered them new times." if offer
                    else "That time was taken and no free times were found, so I asked them for another time.")
        tid = aa.thread_id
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
    """Record the rejection once (CAS), then (picked slots only) send one fixed polite email. Never raises."""
    try:
        try:
            if not tools.store.decide_approval_if_pending(ap.id, "rejected", tools.clock.now()):
                return ActResult(outcome="failed", detail=ALREADY)
        except Exception:
            return ActResult(outcome="failed", detail="not recorded")
        p, cfg = ap.payload or {}, tools.config
        sender, st, name, picked = p.get("sender") or "", _dt(p.get("requested_start")), p.get("client_name"), p.get("picked_slot")
        tid, subj, mid, flags = p.get("thread_id"), p.get("subject", ""), p.get("message_id"), list(p.get("flags", []))
        if ap.action_hash:  # a bound row: what runs comes from action_json, not from payload
            try:
                aa = load_bound(ap)
                sender, name, picked = aa.reply_to, aa.client_name, aa.picked_slot
                st = getattr(aa.args, "start", None) or st
                tid, subj, mid, flags = aa.thread_id, aa.subject, aa.message_id, list(aa.flags)
            except Exception:
                picked = False
        if is_stale(ap, tools):  # recorded as rejected, but the customer gets nothing from the new account
            _stale_audit(ap, tools, "owner_rejected")
            return ActResult(outcome="failed", detail=STALE_TEXT)
        item = InboundItem(id=mid or ap.input_id, source="email", sender=sender,
                           subject=subj, thread_id=tid, received_at=tools.clock.now())
        ctx = A.Ctx(item, tools, flags=flags, origin="owner", input_id=f"approval:{ap.id}")
        if not picked:
            audit(tools, item, f"owner_rejected:{ap.id}", "", "nothing sent", "owner decision", ctx.flags)
            return ActResult(outcome="acted", detail="rejected")
        audit(tools, item, f"owner_rejected:{ap.id}", "", "picked slot declined", "owner decision", ctx.flags)
        if not sender or st is None:
            return ActResult(outcome="failed", detail="no stored sender or time")
        s = local(cfg, st)
        subject, body = render_slot_declined_email(cfg, name, f"{s.strftime('%a %d %b')} at {s.strftime('%H:%M')}")
        ctx.verdict = X.question_verdict("owner declined the picked slot")
        try:
            A._send(ctx, subject, body, "picked slot declined", reply_type="clarify")
        except ActionBlocked as b:
            return ActResult(outcome="paused" if is_pause_like(b.reason) else "failed", detail=blocked_text(b.reason))
        except Exception:
            return ActResult(outcome="failed", detail="send failed twice")
        A._mark_handled(ctx)
        return ActResult(outcome="acted", detail="declined email sent")
    except Exception as e:
        return ActResult(outcome="failed", detail=f"error: {type(e).__name__}")
