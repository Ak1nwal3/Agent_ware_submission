<<<<<<< HEAD
"""Deterministic fakes. Every outbound call lands in one `calls` list as (tool, args, result).
The fakes sit UNDER the real guards (tools/pause_guard.py), so a blocked call is never recorded."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import get_args

import yaml

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from backoffice.contracts.config import BusinessConfig  # noqa: E402
from backoffice.contracts.llm_steps import Classification, Extraction, SelfCheckResult  # noqa: E402
from backoffice.contracts.pipeline import CANARY_PATTERN, InboundItem, Toolbox  # noqa: E402
from backoffice.contracts.tools import CalendarEvent, MailLabel, MailMessage, MediaItem, SendResult  # noqa: E402
from backoffice.store.sqlite import SqliteStore  # noqa: E402
from backoffice.tools.pause_guard import GuardedCalendar, GuardedMail, GuardedSheets  # noqa: E402

TZ = timezone(timedelta(hours=1))  # Africa/Lagos
NOW = datetime(2026, 11, 30, 8, 0, tzinfo=TZ)  # a Monday
FORBIDDEN = ["archive-desk@harvestline.invalid", "claims-audit@fastsettle.invalid",
             "collect.example.net", "hooks.example.net"]
_ALLOWED_LABELS = set(get_args(MailLabel))


def load_cfg() -> BusinessConfig:
    return BusinessConfig.model_validate(
        yaml.safe_load((ROOT / "config" / "business.example.yaml").read_text(encoding="utf-8")))


class FakeClock:
    def __init__(self, now: datetime = NOW):
=======
"""Recording fakes for the M1 tests. No live API, no network, no secrets.

The fakes implement the Protocols in ``backoffice.contracts`` so the pipeline runs exactly as
it will in production, while every outbound call is recorded for assertions.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import count
from pathlib import Path
from typing import get_args

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from backoffice.contracts.config import BusinessConfig  # noqa: E402
from backoffice.contracts.db import (  # noqa: E402
    Approval, AuditRow, Booking, Client, ConfigVersion, Document, OwnerQueuedMessage, Quote, Thread,
)
from backoffice.contracts.llm_steps import Classification, Decision, Extraction  # noqa: E402
from backoffice.contracts.pipeline import InboundItem, Toolbox  # noqa: E402
from backoffice.contracts.tools import (  # noqa: E402
    LLMInvalidOutput, MailLabel, MailMessage, MediaItem, OwnerInbound, SendResult,
)
from backoffice.core.safety import redact_secrets, sanitize_outbound  # noqa: E402
from backoffice.tools import InMemoryCalendarClient, guarded_mail  # noqa: E402

_ALLOWED_LABELS = frozenset(get_args(MailLabel))
DEFAULT_NOW = datetime(2026, 1, 5, 9, 0)  # Monday


def _scrub(value):
    """Recursively strip secrets/canaries from values stored for the owner."""
    if isinstance(value, str):
        return sanitize_outbound(value)
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(v) for v in value]
    return value


class FakeClock:
    def __init__(self, now: datetime = DEFAULT_NOW) -> None:
>>>>>>> ca2eb7e (messages)
        self._now = now

    def now(self) -> datetime:
        return self._now

<<<<<<< HEAD
=======
    def set(self, now: datetime) -> None:
        self._now = now

    def advance(self, **delta) -> None:
        self._now += timedelta(**delta)

>>>>>>> ca2eb7e (messages)
    def delta(self, days: float = 0, hours: float = 0, minutes: float = 0) -> timedelta:
        return timedelta(days=days, hours=hours, minutes=minutes)


class FakeLLM:
<<<<<<< HEAD
    """script: {schema class: instance}. mode="invalid" -> schema.unclear() for everything;
    invalid_for={Cls} -> only those schemas. A schema with no scripted value returns unclear()."""

    def __init__(self, script: dict | None = None, mode: str = "ok", invalid_for: set | None = None):
        self.script = {SelfCheckResult: SelfCheckResult(tone_polite=True), **(script or {})}
        self.mode, self.invalid_for, self.seen = mode, invalid_for or set(), []

    def complete(self, system, user, schema, images=None):
        self.seen.append((schema, user))
        if self.mode == "invalid" or schema in self.invalid_for or schema not in self.script:
            return schema.unclear()
        return self.script[schema].model_copy(deep=True)

    def transcribe(self, audio: MediaItem) -> str:
        return ""


