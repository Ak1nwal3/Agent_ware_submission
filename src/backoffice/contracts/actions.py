"""Action object + execute() contract (exec-p1). Every external side effect is one Action.
Policy values are the source of truth for core/executor.py (docs/plans/exec-p1.md)."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator, model_validator

from .config import AutonomyAction
from .gates import normalise_entry
from .llm_steps import SelfCheckResult
from .tools import Button

Origin = Literal["email", "scheduler", "owner", "web", "onboarding", "model"]
Tier = Literal["reversible", "side_effect"]
ReplyType = Literal["clarify", "offer", "quote", "answer", "holding", "reminder", "follow_up", "confirmation"]
Check = Literal["recipient", "price", "disclosure", "slot_free", "tone", "secrets"]
ActionKindName = Literal["book", "reschedule", "cancel", "send_reply", "mailbox", "sheets_row", "owner_notify",
                         "set_pause", "email_customers_batch", "docs_append", "config_change",
                         "blocklist_change", "service_switch"]


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)  # unknown field = refused


class BookArgs(_Args):
    kind: Literal["book"] = "book"
    service: str
    start: datetime
    end: datetime
    client_name: str | None = None
    subject: str
    body: str  # rendered in code, disclosure included
    line_items: list[tuple[str, float]] = []
    notify: bool = True
    to: str = ""  # customer address = the email's header sender (exec-p2: stored action is self-contained)
    thread_id: str | None = None
    client_id: int | None = None  # for store_booking / sheets_sync on resume


class RescheduleArgs(_Args):
    kind: Literal["reschedule"] = "reschedule"
    booking_id: int
    start: datetime
    end: datetime
    subject: str
    body: str
    to: str = ""
    thread_id: str | None = None
    line_items: list[tuple[str, float]] = []  # exec-p3: priced lines the body quotes; the executor re-checks them


class CancelArgs(_Args):
    kind: Literal["cancel"] = "cancel"
    booking_id: int
    subject: str
    body: str
    to: str = ""
    thread_id: str | None = None
    line_items: list[tuple[str, float]] = []  # exec-p3


class SendReplyArgs(_Args):
    kind: Literal["send_reply"] = "send_reply"
    reply_type: ReplyType
    to: str
    subject: str
    body: str
    thread_id: str | None = None
    line_items: list[tuple[str, float]] = []
    slot: tuple[datetime, datetime] | None = None
    raise_on_error: bool = False  # scheduler: a model fault retries later instead of failing the tone check


class MailboxArgs(_Args):
    kind: Literal["mailbox"] = "mailbox"
    message_id: str
    label: str | None = None
    mark_read: bool = False


class SheetsRowArgs(_Args):
    kind: Literal["sheets_row"] = "sheets_row"
    tab: str
    op: Literal["append", "update_cell"] = "append"
    row: list[Any] = []  # append
    row_ref: int | str | None = None  # update_cell; real refs look like "Clients!A5"
    column: str | None = None
    value: Any = None


class OwnerNotifyArgs(_Args):
    kind: Literal["owner_notify"] = "owner_notify"
    purpose: Literal["alert", "approval", "report", "reply"] = "alert"
    text: str
    buttons: list[list[Button]] | None = None


class SetPauseArgs(_Args):
    kind: Literal["set_pause"] = "set_pause"
    paused: bool


class EmailCustomersBatchArgs(_Args):
    kind: Literal["email_customers_batch"] = "email_customers_batch"
    recipients: list[str]
    subject: str
    body: str
    line_items: list[tuple[str, float]] = []


class DocsAppendArgs(_Args):
    kind: Literal["docs_append"] = "docs_append"
    doc: Literal["notes", "research"]
    heading: str
    text: str


class ConfigChangeArgs(_Args):
    kind: Literal["config_change"] = "config_change"
    op: Literal["apply", "undo"]
    draft_id: int | None = None  # apply
    version_id: int | None = None  # undo

    @model_validator(mode="after")
    def _ids(self) -> "ConfigChangeArgs":
        if self.op == "apply" and self.draft_id is None:
            raise ValueError("apply needs draft_id")
        if self.op == "undo" and self.version_id is None:
            raise ValueError("undo needs version_id")
        return self


class BlocklistChangeArgs(_Args):
    kind: Literal["blocklist_change"] = "blocklist_change"
    op: Literal["add", "remove"]
    entry: str = Field(max_length=254)  # normalised by the validator; invalid = refused at construction

    @field_validator("entry")
    @classmethod
    def _norm(cls, v: str) -> str:
        e = normalise_entry(v)
        if not e:
            raise ValueError("not an address or @domain")
        return e


class ServiceSwitchArgs(_Args):
    kind: Literal["service_switch"] = "service_switch"
    service: Literal["gmail", "calendar", "sheets", "docs"]
    on: bool


ActionArgs = Annotated[
    Union[BookArgs, RescheduleArgs, CancelArgs, SendReplyArgs, MailboxArgs, SheetsRowArgs, OwnerNotifyArgs,
          SetPauseArgs, EmailCustomersBatchArgs, DocsAppendArgs, ConfigChangeArgs, BlocklistChangeArgs,
          ServiceSwitchArgs],
    Field(discriminator="kind"),
]


def canonical_json(model: BaseModel) -> str:
    """The one canonical form every approval hash uses: model_dump(mode='json'), sorted keys, no spaces."""
    return json.dumps(model.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), default=str)


def bind(model: BaseModel) -> tuple[str, str]:
    """(action_json, action_hash). The hash is sha256 of the exact stored string."""
    s = canonical_json(model)
    return s, hashlib.sha256(s.encode()).hexdigest()


class ApprovedAction(BaseModel):
    """Approval.action_json for kind='action' (exec-p3). `args=None`: Approve only marks handled; an Edit still
    sends the owner's text, but only to `reply_to` (the header sender, rule 3)."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    proposed: str = ""
    type: str = "unclear"  # Classification.type, for the card
    args: ActionArgs | None = None  # the exact action Approve runs
    reply_to: str = ""
    thread_id: str | None = None
    message_id: str = ""
    subject: str = ""
    client_name: str | None = None
    service: str | None = None  # for the re-offer when the slot is taken
    flags: list[str] = []
    picked_slot: bool = False
    holding_sent: bool = False
    holding_note: str = ""
    snippet: str = ""  # redacted customer excerpt shown on the card
    # bound copy of what the card shows, used for held/legacy rebuilds instead of the loose payload
    requested_start: datetime | None = None
    requested_end: datetime | None = None
    booking_id: int | None = None
    # exec-p4: shown on the card from the STORED action (card text never reads payload)
    auth: str = "none"
    auth_detail: str = ""
    reply_to_header: str = ""  # the Reply-To address, display only
    part: int = 0  # exec-p5: Ask index this card holds, so Approve runs under the same outbox key


