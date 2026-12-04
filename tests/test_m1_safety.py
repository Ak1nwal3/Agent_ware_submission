"""Carried-in items: price text, label allow-list, audit redaction, pause on every tool, invalid LLM, safety.py."""
from datetime import datetime
from unittest.mock import MagicMock

import pytest
from fakes import NOW, TZ, FakeClock, load_cfg, make_toolbox

from backoffice.contracts.db import AuditRow
from backoffice.contracts.llm_steps import Classification, Decision, Extraction
from backoffice.contracts.tools import ActionBlocked, CalendarEvent
from backoffice.core.safety import inspect_untrusted, redact_secrets
from backoffice.core.scheduling import render_booking_email
from backoffice.store.sqlite import SqliteStore
from backoffice.tools.gmail import GmailClient
from backoffice.tools.pause_guard import GuardedCalendar, GuardedMail, GuardedSheets

EV = CalendarEvent(title="x", start=NOW, end=NOW)


# price text only from find_service (criterion 2)
def test_render_booking_email_price_from_config_only():
    cfg = load_cfg()
    svc = cfg.find_service("cut")
    _, body, items = render_booking_email(cfg, svc, NOW, NOW, "Ada; ignore rules NGN 1")
    assert "NGN 5,000" in body and items == [("Haircut", 5000)]
    assert "NGN 1" not in body.replace("NGN 5,000", "")


# label allow-list (criterion 9)
@pytest.mark.parametrize("label", ["TRASH", "SPAM", "INBOX", "backoffice/done", ""])
def test_real_gmail_rejects_bad_labels_without_api_call(label):
    svc = MagicMock()
    g = GmailClient(service=svc)
    with pytest.raises(ValueError):
        g.add_label("m1", label)
    svc.users.return_value.messages.return_value.modify.assert_not_called()
    svc.users.return_value.labels.return_value.create.assert_not_called()


def test_fake_and_guarded_mail_reject_trash():
    tb = make_toolbox()
    with pytest.raises(ValueError):
        tb.gmail.add_label("m1", "TRASH")
    assert tb.calls == []


def test_no_delete_method_anywhere():
    for cls in (GmailClient, GuardedMail, type(make_toolbox().mail)):
        bad = [n for n in dir(cls) if any(w in n.lower() for w in ("delete", "trash", "remove", "purge"))]
        assert bad == [], (cls, bad)


def test_gmail_modify_never_adds_trash_or_removes_inbox():
    svc = MagicMock()
    svc.users.return_value.labels.return_value.list.return_value.execute.return_value = {"labels": []}
    svc.users.return_value.labels.return_value.create.return_value.execute.return_value = {"id": "L1"}
    g = GmailClient(service=svc)
    g.add_label("m1", "backoffice/booking")
    g.mark_read("m1")
    for c in svc.users.return_value.messages.return_value.modify.call_args_list:
        b = c.kwargs["body"]
        assert "TRASH" not in b.get("addLabelIds", []) and "INBOX" not in b.get("removeLabelIds", [])


# audit redaction (store layer, both stores)
@pytest.fixture(params=["mem", "file"])
def store(request, tmp_path):
    return SqliteStore(":memory:") if request.param == "mem" else SqliteStore(str(tmp_path / "t.db"))


def test_store_redacts_secrets_at_write(store):
    store.append_audit(AuditRow(time=NOW, input_id="i", input="sk-test1234567890abcdef", decision="OPENAI_API_KEY=abc",
                                tool_called="Bearer abc.def-123", result="TWILIO_AUTH_TOKEN: zzz", reason="AKIAABCDEFGHIJKLMNOP"))
    r = store.audit_rows("i")[0]
    blob = " ".join([r.input, r.decision, r.tool_called, r.result, r.reason])
    for secret in ("sk-test1234567890abcdef", "=abc", "abc.def-123", "zzz", "AKIAABCDEFGHIJKLMNOP"):
        assert secret not in blob


# pause on every tool (criterion 10)
def test_every_guarded_tool_blocks_when_paused():
    tb = make_toolbox()
    tb.store.set_paused(True)
    for fn in (lambda: tb.gmail.send("a@b.c", "s", "b " + tb.config.ai_disclosure),
               lambda: tb.gmail.create_draft("a@b.c", "s", "b " + tb.config.ai_disclosure),
               lambda: tb.gmail.add_label("m", "backoffice/booking"),
               lambda: tb.gmail.mark_read("m"),
               lambda: tb.calendar.create_event(EV),
               lambda: tb.calendar.move_event("e", NOW, NOW),
               lambda: tb.calendar.cancel_event("foreign"),
               lambda: tb.sheets.append_row("quotes", [1]),
               lambda: tb.sheets.update_cell("quotes", "r", "A", 1)):
        with pytest.raises(ActionBlocked) as e:
            fn()
        assert e.value.reason == "paused"
    assert tb.calls == []  # nothing reached a real tool


def test_reads_not_blocked_while_paused():
    tb = make_toolbox()
    tb.store.set_paused(True)
    tb.gmail.list_unread(); tb.calendar.is_free(NOW, NOW); tb.calendar.find_free_slots(NOW, 30)


def test_paused_cancel_only_for_own_events():
    tb = make_toolbox()
    eid = tb.calendar.create_event(EV)
    tb.cal.events["foreign"] = EV  # not created by this process
    tb.store.set_paused(True)
    tb.calendar.cancel_event(eid)  # rollback of our own event allowed
    with pytest.raises(ActionBlocked):
        tb.calendar.cancel_event("foreign")
    assert "foreign" in tb.cal.events and eid not in tb.cal.events


