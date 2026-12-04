"""process_input: classify -> decide (gate) -> self-check -> act or ask. Never raises (rule 11)."""
from __future__ import annotations

import re

from backoffice.contracts.db import Client, Thread
from backoffice.contracts.gates import blocked_by
from backoffice.contracts.llm_steps import ActResult, Classification, Decision, Extraction, SelfCheckResult
from backoffice.contracts.pipeline import InboundItem, PipelineResult, Toolbox
from backoffice.contracts.tools import ActionBlocked

from . import act as A
from . import records as R
from .attachments import attachment_text
from .audit import audit  # noqa: F401  (re-exported)
from .blocked import blocked_text, calendar_hold
from .classify import classify_and_extract
from .decide import decide
from .safety import inspect_untrusted, redact_secrets
from . import multi as M
from .scheduling import (choose_slot, is_day_only, local, render_booking_email, render_clarify_email,
                         render_holding_email, render_offer_question, time_slots)
from .executor import question_verdict, resume_unfinished, run_self_check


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
            ctx.alert(f"Input {item.id} from {ctx.who} failed in the pipeline ({type(e).__name__}); nothing was sent.",
                      "Something failed")
            res.outbound, res.owner_alert = ctx.outbound, ctx.owner_alert
        except Exception:
            pass
        return res


def _resume(item: InboundItem, tools: Toolbox) -> PipelineResult | None:
    """Resume, don't re-decide: an unfinished outbox row for this input already holds the decided Action. Re-running
    classify/decide would see our own calendar event as a taken slot. No LLM call. None = nothing to resume."""
    ctx = A.Ctx(item, tools, verdict=Decision(action="act", proposed="none", reason="resume"))  # labels follow the stored run
    got = resume_unfinished(tools, item.id, ctx)
    if got is None:
        return None
    rows, outs = got
    ok = all(o.status == "done" for o in outs)
    if ok and any(r.kind == "book" for r in rows):
        try:
            A._label(ctx, "backoffice/booking")
            A._mark_handled(ctx)
        except Exception:
            pass
    detail = "resumed interrupted run: " + ", ".join(f"{r.kind}:{o.status}" for r, o in zip(rows, outs))
    retry = any(o.status == "refused" and o.reasons[:1] in (["in_progress"], ["paused"], ["rate_limited"]) for o in outs)
    result = ActResult(outcome="acted" if ok else "paused" if retry else "failed", detail=detail)  # paused = next poll retries
    audit(tools, item, f"outcome:{result.outcome}", "", detail, "resumed from the outbox; no re-decision", ())
    return PipelineResult(input_id=item.id, classification=Classification.unclear("resumed"),
                          decision=Decision.unclear("resumed"), act=result, outbound=ctx.outbound,
                          owner_alert=ctx.owner_alert)


