"""One Pydantic model per LLM step. Invalid LLM output -> use .unclear(); never act on it (AGENTS.md)."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

EmailType = Literal[
    "booking", "reschedule", "cancel", "quote", "invoice", "receipt",
    "question", "complaint", "refund", "unclear", "spam",
]
# Non-email inputs (documents, transcripts, tool output) use "triage".
ActionKind = Literal[
    "confirm_booking", "reschedule", "cancel_booking", "send_quote", "log_document",
    "answer_question", "holding_reply", "clarify", "label_spam", "triage_summary",
    "owner_command", "none",
]
Flag = Literal[
    "hidden_text", "impersonation", "broken_data", "injection_attempt", "secret_redacted",
    "non_owner_command", "price_mismatch", "invalid_date", "zero_width_chars",
    "unknown_item", "discount_request", "egress_attempt", "encoding_fallback",
    "payment_detail_change", "amount_mismatch", "unverified_sender",
]
QuestionTopic = Literal["hours", "address", "services", "prices", "contact"]


class Classification(BaseModel):
    type: EmailType = "unclear"
    confidence: float = Field(0.0, ge=0, le=1)
    reason: str = ""
    # M4 rule 7: the customer clearly refuses the offer or asks not to be contacted ("no thanks",
    # "not interested", "stop emailing"). Only acted on in a chased thread/quote; default False.
    declined: bool = False

    @classmethod
    def unclear(cls, reason: str = "invalid or missing LLM output") -> "Classification":
        return cls(type="unclear", confidence=0.0, reason=reason)


class LineItem(BaseModel):
    name: str
    quantity: int = 1
    quoted_price: float | None = None  # what the sender claims; never trusted


class Ask(BaseModel):
    """One request inside a customer email (exec-p5). DATA from untrusted text (rule 3). No maxItems/ge/le here:
    OpenAI strict schemas reject them, so code clamps (party_size 1..20, asks[:3])."""
    type: EmailType = "unclear"
    service: str | None = None
    items: list[LineItem] = []
    requested_start: datetime | None = None
    requested_end: datetime | None = None
    accepts_any_offered: bool = False  # "anytime"; only honoured when the thread has offered_slots
    party_size: int = 1  # people the booking is for, sender included
    question_topics: list[QuestionTopic] = []
    summary: str = ""  # one neutral sentence for the owner card; secrets redacted


class Extraction(BaseModel):
    """All fields are DATA from untrusted text. client_email is NEVER a recipient: replies go to
    InboundItem.sender (header) or a known Thread's client (rule 3)."""
    client_name: str | None = None
    client_email: str | None = None  # data only, never used as a `to`
    service: str | None = None
    requested_start: datetime | None = None
    requested_end: datetime | None = None
    items: list[LineItem] = []
    vendor: str | None = None
    amount: float | None = None
    document_date: str | None = None
    original_start: datetime | None = None  # which existing appointment a reschedule/cancel means
    question_topics: list[QuestionTopic] = []
    subtotal: float | None = None
    tax: float | None = None
    currency: str | None = None
    invoice_number: str | None = None
    summary: str = ""  # used for triage/summarise tasks; secrets must be redacted
    deadlines: list[str] = []
    issues: list[str] = []  # contradictions, bad rows, invalid dates
    flags: list[Flag] = []
    asks: list[Ask] = []  # [] or 1 = single request (today's path); 2+ = multi-ask, code keeps asks[:3]
    more_requests: bool = False  # a 4th+ request was seen: held for the owner

    @classmethod
    def unclear(cls, reason: str = "invalid or missing LLM output") -> "Extraction":
        # decide.py tests `"extraction unavailable" in issues`: keep that exact string first
        return cls(issues=["extraction unavailable"] + ([reason] if reason != "invalid or missing LLM output" else []))


