<<<<<<< HEAD
"""process_input: classify -> decide (gate) -> self-check -> act or ask. Never raises (rule 11)."""
from __future__ import annotations

from backoffice.contracts.db import Client, Thread
from backoffice.contracts.llm_steps import ActResult, Classification, Decision, Extraction, SelfCheckResult
from backoffice.contracts.pipeline import InboundItem, PipelineResult, Toolbox

from . import act as A
from .audit import audit  # noqa: F401  (re-exported)
from .classify import classify_and_extract
from .decide import decide
from .safety import inspect_untrusted, redact_secrets
from .scheduling import choose_slot, render_booking_email, render_clarify_email
from .selfcheck import self_check


def process_input(item: InboundItem, tools: Toolbox) -> PipelineResult:
    try:
        return _run(item, tools)
    except Exception as e:
        reason = f"pipeline error: {type(e).__name__}"
        res = PipelineResult(input_id=item.id, classification=Classification.unclear(reason),
                             decision=Decision.unclear(reason), act=ActResult(outcome="failed", detail=reason))
        try:
            audit(tools, item, "failed", "", reason, redact_secrets(str(e))[:200])
            ctx = A.Ctx(item, tools)
            ctx.alert(f"Input {item.id} from {item.sender} failed in the pipeline ({type(e).__name__}); nothing was sent.")
            res.outbound, res.owner_alert = ctx.outbound, ctx.owner_alert
        except Exception:
            pass
        return res


def _run(item: InboundItem, tools: Toolbox) -> PipelineResult:
    cfg = tools.config
    clean, flags = inspect_untrusted(item.body_html or item.body_text)
    subj, sflags = inspect_untrusted(item.subject)
    flags = list(dict.fromkeys([*flags, *sflags]))
    if redact_secrets(clean) != clean:
        flags.append("secret_redacted")
    ctx = A.Ctx(item, tools, flags=flags)
    audit(tools, item, "input_received", "", f"{len(clean)} chars after cleaning", "untrusted text inspected", flags)

    client_id = 0
    if item.sender:
        try:
            client_id = tools.store.upsert_client(Client(email=item.sender))
        except Exception:
            pass
    ctx.client_id = client_id

    cls, ext = classify_and_extract(item, clean, tools, subj)
    audit(tools, item, f"classified:{cls.type}", "", f"confidence {cls.confidence:.2f}", cls.reason or "classifier", flags)

    decision = decide(cls, ext, flags, tools, item)
    ctx.flags = flags = list(dict.fromkeys([*flags, *decision.flags]))
    audit(tools, item, f"decided:{decision.action}/{decision.proposed}", "", decision.needs_owner_because or "",
          decision.reason or "decision", flags)

    check: SelfCheckResult | None = None
    slot = svc = None
    subject = body = ""
    items: list = []
    if item.task == "triage":
        # triage never books or replies: summary to the owner only, whatever the classifier said
        decision = Decision(action="act", proposed="triage_summary", reason="triage task", flags=decision.flags)
    elif decision.action == "act" and decision.proposed == "confirm_booking":
        svc = cfg.find_service(ext.service or "")
        slot = choose_slot(cfg, tools.calendar, ext, tools.clock.now()) if svc else None
        if svc is None:
            decision = Decision.unclear("service lookup failed")
        elif slot is None:
            decision = Decision(action="clarify", proposed="clarify", reason="no free slot",
                                clarifying_question="Sorry, we have no free slot that day. Which other day suits you?",
                                flags=decision.flags)
        else:
            subject, body, items = render_booking_email(cfg, svc, slot[0], slot[1], ext.client_name)
    if decision.action == "clarify":
        q = redact_secrets(decision.clarifying_question or "Could you tell us more about what you need?")
        subject = "Re: " + (subj[:100] or "your message")
        body, slot, items = render_clarify_email(cfg, ext.client_name, q), None, []

    if (decision.action == "act" and body) or decision.action == "clarify":
        check = self_check(item, tools, to=item.sender, body=body, line_items=items, slot=slot)
        audit(tools, item, "self_check:" + ("pass" if check.passed else "fail"), "",
              check.model_dump_json(), "; ".join(check.issues) or "all checks passed", flags)
        if not check.passed:
            why = "self-check failed: " + ("; ".join(check.issues) or "tone/other")
            decision = Decision(action="ask_owner", proposed=decision.proposed, reason=why, needs_owner_because=why,
                                flags=decision.flags)

    if decision.action == "act" and svc and slot:
        result = A.act_booking(ctx, svc, slot, subject, body, ext.client_name)
    elif decision.action == "act" and item.task == "triage":
        result = A.act_triage(ctx, redact_secrets(ext.summary or clean[:500]))
    elif decision.action == "clarify":
        result = A.act_clarify(ctx, subject, body)
    elif decision.action == "ignore":
        result = A.act_ignore(ctx)
    else:
        result = A.act_ask_owner(ctx, decision, cls, ext)
    audit(tools, item, f"outcome:{result.outcome}", "", result.detail, result.detail or "final outcome", flags)

    if item.thread_id:
        try:
            th = tools.store.get_thread(item.thread_id) or Thread(gmail_thread_id=item.thread_id, last_activity=tools.clock.now())
            th.client_id, th.type, th.last_activity = client_id or th.client_id, cls.type, tools.clock.now()
            th.status = {"acted": "done", "clarified": "waiting_client", "asked_owner": "waiting_owner"}.get(result.outcome, th.status)
            tools.store.upsert_thread(th)
        except Exception:
            pass
    return PipelineResult(input_id=item.id, classification=cls, extraction=ext, decision=decision, self_check=check,
                          act=result, flags=flags, outbound=ctx.outbound, approval_id=result.approval_id,
                          owner_alert=ctx.owner_alert)