def _run(item: InboundItem, tools: Toolbox) -> PipelineResult:
    if (resumed := _resume(item, tools)) is not None:
        return resumed
    cfg = tools.config
    clean, flags = inspect_untrusted(item.body_html or item.body_text)
    subj, sflags = inspect_untrusted(item.subject)
    flags = list(dict.fromkeys([*flags, *sflags]))
    if redact_secrets(clean) != clean:
        flags.append("secret_redacted")
    atext, aflags, images = attachment_text(item)  # untrusted DATA: quoted in the prompt only
    flags.extend(f for f in aflags if f not in flags)
    ctx = A.Ctx(item, tools, flags=flags)
    history, hflags, hfail = _history(item, tools)
    flags.extend(f for f in hflags if f not in flags)
    audit(tools, item, "input_received", "", f"{len(clean)} chars after cleaning; history: {len(history)} msgs",
          "untrusted text inspected", flags)
    if "hidden_text" in flags:
        audit(tools, item, "hidden_text_detected", "", "hidden content ignored", "hidden text in email; treated as data", flags)
    if hfail:
        audit(tools, item, "history_unavailable", "gmail.get_thread", hfail, "continuing without history", flags)

    client_id = 0
    blocked = blocked_by(item.sender, cfg) if item.source == "email" else ""
    if item.sender and not blocked:  # a blocked sender gets no client row
        try:
            client_id = tools.store.upsert_client(Client(email=item.sender))
        except Exception:
            pass
    ctx.client_id = client_id

    cls, ext = classify_and_extract(item, clean, tools, subj, history, atext, images, client_id, flags)
    audit(tools, item, f"classified:{cls.type}", "", f"confidence {cls.confidence:.2f}", cls.reason or "classifier", flags)
    if blocked:  # exec-p4: no-reply / owner blocklist. Only an invoice or receipt may still be logged (never a reply)
        audit(tools, item, "blocked_sender", "", f"domain {item.sender.rsplit('@', 1)[-1][:80]}", blocked, flags)
        if cls.type not in ("invoice", "receipt"):
            return _blocked(ctx, item, tools, cls, ext, blocked, flags)
    if "hidden_text" in flags and cls.type != "spam" and not blocked:  # alert after classification; spam is not worth an owner ping
        ctx.alert(f"Input {item.id} from {ctx.who} contained hidden text. I ignored it.", "Suspicious email")

    if cls.type in ("invoice", "receipt") and R.PAY_RX.search(clean + "\n" + atext) and "payment_detail_change" not in flags:
        flags.append("payment_detail_change")  # backstop: never trust the LLM alone for this (rule 4)
    th0 = _thread(item, tools)
    stopped = _stop_on_no(ctx, item, tools, cls, th0)
    if stopped is not None:
        return stopped
    if not ext.service and th0 is not None and th0.offered_slots and th0.offered_service:
        ext = ext.model_copy(update={"service": th0.offered_service})  # our stored value, not the email's

    any_pick = multi_fell = False
    if item.task != "triage" and not blocked and M.is_multi(ext):
        cls = M.whole_hold_cls(cls, ext)  # a complaint/refund in any ask: the whole email takes the holding path below
        if cls.type not in ("complaint", "refund") and (multi := M.run(ctx, item, tools, cls, ext, flags, th0, clean, subj,
                                                                         client_id)) is not None:
            return multi
        multi_fell = cls.type not in ("complaint", "refund")  # several asks that cannot be split: never decide on one only
    elif len(ext.asks) == 1:  # one ask: today's path with the top-level fields, plus the two Ask-only facts
        if ext.asks[0].accepts_any_offered and ext.requested_start is None:
            ext, any_pick = M.resolve_any(tools, th0, ext)
    decision = decide(cls, ext, flags, tools, item)
    if multi_fell and decision.action != "ask_owner":  # B2: the other asks would be dropped silently
        why = "several requests in one email that I could not handle separately"
        decision = Decision(action="ask_owner", proposed="none", reason=why, needs_owner_because=why, flags=decision.flags)
    if (len(ext.asks) == 1 and decision.action == "act" and decision.proposed == "confirm_booking"
            and M.party(ext.asks[0].party_size) > 1):
        why = f"booking for {M.party(ext.asks[0].party_size)} people"
        decision = Decision(action="ask_owner", proposed="confirm_booking", reason=why, needs_owner_because=why,
                            flags=decision.flags)
    if (decision.action == "clarify" and item.task != "triage" and th0 is not None and th0.clarify_count >= 2
            and not _counted(tools, item)):  # a replay of the 2nd clarify is not a 3rd
        why = "can't pin down a time after 2 tries"  # rule 7 spirit: at most 2 clarify emails, then the owner decides
        decision = Decision(action="ask_owner", proposed="none", reason=why, needs_owner_because=why, flags=decision.flags)
    if blocked and not (decision.action == "act" and decision.proposed == "log_document"):
        return _blocked(ctx, item, tools, cls, ext, blocked, flags)  # no card, no reply for anything but a logged document
    pend = _pending_for_thread(item, tools) if item.task != "triage" else None
    rec_kind = decision.action == "act" and decision.proposed in R.KINDS - {"log_document"}
    if pend is not None and (decision.proposed == "confirm_booking" or decision.action == "clarify" or rec_kind):
        # the thread already waits on the owner: no customer email, no event; the owner sees the follow-up
        why = f"follow-up in a thread already waiting on your approval #{pend}"
        decision = Decision(action="ask_owner", proposed=decision.proposed if rec_kind else "confirm_booking",
                            reason=why, needs_owner_because=why, flags=decision.flags)
    if (decision.action == "act" and decision.proposed == "confirm_booking" and item.task != "triage"
            and th0 is not None and th0.offered_booking_id):
        decision = decision.model_copy(update={"proposed": "reschedule"})  # reply in a reschedule thread: never a 2nd booking
    ctx.flags = flags = list(dict.fromkeys([*flags, *decision.flags]))
    ctx.verdict = decision  # the executor re-tests this against live acts_alone; no caller flag can grant autonomy
    audit(tools, item, f"decided:{decision.action}/{decision.proposed}", "", decision.needs_owner_because or "",
          decision.reason or "decision", flags)

    check: SelfCheckResult | None = None
    slot = svc = picked = None
    offer: list = []
    subject = body = ""
    items: list = []
    result = rec = None
    extra: dict | None = None
    offered_booking: int | None = None
    proposed0 = decision.proposed
    if item.task == "triage":
        # triage never books or replies: summary to the owner only, whatever the classifier said
        decision = Decision(action="act", proposed="triage_summary", reason="triage task", flags=decision.flags)
    else:
        try:
            if decision.action == "act" and decision.proposed in R.KINDS:
                rec = R.handle(ctx, cls, ext, decision)
                decision, check, picked, extra = rec.decision, rec.check, rec.picked, rec.extra
                ctx.verdict = decision
                offer, svc, offered_booking, result = rec.offer, rec.svc, rec.booking_id, rec.result
            elif decision.action == "act" and decision.proposed == "confirm_booking":
                svc = cfg.find_service(ext.service or "")
                slot = choose_slot(cfg, tools.calendar, ext, tools.clock.now()) if svc else None
                if svc is None:
                    decision = Decision.unclear("service lookup failed")
                elif slot is None and ext.requested_start is not None and not is_day_only(cfg, ext.requested_start):
                    q, offer = render_offer_question(cfg, tools.calendar, svc, local(cfg, ext.requested_start), tools.clock.now())
                    decision = Decision(action="clarify", proposed="clarify", reason="requested time taken", clarifying_question=q,
                                        flags=decision.flags)
                elif slot is None:
                    decision = Decision(action="clarify", proposed="clarify", reason="no free slot",
                                        clarifying_question="Sorry, we have no free slot that day. Which other day suits you?",
                                        flags=decision.flags)
                elif not any_pick and _is_pick(item, tools, svc, ext, slot):
                    picked, why = slot[0], "customer picked an offered slot"
                    audit(tools, item, "slot_pick_matched", "", slot[0].isoformat(), why, flags)
                    bid = th0.offered_booking_id if th0 else None  # the offer was for moving this booking
                    decision = Decision(action="ask_owner", proposed="reschedule" if bid else "confirm_booking", reason=why,
                                        needs_owner_because=why, flags=decision.flags)
                    extra = {"booking_id": bid} if bid else None
                    slot = None
                else:
                    subject, body, items = render_booking_email(cfg, svc, slot[0], slot[1], ext.client_name)
        except ActionBlocked as b:
            if not calendar_hold(b.reason):
                raise
            decision = _held_decision(b, decision, proposed0)
            extra = {"booking_id": th0.offered_booking_id} if proposed0 == "reschedule" and th0 and th0.offered_booking_id else None
            rec = svc = slot = picked = result = check = None
            offer, offered_booking = [], None
            subject = body = ""
            items = []
    ctx.verdict = decision
    time_offer = False
    if decision.action == "clarify" and decision.reason == "time missing or outside hours" and not offer and ext.requested_start:
        try:  # the time question's slots are remembered, so "anytime" can pick one later (exec-p5)
            svc = svc or cfg.find_service(ext.service or "")
            s0 = local(cfg, ext.requested_start)
            offer = time_slots(cfg, tools.calendar, svc, s0.replace(hour=0, minute=0, second=0, microsecond=0)
                               if is_day_only(cfg, ext.requested_start) else s0, tools.clock.now()) if svc else []
            time_offer = bool(offer)
        except Exception:
            offer = []
    if decision.action == "clarify":
        q = redact_secrets(decision.clarifying_question or "Could you tell us more about what you need?")
        subject = "Re: " + (subj[:100] or "your message")
        body, slot, items = render_clarify_email(cfg, ext.client_name, q), None, []

    if result is None and ((decision.action == "act" and body) or decision.action == "clarify"):
        check = run_self_check(item, tools, to=item.sender, body=body, line_items=items, slot=slot, flags=flags)
        if not check.passed:
            why = "self-check failed: " + ("; ".join(check.issues) or "tone/other")
            decision = Decision(action="ask_owner", proposed=decision.proposed, reason=why, needs_owner_because=why,
                                flags=decision.flags)
            ctx.verdict = decision

    if result is not None:
        pass  # a records handler already acted (and audited each tool call)
    elif decision.action == "act" and svc and slot:
        try:
            result = A.act_booking(ctx, svc, slot, subject, body, ext.client_name, items=items)
        except ActionBlocked as b:  # calendar switched off between the free-slot check and the booking: nothing was written
            if not calendar_hold(b.reason):
                raise
            decision = _held_decision(b, decision, proposed0)
            ctx.verdict = decision
            result = A.act_ask_owner(ctx, decision, cls, ext, subj, clean)
    elif decision.action == "act" and item.task == "triage":
        result = A.act_triage(ctx, ext.summary or clean[:500])
    elif decision.action == "clarify":
        result = A.act_clarify(ctx, subject, body)
    elif decision.action == "ignore":
        result = A.act_ignore(ctx)
    else:
        if (decision.action == "ask_owner" and decision.proposed == "holding_reply"
                and "unverified_sender" not in flags):  # a holding mail to a spoofed address would be backscatter (D6)
            _holding(ctx, item, tools, ext, client_id)
        result = A.act_ask_owner(ctx, decision, cls, ext, subj, clean, picked=picked, extra=extra)
    audit(tools, item, f"outcome:{result.outcome}", "", result.detail, result.detail or "final outcome", flags)

    if item.thread_id:
        try:
            th = tools.store.get_thread(item.thread_id) or Thread(gmail_thread_id=item.thread_id, last_activity=tools.clock.now())
            th.client_id, th.type, th.last_activity = client_id or th.client_id, cls.type, tools.clock.now()
            th.offered_slots, th.offered_service = (offer, svc.name) if result.outcome == "clarified" and offer and svc else ([], "")
            th.offered_booking_id = offered_booking if th.offered_slots else None
            _offer_kind(tools, item, "time" if time_offer else "taken", bool(th.offered_slots))
            if result.outcome == "clarified" and _count_once(tools, item):
                th.clarify_count += 1
            th.status = {"acted": "done", "clarified": "waiting_client", "asked_owner": "waiting_owner"}.get(result.outcome, th.status)
            if th.status == "done":
                th.clarify_count = 0  # a finished conversation starts the 2-clarify allowance afresh
            tools.store.upsert_thread(th)
        except Exception:
            pass
    return PipelineResult(input_id=item.id, classification=cls, extraction=ext, decision=decision, self_check=check,
                          act=result, flags=flags, outbound=ctx.outbound, approval_id=result.approval_id,
                          owner_alert=ctx.owner_alert)


