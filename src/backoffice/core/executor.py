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
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import parseaddr
from typing import Any, Callable

from pydantic import BaseModel

from backoffice.contracts.actions import (POLICY, Action, ActionOutcome, ApprovedAction, BookArgs, CancelArgs,
                                          ConfigChangeArgs, DocsAppendArgs, EmailCustomersBatchArgs, MailboxArgs,
                                          OwnerNotifyArgs, RescheduleArgs, SendReplyArgs, SetPauseArgs, SheetsRowArgs)
from backoffice.contracts.config import ConfigDraft, ConfigVersion, SETUP_FIELDS, BusinessConfig
from backoffice.contracts.db import Booking, OutboxEntry, OutboxStep
from backoffice.contracts.gates import ACTION_AUTONOMY, blocked_by, check_send, is_trusted_sender
from backoffice.contracts.llm_steps import ActResult, Decision, SelfCheckResult
from backoffice.contracts.pipeline import InboundItem, OutboundAction, Toolbox
from backoffice.contracts.tools import ActionBlocked, CalendarEvent, OwnerProof, SendResult

from . import owner_buttons as OB, owner_text as OT, proof as proof_mod
from .audit import audit
from .blocked import blocked_text, calendar_hold, is_pause_like
from .scheduling import clean_name
from .selfcheck import self_check

_FIELD = {"recipient": "right_customer", "price": "price_matches_list", "disclosure": "ai_disclosure_present",
          "slot_free": "slot_free", "tone": "tone_polite", "secrets": "no_secrets_or_forbidden_recipients"}
_TEXT = {"tone": "tone not polite"}


@dataclass
class AskInfo:
    """What the owner card and the stored ApprovedAction need besides the Action itself (exec-p3 2.1)."""
    summary: str = ""
    reason: str = ""
    why: str = ""  # human sentence for the card (Decision.needs_owner_because or reason)
    type: str = "unclear"
    proposed: str = ""
    snippet: str = ""
    flags: list[str] = field(default_factory=list)
    holding_note: str = ""
    holding_sent: bool = False
    picked_slot: bool = False
    message_id: str = ""
    subject: str = ""
    client_name: str | None = None
    service: str | None = None
    requested_start: datetime | None = None  # display copy only
    requested_end: datetime | None = None
    extra: dict = field(default_factory=dict)  # display copy only (booking_id ...)
    auth: str = "none"  # exec-p4: Gmail's verdict on the From header, shown on the card
    auth_detail: str = ""
    reply_to_header: str = ""  # Reply-To address when it differs from the sender; display only
    part: int = 0  # exec-p5: Ask index this card holds (ApprovedAction.part)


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
    # exec-p3: the ONLY two sources of authority. verdict = the gated Decision of this input (re-tested against live
    # acts_alone); approval_id = set by approvals.execute_approved only (the executor verifies the stored, hashed approval).
    verdict: Decision | None = None
    approval_id: int | None = None
    # exec-p4: the owner proof of the command this Ctx was built under (None outside any command = no authority)
    proof: OwnerProof | None = field(default_factory=proof_mod.current)
    part: int = 0  # exec-p5: Ask index of the action being run (Action.part); 0 outside a multi-ask input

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
                   audit_row: bool = True, audit_item: InboundItem | None = None,
                   own_event_id: str | None = None, skip_tone: bool = False) -> SelfCheckResult:
    """The one self-check helper: code checks + one (cached) tone LLM call, plus the `self_check:pass|fail` audit row."""
    chk = self_check(item, tools, to=to, body=body, line_items=line_items, slot=slot, raise_on_error=raise_on_error,
                     own_event_id=own_event_id, skip_tone=skip_tone)
    if audit_row:
        audit(tools, audit_item or item, "self_check:" + ("pass" if chk.passed else "fail"), "",
              chk.model_dump_json(), "; ".join(chk.issues) or ok_reason, flags)
    return chk


def question_verdict(reason: str, action: str = "clarify") -> Decision:
    """The only hand-made verdict allowed: a question or a stop, never an action (cannot be "act")."""
    if action not in ("clarify", "ignore"):
        raise ValueError(action)
    return Decision(action=action, proposed="clarify" if action == "clarify" else "none", reason=reason)


