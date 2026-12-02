"""Owner instruction "tell my customers ...": plan -> preview -> owner "yes" -> one email per stored client.
Recipients come only from the client table (rule 3); prices only from live config (rule 2); the owner confirms
the exact text first (rule 5); every send passes self-check and the send gate (rules 6, 7, 8, 12)."""
from __future__ import annotations

import re
from datetime import timedelta

from backoffice.contracts.actions import Action, EmailCustomersBatchArgs
from backoffice.contracts.db import Approval
from backoffice.contracts.llm_steps import ActResult, EmailCustomersPlan
from backoffice.contracts.pipeline import InboundItem, Toolbox

from . import act as A
from . import owner_focus, owner_text as OT
from .audit import audit
from .approvals import is_stale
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
        if (_EMAIL.match(e) and e != own and c.id not in blocked and (booked is None or c.id in booked)):
            out[e] = None
    return list(out)[:MAX_RECIPIENTS]


def _item(tools: Toolbox, ap_id, to: str) -> InboundItem:
    return InboundItem(id=f"owner_task:{ap_id}:{to}", source="whatsapp", sender=to,
                       subject="owner instruction", received_at=tools.clock.now())


def show_preview(tools: Toolbox, ap: Approval) -> None:
    p = ap.payload
    svc = tools.config.find_service(p.get("service") or "") if p.get("service") else None
    subject, body, _ = render(tools.config, svc, p.get("note", ""))
    owner_focus.show(tools, ap, OT.plan_preview(len(p.get("recipients", [])), subject, body))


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
    ap = Approval(kind="owner_task", action_proposed=f"Email {len(to)} customers" + (f" about {svc.name}" if svc else ""),
                  payload={"type": "email_customers", "recipients": to, "subject": subject, "note": note,
                           "service": svc.name if svc else None},
                  reason="owner instruction", input_id=item.id, created_at=tools.clock.now())
    ap.id = tools.store.add_approval(ap)
    audit(tools, item, "owner_email_customers:planned", "store.add_approval", f"approval {ap.id}, {len(to)} recipients",
          "owner instruction, waiting for yes")
    show_preview(tools, ap)


def execute(ap: Approval, tools: Toolbox) -> ActResult:
    """Send the confirmed plan. approval_id of the result = a new pending task for recipients not yet reached."""
    if is_stale(ap, tools):  # planned under the previous Google account: refuse before any tool call, stays pending
        audit(tools, _item(tools, ap.id, "owner"), f"owner_approve_refused:{ap.id}:stale", "",
              "refused: belongs to the previous account", "owner task from the previous Google account; reject it")
        return ActResult(outcome="failed", detail=OWNER_TASK_STALE_TEXT)
    st, p = tools.store, ap.payload
    recipients = list(p.get("recipients") or [])
    cfg = tools.config  # re-read now: prices come from the live config (rule 2)
    svc = cfg.find_service(p.get("service") or "") if p.get("service") else None
    if p.get("service") and svc is None:
        return ActResult(outcome="failed", detail="That service is no longer on your price list.")
    subject, body, items = render(cfg, svc, p.get("note", ""))
    item = InboundItem(id=f"approval:{ap.id}", source="whatsapp", subject="owner instruction",
                       received_at=tools.clock.now())
    # one batch execute: per-recipient self-check, send gate and outbox row; done recipients replay, so a second
    # "yes" after a stop sends only the rest (rules 6, 7, 11, 12)
    o = X.execute(Action(kind="email_customers_batch", origin="owner", provenance=f"owner_task:{ap.id}",
                         input_id=item.id, args=EmailCustomersBatchArgs(recipients=recipients, subject=subject, body=body,
                                                                         line_items=items)),
                  tools, item=item, reason="owner-approved customer email")
    r = o.result
    sent, failed, stop = r.get("sent", []), r.get("failed", []), r.get("stop", "")
    already = r.get("already", [])
    waiting = len(r.get("blocked", [])) + len(r.get("remaining", []))
    if stop:
        codes = {"paused": "paused", "rate_limited": "rate limit reached"}
        stop = codes.get(stop) or (blocked_text(stop) if stop in ("no_disclosure", "in_progress") or stop.startswith(
            ("service_off:", "not_connected")) else "blocked by self-check: " + stop)
        audit(tools, item, "owner_email_customers:blocked", "gmail.send", stop, "send gate")
    if not sent and not (already and not stop and not failed):  # nothing new went out this time
        why = stop or "no email could be sent"
        if already:
            why += f" ({len(already)} sent earlier, {waiting} waiting)"
        return ActResult(outcome="paused" if stop == "paused" else "failed", detail=why)
    if not stop:
        st.decide_approval(ap.id, "approved", tools.clock.now())  # a stop leaves it pending: "yes" again sends the rest
    return ActResult(outcome="acted", detail=f"{len(sent)}|{len(failed)}|{waiting}|{stop}")
