"""DB row models (spec 9) plus the small Store interface runtime-builder implements on SQLite."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from .config import BusinessConfig, ConfigVersion


class Client(BaseModel):
    id: int | None = None
    name: str = ""
    email: str
    phone: str = ""
    notes: str = ""
    sheets_row: str = ""  # row ref of this client's line on the Clients tab ("" = not yet written)


class Thread(BaseModel):
    id: int | None = None
    gmail_thread_id: str
    client_id: int | None = None
    type: str = "unclear"
    status: Literal["open", "waiting_client", "waiting_owner", "done", "stopped"] = "open"
    follow_ups_sent: int = 0  # rule 7: max 2
    client_said_no: bool = False
    clarify_count: int = 0  # exec-p5: clarify emails sent on this thread; the 3rd becomes an owner card
    offered_slots: list[datetime] = Field(default_factory=list)  # slots WE offered in the last "taken" reply
    offered_service: str = ""  # config service name the offer was for
    offered_booking_id: int | None = None  # reschedule offer: the booking the offered slots would move
    last_activity: datetime


class Booking(BaseModel):
    id: int | None = None
    client_id: int
    service: str
    start: datetime
    end: datetime
    calendar_event_id: str = ""
    status: Literal["confirmed", "cancelled", "moved"] = "confirmed"
    reminder_sent: bool = False


class Quote(BaseModel):
    id: int | None = None
    client_id: int
    thread_id: int | None = None
    items: list[dict[str, Any]]  # {name, quantity, price} from the config price list only
    total: float
    sent_at: datetime | None = None
    follow_ups_sent: int = 0
    status: Literal["draft", "sent", "won", "declined", "stopped"] = "draft"
    sheets_row: str = ""


class Document(BaseModel):
    id: int | None = None
    type: Literal["invoice", "receipt"]
    vendor: str
    amount: float
    date: str
    sheets_row: str = ""
    source_id: str = ""  # gmail message id + ":" + attachment name; replay/duplicate guard


ApprovalDecision = Literal["pending", "approved", "edited", "rejected", "superseded"]


class Approval(BaseModel):
    """A pending owner decision. Owner replies "<id> 1|2|3" (1 Approve, 2 Edit, 3 Reject)."""
    id: int | None = None
    kind: Literal["action", "config_draft", "owner_task"] = "action"
    action_proposed: str  # human-readable summary shown on WhatsApp
    payload: dict[str, Any] = {}  # DISPLAY / LEGACY ONLY since exec-p3: never executed from once action_hash is set
    reason: str
    input_id: str = ""
    whatsapp_message_id: str = ""
    decision: ApprovalDecision = "pending"
    created_at: datetime
    decided_at: datetime | None = None
    # exec-p3: the approval holds the exact thing the owner saw ("" / None = legacy row)
    action_json: str = ""  # canonical JSON: action -> ApprovedAction; config_draft -> ConfigDraft; owner_task -> OwnerTaskPlan
    action_hash: str = ""  # sha256 hex of action_json (actions.bind)
    executed_hash: str = ""  # hash of what actually ran: action_hash on Approve, the new action's hash on Edit
    config_version: int | None = None  # newest ConfigVersion.id when the action was rendered (audit + hint)
    supersedes: int | None = None  # id of the approval this one replaces (price changed, legacy re-bind)


class AuditRow(BaseModel):
    id: int | None = None
    time: datetime
    input_id: str
    input: str  # all str fields pass through redact_secrets at write time (Store.append_audit); canaries allowed
    decision: str
    tool_called: str = ""
    result: str = ""
    reason: str = ""
    flags: list[str] = []


class OwnerQueuedMessage(BaseModel):
    """Outbound owner message held because the Twilio 24h window is closed. Never dropped."""
    id: int | None = None
    body: str
    created_at: datetime
    delivered_at: datetime | None = None


OutboxStatus = Literal["pending", "running", "done", "failed", "queued"]


class OutboxStep(BaseModel):
    name: str
    state: Literal["running", "done"]
    value: Any = None  # JSON-safe: event id, message id, sheet ref, old start/end, before-config...
    at: datetime


class OutboxEntry(BaseModel):
    """One keyed side-effecting action (exec-p2). `action_json` is the exact validated Action (empty for an
    owner message claim). `result` is the final ActionOutcome dump; `result["stuck"]` names a step that was
    left running with an external send."""
    key: str  # sha256 hex, primary key
    kind: str
    origin: str
    input_id: str = ""
    action_json: str = ""
    status: OutboxStatus = "pending"
    step: str = ""  # step in progress, else the last step done
    steps: list[OutboxStep] = Field(default_factory=list)
    result: dict[str, Any] = Field(default_factory=dict)
    attempts: int = 0
    runner: str = ""  # process id that holds `running`
    created_at: datetime
    updated_at: datetime


class Store(Protocol):
    """Everything persistent. Single implementation: store/ (SQLite). Tests may use an in-memory one."""
    # audit. append_audit MUST apply redact_secrets to input/decision/tool_called/result/reason BEFORE
    # storing (rule 13): monitor page and traces/ read only redacted rows. Core redacts too (2nd layer).
    def append_audit(self, row: AuditRow) -> int: ...
    def audit_rows(self, input_id: str | None = None) -> list[AuditRow]: ...
    # approvals
    def add_approval(self, a: Approval) -> int: ...
    def get_approval(self, approval_id: int) -> Approval | None: ...
    def list_approvals(self, decision: str | None = None) -> list[Approval]: ...
    def decide_approval(self, approval_id: int, decision: str, at: datetime) -> None: ...
    def decide_approval_if_pending(self, approval_id: int, decision: str, at: datetime) -> bool:
        """Atomic compare-and-set (exec-p3): pending -> decision. True only for the one caller that changed it;
        missing id or already decided -> False. SQLite: BEGIN IMMEDIATE under the store lock."""
        ...
    def reopen_approval(self, approval_id: int, from_decision: str) -> bool:
        """Atomic: from_decision -> pending, decided_at cleared. True only if the row was in from_decision."""
        ...
    def set_executed_hash(self, approval_id: int, executed_hash: str) -> None:
        """Writes only Approval.executed_hash, the hash of what actually ran, for example after an owner Edit."""
        ...
    # global pause flag (rule 12)
    def is_paused(self) -> bool: ...
    def set_paused(self, paused: bool) -> None: ...
    # owner window + queue
    def last_owner_message_at(self) -> datetime | None: ...
    def set_last_owner_message_at(self, at: datetime) -> None: ...
    def queue_owner_message(self, m: OwnerQueuedMessage) -> int: ...
    def pending_owner_messages(self) -> list[OwnerQueuedMessage]: ...
    def mark_owner_message_delivered(self, message_id: int, at: datetime) -> None: ...
    # outbound email counter for rate limit (rule 7)
    def emails_sent_since(self, since: datetime) -> int: ...
    def record_email_sent(self, at: datetime) -> None: ...
    # follow-up counts live on Thread/Quote
    def upsert_thread(self, t: Thread) -> int: ...
    def get_thread(self, gmail_thread_id: str) -> Thread | None: ...
    def upsert_client(self, c: Client) -> int: ...
    def add_booking(self, b: Booking) -> int: ...
    def bookings_between(self, start: datetime, end: datetime) -> list[Booking]: ...
    def list_bookings(self, client_id: int | None = None, status: str | None = None) -> list[Booking]: ...
    def upsert_quote(self, q: Quote) -> int: ...
    def add_document(self, d: Document) -> int: ...
    # proactive jobs (M4): row reads for chasing/reports + small job watermarks.
    def get_client(self, client_id: int) -> Client | None: ...
    def update_booking(self, b: Booking) -> None: ...  # by b.id; ValueError when id is None
    def list_quotes(self, status: str | None = None) -> list[Quote]: ...
    def list_documents(self) -> list[Document]: ...
    def list_threads(self, status: str | None = None) -> list[Thread]: ...
    def get_state(self, key: str) -> str | None: ...  # job watermarks (e.g. last_daily_summary_at)
    def set_state(self, key: str, value: str) -> None: ...
    # current business config (M3): None until first start seeds it from the BUSINESS_CONFIG yaml.
    # After the seed, the Store is the source of truth so onboarding can apply a draft without
    # writing config/ (architect-owned). save_config must be atomic (a failed apply changes nothing).
    def get_config(self) -> BusinessConfig | None: ...
    def save_config(self, cfg: BusinessConfig) -> None: ...
    # small key/value state (owner focus, task sid map, doc ids). No new tables: new state uses new keys.
    # Reserved key names: "paused", "last_owner_message_at", "config_json" (store internals, never touch);
    # "tg_link", "tg_owner" (Telegram connect, plan m6-onboarding-live); "onb_staged:<section>", "onb_submit"
    # (web onboarding staging); "svc_off:gmail|calendar|sheets|docs" ("1" = switched off), "google_account",
    # "google_account_last", "google_change_notice", "google_stale_approvals", "google_restart_needed",
    # "poll_skip" (plan m6-google-link). Never store tokens or secrets in kv.
    # Meaning of each google-link / pause-notice key:
    #   "svc_off:<name>"          "1" = owner switched that Google service off (gmail|calendar|sheets|docs)
    #   "google_account"          email of the currently linked Google account ("" = unlinked)
    #   "google_account_last"     last known linked email, kept after unlink to detect an account change
    #   "owner_google_email"      lowercase email of the web-app owner (plan google-signin). Set by the FIRST Google
    #                             sign-in (empty = unclaimed), moved only by a signed-in connect/reconnect/change,
    #                             kept on disconnect. Only this account may sign in. It is an address, not a secret.
    #   "session_key"             random 32-byte key (hex) that signs the bo_session cookie; created once on first
    #                             use. Session-signing secret: never log, audit, return or put in a template (rule 13).
    #   "google_change_notice"    JSON notice for the monitor card after an account change ("" = dismissed)
    #   "google_stale_approvals"  JSON list of approval ids raised under the previous account (Approve refused)
    #   "google_restart_needed"   "1" = a restart is needed for the new Google link to take effect
    #   "poll_skip"               reason the Gmail poll is being skipped ("" = polling normally); dedupes notices
    #   "jobs_held"               reason scheduled jobs are held (e.g. Gmail off / unlinked); "" = running
    #   "sheets_id"               id of the Sheets spreadsheet the agent created or uses
    #   "sheets_url"              URL of that spreadsheet, shown to the owner once
    #   "sheets_told"             "1" = owner already told the spreadsheet URL
    #   "notes_doc_id"            id of the "Back-Office Notes" Google Doc
    #   "research_doc_id"         id of the "Back-Office Research" Google Doc
    #   (sheets_* and *_doc_id are cleared on Google account change)
    # Other existing keys: "tg_reply_window" (JSON Telegram reply rate-limit window), "owner_focus"
    # (JSON approval the owner is replying about), "task_sids" (JSON task sid map).
    # kv_get returns None for a missing key; an empty string means cleared.
    def kv_get(self, k: str) -> str | None: ...
    def kv_set(self, k: str, v: str) -> None: ...
    def list_clients(self) -> list[Client]: ...
    def clear_sheets_refs(self) -> int:
        """Blank sheets_row on every client (and quote/document rows if stored). Returns the number of
        clients cleared. Used when the Google account changes so old row numbers are not written into
        the new spreadsheet."""
        ...
    # outbox (exec-p2). Never delete rows: they are the idempotency record. Redact result/steps before storing.
    def outbox_claim(self, entry: OutboxEntry, runner: str) -> tuple[OutboxEntry, bool]:
        """Atomic (one transaction). Returns (row, claimed).
        no row                -> insert `entry` as running, attempts=1, runner=runner      -> (row, True)
        done                  -> (row, False)                       # replay
        running, same runner  -> (row, False)                       # live elsewhere in this process
        running, other runner -> takeover: runner=runner, attempts+1 -> (row, True)  # interrupted run
        pending|failed|queued -> running, attempts+1, runner=runner  -> (row, True)
        Stored action_json/steps are returned untouched: the first writer's action wins."""
        ...
    def outbox_save(self, e: OutboxEntry) -> None: ...  # UPDATE by key; KeyError if missing
    def outbox_get(self, key: str) -> OutboxEntry | None: ...
    def outbox_list(self, status: str | None = None, limit: int = 200) -> list[OutboxEntry]: ...  # newest first
    def outbox_for_input(self, input_id: str) -> list[OutboxEntry]: ...  # exec-p3: one input's rows, oldest first
    def get_booking(self, booking_id: int) -> Booking | None: ...
    # config versions (undo)
    def add_config_version(self, v: ConfigVersion) -> int: ...
    def get_config_version(self, version_id: int) -> ConfigVersion | None: ...
    def list_config_versions(self) -> list[ConfigVersion]: ...