_INTENT_PART: ContextVar[int] = ContextVar("owner_intent_part", default=0)


@contextmanager
def intent_part(i: int):
    """exec-p5: while active, every owner-origin Action built with part 0 runs as part i, so the side effects of the
    i-th intent of ONE owner message never share an outbox key with the first (same message id, same note heading)."""
    tok = _INTENT_PART.set(i)
    try:
        yield
    finally:
        _INTENT_PART.reset(tok)


_COLLECT: ContextVar[list | None] = ContextVar("owner_reply_collect", default=None)


@contextmanager
def collect_replies():
    """exec-p5: while active, plain owner replies (no buttons) are gathered into one list instead of sent one by one, so a
    multi-intent message gets ONE combined reply. Cards with buttons and alerts still go out at once."""
    out: list[str] = []
    tok = _COLLECT.set(out)
    try:
        yield out
    finally:
        _COLLECT.reset(tok)


def notify_owner(tools: Toolbox, text: str, buttons=None, *, item: InboundItem | None = None, ctx: Ctx | None = None,
                 origin: str = "owner", purpose: str = "reply", reason: str = "owner alert",
                 swallow: bool = False) -> Any:
    if buttons is None and purpose == "reply" and (c := _COLLECT.get()) is not None:
        c.append(text)
        return None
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
    if action.part:  # exec-p5: part 0 leaves every existing key byte-identical
        ident = [*ident, "part", action.part]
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
    claimed = False
    try:
        if apply:
            approval = t.store.get_approval(a.draft_id)
            if h.row is None or not h.row.steps:  # rule 14: only the named, still-pending draft (first run only)
                if approval is None or approval.id != a.draft_id or approval.decision != "pending":
                    return ActionOutcome(status="refused", reasons=["draft mismatch or not pending"])

            def _claim():  # CAS: two applies (or an apply and a reject) cannot both win
                if not t.store.decide_approval_if_pending(approval.id, "approved", now):
                    raise RuntimeError("draft already decided")
                return True
            h.step("claim_draft", False, _claim)
            claimed = True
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
            data.update({f: last.before[f] for f in SETUP_FIELDS if f in last.before and f != "blocklist"})  # blocklist: current
            new = BusinessConfig.model_validate(data)
            source = f"undo:{last.id if last.id is not None else 0}"
        h.step("save_config", False, lambda: t.store.save_config(new))
        vid = h.step("add_version", False, lambda: t.store.add_config_version(ConfigVersion(
            created_at=now, before=before, after=new.model_dump(mode="json"),
            approval_id=approval.id if apply else None, source=source)))
        if apply:
            return _done(config=new, version_id=vid, draft=draft)
        return _done(config=new, version_id=vid)
    except Exception as e:  # never a partial apply
        try:
            if before is not None:
                t.store.save_config(BusinessConfig.model_validate(before))
        except Exception:
            pass
        if claimed:
            try:
                t.store.reopen_approval(approval.id, "approved")  # nothing applied: the draft is pending again
            except Exception:
                pass
        if h.row is not None:
            h.row.steps = []
        return ActionOutcome(status="failed", reasons=[type(e).__name__], result={"exc": e})


