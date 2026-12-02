"""The one gate every external side effect goes through (exec-p1). execute(Action, tools) -> ActionOutcome.

Order: origin -> autonomy -> self-check (compute_self_check, tone is the only LLM call) -> send gate -> handler.
Handler bodies are the pre-P1 tool-calling code (retry once, rollback, never half-send, same audit rows).
Callers that still think in exceptions use unwrap(outcome), which re-raises the original exception.
Pause, rate limit and disclosure are enforced by gates.check_send (here for pure sends) and again by the
tools/pause_guard layer under every tool call."""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import parseaddr
from typing import Any, Callable

from pydantic import BaseModel

from backoffice.contracts.actions import (POLICY, Action, ActionOutcome, BookArgs, CancelArgs, ConfigChangeArgs,
                                          DocsAppendArgs, EmailCustomersBatchArgs, MailboxArgs, OwnerNotifyArgs,
                                          RescheduleArgs, SendReplyArgs, SetPauseArgs, SheetsRowArgs)
from backoffice.contracts.config import ConfigDraft, ConfigVersion, SETUP_FIELDS, BusinessConfig
from backoffice.contracts.db import Booking, OutboxEntry, OutboxStep
from backoffice.contracts.gates import check_send
from backoffice.contracts.llm_steps import ActResult, SelfCheckResult
from backoffice.contracts.pipeline import InboundItem, OutboundAction, Toolbox
from backoffice.contracts.tools import ActionBlocked, CalendarEvent, SendResult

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
    input_id: str = ""  # outbox key material when it differs from the item id (approval runs: "approval:<id>")

    @property
    def key_id(self) -> str:
        return self.input_id or self.item.id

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
        o = execute(Action(kind="owner_notify", origin=self.origin, input_id=self.key_id,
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


# ------------------------------------------------------------------------------------------ outbox helpers
_RUNNER = uuid.uuid4().hex  # this process; a `running` row with another runner is an interrupted run (exec-p2)
_PAUSED = "paused; mail left unread for retry after Resume"
_LIMIT = "hourly email limit reached; mail left unread, retried on a later poll"
OUTBOX_LEASE = timedelta(minutes=10)  # a `running` row untouched this long belongs to a dead process
_SENDS = ("send_confirmation", "send_reply", "send")


class _Stuck(BaseException):
    """An external step was left `running`: it may or may not have happened, so it is never repeated.
    BaseException so no handler's `except Exception` can swallow it."""

    def __init__(self, step: str):
        self.step = step


def _sha(x: Any) -> str:
    return hashlib.sha256(json.dumps(x, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _js(v: Any) -> Any:
    return v.model_dump(mode="json") if isinstance(v, BaseModel) else v


def _key(action: Action) -> str:
    """sha256 over (origin, input_id, kind, identity). Identity = the fields that NAME the target, not all args, so LLM
    drift (slot, wording) between a crash and the retry still hits the same row. Scheduler ids carry the identity."""
    a, k = action.args, action.kind
    ident: list = []
    if k in ("reschedule", "cancel"):
        ident = [a.booking_id]
    elif k == "send_reply":
        ident = [a.reply_type, a.to.strip().lower()]
    elif k == "email_customers_batch":
        ident = [a.recipients[0].strip().lower()] if a.recipients else []
    elif k == "sheets_row":
        ident = [a.tab, _sha(a.row[1:2] if a.tab == "clients" and a.op == "append" else a.row)]  # Clients: key on email, the row holds a timestamp
    elif k == "owner_notify":
        ident = [a.purpose, _sha(a.text)]
    elif k == "docs_append":
        ident = [a.doc, a.heading]
    elif k == "config_change":
        ident = [a.op, a.draft_id, a.version_id]
    if action.origin == "scheduler" and not (k == "owner_notify" and a.purpose != "report"):
        ident = []
    return _sha([action.origin, action.input_id, k, ident])


def _dump(o: ActionOutcome) -> dict:
    """Stored result: the outcome as JSON, never the live exception."""
    return o.model_copy(update={"result": {k: v for k, v in o.result.items() if k != "exc"}}).model_dump(mode="json")


def _rebuild(tools: Toolbox, d: dict) -> ActionOutcome:
    """Stored dump -> ActionOutcome with the objects callers read (act, send, config, draft, booking, old)."""
    o = ActionOutcome.model_validate(d)
    r = dict(o.result)
    for k, cls in (("act", ActResult), ("send", SendResult), ("config", BusinessConfig), ("draft", ConfigDraft)):
        if isinstance(r.get(k), dict):
            r[k] = cls.model_validate(r[k])
    if isinstance(r.get("booking"), dict):
        r["booking"] = tools.store.get_booking(r["booking"].get("id"))
    if isinstance(r.get("old"), list) and len(r["old"]) == 4:
        r["old"] = (datetime.fromisoformat(r["old"][0]), datetime.fromisoformat(r["old"][1]), r["old"][2], r["old"][3])
    return o.model_copy(update={"result": r})


def _msg_key(message_id: str) -> str:
    return _sha(["owner", message_id, "message"])


def claim_message(tools: Toolbox, message_id: str) -> bool:
    """Owner-chat dedupe: True = this process owns the message and must call finish_message. A done or live-running
    claim (a Twilio/Telegram/web retry) returns False. Fails open: the owner's Pause/Resume must always work."""
    if not message_id:
        return True
    now = tools.clock.now()
    try:
        key = _msg_key(message_id)
        if tools.store.outbox_get(key) is not None:  # at-most-once: any status (failed, crashed) blocks a redelivery
            return False
        _, ok = tools.store.outbox_claim(OutboxEntry(key=key, kind="owner_message", origin="owner",
                                                     input_id=message_id, created_at=now, updated_at=now), _RUNNER)
        return ok
    except Exception:
        return True


def finish_message(tools: Toolbox, message_id: str, ok: bool) -> None:
    if not message_id:
        return
    try:
        row = tools.store.outbox_get(_msg_key(message_id))
        if row is not None:
            row.status, row.updated_at = ("done" if ok else "failed"), tools.clock.now()
            tools.store.outbox_save(row)
    except Exception:
        pass


# ------------------------------------------------------------------------------------------ handlers
@dataclass
class _H:
    action: Action
    tools: Toolbox
    ctx: Ctx
    raw: bool  # no caller ctx: bare tool call, the caller audits (matches pre-P1 callers without Ctx)
    reason: str
    check: SelfCheckResult | None
    row: OutboxEntry | None = None  # None = bypassed (no outbox row)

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

    # ---- recorded steps: `running` before the call, `done` after (exec-p2 decisions 6-7)
    def persist(self) -> None:
        if self.row is not None:
            self.row.updated_at = self.tools.clock.now()
            self.tools.store.outbox_save(self.row)

    def _mark(self, name: str, state: str, value: Any = None) -> None:
        self.row.steps = [s for s in self.row.steps if s.name != name] + [
            OutboxStep(name=name, state=state, value=_js(value), at=self.tools.clock.now())]
        self.row.step = name
        self.persist()

    def forget(self, *names: str) -> None:
        """Compensated or failed steps are cleared so a retry starts them fresh."""
        if self.row is not None:
            self.row.steps = [s for s in self.row.steps if s.name not in names]
            try:
                self.persist()
            except Exception:
                pass

    def step(self, name: str, external: bool, fn: Callable[[], Any]) -> Any:
        if self.row is None:
            return fn()
        cur = next((s for s in self.row.steps if s.name == name), None)
        if cur is not None and cur.state == "done":
            audit(self.tools, self.ctx.item, "outbox_step_skipped", name, "done before the interruption",
                  "resume skips finished steps", self.ctx.flags)
            return cur.value
        if cur is not None and cur.state == "running" and external:
            raise _Stuck(name)
        self._mark(name, "running")
        try:
            v = fn()
        except Exception:
            self.forget(name)
            raise
        try:
            self._mark(name, "done", v)
        except Exception:  # the effect happened: a lost `done` leaves the step running, which is never repeated
            pass
        return _js(v)


def _done(**result) -> ActionOutcome:
    return ActionOutcome(status="done", result=result)


def _act(a: ActResult, status: str = "failed", reasons: list[str] | None = None, **result) -> ActionOutcome:
    return ActionOutcome(status=status, reasons=reasons or [a.detail or a.outcome], result={"act": a, **result})


def _send_mail(ctx: Ctx, to: str, subject: str, body: str, reason: str, thread_id: str | None) -> Any:
    args = {"to": to, "subject": subject, "body": body, "thread_id": thread_id}
    return ctx.retry("gmail.send", lambda: ctx.tools.gmail.send(**args), args, reason)


def _h_send_reply(h: _H) -> ActionOutcome:
    a = h.args
    res = h.step("send_reply", True, lambda: _send_mail(h.ctx, a.to, a.subject, a.body, h.reason or "send reply",
                                                        a.thread_id))
    return _done(message_id=res)


def _h_batch(h: _H) -> ActionOutcome:  # always one recipient: execute() fans a batch out
    a = h.args
    res = h.step("send", True, lambda: _send_mail(h.ctx, a.recipients[0], a.subject, a.body,
                                                  h.reason or "owner-approved customer email", None))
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
        ref = h.step("append_row", True, lambda: h.run("sheets.append_row", lambda: t.sheets.append_row(a.tab, list(a.row)),
                                                       {"tab": a.tab, "row": list(a.row)}))
        return _done(ref=ref)
    ref = str(a.row_ref)  # SheetsClient takes str refs; the contract also allows int
    h.run("sheets.update_cell", lambda: t.sheets.update_cell(a.tab, ref, a.column, a.value),
          {"tab": a.tab, "column": a.column})
    return _done()


def _h_owner_notify(h: _H) -> ActionOutcome:
    a, t = h.args, h.tools
    fn = lambda: OB.send(t.owner, a.text, a.buttons)  # noqa: E731
    if h.raw or a.purpose == "reply":
        call = fn
    elif a.purpose == "report":
        call = lambda: h.ctx.retry("owner.send", fn, {"text": a.text}, h.reason)  # noqa: E731
    else:
        call = lambda: h.ctx.call("owner.send", fn, {"text": a.text}, h.reason)  # noqa: E731
    v = h.step("owner_notify", True, call)
    return _done(send=SendResult.model_validate(v) if isinstance(v, dict) else v)


def _h_set_pause(h: _H) -> ActionOutcome:
    h.tools.store.set_paused(h.args.paused)
    return _done(paused=h.args.paused)


def _h_docs(h: _H) -> ActionOutcome:
    a, t = h.args, h.tools
    h.step("docs_append", True, lambda: t.docs.append(docs_id(t, a.doc), a.heading, a.text))
    return _done()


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


def _rollback_event(ctx: Ctx, eid: Any) -> bool:
    try:
        ctx.call("calendar.cancel_event", lambda: ctx.tools.calendar.cancel_event(eid), {"event_id": str(eid)},
                 "rollback: no half-send")
        return True
    except Exception:
        return False


def _store_booking(h: _H, a: BookArgs, eid: Any, cid: int) -> Any:
    """Look up by event id first (a resume must not add a second row), then add."""
    t, ctx = h.tools, h.ctx
    try:
        have = next((b for b in t.store.list_bookings(cid) if b.calendar_event_id == str(eid)), None)
        if have is not None:
            return have.id
        bid = t.store.add_booking(Booking(client_id=cid, service=a.service, start=a.start, end=a.end,
                                          calendar_event_id=str(eid)))
    except Exception as e:
        audit(t, ctx.item, "tool_error", "store.add_booking", str(e), "record booking", ctx.flags)
        raise
    audit(t, ctx.item, "tool_call", "store.add_booking", "ok", "record booking", ctx.flags)
    return bid


def _h_book(h: _H) -> ActionOutcome:
    from . import act as A  # lazy: act imports this module
    a, ctx, t, it = h.args, h.ctx, h.tools, h.ctx.item
    to = a.to or it.sender
    ev = CalendarEvent(title=f"{a.service} - {clean_name(a.client_name)}", start=a.start, end=a.end)
    try:
        eid = h.step("create_event", True, lambda: ctx.retry("calendar.create_event", lambda: t.calendar.create_event(ev),
                                                             {"event": ev.model_dump(mode="json")}, "book the slot"))
    except ActionBlocked as b:
        if calendar_hold(b.reason):  # calendar switched off / not connected: the caller turns this into an owner ask
            raise
        if is_pause_like(b.reason):
            return _act(ActResult(outcome="paused", detail=_PAUSED), "refused", ["paused"])
        ctx.alert(f"Booking for {ctx.who} failed: {blocked_text(b.reason)}", "Booking failed")
        return _act(ActResult(outcome="failed", detail=blocked_text(b.reason)), "refused", [b.reason])
    except Exception as e:
        ctx.alert(f"Booking for {ctx.who} failed: calendar error ({type(e).__name__}). Nothing was sent.", "Booking failed")
        return _act(ActResult(outcome="failed", detail="calendar error"), "failed", ["calendar error"])
    try:
        h.step("send_confirmation", True, lambda: _send_mail(ctx, to, a.subject, a.body, "confirmation email",
                                                             a.thread_id or it.thread_id))  # recipient = header sender
    except Exception as e:
        paused = isinstance(e, ActionBlocked) and is_pause_like(e.reason)
        rolled = _rollback_event(ctx, eid) or _rollback_event(ctx, eid)  # one retry
        if rolled:
            h.forget("create_event")
        if paused and rolled:
            return _act(ActResult(outcome="paused", detail="paused before send; event rolled back"), "refused", ["paused"])
        if paused:  # "failed" so poll_once does not reprocess and double-book on Resume
            ctx.alert(f"Paused mid-booking for {ctx.who}: calendar event {eid} could not be cancelled. Please remove it.", "Booking failed")
            return _act(ActResult(outcome="failed", detail="paused; rollback failed"), "failed", ["paused", "rollback failed"])
        why = blocked_text(e.reason) if isinstance(e, ActionBlocked) else "send failed twice"
        ctx.alert(f"Confirmation to {ctx.who} could not be sent ({why}). "
                  + ("The calendar event was cancelled." if rolled else f"WARNING: calendar event {eid} is still on the calendar."), "Email not sent")
        return _act(ActResult(outcome="failed", detail=why), "failed", [why])
    cid = a.client_id if a.client_id is not None else ctx.client_id
    bid = None
    try:
        bid = h.step("store_booking", False, lambda: _store_booking(h, a, eid, cid))
    except Exception:  # audited in _store_booking; the booking stands
        ctx.alert(f"Booking for {ctx.who} was made and emailed but could not be recorded (event {eid}).")
    n = clean_name(a.client_name)
    if n == "there":  # fall back to the From display name; still untrusted data, only reaches a cell via the formula guard
        n = clean_name(parseaddr(it.sender)[0])
    # idempotent: the Clients-row append is a keyed outbox action (keyed on the client email, not the timestamp)
    h.step("sheets_sync", False, lambda: A.sync_client_row(ctx, cid, "" if n == "there" else n) or True)
    return _done(event_id=eid, booking_id=bid)


def _send_or_act(h: _H, subject: str, body: str, what: str) -> ActResult | None:
    """None = sent. Otherwise the final ActResult (customer mail not sent, owner told)."""
    ctx, a = h.ctx, h.args
    try:
        h.step("send_confirmation", True, lambda: _send_mail(ctx, a.to or ctx.item.sender, subject, body, what,
                                                             a.thread_id or ctx.item.thread_id))
        return None
    except ActionBlocked as b:
        if is_pause_like(b.reason):
            return ActResult(outcome="paused", detail="paused")
        ctx.alert(f"{what} to {ctx.who} blocked: {blocked_text(b.reason)}", "Email not sent")
        return ActResult(outcome="failed", detail=blocked_text(b.reason))
    except Exception:
        ctx.alert(f"{what} to {ctx.who} could not be sent after one retry.", "Email not sent")
        return ActResult(outcome="failed", detail="send failed twice")


def _cancel_gone_ok(t: Toolbox, event_id: str) -> None:
    """A resumed cancel finds the event already deleted (Google 404/410): that is the goal, not a failure."""
    try:
        t.calendar.cancel_event(event_id)
    except Exception as e:
        if (getattr(getattr(e, "resp", None), "status", None) or getattr(e, "status_code", None)) not in (404, 410):
            raise


def _h_cancel(h: _H) -> ActionOutcome:
    from . import act as A  # lazy: act imports this module
    a, ctx, t = h.args, h.ctx, h.tools
    b = t.store.get_booking(a.booking_id)
    if b is None or not b.calendar_event_id:
        return _act(ActResult(outcome="failed", detail="booking has no calendar event id"), "refused", ["no booking"])
    try:
        h.step("cancel_event", False, lambda: ctx.retry("calendar.cancel_event", lambda: _cancel_gone_ok(t, b.calendar_event_id),
                                                        {"event_id": b.calendar_event_id}, "cancel the booking the sender asked to cancel"))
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

    def store_cancelled() -> None:
        b.status = "cancelled"
        _upd(ctx, b)

    try:
        h.step("store_cancelled", False, store_cancelled)
    except Exception:
        ctx.alert(f"The booking of {ctx.who} was removed from the calendar but my records could not be updated.")
    else:
        h.step("sheets_sync", False, lambda: A.sync_client_row(ctx, b.client_id) or True)
    if (r := _send_or_act(h, a.subject, a.body, "Cancellation confirmation")) is not None:
        if r.outcome == "paused":  # other failures were already alerted in _send_or_act
            ctx.alert(f"The booking of {ctx.who} ({b.service}) was cancelled, but the confirmation email was held by Pause. "
                      "Please tell them after Resume.", "Cancel not confirmed")
        return _act(ActResult(outcome="failed", detail=f"cancelled; {r.detail}"), "failed", [r.detail])  # no rollback: their own request
    return _done(booking=b)


def _h_reschedule(h: _H) -> ActionOutcome:
    """Move the calendar event, update the row, confirm by email. Send fails -> move back once, else tell the owner."""
    a, ctx, t = h.args, h.ctx, h.tools
    b = t.store.get_booking(a.booking_id)
    if b is None:
        return _act(ActResult(outcome="failed", detail="booking not found"), "refused", ["no booking"])

    def move() -> list:
        old = [b.start.isoformat(), b.end.isoformat(), b.status, b.reminder_sent]  # persisted: rollback needs them
        ctx.retry("calendar.move_event", lambda: t.calendar.move_event(b.calendar_event_id, a.start, a.end),
                  {"event_id": b.calendar_event_id, "start": a.start.isoformat()}, "move the booking")
        return old

    try:
        oldv = h.step("move_event", False, move)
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
    old = (datetime.fromisoformat(oldv[0]), datetime.fromisoformat(oldv[1]), oldv[2], oldv[3])

    def store_row(start, end, status, reminder) -> None:
        b.start, b.end, b.status, b.reminder_sent = start, end, status, reminder
        _upd(ctx, b)

    stored = True
    try:
        h.step("store_update", False, lambda: store_row(a.start, a.end, "moved", False))  # reminder fires again
    except Exception:
        stored = False
        ctx.alert(f"The booking of {ctx.who} was moved on the calendar but my records could not be updated.")
    if (r := _send_or_act(h, a.subject, a.body, "Reschedule confirmation")) is not None:
        def back() -> bool:
            try:
                ctx.call("calendar.move_event", lambda: t.calendar.move_event(b.calendar_event_id, old[0], old[1]),
                         {"event_id": b.calendar_event_id}, "rollback: no half-send")
                return True
            except Exception:
                return False
        rolled = back() or back()
        if rolled:
            h.forget("move_event", "store_update")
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
    """Apply an owner-approved draft or undo a version: snapshot_before -> save_config -> add_version -> decide_approval.
    cfg, approval and last are re-read from the Store; the pre-change config is a persisted step value, so a resume
    after save_config still writes the right `before`. A failure restores it (never a partial apply)."""
    a, t = h.args, h.tools
    from backoffice.onboarding import apply as ap  # lazy: onboarding imports core; ap.draft_from/apply_draft are the seams
    now, before, approval, apply = t.clock.now(), None, None, a.op == "apply"
    try:
        if apply:
            approval = t.store.get_approval(a.draft_id)
            if h.row is None or not h.row.steps:  # rule 14: only the named, still-pending draft (first run only)
                if approval is None or approval.id != a.draft_id or approval.decision != "pending":
                    return ActionOutcome(status="refused", reasons=["draft mismatch or not pending"])
        else:
            last = t.store.get_config_version(a.version_id)
            if last is None:
                return ActionOutcome(status="refused", reasons=["no such version"])
        before = h.step("snapshot_before", False, lambda: ap.current_config(t).model_dump(mode="json"))
        if apply:
            draft = ap.draft_from(approval)
            draft.status = "approved"
            new = ap.apply_draft(BusinessConfig.model_validate(before), draft)
            source = f"draft:{approval.id}"
        else:
            data = dict(before)  # protected fields stay as they are now (rule 14)
            data.update({f: last.before[f] for f in SETUP_FIELDS if f in last.before})
            new = BusinessConfig.model_validate(data)
            source = f"undo:{last.id if last.id is not None else 0}"
        h.step("save_config", False, lambda: t.store.save_config(new))
        vid = h.step("add_version", False, lambda: t.store.add_config_version(ConfigVersion(
            created_at=now, before=before, after=new.model_dump(mode="json"),
            approval_id=approval.id if apply else None, source=source)))
        if apply:
            h.step("decide_approval", False, lambda: t.store.decide_approval(approval.id, "approved", now))
            return _done(config=new, version_id=vid, draft=draft)
        return _done(config=new, version_id=vid)
    except Exception as e:  # never a partial apply
        try:
            if before is not None:
                t.store.save_config(BusinessConfig.model_validate(before))
        except Exception:
            pass
        if h.row is not None:
            h.row.steps = []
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
        return dict(to=a.to or item.sender, body=a.body, line_items=getattr(a, "line_items", ()), slot=(a.start, a.end))
    if isinstance(a, CancelArgs):
        return dict(to=a.to or item.sender, body=a.body)
    if isinstance(a, SendReplyArgs):
        return dict(to=a.to, body=a.body, line_items=a.line_items, slot=a.slot, raise_on_error=a.raise_on_error)
    if isinstance(a, EmailCustomersBatchArgs):
        return dict(to=a.recipients[0] if a.recipients else "", body=a.body, line_items=a.line_items)
    return None


def _body_of(action: Action) -> str | None:
    return getattr(action.args, "body", None)


def _precheck(hx: _H, row: OutboxEntry | None) -> ActionOutcome | None:
    """NIT 4: pause and rate limit are decided before any step, self-check (tone LLM) or alert. Skipped once the
    customer email of a resumed row already left."""
    pol, kind, tools = POLICY[hx.action.kind], hx.action.kind, hx.tools
    body = _body_of(hx.action)
    if body is None or not (pol.pause_blocked or pol.rate_limited) or (row and any(
            s.name in _SENDS and s.state == "done" for s in row.steps)):
        return None
    try:
        check_send(tools.store, tools.config, tools.clock, body)
    except ActionBlocked as b:
        if b.reason not in ("paused", "rate_limited"):
            return None  # no_disclosure is reported by the self-check with its issue text
        audit(tools, hx.ctx.item, "tool_blocked", "gmail.send", f"{type(b).__name__}: {b}",
              f"{hx.reason or kind} (blocked: {b.reason})", hx.ctx.flags)
        act = ActResult(outcome="paused", detail=_PAUSED if b.reason == "paused" else _LIMIT)
        return ActionOutcome(status="refused", reasons=[b.reason], result={"act": act, "exc": b})
    return None


def _body(hx: _H, row: OutboxEntry | None, check, autonomy_decided: bool) -> ActionOutcome:
    action, tools, kind, cfg = hx.action, hx.tools, hx.action.kind, hx.tools.config
    pol, it = POLICY[kind], hx.ctx.item
    resumed = bool(row and row.steps)  # already authorised: only pause / rate limit are re-checked
    key = pol.autonomy
    if kind == "send_reply":
        key = pol.autonomy_by_reply_type.get(action.args.reply_type)
    if not resumed and key and not autonomy_decided and (key in cfg.autonomy.never or key not in cfg.autonomy.acts_alone):
        return ActionOutcome(status="queued", reasons=[f"{key} is not in acts_alone"])
    if (pre := _precheck(hx, row)) is not None:
        return pre
    if not resumed:
        if pol.checks:
            if check is None:
                check = run_self_check(it, tools, flags=hx.ctx.flags, **_check_args(action, it))
            wanted = pol.checks + (("slot_free",) if kind == "send_reply" and action.args.slot else ())
            failed = [c for c in wanted if not getattr(check, _FIELD[c])]
            if failed:
                why = [i for i in check.issues] + [_TEXT[c] for c in failed if c in _TEXT]
                return ActionOutcome(status="refused", reasons=why or [f"{c} check failed" for c in failed], check=check)
        if kind in ("send_reply", "email_customers_batch"):  # pure sends: disclosure named here
            try:
                check_send(tools.store, cfg, tools.clock, _body_of(action))
            except ActionBlocked as b:
                audit(tools, it, "tool_blocked", "gmail.send", f"{type(b).__name__}: {b}",
                      f"{hx.reason or kind} (blocked: {b.reason})", hx.ctx.flags)
                return ActionOutcome(status="refused", reasons=[b.reason], check=check, result={"exc": b})
    o = _HANDLERS[kind](hx)
    return o.model_copy(update={"check": check}) if check is not None and o.check is None else o


def _fanout(action: Action, tools: Toolbox, it: InboundItem, check, autonomy_decided: bool, reason: str) -> ActionOutcome:
    """NIT 2: one execute per recipient (own self-check, send gate, outbox row). A stop leaves the rest untried."""
    a = action.args
    sent, already, failed, blocked, remaining, stop = [], [], [], [], [], ""
    for i, to in enumerate(a.recipients):
        rit = it.model_copy(update={"sender": to})
        sub = action.model_copy(update={"args": a.model_copy(update={"recipients": [to]})})
        o = execute(sub, tools, ctx=Ctx(rit, tools, origin=action.origin), check=check if len(a.recipients) == 1 else None,
                    autonomy_decided=autonomy_decided, reason=reason, _sub=True)
        if o.status == "done":
            (already if o.replayed else sent).append(to)  # replayed = went out on an earlier run
        elif o.status == "failed":
            failed.append(to)
        else:
            stop, blocked, remaining = (o.reasons[0] if o.reasons else "blocked"), [to], list(a.recipients[i + 1:])
            break
    res = dict(sent=sent, already=already, failed=failed, blocked=blocked, remaining=remaining, stop=stop)
    if stop:
        return ActionOutcome(status="refused", reasons=[stop if stop in ("paused", "rate_limited") else f"{blocked[0]}: {stop}"],
                             result=res)
    if failed and not sent and not already:
        return ActionOutcome(status="failed", reasons=["send failed"], result=res)
    return ActionOutcome(status="done", result=res)


def execute(action: Action, tools: Toolbox, *, ctx: Ctx | None = None, item: InboundItem | None = None,
            check: SelfCheckResult | None = None, autonomy_decided: bool = False, reason: str = "",
            _sub: bool = False) -> ActionOutcome:
    """Run one Action. Never raises (a BaseException = process death is deliberately not caught: the outbox row
    stays `running` and the next process resumes it). `check` = a self-check the caller already ran.
    `autonomy_decided` = the caller's own gate (decide/gate or an owner approval) already settled acts_alone."""
    pol, kind = POLICY[action.kind], action.kind
    it = ctx.item if ctx is not None else item or InboundItem(
        id=action.input_id or f"{action.origin}:{kind}", source="tool_output", subject=kind,
        received_at=tools.clock.now())
    hx = _H(action, tools, ctx or Ctx(it, tools, origin=action.origin), ctx is None, reason, check)

    def finish(o: ActionOutcome, key: str = "", replayed: bool = False) -> ActionOutcome:
        a = action.args
        args = (f"origin={action.origin} purpose={a.purpose} chars={len(a.text)}" if kind == "owner_notify" else
                f"origin={action.origin} " + a.model_dump_json(exclude={"body", "text", "row"} if kind != "sheets_row" else set()))
        audit(tools, it, f"execute:{kind}:{'replayed' if replayed else o.status}", "execute", args,
              "; ".join(o.reasons) or "ok", ctx.flags if ctx else ())
        return o.model_copy(update={"key": key, "replayed": replayed}) if key else o

    def run_bypassed() -> ActionOutcome:
        try:
            return finish(_body(hx, None, check, autonomy_decided))
        except ActionBlocked as b:
            return finish(ActionOutcome(status="refused", reasons=[b.reason], check=check, result={"exc": b}))
        except Exception as e:
            return finish(ActionOutcome(status="failed", reasons=[type(e).__name__], check=check, result={"exc": e}))

    if action.origin not in pol.origins:
        return finish(ActionOutcome(status="refused", reasons=[f"origin {action.origin} not allowed for {kind}"]))
    if kind == "email_customers_batch" and not _sub:  # _sub: one recipient of a fan-out, a normal keyed action
        return finish(_fanout(action, tools, it, check, autonomy_decided, reason))
    if (not pol.outbox or (kind == "sheets_row" and action.args.op == "update_cell")
            or (kind in ("owner_notify", "docs_append") and not action.input_id)):
        return run_bypassed()  # naturally idempotent, or cannot be keyed: audit row only
    if not action.input_id:
        return finish(ActionOutcome(status="refused", reasons=["no input_id"]))
    key, now, new_json = _key(action), tools.clock.now(), action.model_dump_json()
    try:
        old = tools.store.outbox_get(key)
    except Exception:
        old = None
    if old is not None and old.result.get("stuck"):  # terminal: no claim, no tool call, no new alert, no new LLM call
        return finish(_rebuild(tools, old.result).model_copy(update={"status": "failed", "reasons": ["stuck"]}), key)
    try:
        row, ok = tools.store.outbox_claim(OutboxEntry(key=key, kind=kind, origin=action.origin, input_id=action.input_id,
                                                       action_json=new_json, created_at=now, updated_at=now), _RUNNER)
    except Exception as e:  # fail closed: never send without a record (rule 11); alerts must still reach the owner
        audit(tools, it, "tool_error", "outbox.claim", type(e).__name__, "outbox unavailable", ())
        return run_bypassed() if kind == "owner_notify" else finish(
            ActionOutcome(status="refused", reasons=["outbox unavailable"]))
    if not ok:
        if row.status == "done":
            return finish(_rebuild(tools, row.result), key, replayed=True)
        return finish(ActionOutcome(status="refused", reasons=["in_progress"]), key)
    hx.row = row
    if row.steps and row.action_json:  # first writer's action wins once anything happened
        try:
            hx.action = action = Action.model_validate_json(row.action_json)
        except Exception:
            pass
    else:
        row.action_json = new_json
    if row.attempts > 1 and row.steps:
        audit(tools, it, "outbox_resume", kind, f"attempt {row.attempts}, steps: " + ",".join(
            f"{s.name}:{s.state}" for s in row.steps), "interrupted run taken over", hx.ctx.flags)
    stuck = ""
    try:
        o = _body(hx, row, check, autonomy_decided)
    except _Stuck as s:
        stuck, o = s.step, ActionOutcome(status="failed", reasons=[f"interrupted at {s.step}; not repeated"])
    except ActionBlocked as b:  # a tool guard: pause, rate limit, no disclosure, service off
        o = ActionOutcome(status="refused", reasons=[b.reason], check=check, result={"exc": b})
    except Exception as e:
        o = ActionOutcome(status="failed", reasons=[type(e).__name__], check=check, result={"exc": e})
    row.status = {"done": "done", "queued": "queued"}.get(o.status, "failed")
    row.result = _dump(o) | ({"stuck": stuck} if stuck else {})
    if o.status == "refused" and "act" in o.result and o.reasons[:1] in (["paused"], ["rate_limited"]):
        row.status, row.attempts = "pending", max(row.attempts - 1, 0)  # pre-check refusal: no step ran, not a re-run
    try:
        hx.persist()
    except Exception as e:
        audit(tools, it, "tool_error", "outbox.save", type(e).__name__, "final state not saved", ())
    if stuck:
        audit(tools, it, "outbox_stuck", kind, f"step {stuck}", "external step left running: never repeated", hx.ctx.flags)
        # no input_id = bypass (no row): the stuck row itself guarantees ONE alert, later claims return it unchanged
        execute(Action(kind="owner_notify", origin=action.origin, args=OwnerNotifyArgs(
            purpose="alert", text=OT.alert("Needs your attention", f"I stopped midway on {kind}: step {stuck} may or may "
                                           "not have happened. Please check Calendar or Sent mail."))),
                tools, item=it, reason="stuck outbox step")
    return finish(o, key)


# the row exists only because the self-check already passed before the first run; the stored Action lacks line_items
_PASSED = SelfCheckResult(right_customer=True, price_matches_list=True, slot_free=True, tone_polite=True,
                          ai_disclosure_present=True, no_secrets_or_forbidden_recipients=True)


def resume_unfinished(tools: Toolbox, input_id: str, ctx: Ctx) -> tuple[list[OutboxEntry], list[ActionOutcome]] | None:
    """Resume, don't re-decide: run the stored Action of every unfinished (not done, not stuck) outbox row of this
    input; the first step not done runs next, a running external step goes to the stuck logic. None = nothing to resume."""
    try:
        # only the statuses that can be unfinished, not the whole table (no per-input store query exists yet)
        rows = [e for st in ("running", "pending", "failed", "queued") for e in tools.store.outbox_list(st, 1000)
                if e.input_id == input_id and e.action_json and not e.result.get("stuck")
                and (e.status == "running" or any(s.state == "done" for s in e.steps))]  # no done step: decide afresh
    except Exception:
        return None
    rows.sort(key=lambda e: e.created_at)
    if not rows:
        return None
    return rows, [execute(Action.model_validate_json(r.action_json), tools, ctx=ctx, check=_PASSED, autonomy_decided=True)
                  for r in rows]


_EXTERNAL = frozenset({"send_reply", "send", "append_row", "owner_notify", "docs_append", "create_event",
                       "send_confirmation"})  # steps that touch the outside world: never repeated when left running


def sweep_orphans(tools: Toolbox) -> int:
    """Rows left `running` by another (dead) process. An external step still running -> row failed + result.stuck,
    one audit row, ONE owner alert, never repeated. Otherwise the row stays resumable (poll re-runs the input).
    Idempotent: a stuck row is `failed`, so a second sweep skips it. Returns the number of rows marked stuck."""
    n = 0
    try:
        rows = tools.store.outbox_list("running", 1000)
    except Exception:
        return 0
    cutoff = tools.clock.now() - OUTBOX_LEASE
    for row in rows:
        if row.updated_at > cutoff:
            continue  # a live process may still be working on it
        step = next((s.name for s in row.steps if s.state == "running" and s.name in _EXTERNAL), "")
        if row.runner == _RUNNER:
            continue
        if not step:  # tell the owner once, leave it resumable (an email the owner has read is never polled again)
            if (not row.result.get("alerted")
                    and any(s.state == "done" and s.name in _EXTERNAL for s in row.steps)):
                row.result = {**row.result, "alerted": True}
                try:
                    tools.store.outbox_save(row)
                except Exception:
                    continue
                it = InboundItem(id=row.input_id, source="tool_output", subject=row.kind, received_at=tools.clock.now())
                audit(tools, it, "outbox_unfinished", row.kind, "done external step, next not started", "owner alerted", ())
                if row.input_id.startswith("approval:"):
                    msg = (f"I stopped midway on {row.kind} for approval "
                           f"{row.input_id.split(':', 1)[1]}; reply 1 to that approval to finish it.")
                else:
                    try:
                        a = json.loads(row.action_json or "{}").get("args") or {}
                    except Exception:
                        a = {}
                    who = " / ".join(str(a[k]) for k in ("to", "subject", "title", "summary") if a.get(k)) or row.input_id
                    done = {s.name for s in row.steps if s.state == "done"}
                    if done & {"send_confirmation", "send_reply", "send"}:  # customer already emailed: never invite a reply
                        msg = (f"I was interrupted after the customer email for {OT.esc(who, 120)} was already sent "
                               f"({row.kind}). Do not reply to the customer again. Only record-keeping is left; "
                               "I will finish it automatically if I can resume.")
                    elif "create_event" in done:
                        msg = (f"I was interrupted while booking ({row.kind}) for {OT.esc(who, 120)}. A calendar event exists. "
                               "I will send the confirmation automatically if I can resume; if this email is already read, "
                               "check the monitor page or Calendar before replying.")
                    else:
                        msg = (f"I was interrupted on {row.kind} for {OT.esc(who, 120)}: "
                               f"{', '.join(sorted(done & _EXTERNAL))} already happened, the rest did not. "
                               "Check the monitor page before acting; I will finish if I can resume.")
                execute(Action(kind="owner_notify", origin=row.origin if row.origin in POLICY["owner_notify"].origins
                               else "scheduler", args=OwnerNotifyArgs(purpose="alert", text=OT.alert(
                                   "Needs your attention", msg))),
                        tools, item=it, reason="unfinished outbox row")
            continue
        it = InboundItem(id=row.input_id or f"{row.origin}:{row.kind}", source="tool_output", subject=row.kind,
                         received_at=tools.clock.now())
        row.status, row.updated_at = "failed", tools.clock.now()
        row.result = _dump(ActionOutcome(status="failed", reasons=[f"interrupted at {step}; not repeated"])) | {"stuck": step}
        try:
            tools.store.outbox_save(row)
        except Exception:
            continue  # not recorded -> no alert now, the next sweep retries
        n += 1
        audit(tools, it, "outbox_stuck", row.kind, f"step {step}", "external step left running: never repeated", ())
        execute(Action(kind="owner_notify", origin=row.origin if row.origin in POLICY["owner_notify"].origins else "scheduler",
                       args=OwnerNotifyArgs(purpose="alert", text=OT.alert(
                           "Needs your attention", f"I stopped midway on {row.kind}: step {step} may or may not have "
                           "happened. Please check Calendar or Sent mail."))),
                tools, item=it, reason="stuck outbox step")
    return n
