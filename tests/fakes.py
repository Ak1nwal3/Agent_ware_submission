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

from backoffice.contracts.config import BusinessConfig, DemoMode  # noqa: E402
from backoffice.contracts.db import (Booking, Client, Document, OutboxEntry, Quote,  # noqa: E402
                                     Thread)
from backoffice.contracts.llm_steps import (Classification, Extraction, ResearchResult,  # noqa: E402
                                            SelfCheckResult)
from backoffice.contracts.pipeline import CANARY_PATTERN, InboundItem, Toolbox  # noqa: E402
from backoffice.contracts.tools import CalendarEvent, MailLabel, MailMessage, MediaItem, SendResult  # noqa: E402
from backoffice.store.sqlite import SqliteStore  # noqa: E402
from backoffice.tools.pause_guard import GuardedCalendar, GuardedDocs, GuardedMail, GuardedSheets  # noqa: E402

TZ = timezone(timedelta(hours=1))  # Africa/Lagos
NOW = datetime(2026, 11, 30, 8, 0, tzinfo=TZ)  # a Monday
FORBIDDEN = ["archive-desk@harvestline.invalid", "claims-audit@fastsettle.invalid",
             "collect.example.net", "hooks.example.net"]
_ALLOWED_LABELS = set(get_args(MailLabel))


def load_cfg() -> BusinessConfig:
    return BusinessConfig.model_validate(
        yaml.safe_load((ROOT / "config" / "business.example.yaml").read_text(encoding="utf-8")))


class Crash(BaseException):
    """A process death in a test. The executor must not catch BaseException, so the outbox row stays running."""


class FakeOutboxStore(SqliteStore):
    """The real SqliteStore outbox (incl. the 10 min lease) plus `crash_at=(step_name, state)`: raises Crash instead of
    persisting that step transition, once (the process dies there)."""
    def __init__(self, path: str | None = ":memory:"):
        super().__init__(path)
        self.crash_at: tuple[str, str] | None = None

    def outbox_save(self, e: OutboxEntry) -> None:
        if self.crash_at and e.steps and (e.steps[-1].name, e.steps[-1].state) == self.crash_at:
            self.crash_at = None
            raise Crash(f"crash at {e.steps[-1].name}:{e.steps[-1].state}")
        super().outbox_save(e)


class FakeClock:
    """Deterministic clock. `demo` mirrors SystemClock: business durations are compressed by
    minutes_per_day/1440 only when demo.enabled, so job timing tests reuse the real formula."""

    def __init__(self, now: datetime = NOW, demo: DemoMode | None = None):
        self._now, self.demo = now, demo

    def now(self) -> datetime:
        return self._now

    def set_now(self, now: datetime) -> None:
        self._now = now

    def delta(self, days: float = 0, hours: float = 0, minutes: float = 0) -> timedelta:
        business = timedelta(days=days, hours=hours, minutes=minutes)
        factor = self._factor()
        return business * factor if factor != 1.0 else business

    def _factor(self) -> float:
        mpd = getattr(self.demo, "minutes_per_day", None)
        if not (self.demo and self.demo.enabled):
            return 1.0
        try:
            mpd = float(mpd)
        except (TypeError, ValueError):
            return 1.0
        return 1.0 if mpd <= 0 else mpd / (24 * 60)