def _blocked(ctx: A.Ctx, item: InboundItem, tools: Toolbox, cls: Classification, ext: Extraction, why: str,
             flags: list) -> PipelineResult:
    decision = Decision(action="ignore", proposed="none", reason=f"blocked sender: {why}", flags=[])
    ctx.verdict = decision  # authorises the reversible label exactly like act_ignore
    result = A.act_blocked(ctx, why)
    audit(tools, item, f"outcome:{result.outcome}", "", result.detail, "blocked sender: nothing sent, no owner card", flags)
    return PipelineResult(input_id=item.id, classification=cls, extraction=ext, decision=decision, act=result,
                          flags=flags, outbound=ctx.outbound, owner_alert=ctx.owner_alert)


def _held_decision(b: ActionBlocked, decision: Decision, proposed: str) -> Decision:
    """Calendar switched off / not connected: free times cannot be checked, so the owner decides (rule 5)."""
    why = blocked_text(b.reason)
    tail = {"cancel_booking": " I could not cancel it. Cancel it yourself or switch Calendar on and ask the customer to resend.",
            "send_quote": " This is yours to decide.",
            "log_document": " This is yours to decide.",
            "answer_question": " This is yours to decide.",
            "label_spam": " This is yours to decide.",
            "reschedule": " I cannot check free times, so this is yours to decide.",
            "confirm_booking": " I cannot check free times, so this is yours to decide.",
            }.get(proposed, " I cannot check free times, so this is yours to decide.")
    return Decision(action="ask_owner", proposed=proposed, reason=f"held: {why}",
                    needs_owner_because=why + tail,
                    flags=decision.flags)


