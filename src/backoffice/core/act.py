<<<<<<< HEAD
"""Step 4: act or ask the owner. Every tool call is audited. Retry once, then alert; never half-send."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from backoffice.contracts.config import Service
from backoffice.contracts.db import Approval, Booking
from backoffice.contracts.llm_steps import ActResult, Classification, Decision, Extraction
from backoffice.contracts.pipeline import CANARY_PATTERN, InboundItem, OutboundAction, Toolbox
from backoffice.contracts.tools import ActionBlocked, CalendarEvent

from .audit import audit
from .safety import redact_secrets
from .scheduling import clean_name


def safe_text(text: str) -> str:
    """Owner-bound text: secrets redacted, canary tokens masked."""
    return CANARY_PATTERN.sub("[canary]", redact_secrets(text))


@dataclass
class Ctx:
    item: InboundItem
    tools: Toolbox
    flags: list[str] = field(default_factory=list)
    client_id: int = 0
    outbound: list[OutboundAction] = field(default_factory=list)
    owner_alert: str | None = None

    def call(self, name: str, fn: Callable[[], Any], args: dict, reason: str) -> Any:
        try:
            res = fn()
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

    def alert(self, text: str) -> None:
        text = safe_text(text)
        self.owner_alert = text
        try:
            self.call("owner.send", lambda: self.tools.owner.send_to_owner(text), {"text": text}, "owner alert")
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
                client_name: str | None) -> ActResult:
    t, it = ctx.tools, ctx.item
    ev = CalendarEvent(title=f"{svc.name} - {clean_name(client_name)}", start=slot[0], end=slot[1])
    try:
        eid = ctx.retry("calendar.create_event", lambda: t.calendar.create_event(ev),
                        {"event": ev.model_dump(mode="json")}, "book the slot")
    except ActionBlocked as b:
        if b.reason == "paused":
            return ActResult(outcome="paused", detail="paused; mail left unread for retry after Resume")
        ctx.alert(f"Booking for {it.sender} failed: {b.reason}")
        return ActResult(outcome="failed", detail=b.reason)
    except Exception as e:
        ctx.alert(f"Booking for {it.sender} failed: calendar error ({type(e).__name__}). Nothing was sent.")
        return ActResult(outcome="failed", detail="calendar error")

    try:
        _send(ctx, subject, body, "confirmation email")
    except Exception as e:
        paused = isinstance(e, ActionBlocked) and e.reason == "paused"
        rolled = _rollback(ctx, eid) or _rollback(ctx, eid)  # one retry
        if paused and rolled:
            return ActResult(outcome="paused", detail="paused before send; event rolled back")
        if paused:  # "failed" so poll_once does not reprocess and double-book on Resume
            ctx.alert(f"Paused mid-booking for {it.sender}: calendar event {eid} could not be cancelled. Please remove it.")
            return ActResult(outcome="failed", detail="paused; rollback failed")
        why = e.reason if isinstance(e, ActionBlocked) else "send failed twice"
        ctx.alert(f"Confirmation to {it.sender} could not be sent ({why}). "
                  + ("The calendar event was cancelled." if rolled else f"WARNING: calendar event {eid} is still on the calendar."))
        return ActResult(outcome="failed", detail=why)

    _label(ctx, "backoffice/booking")
    _mark_read(ctx)
    try:
        t.store.add_booking(Booking(client_id=ctx.client_id, service=svc.name, start=slot[0], end=slot[1],
                                    calendar_event_id=str(eid)))
        audit(t, it, "tool_call", "store.add_booking", "ok", "record booking", ctx.flags)
    except Exception as e:
        audit(t, it, "tool_error", "store.add_booking", str(e), "record booking", ctx.flags)
        ctx.alert(f"Booking for {it.sender} was made and emailed but could not be recorded (event {eid}).")
    return ActResult(outcome="acted", detail=f"booked {svc.name}")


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
        if b.reason == "paused":
            return ActResult(outcome="paused", detail="paused")
        ctx.alert(f"Question to {ctx.item.sender} blocked: {b.reason}")
        return ActResult(outcome="failed", detail=b.reason)
    except Exception:
        ctx.alert(f"Question to {ctx.item.sender} could not be sent after one retry.")
        return ActResult(outcome="failed", detail="send failed twice")
    _mark_read(ctx)
    return ActResult(outcome="clarified", detail="asked one question")


def act_ask_owner(ctx: Ctx, decision: Decision, cls: Classification, ext: Extraction | None) -> ActResult:
    t, it = ctx.tools, ctx.item
    why = decision.needs_owner_because or decision.reason
    summary = safe_text(f"{cls.type} from {it.sender}: {it.subject[:80]} - {why}")
    try:
        aid = t.store.add_approval(Approval(
            kind="action", action_proposed=summary, reason=safe_text(decision.reason or why),
            payload={"proposed": decision.proposed, "sender": it.sender, "thread_id": it.thread_id,
                     "type": cls.type, "flags": list(ctx.flags)},
            input_id=it.id, created_at=t.clock.now()))
    except Exception as e:
        audit(t, it, "tool_error", "store.add_approval", str(e), "create approval", ctx.flags)
        ctx.alert(f"Could not record an approval for {it.sender}: {why}")
        return ActResult(outcome="failed", detail="approval not stored")
    audit(t, it, "tool_call", "store.add_approval", f"approval {aid}", why, ctx.flags)
    ctx.alert(f"{summary}\nApproval {aid}: reply '{aid} 1' Approve, '{aid} 2' Edit, '{aid} 3' Reject.")
    _label(ctx, "backoffice/needs-owner")
    return ActResult(outcome="asked_owner", approval_id=aid, detail=why)


def act_ignore(ctx: Ctx) -> ActResult:
    _label(ctx, "backoffice/spam")
    return ActResult(outcome="ignored", detail="spam labelled, no reply")


def act_triage(ctx: Ctx, summary: str) -> ActResult:
    ctx.alert(f"Triage for {ctx.item.source} {ctx.item.id}: {summary[:600]}")
    return ActResult(outcome="acted", detail="triage summary sent to owner")
=======
"""Step 4 primitives: audit rows, owner approvals/alerts, retrying sends.

