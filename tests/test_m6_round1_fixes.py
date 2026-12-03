"""m6-google-link round-1 review fixes (docs/reviews/m6-google-link.md): B1, B2, N2, N3, N5, N8.
Fakes only: no network, no browser, no live Google. The pause-notice changes (N6) live in test_pause_notice.py."""
import json
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fakes import (NOW, TZ, FakeClock, booking_item, booking_script, load_cfg, make_toolbox, mail_message,
                   pending_booking_approval)
from test_google_link import (BEARER, SCOPES, STALE, _guards, booked_tb, cal_off_tb, connect, offline, run, say,  # noqa: F401
                              switch, w, write_token)
from test_m2d_owner_tasks import PLAN, mail_tb, preview, say as owner_say, seed_clients  # noqa: F401

import backoffice.tools.factory as factory
from backoffice.contracts.db import Approval
from backoffice.contracts.llm_steps import Classification, Extraction
from backoffice.contracts.tools import ActionBlocked
from backoffice.core import blocked as B
from backoffice.core import owner_mail
from fakes import owner_cmd as handle_owner_message
from backoffice.monitor import views
from backoffice.tools import google_auth, pause_guard
from backoffice.tools.pause_guard import GuardedCalendar, GuardedDocs, GuardedMail, GuardedSheets, OfflineClient

ROOT = Path(__file__).resolve().parent.parent
OT_STALE = B.OWNER_TASK_STALE_TEXT


def mark_stale(tb, *ids):
    tb.store.kv_set(B.STALE_KEY, json.dumps(list(ids)))


def sends(tb):
    return [c for c in tb.calls if c[0] == "gmail.send"]


# ============================================================================== B1 stale owner task
def test_b1_stale_owner_task_not_sent_from_telegram_text_and_reject_works():
    tb = mail_tb()
    _, pend = preview(tb)
    aid = pend[0].id
    mark_stale(tb, aid)
    out = "\n".join(owner_say(tb, f"{aid} 1"))
    assert sends(tb) == [] and tb.mail.sent == []
    assert tb.store.get_approval(aid).decision == "pending"
    assert "previous Google account" in out and "planned" in out  # owner-task wording, not the customer-email one
    assert B.STALE_TEXT.split(".")[0] not in out
    assert f"Send *{aid} 3*" in out
    owner_say(tb, f"{aid} 3")
    assert tb.store.get_approval(aid).decision == "rejected" and tb.mail.sent == []


def test_b1_execute_refuses_directly_and_sends_nothing():
    tb = mail_tb()
    _, pend = preview(tb)
    mark_stale(tb, pend[0].id)
    tb.calls.clear()
    r = owner_mail.execute(pend[0], tb)
    assert r.outcome == "failed" and r.detail == OT_STALE
    assert sends(tb) == [] and tb.mail.sent == []
    assert tb.store.get_approval(pend[0].id).decision == "pending"


def test_b1_continue_for_remaining_recipients_same_approval_sends_only_the_rest():
    cfg = load_cfg().model_copy(update={"email_rate_limit_per_hour": 10})
    tb = mail_tb([f"c{i}@example.org" for i in range(14)], cfg=cfg)
    _, pend = preview(tb)
    first = pend[0].id
    out = "\n".join(owner_say(tb, "yes"))
    assert len(tb.mail.sent) == 10 and "continue" in out
    from backoffice.core import owner_focus
    rest = [a for a in owner_focus.pending_sorted(tb.store) if a.kind == "owner_task"]
    assert len(rest) == 1 and rest[0].id == first  # B2: same approval, claimed ("approved", empty hash), no new one
    assert tb.store.get_approval(first).decision == "approved" and not tb.store.get_approval(first).executed_hash
    tb.clock._now += timedelta(minutes=61)
    owner_say(tb, "pending")
    owner_say(tb, "continue")
    assert len(tb.mail.sent) == 14 and len({m["to"] for m in tb.mail.sent}) == 14  # only the rest was sent
    assert tb.store.get_approval(first).decision == "approved"