def _thread(item: InboundItem, tools: Toolbox):
    try:
        return tools.store.get_thread(item.thread_id) if item.thread_id else None
    except Exception:
        return None


_STOP_TYPES = {"question", "unclear", "quote", "booking", "spam"}  # a refusal can carry these; a cancel/complaint cannot


def _stop_on_no(ctx: A.Ctx, item: InboundItem, tools: Toolbox, cls: Classification,
                th0: Thread | None) -> PipelineResult | None:
    """Rule 7: a clear refusal in a chased thread stops it. No reply, no self-check (nothing is sent).
    Outside a chase this returns None and normal handling continues (a false positive only stops chasing).
    A decline must never swallow a real request: cancel/reschedule/complaint/refund/invoice/receipt keep
    their normal path even when the classifier also set `declined`."""
    if item.task == "triage" or not cls.declined or th0 is None or cls.type not in _STOP_TYPES:
        return None
    try:
        quotes = tools.store.list_quotes()
    except Exception:
        if th0.follow_ups_sent <= 0:  # cannot verify chase context: keep normal handling
            return None
        quotes = []
    chased = th0.follow_ups_sent > 0 or (th0.id is not None and any(
        q.thread_id == th0.id and q.status == "sent" for q in quotes))
    if not chased:
        return None
    why = "customer declined the follow-up / asked not to be contacted"
    th0.client_said_no, th0.status, th0.last_activity = True, "stopped", tools.clock.now()
    try:
        tools.store.upsert_thread(th0)  # keep stopped even if a later row write fails
    except Exception:
        pass
    for q in quotes:
        if th0.id is not None and q.thread_id == th0.id and q.status == "sent":
            try:
                q.status = "declined"
                tools.store.upsert_quote(q)
            except Exception:
                pass
    audit(tools, item, "client_said_no", "", "thread stopped; no reply sent", why, ctx.flags)
    ctx.verdict = question_verdict(why, "ignore")
    result = A.act_stop(ctx)
    audit(tools, item, f"outcome:{result.outcome}", "", result.detail, "stopped; nothing sent", ctx.flags)
    decision = Decision(action="ignore", proposed="none", reason=why)
    return PipelineResult(input_id=item.id, classification=cls, decision=decision, act=result,
                          flags=ctx.flags, outbound=ctx.outbound, owner_alert=ctx.owner_alert)


