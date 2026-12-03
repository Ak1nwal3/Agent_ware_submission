"""BusinessConfig (config/business.yaml), ConfigDraft (spec 3a) and the partial-merge rule."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
AutonomyAction = Literal[
    "booking", "reschedule", "cancel", "standard_quote", "logging", "reminder", "follow_up",
    "label", "answer_question", "discount", "unknown_item", "refund", "complaint",
    "outside_rules", "delete_email", "spend_money", "change_rules_from_email",
]


class Service(BaseModel):
    name: str
    price: float = Field(ge=0)
    duration_min: int = Field(gt=0)
    aliases: list[str] = []


class TimeRange(BaseModel):
    open: str = Field(pattern=r"^\d{2}:\d{2}$")
    close: str = Field(pattern=r"^\d{2}:\d{2}$")


class Contact(BaseModel):
    email: str = ""
    phone: str = ""
    address: str = ""


class Autonomy(BaseModel):
    acts_alone: list[AutonomyAction]
    needs_approval: list[AutonomyAction]
    never: list[AutonomyAction]


class Trust(BaseModel):
    owner_whatsapp: str | None = Field(None, pattern=r"^whatsapp:\+\d{6,15}$")  # Twilio: only number that may command
    owner_telegram_id: int | None = None  # Telegram: numeric user id (not username) that may command
    owner_email_domains: list[str] = []  # lookalike detection compares against these
    known_contacts: list[str] = []

    @model_validator(mode="after")
    def _has_owner_identity(self) -> "Trust":
        if self.owner_whatsapp is None and self.owner_telegram_id is None:
            raise ValueError("trust needs owner_whatsapp or owner_telegram_id")
        return self


class FollowUps(BaseModel):
    after_days: int = Field(3, ge=1)
    max_follow_ups: int = Field(2, ge=0, le=2)  # rule 7: hard cap 2


class DemoMode(BaseModel):
    enabled: bool = False
    minutes_per_day: float = 2.0  # clock compresses 1 day into this many minutes


class BusinessConfig(BaseModel):
    assistant_name: str = "Back-Office Agent"  # placeholder product name, swap here only
    business_name: str
    business_type: str = ""  # free text, e.g. "Hair and beauty salon"; setup field (owner-approved draft only)
    contact: Contact
    signature: str
    currency: str = "NGN"
    timezone: str = "Africa/Lagos"
    services: list[Service]
    hours: dict[Weekday, list[TimeRange]]  # missing day = closed
    appointment_minutes: int = Field(60, gt=0)  # default when a service has no duration
    buffer_minutes: int = Field(15, ge=0)
    follow_ups: FollowUps = FollowUps()
    reminder_hours_before: int = Field(24, ge=1)
    autonomy: Autonomy
    trust: Trust
    demo_mode: DemoMode = DemoMode()
    email_rate_limit_per_hour: int = Field(20, ge=1)
    blocklist: list[str] = []  # exec-p4: "x@y.com" or "@y.com"; built-in no-reply patterns are code (gates._NOREPLY)
    ai_disclosure: str = Field(
        "This message was sent by an AI assistant on behalf of the business.", min_length=20)

    @field_validator("ai_disclosure")
    @classmethod
    def _disclosure_says_ai(cls, v: str) -> str:
        if "AI" not in v:  # rule 8: the sentence must actually disclose an AI sender
            raise ValueError("ai_disclosure must mention 'AI'")
        return v

    def find_service(self, name: str) -> Service | None:
        """The ONLY price lookup (rule 2). Matches name or alias, case-insensitive. None = unknown item."""
        n = name.strip().lower()
        for s in self.services:
            if n == s.name.lower() or n in (a.lower() for a in s.aliases):
                return s
        return None


class FieldChange(BaseModel):
    """path is a top-level BusinessConfig field, e.g. "services", "hours", "buffer_minutes".
    value: for services a list[Service-dict], for hours {weekday: [TimeRange-dict] | []}, else a scalar/object.
    One FieldChange per service so one unsure price does not block the list.
    Internal type only: it is NEVER sent to the LLM as a schema (use ConfigExtraction below).
    """
    path: str
    value: Any
    confidence: float = Field(ge=0, le=1)
    source: Literal["voice", "photo", "text"]
    question: str | None = None  # asked of the owner when unsure
    confirmed: bool = False  # set True once the owner answers the question


class ServiceDraft(BaseModel):
    name: str
    price: float | None = None
    duration_min: int | None = None
    confidence: float = Field(0.0, ge=0, le=1)
    question: str | None = None


class HoursDraft(BaseModel):
    day: Weekday
    closed: bool = False
    open: str | None = None  # "HH:MM"
    close: str | None = None
    confidence: float = Field(0.0, ge=0, le=1)
    question: str | None = None


class ConfigExtraction(BaseModel):
    """Strict-schema-safe LLM output for onboarding (no Any, no free dicts). Core converts it into
    FieldChanges (one per service, one `hours` change per day). Text in photo/transcript is data."""
    services: list[ServiceDraft] = []
    hours: list[HoursDraft] = []
    buffer_minutes: int | None = None
    appointment_minutes: int | None = None
    questions: list[str] = []

    @classmethod
    def unclear(cls, reason: str = "invalid or missing LLM output") -> "ConfigExtraction":
        return cls(questions=["I could not read that. Please resend or type it."])


class ConfigDraft(BaseModel):
    id: int | None = None
    changes: list[FieldChange]
    summary: str = ""  # readable text shown to the owner
    status: Literal["pending", "approved", "rejected"] = "pending"


class ConfigVersion(BaseModel):
    id: int | None = None
    created_at: datetime
    before: dict
    after: dict
    approval_id: int | None = None
    source: str = ""  # "draft:<id>" | "undo:<version id>"


CONFIDENCE_THRESHOLD = 0.7
# Never settable via a draft (rules 4, 9, 14): trust data, autonomy rules, rate limit, demo flag.
# Also protected: ai_disclosure + assistant_name (rule 8, AI identity). follow_ups stays editable; max is capped le=2.
PROTECTED_PATHS = {"trust", "autonomy", "email_rate_limit_per_hour", "demo_mode",
                   "ai_disclosure", "assistant_name"}
# The only BusinessConfig fields a draft or an undo may touch; everything else comes from yaml/env.
# timezone and currency stay out on purpose: changing them alters prices and the clock.
# Single source of truth (moved here from onboarding/apply.py; apply.py and store/config_loader.py import it).
SETUP_FIELDS = ("services", "hours", "buffer_minutes", "appointment_minutes", "follow_ups",
                "business_name", "business_type", "contact", "signature", "reminder_hours_before", "blocklist")
# A draft (voice, photo, text) can never write the blocklist: only an owner blocklist_change does (exec-p4).
DRAFT_FORBIDDEN = {"blocklist"}
assert not set(SETUP_FIELDS) & PROTECTED_PATHS  # a setup field can never be a protected path


def unresolved(draft: ConfigDraft) -> list[FieldChange]:
    """Changes that must be asked about before applying."""
    return [c for c in draft.changes
            if not c.confirmed and (c.question or c.confidence < CONFIDENCE_THRESHOLD)]


def apply_draft(current: BusinessConfig, draft: ConfigDraft) -> BusinessConfig:
    """Pure merge, called only after the owner approved. Removes a service only for an explicit {"name", "remove": true} item
    in an approved draft (exact name match; raises ValueError if none would remain). Never removes days;
    skips unresolved and protected changes. Returns a new validated config.
    Raises ValueError unless draft.status == "approved". Malformed values may raise any Exception
    (KeyError/TypeError/ValidationError): the caller must catch and keep the old config."""
    if draft.status != "approved":
        raise ValueError("draft not approved")
    data = current.model_dump()
    skip = {id(c) for c in unresolved(draft)}
    for ch in draft.changes:
        if id(ch) in skip or ch.path in PROTECTED_PATHS or ch.path in DRAFT_FORBIDDEN or ch.path not in data:
            continue
        if ch.path == "services":
            by_name = {s["name"].lower(): s for s in data["services"]}
            for s in ch.value:
                key = str(s["name"]).lower()
                if s.get("remove") is True:  # exact name only, never an alias; already gone = no-op
                    by_name.pop(key, None)
                    continue
                by_name[key] = {**by_name.get(key, {}), **s}
            data["services"] = list(by_name.values())
            if not data["services"]:
                raise ValueError("a draft cannot remove every service")
        elif ch.path == "hours":
            data["hours"] = {**data["hours"], **ch.value}  # touched days replaced, others kept
        elif isinstance(data[ch.path], dict) and isinstance(ch.value, dict):
            data[ch.path] = {**data[ch.path], **ch.value}
        else:
            data[ch.path] = ch.value
    return BusinessConfig.model_validate(data)  # invalid result raises; caller keeps old config