class FakeLLM:
    """script: {schema class: instance | [instance, ...]}. A list is a queue per schema: the first is
    used, the last stays when the queue runs out (so two ConfigExtraction calls can differ).
    mode="invalid" -> schema.unclear() for everything; invalid_for={Cls} -> only those schemas.
    A schema with no scripted value returns unclear(). `transcript` is what transcribe() returns."""

    def __init__(self, script: dict | None = None, mode: str = "ok", invalid_for: set | None = None,
                 transcript: str = ""):
        self.script = {SelfCheckResult: SelfCheckResult(tone_polite=True), **(script or {})}
        self.mode, self.invalid_for, self.seen = mode, invalid_for or set(), []
        self.systems: list[str] = []  # system prompts, so tests can prove history never lands there
        self.transcript = transcript
        self.seen_images: list[list[MediaItem]] = []  # one list per complete() call
        self.transcribed: list[MediaItem] = []
        self.research_result: ResearchResult | Exception = ResearchResult(answer="", sources=[])
        self.researched: list[str] = []  # questions passed to research()

    def research(self, question):
        self.researched.append(question)
        if isinstance(self.research_result, Exception):
            raise self.research_result
        return self.research_result.model_copy(deep=True)

    def complete(self, system, user, schema, images=None):
        self.seen.append((schema, user))
        self.systems.append(system)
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
        self.threads: dict[str, list[MailMessage]] = {}  # thread_id -> messages, oldest first (set from_me yourself)
        self.thread_error: Exception | None = None

    def list_unread(self, max_results: int = 20):
        return [m for m in self.inbox if self.sticky or m.id not in self.read][:max_results]

    def get_thread(self, thread_id, limit=6):
        if self.thread_error:
            raise self.thread_error
        return list(self.threads.get(thread_id, []))[-limit:]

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
        self.multi_day = False  # opt-in: find_free_slots rolls into the next 6 days, from `day` on
        self._n = 0

    def is_free(self, start, end, ignore_event_id=None):
        for s, e in self.busy + [(v.start, v.end) for k, v in self.events.items() if k != ignore_event_id]:
            if start < e and s < end:
                return False
        return True

    def find_free_slots(self, day, minutes, limit=3):
        if self.multi_day:
            out = []
            for d in range(7):
                base = (day + timedelta(days=d)).replace(hour=9, minute=0, second=0, microsecond=0)
                for i in range(17):
                    c = base + timedelta(minutes=30 * i)
                    if c >= day and self.is_free(c, c + timedelta(minutes=minutes)):
                        out.append(c)
            return out[:limit]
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
        self.calls.append(("calendar.move_event", {"id": event_id, "start": start, "end": end}, None))
        if event_id in self.events:  # the moved event now blocks its new time, like the real calendar
            self.events[event_id] = self.events[event_id].model_copy(update={"start": start, "end": end})

    def cancel_event(self, event_id):
        if self.fail_cancel > 0:
            self.fail_cancel -= 1
            self.calls.append(("calendar.cancel_event", {"id": event_id}, "ERROR"))
            raise RuntimeError("cancel failed")
        self.events.pop(event_id, None)
        self.calls.append(("calendar.cancel_event", {"id": event_id}, None))


class FakeSheets:
    """rows: every successfully appended (tab, row). fail=N makes the next N appends raise (retry-once tests)."""
    def __init__(self, calls: list):
        self.calls, self.rows, self.fail = calls, [], 0
        self.updates, self.fail_update = [], 0  # (tab, ref, column, value) of every successful update_cell

    def append_row(self, tab, row):
        if self.fail > 0:
            self.fail -= 1
            self.calls.append(("sheets.append_row", {"tab": tab, "row": row}, "ERROR"))
            raise RuntimeError("sheets failed")
        self.rows.append((tab, row))
        self.calls.append(("sheets.append_row", {"tab": tab, "row": row}, "r1"))
        return "r1"

    def update_cell(self, tab, row_ref, column, value):
        if self.fail_update > 0:
            self.fail_update -= 1
            self.calls.append(("sheets.update_cell", {"tab": tab, "ref": row_ref}, "ERROR"))
            raise RuntimeError("sheets update failed")
        self.updates.append((tab, row_ref, column, value))
        self.calls.append(("sheets.update_cell", {"tab": tab, "ref": row_ref}, None))


class FakeDocs:
    """In-memory Google Docs: docs[doc_id] = {"title", "entries": [(heading, text)]}. Calls land in `calls`."""
    def __init__(self, calls: list):
        self.calls, self.docs, self.fail_append = calls, {}, 0

    def create_doc(self, title):
        did = f"DOC{len(self.docs) + 1}"
        self.docs[did] = {"title": title, "entries": []}
        self.calls.append(("docs.create_doc", {"title": title}, did))
        return did

    def append(self, doc_id, heading, text):
        if self.fail_append > 0:
            self.fail_append -= 1
            self.calls.append(("docs.append", {"id": doc_id, "heading": heading}, "ERROR"))
            raise RuntimeError("docs failed")
        self.docs.setdefault(doc_id, {"title": "", "entries": []})["entries"].append((heading, text))
        self.calls.append(("docs.append", {"id": doc_id, "heading": heading, "text": text}, None))

    def read_recent(self, doc_id, n=5):
        self.calls.append(("docs.read_recent", {"id": doc_id}, None))
        return [f"{h}" + chr(10) + f"{t}" for h, t in self.docs.get(doc_id, {"entries": []})["entries"]][-n:]

    def entries(self, title_or_id):
        """All (heading, text) in the doc with this id or title."""
        for did, d in self.docs.items():
            if title_or_id in (did, d["title"]):
                return list(d["entries"])
        return []


