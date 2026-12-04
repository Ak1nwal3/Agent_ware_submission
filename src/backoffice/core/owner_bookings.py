"""exec-p5 W3: owner chat cancel / reschedule / approve-or-reject. The router only supplies lookup keys (a booking id the
owner typed, a client name, an approval id); code resolves them against upcoming bookings and pending cards. Nothing the
model says is a recipient, price or time of day we trust: the email is rendered in code and goes to the stored client.
A cancel or move runs as a hash-bound approval executed at once under the owner's proof, so it takes the same
authorisation, self-check (disclosure, recipient, price, free slot) and audit path as every other action."""
from __future__ import annotations

import re
from contextvars import ContextVar
from datetime import timedelta

from backoffice.contracts.actions import ApprovedAction, CancelArgs, RescheduleArgs
from backoffice.contracts.llm_steps import Extraction, OwnerIntent
from backoffice.contracts.pipeline import InboundItem, Toolbox

from . import approvals as AP, executor as X, owner_text as OT
from .audit import audit
from .scheduling import duration_min, in_hours, is_day_only, local, render_cancel_email, render_reschedule_email


def _say(tools: Toolbox, text: str) -> None:
    X.notify_owner(tools, text, swallow=True)


def _when(cfg, b) -> str:
    return local(cfg, b.start).strftime("%a %d %b %H:%M")


def _upcoming(tools: Toolbox) -> list:
    """(booking, client) pairs: confirmed or moved, not yet over."""
    cfg, now = tools.config, tools.clock.now()
    out = []
    for b in tools.store.list_bookings():
        if b.status in ("confirmed", "moved") and local(cfg, b.end) > now:
            c = tools.store.get_client(b.client_id)
            if c is not None:
                out.append((b, c))
    return sorted(out, key=lambda x: x[0].start)


SIBLINGS: ContextVar[list] = ContextVar("owner_intent_siblings", default=[])  # the OTHER intents of this owner message
_BOOKING_WORDS = r"(?:#|booking|appointment|cancel|reschedule|move|no\.?|number)"
_CARD_WORDS = r"(?:#|task|card|approval|approve|reject|no\.?|number)"


def _typed(n, text: str, words: str = _BOOKING_WORDS, intent: OwnerIntent | None = None) -> bool:
    """The router may only echo an id the owner wrote AS an id: "#12", "booking 12", "task 12" ... never a time ("3pm",
    "12:00", "3.30"), and never a number another intent of the same message already uses for something else."""
    if n is None:
        return False
    for o in SIBLINGS.get():
        if o is not intent and o.kind != getattr(intent, "kind", None) and n in (o.booking_id, o.approval_id):
            return False  # claimed by another request in this message
    pat = (rf"(?<![A-Za-z]){words}\s*#?\s*(?<!\d){int(n)}"
           r"(?![\d:,'\-]|\.\d|[A-Za-z]|\s*(?:[ap]\.?\s?m\b|h\b|o'?clock\b))")
    return re.search(pat, text or "", re.I) is not None


def _owned(intent: OwnerIntent, display: str, email: str) -> bool:
    """An id is only used when the client the owner named (if any) is the one it belongs to."""
    return not (intent.client or "").strip() or _name_hit(intent.client, display, email)


def _name_hit(name: str, display: str, email: str) -> bool:
    """Full name, one whole word of the name, or the email / its local part. Never a substring ("Ann" is not "Joanna")."""
    n = re.sub(r"'s$", "", name.strip().lower())
    d, e = (display or "").strip().lower(), email.strip().lower()
    return bool(n) and (n == d or n in re.findall(r"[a-z0-9]+", d) or n == e or n == e.split("@")[0])


def _which(tools: Toolbox, rows: list, verb: str, head: str) -> str:
    cfg = tools.config
    if not rows:
        return head + " There is nothing upcoming to choose from."
    lines = [f"{i}. #{b.id} {OT.esc(c.name or c.email, 40)} - {b.service}, {_when(cfg, b)}" for i, (b, c) in enumerate(rows[:5], 1)]
    return (head + " Which one?\n" + "\n".join(lines)
            + f"\nReply e.g.\"{verb} booking {rows[0][0].id}\". Nothing was changed.")


def _pick(tools: Toolbox, intent: OwnerIntent, verb: str, text: str = ""):
    """(booking, client) or (None, text for the owner). Zero or several matches -> a numbered question, nothing acts."""
    rows = _upcoming(tools)
    name = (intent.client or "").strip()
    if _typed(intent.booking_id, text, _BOOKING_WORDS, intent):
        hit = [r for r in rows if r[0].id == intent.booking_id]
        if not hit:
            return None, f"I can't find an upcoming booking #{intent.booking_id}. Nothing was changed."
        if _owned(intent, hit[0][1].name or "", hit[0][1].email):
            return hit[0], ""
        named = [r for r in rows if _name_hit(name, r[1].name or "", r[1].email)]  # id and name disagree: act on nothing
        return None, _which(tools, named or rows, verb, f"Booking #{intent.booking_id} is not {OT.esc(name, 40)}'s.")
    if not name:
        return None, _which(tools, rows, verb, f"Which booking should I {verb}?")
    hit = [r for r in rows if _name_hit(name, r[1].name or "", r[1].email)]
    if len(hit) == 1:
        return hit[0], ""
    return None, _which(tools, hit or rows, verb, f"I can't find an upcoming booking for {OT.esc(name, 40)}." if not hit
                        else f"{len(hit)} bookings match {OT.esc(name, 40)}.")


