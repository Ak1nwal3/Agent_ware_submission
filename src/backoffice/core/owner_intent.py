"""Owner free-text router and its read-only / notes / research handlers (Slice B).
The router only selects an enum and carries text (rules 3, 14): code does the lookups and the writes."""
from __future__ import annotations

import os
from datetime import timedelta

from backoffice.contracts.llm_steps import OwnerIntent
from backoffice.contracts.pipeline import InboundItem, Toolbox
from backoffice.contracts.tools import ActionBlocked

from . import owner_mail, owner_text as OT, prompts
from .audit import audit
from .blocked import blocked_text
from .scheduling import local

MIN_CONFIDENCE = 0.5
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def route(tools: Toolbox, text: str, task_summary: str = "", open_draft: bool = False) -> OwnerIntent:
    """One LLM call. Invalid output, exception or low confidence -> unclear (menu, no side effects)."""
    try:
        i = tools.llm.complete(prompts.INTENT_SYSTEM,
                               prompts.intent_user(text, task_summary, open_draft, [s.name for s in tools.config.services]),
                               OwnerIntent)
        return i if isinstance(i, OwnerIntent) and i.confidence >= MIN_CONFIDENCE else OwnerIntent.unclear()
    except Exception:
        return OwnerIntent.unclear()


def done_before(tools: Toolbox, item: InboundItem, decision: str) -> bool:
    """Webhook retry guard: the same MessageSid must not repeat a side effect."""
    try:
        return item.id.count(":") == 1 and any(r.decision == decision for r in tools.store.audit_rows(item.id))
    except Exception:
        return False


def _say(tools, text):
    try:
        tools.owner.send_to_owner(text)
    except Exception:
        pass


def handle(tools: Toolbox, item: InboundItem, intent: OwnerIntent) -> bool:
    """Run the handler for a Slice B kind. Returns False when the kind is not handled here."""
    k = intent.kind
    if k == "business_question":
        return _business_question(tools, item, intent)
    if k in ("add_note", "read_notes", "research"):
        return {"add_note": _add_note, "read_notes": _read_notes, "research": _research}[k](tools, item, intent)
    if k == "email_customers":
        if not done_before(tools, item, "owner_email_customers:planned"):
            owner_mail.propose(tools, item, intent.plan)
        return True
    return False