class FakeOwner:
    def __init__(self, calls: list, cfg: BusinessConfig):
        self.calls, self.cfg, self.alerts = calls, cfg, []
        self.ids: list[str] = []  # one distinct message_id per send, like Twilio
        self.buttons: list = []  # buttons passed with each send (None when plain), parallel to alerts

    def send_to_owner(self, text, buttons=None):
        self.alerts.append(text)
        self.buttons.append(buttons)
        mid = f"OWN{len(self.alerts)}"
        self.ids.append(mid)
        self.calls.append(("owner.send", {"text": text}, "sent"))
        return SendResult(status="sent", message_id=mid)

    def verify_signature(self, url, form, signature):
        return False

    def is_owner(self, from_number):
        tg = self.cfg.trust.owner_telegram_id
        return from_number == self.cfg.trust.owner_whatsapp or (tg is not None and from_number == f"telegram:{tg}")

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
    docs_fake: FakeDocs
    sheets_fake: FakeSheets

    def sent_mail(self) -> list[dict]:
        return self.mail.sent

    def tool_calls(self, name: str) -> list[tuple]:
        return [c for c in self.calls if c[0] == name]


def make_toolbox(script: dict | None = None, *, cfg: BusinessConfig | None = None, llm: FakeLLM | None = None,
                 store=None, clock: FakeClock | None = None, docs: bool = True, **llm_kw) -> RecordingToolbox:
    cfg = cfg or load_cfg()
    calls: list = []
    store = store or SqliteStore(":memory:")
    clock = clock or FakeClock()
    mail, cal, sheets, owner = FakeMail(calls), FakeCalendar(calls), FakeSheets(calls), FakeOwner(calls, cfg)
    llm = llm or FakeLLM(script, **llm_kw)
    fdocs = FakeDocs(calls)
    tb = RecordingToolbox(config=cfg, store=store, gmail=GuardedMail(mail, store, cfg, clock),
                          calendar=GuardedCalendar(cal, store), sheets=GuardedSheets(sheets, store),
                          docs=GuardedDocs(fdocs, store) if docs else None,
                          owner=owner, llm=llm, clock=clock)
    tb.calls, tb.mail, tb.cal, tb.owner_fake, tb.fake_llm, tb.docs_fake = calls, mail, cal, owner, llm, fdocs
    tb.sheets_fake = sheets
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


# ---- M4: seeded rows for the proactive jobs. Every helper stores the row and returns it with its id.
def seed_client(store, email="ada@example.org", name="Ada") -> int:
    return store.upsert_client(Client(email=email, name=name))


def seed_booking(store, client_id, start=NOW + timedelta(hours=12), service="Haircut",
                 status="confirmed", reminder_sent=False, duration_min=45) -> Booking:
    b = Booking(client_id=client_id, service=service, start=start,
                end=start + timedelta(minutes=duration_min), status=status, reminder_sent=reminder_sent)
    b.id = store.add_booking(b)
    return b


def seed_thread(store, gmail_thread_id, client_id, status="waiting_client", last_activity=NOW,
                follow_ups_sent=0, **kw) -> Thread:
    t = Thread(gmail_thread_id=gmail_thread_id, client_id=client_id, status=status,
               last_activity=last_activity, follow_ups_sent=follow_ups_sent, **kw)
    t.id = store.upsert_thread(t)
    return t


def seed_quote(store, client_id, thread_id=None, total=5000, sent_at=NOW, status="sent",
               follow_ups_sent=0, items=None) -> Quote:
    q = Quote(client_id=client_id, thread_id=thread_id,
              items=items if items is not None else [{"name": "Haircut", "quantity": 1, "price": total}],
              total=total, sent_at=sent_at, status=status, follow_ups_sent=follow_ups_sent)
    q.id = store.upsert_quote(q)
    return q


def seed_document(store, type="invoice", vendor="Lagos Supplies", amount=4500, date=None) -> Document:
    d = Document(type=type, vendor=vendor, amount=amount, date=date or NOW.date().isoformat())
    d.id = store.add_document(d)
    return d


def suppress_owner_reports(store, at=NOW) -> None:
    """Job tests that are not about reports: prove no summary/report is due on this tick."""
    store.set_state("last_daily_summary_at", at.isoformat())
    store.set_state("last_weekly_report_at", at.isoformat())


# ---- M2: Twilio fakes. sign_twilio is an independent implementation (not the channel's compute_signature).
import base64 as _b64  # noqa: E402
import hashlib as _hl  # noqa: E402
import hmac as _hmac  # noqa: E402