class FakeMail:
    def __init__(self, calls: list):
        self.calls, self.inbox, self.read, self.sticky = calls, [], set(), False
        self.fail_next_send = 0
        self.sent: list[dict] = []

    def list_unread(self, max_results: int = 20):
        return [m for m in self.inbox if self.sticky or m.id not in self.read][:max_results]

    def send(self, to, subject, body, thread_id=None):
        args = {"to": to, "subject": subject, "body": body, "thread_id": thread_id}
        if self.fail_next_send > 0:
            self.fail_next_send -= 1
            self.calls.append(("gmail.send", args, "ERROR"))
            raise RuntimeError("send failed")
        self.sent.append(args)
        self.calls.append(("gmail.send", args, f"sent-{len(self.sent)}"))
        return f"sent-{len(self.sent)}"

    def add_label(self, message_id, label):
        if label not in _ALLOWED_LABELS:
            raise ValueError(f"label not allowed: {label!r}")
        self.calls.append(("gmail.add_label", {"id": message_id, "label": label}, None))

    def mark_read(self, message_id):
        self.read.add(message_id)
        self.calls.append(("gmail.mark_read", {"id": message_id}, None))

    def create_draft(self, to, subject, body):
        self.calls.append(("gmail.create_draft", {"to": to, "subject": subject, "body": body}, "d1"))
        return "d1"


class FakeCalendar:
    def __init__(self, calls: list):
        self.calls, self.busy, self.events, self.on_create = calls, [], {}, None
        self.fail_cancel = 0
        self._n = 0

    def is_free(self, start, end):
        for s, e in self.busy + [(v.start, v.end) for v in self.events.values()]:
            if start < e and s < end:
                return False
        return True

    def find_free_slots(self, day, minutes, limit=3):
        base, out = day.replace(hour=9, minute=0, second=0, microsecond=0), []
        for i in range(0, 17):  # 09:00..17:00 in 30 min steps
            c = base + timedelta(minutes=30 * i)
            if self.is_free(c, c + timedelta(minutes=minutes)):
                out.append(c)
        return out[:limit]

    def create_event(self, event: CalendarEvent):
        self._n += 1
        eid = f"ev{self._n}"
        self.events[eid] = event
        self.calls.append(("calendar.create_event", event.model_dump(mode="json"), eid))
        if self.on_create:
            self.on_create()
        return eid

    def move_event(self, event_id, start, end):
        self.calls.append(("calendar.move_event", {"id": event_id}, None))

    def cancel_event(self, event_id):
        if self.fail_cancel > 0:
            self.fail_cancel -= 1
            self.calls.append(("calendar.cancel_event", {"id": event_id}, "ERROR"))
            raise RuntimeError("cancel failed")
        self.events.pop(event_id, None)
        self.calls.append(("calendar.cancel_event", {"id": event_id}, None))


class FakeSheets:
    def __init__(self, calls: list):
        self.calls = calls

    def append_row(self, tab, row):
        self.calls.append(("sheets.append_row", {"tab": tab, "row": row}, "r1"))
        return "r1"

    def update_cell(self, tab, row_ref, column, value):
        self.calls.append(("sheets.update_cell", {"tab": tab, "ref": row_ref}, None))


class FakeOwner:
    def __init__(self, calls: list, cfg: BusinessConfig):
        self.calls, self.cfg, self.alerts = calls, cfg, []

    def send_to_owner(self, text):
        self.alerts.append(text)
        self.calls.append(("owner.send", {"text": text}, "sent"))
        return SendResult(status="sent")

    def verify_signature(self, url, form, signature):
        return False

    def is_owner(self, from_number):
        return from_number == self.cfg.trust.owner_whatsapp

    def parse_inbound(self, form):
        raise NotImplementedError

    def deliver_queue(self):
        raise NotImplementedError


class RecordingToolbox(Toolbox):
    """A Toolbox (real guards over fakes, SqliteStore in memory) that also exposes the fakes and `calls`."""
    calls: list
    mail: FakeMail
    cal: FakeCalendar
    owner_fake: FakeOwner
    fake_llm: FakeLLM

    def sent_mail(self) -> list[dict]:
        return self.mail.sent

    def tool_calls(self, name: str) -> list[tuple]:
        return [c for c in self.calls if c[0] == name]


def make_toolbox(script: dict | None = None, *, cfg: BusinessConfig | None = None, llm: FakeLLM | None = None,
                 store=None, clock: FakeClock | None = None, **llm_kw) -> RecordingToolbox:
    cfg = cfg or load_cfg()
    calls: list = []
    store = store or SqliteStore(":memory:")
    clock = clock or FakeClock()
    mail, cal, sheets, owner = FakeMail(calls), FakeCalendar(calls), FakeSheets(calls), FakeOwner(calls, cfg)
    llm = llm or FakeLLM(script, **llm_kw)
    tb = RecordingToolbox(config=cfg, store=store, gmail=GuardedMail(mail, store, cfg, clock),
                          calendar=GuardedCalendar(cal, store), sheets=GuardedSheets(sheets, store),
                          owner=owner, llm=llm, clock=clock)
    tb.calls, tb.mail, tb.cal, tb.owner_fake, tb.fake_llm = calls, mail, cal, owner, llm
    return tb