# ---- business questions: numbers come from code, never from model text ---------------------------------
def _business_question(tools, item, intent) -> bool:
    st, cfg, now = tools.store, tools.config, tools.clock.now()
    q = intent.query
    day0 = local(cfg, now).replace(hour=0, minute=0, second=0, microsecond=0)
    names = {c.id: (c.name or c.email) for c in st.list_clients()}

    def rows(start, end):
        return sorted((b for b in st.bookings_between(start, end) if b.status != "cancelled"), key=lambda b: b.start)

    def line(b):
        return f"{local(cfg, b.start).strftime('%a %d %b %H:%M')} - {b.service} - {names.get(b.client_id, 'unknown')}"

    if q == "bookings_today":
        r = rows(day0, day0 + timedelta(days=1))
        text = OT.query_answer(f"Today: {len(r)} booking{'s' if len(r) != 1 else ''}", [line(b) for b in r])
    elif q == "bookings_this_week":
        r = rows(day0, day0 + timedelta(days=7))
        text = OT.query_answer(f"Next 7 days: {len(r)} booking{'s' if len(r) != 1 else ''}", [line(b) for b in r])
    elif q == "next_booking":
        r = [b for b in rows(now, now + timedelta(days=365))][:1]
        text = OT.query_answer("Next booking", [line(b) for b in r] or ["No upcoming bookings."])
    elif q == "pending_count":
        n = len(st.list_approvals("pending"))
        text = OT.query_answer("Waiting on you", [f"{n} task{'s' if n != 1 else ''}"])
    elif q == "client_count":
        text = OT.query_answer("Clients", [f"{len(names)} on file"])
    elif q == "find_client" and (intent.client or "").strip():
        term = intent.client.strip().lower()
        hit = [c for c in st.list_clients() if term in (c.name or "").lower() or term in c.email.lower()]
        text = OT.query_answer(f'Clients matching "{OT.esc(intent.client, 40)}": {len(hit)}',
                               [f"{c.name or '-'} - {c.email}" for c in hit[:5]] or ["No match."])
    elif q == "prices":
        lines, found = [], []
        for it in [x for x in intent.items if (x or "").strip()][:15] or [s.name for s in cfg.services]:
            s = cfg.find_service(it)
            lines.append(f"{s.name} - {cfg.currency} {s.price:,.0f}" if s else f"{OT.esc(it, 40)}: not on your price list")
            if s:
                found.append(s.price)
        if len(found) > 1 and len(found) == len(lines) and intent.items:
            lines.append(f"Total - {cfg.currency} {sum(found):,.0f}")
        text = OT.query_answer("Prices", lines)
    elif q == "hours":
        days = list(zip(_DAYS, ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")))
        lines = [f"{lab}: " + (", ".join(f"{r.open}-{r.close}" for r in cfg.hours.get(d, [])) or "closed")
                 for d, lab in days if intent.day in (None, d)]
        text = OT.query_answer("Opening hours", lines)
    else:
        return False
    audit(tools, item, "owner_business_question", "store.read", f"{q}", "read-only answer computed in code")
    _say(tools, text)
    return True


# ---- Docs workspace -------------------------------------------------------------------------------------
_DOCS = {"notes": ("NOTES_DOC_ID", "notes_doc_id", "Back-Office Notes"),
         "research": ("RESEARCH_DOC_ID", "research_doc_id", "Back-Office Research")}


def _doc_id(tools: Toolbox, which: str, create: bool = True) -> str | None:
    """env id, else kv id, else create once (owner told once). Never logged."""
    env, key, title = _DOCS[which]
    if os.environ.get(env):
        return os.environ[env]
    did = tools.store.kv_get(key)
    if did or not create:
        return did
    did = tools.docs.create_doc(title)
    tools.store.kv_set(key, did)
    _say(tools, OT.docs_created(title, env, did))
    return did


def _err_text(e: Exception) -> str:
    """Short safe error text. Duck-typed (status/reason) so core never imports tools."""
    status = getattr(e, "status", None)
    if isinstance(status, int) and not isinstance(status, bool):
        reason = OT.esc(str(getattr(e, "reason", "") or ""), 120)
        return f"HTTP {status}: {reason}" if reason else f"HTTP {status}"
    return type(e).__name__


def _write(tools, which, heading, text) -> str:
    """Append with one retry. Returns "" on success, else a short reason. Never raises."""
    if tools.store.is_paused():
        return "I am paused (send resume)."
    for attempt in range(2):
        try:
            tools.docs.append(_doc_id(tools, which), heading, text)
            return ""
        except ActionBlocked as b:
            return blocked_text(b.reason)
        except Exception as e:
            err = _err_text(e)
    return f"Google Docs error ({err}) after one retry."


def _fail_text(why: str) -> str:
    """Docs switched off / not connected reads as a plain 'not saved' line; other failures keep the old text."""
    return OT.note_not_saved(why) if why.endswith("in Integrations.") or why.endswith("Integrations.") else OT.docs_failed(why)


def _stamp(tools) -> str:
    return local(tools.config, tools.clock.now()).strftime("%d %b %Y %H:%M")


def _add_note(tools, item, intent) -> bool:
    if tools.docs is None:
        _say(tools, OT.docs_not_ready())
        return True
    if done_before(tools, item, "owner_note_saved"):
        return True
    text = OT.safe_text((intent.text or "").strip())
    if not text:
        return False
    if intent.client:
        text += f"\nClient: {OT.safe_text(intent.client.strip())[:80]}"
    why = _write(tools, "notes", f"{_stamp(tools)} Note", text)
    audit(tools, item, "owner_note_saved" if not why else "owner_note_failed", "docs.append", why or "saved", "owner note")
    _say(tools, OT.note_saved() if not why else _fail_text(why))
    return True


def _read_notes(tools, item, intent) -> bool:
    if tools.docs is None:
        _say(tools, OT.docs_not_ready())
        return True
    try:
        did = _doc_id(tools, "notes", create=False)
        entries = tools.docs.read_recent(did, 5) if did else []
    except ActionBlocked as b:
        audit(tools, item, "owner_notes_read:blocked", "docs.read_recent", b.reason, "owner request")
        _say(tools, OT.docs_failed(blocked_text(b.reason)))
        return True
    except Exception as e:
        audit(tools, item, "owner_notes_read:failed", "docs.read_recent", _err_text(e), "owner request")
        _say(tools, OT.docs_failed("could not read your notes"))
        return True
    audit(tools, item, "owner_notes_read", "docs.read_recent", f"{len(entries)} entries", "owner request")
    for part in OT.notes_list(entries):
        _say(tools, part)
    return True


def _research(tools, item, intent) -> bool:
    q = OT.safe_text((intent.text or "").strip())
    if not q:
        return False
    if tools.docs is None:
        _say(tools, OT.docs_not_ready())
        return True
    if tools.store.is_paused():
        _say(tools, OT.research_paused())
        return True
    if done_before(tools, item, "owner_research_saved"):
        return True
    fn = getattr(tools.llm, "research", None)
    try:
        res = fn(q)  # result is DATA: only stored in Docs and summarised, never acted on
    except Exception as e:
        audit(tools, item, "owner_research:failed", "llm.research", type(e).__name__ if fn else "missing", "owner request")
        _say(tools, OT.research_unavailable())
        return True
    src = "\n".join(f"- {OT.safe_text(s.title)[:100]} {s.url}" for s in res.sources if s.url.startswith("https://"))
    why = _write(tools, "research", f"{_stamp(tools)} {q[:100]}",
                 OT.safe_text(res.answer) + (f"\n\nSources:\n{src}" if src else ""))
    audit(tools, item, "owner_research_saved" if not why else "owner_research_failed", "docs.append", why or "saved", "owner request")
    _say(tools, OT.research_summary(res.answer) if not why else _fail_text(why))
    return True
