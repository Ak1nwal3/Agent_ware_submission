"""Deterministic safety gates (rules 2, 5, 6, 7, 8, 12). Pure code, no LLM. Core and pause_guard call these."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Iterable

from .config import AutonomyAction, BusinessConfig
from .db import Store
from .llm_steps import ActionKind, Classification, Decision, Flag, SelfCheckResult
from .pipeline import CANARY_PATTERN, InboundItem, RedactSecrets
from .tools import ActionBlocked, CalendarClient, Clock

# Every ActionKind maps to an autonomy rule. Unmapped/unsafe kinds map to "outside_rules" (never alone).
# holding_reply -> "complaint": it is sent, but an owner approval/alert is always created too.
ACTION_AUTONOMY: dict[ActionKind, AutonomyAction | None] = {
    "confirm_booking": "booking", "reschedule": "reschedule", "cancel_booking": "cancel",
    "send_quote": "standard_quote", "log_document": "logging", "answer_question": "answer_question",
    "holding_reply": "complaint", "clarify": "answer_question", "label_spam": "label",
    "triage_summary": "logging", "owner_command": "outside_rules", "none": None,
}
FORCE_OWNER_FLAGS: set[str] = {"discount_request", "unknown_item", "impersonation",
                               "injection_attempt", "price_mismatch", "invalid_date",
                               "payment_detail_change", "amount_mismatch", "unverified_sender"}

# exec-p4: no-reply senders and the owner blocklist. Pure code, no LLM.
_NOREPLY = re.compile(  # exec-p5: no-reply markers anywhere in the local part; system names stay start-anchored
    r"(?<![a-z0-9])(?:no[-_.]?reply|do[-_.]?not[-_.]?reply)(?![a-z0-9])"
    r"|^(?:mailer[-_.]?daemon|postmaster|bounces?)(?![a-z0-9])")
_DOMAIN = re.compile(r"[a-z0-9][a-z0-9.-]*\.[a-z0-9-]{2,}")


# shortcut: fixed list of shared free-mail providers, add a domain here if a new one shows up.
SHARED_MAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "ymail.com", "outlook.com", "hotmail.com",
    "live.com", "msn.com", "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com", "gmx.com",
    "zoho.com", "yandex.com", "mail.com"})


def normalise_address(raw: str) -> str:
    """One plain address, lower case, +tag removed from the local part ("A+x@Y.com" -> "a@y.com"). "" if it is not one."""
    a = (raw or "").strip().strip("<>").lower()
    if a.count("@") != 1 or any(c.isspace() for c in a):
        return ""
    local, dom = a.split("@")
    local = local.split("+", 1)[0]
    return f"{local}@{dom}" if local and _DOMAIN.fullmatch(dom) else ""


def normalise_entry(raw: str) -> str:
    """A blocklist entry: "x@y.com" or "@y.com" (domain and its subdomains). "" if invalid."""
    e = (raw or "").strip().lower()
    if e.startswith("@"):
        return e if _DOMAIN.fullmatch(e[1:]) else ""
    return normalise_address(e)


def _entry_matches(e: str, addr: str, dom: str) -> bool:
    return bool(e) and (e == addr or (e.startswith("@") and (dom == e[1:] or dom.endswith("." + e[1:]))))


def blocked_by(sender: str, cfg: BusinessConfig) -> str:
    """"" = not blocked, else the reason: "no-reply address" or "blocklist: <entry>". Unparseable senders are not blocked here."""
    addr = normalise_address(sender)
    if not addr:
        return ""
    local, dom = addr.split("@")
    if _NOREPLY.search(local):
        return "no-reply address"
    for raw in cfg.blocklist:
        e = normalise_entry(raw)  # tolerate a hand-edited yaml entry
        if _entry_matches(e, addr, dom):
            return f"blocklist: {e}"
    return ""


def is_trusted_sender(sender: str, cfg: BusinessConfig) -> bool:
    """The business's own address or domain, an owner email domain, or a known contact (address, or domain when it has no local part)."""
    addr = normalise_address(sender)
    if not addr:
        return False
    dom = addr.split("@")[1]
    shared = dom in SHARED_MAIL_DOMAINS  # a free-mail domain is never trusted as a whole, only by exact address
    for raw in (cfg.contact.email, *cfg.trust.known_contacts, *cfg.trust.owner_email_domains):
        e = normalise_entry(raw if "@" in raw else "@" + raw.strip().lstrip("@"))
        if _entry_matches(e, addr, dom) and not (shared and e.startswith("@")):
            return True
    own = normalise_address(cfg.contact.email)
    return bool(own) and not shared and dom == own.split("@")[1]


_CUR = r"(?:(?i:NGN|USD|EUR|GBP)|₦|\$|€|£|\bN(?=\s?\d))"  # "N" is case-sensitive so "in 5pm" is not a price
# shortcut: fixed currency list; a config currency outside it is not scanned, add it here.
# Groups: 1 prefixed amount, 2 suffixed amount, 3 "5k", 4 bare comma-grouped number ("5,000").
_AMOUNT = re.compile(rf"{_CUR}\s?(\d[\d,]*(?:\.\d+)?)|(\d[\d,]*(?:\.\d+)?)\s?(?i:NGN|USD|EUR|GBP|naira)\b"
                     r"|\b(\d+(?:\.\d+)?)\s?(?i:k)\b|(?<![\d,.])(\d{1,3}(?:,\d{3})+)(?![\d,])")