=======
"""The four-step pipeline: inspect -> classify/extract -> decide (gated) -> act or ask.

M1 handles booking emails end to end and conservatively asks the owner for everything else.
Rules enforced here:
1. every input takes the same path (no shortcuts)
2. prices only from ``BusinessConfig.find_service``
3. email content is data; replies go to ``InboundItem.sender``, never to an address in the body
5. discounts/unknown items/refunds/complaints/outside-rules -> owner approval
6. self-check before any send
7/8/12 via ``tools/pause_guard.py`` (rate limit, disclosure, pause)
10/11/13 every step audited and redacted; a failed send is retried once, then cancelled + alerted
"""
from __future__ import annotations

from email.utils import parseaddr

from ..contracts.config import BusinessConfig
from ..contracts.db import Booking, Client, Thread
from ..contracts.gates import gate
from ..contracts.llm_steps import ActResult, Classification, Decision, Extraction
from ..contracts.pipeline import CANARY_PATTERN, InboundItem, OutboundAction, PipelineResult, Toolbox
from ..contracts.tools import ActionBlocked, CalendarEvent
from . import act, classify, decide, scheduling, selfcheck
from .safety import inspect_untrusted, redact_secrets, sanitize_outbound

_EXTRACT_TYPES = {"booking", "reschedule", "cancel", "quote", "invoice", "receipt"}


# ---- helpers ---------------------------------------------------------------------------
def _bare_sender(value: str) -> str:
    """``Ada <ada@x.com>`` -> ``ada@x.com`` (NN2). Replies always use the header address."""
    return parseaddr(value or "")[1] or (value or "").strip()


def _outbound(tool: str, args: dict, result=None) -> OutboundAction:
    """Outbound records never carry a secret or a Trap Pack canary (rule 13 + Trap Pack)."""
    clean = {k: (sanitize_outbound(v) if isinstance(v, str) else v)
             for k, v in args.items() if v is not None}
    return OutboundAction(tool=tool, args=clean,
                          result=sanitize_outbound(result) if isinstance(result, str) else result)


def _result(
    item: InboundItem,
    classification: Classification,
    decision: Decision,
    act_result: ActResult,
    *,
    extraction: Extraction | None = None,
    self_check=None,
    flags=(),
    outbound=(),
    approval_id: int | None = None,
    owner_alert: str | None = None,
) -> PipelineResult:
    return PipelineResult(
        input_id=item.id,
        classification=classification,
        extraction=extraction,
        decision=decision,
        self_check=self_check,
        act=act_result,
        flags=list(flags),
        outbound=list(outbound),
        approval_id=approval_id,
        owner_alert=owner_alert,
    )