def _h_blocklist(h: _H) -> ActionOutcome:
    """Owner-only, applied at once (decision b). Set semantics: no row, so a duplicate add / absent remove is `done`
    with changed=False. Never half-applied: any failure restores the config read first."""
    a, t = h.args, h.tools
    from backoffice.onboarding import apply as ap  # lazy: onboarding imports core
    before = ap.current_config(t)
    cur = list(before.blocklist)
    if a.op == "add":
        if a.entry in cur:
            return _done(changed=False, blocklist=cur)
        probe = before.model_copy(update={"blocklist": [a.entry]})
        own = [before.contact.email, *before.trust.known_contacts]
        probe_addr = a.entry if not a.entry.startswith("@") else "probe" + a.entry
        if is_trusted_sender(probe_addr, before) or any(c and "@" in c and blocked_by(c, probe) for c in own):
            return ActionOutcome(status="refused", reasons=["own address"])
        if len(cur) >= 200:
            return ActionOutcome(status="refused", reasons=["limit"])
        new_list = sorted({*cur, a.entry})
    else:
        if a.entry not in cur:
            return _done(changed=False, blocklist=cur)
        new_list = [e for e in cur if e != a.entry]
    now = t.clock.now()
    try:
        new = before.model_copy(update={"blocklist": new_list})
        t.store.save_config(new)
        t.store.add_config_version(ConfigVersion(created_at=now, before=before.model_dump(mode="json"),
                                                 after=new.model_dump(mode="json"), approval_id=None,
                                                 source=f"blocklist:{a.op}:{a.entry}"))
        t.config = new
    except Exception as e:
        try:
            t.store.save_config(before)
            t.config = before
        except Exception:
            pass
        return ActionOutcome(status="failed", reasons=[type(e).__name__], result={"exc": e})
    audit(t, h.ctx.item, "blocklist_changed", "blocklist_change", f"{a.op} {a.entry}", "owner command", ())
    return _done(changed=True, blocklist=new_list, config=new)


def _h_service_switch(h: _H) -> ActionOutcome:
    a, t = h.args, h.tools
    key = f"svc_off:{a.service}"
    was_off = t.store.kv_get(key) == "1"
    if was_off == (not a.on):
        return _done(changed=False, service=a.service, on=a.on)
    t.store.kv_set(key, "" if a.on else "1")
    return _done(changed=True, service=a.service, on=a.on)


