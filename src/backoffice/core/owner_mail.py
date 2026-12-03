"""Owner instruction "tell my customers ...": plan -> preview -> owner "yes" -> one email per stored client.
Recipients come only from the client table (rule 3); prices only from live config (rule 2); the owner confirms
the exact text first (rule 5); every send passes self-check and the send gate (rules 6, 7, 8, 12)."""
from __future__ import annotations

import re
import threading
from datetime import timedelta

from backoffice.contracts.actions import Action, EmailCustomersBatchArgs, OwnerTaskPlan, bind
from backoffice.contracts.db import Approval
from backoffice.contracts.gates import blocked_by
from backoffice.contracts.llm_steps import ActResult, EmailCustomersPlan
from backoffice.contracts.pipeline import InboundItem, Toolbox

from . import act as A
from . import owner_focus, owner_text as OT
from .audit import audit
from .approvals import ALREADY, CLOSED, TAMPERED, _set_executed, is_stale, load_task_plan
from .blocked import OWNER_TASK_STALE_TEXT, blocked_text
from .safety import inspect_untrusted
from . import executor as X

MAX_RECIPIENTS = 50  # shortcut: one owner task never mails more than 50 clients; raise when needed
_EMAIL = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")


def render(cfg, svc, note: str) -> tuple[str, str, list[tuple[str, float]]]:
    """Fixed template. The price line is built from config only."""
    price = f"{svc.name}: {cfg.currency} {svc.price:,.0f} ({svc.duration_min} min)\n\n" if svc else ""
    subject = f"News from {cfg.business_name}" + (f": {svc.name}" if svc else "")
    body = f"Hi there,\n\n{note}\n\n{price}{cfg.signature}\n\n{cfg.ai_disclosure}"
    return subject, body, [(svc.name, svc.price)] if svc else []


def _note(raw: str) -> tuple[str, str]:
    """(clean note, problem). At most 2 short sentences, no injection markers, no markup."""
    clean, flags = inspect_untrusted(raw or "")
    clean = re.sub(r"[*_~`]", "", re.sub(r"\s+", " ", clean)).strip()
    if not clean:
        return "", "What should the message say?"
    if flags or len(clean) > 300 or len(re.findall(r"[.!?](?:\s|$)", clean)) > 2:
        return "", "Please keep it to two short, plain sentences."
    return clean, ""


def _recipients(tools: Toolbox, svc) -> list[str]:
    st, cfg, now = tools.store, tools.config, tools.clock.now()
    blocked = {t.client_id for t in st.list_threads() if t.client_said_no or t.status == "stopped"}
    booked = None
    if svc:
        wide = st.bookings_between(now - timedelta(days=3650), now + timedelta(days=3650))
        booked = {b.client_id for b in wide if b.service.lower() == svc.name.lower() and b.status != "cancelled"}
    own = (cfg.contact.email or "").strip().lower()
    out: dict[str, None] = {}
    for c in st.list_clients():
        e = (c.email or "").strip().lower()
        if (_EMAIL.match(e) and e != own and c.id not in blocked and not blocked_by(e, cfg)
                and (booked is None or c.id in booked)):
            out[e] = None
    return list(out)[:MAX_RECIPIENTS]


def _item(tools: Toolbox, ap_id, to: str) -> InboundItem:
    return InboundItem(id=f"owner_task:{ap_id}:{to}", source="whatsapp", sender=to,
                       subject="owner instruction", received_at=tools.clock.now())


def _plan_of(tools: Toolbox, recipients: list[str], svc, note: str) -> OwnerTaskPlan:
    subject, body, items = render(tools.config, svc, note)
    return OwnerTaskPlan(recipients=recipients, service=svc.name if svc else None, note=note, subject=subject, body=body,
                         line_items=[(n, float(p)) for n, p in items])


def _new_task(tools: Toolbox, input_id: str, plan: OwnerTaskPlan, supersedes: int | None = None) -> Approval:
    j, h = bind(plan)
    ap = Approval(kind="owner_task", action_proposed=f"Email {len(plan.recipients)} customers"
                  + (f" about {plan.service}" if plan.service else ""),
                  payload={"type": "email_customers", "recipients": plan.recipients, "subject": plan.subject,
                           "note": plan.note, "service": plan.service},
                  reason="owner instruction", input_id=input_id, created_at=tools.clock.now(), action_json=j,
                  action_hash=h, supersedes=supersedes)
    ap.id = tools.store.add_approval(ap)
    return ap


def show_preview(tools: Toolbox, ap: Approval) -> None:
    try:
        plan = load_task_plan(ap)
        owner_focus.show(tools, ap, OT.plan_preview(len(plan.recipients), plan.subject, plan.body))
    except Exception:  # a tampered plan is never shown as a plan
        X.notify_owner(tools, OT.plan_problem(TAMPERED), swallow=True)