def _pending_for_thread(item: InboundItem, tools: Toolbox) -> int | None:
    """Id of a pending action approval for this thread, if any (fail open to the normal path is unsafe: fail to owner)."""
    if not item.thread_id:
        return None
    try:
        for a in tools.store.list_approvals("pending"):
            if a.kind == "action" and a.payload.get("thread_id") == item.thread_id:
                return a.id
    except Exception:
        return 0
    return None


def _offer_kind(tools: Toolbox, item: InboundItem, kind: str, offered: bool) -> None:
    """Who made the stored offer. A time-question offer is free slots we computed: a reply that picks one books alone
    (as before exec-p5). Only the "that time is taken" offer keeps the owner pick check."""
    try:
        tools.store.kv_set(f"offer_kind:{item.thread_id}", kind if offered else "")
    except Exception:
        pass


def _counted(tools: Toolbox, item: InboundItem) -> bool:
    """This input already sent (and counted) its clarify."""
    try:
        return bool(tools.store.kv_get(f"clarify_counted:{item.id}"))
    except Exception:
        return False


def _count_once(tools: Toolbox, item: InboundItem) -> bool:
    """clarify_count counts clarify emails actually sent; a replayed input does not count twice."""
    try:
        k = f"clarify_counted:{item.id}"
        if tools.store.kv_get(k):
            return False
        tools.store.kv_set(k, "1")
    except Exception:
        pass
    return True


