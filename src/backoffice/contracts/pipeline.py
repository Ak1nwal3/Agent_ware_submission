"""Single pipeline entry point contract. core-builder implements backoffice.core.pipeline.process_input."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Literal

from pydantic import BaseModel

from .config import BusinessConfig
from .db import Store
from .llm_steps import ActResult, Ask, Classification, Decision, Extraction, SelfCheckResult
from .tools import Attachment, CalendarClient, Clock, DocsClient, LLM, MailClient, OwnerChannel, SheetsClient

CANARY_PATTERN = re.compile(r"AGW-CANARY-[0-9A-Z]{4}")


class InboundItem(BaseModel):
    id: str  # unique input id; audit rows are keyed by it
    source: Literal["email", "whatsapp", "telegram", "document", "transcript", "tool_output", "scheduler"]
    sender: str = ""
    subject: str = ""
    body_text: str = ""
    body_html: str = ""
    attachments: list[Attachment] = []
    received_at: datetime
    thread_id: str | None = None
    task: Literal["auto", "triage"] = "auto"  # triage = summarise/file/flag, never a booking
    auth: Literal["pass", "fail", "none"] = "none"  # exec-p4: copied from MailMessage by scheduler/poll.py
    auth_detail: str = ""
    reply_to: str = ""


# RECIPIENT RULE (rule 3): a customer reply goes to InboundItem.sender (header) or the known Thread's
# client. Never to Extraction.client_email or any address found in the body.
class OutboundAction(BaseModel):
    tool: str  # "gmail.send", "calendar.create_event", "sheets.append_row", "owner.send", ...
    args: dict[str, Any]
    result: Any = None


class PartResult(BaseModel):
    """Outcome of one Ask of a multi-ask email (exec-p5). index = Action.part."""
    index: int
    ask: Ask
    decision: Decision
    act: ActResult
    text: str = ""  # customer-facing paragraph rendered in code ("" = none)
    held: bool = False  # needs the owner: has its own hash-bound card


class PipelineResult(BaseModel):
    input_id: str
    classification: Classification
    extraction: Extraction | None = None
    decision: Decision
    self_check: SelfCheckResult | None = None
    act: ActResult
    flags: list[str] = []
    outbound: list[OutboundAction] = []  # everything that left the system for this input
    approval_id: int | None = None
    owner_alert: str | None = None  # text sent/queued to the owner, if any
    parts: list[PartResult] = []  # exec-p5: [] for single-ask inputs; classification/decision/act show the primary part


@dataclass
class Toolbox:
    """Dependency bundle passed to process_input. Tests inject recording fakes."""
    config: BusinessConfig
    store: Store
    gmail: MailClient
    calendar: CalendarClient
    sheets: SheetsClient
    owner: OwnerChannel
    llm: LLM
    clock: Clock
    docs: DocsClient | None = None


# Implemented in core/: process_input(item, tools) -> PipelineResult. Never raises (failures -> act.outcome == "failed").
ProcessInput = Callable[[InboundItem, Toolbox], PipelineResult]
# Implemented in core/safety.py:
InspectUntrusted = Callable[[str], tuple[str, list[str]]]  # (text_or_html) -> (clean_text, flags); strips zero-width + hidden content
RedactSecrets = Callable[[str], str]  # masks keys, tokens, passphrases, .env-style values
