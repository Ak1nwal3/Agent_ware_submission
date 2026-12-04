"""m6-google-link: change business email, disconnect Google, per-service switches (docs/plans/m6-google-link.md,
acceptance criteria 1-66; the number of each criterion is in the test name or docstring).

No browser, no network, no live Google. Every Google client is a recording fake behind the REAL pause guards;
`google_auth._post_revoke` is faked; `InstalledAppFlow` is a fake class; `requests.post` fails any test that reaches it.
Pause-route behaviour (Telegram notice on web pause/resume) is covered elsewhere.
Manual-only: the real Google consent screen, the real revoke endpoint, keyboard use, 390 px fit.
"""
import base64
import html as htmllib
import json
import logging
import os
import re
import stat
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import pytest
from fakes import (NOW, TZ, FakeClock, FakeMail, MONITOR_TOKEN, booking_item, booking_script, load_cfg, make_app_client,
                   make_toolbox, make_twilio_toolbox, mail_message, pending_booking_approval, seed_booking,
                   seed_client, seed_document, seed_quote, seed_thread, suppress_owner_reports)
from fastapi.testclient import TestClient

import backoffice.app as appmod
from backoffice.contracts.db import Approval
from backoffice.contracts.llm_steps import Classification, Extraction, LineItem, OwnerIntent
from backoffice.contracts.tools import ActionBlocked, CalendarEvent, OwnerInbound
from backoffice.core import blocked as B
from backoffice.core.approvals import execute_approval, reject_approval
from fakes import owner_cmd as handle_owner_message
from backoffice.core.pipeline import process_input
from backoffice.core.proactive import send_followup
from backoffice.monitor import google_link, views
from backoffice.scheduler.jobs import run_due
from backoffice.scheduler.poll import poll_once
from backoffice.tools import factory, google_auth
from backoffice.tools.gmail import GmailClient
from backoffice.tools.pause_guard import (GuardedCalendar, GuardedDocs, GuardedMail, GuardedSheets, OfflineClient)
from backoffice.tools.sheets import NullSheets

pytest.importorskip("multipart")
ROOT = Path(__file__).resolve().parent.parent
APPDIR = ROOT / "src" / "backoffice" / "monitor" / "web" / "app"
JS = (APPDIR / "app.js").read_text(encoding="utf-8")
INTEG = (APPDIR / "integrations.html").read_text(encoding="utf-8")
DASH = (APPDIR / "dashboard.html").read_text(encoding="utf-8")
PROFILE = (ROOT / "src" / "backoffice" / "monitor" / "web" / "onboarding" / "profile.html").read_text(encoding="utf-8")
BEARER = {"Authorization": f"Bearer {MONITOR_TOKEN}"}
LOCAL = ("127.0.0.1", 50000)
SECRET = "SENTINEL-REFRESH-TOKEN-0123456789"
SECRET2 = "SENTINEL-NEW-TOKEN-9876543210"
PATHMARK = "PATHMARK"
SCOPES = list(google_auth.SCOPES)
REAL_POST_REVOKE = google_auth._post_revoke
SERVICES = ("gmail", "calendar", "sheets", "docs")
STALE = B.STALE_TEXT
ENVS = ["GOOGLE_TOKEN_FILE", "GOOGLE_CREDENTIALS_FILE", "SHEETS_ID", "NOTES_DOC_ID", "RESEARCH_DOC_ID",
        "GOOGLE_CALENDAR_ID", "OWNER_TELEGRAM_ID", "OWNER_CHANNEL", "TELEGRAM_BOT_TOKEN", "OWNER_WHATSAPP",
        "TICK_SECONDS", "POLL_SECONDS", "SUMMARY_HOUR", "REPORT_WEEKDAY", "REPORT_HOUR"]


# ------------------------------------------------------------------------------------------------ fixtures
@pytest.fixture(autouse=True)
def _guards(monkeypatch):
    for k in ENVS:
        monkeypatch.delenv(k, raising=False)
    google_auth.set_on_connected(None)
    google_auth._state.update({"state": "idle", "message": ""})

    def boom(*a, **k):
        raise AssertionError("real requests.post called from a test")
    import requests
    monkeypatch.setattr(requests, "post", boom)
    yield
    google_auth.set_on_connected(None)
    google_auth._state.update({"state": "idle", "message": ""})


def write_token(path, scopes=SCOPES, refresh=SECRET, with_refresh=True):
    d = {"token": "access-" + refresh, "scopes": list(scopes), "client_secret": "cs-" + refresh}
    if with_refresh:
        d["refresh_token"] = refresh
    Path(path).write_text(json.dumps(d), encoding="utf-8")


class FakeCreds:
    def __init__(self, scopes):
        self.scopes = list(scopes)

    def to_json(self):
        return json.dumps({"token": "access-" + SECRET2, "refresh_token": SECRET2, "scopes": self.scopes})


class Ctl:
    """Controls the fake consent flow, the fake revoke and the fake Google clients for one test."""

    def __init__(self):
        self.runs, self.flows, self.order = [], [], []
        self.mode, self.scopes, self.gate = "ok", SCOPES, None
        self.started = threading.Event()
        self.revoke_calls, self.revoke_status, self.tok_at_revoke = [], 200, []
        self.account, self.profile_calls = "a@glow.example", 0
        self.fail, self.made = set(), []