def test_b1_web_decide_route_owner_task_vs_customer_email(w):
    connect(w, "connect", "a@glow.example")
    task = w.st.add_approval(Approval(kind="owner_task", action_proposed="Email 1 customer", reason="owner instruction",
                                      payload={"type": "email_customers", "recipients": ["ada@example.org"],
                                               "subject": "Hello", "note": "We have new hours.", "service": None},
                                      created_at=NOW))
    booking = pending_booking_approval(w.tb)
    mark_stale(w.tb, task, booking)
    w.tb.calls.clear()
    for choice, extra in (("approve", {}), ("edit", {"text": "hi"})):
        r = w.c.post(f"/api/app/approvals/{task}/decide", json={"choice": choice, **extra})
        assert r.status_code == 409 and r.json()["error"] == "stale_approval" and r.json()["message"] == OT_STALE, (choice, r.text)
        r = w.c.post(f"/api/app/approvals/{booking}/decide", json={"choice": choice, **extra})
        assert r.status_code == 409 and r.json()["message"] == STALE and OT_STALE != STALE, (choice, r.text)
    assert sends(w.tb) == [] and w.tb.mail.sent == []
    assert w.st.get_approval(task).decision == "pending"
    r = w.c.post(f"/api/app/approvals/{task}/decide", json={"choice": "reject"})
    assert r.status_code == 200 and w.st.get_approval(task).decision == "rejected" and w.tb.mail.sent == []


def test_b1_view_stale_text_per_kind(w):
    task = w.st.add_approval(Approval(kind="owner_task", action_proposed="Email 2 customers", reason="r",
                                      payload={"type": "email_customers", "recipients": ["a@x.org"]}, created_at=NOW))
    booking = pending_booking_approval(w.tb)
    fresh = pending_booking_approval(w.tb)
    mark_stale(w.tb, task, booking)
    items = {i["id"]: i for i in w.c.get("/api/app/approvals").json()["items"]}
    assert items[task]["stale"] is True and items[task]["stale_text"] == OT_STALE
    assert items[booking]["stale"] is True and items[booking]["stale_text"] == STALE
    assert items[fresh]["stale"] is False and items[fresh]["stale_text"] == ""
    assert views.STALE_TEXT == STALE


# ============================================================================== B2 startup never consents
@pytest.fixture
def nofl(monkeypatch, tmp_path):
    """Fake consent flow that fails the test if it is ever asked to open a browser."""
    calls = []

    class Flow:
        @classmethod
        def from_client_secrets_file(cls, *a, **k):
            calls.append("from_client_secrets_file")
            return cls()

        def run_local_server(self, **kw):
            calls.append("run_local_server")
            raise AssertionError("run_local_server must never be called at startup")
    import google_auth_oauthlib.flow as gflow
    monkeypatch.setattr(gflow, "InstalledAppFlow", Flow)
    for k in ("GOOGLE_TOKEN_FILE", "GOOGLE_CREDENTIALS_FILE"):
        monkeypatch.delenv(k, raising=False)
    return calls


def tools_args():
    tb = make_toolbox()
    return tb.config, tb.store, tb.clock


def test_b2_no_token_no_credentials_file_builds_offline_guards(nofl, monkeypatch, tmp_path):
    monkeypatch.setenv("GOOGLE_TOKEN_FILE", str(tmp_path / "missing-token.json"))
    monkeypatch.setenv("GOOGLE_CREDENTIALS_FILE", str(tmp_path / "missing-credentials.json"))
    for name in ("GmailClient", "GoogleCalendarClient"):
        monkeypatch.setattr(factory, name, lambda *a, **k: (_ for _ in ()).throw(AssertionError("real client built")))
    cfg, st, clock = tools_args()
    mail, cal, sheets = factory.build_tools(cfg, st, clock)
    assert isinstance(mail._i, OfflineClient) and isinstance(cal._i, OfflineClient)
    with pytest.raises(ActionBlocked) as e:
        mail.send("ada@example.org", "s", "b " + cfg.ai_disclosure)
    assert e.value.reason == "not_connected"
    assert nofl == []


def test_b2_env_unset_entirely_is_offline_too(nofl):
    cfg, st, clock = tools_args()
    mail, cal, _ = factory.build_tools(cfg, st, clock)
    assert offline(mail) and offline(cal) and nofl == []


