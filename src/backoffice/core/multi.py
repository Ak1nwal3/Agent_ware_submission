"""exec-p5: several requests in one customer email. Each ask goes through decide -> self-check -> act-or-ask (rule 1);
the customer gets ONE email (the booking confirmation with extra sections, else one assembled reply); every part that
needs the owner gets its OWN hash-bound card (ApprovedAction.part). Returns None whenever the safe answer is today's
single path (force-owner flag, pending thread, nothing held although a flag asks for it)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from backoffice.contracts.gates import FORCE_OWNER_FLAGS
from backoffice.contracts.llm_steps import ActResult, Ask, Classification, Decision, Extraction
from backoffice.contracts.pipeline import InboundItem, PartResult, PipelineResult, Toolbox
from backoffice.contracts.tools import ActionBlocked

from . import act as A, records as R
from .audit import audit
from .blocked import calendar_hold
from .decide import decide
from .executor import question_verdict, run_self_check
from .safety import redact_secrets
from .scheduling import (answer_parts, choose_slot, clean_name, in_hours, is_day_only, local, quote_names, quote_rows,
                         render_booking_email, render_clarify_email, render_offer_question, duration_min, time_slots)

MAX_ASKS = 3
PER_PART = {"unknown_item", "discount_request", "invalid_date", "price_mismatch"}  # held by the ask they belong to
_ACT = {"booking": "confirm_booking", "quote": "send_quote", "question": "answer_question"}
PASSED = "The rest of your request has been passed to the owner, who will reply to you."


def is_multi(ext: Extraction) -> bool:
    return len(ext.asks) >= 2 or (bool(ext.asks) and ext.more_requests)


def whole_hold_cls(cls: Classification, ext: Extraction) -> Classification:
    """A complaint or refund in ANY ask holds the whole email (today's holding behaviour, Q8)."""
    for a in ext.asks:
        if a.type in ("complaint", "refund"):
            return cls.model_copy(update={"type": a.type})
    return cls


def party(n: int) -> int:
    return max(1, min(20, int(n or 1)))


def resolve_any(tools: Toolbox, th, ext: Extraction) -> tuple[Extraction, bool]:
    """"anytime": book the earliest slot WE offered on this thread that is still free (never one the email names).
    None free: aim at the earliest offered one so the normal path offers fresh times. No offers = unchanged (F10)."""
    cfg = tools.config
    svc = cfg.find_service(th.offered_service) if th is not None and th.offered_service else None
    now = tools.clock.now()
    future = sorted(s for s in (local(cfg, x) for x in (th.offered_slots if th is not None else [])) if s > now)
    if svc is None or not future:
        return ext, False
    dur = duration_min(cfg, svc)
    pick, free = future[0], False
    try:
        for s in future:
            if in_hours(cfg, s, s + timedelta(minutes=dur)) and tools.calendar.is_free(s, s + timedelta(minutes=dur)):
                pick, free = s, True
                break
    except Exception:
        pass  # calendar unreadable: the normal path decides what that means
    return ext.model_copy(update={"requested_start": pick, "requested_end": None,
                                  "service": ext.service or svc.name}), free


@dataclass
class _P:
    i: int
    ask: Ask
    cls: Classification
    ext: Extraction
    d: Decision
    held: bool = False
    reason: str = ""
    picked: object = None
    svc: object = None
    slot: object = None
    lines: list = field(default_factory=list)
    total: float = 0
    section: str = ""
    items: list = field(default_factory=list)
    flags: list = field(default_factory=list)
    offer: list = field(default_factory=list)  # slots a 'taken' question offered (stored on the thread)
    clarify: bool = False  # needs a question to the customer: asked in the SAME email, not held


def _hold(p: _P, why: str) -> None:
    p.held, p.reason = True, why
    p.d = Decision(action="ask_owner", proposed=p.d.proposed if p.d.proposed != "clarify" else "none", reason=why,
                   needs_owner_because=why, flags=p.d.flags)


def _other_pending(tools: Toolbox, item: InboundItem) -> bool:
    """The thread already waits on the owner for ANOTHER input (our own cards, after a crash, do not count)."""
    if not item.thread_id:
        return False
    try:
        return any(a.kind == "action" and a.payload.get("thread_id") == item.thread_id and a.input_id != item.id
                   for a in tools.store.list_approvals("pending"))
    except Exception:
        return True


def _existing(tools: Toolbox, input_id: str, i: int) -> int | None:
    from . import approvals as AP
    try:
        for a in tools.store.list_approvals():
            if a.kind == "action" and a.input_id == input_id and AP.load_bound(a).part == i:
                return a.id
    except Exception:
        pass
    return None


def run(ctx: A.Ctx, item: InboundItem, tools: Toolbox, cls: Classification, ext: Extraction, flags: list,
        th0, clean: str, subj: str, client_id: int) -> PipelineResult | None:
    from . import pipeline as P
    cfg, now = tools.config, tools.clock.now()
    asks = ext.asks[:MAX_ASKS]
    over = len(ext.asks) > MAX_ASKS or ext.more_requests
    if _other_pending(tools, item) or (th0 is not None and th0.offered_booking_id):
        return None
    try:  # the customer email of this input already left: a replay changes nothing (no new card, no second send)
        if any(r.kind in ("book", "send_reply") and r.status == "done" for r in tools.store.outbox_for_input(item.id)):
            audit(tools, item, "multi_replay", "", "already processed", "outbox shows this input was answered", flags)
            return PipelineResult(input_id=item.id, classification=cls, extraction=ext,
                                  decision=Decision(action="ask_owner", proposed="none", reason="replay"),
                                  act=ActResult(outcome="acted", detail="already processed"), flags=flags)
    except Exception:
        pass
    base_fl = [f for f in flags if f not in PER_PART]
    ps: list[_P] = []
    for i, a in enumerate(asks):
        e = ext.model_copy(update={
            "asks": [], "more_requests": False, "service": a.service, "items": list(a.items),
            "requested_start": a.requested_start, "requested_end": a.requested_end, "original_start": None,
            "question_topics": list(a.question_topics), "summary": a.summary or ext.summary,
            "flags": [f for f in ext.flags if f not in PER_PART]})
        c = cls.model_copy(update={"type": a.type})
        p = _P(i, a, c, e, Decision(action="ask_owner", proposed="none", reason=""))
        if a.type not in _ACT:
            _hold(p, f"{a.type} request in a multi-request email")
        else:
            if a.type == "booking" and a.accepts_any_offered and th0 is not None:
                e, free = resolve_any(tools, th0, e)
                p.ext = e
                p.flags.append("any_offered_free" if free else "any_offered_taken")
            p.d = decide(c, e, base_fl, tools, item)
            if p.d.action == "act" and a.type == "booking" and party(a.party_size) > 1:
                _hold(p, f"booking for {party(a.party_size)} people")
            elif p.d.action == "clarify":
                p.clarify = True
            elif p.d.action != "act" or p.d.proposed != _ACT[a.type]:
                _hold(p, p.d.needs_owner_because or p.d.reason or f"{a.type} needs the owner")
        ps.append(p)
    if over:
        o = _P(len(asks), Ask(summary="more requests in the same email"), cls.model_copy(update={"type": "unclear"}),
               ext.model_copy(update={"asks": [], "more_requests": False}), Decision(action="ask_owner", proposed="none", reason=""))
        _hold(o, "more than 3 requests in one email: the rest are yours to decide")
        ps.append(o)
    allfl = set(flags) | set(ext.flags) | {f for p in ps for f in p.d.flags}
    if allfl & (FORCE_OWNER_FLAGS - PER_PART):
        return None  # injection, impersonation, unverified sender ...: the whole email takes the holding path
    if (set(flags) | set(ext.flags)) & PER_PART and not any(p.held for p in ps):
        return None  # a flag says "owner" but no part carries it: hold everything
    if th0 is not None and th0.clarify_count >= 2 and not P._counted(tools, item):  # the 3rd clarify becomes an owner card (max 2 sent)
        for p in ps:
            if p.clarify:
                p.clarify = False
                _hold(p, "can't pin down a time after 2 tries")
    # --- build each acting part
    booked: _P | None = None
    try:
        for p in ps:
            if p.held or p.clarify:
                continue
            t = p.ask.type
            if t == "booking":
                if booked is not None:
                    _hold(p, "a second booking in one email")
                    continue
                p.svc = cfg.find_service(p.ext.service or "")
                p.slot = choose_slot(cfg, tools.calendar, p.ext, now) if p.svc else None
                st0 = p.ext.requested_start
                if p.svc is not None and p.slot is None and st0 is not None and not is_day_only(cfg, st0):
                    if th0 is not None and th0.clarify_count >= 2 and not P._counted(tools, item):
                        _hold(p, "can't pin down a time after 2 tries")
                        continue
                    q, p.offer = render_offer_question(cfg, tools.calendar, p.svc, local(cfg, st0), now)  # taken: fresh times, same email
                    p.clarify = True
                    p.d = question_verdict("requested time taken", "clarify").model_copy(
                        update={"clarifying_question": q, "flags": p.d.flags})
                elif p.svc is None or p.slot is None:
                    _hold(p, "the requested time is not free")
                elif P._is_pick(item, tools, p.svc, p.ext, p.slot) and "any_offered_free" not in p.flags:
                    p.picked = p.slot[0]
                    _hold(p, "customer picked an offered slot")
                else:
                    booked = p
            elif t == "quote":
                p.lines = [(cfg.find_service(n), q) for n, q in quote_names(cfg, p.ext)]
                rows, total = quote_rows(cfg, p.lines)
                p.section = f"Your quote:\n{rows}\n\nTotal: {cfg.currency} {total:,.0f}"
                p.items = [(s.name, s.price) for s, q in p.lines for _ in range(q)]
                p.total = total
            else:
                one = cfg.find_service(p.ext.service or "") if p.ext.service else None
                parts, p.items = answer_parts(cfg, set(p.ext.question_topics), [one] if one else cfg.services)
                if not parts:
                    _hold(p, "question topic not covered by the config")
                p.section = "\n\n".join(parts)
    except ActionBlocked as b:
        if not calendar_hold(b.reason):
            raise
        for p in ps:
            if not p.held and p.ask.type == "booking":
                p.clarify = False
                _hold(p, "I cannot check free times, so this is yours to decide")
        booked = None
    acting = [p for p in ps if not p.held and not p.clarify]
    qparts = [p for p in acting if p.ask.type == "quote"]
    if len(qparts) > 1:  # ONE quote table and ONE total, so the price check sees the sum of all line_items
        rows, total = quote_rows(cfg, [x for p in qparts for x in p.lines])
        qparts[0].section = f"Your quote:\n{rows}\n\nTotal: {cfg.currency} {total:,.0f}"
        qparts[0].items = [it for p in qparts for it in p.items]
        for p in qparts[1:]:
            p.section, p.items = "", []
    clar = [p for p in ps if p.clarify and not p.held]
    held = [p for p in ps if p.held]
    # --- ONE email: render, then self-check the assembled text
    subject = body = ""
    items: list = []
    chk = None
    if acting or clar:
        qs = [redact_secrets(p.d.clarifying_question or "Could you tell us more about what you need?") for p in clar]
        qs = list(dict.fromkeys(qs))  # identical questions are asked once
        sections = [p.section for p in acting if p.section] + qs + ([PASSED] if held else [])
        items = [it for p in acting for it in p.items]
        if not acting:  # only a question to ask: exactly today's single-ask clarify email
            subject = "Re: " + (subj[:100] or "your message")
            body = render_clarify_email(cfg, ext.client_name, " ".join(qs + ([PASSED] if held else [])))
        elif booked is not None:
            subject, body, bi = render_booking_email(cfg, booked.svc, booked.slot[0], booked.slot[1], ext.client_name, sections)
            items = bi + items
        else:
            subject = (f"Quote from {cfg.business_name}" if any(p.ask.type == "quote" for p in acting)
                       else "Re: " + (subj[:100] or "your message"))
            body = (f"Hi {clean_name(ext.client_name)},\n\nThank you for contacting {cfg.business_name}.\n\n"
                    + "\n\n".join(sections) + f"\n\n{cfg.signature}\n\n{cfg.ai_disclosure}")
        chk = run_self_check(item, tools, to=item.sender, body=body, line_items=items,
                             slot=booked.slot if booked else None, flags=flags)
        if not chk.passed:
            why = "self-check failed: " + ("; ".join(chk.issues) or "tone/other")
            for p in [*acting, *clar]:
                p.clarify = False
                _hold(p, why)
            held, acting, clar, booked = ps, [], [], None
    for p in ps:
        audit(tools, item, f"part_{p.i}:{'held' if p.held else 'act'}", "", p.ask.type,
              p.reason or p.d.reason or "decided by rules", flags)
    # --- cards BEFORE the email that mentions them (F3), one per held part, never twice
    acts: dict[int, ActResult] = {}
    approval_id = None
    for p in held:
        ex = _existing(tools, item.id, p.i)
        if ex is not None:
            acts[p.i] = ActResult(outcome="asked_owner", approval_id=ex, detail=p.reason)
        else:
            ctx.part = p.i
            try:
                p.d = p.d.model_copy(update={"needs_owner_because": f"Request {p.i + 1}: {p.reason}"})
                acts[p.i] = A.act_ask_owner(ctx, p.d, p.cls, p.ext, subj, clean, picked=p.picked)
            finally:
                ctx.part = 0
        approval_id = approval_id or acts[p.i].approval_id
    cards_ok = all(r.outcome == "asked_owner" for r in acts.values())
    result = None
    if not acting and clar and cards_ok:
        decision = clar[0].d
        ctx.verdict = decision  # decide()'s own clarify verdict
        ctx.part = clar[0].i
        try:
            result = A.act_clarify(ctx, subject, body)
        finally:
            ctx.part = 0
        for p in clar:
            acts[p.i] = result
    elif acting and cards_ok:
        lead = booked or next((p for p in acting if p.ask.type == "quote"), acting[0])
        ctx.part = lead.i
        decision = lead.d
        ctx.verdict = decision  # a gated decide() result, never hand-written; the executor re-tests it against acts_alone
        try:
            if booked is not None:
                try:
                    result = A.act_booking(ctx, booked.svc, booked.slot, subject, body, ext.client_name, items=items)
                except ActionBlocked as b:
                    if not calendar_hold(b.reason):
                        raise
                    _hold(booked, "I cannot check free times, so this is yours to decide")
                    result = A.act_ask_owner(ctx, booked.d, booked.cls, booked.ext, subj, clean)
            else:
                rt = "quote" if any(p.ask.type == "quote" for p in acting) else "answer"
                result = R._send_or_result(ctx, subject, body, "Reply", chk, rt, items)
                if result is None:
                    result = ActResult(outcome="acted", detail="one reply for several requests")
                    A._mark_handled(ctx)
            if result.outcome == "acted":
                for p in acting:
                    if p.ask.type == "quote":
                        R.record_quote(ctx, p.d, p.lines, p.total, chk)
                    elif p.ask.type == "question":
                        A._label(ctx, "backoffice/question")
        finally:
            ctx.part = 0
        for p in [*acting, *clar]:
            acts[p.i] = result
    elif acting or clar:  # a card could not be stored: nothing is promised to the customer and nothing acts (never half-send)
        result = ActResult(outcome="failed", detail="owner card not stored; nothing sent")
        for p in [*acting, *clar]:
            acts[p.i] = result
    parts = [PartResult(index=p.i, ask=p.ask, decision=p.d, act=acts[p.i], held=p.held,
                        text=p.section if not p.held else "") for p in ps]
    audit(tools, item, f"outcome:{parts[0].act.outcome}", "", f"{len(acting)} acted, {len(held)} held",
          "multi-request email", flags)
    if item.thread_id:
        try:
            from backoffice.contracts.db import Thread
            th = tools.store.get_thread(item.thread_id) or Thread(gmail_thread_id=item.thread_id, last_activity=now)
            th.client_id, th.type, th.last_activity = client_id or th.client_id, cls.type, now
            th.offered_slots, th.offered_service, th.offered_booking_id = [], "", None
            th.status = "waiting_owner" if held else "waiting_client" if clar else "done"
            if th.status == "done":
                th.clarify_count = 0
            sent = result is not None and result.outcome in ("acted", "clarified")
            if clar and sent:  # the question counts as a clarify; its times are remembered for "anytime" / a pick
                offer, osvc, kind = [], None, "time"
                for p in clar:
                    if p.offer and not offer:  # a "that time is taken" question keeps the owner pick check
                        offer, osvc, kind = p.offer, p.svc, "taken"
                    elif p.d.reason == "time missing or outside hours" and p.ext.requested_start and not offer:
                        osvc = cfg.find_service(p.ext.service or "")
                        s0 = local(cfg, p.ext.requested_start)
                        try:
                            offer = time_slots(cfg, tools.calendar, osvc, s0.replace(hour=0, minute=0, second=0, microsecond=0)
                                               if is_day_only(cfg, p.ext.requested_start) else s0, now) if osvc else []
                        except Exception:
                            offer = []
                if offer:
                    th.offered_slots, th.offered_service = offer, osvc.name
                P._offer_kind(tools, item, kind, bool(offer))
                if P._count_once(tools, item):
                    th.clarify_count += 1
            tools.store.upsert_thread(th)
        except Exception:
            pass
    first = parts[0]
    return PipelineResult(input_id=item.id, classification=cls, extraction=ext, decision=first.decision, self_check=chk,
                          act=first.act, flags=flags, outbound=ctx.outbound, approval_id=approval_id,
                          owner_alert=ctx.owner_alert, parts=parts)
