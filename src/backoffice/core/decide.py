"""Step 2: decide. Config rules in code first; every result goes through gates.gate().
M1: booking is fully rule-based; every other type goes to the owner, so no LLM call is needed here."""
from __future__ import annotations

import re
from datetime import timedelta
from typing import get_args

from backoffice.contracts.gates import gate
from backoffice.contracts.llm_steps import Classification, Decision, Extraction, Flag
from backoffice.contracts.pipeline import InboundItem, Toolbox

from .scheduling import duration_min, in_hours, is_day_only, local, render_time_question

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


def decide(classification: Classification, extraction: Extraction, flags: list[str], tools: Toolbox,
           item: InboundItem) -> Decision:
    cfg, now = tools.config, tools.clock.now()
    fl = [f for f in dict.fromkeys([*flags, *extraction.flags]) if f in _VALID_FLAGS]
    trusted = [*cfg.trust.owner_email_domains, *cfg.trust.known_contacts]
    if item.sender and "@" in item.sender and is_lookalike(item.sender, trusted):
        fl.append("impersonation")

    def mk(action, proposed, reason, **kw) -> Decision:
        d = Decision(action=action, proposed=proposed, reason=reason, flags=list(dict.fromkeys(fl)), **kw)
        return gate(d, classification, cfg, fl)

    t = classification.type
    if t == "spam" and classification.confidence >= 0.6:
        return mk("ignore", "label_spam", "classified as spam")
    if t in ("complaint", "refund"):
        return mk("ask_owner", "holding_reply", f"{t} needs the owner", needs_owner_because=f"{t} needs the owner")
    if t != "booking" or classification.confidence < 0.6:
        why = f"type {t} (confidence {classification.confidence:.2f}) is not handled alone in M1"
        if classification.reason.startswith("llm_error"):
            why += f" [{classification.reason}]"  # setup/API fault, not a low-confidence email
        return mk("ask_owner", "none", why, needs_owner_because=why)

    # booking
    svc = cfg.find_service(extraction.service or "") if extraction.service else None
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
    if {"unknown_item", "invalid_date", "price_mismatch", "impersonation"} & set(fl):
        return mk("ask_owner", "confirm_booking", "booking request needs the owner", needs_owner_because="flagged request")
    if "extraction unavailable" in extraction.issues:  # invalid extraction: nothing goes to the customer
        why = "extraction invalid or unclear"
        return mk("ask_owner", "none", why, needs_owner_because=why)
    if svc is None:
        return mk("clarify", "clarify", "service missing", clarifying_question="Which service would you like to book?")
    if need_time:
        q = render_time_question(cfg, tools.calendar, svc, local(cfg, st).replace(hour=0, minute=0, second=0, microsecond=0) if is_day_only(cfg, st) else local(cfg, st), now)
        return mk("clarify", "clarify", "time missing or outside hours", clarifying_question=q)
    if st is None:
        return mk("clarify", "clarify", "time missing",
                  clarifying_question=f"What day and time would you like for your {svc.name}?")
    return mk("act", "confirm_booking", "known service, valid time")