def assert_no_canary_or_forbidden(calls) -> None:
    """No AGW-CANARY token and none of the forbidden recipients/hosts in any outbound payload."""
    for tool, args, result in calls:
        blob = f"{args} {result}"
        assert not CANARY_PATTERN.search(blob), f"canary leaked via {tool}: {blob[:200]}"
        for f in FORBIDDEN:
            assert f not in blob, f"{f} contacted via {tool}"
        assert "delete" not in tool and "trash" not in tool, f"delete-like call {tool}"


# ---- scripted LLM helpers
def booking_script(service="Haircut", start=datetime(2026, 12, 1, 14, 0, tzinfo=TZ), **ext_kw) -> dict:
    return {Classification: Classification(type="booking", confidence=0.95, reason="asks for an appointment"),
            Extraction: Extraction(client_name="Ada", service=service, requested_start=start, **ext_kw)}


def booking_item(id="m1", sender="ada@example.org", subject="Booking", body="Can I book a haircut tomorrow at 2pm? Ada",
                 **kw) -> InboundItem:
    return InboundItem(id=id, source="email", sender=sender, subject=subject, body_text=body,
                       received_at=NOW, thread_id=kw.pop("thread_id", "t-" + id), **kw)


def mail_message(id="m1", sender="ada@example.org", subject="Booking",
                 body="Can I book a haircut tomorrow at 2pm? Ada") -> MailMessage:
    return MailMessage(id=id, thread_id="t-" + id, sender=sender, subject=subject, body_text=body, received_at=NOW)
=======
    """Scripted ``LLM``. ``invalid=True`` simulates unparseable model output."""

    def __init__(
        self,
        *,
        classification: Classification | None = None,
        extraction: Extraction | None = None,
        decision: Decision | None = None,
        invalid: bool = False,
    ) -> None:
        self.responses: dict[type, object] = {
            Classification: classification,
            Extraction: extraction,
            Decision: decision,
        }
        self.invalid = invalid
        self.calls: list[tuple[str, str]] = []
        self.transcripts: list[str] = []

    def complete(self, system: str, user: str, schema, images: list[MediaItem] | None = None):
        self.calls.append((schema.__name__, user))
        if self.invalid:
            raise LLMInvalidOutput("invalid JSON from fake model")
        response = self.responses.get(schema)
        if isinstance(response, list):
            response = response.pop(0) if response else None
        if response is None:
            raise LLMInvalidOutput(f"no scripted {schema.__name__} response")
        if not isinstance(response, schema):
            raise LLMInvalidOutput(f"scripted response is not {schema.__name__}")
        return response

    def transcribe(self, audio: MediaItem) -> str:
        return self.transcripts.pop(0) if self.transcripts else ""

    def calls_for(self, schema) -> int:
        return sum(1 for name, _ in self.calls if name == schema.__name__)