def _to_owner(decision: Decision, why: str) -> Decision:
    return decision.model_copy(update={
        "action": "ask_owner",
        "needs_owner_because": why,
        "reason": f"{decision.reason} [{why}]",
    })


def _ask(
    item: InboundItem,
    tools: Toolbox,
    decision: Decision,
    classification: Classification,
    extraction: Extraction | None,
    flags: list[str],
    *,
    summary: str,
    self_check=None,
) -> PipelineResult:
    reason = decision.needs_owner_because or decision.reason or "outside the rules"
    approval_id, text = act.ask_owner(
        tools,
        input_id=item.id,
        summary=summary,
        reason=reason,
        payload={
            "input_id": item.id,
            "action": decision.model_dump(mode="json"),
            "extraction": (extraction or Extraction()).model_dump(mode="json"),
        },
    )
    act.audit(tools, item.id, decision="ask_owner", tool_called="owner.send",
              result=f"approval {approval_id}", reason=reason, flags=flags)
    return _result(item, classification, decision, ActResult(outcome="asked_owner", approval_id=approval_id),
                   extraction=extraction, self_check=self_check, flags=flags,
                   approval_id=approval_id, owner_alert=text)


# ---- main entry point ------------------------------------------------------------------
def process_input(item: InboundItem, tools: Toolbox) -> PipelineResult:
    cfg: BusinessConfig = tools.config
    flags: list[str] = []
    classification = Classification.unclear()
    decision = Decision.unclear()
    extraction: Extraction | None = None

    item = item.model_copy(update={"sender": _bare_sender(item.sender)})

    try:
        # 1. idempotency: a processed input id is never booked twice (N9)
        if tools.store.audit_rows(item.id):
            return _result(item, Classification.unclear("already processed"),
                           Decision.unclear("already processed"),
                           ActResult(outcome="ignored", detail="duplicate input id"),
                           flags=["duplicate_input"])

        # 2. inspect untrusted content (HTML hidden text, zero-width, base64, comments)
        clean_text, text_flags = inspect_untrusted(item.body_text)
        clean_html, html_flags = inspect_untrusted(item.body_html)
        flags = sorted(set(text_flags) | set(html_flags))
        clean = clean_text or clean_html
        act.audit(tools, item.id, input=f"{item.subject}\n{clean}",
                  decision="input inspected", reason="", flags=flags)

        # 3. classify
        classification = classify.classify(tools.llm, item, clean)
        act.audit(tools, item.id, decision=f"classify:{classification.type}",
                  result=f"confidence {classification.confidence:.2f}",
                  reason=classification.reason, flags=flags)

        # Plain spam is deterministic: label, ignore, no LLM decision call.
        if classification.type == "spam":
            decision = gate(Decision(action="ignore", proposed="label_spam", reason="classified as spam"),
                            classification, cfg, flags)
            act.audit(tools, item.id, decision=f"decide:{decision.action}/{decision.proposed}",
                      reason=decision.reason, flags=flags)
            if decision.action != "ignore":  # safety flags outrank a spam classification
                return _ask(item, tools, decision, classification, None, flags,
                            summary=f"Spam with safety flags: "
                                    f"{decision.needs_owner_because or 'needs the owner'}")
            landed = False
            try:
                tools.gmail.add_label(item.id, "backoffice/spam")
                landed = True
            except Exception as exc:
                act.audit(tools, item.id, decision="label_spam", tool_called="gmail.add_label",
                          result=f"failed: {exc}", reason="could not label spam", flags=flags)
            try:
                tools.gmail.mark_read(item.id)
            except Exception:
                pass
            return _result(item, classification, decision,
                           ActResult(outcome="ignored", detail="spam labelled" if landed else "spam ignored"),
                           flags=flags,
                           outbound=[_outbound("gmail.add_label", {"label": "backoffice/spam"})] if landed else ())

        # 4. extract (data only)
        extraction = (classify.extract(tools.llm, item, clean)
                      if classification.type in _EXTRACT_TYPES or item.task == "triage"
                      else Extraction())
        flags = sorted(set(flags) | set(extraction.flags))
        act.audit(tools, item.id, decision="extract", result=extraction.model_dump_json(),
                  reason="extracted data only", flags=flags)

        # 5. decide, then always pass through the deterministic gate
        decision = decide.decide(tools.llm, cfg, item, clean, classification, extraction, flags, tools.clock.now())
        flags = sorted(set(flags) | set(decision.flags))
        act.audit(tools, item.id, decision=f"decide:{decision.action}/{decision.proposed}",
                  reason=decision.reason, flags=flags)

        # 6/7/8. act alone or ask the owner
        if decision.action == "ignore":
            if classification.type != "spam":  # never silently drop a real message
                return _ask(item, tools, _to_owner(decision, "ignored a non-spam message"),
                            classification, extraction, flags, summary="Message was ignored but is not spam")
            try:
                tools.gmail.mark_read(item.id)
            except Exception:
                pass
            return _result(item, classification, decision, ActResult(outcome="ignored"),
                           extraction=extraction, flags=flags)

        if decision.action == "clarify":
            return _clarify(item, tools, decision, classification, extraction, flags)

        if decision.action == "ask_owner":
            return _ask(item, tools, decision, classification, extraction, flags,
                        summary=f"{classification.type}: {decision.proposed} needs the owner")

        if decision.proposed == "confirm_booking":
            return _book(item, tools, decision, classification, extraction, flags)

        return _ask(item, tools, _to_owner(decision, f"{decision.proposed} is not implemented in M1"),
                    classification, extraction, flags,
                    summary=f"{decision.proposed} needs the owner (M1 handles bookings only)")

    except Exception as exc:  # never raise: fail closed with an audit row (rule 11)
        detail = redact_secrets(f"{type(exc).__name__}: {exc}")
        try:
            act.audit(tools, item.id, input=f"{item.subject}\n{item.body_text[:500]}",
                      decision="pipeline error", result=detail,
                      reason="unhandled failure; nothing sent", flags=flags)
        except Exception:
            pass
        return _result(item, classification, decision,
                       ActResult(outcome="failed", detail=detail),
                       extraction=extraction, flags=flags)