_HANDLERS: dict[str, Callable[[_H], ActionOutcome]] = {
    "blocklist_change": _h_blocklist, "service_switch": _h_service_switch,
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


def _policy_key(action: Action) -> str | None:
    pol = POLICY[action.kind]
    if action.kind == "send_reply":
        return pol.autonomy_by_reply_type.get(action.args.reply_type)
    return pol.autonomy


def _approved(hx: _H) -> bool:
    """ctx.approval_id is authority only if the stored approval is claimed (approved/edited), its action_json still hashes
    to action_hash, and the action asked for IS what the owner saw (Approve) or the recorded Edit reply."""
    ctx, t = hx.ctx, hx.tools
    try:
        ap = t.store.get_approval(ctx.approval_id)
        if (ap is None or ap.decision not in ("approved", "edited") or not ap.action_json
                or hashlib.sha256(ap.action_json.encode()).hexdigest() != ap.action_hash):
            return False
        if POLICY[hx.action.kind].tier == "reversible":
            return True
        aa = ApprovedAction.model_validate_json(ap.action_json)
        if ap.decision == "approved":
            return aa.args is not None and aa.args == hx.action.args
        a = hx.action
        return (a.kind == "send_reply" and a.provenance.kind == "approval_edit" and a.provenance.ref == str(ap.id)
                and bool(aa.reply_to)
                and a.args.to.strip().lower() == aa.reply_to.strip().lower())
    except Exception:
        return False


def _authorised(hx: _H) -> bool:
    """exec-p3 section 4: autonomy comes only from an approval id (verified above) or the gate verdict (acts_alone is
    re-tested from live config). No caller flag exists."""
    action, ctx, cfg = hx.action, hx.ctx, hx.tools.config
    key, kind = _policy_key(action), action.kind
    if key is None:
        return True  # owner command / system action
    if ctx.approval_id is not None and _approved(hx):
        return True
    alone = key in cfg.autonomy.acts_alone and key not in cfg.autonomy.never
    v = ctx.verdict
    if POLICY[kind].tier == "reversible":  # labelling / logging follows a decision of gate(), whatever it was
        return v is not None or (action.origin == "scheduler" and alone)
    if v is None:
        return action.origin == "scheduler" and alone
    if v.action == "act" and ACTION_AUTONOMY.get(v.proposed) == key:
        return alone
    rt = action.args.reply_type if kind == "send_reply" else ""
    return ((v.action == "clarify" and rt == "clarify")  # a question is not an action: gate() never tested acts_alone for it
            or (v.action == "ask_owner" and v.proposed == "holding_reply" and rt == "holding"))  # fixed complaint/refund mail


def _proof_refusal(action: Action, ctx: Ctx, tools: Toolbox) -> str | None:
    """exec-p4 3.3 executor gate: None = fine, else the refusal code. A row with a done step is a resume of an already
    authorised run and passes."""
    from backoffice.contracts.actions import needs_owner_proof
    if not needs_owner_proof(action):
        return None
    try:
        row = tools.store.outbox_get(_key(action)) if POLICY[action.kind].outbox and action.input_id else None
    except Exception:
        row = None
    if row is not None and any(s.state == "done" for s in row.steps):
        return None
    if action.kind in ("mailbox", "sheets_row", "docs_append"):  # labels / records: the run was accepted at its start
        code = proof_mod.check_running(tools, ctx.proof)
        if code is not None:  # refused anyway: tell the owner once (alerts are keyed per input)
            ctx.alert(f"I could not finish a record step for {ctx.who}: your approval no longer counts. "
                      "The customer email was not affected.", "Needs your attention")
        return code
    return proof_mod.check(tools, ctx.proof)


def _own_event(row: OutboxEntry | None, action: Action, tools: Toolbox) -> str | None:
    """The calendar event this row already made or moved: counts as ours, not as a clash, when a resume re-checks the slot."""
    if row is None:
        return None
    done = {s.name: s.value for s in row.steps if s.state == "done"}
    if action.kind == "book" and done.get("create_event"):
        return str(done["create_event"])
    if action.kind == "reschedule" and "move_event" in done:
        b = tools.store.get_booking(action.args.booking_id)
        return b.calendar_event_id if b is not None else None
    return None


def _body(hx: _H, row: OutboxEntry | None) -> ActionOutcome:
    action, tools, kind, cfg = hx.action, hx.tools, hx.action.kind, hx.tools.config
    pol, it = POLICY[kind], hx.ctx.item
    resumed = bool(row and row.steps)  # a row with steps was authorised before its first step: only the checks re-run
    if not resumed and not _authorised(hx):
        if hx.ctx.approval_id is not None:  # inside an approval run: never queue a nested approval
            return ActionOutcome(status="refused", reasons=["approval not verified"])
        return ActionOutcome(status="queued", reasons=[f"{_policy_key(action)} is not in acts_alone"])
    if (pre := _precheck(hx, row)) is not None:
        return pre
    sent = bool(row and any(s.name in _SENDS and s.state == "done" for s in row.steps))  # the email left: only records remain
    check = None
    if pol.checks and not sent:
        ca = _check_args(action, it)
        if (kind == "send_reply" and action.origin == "owner" and action.provenance.kind == "approval_edit"
                and hx.ctx.approval_id is not None and proof_mod.check(tools, hx.ctx.proof) is None and _approved(hx)):
            ca = {**ca, "skip_tone": True}  # D8: the owner's own wording skips ONLY the tone check; every other check runs
        if kind == "reschedule" and ca.get("own_event_id") is None:  # the event being moved is not a clash
            mb = tools.store.get_booking(action.args.booking_id)
            if mb is not None and mb.calendar_event_id:
                ca = {**ca, "own_event_id": mb.calendar_event_id}
        if resumed:  # same body that passed tone before step one (no new LLM call); our own event is not a clash
            ca = {**ca, "own_event_id": _own_event(row, action, tools), "skip_tone": True}
        check = run_self_check(it, tools, flags=hx.ctx.flags, **ca)
        wanted = pol.checks + (("slot_free",) if kind == "send_reply" and action.args.slot else ())
        failed = [c for c in wanted if not getattr(check, _FIELD[c])]
        if failed:
            why = [i for i in check.issues] + [_TEXT[c] for c in failed if c in _TEXT]
            why = why or [f"{c} check failed" for c in failed]
            if resumed:  # never half-send: no email, row failed (not stuck), the owner is told once
                hx.ctx.alert(f"I could not finish {kind} for {hx.ctx.who}: {'; '.join(why)}. "
                             + (f"A calendar event exists (id {ca.get('own_event_id') or 'unknown'}), no email was sent. Delete it before approving a replacement." if kind in ("book", "reschedule") else
                                "No email was sent."), "Needs your attention")
                return ActionOutcome(status="refused", reasons=why, check=check, result={"resume_refused": True})
            return ActionOutcome(status="refused", reasons=why, check=check)
    if not sent and kind in ("send_reply", "book", "reschedule", "cancel", "email_customers_batch"):
        to = (_check_args(action, it) or {}).get("to") or ""
        if why := blocked_by(to, cfg):  # a card made before the block: never email a blocked sender, say why plainly
            if resumed:  # never leave a resume silently refused: alert once, row is terminal
                hx.ctx.alert(f"I could not finish {kind} for {hx.ctx.who}: the address is now blocked. "
                             + (f"A calendar event exists (id {_own_event(row, action, tools) or 'unknown'}), no email was sent. Delete it if needed."
                                if kind in ("book", "reschedule") else "No email was sent."), "Needs your attention")
                return ActionOutcome(status="refused", reasons=[f"{why} (blocked sender)"], result={"resume_refused": True})
            return ActionOutcome(status="refused", reasons=[f"{why} (blocked sender)"])
    if not resumed and kind in ("send_reply", "email_customers_batch"):  # pure sends: disclosure named here
        try:
            check_send(tools.store, cfg, tools.clock, _body_of(action))
        except ActionBlocked as b:
            audit(tools, it, "tool_blocked", "gmail.send", f"{type(b).__name__}: {b}",
                  f"{hx.reason or kind} (blocked: {b.reason})", hx.ctx.flags)
            return ActionOutcome(status="refused", reasons=[b.reason], check=check, result={"exc": b})
    o = _HANDLERS[kind](hx)
    return o.model_copy(update={"check": check}) if check is not None and o.check is None else o


def _queue(hx: _H, row: OutboxEntry | None, ask: AskInfo | None, o: ActionOutcome) -> ActionOutcome:
    """exec-p3 2.1: a queued side effect becomes a hash-bound approval (created here, once per outbox row) and a card."""
    if POLICY[hx.action.kind].tier != "side_effect":
        return o
    prior = (row.result or {}).get("approval_id") if row is not None else None
    if prior:
        return o.model_copy(update={"approval_id": prior})
    from . import approvals as AP  # lazy: approvals imports this module
    try:
        ap = AP.create(hx.ctx, hx.action.args, ask or AskInfo())
    except Exception as e:
        audit(hx.tools, hx.ctx.item, "tool_error", "store.add_approval", type(e).__name__, "create approval", hx.ctx.flags)
        return o
    try:
        AP.announce(hx.ctx, ap, AP.card_text(hx.tools, ap))
    except Exception as e:
        audit(hx.tools, hx.ctx.item, "tool_error", "owner.send", type(e).__name__, "approval card", hx.ctx.flags)
    return o.model_copy(update={"approval_id": ap.id})


def _fanout(action: Action, tools: Toolbox, it: InboundItem, reason: str) -> ActionOutcome:
    """NIT 2: one execute per recipient (own self-check, send gate, outbox row). A stop leaves the rest untried."""
    a = action.args
    sent, already, failed, blocked, remaining, stop = [], [], [], [], [], ""
    for i, to in enumerate(a.recipients):
        rit = it.model_copy(update={"sender": to})
        sub = action.model_copy(update={"args": a.model_copy(update={"recipients": [to]})})
        o = execute(sub, tools, ctx=Ctx(rit, tools, origin=action.origin), reason=reason, _sub=True)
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
            reason: str = "", ask: AskInfo | None = None, _sub: bool = False) -> ActionOutcome:
    """Run one Action. Never raises (a BaseException = process death is deliberately not caught: the outbox row
    stays `running` and the next process resumes it). Autonomy comes only from ctx.verdict (re-tested against live
    acts_alone) or ctx.approval_id (verified against the stored approval); the self-check is always computed here.
    A side effect without authority is queued AS an approval (outcome.approval_id), shown to the owner."""
    if not action.part and action.origin in ("owner", "web", "onboarding") and (p := _INTENT_PART.get()):
        action = action.model_copy(update={"part": p})
    pol, kind = POLICY[action.kind], action.kind
    it = ctx.item if ctx is not None else item or InboundItem(
        id=action.input_id or f"{action.origin}:{kind}", source="tool_output", subject=kind,
        received_at=tools.clock.now())
    hx = _H(action, tools, ctx or Ctx(it, tools, origin=action.origin), ctx is None, reason)

    def finish(o: ActionOutcome, key: str = "", replayed: bool = False) -> ActionOutcome:
        a = action.args
        args = (f"origin={action.origin} purpose={a.purpose} chars={len(a.text)}" if kind == "owner_notify" else
                f"origin={action.origin} " + a.model_dump_json(exclude={"body", "text", "row"} if kind != "sheets_row" else set()))
        why = "; ".join(o.reasons) or "ok"
        if o.status == "queued" and o.approval_id:
            why += f"; approval {o.approval_id}"
        audit(tools, it, f"execute:{kind}:{'replayed' if replayed else o.status}", "execute", args,
              why, ctx.flags if ctx else ())
        return o.model_copy(update={"key": key, "replayed": replayed}) if key else o

    def run_bypassed() -> ActionOutcome:
        try:
            return finish(_body(hx, None))
        except ActionBlocked as b:
            return finish(ActionOutcome(status="refused", reasons=[b.reason], result={"exc": b}))
        except Exception as e:
            return finish(ActionOutcome(status="failed", reasons=[type(e).__name__], result={"exc": e}))

    if action.origin not in pol.origins:
        return finish(ActionOutcome(status="refused", reasons=[f"origin {action.origin} not allowed for {kind}"]))
    if (code := _proof_refusal(action, hx.ctx, tools)) is not None:  # no alert, no claim, no tool call (the entry audited)
        return finish(ActionOutcome(status="refused", reasons=[f"owner proof missing/invalid ({code})"]))
    if kind == "email_customers_batch" and not _sub:  # _sub: one recipient of a fan-out, a normal keyed action
        return finish(_fanout(action, tools, it, reason))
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
    if old is not None and (old.result.get("stuck") or old.result.get("resume_refused")):  # terminal: no claim, tool call, alert or LLM call
        o = _rebuild(tools, old.result)
        return finish(o.model_copy(update={"status": "failed", "reasons": ["stuck"] if old.result.get("stuck") else o.reasons}), key)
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
        o = _body(hx, row)
        if o.status == "queued":
            o = _queue(hx, row, ask, o)
    except _Stuck as s:
        stuck, o = s.step, ActionOutcome(status="failed", reasons=[f"interrupted at {s.step}; not repeated"])
    except ActionBlocked as b:  # a tool guard: pause, rate limit, no disclosure, service off
        o = ActionOutcome(status="refused", reasons=[b.reason], result={"exc": b})
    except Exception as e:
        o = ActionOutcome(status="failed", reasons=[type(e).__name__], result={"exc": e})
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


