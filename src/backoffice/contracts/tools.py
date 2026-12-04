"""Tool interfaces. All external effects go through these so tests can swap in recording fakes.
There is deliberately NO delete method on MailClient and NO generic HTTP/egress interface."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Callable, Literal, Protocol, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator

if TYPE_CHECKING:
    from .llm_steps import ResearchResult

T = TypeVar("T", bound=BaseModel)


class Attachment(BaseModel):
    name: str
    mime: str
    data: bytes = b""


MailAuth = Literal["pass", "fail", "none"]


class MailMessage(BaseModel):
    id: str
    thread_id: str
    sender: str
    to: list[str] = []
    subject: str = ""
    body_text: str = ""
    body_html: str = ""
    attachments: list[Attachment] = []
    received_at: datetime
    from_me: bool = False  # sent by the business mailbox (set by get_thread)
    # exec-p4: Gmail's own verdict on the From header. "none" = no usable header, never "pass" by default.
    auth: MailAuth = "none"
    auth_detail: str = Field("", max_length=200)  # built from parsed tokens only
    reply_to: str = ""  # parsed Reply-To address, lower case. Shown to the owner, NEVER a recipient (rule 3)


# Allow-list only: no TRASH/SPAM/INBOX-removal or delete-like label can be expressed (rule 4).
MailLabel = Literal[
    "backoffice/booking", "backoffice/reschedule", "backoffice/cancel", "backoffice/quote",
    "backoffice/invoice", "backoffice/receipt", "backoffice/question", "backoffice/complaint",
    "backoffice/refund", "backoffice/spam", "backoffice/needs-owner",
    "backoffice/blocked",  # exec-p4
]


class ActionBlocked(Exception):
    """Raised by gates.check_send (called by tools/pause_guard.py) before any effect. Core maps
    paused -> ActResult.outcome "paused", rate_limited/no_disclosure -> "failed", and audits it."""
    # Known reason codes: "paused", "rate_limited", "no_disclosure", "not_connected",
    # "service_off:<gmail|calendar|sheets|docs>". Plain str so new codes need no contract change.
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class MailClient(Protocol):
    """Implementations are wrapped by tools/pause_guard.py, the single choke point for send and
    create_draft: gates.check_send -> real call -> Store.record_email_sent. Implementations must
    also reject any label not in MailLabel (e.g. "TRASH")."""
    def list_unread(self, max_results: int = 20) -> list[MailMessage]: ...
    def send(self, to: str, subject: str, body: str, thread_id: str | None = None) -> str: ...  # returns message id
    def add_label(self, message_id: str, label: MailLabel) -> None: ...
    def mark_read(self, message_id: str) -> None: ...
    def create_draft(self, to: str, subject: str, body: str) -> str: ...
    def get_thread(self, thread_id: str, limit: int = 6) -> list[MailMessage]: ...
    # Read-only. LAST `limit` messages of the thread, oldest first, including our own sent mail (from_me=True).
    # Content is untrusted DATA (rule 3). No pause check needed; errors propagate (core treats them as no history).


class CalendarEvent(BaseModel):
    id: str = ""
    title: str
    start: datetime
    end: datetime
    attendee_email: str = ""


class CalendarClient(Protocol):
    def is_free(self, start: datetime, end: datetime, ignore_event_id: str | None = None) -> bool: ...  # ignore_event_id: our own event does not count (exec-p3 resume)
    def find_free_slots(self, day: datetime, minutes: int, limit: int = 3) -> list[datetime]: ...
    def create_event(self, event: CalendarEvent) -> str: ...  # returns event id
    def move_event(self, event_id: str, start: datetime, end: datetime) -> None: ...
    def cancel_event(self, event_id: str) -> None: ...  # calendar events only; email is never deleted


class SheetsClient(Protocol):
    def append_row(self, tab: Literal["quotes", "invoices", "receipts", "clients", "report"],
                   row: list[str | float | int]) -> str: ...  # returns row ref
    def update_cell(self, tab: str, row_ref: str, column: str, value: str | float | int) -> None: ...


class MediaItem(BaseModel):
    content_type: str  # audio/ogg, image/jpeg, image/png ...
    data: bytes = b""


class OwnerProof(BaseModel):
    """Minted by core.proof.mint_proof() only, after an edge check passed (exec-p4). The MAC covers
    channel|subject|issued_at|nonce with a per-process random key, so a proof never survives a restart."""
    model_config = ConfigDict(frozen=True)
    channel: Literal["telegram", "twilio", "web"]
    subject: str  # telegram: "telegram:<id>", twilio: "whatsapp:+...", web: "web:owner"
    issued_at: datetime  # tz-aware UTC, wall clock (never the demo clock)
    nonce: str = Field(min_length=16, max_length=64)
    mac: str = Field(min_length=64, max_length=64)  # hex HMAC-SHA256


class OwnerInbound(BaseModel):
    message_id: str = ""  # audit key + dedupe of webhook retries. Twilio MessageSid, or "tg:<update_id>" (set by parse_inbound)
    from_number: str  # sender identity: "whatsapp:+234..." (Twilio) or "telegram:<user_id>" (Telegram)
    body: str = ""  # a button tap arrives as the equivalent typed command (see Button)
    media: list[MediaItem] = []
    received_at: datetime
    replied_to_sid: str = ""  # reply target: Twilio OriginalRepliedMessageSid / Telegram reply_to_message.message_id, "" if none
    proof: OwnerProof | None = None  # exec-p4: set by app.py after the edge check; parse_inbound never sets it


class Button(BaseModel):
    """Inline button. `data` is built by code only, never from email/photo/transcript text (rule 3).
    callback_data grammar (the channel turns a tap into the typed command in parentheses):
      "a:<approval_id>:<1|2|3>"   approve / edit / reject      ("<approval_id> <1|2|3>")
      "s:<approval_id>"           skip                          ("skip")
      "o:<approval_id>:<slot_index>"  pick an offered slot      ("<approval_id> <slot_index>")
      "p:yes" | "p:no"            plan / config-draft confirm   ("yes" / "no")
      "m:<command>"               menu command, e.g. m:pending  ("pending")
    Only the owner's taps are honoured (rules 9, 15). Twilio ignores buttons; text keeps numbered options."""
    label: str = Field(min_length=1, max_length=64)
    data: str = Field(min_length=1)

    @field_validator("data")
    @classmethod
    def _data_max_64_bytes(cls, v: str) -> str:
        if len(v.encode("utf-8")) > 64:  # Telegram callback_data limit
            raise ValueError("button data must be at most 64 bytes")
        return v


