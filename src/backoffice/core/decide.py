"""Step 2: decide. Config rules in code first; every result goes through gates.gate().
M1: booking is fully rule-based; every other type goes to the owner, so no LLM call is needed here."""
from __future__ import annotations

import math
import re
from datetime import timedelta
from typing import get_args

from backoffice.contracts.gates import _DISCOUNT, gate, is_trusted_sender
from backoffice.contracts.llm_steps import Classification, Decision, Extraction, Flag
from backoffice.contracts.pipeline import InboundItem, Toolbox
from backoffice.contracts.tools import ActionBlocked

from . import owner_text as OT
from .blocked import blocked_text, calendar_hold
from .scheduling import duration_min, in_hours, is_day_only, local, quote_names, render_time_question, split_services

_VALID_FLAGS = set(get_args(Flag))
_BAD_DATE = re.compile(r"invalid|impossible|end before|before start|past", re.I)


def _edit(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[-1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def is_lookalike(sender: str, trusted: list[str]) -> bool:
    # shortcut: edit distance <= 2 or same label with another TLD, no homoglyph table
    dom = sender.rsplit("@", 1)[-1].strip().lower()
    for t in trusted:
        t = t.rsplit("@", 1)[-1].strip().lower()
        if not t or dom == t:
            continue
        if _edit(dom, t) <= 2 or (dom.split(".")[0] == t.split(".")[0] and dom.split(".")[1:] != t.split(".")[1:]):
            return True
    return False


_REC = {"quote": "send_quote", "invoice": "log_document", "receipt": "log_document",
        "question": "answer_question", "reschedule": "reschedule", "cancel": "cancel_booking"}
_BLOCK = {"unknown_item", "invalid_date", "price_mismatch", "impersonation", "discount_request",
          "payment_detail_change", "amount_mismatch", "broken_data", "unverified_sender"}
_CUR = {"₦": "NGN", "N": "NGN", "NAIRA": "NGN", "$": "USD", "€": "EUR", "£": "GBP"}


def _records(t: str, ext: Extraction, fl: list, mk, tools: Toolbox, item: InboundItem) -> Decision:
    """M5: rule-based decisions for quote/invoice/receipt/question/reschedule/cancel. Anything odd -> owner."""
    cfg, now = tools.config, tools.clock.now()
    prop = _REC[t]

    def owner(why: str) -> Decision:
        return mk("ask_owner", prop, why, needs_owner_because=why)

    if "extraction unavailable" in ext.issues:
        return owner("extraction invalid or unclear")
    names = [n for n, _ in quote_names(cfg, ext)] if t == "quote" else (
        [li.name for li in ext.items] or ([ext.service] if ext.service else []))
    if t in ("quote", "question") and any(cfg.find_service(n) is None for n in names):
        fl.append("unknown_item")
    if t == "quote":
        for li in ext.items:
            s = cfg.find_service(li.name)
            if s and li.quoted_price is not None and li.quoted_price != s.price:
                fl.append("price_mismatch")  # the client's claim is never used
        if _DISCOUNT.search(f"{item.subject}\n{item.body_text}\n{item.body_html}"):
            fl.append("discount_request")
    if t in ("invoice", "receipt"):
        sub, tax, amt = ext.subtotal, ext.tax, ext.amount
        if amt is None or not math.isfinite(amt) or amt <= 0 or not (ext.vendor or "").strip() or ext.issues:
            fl.append("broken_data")
        elif sub is not None and tax is not None and abs(sub + tax - amt) > 0.01:
            fl.append("amount_mismatch")
        cur = (ext.currency or "").strip().upper()
        if cur and _CUR.get(cur, cur) != cfg.currency.upper():
            fl.append("broken_data")
    if t == "reschedule" and ext.requested_start is not None:
        s = local(cfg, ext.requested_start)
        if any(_BAD_DATE.search(i) for i in ext.issues) or s.date() < local(cfg, now).date() or (
                not is_day_only(cfg, ext.requested_start) and s <= now):
            fl.append("invalid_date")
    bad = _BLOCK & set(fl)
    if bad:
        return owner("flagged: " + ", ".join(sorted(bad)))
    if t == "quote":
        if not names:
            return mk("clarify", "clarify", "no items named", clarifying_question="Which services would you like a quote for?")
        qty = [q for _, q in quote_names(cfg, ext)]
        if not all(1 <= q <= 20 for q in qty):
            return owner("quantity outside 1 to 20")
    if t == "question" and not ext.question_topics:
        return owner("question topic not covered by the config")
    if t in ("invoice", "receipt"):
        docs = _docs(tools)
        src = f"{item.id}:"
        if docs is None:
            return owner("could not check for duplicates")
        vend = OT.esc(ext.vendor, 100).lower()  # same normalisation as records._document stores
        if any(d.source_id.startswith(src) for d in docs) or any(
                d.vendor.strip().lower() == vend and d.amount == ext.amount
                and d.date == (ext.document_date or "") for d in docs):
            return owner("possible duplicate: same vendor, amount and date already logged")
    return mk("act", prop, f"{t} handled by rules")


def _docs(tools: Toolbox):
    try:
        return tools.store.list_documents()
    except Exception:
        return None


def decide(classification: Classification, extraction: Extraction, flags: list[str], tools: Toolbox,
           item: InboundItem) -> Decision:
    cfg, now = tools.config, tools.clock.now()
    fl = [f for f in dict.fromkeys([*flags, *extraction.flags]) if f in _VALID_FLAGS]
    trusted = [*cfg.trust.owner_email_domains, *cfg.trust.known_contacts]
    if item.sender and "@" in item.sender and is_lookalike(item.sender, trusted):
        fl.append("impersonation")
    # exec-p4 (a): a failed check, or an unproven From that claims to be us / a known contact, is never acted on alone
    if item.source == "email" and (item.auth == "fail" or (item.auth != "pass" and is_trusted_sender(item.sender, cfg))):
        fl.append("unverified_sender")

    def mk(action, proposed, reason, **kw) -> Decision:
        d = Decision(action=action, proposed=proposed, reason=reason, flags=list(dict.fromkeys(fl)), **kw)
        return gate(d, classification, cfg, fl)

    t = classification.type
    if t == "spam" and classification.confidence >= 0.6:
        return mk("ignore", "label_spam", "classified as spam")
    if t in ("complaint", "refund"):
        return mk("ask_owner", "holding_reply", f"{t} needs the owner", needs_owner_because=f"{t} needs the owner")
    if t in _REC and classification.confidence >= 0.6:
        return _records(t, extraction, fl, mk, tools, item)
    if t != "booking" or classification.confidence < 0.6:
        why = f"type {t} (confidence {classification.confidence:.2f}) is not handled alone in M1"
        if classification.reason.startswith("llm_error"):
            why += f" [{classification.reason}]"  # setup/API fault, not a low-confidence email
        return mk("ask_owner", "none", why, needs_owner_because=why)

    # booking
    svc = cfg.find_service(extraction.service or "") if extraction.service else None
    both = split_services(cfg, extraction.service) if extraction.service and svc is None else None
    if both is None and not extraction.service:  # several distinct known services in the items
        named = list(dict.fromkeys(s.name for s in (cfg.find_service(li.name) for li in extraction.items) if s))
        both = [cfg.find_service(n) for n in named] if len(named) > 1 else None
    if both:  # a booking is one service in one slot: two services go to the owner (exec-p5)
        why = " + ".join(s.name for s in both) + " in one booking"
        return mk("ask_owner", "confirm_booking", why, needs_owner_because=why)
    if extraction.service and svc is None:
        fl.append("unknown_item")
    for li in extraction.items:
        if cfg.find_service(li.name) is None:
            fl.append("unknown_item")
        # quoted_price is never trusted and never used; the email shows the list price only
    st, en = extraction.requested_start, extraction.requested_end
    if any(_BAD_DATE.search(i) for i in extraction.issues) or (st and en and en <= st):
        fl.append("invalid_date")
    need_time = False  # day without a time, or a time outside hours: ask, never flag (gate() would send it to the owner)
    if st is not None:
        s = local(cfg, st)
        day_only = is_day_only(cfg, st)  # convention: 00:00 (local or Z) = no time of day given
        if day_only:
            s = s.replace(hour=0, minute=0, second=0, microsecond=0)
        if s.date() < local(cfg, now).date() or (not day_only and s <= now):
            fl.append("invalid_date")
        elif svc is not None and (day_only or not in_hours(cfg, s, s + timedelta(minutes=duration_min(cfg, svc)))):
            need_time = True
    hard = {"unknown_item", "invalid_date", "price_mismatch", "impersonation", "unverified_sender"} & set(fl)
    if hard:
        return mk("ask_owner", "confirm_booking", "booking request needs the owner",
                  needs_owner_because="flagged: " + ", ".join(sorted(hard)))
    if "extraction unavailable" in extraction.issues:  # invalid extraction: nothing goes to the customer
        why = "extraction invalid or unclear"
        return mk("ask_owner", "none", why, needs_owner_because=why)
    if svc is None:
        return mk("clarify", "clarify", "service missing", clarifying_question="Which service would you like to book?")
    if need_time:
        try:
            q = render_time_question(cfg, tools.calendar, svc, local(cfg, st).replace(hour=0, minute=0, second=0, microsecond=0) if is_day_only(cfg, st) else local(cfg, st), now)
        except ActionBlocked as b:
            if not calendar_hold(b.reason):
                raise
            why = blocked_text(b.reason)  # calendar off: no customer email with unchecked times
            return mk("ask_owner", "confirm_booking", f"held: {why}",
                      needs_owner_because=why + " I cannot check free times, so this is yours to decide.")
        return mk("clarify", "clarify", "time missing or outside hours", clarifying_question=q)
    if st is None:
        return mk("clarify", "clarify", "time missing",
                  clarifying_question=f"What day and time would you like for your {svc.name}?")
    return mk("act", "confirm_booking", "known service, valid time")