@pytest.fixture
def w(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    tb = make_toolbox()
    ctl = Ctl()
    tok = tmp_path / f"{PATHMARK}-token.json"
    cred = tmp_path / "credentials.json"
    cred.write_text("{}")
    write_token(tok)
    monkeypatch.setenv("GOOGLE_TOKEN_FILE", str(tok))
    monkeypatch.setenv("GOOGLE_CREDENTIALS_FILE", str(cred))

    class Flow:
        @classmethod
        def from_client_secrets_file(cls, path, scopes):
            ctl.flows.append(scopes)
            return cls()

        def run_local_server(self, **kw):
            ctl.runs.append(kw)
            ctl.order.append(("consent", tok.exists()))
            ctl.started.set()
            if ctl.gate is not None:
                assert ctl.gate.wait(10)
            if ctl.mode == "cancel":
                raise KeyboardInterrupt(f"{SECRET} {tok}")
            return FakeCreds(ctl.scopes)

    import google_auth_oauthlib.flow as gflow
    monkeypatch.setattr(gflow, "InstalledAppFlow", Flow)

    def fake_revoke(token):
        ctl.revoke_calls.append(token)
        ctl.tok_at_revoke.append(tok.exists())
        ctl.order.append(("revoke", tok.exists()))
        if isinstance(ctl.revoke_status, Exception):
            raise ctl.revoke_status
        return ctl.revoke_status
    monkeypatch.setattr(google_auth, "_post_revoke", fake_revoke)

    def acct():
        ctl.profile_calls += 1
        if ctl.account is None:
            raise RuntimeError("profile failed")
        return ctl.account
    tb.mail.account_address = acct

    def stub(name, obj):
        def f(*a, **k):
            ctl.made.append(name)
            if name in ctl.fail:
                raise RuntimeError("constructor failed")
            return obj
        return f
    monkeypatch.setattr(factory, "make_gmail", stub("gmail", tb.mail))
    monkeypatch.setattr(factory, "make_calendar", stub("calendar", tb.cal))
    monkeypatch.setattr(factory, "make_sheets", stub("sheets", tb.sheets_fake))
    monkeypatch.setattr(factory, "make_docs", stub("docs", tb.docs_fake))
    google_auth.set_on_connected(lambda kind: google_link.on_connected(tb, kind))
    c = mkclient(tb, monkeypatch)
    ns = SimpleNamespace(tb=tb, st=tb.store, c=c, ctl=ctl, tok=tok, cred=cred, mp=monkeypatch, texts=[], caplog=caplog,
                         tmp=tmp_path)
    return ns


def mkclient(tb, mp, *, headers=BEARER, base="http://localhost", client=LOCAL, monitor=MONITOR_TOKEN):
    make_app_client(tb, mp, monitor=monitor)
    return TestClient(appmod.app, base_url=base, client=client, follow_redirects=False, headers=headers)


def settle(timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        if google_auth.connect_status()["state"] != "running":
            return google_auth.connect_status()
        time.sleep(0.01)
    raise AssertionError("consent still running")


def post(w, url, body=None, **kw):
    r = w.c.post(url, json={} if body is None else body, **kw)
    w.texts.append(r.text)
    return r


def kvs(st):
    return dict(st._db.execute("SELECT k, v FROM kv").fetchall())


def audit_all(st):
    return st.audit_rows()


def dec(st, name):
    return [r for r in st.audit_rows() if r.decision == name]


def assert_no_secret(w):
    blobs = {"responses": " ".join(w.texts), "log": w.caplog.text,
             "audit": " ".join(r.model_dump_json() for r in w.st.audit_rows()),
             "kv": json.dumps(kvs(w.st)), "owner": " ".join(w.tb.owner_fake.alerts)}
    for name, blob in blobs.items():
        for needle in (SECRET, SECRET2, PATHMARK, "access-"):
            assert needle not in blob, (name, needle)


def offline(g):
    return isinstance(g._i, OfflineClient)


def assert_plain(tb):
    """Criterion 61: no owner-facing text holds an internal code."""
    for t in tb.owner_fake.alerts:
        assert "service_off:" not in t and "not_connected" not in t, t


def switch(tb, svc, on):
    tb.store.kv_set(f"svc_off:{svc}", "" if on else "1")


def run(tb, item):
    return process_input(item, tb)


def say(tb, text, from_=None):
    handle_owner_message(OwnerInbound(from_number=from_ or tb.config.trust.owner_whatsapp, body=text, received_at=NOW), tb)
    return tb.owner_fake.alerts[-1]


# =============================================================================================== 1-4 guards
ROUTES = [("/api/google/disconnect", {"confirm": True}), ("/api/google/change-account", {"confirm": True}),
          ("/api/app/integrations/gmail/switch", {"on": False}), ("/api/google/notice/dismiss", {}),
          ("/auth/google/connect", {"reconnect": True})]
IDS = ["disconnect", "change", "switch", "dismiss", "reconnect"]


def untouched(w):
    assert w.tok.exists() and google_auth.is_connected()
    assert w.ctl.revoke_calls == [] and w.ctl.runs == []
    assert w.st.kv_get("svc_off:gmail") in (None, "")
    assert google_auth.connect_status()["state"] != "running"
    assert not offline(w.tb.gmail)


@pytest.mark.parametrize("url,body", ROUTES, ids=IDS)
def test_01_unsigned_401_plain_and_no_change(w, url, body):
    c = mkclient(w.tb, w.mp, headers={})
    r = c.post(url, json=body, headers={"Accept": "application/json"})
    assert r.status_code == 401 and "www-authenticate" not in {k.lower() for k in r.headers}
    untouched(w)


@pytest.mark.parametrize("url,body", ROUTES, ids=IDS)
def test_01_monitor_token_unset_bearer_rejected_session_works_no_503(w, url, body):
    c = mkclient(w.tb, w.mp, monitor=None, headers=BEARER)
    assert c.post(url, json=body).status_code == 401  # Bearer needs MONITOR_TOKEN set
    untouched(w)
    c = mkclient(w.tb, w.mp, monitor=None, headers={})
    c.cookies.set("bo_session", appmod._make_session())
    assert c.post(url, json=body).status_code != 401
    settle()  # change-account/reconnect start a daemon consent thread; do not leak it into the next test


@pytest.mark.parametrize("url,body", [ROUTES[2], ROUTES[3]], ids=["switch", "dismiss"])
def test_01_bearer_accepted(w, url, body):
    assert post(w, url, body).status_code == 200


@pytest.mark.parametrize("url,body", ROUTES, ids=IDS)
@pytest.mark.parametrize("hdr", [{"Sec-Fetch-Site": "cross-site"}, {"Origin": "https://evil.example"}],
                         ids=["fetch-site", "origin"])
def test_02_cross_site_403_no_change(w, url, body, hdr):
    r = w.c.post(url, json=body, headers=hdr)
    assert r.status_code == 403
    untouched(w)


@pytest.mark.parametrize("url,body", ROUTES, ids=IDS)
def test_03_non_local_403_local_requests_only(w, url, body):
    before = kvs(w.st)
    for c, h in ((mkclient(w.tb, w.mp, client=("203.0.113.9", 1), base="http://testserver"), {}),
                 (w.c, {"X-Forwarded-For": "1.2.3.4"}), (w.c, {"Host": "abc.ngrok-free.app"})):
        r = c.post(url, json=body, headers=h)
        assert r.status_code == 403, h
        assert "local requests only" in r.text.lower() or url == "/auth/google/connect"
    untouched(w)
    assert kvs(w.st) == before


@pytest.mark.parametrize("url", ["/api/google/disconnect", "/api/google/change-account",
                                 "/api/app/integrations/gmail/switch"])
def test_04_content_type_size_and_json(w, url):
    assert w.c.post(url, content=b'{"confirm": true}', headers={"Content-Type": "text/plain"}).status_code == 415
    big = json.dumps({"confirm": True, "pad": "x" * 70000})
    assert w.c.post(url, content=big, headers={"Content-Type": "application/json"}).status_code == 413
    r = w.c.post(url, content=b"{not json", headers={"Content-Type": "application/json"})
    assert r.status_code == 422 and r.json()["error"] == "invalid"
    untouched(w)


# ===================================================================================== 5-14 disconnect
@pytest.mark.parametrize("body", [{}, {"confirm": False}, {"confirm": "true"}, {"confirm": 1}, []],
                         ids=["none", "false", "string", "int", "list"])
def test_05_disconnect_needs_confirm_true(w, body):
    r = post(w, "/api/google/disconnect", body)
    assert r.status_code == 422 and r.json()["error"] == "confirm_required"
    untouched(w)


def test_06_disconnect_without_token_409(w):
    w.tok.unlink()
    r = post(w, "/api/google/disconnect", {"confirm": True})
    assert r.status_code == 409 and r.json()["error"] == "not_connected" and w.ctl.revoke_calls == []
    w.mp.delenv("GOOGLE_TOKEN_FILE")
    r = post(w, "/api/google/disconnect", {"confirm": True})
    assert r.status_code == 409 and r.json()["error"] == "not_connected"


def test_07_disconnect_while_consent_running_409(w):
    w.ctl.gate = threading.Event()
    assert post(w, "/auth/google/connect", {"reconnect": True}).status_code == 202
    assert w.ctl.started.wait(5)
    r = post(w, "/api/google/disconnect", {"confirm": True})
    assert r.status_code == 409 and r.json()["error"] == "connect_running"
    assert w.ctl.revoke_calls == [] and w.tok.exists()
    w.ctl.gate.set()
    settle()


def test_08_disconnect_revoked(w):
    w.st.kv_set("google_account", "a@glow.example")
    w.st.kv_set("google_account_last", "a@glow.example")
    r = post(w, "/api/google/disconnect", {"confirm": True})
    j = r.json()
    assert r.status_code == 200 and j["state"] == "disconnected" and j["revoked"] is True
    assert j["message"] == "Google is disconnected. The agent's access was removed on Google's side too."
    assert not w.tok.exists() and not google_auth.is_connected()
    assert w.st.kv_get("google_account") == "" and w.st.kv_get("google_account_last") == "a@glow.example"
    assert w.ctl.revoke_calls == [SECRET]
    assert_no_secret(w)


@pytest.mark.parametrize("status", [400, 500, None], ids=["400", "500", "none"])
def test_09_10_revoke_failure_still_deletes_token(w, status):
    w.ctl.revoke_status = status
    r = post(w, "/api/google/disconnect", {"confirm": True})
    j = r.json()
    assert r.status_code == 200 and j["revoked"] is False and j["state"] == "disconnected"
    assert j["message"].startswith("Google is disconnected on this computer.")
    assert "myaccount.google.com/permissions" in j["message"]
    assert not w.tok.exists() and len(w.ctl.revoke_calls) == 1
    assert [r.result for r in dec(w.st, "google_disconnect")] == ["not_revoked"]
    assert_no_secret(w)


@pytest.mark.parametrize("exc", [ConnectionError("down " + SECRET), TimeoutError("slow " + SECRET)], ids=["conn", "timeout"])
def test_10_network_error_inside_the_real_post_revoke(w, monkeypatch, exc):
    import requests

    def boom(url, **kw):
        w.ctl.revoke_calls.append(kw["data"]["token"])
        raise exc
    monkeypatch.setattr(requests, "post", boom)
    monkeypatch.setattr(google_auth, "_post_revoke", REAL_POST_REVOKE)
    r = post(w, "/api/google/disconnect", {"confirm": True})
    j = r.json()
    assert r.status_code == 200 and j["revoked"] is False and not w.tok.exists()
    assert w.ctl.revoke_calls == [SECRET] and SECRET not in r.text
    assert_no_secret(w)


def test_11_revoke_called_once_with_refresh_token_else_token(w):
    assert post(w, "/api/google/disconnect", {"confirm": True}).status_code == 200
    assert w.ctl.revoke_calls == [SECRET]
    write_token(w.tok, with_refresh=False)
    google_auth._revoke_and_delete()
    assert w.ctl.revoke_calls == [SECRET, "access-" + SECRET]


def test_11_real_post_revoke_request_shape(monkeypatch):
    import requests
    seen = {}

    class R:
        status_code = 200

    def rec(url, **kw):
        seen["url"], seen["kw"] = url, kw
        return R()
    monkeypatch.setattr(requests, "post", rec)
    assert google_auth._post_revoke("tok123") == 200
    assert seen["url"] == "https://oauth2.googleapis.com/revoke"
    assert seen["kw"]["data"] == {"token": "tok123"} and seen["kw"]["timeout"] == 10
    assert "tok123" not in seen["url"] and "tok123" not in json.dumps(seen["kw"].get("headers", {}))

    def err(url, **kw):
        raise ConnectionError("tok123 down")
    monkeypatch.setattr(requests, "post", err)
    assert google_auth._post_revoke("tok123") is None


@pytest.mark.parametrize("flow", ["disconnect", "change", "reconnect"])
def test_12_token_and_path_never_leak(w, flow):
    if flow == "disconnect":
        post(w, "/api/google/disconnect", {"confirm": True})
    elif flow == "change":
        w.ctl.gate = threading.Event()
        post(w, "/api/google/change-account", {"confirm": True})
        w.ctl.gate.set()
        settle()
        w.texts.append(json.dumps(w.c.get("/auth/google/status").json()))
    else:
        post(w, "/auth/google/connect", {"reconnect": True})
        settle()
    w.texts.append(w.c.get("/api/app/integrations").text)
    w.texts.append(w.c.get("/api/app/summary").text)
    if flow != "disconnect":
        for r in w.st.audit_rows():
            assert SECRET not in r.model_dump_json()
    # SECRET2 is the new token, written by the fake consent; it must not appear anywhere either
    assert_no_secret(w)


def test_12_cancelled_consent_exception_text_not_leaked(w):
    w.ctl.mode = "cancel"
    post(w, "/api/google/change-account", {"confirm": True})
    s = settle()
    w.texts.append(json.dumps(s))
    assert_no_secret(w)


@pytest.mark.skipif(sys.platform == "win32" or getattr(os, "geteuid", lambda: 1)() == 0,
                    reason="POSIX file permissions: not enforced on Windows or for root")
def test_13_token_unremovable_500(w):
    os.chmod(w.tok, stat.S_IRUSR)
    os.chmod(w.tmp, stat.S_IRUSR | stat.S_IXUSR)
    try:
        r = post(w, "/api/google/disconnect", {"confirm": True})
    finally:
        os.chmod(w.tmp, stat.S_IRWXU)
    j = r.json()
    assert r.status_code == 500 and j["error"] == "token_not_removed"
    assert j["message"] == "Could not remove the saved Google sign-in. Delete the token file by hand and try again."
    assert w.tok.exists() and google_auth.is_connected() and not offline(w.tb.gmail)
    assert dec(w.st, "google_disconnect") == []
    assert not any(r.result in ("revoked", "not_revoked") and r.decision.startswith("google_disconnect")
                   for r in w.st.audit_rows())
    assert_no_secret(w)


def test_14_after_disconnect_everything_offline(w):
    post(w, "/api/google/disconnect", {"confirm": True})
    assert [r.result for r in dec(w.st, "google_disconnect")] == ["revoked"]
    assert dec(w.st, "google_disconnect")[0].tool_called == "google.revoke"
    for g, calls in ALL_CALLS.items():
        guard = getattr(w.tb, g)
        for name, fn in calls:
            with pytest.raises(ActionBlocked) as e:
                fn(guard, w.tb)
            assert e.value.reason == "not_connected", (g, name)
    assert poll_once(w.tb) == 0
    assert poll_once(w.tb) == 0
    r = post(w, "/api/google/disconnect", {"confirm": True})
    assert r.status_code == 409 and r.json()["error"] == "not_connected"


# ============================================================================== 15-22 change and consent
def test_15_prompt_kwargs_exact(w):
    r = post(w, "/api/google/change-account", {"confirm": True})
    assert r.status_code == 202
    settle()
    assert w.ctl.runs == [{"port": 0, "prompt": "select_account consent", "timeout_seconds": 300}]
    w.ctl.runs.clear()
    post(w, "/auth/google/connect", {"reconnect": True})
    settle()
    assert w.ctl.runs == [{"port": 0, "prompt": "consent", "timeout_seconds": 300}]
    w.ctl.runs.clear()
    w.tok.unlink()
    google_auth.set_on_connected(None)
    assert google_auth.connect_in_background()["state"] == "running"
    settle()
    assert w.ctl.runs == [{"port": 0, "timeout_seconds": 300}]  # plain connect: NO prompt kwarg
    assert "prompt" not in w.ctl.runs[0]


def test_16_order_revoke_delete_offline_then_consent(w):
    w.ctl.gate = threading.Event()
    r = post(w, "/api/google/change-account", {"confirm": True})
    assert r.status_code == 202
    assert w.ctl.started.wait(5)
    assert w.ctl.order[0] == ("revoke", True)        # the token still existed when it was sent to Google
    assert w.ctl.order[1] == ("consent", False)      # the file was deleted before the consent opened
    assert not w.tok.exists()
    assert all(offline(getattr(w.tb, s)) for s in ("gmail", "calendar", "sheets", "docs"))  # nothing can send meanwhile
    with pytest.raises(ActionBlocked) as e:
        w.tb.gmail.send("a@b.c", "s", "body " + w.tb.config.ai_disclosure)
    assert e.value.reason == "not_connected" and w.tb.mail.sent == []
    w.ctl.gate.set()
    settle()


def test_16_missing_credentials_409_nothing_revoked(w):
    w.cred.unlink()
    r = post(w, "/api/google/change-account", {"confirm": True})
    j = r.json()
    assert r.status_code == 409 and j["error"] == "cannot_start" and j["message"] == google_auth._MSG_NO_CREDS
    assert w.ctl.revoke_calls == [] and w.tok.exists() and w.ctl.runs == []
    w.cred.write_text("{}")
    w.mp.delenv("GOOGLE_TOKEN_FILE")
    r = post(w, "/api/google/change-account", {"confirm": True})
    assert r.status_code == 409 and r.json()["message"] == google_auth._MSG_NO_TOKEN_VAR and w.ctl.revoke_calls == []


def test_17_change_while_running_409(w):
    w.ctl.gate = threading.Event()
    post(w, "/auth/google/connect", {"reconnect": True})
    assert w.ctl.started.wait(5)
    r = post(w, "/api/google/change-account", {"confirm": True})
    assert r.status_code == 409 and r.json()["error"] == "connect_running" and w.ctl.revoke_calls == [] and w.tok.exists()
    w.ctl.gate.set()
    settle()


def test_17_change_needs_confirm(w):
    for b in ({}, {"confirm": False}, {"confirm": "true"}):
        r = post(w, "/api/google/change-account", b)
        assert r.status_code == 422 and r.json()["error"] == "confirm_required"
    untouched(w)


def test_18_change_without_token_is_plain_chooser_consent(w):
    w.tok.unlink()
    r = post(w, "/api/google/change-account", {"confirm": True})
    j = r.json()
    assert r.status_code == 202 and j["state"] == "running" and j["revoked"] is False and j["message"]
    settle()
    assert w.ctl.revoke_calls == [] and w.ctl.runs[0]["prompt"] == "select_account consent"


def test_19_202_body_and_polling_reaches_connected(w):
    w.ctl.gate = threading.Event()
    r = post(w, "/api/google/change-account", {"confirm": True})
    assert r.status_code == 202
    assert r.json() == {"state": "running", "message": "Waiting for you to choose an account on Google's screen.",
                        "revoked": True}
    assert w.c.get("/auth/google/status").json()["state"] == "running"
    w.ctl.gate.set()
    end = time.time() + 8
    s = {}
    while time.time() < end:
        s = w.c.get("/auth/google/status").json()
        if s["state"] == "connected":
            break
        time.sleep(0.02)
    assert s["state"] == "connected" and google_auth.is_connected()
    assert [r.result for r in dec(w.st, "google_change_started")] == ["revoked"]


def test_20_cancelled_consent_leaves_disconnected(w):
    w.ctl.mode = "cancel"
    post(w, "/api/google/change-account", {"confirm": True})
    s = settle()
    assert s == {"state": "error", "message": google_auth._MSG_FAILED}
    assert not google_auth.is_connected() and not w.tok.exists()
    ig = w.c.get("/api/app/integrations").json()["google"]
    assert all(ig[s]["state"] == "disconnected" for s in SERVICES) and ig["connected"] is False
    assert all(offline(getattr(w.tb, s)) for s in ("gmail", "calendar", "sheets", "docs"))
    assert google_auth.connect_status()["state"] != "connected"


def test_21_partial_grant_keeps_old_token(w):
    before = w.tok.read_bytes()
    w.ctl.scopes = SCOPES[:2]
    post(w, "/auth/google/connect", {"reconnect": True})
    s = settle()
    assert s["state"] == "connected"                         # the old four-scope token is still valid
    assert w.tok.read_bytes() == before                      # the old four-scope token is untouched
    # the status helper shows the old token as connected; the run itself ended with the partial message
    assert google_auth._state["message"] == google_auth._MSG_PARTIAL and google_auth._state["state"] == "error"


def test_21_partial_grant_under_change_is_error(w):
    w.ctl.scopes = SCOPES[:2]
    post(w, "/api/google/change-account", {"confirm": True})
    assert settle() == {"state": "error", "message": google_auth._MSG_PARTIAL}
    assert not w.tok.exists() and not google_auth.is_connected()


def test_22_no_consent_context(w):
    w.tok.unlink()
    with google_auth.no_consent():
        with pytest.raises(google_auth.ConsentNeeded):
            google_auth.get_credentials()
        with pytest.raises(google_auth.ConsentNeeded):
            google_auth.get_credentials(prompt="consent")
    assert w.ctl.runs == [] and w.ctl.flows == []
    info = factory.rebuild_google(w.tb)
    assert info == {"connected": False, "account": "", "failed": []}
    assert w.ctl.made == [] and w.ctl.runs == []
    assert all(offline(getattr(w.tb, s)) for s in ("gmail", "calendar", "sheets", "docs"))
    assert getattr(google_auth._tl, "no_consent", False) is False   # the context manager restores the flag


# ================================================================================================ 23-25 reconnect
def test_23_reconnect_forces_consent_keeps_old_token(w):
    w.ctl.gate = threading.Event()
    before = w.tok.read_bytes()
    r = post(w, "/auth/google/connect", {"reconnect": True})
    assert r.status_code == 202 and r.json()["state"] == "running"
    assert w.ctl.started.wait(5)
    assert len(w.ctl.runs) == 1 and w.tok.read_bytes() == before and w.ctl.revoke_calls == []
    assert [r.decision for r in w.st.audit_rows() if r.decision == "google_reconnect_started"]
    w.ctl.gate.set()
    settle()
    assert w.tok.read_bytes() != before  # replaced only after the four-scope grant


def test_24_plain_connect_calls_zero_arg(w):
    calls = []
    w.mp.setattr(google_auth, "connect_in_background", lambda: calls.append(1) or {"state": "running", "message": "x"})
    w.mp.setattr(google_auth, "reconnect_in_background", lambda: pytest.fail("reconnect must not run"))
    for kw in ({"content": b""}, {"json": {}}, {"json": {"reconnect": False}}, {"json": {"reconnect": "true"}},
               {"content": b"{broken", "headers": {"Content-Type": "application/json"}},
               {"content": b"reconnect", "headers": {"Content-Type": "text/plain"}}):
        r = w.c.post("/auth/google/connect", **kw)
        assert r.status_code == 202, kw
    r = w.c.post("/auth/google/connect", headers={"Accept": "text/html"})
    assert r.status_code == 303 and r.headers["location"] == "/signup#status"
    assert calls == [1] * 7


def test_24_reconnect_with_html_accept_still_json(w):
    r = w.c.post("/auth/google/connect", json={"reconnect": True}, headers={"Accept": "text/html"})
    assert r.status_code == 202 and r.json()["state"] == "running"
    settle()


def test_25_reconnect_while_running_one_flow(w):
    w.ctl.gate = threading.Event()
    post(w, "/auth/google/connect", {"reconnect": True})
    assert w.ctl.started.wait(5)
    r = post(w, "/auth/google/connect", {"reconnect": True})
    assert r.status_code == 202 and r.json()["state"] == "running"
    w.ctl.gate.set()
    settle()
    assert len(w.ctl.runs) == 1


def test_reconnect_missing_creds_error_state(w):
    w.cred.unlink()
    r = post(w, "/auth/google/connect", {"reconnect": True})
    assert r.status_code == 202 and google_auth._state["state"] == "error" and google_auth._state["message"] == google_auth._MSG_NO_CREDS
    assert w.ctl.runs == [] and w.tok.exists()


# ======================================================================== 26-42 account change handling
def connect(w, kind, account):
    w.ctl.account = account
    google_link.on_connected(w.tb, kind)


def test_26_address_cached_lowercased_and_served_without_network(w):
    connect(w, "connect", "Owner@Glow.Example")
    assert w.st.kv_get("google_account") == "owner@glow.example" == w.st.kv_get("google_account_last")
    n = w.ctl.profile_calls
    ig = w.c.get("/api/app/integrations").json()
    sm = w.c.get("/api/app/summary").json()
    assert ig["google"]["account"] == "owner@glow.example" and sm["google_account"] == "owner@glow.example"
    assert w.ctl.profile_calls == n
    assert [r.result for r in dec(w.st, "google_connected")] == ["kind=connect, address=owner@glow.example"]


def test_27_account_null_when_nothing_cached(w):
    ig = w.c.get("/api/app/integrations").json()["google"]
    assert "account" in ig and ig["account"] is None
    sm = w.c.get("/api/app/summary").json()
    assert "google_account" in sm and sm["google_account"] is None


def seed_mailbox_state(w):
    st = w.st
    for k in ("sheets_id", "sheets_url", "sheets_told", "notes_doc_id", "research_doc_id"):
        st.kv_set(k, "OLD-" + k)
    cid = seed_client(st)
    c = st.get_client(cid)
    c.sheets_row = "Clients!A7"
    st.upsert_client(c)
    seed_quote(st, cid)
    q = st.list_quotes()[0]
    q.sheets_row = "Quotes!A3"
    st.upsert_quote(q)
    d = seed_document(st)
    d.sheets_row = "Invoices!A2"
    st._update("documents", d)
    ths = {s: seed_thread(st, f"g-{s}", cid, status=s) for s in ("open", "waiting_client", "waiting_owner", "done", "stopped")}
    return cid, ths


def test_28_change_a_to_b_audit_notice_kv(w):
    connect(w, "connect", "a@glow.example")
    cid, ths = seed_mailbox_state(w)
    connect(w, "change", "B@Other.example")
    ch = dec(w.st, "google_account_changed")
    assert len(ch) == 1 and ch[0].result == "from=a@glow.example, to=b@other.example"
    assert SECRET not in ch[0].model_dump_json() and "token" not in ch[0].reason
    assert w.st.kv_get("google_account") == "b@other.example" == w.st.kv_get("google_account_last")
    n = json.loads(w.st.kv_get("google_change_notice"))
    assert n["from"] == "a@glow.example" and n["to"] == "b@other.example" and n["at"]
    codes = [x["code"] for x in n["warnings"]]
    assert "new_records" in codes
    lc = w.c.get("/api/app/integrations").json()["google"]["last_change"]
    assert lc["from"] == "a@glow.example" and lc["to"] == "b@other.example" and lc["warnings"]
    assert set(lc) == {"from", "to", "at", "warnings"} and set(lc["warnings"][0]) == {"code", "message"}


def test_29_same_address_and_first_connect_are_not_changes(w):
    cid, ths = seed_mailbox_state(w)
    before_kv = {k: w.st.kv_get(k) for k in ("sheets_id", "sheets_url", "sheets_told", "notes_doc_id", "research_doc_id")}
    connect(w, "connect", "a@glow.example")              # first ever connect
    assert dec(w.st, "google_account_changed") == []
    connect(w, "reconnect", "a@glow.example")            # same address
    connect(w, "connect", "A@glow.example")
    assert dec(w.st, "google_account_changed") == [] and w.st.kv_get("google_change_notice") in (None, "")
    assert {k: w.st.kv_get(k) for k in before_kv} == before_kv
    assert w.st.get_client(cid).sheets_row == "Clients!A7"
    assert {t.gmail_thread_id: t.status for t in w.st.list_threads()} == {f"g-{s}": s for s in ths}
    assert w.st.kv_get("google_stale_approvals") in (None, "")


def test_30_reconnect_to_another_account_is_a_change(w):
    connect(w, "connect", "a@glow.example")
    seed_mailbox_state(w)
    connect(w, "reconnect", "b@other.example")
    assert len(dec(w.st, "google_account_changed")) == 1
    assert w.st.kv_get("sheets_id") == "" and w.st.get_client(1).sheets_row == ""


def test_31_unreadable_address_after_change_is_a_change_and_keeps_last(w):
    connect(w, "connect", "a@glow.example")
    seed_mailbox_state(w)
    connect(w, "change", None)
    assert w.st.kv_get("google_account") == "" and w.st.kv_get("google_account_last") == "a@glow.example"
    ch = dec(w.st, "google_account_changed")
    assert len(ch) == 1 and ch[0].result == "from=a@glow.example, to=unknown"
    assert w.st.kv_get("sheets_id") == ""
    assert w.c.get("/api/app/integrations").json()["google"]["account"] is None


def test_32_ids_cleared_next_sheet_use_tells_owner_once(w):
    connect(w, "connect", "a@glow.example")
    seed_mailbox_state(w)
    connect(w, "change", "b@other.example")
    for k in ("sheets_id", "sheets_url", "sheets_told", "notes_doc_id", "research_doc_id"):
        assert w.st.kv_get(k) == "", k
    # the create-on-first-use path now runs: simulate the new sheet being created, a quote is recorded, owner told once
    w.tb.owner_fake.alerts.clear()
    w.tb.fake_llm.script.update({Classification: Classification(type="quote", confidence=0.9),
                                 Extraction: Extraction(client_name="Ada", items=[LineItem(name="Haircut")])})
    w.st.kv_set("sheets_url", "https://sheets.example/NEW")
    run(w.tb, booking_item(id="q1", thread_id="TQ1"))
    run(w.tb, booking_item(id="q2", thread_id="TQ2"))
    assert sum("https://sheets.example/NEW" in a for a in w.tb.owner_fake.alerts) == 1
    assert len(w.tb.sheets_fake.rows) == 2


def test_32_next_note_makes_a_new_doc(w):
    connect(w, "connect", "a@glow.example")
    w.st.kv_set("notes_doc_id", "OLD-DOC")
    connect(w, "change", "b@other.example")
    w.tb.fake_llm.script[OwnerIntent] = OwnerIntent(kind="add_note", confidence=0.9, text="hello")
    say(w.tb, "note: hello")
    assert len(w.tb.tool_calls("docs.create_doc")) == 1 and w.st.kv_get("notes_doc_id") == "DOC1"


def test_33_env_warnings_without_values(w):
    connect(w, "connect", "a@glow.example")
    w.mp.setenv("SHEETS_ID", "SHEET-VALUE-123")
    w.mp.setenv("NOTES_DOC_ID", "NOTES-VALUE-456")
    w.mp.setenv("RESEARCH_DOC_ID", "RESEARCH-VALUE-789")
    w.mp.setenv("GOOGLE_CALENDAR_ID", "other-cal@group")
    connect(w, "change", "b@other.example")
    n = w.st.kv_get("google_change_notice")
    codes = {x["code"] for x in json.loads(n)["warnings"]}
    assert {"env_sheets_id", "env_notes_doc_id", "env_research_doc_id", "env_calendar_id"} <= codes
    for v in ("SHEET-VALUE-123", "NOTES-VALUE-456", "RESEARCH-VALUE-789", "other-cal@group"):
        assert v not in n
    msgs = {x["code"]: x["message"] for x in json.loads(n)["warnings"]}
    assert msgs["env_sheets_id"] == ("Your settings file (.env) still names the old spreadsheet (SHEETS_ID). "
                                     "Remove that line and restart so a new sheet can be made.")
    assert msgs["env_calendar_id"].startswith("Your settings file (.env) names a calendar (GOOGLE_CALENDAR_ID)")


@pytest.mark.parametrize("val", ["primary", "", None])
def test_33_calendar_primary_no_warning(w, val):
    connect(w, "connect", "a@glow.example")
    if val is not None:
        w.mp.setenv("GOOGLE_CALENDAR_ID", val)
    connect(w, "change", "b@other.example")
    assert "env_calendar_id" not in {x["code"] for x in json.loads(w.st.kv_get("google_change_notice"))["warnings"]}


def test_34_row_refs_cleared_and_next_sync_appends(w):
    connect(w, "connect", "a@glow.example")
    cid, _ = seed_mailbox_state(w)
    connect(w, "change", "b@other.example")
    assert w.st.get_client(cid).sheets_row == "" and w.st.list_quotes()[0].sheets_row == ""
    assert all(d.sheets_row == "" for d in w.st.list_documents())
    assert "3 row refs cleared" in dec(w.st, "google_account_changed")[0].reason
    w.tb.fake_llm.script.update(booking_script())
    assert run(w.tb, booking_item(id="b9", thread_id="TB9")).act.outcome == "acted"
    assert [t for t, _ in w.tb.sheets_fake.rows] == ["clients"] and w.tb.sheets_fake.updates == []


def test_34_store_without_clear_sheets_refs_warns_and_completes(w):
    connect(w, "connect", "a@glow.example")
    seed_mailbox_state(w)
    real = w.tb.store

    class NoClear:
        def __getattr__(self, n):
            if n == "clear_sheets_refs":
                raise AttributeError(n)
            return getattr(real, n)
    w.tb.store = NoClear()
    try:
        connect(w, "change", "b@other.example")
    finally:
        w.tb.store = real
    codes = [x["code"] for x in json.loads(real.kv_get("google_change_notice"))["warnings"]]
    assert "sheets_refs_not_cleared" in codes and real.kv_get("google_account") == "b@other.example"
    assert real.kv_get("sheets_id") == ""


def test_35_open_threads_stopped_and_chasing_sends_nothing(w):
    connect(w, "connect", "a@glow.example")
    cid, ths = seed_mailbox_state(w)
    for t in w.st.list_threads():
        t.last_activity = NOW - timedelta(days=5)
        w.st.upsert_thread(t)
    suppress_owner_reports(w.st)
    connect(w, "change", "b@other.example")
    got = {t.gmail_thread_id: t.status for t in w.st.list_threads()}
    assert got == {"g-open": "stopped", "g-waiting_client": "stopped", "g-waiting_owner": "stopped",
                   "g-done": "done", "g-stopped": "stopped"}
    assert "3 threads stopped" in dec(w.st, "google_account_changed")[0].reason
    keys = run_due(w.tb, NOW)
    assert not [k for k in keys if k.startswith("followup")] and w.tb.mail.sent == []


def test_36_pending_approvals_become_stale_new_ones_do_not(w):
    connect(w, "connect", "a@glow.example")
    a1 = pending_booking_approval(w.tb)
    a2 = w.st.add_approval(Approval(kind="owner_task", action_proposed="t", reason="r", created_at=NOW))
    d = w.st.add_approval(Approval(kind="config_draft", action_proposed="d", reason="r", created_at=NOW))
    done = pending_booking_approval(w.tb)
    w.st.decide_approval(done, "rejected", NOW)
    connect(w, "change", "b@other.example")
    ids = json.loads(w.st.kv_get("google_stale_approvals"))
    assert set(ids) == {a1, a2} and d not in ids and done not in ids
    new = pending_booking_approval(w.tb)
    assert new not in json.loads(w.st.kv_get("google_stale_approvals"))
    items = {i["id"]: i for i in w.c.get("/api/app/approvals").json()["items"]}
    assert items[a1]["stale"] is True and items[a1]["stale_text"] == STALE
    assert items[new]["stale"] is False and items[new]["stale_text"] == ""


def stale_world(w):
    connect(w, "connect", "a@glow.example")
    aid = pending_booking_approval(w.tb)
    connect(w, "change", "b@other.example")
    w.tb.calls.clear()
    return aid


def test_37_core_refuses_stale_approve_and_edit(w):
    aid = stale_world(w)
    ap = w.st.get_approval(aid)
    for edit in (None, "my own text"):
        r = execute_approval(ap, w.tb, edit)
        assert r.outcome == "failed" and r.detail == STALE
    assert w.tb.calls == [] and w.tb.mail.sent == [] and w.tb.cal.events == {}
    assert w.st.get_approval(aid).decision == "pending"


def test_37_core_reject_stale_is_recorded_and_sends_nothing(w):
    aid = stale_world(w)
    reject_approval(w.st.get_approval(aid), w.tb)
    assert w.st.get_approval(aid).decision == "rejected" and w.tb.mail.sent == [] and w.tb.calls == []


def test_37_owner_message_path_stale(w):
    aid = stale_world(w)
    out = say(w.tb, f"{aid} 1")
    assert "previous Google account" in out and w.st.get_approval(aid).decision == "pending"
    out = say(w.tb, f"{aid} 2 hello there")
    assert "previous Google account" in out and w.st.get_approval(aid).decision == "pending"
    assert w.tb.mail.sent == [] and w.tb.tool_calls("calendar.create_event") == []
    say(w.tb, f"{aid} 3")
    assert w.st.get_approval(aid).decision == "rejected" and w.tb.mail.sent == []


def test_37_web_decide_route_stale(w):
    aid = stale_world(w)
    for choice, extra in (("approve", {}), ("edit", {"text": "hi"})):
        r = w.c.post(f"/api/app/approvals/{aid}/decide", json={"choice": choice, **extra})
        j = r.json()
        assert r.status_code == 409 and j["error"] == "stale_approval" and j["message"] == STALE, choice
    assert w.st.get_approval(aid).decision == "pending" and w.tb.calls == []
    r = w.c.post(f"/api/app/approvals/{aid}/decide", json={"choice": "reject"})
    assert r.status_code == 200 and w.st.get_approval(aid).decision == "rejected" and w.tb.mail.sent == []


def test_38_loop_guard_uses_new_address(w):
    class Req:
        def __init__(s, v):
            s.v = v

        def execute(s):
            return s.v

    def raw(sender, mid):
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = sender, "x@y.z", "hi " + mid
        m.set_content("hello")
        return {"raw": base64.urlsafe_b64encode(m.as_bytes()).decode().rstrip("="), "threadId": "T",
                "internalDate": "1700000000000",
                "labelIds": ["SENT"]}

    class Users:
        addr = "a@glow.example"
        mails = {"mA": raw("a@glow.example", "mA"), "mB": raw("b@other.example", "mB")}

        def getProfile(self, **k):
            return Req({"emailAddress": self.addr.upper()})

        def messages(self):
            return self

        def threads(self):
            return self

        def list(self, **k):
            return Req({"messages": [{"id": "mA"}, {"id": "mB"}]})

        def get(self, **k):
            if k.get("format") == "minimal":
                return Req({"messages": [{"id": "mA"}, {"id": "mB"}]})
            return Req(self.mails[k["id"]])

    class Svc:
        def __init__(s, u):
            s.u = u

        def users(self):
            return self.u
    u = Users()
    old = GmailClient(service=Svc(u))
    assert [m.id for m in old.list_unread()] == ["mB"]               # A's own mail skipped by the OLD client
    u.addr = "b@other.example"
    new = GmailClient(service=Svc(u))
    w.mp.setattr(factory, "make_gmail", lambda: new)
    w.tb.gmail.swap_inner(old)
    google_link.on_connected(w.tb, "connect")
    google_link.on_connected(w.tb, "change")
    assert w.st.kv_get("google_account") == "b@other.example"
    assert [m.id for m in w.tb.gmail.list_unread()] == ["mA"]        # now B's own mail is skipped, A's is not
    assert [m.from_me for m in w.tb.gmail.get_thread("T")] == [False, True]


def test_39_config_untouched_and_lookalike_warning(w):
    connect(w, "connect", "a@glow.example")
    cfg = w.tb.config
    cfg.trust.owner_email_domains = ["glow.example"]
    snap_cfg, snap_store = cfg.model_dump_json(), w.st.get_config()
    snap_store = snap_store.model_dump_json() if snap_store else None
    connect(w, "change", "b@other.example")
    after = w.st.get_config()
    assert cfg.model_dump_json() == snap_cfg and (after.model_dump_json() if after else None) == snap_store
    assert "lookalike_domains" in [x["code"] for x in json.loads(w.st.kv_get("google_change_notice"))["warnings"]]
    connect(w, "change", "c@glow.example")
    assert "lookalike_domains" not in [x["code"] for x in json.loads(w.st.kv_get("google_change_notice"))["warnings"]]
    cfg.trust.owner_email_domains = []
    connect(w, "change", "d@other.example")
    assert "lookalike_domains" not in [x["code"] for x in json.loads(w.st.kv_get("google_change_notice"))["warnings"]]


def test_40_one_service_fails_to_rebuild(w):
    w.ctl.fail = {"calendar"}
    connect(w, "connect", "a@glow.example")
    assert offline(w.tb.calendar) and not offline(w.tb.gmail) and not offline(w.tb.sheets) and not offline(w.tb.docs)
    with pytest.raises(ActionBlocked) as e:
        w.tb.calendar.is_free(NOW, NOW + timedelta(hours=1))
    assert e.value.reason == "not_connected"
    assert w.tb.mail.list_unread() == [] and w.tb.gmail.list_unread() == []
    assert w.st.kv_get("google_restart_needed") == "1"
    assert w.c.get("/api/app/integrations").json()["google"]["restart_needed"] is True
    w.ctl.fail = set()
    connect(w, "reconnect", "a@glow.example")
    assert not offline(w.tb.calendar) and w.st.kv_get("google_restart_needed") == ""
    assert w.c.get("/api/app/integrations").json()["google"]["restart_needed"] is False


def test_41_rebuild_mutates_the_same_guard_objects(w):
    tb = make_toolbox(docs=False)
    tb.sheets._i = NullSheets()
    ids = (id(tb.gmail), id(tb.calendar), id(tb.sheets))
    w.mp.setattr(factory, "make_docs", lambda: tb.docs_fake)
    w.mp.setattr(factory, "make_gmail", lambda: tb.mail)
    w.mp.setattr(factory, "make_calendar", lambda c, s: tb.cal)
    w.mp.setattr(factory, "make_sheets", lambda s: tb.sheets_fake)
    tb.mail.account_address = lambda: "A@X.Example"
    assert tb.docs is None and isinstance(tb.sheets._i, NullSheets)
    info = factory.rebuild_google(tb)
    assert info == {"connected": True, "account": "a@x.example", "failed": []}
    assert (id(tb.gmail), id(tb.calendar), id(tb.sheets)) == ids
    assert isinstance(tb.docs, GuardedDocs) and tb.sheets._i is tb.sheets_fake and tb.gmail._i is tb.mail


def test_41_guard_without_swap_inner_is_skipped(w):
    class Plain:
        pass
    tb = SimpleNamespace(store=w.st, config=w.tb.config, gmail=Plain(), calendar=Plain(), sheets=Plain(), docs=Plain())
    assert factory.rebuild_google(tb)["connected"] is True


def test_42_calendar_swap_inner_clears_created(w):
    g = w.tb.calendar
    ev = CalendarEvent(title="x", start=NOW, end=NOW + timedelta(hours=1))
    eid = g.create_event(ev)
    assert eid in g._created
    g.swap_inner(w.tb.cal)
    assert g._created == set()


# ===================================================================================== 43-52 switches
def test_43_switch_off_on_each_service(w):
    for s in SERVICES:
        r = post(w, f"/api/app/integrations/{s}/switch", {"on": False})
        assert r.status_code == 200 and r.json() == {"service": s, "on": False, "changed": True, "state": "turned_off"}
        assert w.st.kv_get(f"svc_off:{s}") == "1"
        rows = dec(w.st, "web_service_switch")
        assert rows[-1].result == f"{s}=off" and rows[-1].tool_called == "store.kv_set"
        n = len(rows)
        r = post(w, f"/api/app/integrations/{s}/switch", {"on": False})
        assert r.json()["changed"] is False and len(dec(w.st, "web_service_switch")) == n
        r = post(w, f"/api/app/integrations/{s}/switch", {"on": True})
        assert r.json() == {"service": s, "on": True, "changed": True, "state": "connected"}
        assert w.st.kv_get(f"svc_off:{s}") == "" and dec(w.st, "web_service_switch")[-1].result == f"{s}=on"
        r = post(w, f"/api/app/integrations/{s}/switch", {"on": True})
        assert r.json()["changed"] is False and len(dec(w.st, "web_service_switch")) == n + 1


def test_44_switch_validation(w):
    r = post(w, "/api/app/integrations/outlook/switch", {"on": True})
    assert r.status_code == 404 and r.json()["error"] == "not_found"
    for body in ({}, {"on": "true"}, {"on": 1}, {"on": None}):
        r = post(w, "/api/app/integrations/gmail/switch", body)
        assert r.status_code == 422 and r.json()["error"] == "invalid" and "on" in r.json()["fields"], body
    w.tok.unlink()
    r = post(w, "/api/app/integrations/gmail/switch", {"on": True})
    assert r.status_code == 409 and r.json()["error"] == "not_connected" and r.json()["message"] == "Connect Google first."
    r = post(w, "/api/app/integrations/gmail/switch", {"on": False})
    assert r.status_code == 200 and r.json()["changed"] is True


def tdt(h=0):
    return NOW + timedelta(hours=h)


def _g(tb):
    return {
        "gmail": [("list_unread", lambda g, t: g.list_unread(5)), ("get_thread", lambda g, t: g.get_thread("T1")),
                  ("send", lambda g, t: g.send("a@b.co", "s", "hi " + t.config.ai_disclosure)),
                  ("create_draft", lambda g, t: g.create_draft("a@b.co", "s", "hi " + t.config.ai_disclosure)),
                  ("add_label", lambda g, t: g.add_label("m1", "backoffice/booking")),
                  ("mark_read", lambda g, t: g.mark_read("m1"))],
        "calendar": [("is_free", lambda g, t: g.is_free(tdt(1), tdt(2))),
                     ("find_free_slots", lambda g, t: g.find_free_slots(tdt(), 30)),
                     ("create_event", lambda g, t: g.create_event(CalendarEvent(title="x", start=tdt(1), end=tdt(2)))),
                     ("move_event", lambda g, t: g.move_event("evX", tdt(3), tdt(4))),
                     ("cancel_event", lambda g, t: g.cancel_event("evX"))],
        "sheets": [("append_row", lambda g, t: g.append_row("clients", ["a"])),
                   ("update_cell", lambda g, t: g.update_cell("clients", "r1", "A", "x"))],
        "docs": [("create_doc", lambda g, t: g.create_doc("t")), ("append", lambda g, t: g.append("d", "h", "t")),
                 ("read_recent", lambda g, t: g.read_recent("d"))]}


ALL_CALLS = _g(None)
MATRIX = [(s, n, f) for s, items in ALL_CALLS.items() for n, f in items]


class Spy:
    def __init__(self, inner):
        self._inner, self.log = inner, []

    def __getattr__(self, n):
        f = getattr(self._inner, n)

        def call(*a, **k):
            self.log.append(n)
            return f(*a, **k)
        return call


def spied(svc):
    tb = make_toolbox()
    inner = {"gmail": tb.mail, "calendar": tb.cal, "sheets": tb.sheets_fake, "docs": tb.docs_fake}[svc]
    spy = Spy(inner)
    ctor = {"gmail": lambda: GuardedMail(spy, tb.store, tb.config, tb.clock), "calendar": lambda: GuardedCalendar(spy, tb.store),
            "sheets": lambda: GuardedSheets(spy, tb.store), "docs": lambda: GuardedDocs(spy, tb.store)}[svc]
    return tb, ctor(), spy


@pytest.mark.parametrize("svc,name,fn", MATRIX, ids=[f"{s}.{n}" for s, n, _ in MATRIX])
def test_45_50_switch_enforced_in_the_wrapper(svc, name, fn):
    tb, g, spy = spied(svc)
    tb.mail.inbox = [mail_message()]
    switch(tb, svc, False)
    with pytest.raises(ActionBlocked) as e:
        fn(g, tb)
    assert e.value.reason == f"service_off:{svc}" and spy.log == []
    switch(tb, svc, True)
    if name == "get_thread":
        tb.mail.threads["T1"] = [mail_message()]
    fn(g, tb)
    assert spy.log == [name]


@pytest.mark.parametrize("val,off", [(None, False), ("", False), ("0", False), ("true", False), ("1", True)])
def test_46_only_exactly_one_means_off(val, off):
    tb, g, spy = spied("sheets")
    if val is not None:
        tb.store.kv_set("svc_off:sheets", val)
    if off:
        with pytest.raises(ActionBlocked):
            g.append_row("t", ["a"])
    else:
        g.append_row("t", ["a"])
        assert spy.log == ["append_row"]


def test_46_store_without_kv_get_counts_as_on():
    class S:
        def is_paused(self):
            return False
    spy = Spy(make_toolbox().sheets_fake)
    GuardedSheets(spy, S()).append_row("t", ["a"])
    assert spy.log == ["append_row"]


def test_47_order_pause_then_switch_then_rate_limit_and_no_send_accounting():
    tb, g, spy = spied("gmail")
    body = "hi " + tb.config.ai_disclosure
    switch(tb, "gmail", False)
    tb.store.set_paused(True)
    with pytest.raises(ActionBlocked) as e:
        g.send("a@b.co", "s", body)
    assert e.value.reason == "paused"
    tb.store.set_paused(False)
    sent_before = tb.store.emails_sent_since(NOW - timedelta(hours=1))
    with pytest.raises(ActionBlocked) as e:
        g.send("a@b.co", "s", "no disclosure here")           # would fail check_send, but the switch comes first
    assert e.value.reason == "service_off:gmail"
    with pytest.raises(ActionBlocked) as e:
        g.create_draft("a@b.co", "s", "no disclosure here")
    assert e.value.reason == "service_off:gmail"
    assert spy.log == [] and tb.store.emails_sent_since(NOW - timedelta(hours=1)) == sent_before
    switch(tb, "gmail", True)
    with pytest.raises(ActionBlocked) as e:
        g.send("a@b.co", "s", "no disclosure here")
    assert e.value.reason == "no_disclosure"                    # switch passed, then the send gate


def test_47_sheets_docs_calendar_paused_beats_switch():
    for svc, name in (("sheets", "append_row"), ("docs", "append"), ("calendar", "create_event")):
        tb, g, spy = spied(svc)
        switch(tb, svc, False)
        tb.store.set_paused(True)
        fn = dict((n, f) for n, f in ALL_CALLS[svc])[name]
        with pytest.raises(ActionBlocked) as e:
            fn(g, tb)
        assert e.value.reason == "paused" and spy.log == []
        tb.store.set_paused(False)
        with pytest.raises(ActionBlocked) as e:
            fn(g, tb)
        assert e.value.reason == f"service_off:{svc}"


def test_48_calendar_rollback_exemption():
    tb, g, spy = spied("calendar")
    eid = g.create_event(CalendarEvent(title="x", start=tdt(1), end=tdt(2)))
    switch(tb, "calendar", False)
    g.cancel_event(eid)                                          # our own just-created event: allowed
    assert spy.log == ["create_event", "cancel_event"]
    with pytest.raises(ActionBlocked) as e:
        g.cancel_event("someone-elses-event")
    assert e.value.reason == "service_off:calendar"
    with pytest.raises(ActionBlocked):
        g.cancel_event(eid)                                      # already rolled back, no longer ours


def test_49_pause_and_switch_are_independent(w):
    post(w, "/api/app/integrations/gmail/switch", {"on": False})
    assert w.st.is_paused() is False
    w.st.set_paused(True)
    assert w.st.kv_get("svc_off:gmail") == "1"
    w.st.set_paused(False)
    post(w, "/api/app/integrations/gmail/switch", {"on": True})
    w.st.set_paused(True)
    assert w.st.kv_get("svc_off:gmail") == "" and w.st.is_paused() is True
    post(w, "/api/app/integrations/docs/switch", {"on": False})
    assert w.st.is_paused() is True


def test_flag_survives_disconnect_and_reconnect(w):
    post(w, "/api/app/integrations/docs/switch", {"on": False})
    post(w, "/api/google/disconnect", {"confirm": True})
    assert w.st.kv_get("svc_off:docs") == "1"
    post(w, "/auth/google/connect", {"reconnect": True})
    settle()
    assert w.st.kv_get("svc_off:docs") == "1"
    with pytest.raises(ActionBlocked) as e:
        w.tb.docs.append("d", "h", "t")
    assert e.value.reason == "service_off:docs"


# ======================================================================================== 51-52 states
def test_51_states_enabled_and_conn_shape(w):
    post(w, "/api/app/integrations/sheets/switch", {"on": False})
    g = w.c.get("/api/app/integrations").json()["google"]
    sm = w.c.get("/api/app/summary").json()
    assert g["enabled"] == {"gmail": True, "calendar": True, "sheets": False, "docs": True}
    assert g["sheets"]["state"] == "turned_off" and g["gmail"]["state"] == "connected"
    assert sm["connections"]["sheets"]["state"] == "turned_off" and "docs" in sm["connections"]
    for conn in [g[s] for s in SERVICES] + [sm["connections"][s] for s in SERVICES]:
        assert set(conn) == {"state", "last_ok_at", "last_error_at"}
    assert {"token_present", "can_connect_here", "connected", "connecting", "account", "enabled", "restart_needed",
            "last_change"} <= set(g)
    assert g["connected"] is True and g["connecting"] is False and g["restart_needed"] is False and g["last_change"] is None
    w.tok.unlink()                                               # disconnected beats the flag
    g = w.c.get("/api/app/integrations").json()["google"]
    assert g["sheets"]["state"] == "disconnected" and g["enabled"]["sheets"] is False


def test_51_connecting_flag_while_consent_runs(w):
    w.ctl.gate = threading.Event()
    post(w, "/auth/google/connect", {"reconnect": True})
    assert w.ctl.started.wait(5)
    assert w.c.get("/api/app/integrations").json()["google"]["connecting"] is True
    w.ctl.gate.set()
    settle()


def test_52_google_states_single_argument():
    out = views.google_states([])
    assert set(out) == {"token_present", "gmail", "calendar", "sheets", "docs"}
    out = views.google_states([], frozenset({"gmail"}))
    assert out["gmail"]["state"] in ("turned_off", "disconnected")


def test_dismiss_clears_notice(w):
    connect(w, "connect", "a@glow.example")
    connect(w, "change", "b@other.example")
    assert w.c.get("/api/app/integrations").json()["google"]["last_change"]
    n = len(w.st.audit_rows())
    r = post(w, "/api/google/notice/dismiss", {})
    assert r.status_code == 200 and r.json() == {"state": "dismissed"}
    assert w.c.get("/api/app/integrations").json()["google"]["last_change"] is None
    assert len(w.st.audit_rows()) == n


# ================================================================================== 53-62 scheduler / core
def test_53_gmail_off_poll_skips_quietly_one_row(w):
    tb = w.tb
    tb.mail.inbox = [mail_message()]
    switch(tb, "gmail", False)
    for _ in range(3):
        assert poll_once(tb) == 0
    assert len(dec(w.st, "poll_skipped")) == 1 and w.st.kv_get("poll_skip") == "service_off:gmail"
    assert tb.mail.sent == [] and tb.calls == []
    assert "Traceback" not in w.caplog.text and not [r for r in w.caplog.records if r.exc_info]
    switch(tb, "gmail", True)
    tb.fake_llm.script.update(booking_script())
    assert poll_once(tb) == 1
    assert w.st.kv_get("poll_skip") == "" and len(tb.mail.sent) == 1
    switch(tb, "gmail", False)
    poll_once(tb)
    assert len(dec(w.st, "poll_skipped")) == 2                   # a new state change, a new row


def test_54_gmail_off_jobs_held_then_run(w):
    tb = w.tb
    tb.clock.set_now(NOW.replace(hour=19))
    now = tb.clock.now()
    cid = seed_client(w.st)
    b = seed_booking(w.st, cid, start=now + timedelta(hours=12))
    t = seed_thread(w.st, "g-ch", cid, last_activity=now - timedelta(days=4))
    w.st.set_state("last_weekly_report_at", now.isoformat())
    switch(tb, "gmail", False)
    keys = run_due(tb, now)
    assert not [k for k in keys if k.startswith(("reminder", "followup"))] and tb.mail.sent == []
    assert [k for k in keys if k.startswith("daily")] and tb.owner_fake.alerts       # daily summary still runs
    run_due(tb, now)
    run_due(tb, now)
    assert len(dec(w.st, "jobs_held")) == 1
    assert not w.st.bookings_between(now - timedelta(days=1), now + timedelta(days=2))[0].reminder_sent
    assert w.st.get_thread("g-ch").follow_ups_sent == 0 and not [r for r in w.st.audit_rows() if "blocked" in r.decision]
    switch(tb, "gmail", True)
    keys = run_due(tb, now)
    assert f"reminder:{b.id}" in keys and len(tb.mail.sent) >= 1


def test_55_send_blocked_by_race_is_held_not_dropped(w):
    tb = w.tb
    cid = seed_client(w.st)
    t = seed_thread(w.st, "g-race", cid, last_activity=NOW - timedelta(days=4))
    switch(tb, "gmail", False)
    n = len(tb.owner_fake.alerts)
    r = send_followup(tb, t)
    assert r.outcome == "paused" and tb.mail.sent == [] and len(tb.owner_fake.alerts) == n
    assert any(x.decision == "job_held" for x in w.st.audit_rows()) and not any(
        x.decision.startswith("job_") and x.decision.endswith("_blocked") for x in w.st.audit_rows())
    assert w.st.get_thread("g-race").follow_ups_sent == 0 and w.st.get_thread("g-race").status != "stopped"
    switch(tb, "gmail", True)
    assert send_followup(tb, w.st.get_thread("g-race")).outcome == "acted"


def cal_off_tb(script=None):
    tb = make_toolbox(script or booking_script())
    switch(tb, "calendar", False)
    return tb


def test_56_calendar_off_booking_asks_owner_then_approve_flow():
    tb = cal_off_tb()
    r = run(tb, booking_item())
    assert r.act.outcome == "asked_owner" and tb.mail.sent == [] and r.act.approval_id
    assert tb.calls and not [c for c in tb.calls if c[0].startswith(("calendar.", "gmail.send"))]
    assert "backoffice/needs-owner" in [c[1]["label"] for c in tb.tool_calls("gmail.add_label")]
    ap = tb.store.get_approval(r.act.approval_id)
    assert "Google Calendar is switched off in Integrations." in ap.reason
    assert any("Calendar" in a for a in tb.owner_fake.alerts)
    assert_plain(tb)
    out = say(tb, f"{ap.id} 1")                                   # still off
    assert "Switch it on, then approve again" in out and tb.store.get_approval(ap.id).decision == "pending"
    assert tb.mail.sent == [] and not tb.tool_calls("calendar.create_event")
    assert_plain(tb)
    switch(tb, "calendar", True)
    say(tb, f"{ap.id} 1")  # exec-p3: the card had nothing executable (args=None), so the first tap issues a FRESH card
    assert tb.store.get_approval(ap.id).decision == "superseded"
    assert not tb.tool_calls("calendar.create_event") and tb.mail.sent == []
    fresh = [a for a in tb.store.list_approvals("pending") if a.supersedes == ap.id]
    assert len(fresh) == 1
    say(tb, f"{fresh[0].id} 1")
    assert tb.store.get_approval(fresh[0].id).decision == "approved"
    assert len(tb.tool_calls("calendar.create_event")) == 1 and len(tb.mail.sent) == 1
    assert tb.config.ai_disclosure in tb.mail.sent[0]["body"]


def booked_tb():
    tb = make_toolbox(booking_script(start=datetime(2026, 12, 1, 14, 0, tzinfo=TZ)))
    assert run(tb, booking_item(id="b1", thread_id="TB1")).act.outcome == "acted"
    tb.mail.sent.clear()
    tb.owner_fake.alerts.clear()
    tb.calls.clear()
    return tb


@pytest.mark.parametrize("typ,ext", [("cancel", {}), ("reschedule", {"requested_start": datetime(2026, 12, 3, 11, 0, tzinfo=TZ)})])
def test_57_calendar_off_reschedule_cancel_held_for_owner(typ, ext):
    tb = booked_tb()
    tb.fake_llm.script[Classification] = Classification(type=typ, confidence=0.9)
    tb.fake_llm.script[Extraction] = Extraction(client_name="Ada", **ext)
    switch(tb, "calendar", False)
    tb.calendar._created.clear()  # as after a restart; the in-process exemption is covered by test_defect_*
    r = run(tb, booking_item(id="r1", thread_id="TR1", body="change my appointment"))
    assert r.act.outcome == "asked_owner" and tb.mail.sent == []
    assert not [c for c in tb.calls if c[0] in ("calendar.move_event", "calendar.cancel_event", "calendar.create_event")]
    assert tb.owner_fake.alerts and all("service_off" not in a for a in tb.owner_fake.alerts)
    assert any("Calendar" in a for a in tb.owner_fake.alerts)
    assert_plain(tb)


def test_defect_57_cancel_exemption_outlives_the_rollback():
    """Criterion 57 vs plan 2.2: a customer cancel email must be held for the owner while Calendar is off, but
    pause_guard.GuardedCalendar.cancel_event lets ANY event created since start-up through (self._created is never
    pruned after the booking is confirmed), so the event is cancelled and the customer is told."""
    tb = booked_tb()
    tb.fake_llm.script[Classification] = Classification(type="cancel", confidence=0.9)
    tb.fake_llm.script[Extraction] = Extraction(client_name="Ada")
    switch(tb, "calendar", False)
    r = run(tb, booking_item(id="r1", thread_id="TR1", body="please cancel my appointment"))
    assert r.act.outcome == "asked_owner" and not tb.tool_calls("calendar.cancel_event"), \
        "src/backoffice/tools/pause_guard.py:cancel_event: _created exemption bypasses the Calendar switch"


def test_58_sheets_off_quote_still_replies_and_saves_without_alert():
    tb = make_toolbox({Classification: Classification(type="quote", confidence=0.9),
                       Extraction: Extraction(client_name="Ada", items=[LineItem(name="Haircut", quantity=2)])})
    switch(tb, "sheets", False)
    r = run(tb, booking_item(body="quote for two haircuts please"))
    assert r.act.outcome == "acted" and len(tb.mail.sent) == 1
    q = tb.store.list_quotes()
    assert len(q) == 1 and q[0].sheets_row == "" and tb.sheets_fake.rows == []
    assert tb.owner_fake.alerts == [] or all("spreadsheet" not in a.lower() and "sheet" not in a.lower()
                                             for a in tb.owner_fake.alerts), tb.owner_fake.alerts
    assert any(x.decision == "tool_blocked" for x in tb.store.audit_rows())
    assert_plain(tb)


def test_58_sheets_off_booking_client_row_not_synced_no_alert():
    tb = make_toolbox(booking_script())
    switch(tb, "sheets", False)
    assert run(tb, booking_item()).act.outcome == "acted"
    assert tb.sheets_fake.rows == [] and all("sheet" not in a.lower() for a in tb.owner_fake.alerts)


def test_59_docs_off_note_message_is_plain():
    tb = make_toolbox({OwnerIntent: OwnerIntent(kind="add_note", confidence=0.9, text="remember this")})
    switch(tb, "docs", False)
    out = say(tb, "note: remember this")
    assert "Your note was not saved" in out and "Google Docs is switched off in Integrations." in out
    assert tb.docs_fake.docs == {} and tb.tool_calls("docs.append") == [] and tb.tool_calls("docs.create_doc") == []
    assert_plain(tb)
    switch(tb, "docs", True)
    assert "Saved" in say(tb, "note: remember this")


def test_60_gmail_switched_off_mid_booking_rolls_back_and_retries(w):
    tb = w.tb
    tb.fake_llm.script.update(booking_script())
    tb.mail.inbox = [mail_message()]
    tb.cal.on_create = lambda: switch(tb, "gmail", False)         # calendar event made, then the send is blocked
    assert poll_once(tb) == 1
    assert tb.cal.events == {} and tb.mail.sent == [] and "m1" not in tb.mail.read
    assert [r.decision for r in w.st.audit_rows("m1") if r.decision.startswith("outcome:")][-1] == "outcome:paused"
    assert [c[0] for c in tb.calls if c[0].startswith("calendar.")] == ["calendar.create_event", "calendar.cancel_event"]
    assert_plain(tb)
    tb.cal.on_create = None
    assert poll_once(tb) == 0 and tb.mail.sent == []              # still off: nothing happens, quietly
    switch(tb, "gmail", True)
    assert poll_once(tb) == 1                                     # the same mail is retried
    assert len(tb.mail.sent) == 1 and len(tb.cal.events) == 1
    assert [r.decision for r in w.st.audit_rows("m1") if r.decision.startswith("outcome:")][-1] == "outcome:acted"


def test_62_disconnected_is_quiet_everywhere(w):
    post(w, "/api/google/disconnect", {"confirm": True})
    w.caplog.clear()
    tb = w.tb
    aid = pending_booking_approval(tb)
    cid = seed_client(w.st)
    seed_booking(w.st, cid, start=NOW + timedelta(hours=12))
    for _ in range(3):
        assert poll_once(tb) == 0
        run_due(tb, NOW)
    out = say(tb, f"{aid} 1")
    assert "not_connected" not in out and w.st.get_approval(aid).decision == "pending"
    assert len(dec(w.st, "poll_skipped")) == 1 and len(dec(w.st, "jobs_held")) <= 1
    bad = [r for r in w.caplog.records if r.exc_info or r.levelno >= logging.ERROR]
    assert bad == [], [r.getMessage() for r in bad]
    assert "Traceback" not in w.caplog.text
    assert_plain(tb)


def test_blocked_text_copy_and_helpers():
    assert B.blocked_text("service_off:gmail") == "Gmail is switched off in Integrations."
    assert B.blocked_text("service_off:calendar") == "Google Calendar is switched off in Integrations."
    assert B.blocked_text("service_off:sheets") == "Google Sheets is switched off in Integrations."
    assert B.blocked_text("service_off:docs") == "Google Docs is switched off in Integrations."
    assert B.blocked_text("not_connected") == "Google is not connected. Connect it in Integrations."
    assert B.blocked_text("paused") == "I am paused (send resume)."
    assert B.blocked_text("rate_limited") == "the hourly email limit was reached"
    assert B.blocked_text("no_disclosure") == "the email was missing the AI notice"
    assert B.blocked_text("whatever") == "blocked"
    assert B.is_hold("service_off:docs") and B.is_hold("not_connected") and not B.is_hold("paused")
    assert [B.service_of(r) for r in ("service_off:sheets", "not_connected", "paused")] == ["sheets", "google", "google"]
    assert STALE == ("This email came to your previous Google account, so nothing was sent. "
                     "Reject it, or write to the customer yourself.")


# ============================================================================== 63-66 front end and copy
def flat(s):
    return htmllib.unescape(s).replace("\u2019", "'")


def test_63_integrations_controls_and_text_content():
    page = flat(INTEG)
    for needle in ("Change email account", "Disconnect Google", "Reconnect Google", "Change the email account?",
                   "Disconnect Google?", "Change account", "Keep current account", "Disconnect", "Keep connected",
                   "Switch off", "Keep on", "Got it", "Switch on"):
        assert needle in page, needle
    for key in ("data-chg-open", "data-chg-confirm", "data-dis-open", "data-dis-confirm", "data-reconnect",
                'id="chg-panel"', 'id="dis-panel"', 'id="sw-panel"'):
        assert key in INTEG, key
    assert not re.search(r"\.innerHTML\s*=|insertAdjacentHTML|document\.write", JS)
    assert "innerHTML" not in JS
    for svc in SERVICES:
        assert f'"{svc}"' in JS
    assert 'setAttribute("role", "switch")' in JS and 'setAttribute("aria-checked"' in JS and 'sw.setAttribute("data-switch"' in JS
    # the address and the notice are written with textContent helpers only
    assert 'setText("[data-g-line]", googleLine(g))' in JS and "Connected as " in JS


def test_64_turned_off_badge_and_lost_access_banner():
    assert re.search(r'turned_off:\s*\["badge-neutral",\s*"circle",\s*"Switched off"\]', JS)
    gline = [l for l in JS.splitlines() if "if (gb)" in l][0]
    assert "disconnected" in gline and "needs_attention" in gline and "turned_off" not in gline
    oline = [l for l in JS.splitlines() if "if (ob)" in l][0]
    assert "turned_off" in oline and "disconnected" not in oline
    sline = [l for l in JS.splitlines() if "if (sb)" in l][0]
    assert "turned_off" not in sline                      # a switched-off Sheets does not raise the lost-access banner


def test_64_every_res_data_key_exists_in_real_responses(w):
    reads = set(re.findall(r"res\.data\.(\w+)", JS))
    sources = [post(w, "/api/google/disconnect", {"confirm": True}).json(),
               post(w, "/api/google/disconnect", {"confirm": True}).json(),                  # 409 body
               post(w, "/api/app/integrations/gmail/switch", {"on": False}).json(),
               post(w, "/api/app/integrations/gmail/switch", {"on": "x"}).json(),
               w.c.get("/auth/google/status").json()]
    allowed = set().union(*[set(s) for s in sources])
    for url in ("/api/app/activity", "/api/app/approvals", "/api/app/integrations", "/api/app/summary"):
        allowed |= set(w.c.get(url).json())
    allowed |= set(post(w, "/api/app/pause", {}).json()) | set(post(w, "/api/app/resume", {}).json())
    ac = post(w, "/api/app/approvals/99999/decide", {"choice": "approve"}).json()
    allowed |= set(ac) | {"ok", "message", "owner_notice", "rows", "items", "counts"}
    missing = {k for k in reads if k in {"revoked", "on", "changed", "service", "state", "message", "error"}} - allowed
    assert not missing, missing


def test_65_copy_table_verbatim():
    page = flat(INTEG) + flat(JS) + flat(DASH)
    must = [
        "Connected as ", "Connected. The address will show after the next Google sign-in.",
        "Not connected. Connect Google so the agent can read your email, book your calendar and save your records.",
        "This is the email account the agent reads and sends from. Customers see it as the sender.",
        "Change email account", "Change the email account?",
        "You will pick the Google account on Google's own screen. The agent will then read and send email from it. "
        "Your old emails stay where they are and are not deleted. Waiting approvals for old emails cannot be sent from "
        "the new account. Bookings already made stay on the old calendar. A new records sheet and notes document are "
        "made for the new account.",
        "Change account", "Keep current account", "Finish choosing the account on Google's screen.",
        "Google sign-in did not finish. The agent is not connected. Press Connect Google to try again.",
        "Disconnect Google", "Disconnect Google?",
        "The agent stops reading email, booking and saving records until you connect again. Your Google data is not "
        "deleted. The agent's access is also removed on Google's side.",
        "Reconnect Google", "Use this if Google says access ran out or was removed.",
        "Reads customer email and sends replies, each marked as sent by an AI assistant.",
        "Switched off. New emails are not read and no replies are sent. Emails that arrive meanwhile are handled when you switch it back on.",
        "Checks free times and adds bookings.",
        "Switched off. The agent cannot check free times, so booking requests are sent to you to decide.",
        "Saves quotes and invoice details to your sheet.",
        "Switched off. Quotes and invoice details are not saved to your sheet. They stay in the agent's own records.",
        "Saves your notes and research to Google Docs.", "Switched off. Notes and research are not saved to Google Docs.",
        "Google Calendar", "Google Sheets", "Google Docs", "Keep on", "Switch off",
        "Gmail is switched off", "New customer emails are not being read.", "Switch on",
        " switched on.", " switched off.", "Connect Google first.", "Finish the Google sign-in first.",
        "Do this on the computer that runs the agent.",
        "Google is connected, but the agent needs a restart to finish. Close it and start it again.",
        "Email account changed from ", "Got it"]
    for m in must:
        assert m in page, m
    assert 'Gmail lost access' in page
    assert 'Switched off' in JS
    assert re.search(r"<h2[^>]*>Google</h2>", INTEG) and "Google services" not in INTEG


def test_65_dashboard_banner_copy():
    page = flat(DASH)
    assert "Gmail is switched off" in page and "New customer emails are not being read." in page and "Switch on" in page
    assert "data-gmail-on" in DASH or "gmail-off" in DASH


def test_66_profile_helper_text_and_field_name():
    # The business email is no longer an input: it comes from the linked Google account (plan settings-edit, Decision 2).
    assert 'name="email"' not in PROFILE and "f-email" not in PROFILE and "Business email" not in PROFILE
    assert "Customers see your Google account address on emails." in flat(PROFILE)
    js = (ROOT / "src" / "backoffice" / "monitor" / "web" / "onboarding" / "onboarding.js").read_text(encoding="utf-8")
    assert not re.search(r"""email\s*:\s*[^,}\n]*\.value""", js)  # the page never reads or posts an email value


def test_audit_decisions_for_refusals(w):
    post(w, "/api/google/disconnect", {})
    post(w, "/api/google/change-account", {})
    names = {r.decision for r in w.st.audit_rows()}
    assert {"google_disconnect_rejected", "google_change_rejected"} <= names
    assert all(SECRET not in r.model_dump_json() for r in w.st.audit_rows())


# ------------------------------------------------------------- R2-N1: client build fails with a valid token
@pytest.mark.parametrize("which", ["make_gmail", "make_calendar"])
def test_r2n1_build_failure_sets_restart_needed_and_goes_offline(w, which):
    def boom(*a, **k):
        raise RuntimeError(f"build failed {SECRET}")
    w.mp.setattr(factory, which, boom)
    assert w.st.kv_get("google_restart_needed") in (None, "")
    client = factory._make_or_offline(
        (factory.make_gmail if which == "make_gmail" else (lambda: factory.make_calendar(None, w.st))), w.st)
    assert isinstance(client, OfflineClient)
    with pytest.raises(ActionBlocked) as e:
        client.account_address()
    assert e.value.reason == "not_connected"
    assert w.st.kv_get("google_restart_needed") == "1"
    assert SECRET not in w.caplog.text


def test_r2n1_build_tools_flags_restart_and_view_reports_it(w):
    def boom(*a, **k):
        raise RuntimeError("build failed")
    w.mp.setattr(factory, "make_gmail", boom)
    mail, cal, _sheets = factory.build_tools(w.tb.cfg if hasattr(w.tb, "cfg") else load_cfg(), w.st, FakeClock())
    assert isinstance(mail, GuardedMail)
    assert w.st.kv_get("google_restart_needed") == "1"
    out = views.build_integrations(w.tb, {}, True)
    assert out["google"]["restart_needed"] is True


def test_r2n1_view_restart_false_by_default(w):
    assert views.build_integrations(w.tb, {}, True)["google"]["restart_needed"] is False


def test_r2n1_kv_set_failure_does_not_raise_or_log_text(w):
    def bad_set(k, v):
        raise RuntimeError(f"kv exploded {SECRET}")
    w.mp.setattr(w.st, "kv_set", bad_set)

    def boom(*a, **k):
        raise RuntimeError(f"build failed {SECRET}")
    w.caplog.clear()
    client = factory._make_or_offline(boom, w.st)
    assert isinstance(client, OfflineClient)
    assert SECRET not in w.caplog.text and "kv exploded" not in w.caplog.text and "build failed" not in w.caplog.text
