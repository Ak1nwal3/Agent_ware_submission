<<<<<<< HEAD
"""Step 2: decide. Config rules in code first; every result goes through gates.gate().
M1: booking is fully rule-based; every other type goes to the owner, so no LLM call is needed here."""
from __future__ import annotations

import re
from datetime import timedelta
from typing import get_args

from backoffice.contracts.gates import gate
from backoffice.contracts.llm_steps import Classification, Decision, Extraction, Flag
from backoffice.contracts.pipeline import InboundItem, Toolbox

from .scheduling import duration_min, in_hours, local

_VALID_FLAGS = set(get_args(Flag))
_BAD_DATE = re.compile(r"invalid|impossible|date|end before|before start|past", re.I)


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
    if st is not None and svc is not None:
        s = local(cfg, st)
        if s <= now or not in_hours(cfg, s, s + timedelta(minutes=duration_min(cfg, svc))):
            fl.append("invalid_date")  # past, or outside opening hours
    elif st is not None and s_past(cfg, st, now):
        fl.append("invalid_date")
    if {"unknown_item", "invalid_date", "price_mismatch", "impersonation"} & set(fl):
        return mk("ask_owner", "confirm_booking", "booking request needs the owner", needs_owner_because="flagged request")
    if "extraction unavailable" in extraction.issues:  # invalid extraction: nothing goes to the customer
        why = "extraction invalid or unclear"
        return mk("ask_owner", "none", why, needs_owner_because=why)
    if svc is None:
        return mk("clarify", "clarify", "service missing", clarifying_question="Which service would you like to book?")
    if st is None:
        return mk("clarify", "clarify", "time missing",
                  clarifying_question=f"What day and time would you like for your {svc.name}?")
    return mk("act", "confirm_booking", "known service, valid time")


def s_past(cfg, st, now) -> bool:
    return local(cfg, st) <= now
=======
"""Step 2: decide using the owner's rules.

The LLM proposes; ``contracts.gates.gate`` is the deterministic authority and runs on every
decision (rule 1: no shortcut around step 4). Invalid output becomes ``Decision.unclear()``,
which always means ``ask_owner``.
"""
from __future__ import annotations

from datetime import datetime

from ..contracts.config import BusinessConfig
from ..contracts.gates import gate
from ..contracts.llm_steps import Classification, Decision, Extraction
from ..contracts.pipeline import InboundItem
from . import prompts


def decide(
    llm,
    cfg: BusinessConfig,
    item: InboundItem,
    clean_text: str,
    classification: Classification,
    extraction: Extraction,
    flags: list[str],
    now: datetime,
) -> Decision:
    try:
        proposed = llm.complete(
            prompts.DECIDE_SYSTEM,
            prompts.decide_user(cfg, item, clean_text, classification, extraction, flags, now),
            Decision,
        )
        if not isinstance(proposed, Decision):
            proposed = Decision.unclear()
    except Exception:
        proposed = Decision.unclear()
    return gate(proposed, classification, cfg, flags)
>>>>>>> ca2eb7e (messages)