def propose(tools: Toolbox, item: InboundItem, plan: EmailCustomersPlan | None) -> None:
    """Build the plan and show the preview. Creates one pending owner_task or nothing."""
    cfg = tools.config
    say = lambda text: X.notify_owner(tools, text)  # noqa: E731
    plan = plan or EmailCustomersPlan()
    svc = cfg.find_service(plan.service) if plan.service else None
    if plan.service and svc is None:
        audit(tools, item, "owner_email_customers:unknown_service", "", "no approval", "service not on price list")
        say(OT.plan_problem("Which service do you mean? I have: " + ", ".join(s.name for s in cfg.services[:10]) + "."))
        return
    note, problem = _note(plan.note)
    to = _recipients(tools, svc) if not problem else []
    if not problem and not to:
        problem = "No customers match (nobody to email)."
    if not problem:
        subject, body, items = render(cfg, svc, note)
        chk = X.run_self_check(_item(tools, "preview", to[0]), tools, to=to[0], body=body, line_items=items,
                               ok_reason="plan checked", audit_item=item)
        if not chk.passed:
            problem = "My safety check failed: " + ("; ".join(chk.issues) or "tone") + "."
    if problem:
        audit(tools, item, "owner_email_customers:refused", "", problem, "no approval created")
        say(OT.plan_problem(problem))
        return
    ap = _new_task(tools, item.id, _plan_of(tools, to, svc, note))
    audit(tools, item, "owner_email_customers:planned", "store.add_approval", f"approval {ap.id}, {len(to)} recipients",
          "owner instruction, waiting for yes")
    show_preview(tools, ap)


def _supersede(ap: Approval, tools: Toolbox, plan: OwnerTaskPlan, why: str) -> ActResult:
    """Insert the new plan first, then close the old one; nothing is sent (owner decision b)."""
    new = _new_task(tools, ap.input_id, plan, supersedes=ap.id)
    if not tools.store.decide_approval_if_pending(ap.id, "superseded", tools.clock.now()):
        tools.store.decide_approval_if_pending(new.id, "superseded", tools.clock.now())
        return ActResult(outcome="failed", detail=ALREADY)
    audit(tools, _item(tools, ap.id, "owner"), f"approval_superseded:{ap.id}", "", f"replaced by {new.id}: {why}", why)
    X.notify_owner(tools, OT.plan_problem(f"{why} I sent nothing. Please check the new preview (#{new.id})."), swallow=True)
    show_preview(tools, new)
    return ActResult(outcome="asked_owner", approval_id=new.id, detail=why)


_BATCH_LOCK = threading.RLock()  # one process: a stop and a continue on the same batch never interleave


def stop_batch(tools: Toolbox, approval_id: int, timeout: float = 30.0) -> bool | None:
    """Close a partly sent batch (approved, no executed_hash). Check-and-set under the lock that execute holds for its
    whole send, so a "no" racing a "continue" either lands before it (nothing more goes out) or sees it finished.
    None = the lock stayed busy (a send is hung); nothing was changed."""
    if not _BATCH_LOCK.acquire(timeout=timeout):
        return None
    try:
        ap = tools.store.get_approval(approval_id)
        if ap is None or ap.kind != "owner_task" or ap.decision != "approved" or ap.executed_hash:
            return False
        _set_executed(tools, approval_id, ap.action_hash)
        return True
    finally:
        _BATCH_LOCK.release()


def execute(ap: Approval, tools: Toolbox) -> ActResult:
    with _BATCH_LOCK:
        cur = tools.store.get_approval(ap.id)  # the caller's copy may be stale: a stop may have closed it meanwhile
        if cur is not None and cur.decision == "approved" and cur.executed_hash:
            return ActResult(outcome="failed", detail=ALREADY)
        return _execute(cur or ap, tools)


def _close_partial(ap: Approval, tools: Toolbox, why: str) -> ActResult:
    """A partly sent batch whose plan no longer fits: close it, send nothing, say so (never left open)."""
    _set_executed(tools, ap.id, ap.action_hash)
    audit(tools, _item(tools, ap.id, "owner"), f"owner_task_stopped:{ap.id}", "", why, "plan no longer matches")
    return ActResult(outcome="failed", detail=f"{why} I stopped this batch and sent nothing more; start a new request for the rest. " + CLOSED)