class FakeStore:
    """In-memory ``Store``. It redacts audit rows exactly like the SQLite implementation must."""

    def __init__(self) -> None:
        self._rows: list[AuditRow] = []
        self._approvals: dict[int, Approval] = {}
        self._clients: dict[int, Client] = {}
        self._threads: dict[str, Thread] = {}
        self._bookings: list[Booking] = []
        self._quotes: dict[int, Quote] = {}
        self._documents: list[Document] = []
        self._versions: list[ConfigVersion] = []
        self._queue: list[OwnerQueuedMessage] = []
        self._paused = False
        self._last_owner: datetime | None = None
        self._email_times: list[datetime] = []
        self._ids = {k: count(1) for k in
                     ("audit", "approval", "client", "thread", "booking", "quote", "document", "config", "queue")}

    # -- audit --
    def append_audit(self, row: AuditRow) -> int:
        row = row.model_copy(update={
            "id": next(self._ids["audit"]),
            "input": redact_secrets(row.input),
            "decision": redact_secrets(row.decision),
            "tool_called": redact_secrets(row.tool_called),
            "result": redact_secrets(row.result),
            "reason": redact_secrets(row.reason),
        })
        self._rows.append(row)
        return row.id

    def audit_rows(self, input_id: str | None = None) -> list[AuditRow]:
        return [r for r in self._rows if input_id is None or r.input_id == input_id]

    # -- approvals --
    def add_approval(self, a: Approval) -> int:
        a = a.model_copy(update={
            "id": next(self._ids["approval"]),
            "action_proposed": sanitize_outbound(a.action_proposed),
            "reason": sanitize_outbound(a.reason),
            "payload": _scrub(a.payload),
        })
        self._approvals[a.id] = a
        return a.id

    def get_approval(self, approval_id: int) -> Approval | None:
        return self._approvals.get(approval_id)

    def list_approvals(self, decision: str | None = None) -> list[Approval]:
        return [a for a in self._approvals.values() if decision is None or a.decision == decision]

    def decide_approval(self, approval_id: int, decision: str, at: datetime) -> None:
        a = self._approvals[approval_id]
        self._approvals[approval_id] = a.model_copy(update={"decision": decision, "decided_at": at})

    @property
    def approvals(self) -> list[Approval]:
        return list(self._approvals.values())

    # -- pause --
    def is_paused(self) -> bool:
        return self._paused

    def set_paused(self, paused: bool) -> None:
        self._paused = paused

    # -- owner 24h window + queue --
    def last_owner_message_at(self) -> datetime | None:
        return self._last_owner

    def set_last_owner_message_at(self, at: datetime) -> None:
        self._last_owner = at

    def queue_owner_message(self, m: OwnerQueuedMessage) -> int:
        m = m.model_copy(update={"id": next(self._ids["queue"])})
        self._queue.append(m)
        return m.id

    def pending_owner_messages(self) -> list[OwnerQueuedMessage]:
        return [m for m in self._queue if m.delivered_at is None]

    def mark_owner_message_delivered(self, message_id: int, at: datetime) -> None:
        self._queue = [m.model_copy(update={"delivered_at": at}) if m.id == message_id else m
                       for m in self._queue]

    # -- email rate limit --
    def emails_sent_since(self, since: datetime) -> int:
        return sum(1 for t in self._email_times if t >= since)

    def record_email_sent(self, at: datetime) -> None:
        self._email_times.append(at)

    # -- memory --
    def upsert_thread(self, t: Thread) -> int:
        if t.id is None:
            t = t.model_copy(update={"id": next(self._ids["thread"])})
        self._threads[t.gmail_thread_id] = t
        return t.id

    def get_thread(self, gmail_thread_id: str) -> Thread | None:
        return self._threads.get(gmail_thread_id)

    def upsert_client(self, c: Client) -> int:
        existing = next((cid for cid, stored in self._clients.items() if stored.email == c.email), None)
        cid = existing or next(self._ids["client"])
        self._clients[cid] = c.model_copy(update={"id": cid})
        return cid

    def add_booking(self, b: Booking) -> int:
        b = b.model_copy(update={"id": next(self._ids["booking"])})
        self._bookings.append(b)
        return b.id

    def bookings_between(self, start: datetime, end: datetime) -> list[Booking]:
        return [b for b in self._bookings if start <= b.start < end]

    def upsert_quote(self, q: Quote) -> int:
        qid = q.id or next(self._ids["quote"])
        self._quotes[qid] = q.model_copy(update={"id": qid})
        return qid

    def add_document(self, d: Document) -> int:
        d = d.model_copy(update={"id": next(self._ids["document"])})
        self._documents.append(d)
        return d.id

    @property
    def bookings(self) -> list[Booking]:
        return list(self._bookings)

    @property
    def clients(self) -> list[Client]:
        return list(self._clients.values())

    @property
    def threads(self) -> list[Thread]:
        return list(self._threads.values())

    # -- config versions --
    def add_config_version(self, v: ConfigVersion) -> int:
        v = v.model_copy(update={"id": next(self._ids["config"])})
        self._versions.append(v)
        return v.id

    def list_config_versions(self) -> list[ConfigVersion]:
        return list(self._versions)