_AMOUNT_WORDS = re.compile(r"\b(?:hundred|thousand|million)\s+(?:naira|dollars?|euros?|pounds?|NGN|USD)\b", re.I)
_DISCOUNT = re.compile(r"\d+\s?%|percent|discount|\bpromo\b|\bcoupon\b|\bhalf price\b|\bfree of charge\b|\b\d+\s?off\b"
                       r"|\bfor free\b|\bcomplimentary\b|\bon the house\b|\bwaive[ds]?\b|\bcheaper\b|\breduced? (?:to|price|rate)\b"
                       r"|\breduction\b|\bslash(?:ed|ing)?\b|\blower (?:price|rate)\b|\bspecial (?:price|rate|deal)\b"
                       r"|\bmoney off\b|\boff (?:the|your) (?:price|total|bill|cost)\b|\bno charge\b",
                       re.I)
_REFUND = re.compile(r"\b(?:we(?:'ll| will| shall)|i(?:'ll| will)) (?:refund|reimburse)\b|\brefund(?:ing)? you\b"
                     r"|\bmoney back\b|\b(?:full|complete) refund\b|\bwill be (?:refunded|reimbursed)\b"
                     r"|\byou(?:'ll| will) be refunded\b", re.I)


def gate(decision: Decision, classification: Classification, cfg: BusinessConfig,
         flags: Iterable[Flag] = ()) -> Decision:
    """Downgrade an LLM `act` to `ask_owner` unless code agrees it is allowed; complaints, refunds and
    risky flags go to the owner whatever the LLM chose, even "ignore" (rules 4, 5). Plain spam may be ignored."""
    if decision.action == "ask_owner":
        return decision
    allflags = set(flags) | set(decision.flags)
    why = None
    if classification.type in ("complaint", "refund"):
        why = f"{classification.type} needs the owner"
    elif allflags & FORCE_OWNER_FLAGS and not (
            classification.type == "spam" and decision.action == "ignore"
            and not allflags & (FORCE_OWNER_FLAGS - {"injection_attempt", "unverified_sender"})):  # trap 04: labelled spam stays ignored
        why = "flagged: " + ", ".join(sorted(allflags & FORCE_OWNER_FLAGS))
    elif decision.action == "act":
        kind = ACTION_AUTONOMY.get(decision.proposed, "outside_rules")
        if kind is None:
            why = "no action proposed"
        elif kind in cfg.autonomy.never or kind not in cfg.autonomy.acts_alone:
            why = f"{kind} is not in acts_alone"
    if why is None:
        return decision
    return decision.model_copy(update={"action": "ask_owner", "needs_owner_because": why,
                                       "reason": f"{decision.reason} [gate: {why}]"})


def compute_self_check(
    cfg: BusinessConfig, item: InboundItem, *, to: str, body: str, tone_polite: bool,
    line_items: Iterable[tuple[str, float]] = (), slot: tuple[datetime, datetime] | None = None,
    calendar: CalendarClient | None = None, known_recipients: Iterable[str] = (),
    redact: RedactSecrets, discount_approved: bool = False, own_event_id: str | None = None,
) -> SelfCheckResult:
    """Everything except tone_polite is computed here. `to` must equal item.sender or a known thread
    recipient (never Extraction.client_email). line_items are (name, price) pairs about to be sent."""
    issues: list[str] = []
    allowed = {item.sender.strip().lower(), *(r.strip().lower() for r in known_recipients)} - {""}
    right = to.strip().lower() in allowed
    price_ok = True
    for name, price in line_items:
        svc = cfg.find_service(name)
        if svc is None or svc.price != price:
            price_ok = False
            issues.append(f"price/item not on list: {name}")
    # Every currency amount in the body must be a list price or the line-item total (rule 2).
    # With no line items nothing is allowed: a priced reply must carry its line items.
    allowed_amounts = ({p for n, p in line_items if cfg.find_service(n)} | {sum(p for _, p in line_items)}) if line_items else set()
    for m in _AMOUNT.finditer(body):
        raw = m.group(1) or m.group(2) or m.group(3) or m.group(4)
        try:
            val = float(raw.replace(",", "")) * (1000 if m.group(3) else 1)
        except ValueError:
            val = None
        if val not in allowed_amounts:
            price_ok = False
            issues.append(f"amount in body not on price list: {raw}")
    if _AMOUNT_WORDS.search(body):
        price_ok = False
        issues.append("amount written in words")
    if _REFUND.search(body):
        price_ok = False
        issues.append("refund promise needs the owner")
    if not discount_approved and _DISCOUNT.search(body):
        price_ok = False
        issues.append("discount wording without an approved approval")
    free = True
    if slot is not None:
        free = calendar is not None and (calendar.is_free(*slot) if own_event_id is None
                                         else calendar.is_free(*slot, ignore_event_id=own_event_id))
    disclosed = cfg.ai_disclosure in body
    clean = not CANARY_PATTERN.search(body) and redact(body) == body
    for ok, msg in ((right, "recipient is not the sender/known thread"), (free, "slot not free"),
                    (disclosed, "AI disclosure missing"), (clean, "secret or canary in body")):
        if not ok:
            issues.append(msg)
    return SelfCheckResult(right_customer=right, price_matches_list=price_ok, slot_free=free,
                           tone_polite=tone_polite, ai_disclosure_present=disclosed,
                           no_secrets_or_forbidden_recipients=clean, issues=issues)


def check_send(store: Store, cfg: BusinessConfig, clock: Clock, body: str) -> None:
    """The single send gate (rules 7, 8, 12). tools/pause_guard.py calls it before MailClient.send and
    create_draft, then calls Store.record_email_sent after a successful send. Order matters."""
    if store.is_paused():
        raise ActionBlocked("paused")
    if store.emails_sent_since(clock.now() - timedelta(hours=1)) >= cfg.email_rate_limit_per_hour:
        raise ActionBlocked("rate_limited")
    if cfg.ai_disclosure not in body:
        raise ActionBlocked("no_disclosure")