def unfinished_rows(tools: Toolbox, input_id: str) -> list[OutboxEntry]:
    """Outbox rows of one input that a resume would run: not done, not stuck, running or with a finished step."""
    try:
        rows = [e for e in tools.store.outbox_for_input(input_id)
                if e.status != "done" and e.action_json and not e.result.get("stuck") and not e.result.get("resume_refused")
                and (e.status == "running" or any(s.state == "done" for s in e.steps))]  # no done step: decide afresh
    except Exception:
        return []
    return sorted(rows, key=lambda e: e.created_at)


def resume_unfinished(tools: Toolbox, input_id: str, ctx: Ctx) -> tuple[list[OutboxEntry], list[ActionOutcome]] | None:
    """Resume, do not re-decide: run the stored Action of every unfinished (not done, not stuck) outbox row of this
    input; the first step not done runs next, a running external step goes to the stuck logic. The row skips only the
    autonomy test; execute() recomputes every check from the stored fields. None = nothing to resume."""
    rows = unfinished_rows(tools, input_id)
    if not rows:
        return None
    return rows, [execute(Action.model_validate_json(r.action_json), tools, ctx=ctx) for r in rows]


_EXTERNAL = frozenset({"send_reply", "send", "append_row", "owner_notify", "docs_append", "create_event",
                       "send_confirmation"})  # steps that touch the outside world: never repeated when left running