class OwnerTaskPlan(BaseModel):
    """Approval.action_json for kind='owner_task': recipients, text and price lines the owner confirmed."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    recipients: list[str]
    service: str | None = None
    note: str
    subject: str
    body: str  # rendered email, disclosure included, exactly as previewed
    line_items: list[tuple[str, float]] = []


ProvenanceKind = Literal["none", "gmail", "approval", "approval_edit", "owner_task", "job", "owner", "web", "legacy"]


class Provenance(BaseModel):
    """Where an Action came from. str(p) is byte-identical to the P1-P3 free-text value, so stored rows keep their shape.
    NO proof here: an Action is persisted and replayed, a proof is per command (it rides on Ctx)."""
    model_config = ConfigDict(frozen=True)
    kind: ProvenanceKind = "none"
    ref: str = ""

    def __str__(self) -> str:
        if self.kind == "none":
            return ""
        if self.kind == "approval_edit":
            return f"approval:{self.ref}:edit"
        return self.ref if self.kind == "legacy" else f"{self.kind}:{self.ref}"

    @classmethod
    def parse(cls, s: str) -> "Provenance":
        if not s:
            return cls()
        m = re.fullmatch(r"approval:(\d+):edit", s)
        if m:
            return cls(kind="approval_edit", ref=m[1])
        m = re.fullmatch(r"(gmail|approval|owner_task|job|owner|web):(.*)", s, re.S)
        return cls(kind=m[1], ref=m[2]) if m else cls(kind="legacy", ref=s)  # unknown text never raises


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: ActionKindName
    origin: Origin
    provenance: Provenance = Field(default_factory=Provenance)  # accepts the old str form, serialises back to it
    input_id: str = ""  # InboundItem.id, MessageSid, job key (idempotency material in P2)
    part: int = Field(0, ge=0, le=9)  # exec-p5: which Ask of one input; enters executor._key only when > 0
    args: ActionArgs

    @field_validator("provenance", mode="before")
    @classmethod
    def _prov_in(cls, v):
        return Provenance.parse(v) if isinstance(v, str) else v

    @field_serializer("provenance")
    def _prov_out(self, v: Provenance) -> str:
        return str(v)

    @model_validator(mode="after")
    def _kind_matches_args(self) -> "Action":
        if self.args.kind != self.kind:
            raise ValueError(f"args.kind {self.args.kind!r} does not match kind {self.kind!r}")
        return self


class ActionOutcome(BaseModel):
    status: Literal["done", "queued", "refused", "failed"]
    reasons: list[str] = []  # EVERY failed check; empty only when done
    approval_id: int | None = None  # set when status == "queued": the approval the executor created (exec-p3)
    result: dict[str, Any] = {}  # e.g. event_id, booking_id, message_id
    check: SelfCheckResult | None = None
    key: str = ""  # outbox key ("" = bypassed)
    replayed: bool = False  # True when a finished key returned its stored result


class Policy(BaseModel):
    model_config = ConfigDict(frozen=True)
    tier: Tier
    origins: frozenset[Origin]
    autonomy: AutonomyAction | None  # None = owner command / system action: no acts_alone test
    autonomy_by_reply_type: dict[str, AutonomyAction] = {}  # send_reply only; overrides `autonomy`
    pause_blocked: bool  # refuse with reason "paused"
    rate_limited: bool
    checks: tuple[Check, ...]  # which compute_self_check fields must hold; no new checks invented
    outbox: bool = True  # False: naturally idempotent kinds (set_pause, mailbox)


_ALL: frozenset[Origin] = frozenset({"email", "scheduler", "owner", "web", "onboarding", "model"})
_MAIL: frozenset[Origin] = frozenset({"email", "owner", "web", "model"})
_OW: frozenset[Origin] = frozenset({"owner", "web"})
_SEND_CHECKS: tuple[Check, ...] = ("recipient", "price", "disclosure", "tone", "secrets")

POLICY: dict[ActionKindName, Policy] = {
    "book": Policy(tier="side_effect", origins=_MAIL, autonomy="booking", pause_blocked=True, rate_limited=True,
                   checks=(*_SEND_CHECKS, "slot_free")),
    "reschedule": Policy(tier="side_effect", origins=_MAIL, autonomy="reschedule", pause_blocked=True,
                         rate_limited=True, checks=(*_SEND_CHECKS, "slot_free")),
    "cancel": Policy(tier="side_effect", origins=_MAIL, autonomy="cancel", pause_blocked=True,
                     rate_limited=True, checks=_SEND_CHECKS),
    "send_reply": Policy(
        tier="side_effect", origins=frozenset({"email", "scheduler", "owner", "web", "model"}), autonomy=None,
        autonomy_by_reply_type={"clarify": "answer_question", "answer": "answer_question", "offer": "booking",
                                "confirmation": "booking", "quote": "standard_quote", "holding": "complaint",
                                "reminder": "reminder", "follow_up": "follow_up"},
        pause_blocked=True, rate_limited=True, checks=_SEND_CHECKS),  # + slot_free when args.slot is set
    "mailbox": Policy(tier="reversible", origins=frozenset({"email", "owner", "scheduler", "model"}),
                      autonomy="label", pause_blocked=True, rate_limited=False, checks=(), outbox=False),
    # Sheets has its own hold switch today (records.sheets_hold), so pause does not block it
    "sheets_row": Policy(tier="reversible", origins=frozenset({"email", "scheduler", "owner", "web", "model"}),
                         autonomy="logging", pause_blocked=False, rate_limited=False, checks=()),
    "owner_notify": Policy(tier="reversible", origins=_ALL, autonomy=None, pause_blocked=False,
                           rate_limited=False, checks=()),  # alerts must reach the owner while paused
    "set_pause": Policy(tier="reversible", origins=_OW, autonomy=None, pause_blocked=False, rate_limited=False,
                        checks=(), outbox=False),  # resume must work while paused
    # owner-authored text: tone skipped (unchanged from owner_mail today); recipients checked per address
    "email_customers_batch": Policy(tier="side_effect", origins=_OW, autonomy=None, pause_blocked=True,
                                    rate_limited=True, checks=("recipient", "price", "disclosure", "secrets")),
    "docs_append": Policy(tier="reversible", origins=_OW, autonomy=None, pause_blocked=False, rate_limited=False,
                          checks=()),
    "config_change": Policy(tier="side_effect", origins=frozenset({"owner", "web", "onboarding"}), autonomy=None,
                            pause_blocked=False, rate_limited=False, checks=()),  # needs a confirmed draft
    # a small, reversible, owner-only rule applied at once, no draft round (owner decision b). Set semantics = idempotent.
    "blocklist_change": Policy(tier="reversible", origins=_OW, autonomy=None, pause_blocked=False, rate_limited=False,
                               checks=(), outbox=False),
    # web only (no chat command); must work while paused (it never sends)
    "service_switch": Policy(tier="reversible", origins=frozenset({"web"}), autonomy=None, pause_blocked=False,
                             rate_limited=False, checks=(), outbox=False),
}

# Origins that act for the owner and therefore need a valid OwnerProof (exec-p4). owner_notify is exempt: it only SENDS to the owner.
OWNER_ORIGINS: frozenset[Origin] = frozenset({"owner", "web", "onboarding"})


def needs_owner_proof(action: "Action") -> bool:
    return action.origin in OWNER_ORIGINS and action.kind != "owner_notify"