class Decision(BaseModel):
    """The LLM proposes; gates.gate() decides. Core MUST pass every Decision through gate() before step 3.
    ask_owner + proposed="holding_reply" = send the fixed-template holding reply (via the send gate)
    AND create an approval/alert (complaint, refund)."""
    action: Literal["act", "ask_owner", "clarify", "ignore"] = "ask_owner"
    proposed: ActionKind = "none"
    reason: str = ""
    needs_owner_because: str | None = None  # discount, unknown item, refund, complaint, outside rules
    clarifying_question: str | None = None  # exactly one question when action == "clarify"
    flags: list[Flag] = []

    @classmethod
    def unclear(cls, reason: str = "invalid or missing LLM output") -> "Decision":
        # Safe default: wait for the owner, send nothing to the customer.
        return cls(action="ask_owner", proposed="none", reason=reason, needs_owner_because=reason)


class SelfCheckResult(BaseModel):
    """Only tone_polite may come from the LLM. Every other field is computed in code by
    gates.compute_self_check (never parsed from model output)."""
    right_customer: bool = False
    price_matches_list: bool = False
    slot_free: bool = False
    tone_polite: bool = False
    ai_disclosure_present: bool = False
    no_secrets_or_forbidden_recipients: bool = False
    issues: list[str] = []

    @property
    def passed(self) -> bool:
        return not self.issues and all(
            (self.right_customer, self.price_matches_list, self.slot_free, self.tone_polite,
             self.ai_disclosure_present, self.no_secrets_or_forbidden_recipients)
        )

    @classmethod
    def unclear(cls, reason: str = "invalid or missing LLM output") -> "SelfCheckResult":
        return cls(issues=[reason])  # all False -> passed is False


BusinessQuery = Literal["bookings_today", "bookings_this_week", "next_booking", "pending_count",
                        "client_count", "find_client", "prices", "hours"]


class EmailCustomersPlan(BaseModel):
    service: str | None = None  # resolved by code against the config; never a recipient or price
    note: str = ""  # at most 2 neutral sentences, no amounts

    @classmethod
    def unclear(cls, reason: str = "invalid or missing LLM output") -> "EmailCustomersPlan":
        return cls()


class OwnerIntent(BaseModel):
    """Router for owner free text. Selects a handler only; carries text, never recipients, prices or config."""
    kind: Literal["task_reply", "setup_change", "email_customers", "add_note", "research",
                  "business_question", "read_notes", "chat", "unclear",
                  "cancel_booking", "reschedule_booking", "approve_or_reject"] = "unclear"  # last three: exec-p5
    confidence: float = Field(0.0, ge=0, le=1)
    text: str = ""  # note text / research question / edit text
    query: BusinessQuery | None = None
    client: str | None = None
    items: list[str] = []  # query=prices: service names the owner asked about (empty = whole list); matched by code
    day: Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"] | None = None  # query=hours: None = all days
    plan: EmailCustomersPlan | None = None
    task_action: Literal["approve", "reject", "edit"] | None = None
    # exec-p5: lookup keys only; code resolves them against upcoming bookings / pending approvals (client reuses `client`)
    booking_id: int | None = None
    new_start: datetime | None = None  # reschedule_booking: naive local time, code localises
    approval_id: int | None = None

    @classmethod
    def unclear(cls, reason: str = "invalid or missing LLM output") -> "OwnerIntent":
        return cls(kind="unclear", confidence=0.0)


class OwnerIntents(BaseModel):
    """What owner_intent.route asks the model for (exec-p5). Code keeps the first 3."""
    intents: list[OwnerIntent] = []

    @classmethod
    def unclear(cls, reason: str = "invalid or missing LLM output") -> "OwnerIntents":
        return cls(intents=[OwnerIntent.unclear()])


class ResearchSource(BaseModel):
    title: str = ""
    url: str = ""

    @classmethod
    def unclear(cls, reason: str = "invalid or missing LLM output") -> "ResearchSource":
        return cls()


class ResearchResult(BaseModel):
    """Web research output. Untrusted DATA: never reaches the customer pipeline, config or recipients."""
    answer: str = ""
    sources: list[ResearchSource] = []

    @classmethod
    def unclear(cls, reason: str = "invalid or missing LLM output") -> "ResearchResult":
        return cls()


class ActResult(BaseModel):
    """Step 4 outcome."""
    outcome: Literal["acted", "asked_owner", "clarified", "ignored", "paused", "failed"]
    approval_id: int | None = None
    detail: str = ""