def _is_pick(item: InboundItem, tools: Toolbox, svc, ext: Extraction, slot) -> bool:
    """The offer lives in OUR Thread row (rule 3): the email only supplies a time we compare with it."""
    cfg = tools.config
    if not item.thread_id or ext.requested_start is None or is_day_only(cfg, ext.requested_start):
        return False
    try:
        th = tools.store.get_thread(item.thread_id)
    except Exception:
        return False
    if th is None or not th.offered_slots or not th.offered_service:
        return False
    try:
        if tools.store.kv_get(f"offer_kind:{item.thread_id}") == "time":
            return False
    except Exception:
        pass
    osvc = cfg.find_service(th.offered_service)
    if osvc is None or osvc.name != svc.name:
        return False
    key = local(cfg, slot[0]).strftime("%Y%m%d%H%M")
    return any(local(cfg, o).strftime("%Y%m%d%H%M") == key for o in th.offered_slots)


def _holding(ctx: A.Ctx, item: InboundItem, tools: Toolbox, ext: Extraction, client_id: int) -> None:
    """One fixed holding reply per thread; failure never blocks the approval and owner alert."""
    try:
        th = tools.store.get_thread(item.thread_id) if item.thread_id else None
        if th is not None and th.status == "waiting_owner":
            ctx.holding_note = "already"
            return
        subject, body = render_holding_email(tools.config, ext.client_name)
        chk = run_self_check(item, tools, to=item.sender, body=body, flags=ctx.flags, ok_reason="holding reply checked")
        if not chk.passed:
            ctx.holding_note = "failed: self-check failed"
            return
        A.act_holding_reply(ctx, subject, body)
    except Exception as e:
        ctx.holding_note = f"failed: error ({type(e).__name__})"


_MAX_MSGS, _MAX_EACH, _MAX_TOTAL = 5, 600, 2500


def _history(item: InboundItem, tools: Toolbox) -> tuple[list[dict], list[str], str]:
    """Earlier messages of the thread as capped, redacted DATA. Any failure means no history, never a block."""
    if not item.thread_id:
        return [], [], ""
    try:
        msgs = tools.gmail.get_thread(item.thread_id, 6)
    except Exception as e:
        return [], [], type(e).__name__
    me = (item.sender or "").lower()
    rows, flags = [], []
    for m in msgs:
        if m.id == item.id or not (m.from_me or (m.sender or "").lower() == me):
            continue  # the current message, and CC'd third parties, are not context
        text, f = inspect_untrusted(m.body_html or m.body_text)
        flags += f
        rows.append({"role": "business" if m.from_me else "customer", "sent_at": m.received_at.isoformat(),
                     "text": re.sub(r"\[[A-Za-z]*$", "", redact_secrets(text)[:_MAX_EACH])})
    rows = rows[-_MAX_MSGS:]
    while rows and sum(len(r["text"]) for r in rows) > _MAX_TOTAL:
        rows.pop(0)
    return rows, flags, ""