def _run(tools: Toolbox, item: InboundItem, args, b, c, proposed: str, why: str):
    aa = ApprovedAction(proposed=proposed, type="cancel" if proposed == "cancel_booking" else "reschedule", args=args,
                        reply_to=c.email, thread_id=None, message_id=item.id, subject=f"owner chat: {proposed}",
                        client_name=c.name or None, service=b.service, booking_id=b.id)
    ap = AP._add(tools, item, aa, OT.esc(f"{proposed} for {c.name or c.email}", 160), "owner chat command", why)
    r = AP.execute_approved(ap.id, tools)
    if r.outcome != "acted":  # nothing ran: do not leave a card the owner never asked to see
        try:
            tools.store.decide_approval_if_pending(ap.id, "rejected", tools.clock.now())
        except Exception:
            pass
    return r


def cancel(tools: Toolbox, item: InboundItem, intent: OwnerIntent) -> bool:
    cfg = tools.config
    got, text = _pick(tools, intent, "cancel", item.body_text)
    if got is None:
        _say(tools, text)
        return True
    b, c = got
    if not b.calendar_event_id:
        _say(tools, f"{OT.NO} That booking has no calendar event, so I cannot cancel it. Nothing was changed.")
        return True
    subject, body = render_cancel_email(cfg, c.name, b.service, b.start)
    r = _run(tools, item, CancelArgs(booking_id=b.id or 0, subject=subject, body=body, to=c.email), b, c, "cancel_booking",
             "owner asked to cancel by chat")
    audit(tools, item, f"owner_chat_cancel:{r.outcome}", "", f"booking {b.id}", r.detail[:120] or "owner command")
    _say(tools, (f"{OT.OK} Cancelled {OT.esc(c.name or c.email, 40)}'s {b.service} on {_when(cfg, b)} and emailed them."
                 if r.outcome == "acted" else f"{OT.NO} I could not cancel it: {OT.esc(r.detail, 120)} Nothing was changed."))
    return True


def reschedule(tools: Toolbox, item: InboundItem, intent: OwnerIntent) -> bool:
    cfg, now = tools.config, tools.clock.now()
    got, text = _pick(tools, intent, "reschedule", item.body_text)
    if got is None:
        _say(tools, text)
        return True
    b, c = got
    svc = cfg.find_service(b.service)
    if not b.calendar_event_id:
        _say(tools, f"{OT.NO} That booking has no calendar event, so I cannot move it. Nothing was changed.")
        return True
    ns = intent.new_start
    if svc is None or ns is None or is_day_only(cfg, ns):
        _say(tools, f"What day and time should I move {OT.esc(c.name or c.email, 40)}'s {b.service} to? Nothing was changed.")
        return True
    try:  # the booking's own event does not count as busy (a move by less than its length is fine)
        s0 = local(cfg, ns)
        e0 = s0 + timedelta(minutes=duration_min(cfg, svc))
        free = s0 > now and in_hours(cfg, s0, e0) and tools.calendar.is_free(s0, e0, ignore_event_id=b.calendar_event_id)
        slot = (s0, e0) if free else None
    except Exception:
        slot = None
    if slot is None:  # rule 6: never move onto a taken or closed slot
        _say(tools, f"{OT.NO} That time is not free or is outside opening hours, so I did not move it.")
        return True
    subject, body, items = render_reschedule_email(cfg, svc, slot[0], slot[1], c.name)
    args = RescheduleArgs(booking_id=b.id or 0, start=slot[0], end=slot[1], subject=subject, body=body, to=c.email,
                          line_items=[(n, float(p)) for n, p in items])
    r = _run(tools, item, args, b, c, "reschedule", "owner asked to move it by chat")
    audit(tools, item, f"owner_chat_reschedule:{r.outcome}", "", f"booking {b.id}", r.detail[:120] or "owner command")
    _say(tools, (f"{OT.OK} Moved {OT.esc(c.name or c.email, 40)}'s {b.service} to {local(cfg, slot[0]).strftime('%a %d %b %H:%M')} "
                 "and emailed them." if r.outcome == "acted"
                 else f"{OT.NO} I could not move it: {OT.esc(r.detail, 120)} Nothing was changed."))
    return True


def resolve_card(tools: Toolbox, intent: OwnerIntent, text: str = ""):
    """(approval, "") or (None, text). Never guesses between cards; an id counts only if the owner typed it."""
    pend = [a for a in tools.store.list_approvals("pending") if a.kind == "action"]
    name = (intent.client or "").strip()
    by_id = None
    if _typed(intent.approval_id, text, _CARD_WORDS, intent):
        got = [a for a in pend if a.id == intent.approval_id]
        if not got:
            return None, f"I can't find a pending task #{intent.approval_id}."
        try:
            aa0 = AP.load_bound(got[0])
            ok = _owned(intent, aa0.client_name or "", aa0.reply_to)
        except Exception:
            ok = False
        if ok:
            return got[0], ""
        by_id = got[0]  # named client and card disagree: act on nothing
    hit = []
    for a in pend:
        try:
            aa = AP.load_bound(a)
        except Exception:
            continue
        if name and _name_hit(name, aa.client_name or "", aa.reply_to):
            hit.append(a)
    if len(hit) == 1:
        return hit[0], ""
    rows = hit or pend
    if by_id is not None:
        rows = hit or pend
    if not rows:
        return None, "There is no pending task to approve or reject."
    lines = [f"{i}. #{a.id} {OT.esc(a.action_proposed, 80)}" for i, a in enumerate(rows[:5], 1)]
    return None, ("Which one?\n" + "\n".join(lines)
                  + "\nReply with the task number, for example \"<number> 1\" to approve or \"<number> 3\" to reject.")