def _execute(ap: Approval, tools: Toolbox) -> ActResult:
    """Send the confirmed plan. approval_id of the result = a new pending task for recipients not yet reached."""
    if is_stale(ap, tools):  # planned under the previous Google account: refuse before any tool call, stays pending
        audit(tools, _item(tools, ap.id, "owner"), f"owner_approve_refused:{ap.id}:stale", "",
              "refused: belongs to the previous account", "owner task from the previous Google account; reject it")
        return ActResult(outcome="failed", detail=OWNER_TASK_STALE_TEXT)
    st, cfg = tools.store, tools.config  # prices come from the live config (rule 2)
    if not ap.action_hash:  # pre-P3 row: the first tap sends nothing, it issues a bound plan
        p = ap.payload
        svc = cfg.find_service(p.get("service") or "") if p.get("service") else None
        to = [r for r in _recipients(tools, svc) if r in set(p.get("recipients") or [])]
        note, problem = _note(p.get("note", ""))
        if problem or not to or (p.get("service") and svc is None):
            st.decide_approval_if_pending(ap.id, "superseded", tools.clock.now())
            return ActResult(outcome="failed", detail="This plan was made before my safety upgrade and cannot be rebuilt. " + CLOSED)
        return _supersede(ap, tools, _plan_of(tools, to, svc, note), f"I upgraded my safety checks, so plan {ap.id} was refreshed.")
    try:
        plan = load_task_plan(ap)
    except Exception:
        audit(tools, _item(tools, ap.id, "owner"), f"approval_tampered:{ap.id}", "", "refused: plan does not match its hash",
              "nothing sent", ())
        return ActResult(outcome="failed", detail=TAMPERED)
    skipped = [r for r in plan.recipients if blocked_by(r, cfg)]  # blocked since the plan was made: skipped, owner is told
    recipients = [r for r in plan.recipients if r not in skipped]
    if skipped and not recipients:  # nobody can ever be emailed: resolve the card, send nothing, say why
        if ap.decision == "pending" and not st.decide_approval_if_pending(ap.id, "approved", tools.clock.now()):
            return ActResult(outcome="failed", detail=ALREADY)
        _set_executed(tools, ap.id, ap.action_hash)
        why = f"Nothing sent: all {len(skipped)} recipient{'s are' if len(skipped) != 1 else ' is'} blocked (on your blocklist)."
        audit(tools, _item(tools, ap.id, "owner"), f"owner_task_stopped:{ap.id}", "", why, "every recipient blocked")
        return ActResult(outcome="failed", detail=why + " " + CLOSED)
    svc = cfg.find_service(plan.service or "") if plan.service else None
    if plan.service and svc is None:
        if ap.decision == "approved":
            return _close_partial(ap, tools, "That service is no longer on your price list.")
        st.decide_approval_if_pending(ap.id, "superseded", tools.clock.now())
        return ActResult(outcome="failed", detail="That service is no longer on your price list. " + CLOSED)
    subject, body, items = render(cfg, svc, plan.note)
    if (subject, body, [(n, float(p)) for n, p in items]) != (plan.subject, plan.body, [tuple(x) for x in plan.line_items]):
        if ap.decision == "approved":
            return _close_partial(ap, tools, "Your prices or signature changed since I drafted this.")
        return _supersede(ap, tools, _plan_of(tools, recipients, svc, plan.note), "Your prices or signature changed since I drafted this.")
    item = InboundItem(id=f"approval:{ap.id}", source="whatsapp", subject="owner instruction",
                       received_at=tools.clock.now())
    # claim first: a concurrent reject or second "yes" loses. An "approved" row without executed_hash is a partial
    # batch being retried: it stays claimed, the outbox replays recipients already reached.
    claimed = ap.decision == "pending"
    if claimed:
        if not st.decide_approval_if_pending(ap.id, "approved", tools.clock.now()):
            return ActResult(outcome="failed", detail=ALREADY)
    elif ap.decision != "approved" or ap.executed_hash:
        return ActResult(outcome="failed", detail=ALREADY)

    def reopen() -> None:
        if claimed:
            st.reopen_approval(ap.id, "approved")

    try:
        # one batch execute: per-recipient self-check, send gate and outbox row (rules 6, 7, 11, 12)
        o = X.execute(Action(kind="email_customers_batch", origin="owner", provenance=f"owner_task:{ap.id}",
                             input_id=item.id, args=EmailCustomersBatchArgs(recipients=recipients, subject=subject, body=body,
                                                                             line_items=items)),
                      tools, item=item, reason="owner-approved customer email")
    except Exception:
        if not X.ran(tools, item.id):
            reopen()
        raise
    r = o.result
    sent, failed, stop = r.get("sent", []), r.get("failed", []), r.get("stop", "")
    already = r.get("already", [])
    waiting = len(r.get("blocked", [])) + len(r.get("remaining", []))
    if stop:
        codes = {"paused": "paused", "rate_limited": "rate limit reached"}
        stop = codes.get(stop) or ("your approval timed out; reply continue to send the rest" if "owner proof" in stop else
                                   blocked_text(stop) if stop in ("no_disclosure", "in_progress") or stop.startswith(
                                       ("service_off:", "not_connected")) else "blocked by self-check: " + stop)
        audit(tools, item, "owner_email_customers:blocked", "gmail.send", stop, "send gate")
    if not sent and not (already and not stop and not failed):  # nothing new went out this time
        why = stop or "no email could be sent"
        if already:
            why += f" ({len(already)} sent earlier, {waiting} waiting)"
        if not already:
            reopen()  # nobody was emailed: pending again; otherwise it stays claimed so a retry resends nobody
        return ActResult(outcome="paused" if stop == "paused" else "failed", detail=why)
    if not stop:
        _set_executed(tools, ap.id, ap.action_hash)  # only after success; a stop stays claimed, "yes" again sends the rest
    return ActResult(outcome="acted", detail=f"{len(sent)}|{len(failed)}|{waiting}|{stop.replace('|', ' ')}|{','.join(a.replace('|', '') for a in failed)}|{','.join(a.replace('|', '') for a in skipped)}")