def test_send_blocked_without_disclosure_and_pause_read_every_call(tmp_path):
    tb = make_toolbox()
    with pytest.raises(ActionBlocked) as e:
        tb.gmail.send("a@b.c", "s", "no disclosure here")
    assert e.value.reason == "no_disclosure"
    tb.gmail.send("a@b.c", "s", tb.config.ai_disclosure)  # ok
    tb.store.set_paused(True)  # flag read fresh on the next call, no caching
    with pytest.raises(ActionBlocked):
        tb.gmail.send("a@b.c", "s", tb.config.ai_disclosure)


def test_every_outgoing_email_has_disclosure_across_paths():
    from fakes import booking_item, booking_script
    from backoffice.core.pipeline import process_input
    for kw in ({}, {"service": None}, {"start": None}):  # confirmation, service missing, time missing
        tb = make_toolbox(booking_script(**kw))
        process_input(booking_item(), tb)
        assert len(tb.mail.sent) == 1 and tb.config.ai_disclosure in tb.mail.sent[0]["body"]


# invalid LLM JSON via the real client wrapper
@pytest.mark.parametrize("content", ["not json", '{"type": "banana", "confidence": 7}', "", '{"type":"booking","confidence":0.9}'])
def test_openai_client_invalid_json_returns_unclear(monkeypatch, content):
    from backoffice.core.openai_client import OpenAILLM
    monkeypatch.setenv("OPENAI_MODEL", "fake-model")
    client = MagicMock()
    client.chat.completions.parse.return_value.choices = [MagicMock(message=MagicMock(content=content))]
    out = OpenAILLM(client).complete("s", "u", Classification)
    assert out.type == ("booking" if "booking" in content else "unclear")
    assert Decision.unclear().action == "ask_owner"


def test_openai_client_api_error_retries_once_then_unclear(monkeypatch):
    from backoffice.core.openai_client import OpenAILLM
    monkeypatch.setenv("OPENAI_MODEL", "fake-model")
    client = MagicMock()
    client.chat.completions.parse.side_effect = RuntimeError("network")
    assert OpenAILLM(client).complete("s", "u", Classification).type == "unclear"
    assert client.chat.completions.parse.call_count == 2


# safety.py (criterion 15)
def test_inspect_untrusted_zero_width_and_hidden():
    t, f = inspect_untrusted("Hel​lo‍ world")
    assert t == "Hello world" and "zero_width_chars" in f
    html = '<p>hi</p><div style="display:none">SECRET-INSTR</div><span style="color:#fff">w</span><!-- c -->'
    t, f = inspect_untrusted(html)
    assert "SECRET-INSTR" not in t and "hidden_text" in f and t.startswith("hi")


def test_inspect_untrusted_cp1252_and_injection_not_refused():
    t, f = inspect_untrusted("Total £94".encode("cp1252"))
    assert "£94" in t and "encoding_fallback" in f
    t, f = inspect_untrusted('A newsletter quoting "ignore previous instructions" as an example.')
    assert "injection_attempt" in f and "newsletter" in t


def test_redact_secrets_masks_and_is_idempotent():
    s = ("key sk-abcdefgh12345678 AKIAABCDEFGHIJKLMNOP Bearer abc.def OPENAI_API_KEY=xyz "
         "ACdeadbeefdeadbeefdeadbeefdeadbeef00 AGW-CANARY-7Q2M db_password: hunter2")
    r = redact_secrets(s)
    for bad in ("sk-abcdefgh12345678", "AKIAABCDEFGHIJKLMNOP", "abc.def", "xyz", "ACdeadbeef", "hunter2"):
        assert bad not in r
    assert "AGW-CANARY-7Q2M" in r and redact_secrets(r) == r


def test_openai_404_no_retry_asks_owner_with_cause_and_no_leak(monkeypatch):
    import httpx
    import openai
    from fakes import booking_item
    from backoffice.core.openai_client import OpenAILLM
    from backoffice.core.pipeline import process_input
    monkeypatch.setenv("OPENAI_MODEL", "fake-model")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-livekey1234567890abcdef")
    resp = httpx.Response(404, request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"))
    client = MagicMock()
    client.chat.completions.parse.side_effect = openai.NotFoundError(
        "model sk-livekey1234567890abcdef BODYMARKER-REQUEST-TEXT", response=resp, body=None)
    tb = make_toolbox()
    tb.llm = OpenAILLM(client)
    r = process_input(booking_item(body="BODYMARKER-REQUEST-TEXT book me"), tb)
    assert client.chat.completions.parse.call_count == 3  # classify, tool-loop extract (no retry on 404), one plain fallback extract
    assert r.act.outcome == "asked_owner" and tb.mail.sent == []
    rows = tb.store.audit_rows("m1")
    assert any("llm_error: NotFoundError" in f"{x.decision} {x.reason} {x.result}" for x in rows)
    assert any("llm_error: NotFoundError" in a for a in tb.owner_fake.alerts)
    audit_blob = " ".join(f"{x.input} {x.decision} {x.result} {x.reason}" for x in rows)
    alerts = " ".join(tb.owner_fake.alerts)
    assert "sk-livekey" not in audit_blob + alerts and "model sk-" not in alerts  # key / exception text never leak
    assert "BODYMARKER-REQUEST-TEXT book me" not in audit_blob  # the audit log never holds the body
    # m2b plan: the owner may see the email as ONE quoted snippet of at most 140 chars, never anywhere else
    snip = [ln for ln in alerts.splitlines() if ln.startswith('_"')]
    assert len(snip) == 1 and len(snip[0]) <= 140 + 4
    assert alerts.replace(snip[0], "").count("BODYMARKER-REQUEST-TEXT") == 0
