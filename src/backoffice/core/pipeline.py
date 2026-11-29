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