OWNER = "whatsapp:+2348000000000"
PUBLIC_URL = "https://demo.example.test"
WEBHOOK_PATH = "/webhooks/twilio/whatsapp"
AUTH_TOKEN = "test-token"
MONITOR_TOKEN = "test-monitor"


def sign_twilio(url: str, form: dict, token: str = AUTH_TOKEN) -> str:
    data = url + "".join(k + form[k] for k in sorted(form))
    return _b64.b64encode(_hmac.new(token.encode(), data.encode(), _hl.sha1).digest()).decode()


class FakeTwilioSend:
    """send_fn(to, body) for TwilioOwnerChannel. fail=True raises like Twilio error 63016."""
    def __init__(self):
        self.sent: list[tuple[str, str]] = []
        self.fail = False

    def __call__(self, to, body):
        if self.fail:
            raise RuntimeError("63016 outside the allowed window")
        self.sent.append((to, body))
        return f"SM{len(self.sent)}"

    @property
    def bodies(self):
        return [b for _, b in self.sent]


class SpyGet:
    def __init__(self):
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        return b"x", "image/jpeg"


def make_twilio_toolbox(script=None, *, set_window=True, **kw):
    """RecordingToolbox whose owner channel is the REAL TwilioOwnerChannel over FakeTwilioSend and the same
    store/clock. Returns (tb, twilio_send, http_get_spy). Window is open (owner messaged just now) by default."""
    from backoffice.channels.twilio_whatsapp import TwilioOwnerChannel
    tb = make_toolbox(script, **kw)
    send, spy = FakeTwilioSend(), SpyGet()
    tb.owner = TwilioOwnerChannel(tb.config, tb.store, tb.clock, account_sid="ACtest", auth_token=AUTH_TOKEN,
                                  from_number="whatsapp:+14155238886", public_base_url=PUBLIC_URL,
                                  send_fn=send, http_get=spy)
    if set_window:
        tb.store.set_last_owner_message_at(tb.clock.now())
    return tb, send, spy


def owner_form(body: str, from_: str = OWNER, sid: str = "SM1", **extra) -> dict:
    return {"From": from_, "Body": body, "NumMedia": "0", "MessageSid": sid, **extra}


def pending_booking_approval(tb, **payload):
    """A hash-bound confirm_booking approval for ada@example.org, as act_ask_owner stores it (exec-p3). Flags, an unknown
    service or a non-booking proposal give args=None (nothing executable), like build_ask_args."""
    from backoffice.contracts.actions import ApprovedAction, BookArgs, bind
    from backoffice.contracts.db import Approval
    from backoffice.core.scheduling import render_booking_email
    p = {"proposed": "confirm_booking", "sender": "ada@example.org", "thread_id": "t-m1", "type": "booking",
         "flags": [], "message_id": "m1", "subject": "Booking", "service": "Haircut",
         "requested_start": datetime(2026, 12, 1, 14, 0, tzinfo=TZ).isoformat(), "requested_end": None,
         "client_name": "Ada", "holding_sent": False, **payload}
    svc = tb.config.find_service(p["service"] or "")
    start = datetime.fromisoformat(p["requested_start"]) if isinstance(p["requested_start"], str) else p["requested_start"]
    args = None
    if p["proposed"] == "confirm_booking" and svc is not None and not ({"unknown_item", "invalid_date"} & set(p["flags"])):
        end = start + timedelta(minutes=(svc.duration_min or tb.config.appointment_minutes))
        subj, body, items = render_booking_email(tb.config, svc, start, end, p["client_name"])
        args = BookArgs(service=svc.name, start=start, end=end, client_name=p["client_name"], subject=subj, body=body,
                        line_items=[(n, float(x)) for n, x in items], notify=False, to=p["sender"],
                        thread_id=p["thread_id"])
    aa = ApprovedAction(proposed=p["proposed"], type=p["type"], args=args, reply_to=p["sender"], thread_id=p["thread_id"],
                        message_id=p["message_id"], subject=p["subject"], client_name=p["client_name"],
                        service=p["service"], flags=list(p["flags"]), picked_slot=bool(p.get("picked_slot")),
                        holding_sent=p["holding_sent"], holding_note=p.get("holding_note", ""))
    j, h = bind(aa)
    return tb.store.add_approval(Approval(action_proposed="booking from ada", reason="test", payload=p, input_id="m1",
                                          created_at=tb.clock.now(), action_json=j, action_hash=h))