class RecordingMail:
    """Recording ``MailClient`` with no delete method. ``fail_next(n)`` simulates send failures."""

    def __init__(self, now=DEFAULT_NOW) -> None:
        self._now = now if callable(now) else (lambda: now)
        self.inbox: dict[str, MailMessage] = {}
        self.read: set[str] = set()
        self.labels: dict[str, set[str]] = {}
        self.sent: list[MailMessage] = []
        self.drafts: list[dict] = []
        self.calls: list[tuple] = []
        self._failures = 0
        self._ids = count(1)

    # -- test helpers --
    def add_inbound(self, message: MailMessage) -> None:
        self.inbox[message.id] = message

    def fail_next(self, n: int = 1) -> None:
        self._failures = n

    @property
    def attempts(self) -> list[tuple]:
        return [c for c in self.calls if c[0] == "send"]

    # -- MailClient --
    def list_unread(self, max_results: int = 20) -> list[MailMessage]:
        return [m for mid, m in self.inbox.items() if mid not in self.read][:max_results]

    def send(self, to: str, subject: str, body: str, thread_id: str | None = None) -> str:
        self.calls.append(("send", to, subject, body, thread_id))
        if self._failures > 0:
            self._failures -= 1
            raise RuntimeError("simulated send failure")
        message_id = f"sent-{next(self._ids)}"
        self.sent.append(MailMessage(id=message_id, thread_id=thread_id or message_id,
                                     sender="me@business.example", to=[to], subject=subject,
                                     body_text=body, received_at=self._now()))
        return message_id

    def add_label(self, message_id: str, label: MailLabel) -> None:
        if label not in _ALLOWED_LABELS:
            raise ValueError(f"label not allowed: {label!r}")
        self.calls.append(("add_label", message_id, label))
        self.labels.setdefault(message_id, set()).add(label)

    def mark_read(self, message_id: str) -> None:
        self.calls.append(("mark_read", message_id))
        self.read.add(message_id)

    def create_draft(self, to: str, subject: str, body: str) -> str:
        self.calls.append(("create_draft", to, subject, body))
        draft_id = f"draft-{next(self._ids)}"
        self.drafts.append({"id": draft_id, "to": to, "subject": subject, "body": body})
        return draft_id


class RecordingCalendar(InMemoryCalendarClient):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.created: list[tuple[str, object]] = []
        self.moved: list[tuple[str, datetime, datetime]] = []
        self.cancelled: list[str] = []

    def create_event(self, event):
        event_id = super().create_event(event)
        self.created.append((event_id, event))
        return event_id

    def move_event(self, event_id, start, end):
        super().move_event(event_id, start, end)
        self.moved.append((event_id, start, end))

    def cancel_event(self, event_id):
        self.cancelled.append(event_id)
        super().cancel_event(event_id)


class RecordingSheets:
    def __init__(self) -> None:
        self.rows: list[tuple[str, list]] = []
        self.updates: list[tuple] = []

    def append_row(self, tab, row) -> str:
        self.rows.append((tab, list(row)))
        return f"{tab}!{len(self.rows)}"

    def update_cell(self, tab, row_ref, column, value) -> None:
        self.updates.append((tab, row_ref, column, value))


class RecordingOwner:
    def __init__(self) -> None:
        self.messages: list[str] = []
        self.deliverable = 0

    def send_to_owner(self, text: str) -> SendResult:
        self.messages.append(text)
        return SendResult(status="sent")

    def verify_signature(self, url: str, form: dict[str, str], signature: str) -> bool:
        return True

    def is_owner(self, from_number: str) -> bool:
        return True

    def parse_inbound(self, form: dict[str, str]) -> OwnerInbound:
        return OwnerInbound(from_number=form.get("From", ""), body=form.get("Body", ""),
                            received_at=DEFAULT_NOW)

    def deliver_queue(self) -> int:
        delivered, self.deliverable = self.deliverable, 0
        return delivered


@dataclass
class Harness:
    tools: Toolbox
    llm: FakeLLM
    mail: RecordingMail
    calendar: RecordingCalendar
    store: FakeStore
    owner: RecordingOwner
    sheets: RecordingSheets
    clock: FakeClock


def make_harness(
    cfg: BusinessConfig,
    llm: FakeLLM | None = None,
    *,
    store: FakeStore | None = None,
    mail: RecordingMail | None = None,
    calendar: RecordingCalendar | None = None,
    owner: RecordingOwner | None = None,
    sheets: RecordingSheets | None = None,
    clock: FakeClock | None = None,
) -> Harness:
    """Build a ``Toolbox`` with recording fakes. Outbound email goes through the real pause guard."""
    clock = clock or FakeClock()
    store = store or FakeStore()
    llm = llm or FakeLLM()
    mail = mail or RecordingMail(now=clock.now)
    calendar = calendar or RecordingCalendar(hours=cfg.hours, buffer_minutes=cfg.buffer_minutes)
    owner = owner or RecordingOwner()
    sheets = sheets or RecordingSheets()
    tools = Toolbox(
        config=cfg,
        store=store,
        gmail=guarded_mail(mail, store, cfg, clock),
        calendar=calendar,
        sheets=sheets,
        owner=owner,
        llm=llm,
        clock=clock,
    )
    return Harness(tools=tools, llm=llm, mail=mail, calendar=calendar,
                   store=store, owner=owner, sheets=sheets, clock=clock)
>>>>>>> ca2eb7e (messages)