def test_b2_token_without_base_scopes_is_offline(nofl, monkeypatch, tmp_path):
    tok = tmp_path / "token.json"
    write_token(tok, scopes=["https://www.googleapis.com/auth/spreadsheets"])
    monkeypatch.setenv("GOOGLE_TOKEN_FILE", str(tok))
    cfg, st, clock = tools_args()
    mail, cal, _ = factory.build_tools(cfg, st, clock)
    assert offline(mail) and offline(cal) and nofl == []


def test_b2_valid_base_token_builds_real_clients_and_failure_falls_back(nofl, monkeypatch, tmp_path):
    tok = tmp_path / "token.json"
    write_token(tok, scopes=google_auth.BASE_SCOPES)
    monkeypatch.setenv("GOOGLE_TOKEN_FILE", str(tok))
    built = []

    class FakeGmail:
        def __init__(self):
            built.append("gmail")

    class FakeCal:
        def __init__(self, cfg, cfg_provider=None):
            built.append("calendar")
    monkeypatch.setattr(factory, "GmailClient", FakeGmail)
    monkeypatch.setattr(factory, "GoogleCalendarClient", FakeCal)
    cfg, st, clock = tools_args()
    mail, cal, _ = factory.build_tools(cfg, st, clock)
    assert isinstance(mail._i, FakeGmail) and isinstance(cal._i, FakeCal) and built == ["gmail", "calendar"]

    def boom():
        raise RuntimeError("constructor failed")
    monkeypatch.setattr(factory, "make_gmail", boom)
    mail, cal, _ = factory.build_tools(cfg, st, clock)
    assert offline(mail) and isinstance(cal._i, FakeCal)
    assert nofl == []