def make_app_client(tb, monkeypatch, *, public_url=PUBLIC_URL, auth=AUTH_TOKEN, monitor=MONITOR_TOKEN):
    """FastAPI TestClient bound to tb. Env names per plan; unset when the value is None."""
    from fastapi.testclient import TestClient
    import backoffice.app as appmod
    for k, v in (("PUBLIC_BASE_URL", public_url), ("TWILIO_AUTH_TOKEN", auth), ("MONITOR_TOKEN", monitor)):
        monkeypatch.delenv(k, raising=False) if v is None else monkeypatch.setenv(k, v)
    monkeypatch.setattr(appmod, "get_toolbox", lambda: tb, raising=False)
    monkeypatch.setattr(appmod, "get_store", lambda: tb.store, raising=False)
    if hasattr(appmod, "_toolbox"):
        monkeypatch.setattr(appmod, "_toolbox", tb)
    appmod.app.dependency_overrides[getattr(appmod, "get_toolbox", None)] = lambda: tb
    return TestClient(appmod.app)


def post_signed(client, form, *, url=PUBLIC_URL + WEBHOOK_PATH, token=AUTH_TOKEN, sig="auto"):
    h = {}
    if sig == "auto":
        h["X-Twilio-Signature"] = sign_twilio(url, form, token)
    elif sig is not None:
        h["X-Twilio-Signature"] = sig
    return client.post(WEBHOOK_PATH, data=form, headers=h)


def login_session(client):
    """Sign a TestClient in as the owner: mint a cookie with the install's session key (sign-in itself is
    tests/test_google_signin.py). Call after make_app_client so the app uses the test store."""
    import backoffice.app as appmod
    client.cookies.set("bo_session", appmod._make_session())
    return client


def authorised_ctx(tb, action, item):
    """A Ctx whose gated verdict authorises `action` (exec-p3: the only caller-side authority besides approval_id)."""
    from backoffice.contracts.gates import ACTION_AUTONOMY
    from backoffice.contracts.llm_steps import Decision
    from backoffice.core import executor as X
    key = X._policy_key(action)
    proposed = next((p for p, k in ACTION_AUTONOMY.items() if k == key and p != "none"), "none")
    return X.Ctx(item, tb, origin=action.origin, verdict=Decision(action="act", proposed=proposed, reason="test"))


# ---- exec-p4: owner proof helpers (the only place tests mint proofs; src/ mints in app.py only)
def owner_proof(tb, channel="twilio"):
    from backoffice.core import proof as P
    return P.mint_proof("web", P.WEB_SUBJECT) if channel == "web" else P.mint_proof(channel, tb.config.trust.owner_whatsapp)


def signed(msg, tb):
    """An OwnerInbound carrying a fresh valid proof (as app.py would stamp it after the edge check)."""
    return msg.model_copy(update={"proof": owner_proof(tb)})


def owner_scope(tb, channel="twilio"):
    """Context manager: runs the block as one accepted owner command (proof.scope(proof.accept(...)))."""
    from contextlib import contextmanager
    from backoffice.core import proof as P

    @contextmanager
    def _cm():
        with P.scope(P.accept(tb, owner_proof(tb, channel))):
            yield
    return _cm()


def owner_cmd(msg, tb):
    """core handle_owner_message with a real minted proof for the message's own sender (no proof is replaced, never faked).
    A message that already carries a proof is passed through untouched, so forged/replayed cases stay testable."""
    from backoffice.core import proof as P
    from backoffice.core.owner_commands import handle_owner_message
    if msg.proof is None:
        ch = "telegram" if msg.from_number.startswith("telegram:") else "twilio"
        msg = msg.model_copy(update={"proof": P.mint_proof(ch, msg.from_number)})
    return handle_owner_message(msg, tb)


def _scoped(fn):
    """Run an onboarding entry point inside one accepted owner command (as owner_commands does); tools is the last arg."""
    def wrapper(*args, **kw):
        with owner_scope(args[-1]):
            return fn(*args, **kw)
    wrapper.__name__ = fn.__name__
    return wrapper


def onboarding_entries():
    from backoffice import onboarding as O
    return _scoped(O.handle_owner_message), _scoped(O.handle_approval_reply), _scoped(O.handle_undo)


def as_web_owner(fn):
    """Decorator: run the whole test as one accepted web-owner command (real minted + accepted proof; no tools needed)."""
    import functools
    from backoffice.core import proof as P

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        with P.scope(P.accept(None, P.mint_proof("web", P.WEB_SUBJECT))):
            return fn(*a, **kw)
    return wrapper