_VISIBLE = _EXTERNAL | {"cancel_event", "move_event"}  # also re-runnable (idempotent), but the owner must hear of them


def sweep_orphans(tools: Toolbox) -> int:
    """Rows left `running` by another (dead) process. An external step still running -> row failed + result.stuck,
    one audit row, ONE owner alert, never repeated. Otherwise the row stays resumable (poll re-runs the input).
    Idempotent: a stuck row is `failed`, so a second sweep skips it. Returns the number of rows marked stuck."""
    n = 0
    _reopen_claimed(tools)
    _alert_stranded_drafts(tools)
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
                    and any(s.state == "done" and s.name in _VISIBLE for s in row.steps)):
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
                    elif done & {"cancel_event", "move_event"}:
                        msg = (f"I was interrupted after the calendar was changed for {OT.esc(who, 120)} ({row.kind}), "
                               "but they have not been emailed. I will finish on the next poll if the email is still "
                               "unread, otherwise tell them yourself.")
                    elif "create_event" in done:
                        msg = (f"I was interrupted while booking ({row.kind}) for {OT.esc(who, 120)}. A calendar event exists. "
                               "I will send the confirmation automatically if I can resume; if this email is already read, "
                               "check the monitor page or Calendar before replying.")
                    else:
                        msg = (f"I was interrupted on {row.kind} for {OT.esc(who, 120)}: "
                               f"{', '.join(sorted(done & _VISIBLE))} already happened, the rest did not. "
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


def ran(tools: Toolbox, input_id: str) -> bool:
    """True when this input already did something (a done row, or a row with a step): its approval must not be reopened."""
    return any(e.status in ("done", "running") or e.steps for e in tools.store.outbox_for_input(input_id))


def _alert_stranded_drafts(tools: Toolbox) -> None:
    """A config draft approved but never applied (crash between claim and apply): tell the owner ONCE (kv guard).
    Never reopens or applies anything; resume-on-tap ('N 1') does that."""
    try:
        applied = {v.approval_id for v in tools.store.list_config_versions() if v.approval_id is not None}
        rows = tools.store.list_approvals("approved")  # "edited" = replaced by a newer draft, never applied
    except Exception:
        return
    now = tools.clock.now()
    for ap in rows:
        try:
            key = f"draft_stranded_alerted:{ap.id}"
            if (ap.kind != "config_draft" or ap.id in applied or ap.decided_at is None
                    or now - ap.decided_at < OUTBOX_LEASE or tools.store.kv_get(key)):
                continue
            # owner alerts still reach the owner while paused; raises on send failure -> key stays unset, next sweep
            # retries; "queued" (24h window) returns normally
            notify_owner(tools, f"Config draft #{ap.id} was approved but not applied (interrupted). "
                                f"Reply '{ap.id} 1' to finish applying it.",
                         origin="scheduler", purpose="alert", reason="stranded config draft")
            tools.store.kv_set(key, "1")
        except Exception:
            continue


def _reopen_claimed(tools: Toolbox) -> None:
    """exec-p3 2.2 step 9: an approval claimed (approved/edited) whose run never reached an outbox row (the process died
    in between) goes back to pending after the lease, so the owner's next tap runs it once."""
    now = tools.clock.now()
    for dec in ("approved", "edited"):
        try:
            rows = tools.store.list_approvals(dec)
        except Exception:
            return
        for ap in rows:
            try:
                if (ap.kind != "action" or not ap.action_json or ap.decided_at is None
                        or ap.executed_hash or now - ap.decided_at < OUTBOX_LEASE or ran(tools, f"approval:{ap.id}")):
                    continue
                if dec == "approved" and ApprovedAction.model_validate_json(ap.action_json).args is None:
                    continue  # "mark handled": nothing was meant to run
                if tools.store.reopen_approval(ap.id, dec):
                    audit(tools, InboundItem(id=ap.input_id or f"approval:{ap.id}", source="tool_output",
                                             subject="approval", received_at=now),
                          f"approval_reopened:{ap.id}", "", f"was {dec}, no run recorded", "claim without a run; reopened", ())
            except Exception:
                continue