@pytest.mark.parametrize("builder", ["build_docs", "build_sheets"])
def test_b2_docs_sheets_raise_consent_needed_for_unrefreshable_token(nofl, monkeypatch, tmp_path, builder):
    tok = tmp_path / "token.json"
    # no access token and no expiry: not valid, and "not expired" so no refresh is attempted -> consent would be needed
    tok.write_text(json.dumps({"refresh_token": None, "client_id": "cid", "client_secret": "cs", "scopes": SCOPES}),
                   encoding="utf-8")
    from google.oauth2.credentials import Credentials
    monkeypatch.setattr(Credentials, "refresh", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network refresh")))
    monkeypatch.setenv("GOOGLE_TOKEN_FILE", str(tok))
    monkeypatch.setenv("GOOGLE_CREDENTIALS_FILE", str(tmp_path / "credentials.json"))
    import googleapiclient.discovery as disc
    monkeypatch.setattr(disc, "build", lambda *a, **k: (_ for _ in ()).throw(AssertionError("service built")))
    cfg, st, clock = tools_args()
    with pytest.raises(google_auth.ConsentNeeded):
        getattr(factory, builder)(cfg, st, clock)
    assert nofl == []


def test_b2_mark_all_offline_marks_every_live_guard(w):
    st = w.st
    guards = [GuardedMail(object(), st, w.tb.config, w.tb.clock), GuardedCalendar(object(), st),
              GuardedSheets(object(), st), GuardedDocs(object(), st)]
    pause_guard.mark_all_offline()
    assert all(offline(g) for g in guards)
    assert all(offline(getattr(w.tb, n)) for n in ("gmail", "calendar", "sheets", "docs"))


# ============================================================================== N2 offline before consent
def test_n2_change_account_marks_guards_offline_before_consent_thread_starts(w, monkeypatch):
    order = []
    real_off = google_auth._go_offline
    monkeypatch.setattr(google_auth, "_go_offline", lambda: (order.append("offline"), real_off()))
    monkeypatch.setattr(google_auth, "_start_thread_locked", lambda *a, **k: order.append(("thread", offline(w.tb.gmail))))
    monkeypatch.setattr(google_auth, "_revoke_and_delete", lambda: (True, True))
    google_auth.change_account_in_background()
    assert order[0] == "offline" and order[1] == ("thread", True)
    assert all(offline(getattr(w.tb, n)) for n in ("gmail", "calendar", "sheets", "docs"))


# ============================================================================== N3 calendar off, day-only
def test_n3_calendar_off_day_only_email_goes_to_owner_with_no_customer_email():
    friday = datetime(2026, 12, 4, 0, 0, tzinfo=TZ)  # a day without a time of day
    tb = make_toolbox(booking_script(start=friday))
    switch(tb, "calendar", False)
    r = run(tb, booking_item(id="d1", body="Hi, can I come Friday for a haircut? Ada"))
    assert r.act.outcome == "asked_owner" and tb.mail.sent == [] and sends(tb) == []
    assert not [c for c in tb.calls if c[0].startswith("calendar.")]
    assert "switched off" in r.decision.reason
    assert r.act.approval_id and tb.store.get_approval(r.act.approval_id).decision == "pending"


# ============================================================================== N5 held cancel/reschedule/quote
def test_defect_n5_held_cancel_text_tells_owner_to_cancel_it_themselves():
    tb = booked_tb()
    tb.fake_llm.script[Classification] = Classification(type="cancel", confidence=0.9)
    tb.fake_llm.script[Extraction] = Extraction(client_name="Ada")
    switch(tb, "calendar", False)
    tb.calendar._created.clear()
    r = run(tb, booking_item(id="c1", thread_id="TC1", body="please cancel my appointment"))
    assert r.act.outcome == "asked_owner" and tb.mail.sent == []
    assert "Cancel it yourself" in r.decision.needs_owner_because, \
        "src/backoffice/core/pipeline.py:_held_decision: tail dict is keyed 'cancel'/'quote' but proposed is 'cancel_booking'/'send_quote'"
    assert "free times" not in r.decision.needs_owner_because
    assert not [c for c in tb.calls if c[0] == "calendar.cancel_event"]


def test_n5_held_reschedule_keeps_booking_id_in_payload():
    tb = booked_tb()
    from backoffice.contracts.db import Thread
    bid = tb.store.list_bookings()[0].id if hasattr(tb.store, "list_bookings") else None
    assert bid, "booking row expected after booked_tb"
    tb.store.upsert_thread(Thread(gmail_thread_id="TR9", client_id=tb.store.list_bookings()[0].client_id, status="waiting_client",
                                  last_activity=NOW, offered_booking_id=bid))
    tb.fake_llm.script[Classification] = Classification(type="reschedule", confidence=0.9)
    tb.fake_llm.script[Extraction] = Extraction(client_name="Ada", requested_start=datetime(2026, 12, 3, 11, 0, tzinfo=TZ))
    switch(tb, "calendar", False)
    tb.calendar._created.clear()
    r = run(tb, booking_item(id="r9", thread_id="TR9", body="Can we move to Thursday 11am instead?"))
    assert r.act.outcome == "asked_owner" and tb.mail.sent == []
    assert tb.store.get_approval(r.act.approval_id).payload.get("booking_id") == bid


def test_defect_n5_held_quote_text_does_not_mention_free_times():
    tb = make_toolbox({Classification: Classification(type="quote", confidence=0.9),
                       Extraction: Extraction(client_name="Ada", service="Haircut")})
    switch(tb, "calendar", False)
    from backoffice.core.pipeline import _held_decision
    from backoffice.contracts.llm_steps import Decision
    d = _held_decision(ActionBlocked("service_off:calendar"), Decision(action="ask_owner", proposed="send_quote", reason="x"), "send_quote")
    assert "free times" not in d.needs_owner_because and d.proposed == "send_quote", \
        "src/backoffice/core/pipeline.py:_held_decision: tail dict is keyed 'cancel'/'quote' but proposed is 'cancel_booking'/'send_quote'"
    d2 = _held_decision(ActionBlocked("service_off:calendar"), Decision(action="ask_owner", proposed="cancel_booking", reason="x"), "cancel_booking")
    assert "Cancel it yourself" in d2.needs_owner_because


# ============================================================================== N8 reserved kv keys
def test_n8_reserved_kv_comment_lists_new_keys():
    src = (ROOT / "src" / "backoffice" / "contracts" / "db.py").read_text(encoding="utf-8")
    start = src.index("# small key/value state")
    block = src[start:src.index("def kv_get", start)]
    assert block.count("#") >= 10 and "def " not in block
    for key in ("jobs_held", "sheets_id", "sheets_url", "sheets_told", "notes_doc_id", "research_doc_id",
                "tg_reply_window", "owner_focus", "task_sids"):
        assert f'"{key}"' in block, key