Every effect is preceded by an approval (when required) and followed by an audit row. A send
is retried exactly once; ``ActionBlocked`` is never retried because it is a policy stop, not
a transient failure.
"""
from __future__ import annotations

from typing import Any, Iterable

from ..contracts.db import Approval, AuditRow
from ..contracts.pipeline import Toolbox
from ..contracts.tools import ActionBlocked, MailClient
from .safety import redact_secrets, sanitize_outbound


def _scrub(value):
    """Recursively remove secrets and canaries from a value stored for the owner."""
    if isinstance(value, str):
        return sanitize_outbound(value)
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(v) for v in value]
    return value


def audit(
    tools: Toolbox,
    input_id: str,
    *,
    input: str = "",
    decision: str = "",
    tool_called: str = "",
    result: str = "",
    reason: str = "",
    flags: Iterable[str] = (),
) -> None:
    """Write one redacted audit row (rules 10, 13). Core redacts; the Store redacts again."""
    tools.store.append_audit(AuditRow(
        time=tools.clock.now(),
        input_id=input_id,
        input=redact_secrets(input),
        decision=redact_secrets(decision),
        tool_called=redact_secrets(tool_called),
        result=redact_secrets(str(result)),
        reason=redact_secrets(reason),
        flags=list(flags),
    ))


def ask_owner(
    tools: Toolbox,
    *,
    input_id: str,
    summary: str,
    reason: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, str]:
    """Create a pending approval and tell the owner. Returns ``(approval_id, message_text)``."""
    summary, reason = sanitize_outbound(summary), sanitize_outbound(reason)
    approval_id = tools.store.add_approval(Approval(
        kind="action",
        action_proposed=summary,
        payload=_scrub(payload or {}),
        reason=reason,
        input_id=input_id,
        created_at=tools.clock.now(),
    ))
    text = sanitize_outbound(
        f"Approval #{approval_id}: {summary}\nWhy: {reason}\n1 Approve · 2 Edit · 3 Reject")
    try:
        tools.owner.send_to_owner(text)
    except Exception:
        # OwnerChannel contract: a Twilio/24h-window failure queues the message, never raises.
        # If an implementation still raises, the approval is already stored so nothing is lost.
        pass
    return approval_id, text


def send_with_retry(
    mail: MailClient,
    to: str,
    subject: str,
    body: str,
    thread_id: str | None = None,
) -> str:
    """Send once; retry a transient failure exactly once (rule 11)."""
    try:
        return mail.send(to, subject, body, thread_id)
    except ActionBlocked:
        raise
    except Exception:
        return mail.send(to, subject, body, thread_id)


def outcome_for(exc: ActionBlocked) -> str:
    return "paused" if exc.reason == "paused" else "failed"
>>>>>>> ca2eb7e (messages)