class SendResult(BaseModel):
    status: Literal["sent", "queued"]  # queued = Twilio outside 24h window, or any channel after a send failure (held in Store)
    message_id: str = ""


class OwnerChannel(Protocol):
    """Owner messaging channel: Twilio WhatsApp sandbox or Telegram bot (env OWNER_CHANNEL).
    Twilio: checks the 24h window via Store.last_owner_message_at; a send error (incl. 63016) ->
    queue_owner_message + status "queued", never a raise. Telegram: no window; queue only after one retry fails.
    Webhook order in app.py (rules 9, 15): verify_signature else HTTP 403 (before parse_inbound) ->
    parse_inbound -> is_owner else audit flag non_owner_command, no reply, no set_last_owner_message_at."""
    def send_to_owner(self, text: str, buttons: list[list[Button]] | None = None) -> SendResult: ...  # buttons: rows of Button; default None = plain text
    def verify_signature(self, url: str, form: dict[str, str], signature: str) -> bool: ...  # Twilio X-Twilio-Signature / Telegram secret-token header
    def is_owner(self, from_number: str) -> bool: ...  # from_number == cfg.trust.owner_whatsapp or "telegram:<owner_telegram_id>"
    def parse_inbound(self, form: dict[str, str]) -> OwnerInbound: ...  # Twilio: media only from api.twilio.com (basic auth); Telegram: app.py passes {"update": <raw JSON string>}; verify_signature(url, form, signature) gets the secret-token header as `signature`
    def deliver_queue(self) -> int: ...  # called when the owner next messages; returns count delivered


class DocsClient(Protocol):
    """Google Docs workspace (Notes, Research). Wrapped by pause_guard: append/create_doc check pause."""
    def create_doc(self, title: str) -> str: ...  # returns doc id
    def append(self, doc_id: str, heading: str, text: str) -> None: ...
    def read_recent(self, doc_id: str, n: int = 5) -> list[str]: ...  # last n entries, oldest first


class ReadTool(BaseModel):
    """A read-only function the model may call while filling a schema (exec-p5). Fixed registry built in code."""
    model_config = ConfigDict(frozen=True)
    name: str = Field(pattern=r"^[a-z_]{1,40}$")
    description: str
    params_schema: dict[str, Any]  # JSON schema of the arguments; an empty object schema for none


class LLM(Protocol):
    """Model names come from env vars inside the implementation."""
    def complete(self, system: str, user: str, schema: type[T], images: list[MediaItem] | None = None) -> T: ...
    # complete() returns schema.unclear() when the model output is invalid and the schema has one;
    # otherwise raises LLMInvalidOutput. Callers must never act on an exception path.
    def complete_with_tools(self, system: str, user: str, schema: type[T], tools: list[ReadTool],
                            run_tool: Callable[[str, dict[str, Any]], str], max_calls: int = 4) -> T: ...
    # exec-p5. Same unclear/raise contract as complete(). Over max_calls, an unknown tool, a raising run_tool or invalid
    # output -> schema.unclear(). run_tool returns a STRING that code already wrapped as data (rule 3).
    def transcribe(self, audio: MediaItem) -> str: ...
    def research(self, question: str) -> "ResearchResult": ...  # web search; raises on failure; owner-only


class LLMInvalidOutput(Exception):
    pass


class Clock(Protocol):
    """The ONLY source of time. Demo mode compresses days into minutes."""
    def now(self) -> datetime: ...
    def delta(self, days: float = 0, hours: float = 0, minutes: float = 0) -> timedelta:
        """Business-time duration -> real duration to wait. Real mode: identity."""
        ...
