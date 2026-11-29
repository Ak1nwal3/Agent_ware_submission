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
        self._now = now

    def now(self) -> datetime:
        return self._now

    def delta(self, days: float = 0, hours: float = 0, minutes: float = 0) -> timedelta:
        return timedelta(days=days, hours=hours, minutes=minutes)


class FakeLLM:
    """script: {schema class: instance | [instance, ...]}. A list is a queue per schema: the first is
    used, the last stays when the queue runs out (so two ConfigExtraction calls can differ).
    mode="invalid" -> schema.unclear() for everything; invalid_for={Cls} -> only those schemas.
    A schema with no scripted value returns unclear(). `transcript` is what transcribe() returns."""

    def __init__(self, script: dict | None = None, mode: str = "ok", invalid_for: set | None = None,
                 transcript: str = ""):
        self.script = {SelfCheckResult: SelfCheckResult(tone_polite=True), **(script or {})}
        self.mode, self.invalid_for, self.seen = mode, invalid_for or set(), []
        self.transcript = transcript
        self.seen_images: list[list[MediaItem]] = []  # one list per complete() call
        self.transcribed: list[MediaItem] = []

    def complete(self, system, user, schema, images=None):
        self.seen.append((schema, user))
        self.seen_images.append(list(images or []))
        if self.mode == "invalid" or schema in self.invalid_for or schema not in self.script:
            return schema.unclear()
        value = self.script[schema]
        if isinstance(value, list):  # queue per schema: pop the first, keep the last when exhausted
            if not value:
                return schema.unclear()
            value = value.pop(0) if len(value) > 1 else value[0]
        return value.model_copy(deep=True)

    def transcribe(self, audio: MediaItem) -> str:
        self.transcribed.append(audio)
        return self.transcript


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