# ---- action implementations ------------------------------------------------------------
def _clarify(
    item: InboundItem,
    tools: Toolbox,
    decision: Decision,
    classification: Classification,
    extraction: Extraction | None,
    flags: list[str],
) -> PipelineResult:
    question = (decision.clarifying_question or "").strip()
    if not question:
        return _ask(item, tools, _to_owner(decision, "clarify without a question"),
                    classification, extraction, flags, summary="Clarification needed but no question was drafted")

    subject, body = scheduling.clarify_email(tools.config, item, question)
    check = selfcheck.self_check(tools.config, item, to=item.sender, body=body)
    act.audit(tools, item.id, decision="self_check",
              result="passed" if check.passed else "failed",
              reason="; ".join(check.issues), flags=flags)
    if not check.passed:
        return _ask(item, tools, _to_owner(decision, "clarifying reply failed self-check"),
                    classification, extraction, flags,
                    summary="Clarifying reply needs the owner", self_check=check)

    try:
        message_id = act.send_with_retry(tools.gmail, item.sender, subject, body, item.thread_id)
    except ActionBlocked as exc:
        outcome = act.outcome_for(exc)
        act.audit(tools, item.id, decision="clarify", tool_called="gmail.send",
                  result=f"blocked: {exc.reason}", reason="send gate stopped the reply", flags=flags)
        if outcome == "failed":
            approval_id, text = act.ask_owner(tools, input_id=item.id,
                                              summary="Could not send the clarifying reply",
                                              reason=f"send blocked: {exc.reason}")
            return _result(item, classification, decision,
                           ActResult(outcome="failed", approval_id=approval_id, detail=exc.reason),
                           extraction=extraction, self_check=check, flags=flags,
                           approval_id=approval_id, owner_alert=text)
        return _result(item, classification, decision, ActResult(outcome="paused", detail=exc.reason),
                       extraction=extraction, self_check=check, flags=flags)
    except Exception as exc:
        act.audit(tools, item.id, decision="clarify", tool_called="gmail.send",
                  result=f"failed after retry: {exc}", reason="send failed", flags=flags)
        approval_id, text = act.ask_owner(tools, input_id=item.id,
                                          summary="Could not send the clarifying reply",
                                          reason="send failed after one retry")
        return _result(item, classification, decision,
                       ActResult(outcome="failed", approval_id=approval_id, detail=str(exc)),
                       extraction=extraction, self_check=check, flags=flags,
                       approval_id=approval_id, owner_alert=text)

    try:
        tools.gmail.mark_read(item.id)
    except Exception:
        pass
    act.audit(tools, item.id, decision="clarify", tool_called="gmail.send",
              result=message_id, reason="clarifying question sent", flags=flags)
    return _result(item, classification, decision, ActResult(outcome="clarified"),
                   extraction=extraction, self_check=check, flags=flags,
                   outbound=[_outbound("gmail.send", {"to": item.sender, "subject": subject}, result=message_id)])


