"""The one gate every external side effect goes through (exec-p1). execute(Action, tools) -> ActionOutcome.

Order: origin -> autonomy -> self-check (compute_self_check, tone is the only LLM call) -> send gate -> handler.
Handler bodies are the pre-P1 tool-calling code (retry once, rollback, never half-send, same audit rows).
Callers that still think in exceptions use unwrap(outcome), which re-raises the original exception.
Pause, rate limit and disclosure are enforced by gates.check_send (here for pure sends) and again by the
tools/pause_guard layer under every tool call."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from backoffice.contracts.actions import (POLICY, Action, ActionOutcome, BookArgs, CancelArgs, ConfigChangeArgs,
                                          DocsAppendArgs, EmailCustomersBatchArgs, MailboxArgs, OwnerNotifyArgs,
                                          RescheduleArgs, SendReplyArgs, SetPauseArgs, SheetsRowArgs)
from backoffice.contracts.config import ConfigVersion, SETUP_FIELDS, BusinessConfig
from backoffice.contracts.db import Booking
from backoffice.contracts.gates import check_send
from backoffice.contracts.llm_steps import ActResult, SelfCheckResult
from backoffice.contracts.pipeline import InboundItem, OutboundAction, Toolbox
from backoffice.contracts.tools import ActionBlocked, CalendarEvent

from . import owner_buttons as OB, owner_text as OT
from .audit import audit
from .blocked import blocked_text, calendar_hold, is_pause_like
from .scheduling import clean_name
from .selfcheck import self_check

_FIELD = {"recipient": "right_customer", "price": "price_matches_list", "disclosure": "ai_disclosure_present",
          "slot_free": "slot_free", "tone": "tone_polite", "secrets": "no_secrets_or_forbidden_recipients"}
_TEXT = {"tone": "tone not polite"}


@dataclass
class Ctx:
    """Per-input bundle: audit rows, outbound list, owner alert. Moved here from act.py (re-exported there)."""
    item: InboundItem
    tools: Toolbox
    flags: list[str] = field(default_factory=list)
    client_id: int = 0
    outbound: list[OutboundAction] = field(default_factory=list)
    owner_alert: str | None = None
    holding_note: str = ""  # code: "" | "already" | "failed: <reason>"
    holding_sent: bool = False
    owner_res: Any = None  # SendResult of the last owner message (its sid maps swipe-replies to tasks)
    origin: str = "email"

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
        o = execute(Action(kind="owner_notify", origin=self.origin, input_id=self.item.id,
                           args=OwnerNotifyArgs(purpose="alert", text=text, buttons=buttons)),
                    self.tools, ctx=self, reason="owner alert")
        self.owner_res = o.result.get("send")  # failures are already audited; nothing more we can do

    def soft(self, name, fn, args, reason) -> None:
        try:
            self.call(name, fn, args, reason)
        except Exception:
            pass  # audited by call(); the customer email already left, so do not roll back


# ------------------------------------------------------------------------------------------ helpers
def unwrap(o: ActionOutcome) -> ActionOutcome:
    """Legacy bridge: anything but done re-raises the original exception (ActionBlocked keeps its reason)."""
    if o.status == "done":
        return o
    exc = o.result.get("exc")
    if isinstance(exc, BaseException):
        raise exc
    if o.status in ("refused", "queued"):
        raise ActionBlocked(o.reasons[0] if o.reasons else "blocked")
    raise RuntimeError("; ".join(o.reasons) or "failed")


def check_reasons(chk: SelfCheckResult) -> list[str]:
    """Every failed self-check item: all of chk.issues, plus tone (which has no issue text)."""
    return list(chk.issues) + ([] if chk.tone_polite else ["tone not polite"])


def run_self_check(item: InboundItem, tools: Toolbox, *, to: str, body: str, line_items=(), slot=None,
                   raise_on_error: bool = False, flags=(), ok_reason: str = "all checks passed",
                   audit_row: bool = True, audit_item: InboundItem | None = None) -> SelfCheckResult:
    """The one self-check helper: code checks + one tone LLM call, plus the `self_check:pass|fail` audit row."""
    chk = self_check(item, tools, to=to, body=body, line_items=line_items, slot=slot, raise_on_error=raise_on_error)
    if audit_row:
        audit(tools, audit_item or item, "self_check:" + ("pass" if chk.passed else "fail"), "",
              chk.model_dump_json(), "; ".join(chk.issues) or ok_reason, flags)
    return chk


def notify_owner(tools: Toolbox, text: str, buttons=None, *, item: InboundItem | None = None, ctx: Ctx | None = None,
                 origin: str = "owner", purpose: str = "reply", reason: str = "owner alert",
                 swallow: bool = False) -> Any:
    """Send to the owner through execute(owner_notify). Returns the SendResult; raises unless swallow."""
    o = execute(Action(kind="owner_notify", origin=origin, input_id=item.id if item else "",
                       args=OwnerNotifyArgs(purpose=purpose, text=text, buttons=buttons)),
                tools, ctx=ctx, item=item, reason=reason)
    if not swallow:
        unwrap(o)
    return o.result.get("send")


def pause(tools: Toolbox, paused: bool, origin: str = "owner", item: InboundItem | None = None) -> ActionOutcome:
    return execute(Action(kind="set_pause", origin=origin, input_id=item.id if item else "",
                          args=SetPauseArgs(paused=paused)), tools, item=item)


_DOCS = {"notes": ("NOTES_DOC_ID", "notes_doc_id", "Back-Office Notes"),
         "research": ("RESEARCH_DOC_ID", "research_doc_id", "Back-Office Research")}


def docs_id(tools: Toolbox, which: str, create: bool = True) -> str | None:
    """env id, else kv id, else create once (owner told once). Never logged."""
    env, key, title = _DOCS[which]
    if os.environ.get(env):
        return os.environ[env]
    did = tools.store.kv_get(key)
    if did or not create:
        return did
    did = tools.docs.create_doc(title)
    tools.store.kv_set(key, did)
    notify_owner(tools, OT.docs_created(title, env, did), swallow=True)
    return did


# ------------------------------------------------------------------------------------------ handlers
@dataclass
class _H:
    action: Action
    tools: Toolbox
    ctx: Ctx
    raw: bool  # no caller ctx: bare tool call, the caller audits (matches pre-P1 callers without Ctx)
    extra: dict
    reason: str
    check: SelfCheckResult | None

    @property
    def args(self):
        return self.action.args

    def run(self, name, fn, args, reason=None, *, retry=True, soft=False):
        reason = reason or self.reason
        if self.raw:
            try:
                return fn()
            except Exception:
                if soft:
                    return None
                raise
        if soft:
            return self.ctx.soft(name, fn, args, reason)
        return (self.ctx.retry if retry else self.ctx.call)(name, fn, args, reason)


def _done(**result) -> ActionOutcome:
    return ActionOutcome(status="done", result=result)


def _act(a: ActResult, status: str = "failed", reasons: list[str] | None = None, **result) -> ActionOutcome:
    return ActionOutcome(status=status, reasons=reasons or [a.detail or a.outcome], result={"act": a, **result})


def _send_mail(ctx: Ctx, to: str, subject: str, body: str, reason: str, thread_id: str | None) -> Any:
    args = {"to": to, "subject": subject, "body": body, "thread_id": thread_id}
    return ctx.retry("gmail.send", lambda: ctx.tools.gmail.send(**args), args, reason)


def _h_send_reply(h: _H) -> ActionOutcome:
    a = h.args
    res = _send_mail(h.ctx, a.to, a.subject, a.body, h.reason or "send reply", a.thread_id)
    return _done(message_id=res)


def _h_batch(h: _H) -> ActionOutcome:
    a, res = h.args, None
    for to in a.recipients:
        res = _send_mail(h.ctx, to, a.subject, a.body, h.reason or "owner-approved customer email", None)
    return _done(message_id=res)


def _h_mailbox(h: _H) -> ActionOutcome:
    a, t = h.args, h.tools
    paused = False  # label/mark_read stay soft for callers, but a pause block is reported as refused
    for name, fn, args, why in (
            (a.label and "gmail.add_label", lambda: t.gmail.add_label(a.message_id, a.label),
             {"id": a.message_id, "label": a.label}, f"label {a.label}"),
            (a.mark_read and "gmail.mark_read", lambda: t.gmail.mark_read(a.message_id), {"id": a.message_id},
             "mark handled")):
        if not name:
            continue
        try:
            h.run(name, fn, args, why, retry=False)
        except ActionBlocked as b:
            paused = paused or b.reason == "paused"
        except Exception:
            pass  # audited by ctx.call; the customer email already left
    return ActionOutcome(status="refused", reasons=["paused"]) if paused else _done()


def _h_sheets(h: _H) -> ActionOutcome:
    a, t = h.args, h.tools
    if a.op == "append":
        ref = h.run("sheets.append_row", lambda: t.sheets.append_row(a.tab, list(a.row)),
                    {"tab": a.tab, "row": list(a.row)})
        return _done(ref=ref)
    ref = str(a.row_ref)  # SheetsClient takes str refs; the contract also allows int
    h.run("sheets.update_cell", lambda: t.sheets.update_cell(a.tab, ref, a.column, a.value),
          {"tab": a.tab, "column": a.column})
    return _done()


def _h_owner_notify(h: _H) -> ActionOutcome:
    a, t = h.args, h.tools
    fn = lambda: OB.send(t.owner, a.text, a.buttons)  # noqa: E731
    if h.raw or a.purpose == "reply":
        return _done(send=fn())
    if a.purpose == "report":
        return _done(send=h.ctx.retry("owner.send", fn, {"text": a.text}, h.reason))
    return _done(send=h.ctx.call("owner.send", fn, {"text": a.text}, h.reason))


def _h_set_pause(h: _H) -> ActionOutcome:
    h.tools.store.set_paused(h.args.paused)
    return _done(paused=h.args.paused)


def _h_docs(h: _H) -> ActionOutcome:
    a, t = h.args, h.tools
    t.docs.append(docs_id(t, a.doc), a.heading, a.text)
    return _done()


def _find_booking(h: _H, bid: int) -> Booking | None:
    return h.extra.get("booking") or next((x for x in h.tools.store.list_bookings() if x.id == bid), None)


def _upd(ctx: Ctx, b: Booking) -> None:
    """store.update_booking with an audit row (rule 10); re-raises so callers keep their alerts."""
    try:
        ctx.tools.store.update_booking(b)
    except Exception as e:
        audit(ctx.tools, ctx.item, "tool_error", "store.update_booking", type(e).__name__,
              f"booking {b.id} {b.status}", ctx.flags)
        raise
    audit(ctx.tools, ctx.item, "tool_call", "store.update_booking", f"booking {b.id} {b.status}", "update booking",
          ctx.flags)


_PAUSED = "paused; mail left unread for retry after Resume"


def _rollback_event(ctx: Ctx, eid: Any) -> bool:
    try:
        ctx.call("calendar.cancel_event", lambda: ctx.tools.calendar.cancel_event(eid), {"event_id": str(eid)},
                 "rollback: no half-send")
        return True
    except Exception:
        return False


def _h_book(h: _H) -> ActionOutcome:
    a, ctx, t, it = h.args, h.ctx, h.tools, h.ctx.item
    ev = CalendarEvent(title=f"{a.service} - {clean_name(a.client_name)}", start=a.start, end=a.end)
    try:
        eid = ctx.retry("calendar.create_event", lambda: t.calendar.create_event(ev),
                        {"event": ev.model_dump(mode="json")}, "book the slot")
    except ActionBlocked as b:
        if calendar_hold(b.reason):  # calendar switched off / not connected: the caller turns this into an owner ask
            raise
        if is_pause_like(b.reason):
            return _act(ActResult(outcome="paused", detail="paused; mail left unread for retry after Resume"),
                        "refused", ["paused"])
        ctx.alert(f"Booking for {ctx.who} failed: {blocked_text(b.reason)}", "Booking failed")
        return _act(ActResult(outcome="failed", detail=blocked_text(b.reason)), "refused", [b.reason])
    except Exception as e:
        ctx.alert(f"Booking for {ctx.who} failed: calendar error ({type(e).__name__}). Nothing was sent.", "Booking failed")
        return _act(ActResult(outcome="failed", detail="calendar error"), "failed", ["calendar error"])
    try:
        _send_mail(ctx, it.sender, a.subject, a.body, "confirmation email", it.thread_id)  # recipient = header sender
    except Exception as e:
        paused = isinstance(e, ActionBlocked) and is_pause_like(e.reason)
        rolled = _rollback_event(ctx, eid) or _rollback_event(ctx, eid)  # one retry
        if paused and rolled:
            return _act(ActResult(outcome="paused", detail="paused before send; event rolled back"), "refused", ["paused"])
        if paused:  # "failed" so poll_once does not reprocess and double-book on Resume
            ctx.alert(f"Paused mid-booking for {ctx.who}: calendar event {eid} could not be cancelled. Please remove it.", "Booking failed")
            return _act(ActResult(outcome="failed", detail="paused; rollback failed"), "failed", ["paused", "rollback failed"])
        why = blocked_text(e.reason) if isinstance(e, ActionBlocked) else "send failed twice"
        ctx.alert(f"Confirmation to {ctx.who} could not be sent ({why}). "
                  + ("The calendar event was cancelled." if rolled else f"WARNING: calendar event {eid} is still on the calendar."), "Email not sent")
        return _act(ActResult(outcome="failed", detail=why), "failed", [why])
    return _done(event_id=eid)


def _send_or_act(ctx: Ctx, subject: str, body: str, what: str) -> ActResult | None:
    """None = sent. Otherwise the final ActResult (customer mail not sent, owner told)."""
    try:
        _send_mail(ctx, ctx.item.sender, subject, body, what, ctx.item.thread_id)
        return None
    except ActionBlocked as b:
        if is_pause_like(b.reason):
            return ActResult(outcome="paused", detail="paused")
        ctx.alert(f"{what} to {ctx.who} blocked: {blocked_text(b.reason)}", "Email not sent")
        return ActResult(outcome="failed", detail=blocked_text(b.reason))
    except Exception:
        ctx.alert(f"{what} to {ctx.who} could not be sent after one retry.", "Email not sent")
        return ActResult(outcome="failed", detail="send failed twice")


def _h_cancel(h: _H) -> ActionOutcome:
    from . import act as A  # lazy: act imports this module
    a, ctx, t, cfg = h.args, h.ctx, h.tools, h.tools.config
    b = _find_booking(h, a.booking_id)
    if b is None or not b.calendar_event_id:
        return _act(ActResult(outcome="failed", detail="booking has no calendar event id"), "refused", ["no booking"])
    try:
        ctx.retry("calendar.cancel_event", lambda: t.calendar.cancel_event(b.calendar_event_id),
                  {"event_id": b.calendar_event_id}, "cancel the booking the sender asked to cancel")
    except ActionBlocked as e:
        if calendar_hold(e.reason):
            raise  # calendar switched off: pipeline turns this into an owner ask, approvals into a retry notice
        if is_pause_like(e.reason):
            return _act(ActResult(outcome="paused", detail=_PAUSED), "refused", ["paused"])
        ctx.alert(f"Cancel for {ctx.who} failed: {blocked_text(e.reason)}", "Cancel failed")
        return _act(ActResult(outcome="failed", detail=blocked_text(e.reason)), "refused", [e.reason])
    except Exception as e:
        ctx.alert(f"Cancel for {ctx.who} failed: calendar error ({type(e).__name__}). Nothing was sent.", "Cancel failed")
        return _act(ActResult(outcome="failed", detail="calendar error"), "failed", ["calendar error"])
    try:
        b.status = "cancelled"
        _upd(ctx, b)
    except Exception:
        ctx.alert(f"The booking of {ctx.who} was removed from the calendar but my records could not be updated.")
    else:
        A.sync_client_row(ctx, b.client_id)
    if (r := _send_or_act(ctx, a.subject, a.body, "Cancellation confirmation")) is not None:
        if r.outcome == "paused":  # other failures were already alerted in _send_or_act
            ctx.alert(f"The booking of {ctx.who} ({b.service}) was cancelled, but the confirmation email was held by Pause. "
                      "Please tell them after Resume.", "Cancel not confirmed")
        return _act(ActResult(outcome="failed", detail=f"cancelled; {r.detail}"), "failed", [r.detail])  # no rollback: their own request
    return _done(booking=b)


def _h_reschedule(h: _H) -> ActionOutcome:
    """Move the calendar event, update the row, confirm by email. Send fails -> move back once, else tell the owner."""
    a, ctx, t = h.args, h.ctx, h.tools
    b = _find_booking(h, a.booking_id)
    if b is None:
        return _act(ActResult(outcome="failed", detail="booking not found"), "refused", ["no booking"])
    old = (b.start, b.end, b.status, b.reminder_sent)
    try:
        ctx.retry("calendar.move_event", lambda: t.calendar.move_event(b.calendar_event_id, a.start, a.end),
                  {"event_id": b.calendar_event_id, "start": a.start.isoformat()}, "move the booking")
    except ActionBlocked as e:
        if calendar_hold(e.reason):
            raise  # calendar switched off: nothing was changed, the caller decides
        if is_pause_like(e.reason):
            return _act(ActResult(outcome="paused", detail=_PAUSED), "refused", ["paused"])
        ctx.alert(f"Reschedule for {ctx.who} failed: {blocked_text(e.reason)}", "Reschedule failed")
        return _act(ActResult(outcome="failed", detail=blocked_text(e.reason)), "refused", [e.reason])
    except Exception as e:
        ctx.alert(f"Reschedule for {ctx.who} failed: calendar error ({type(e).__name__}). Nothing was sent.", "Reschedule failed")
        return _act(ActResult(outcome="failed", detail="calendar error"), "failed", ["calendar error"])

    def store_row(start, end, status, reminder) -> None:
        b.start, b.end, b.status, b.reminder_sent = start, end, status, reminder
        _upd(ctx, b)

    stored = True
    try:
        store_row(a.start, a.end, "moved", False)  # reminder fires again for the new time
    except Exception:
        stored = False
        ctx.alert(f"The booking of {ctx.who} was moved on the calendar but my records could not be updated.")
    if (r := _send_or_act(ctx, a.subject, a.body, "Reschedule confirmation")) is not None:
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
            return _act(ActResult(outcome="paused", detail="paused before send; event moved back"), "refused", ["paused"])
        if not rolled:
            ctx.alert(f"Confirmation to {ctx.who} was not sent and the event for {b.service} could not be moved back. "
                      "Please check the calendar.", "Reschedule failed")
        return _act(ActResult(outcome="failed", detail=r.detail if rolled else "send failed; rollback failed"),
                    "failed", [r.detail])
    return _done(stored=stored, old=old)


def _h_config(h: _H) -> ActionOutcome:
    """Apply an owner-approved draft or undo the last version: save_config -> ConfigVersion -> decide_approval,
    all or nothing (a failure restores the old config). The caller (onboarding.apply) owns the owner wording."""
    a, t = h.args, h.tools
    from backoffice.onboarding import apply as ap  # lazy: onboarding imports core; ap.draft_from/apply_draft are the seams
    cfg: BusinessConfig = h.extra["cfg"]  # current_config(tools), computed by onboarding.apply
    now = t.clock.now()
    try:
        if a.op == "apply":
            approval = h.extra["approval"]
            if approval.id != a.draft_id or approval.decision != "pending":  # rule 14: only the named, still-pending draft
                return ActionOutcome(status="refused", reasons=["draft mismatch or not pending"])
            draft = ap.draft_from(approval)
            draft.status = "approved"
            new = ap.apply_draft(cfg, draft)
            t.store.save_config(new)
            vid = t.store.add_config_version(ConfigVersion(
                created_at=now, before=cfg.model_dump(mode="json"), after=new.model_dump(mode="json"),
                approval_id=approval.id, source=f"draft:{approval.id}"))
            t.store.decide_approval(approval.id, "approved", now)
            return _done(config=new, version_id=vid, draft=draft)
        last = h.extra["last"]
        data = cfg.model_dump(mode="json")  # protected fields stay as they are now (rule 14)
        data.update({f: last.before[f] for f in SETUP_FIELDS if f in last.before})
        restored = BusinessConfig.model_validate(data)
        t.store.save_config(restored)
        vid = t.store.add_config_version(ConfigVersion(
            created_at=now, before=cfg.model_dump(mode="json"), after=restored.model_dump(mode="json"),
            source=f"undo:{last.id if last.id is not None else 0}"))
        return _done(config=restored, version_id=vid)
    except Exception as e:  # never a partial apply
        try:
            t.store.save_config(cfg)
        except Exception:
            pass
        return ActionOutcome(status="failed", reasons=[type(e).__name__], result={"exc": e})


_HANDLERS: dict[str, Callable[[_H], ActionOutcome]] = {
    "book": _h_book, "reschedule": _h_reschedule, "cancel": _h_cancel, "send_reply": _h_send_reply,
    "mailbox": _h_mailbox, "sheets_row": _h_sheets, "owner_notify": _h_owner_notify, "set_pause": _h_set_pause,
    "email_customers_batch": _h_batch, "docs_append": _h_docs, "config_change": _h_config,
}


# ------------------------------------------------------------------------------------------ execute
def _check_args(action: Action, item: InboundItem) -> dict | None:
    a = action.args
    if isinstance(a, (BookArgs, RescheduleArgs)):
        return dict(to=item.sender, body=a.body, line_items=getattr(a, "line_items", ()), slot=(a.start, a.end))
    if isinstance(a, CancelArgs):
        return dict(to=item.sender, body=a.body)
    if isinstance(a, SendReplyArgs):
        return dict(to=a.to, body=a.body, line_items=a.line_items, slot=a.slot, raise_on_error=a.raise_on_error)
    if isinstance(a, EmailCustomersBatchArgs):
        return dict(to=a.recipients[0] if a.recipients else "", body=a.body, line_items=a.line_items)
    return None


def _body_of(action: Action) -> str | None:
    return getattr(action.args, "body", None)


def execute(action: Action, tools: Toolbox, *, ctx: Ctx | None = None, item: InboundItem | None = None,
            check: SelfCheckResult | None = None, autonomy_decided: bool = False, reason: str = "",
            extra: dict | None = None) -> ActionOutcome:
    """Run one Action. Never raises. `check` = a self-check the caller already ran (the tone LLM runs once).
    `autonomy_decided` = the caller's own gate (decide/gate or an owner approval) already settled acts_alone."""
    pol, kind, cfg = POLICY[action.kind], action.kind, tools.config
    it = ctx.item if ctx is not None else item or InboundItem(
        id=action.input_id or f"{action.origin}:{kind}", source="tool_output", subject=kind,
        received_at=tools.clock.now())
    hx = _H(action, tools, ctx or Ctx(it, tools, origin=action.origin), ctx is None, extra or {}, reason, check)

    def finish(o: ActionOutcome) -> ActionOutcome:
        if kind != "owner_notify":  # owner messages are audited by their own callers (Ctx.call / owner log rows)
            args = action.args.model_dump_json(exclude={"body", "text", "row"} if kind != "sheets_row" else set())
            audit(tools, it, f"execute:{kind}:{o.status}", "execute", f"origin={action.origin} {args}",
                  "; ".join(o.reasons) or "ok", ctx.flags if ctx else ())
        return o

    if action.origin not in pol.origins:
        return finish(ActionOutcome(status="refused", reasons=[f"origin {action.origin} not allowed for {kind}"]))
    key = pol.autonomy
    if kind == "send_reply":
        key = pol.autonomy_by_reply_type.get(action.args.reply_type)
    if key and not autonomy_decided and (key in cfg.autonomy.never or key not in cfg.autonomy.acts_alone):
        return finish(ActionOutcome(status="queued", reasons=[f"{key} is not in acts_alone"]))
    try:
        if pol.checks:
            if check is None:
                check = run_self_check(it, tools, flags=hx.ctx.flags, **_check_args(action, it))
            wanted = pol.checks + (("slot_free",) if kind == "send_reply" and action.args.slot else ())
            failed = [c for c in wanted if not getattr(check, _FIELD[c])]
            if failed:
                why = [i for i in check.issues] + [_TEXT[c] for c in failed if c in _TEXT]
                return finish(ActionOutcome(status="refused", reasons=why or [f"{c} check failed" for c in failed],
                                            check=check))
        if kind in ("send_reply", "email_customers_batch"):  # pure sends: pause / rate limit / disclosure, named here
            try:
                check_send(tools.store, cfg, tools.clock, _body_of(action))
            except ActionBlocked as b:
                audit(tools, it, "tool_blocked", "gmail.send", f"{type(b).__name__}: {b}",
                      f"{reason or kind} (blocked: {b.reason})", hx.ctx.flags)
                return finish(ActionOutcome(status="refused", reasons=[b.reason], check=check, result={"exc": b}))
        o = _HANDLERS[kind](hx)
        if check is not None and o.check is None:
            o = o.model_copy(update={"check": check})
        return finish(o)
    except ActionBlocked as b:  # a tool guard: pause, rate limit, no disclosure, service off
        return finish(ActionOutcome(status="refused", reasons=[b.reason], check=check, result={"exc": b}))
    except Exception as e:
        return finish(ActionOutcome(status="failed", reasons=[type(e).__name__], check=check, result={"exc": e}))