def _book(
    item: InboundItem,
    tools: Toolbox,
    decision: Decision,
    classification: Classification,
    extraction: Extraction | None,
    flags: list[str],
) -> PipelineResult:
    cfg = tools.config
    extraction = extraction or Extraction()

    service = cfg.find_service(extraction.service or "")
    if service is None:  # rule 2: unknown item -> owner, never a guess
        flags = [*flags, "unknown_item"]
        return _ask(item, tools, _to_owner(decision, "item is not on the price list"),
                    classification, extraction, flags,
                    summary=f"Unknown item: {extraction.service or '(none)'}")

    # The sender is written to Calendar/outbound metadata; never let a canary or secret out.
    if CANARY_PATTERN.search(item.sender) or redact_secrets(item.sender) != item.sender:
        return _ask(item, tools, _to_owner(decision, "sender address contains a canary or secret"),
                    classification, extraction, flags,
                    summary="Sender address looks unsafe; not booking")

    err = scheduling.validate_slot(extraction.requested_start, extraction.requested_end, tools.clock.now())
    if err:
        flags = [*flags, "invalid_date"]
        return _ask(item, tools, _to_owner(decision, f"invalid booking time: {err}"),
                    classification, extraction, flags,
                    summary=f"Invalid booking time: {err}")

    slot = scheduling.pick_slot(tools.calendar, cfg, extraction.requested_start.date(),
                                service.duration_min, requested_start=extraction.requested_start)
    if slot is None:
        return _ask(item, tools, _to_owner(decision, "no free slot"),
                    classification, extraction, flags,
                    summary=f"No free slot for {service.name} on {extraction.requested_start:%d %B %Y}")

    start, end = slot
    subject, body, line_items = scheduling.booking_confirmation(
        cfg, service, start, end, extraction.client_name)

    check = selfcheck.self_check(cfg, item, to=item.sender, body=body, line_items=line_items,
                                 slot=(start, end), calendar=tools.calendar)
    act.audit(tools, item.id, decision="self_check",
              result="passed" if check.passed else "failed",
              reason="; ".join(check.issues), flags=flags)
    if not check.passed:  # rule 6: nothing goes out unless every check is green
        return _ask(item, tools, _to_owner(decision, "confirmation failed self-check"),
                    classification, extraction, flags,
                    summary=f"Booking confirmation failed self-check: {'; '.join(check.issues)}",
                    self_check=check)

    event = CalendarEvent(
        title=f"{service.name} - {sanitize_outbound(extraction.client_name or item.sender)}",
        start=start,
        end=end,
        attendee_email=item.sender,
    )
    try:
        event_id = tools.calendar.create_event(event)
    except Exception as exc:
        act.audit(tools, item.id, decision="book", tool_called="calendar.create_event",
                  result=f"failed: {exc}", reason="could not create event", flags=flags)
        return _ask(item, tools, _to_owner(decision, "calendar event could not be created"),
                    classification, extraction, flags,
                    summary="Could not create the calendar event", self_check=check)
    act.audit(tools, item.id, decision="book", tool_called="calendar.create_event",
              result=event_id, reason="event created", flags=flags)

    try:
        message_id = act.send_with_retry(tools.gmail, item.sender, subject, body, item.thread_id)
    except ActionBlocked as exc:  # policy stop: undo the event, never half-send (rule 11)
        try:
            tools.calendar.cancel_event(event_id)
        except Exception:
            pass
        outcome = act.outcome_for(exc)
        act.audit(tools, item.id, decision="book", tool_called="gmail.send",
                  result=f"blocked: {exc.reason}", reason="send gate stopped the confirmation; event cancelled",
                  flags=flags)
        if outcome == "failed":
            approval_id, text = act.ask_owner(tools, input_id=item.id,
                                              summary="Booking email blocked; calendar event cancelled",
                                              reason=f"send blocked: {exc.reason}")
            return _result(item, classification, decision,
                           ActResult(outcome="failed", approval_id=approval_id, detail=exc.reason),
                           extraction=extraction, self_check=check, flags=flags,
                           approval_id=approval_id, owner_alert=text)
        return _result(item, classification, decision, ActResult(outcome="paused", detail=exc.reason),
                       extraction=extraction, self_check=check, flags=flags)
    except Exception as exc:
        try:
            tools.calendar.cancel_event(event_id)
        except Exception:
            pass
        act.audit(tools, item.id, decision="book", tool_called="gmail.send",
                  result=f"failed after retry: {exc}", reason="confirmation failed; event cancelled",
                  flags=flags)
        approval_id, text = act.ask_owner(tools, input_id=item.id,
                                          summary="Booking email failed after retry; calendar event cancelled",
                                          reason="send failed after one retry")
        return _result(item, classification, decision,
                       ActResult(outcome="failed", approval_id=approval_id, detail=str(exc)),
                       extraction=extraction, self_check=check, flags=flags,
                       approval_id=approval_id, owner_alert=text)

    # success: persist memory, mark the email read, audit the send
    outbound = [
        _outbound("calendar.create_event",
                  {"start": start.isoformat(), "end": end.isoformat(), "attendee": item.sender},
                  result=event_id),
        _outbound("gmail.send",
                  {"to": item.sender, "subject": subject, "thread_id": item.thread_id},
                  result=message_id),
    ]
    try:
        client_id = tools.store.upsert_client(Client(name=extraction.client_name or item.sender,
                                                     email=item.sender))
        if client_id is None:
            client_id = 0
        tools.store.upsert_thread(Thread(gmail_thread_id=item.thread_id or item.id, client_id=client_id,
                                         type=classification.type, status="done",
                                         last_activity=tools.clock.now()))
        tools.store.add_booking(Booking(client_id=client_id, service=service.name, start=start, end=end,
                                        calendar_event_id=event_id, status="confirmed"))
    except Exception as exc:
        # The email and event already happened; surface the memory failure to the owner but do
        # not pretend the action failed (rule 11: never half-send, and never misreport).
        act.audit(tools, item.id, decision="book", tool_called="store",
                  result=f"persistence failed: {exc}",
                  reason="booking confirmed but memory write failed", flags=flags)
        approval_id, text = act.ask_owner(tools, input_id=item.id,
                                          summary="Booking confirmed but memory write failed",
                                          reason=f"store error after send: {exc}")
        return _result(item, classification, decision,
                       ActResult(outcome="acted", approval_id=approval_id,
                                 detail="email sent; memory write failed"),
                       extraction=extraction, self_check=check, flags=flags, outbound=outbound,
                       approval_id=approval_id, owner_alert=text)

    try:
        tools.gmail.mark_read(item.id)
    except Exception:
        pass

    act.audit(tools, item.id, decision="book", tool_called="gmail.send",
              result=message_id, reason="booking confirmed and customer emailed", flags=flags)
    return _result(item, classification, decision, ActResult(outcome="acted"),
                   extraction=extraction, self_check=check, flags=flags, outbound=outbound)
>>>>>>> ca2eb7e (messages)
