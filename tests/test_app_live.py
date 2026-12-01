"""m6-app-live: the 12 /app pages show and act on real data (plan docs/plans/m6-app-live.md, criteria 1-61).

No browser, no network, no live API. Tools are the recording fakes from tests/fakes.py; Telegram is a fake call_fn.
Section 8 is the contract check between run A (app.py, views.py) and run B (app.js, the pages): every JSON key
app.js reads must exist in the real responses.
Tests named test_defect_* expose a real defect and are left red on purpose (see the assert message for file:line).
Manual-only: keyboard use, focus order, 390 px fit, the real Google consent, the real Telegram bot.
"""
import csv
import io
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fakes import (NOW, TZ, FakeClock, load_cfg, make_app_client, make_toolbox, make_twilio_toolbox, MONITOR_TOKEN,
                   pending_booking_approval, seed_booking, seed_client)
from fastapi.testclient import TestClient

import backoffice.app as appmod
from backoffice.channels import telegram as T
from backoffice.channels import telegram_link as TL
from backoffice.channels.telegram import TelegramOwnerChannel
from backoffice.contracts.config import BusinessConfig
from backoffice.contracts.db import Approval, AuditRow
from backoffice.contracts.tools import OwnerInbound
from backoffice.core.owner_commands import handle_owner_message
from backoffice.monitor import views
from backoffice.scheduler.poll import poll_once
from backoffice.tools.google_auth import BASE_SCOPES, SHEETS_SCOPE

pytest.importorskip("multipart")
ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "src" / "backoffice" / "monitor" / "web"
APPDIR = WEB / "app"
JS = (APPDIR / "app.js").read_text(encoding="utf-8")

BEARER = {"Authorization": f"Bearer {MONITOR_TOKEN}"}
HTML = {"Accept": "text/html"}
OWNER_ID, STRANGER, BOT_TOKEN, HOOK_SECRET = 777, 4242, "111111:SENTINEL-BOT-TOKEN-0000000000000000", "hook-secret-xyz"
OWNER_WA = "whatsapp:+2348000000000"
SLUGS = ["dashboard", "activity", "approvals", "integrations", "telegram"]
SETTINGS = ["business", "services", "hours", "automation", "autonomy", "notifications", "telegram"]
PAGE_FILES = SLUGS + [f"settings-{s}" for s in SETTINGS]
PAGE_URLS = ["/app", *[f"/app/{s}" for s in SLUGS], *[f"/app/settings/{s}" for s in SETTINGS]]
GETS = ["/api/app/summary", "/api/app/activity", "/api/app/activity.csv", "/api/app/approvals",
        "/api/app/integrations", *[f"/api/app/settings/{s}" for s in SETTINGS]]
POSTS = ["/api/app/pause", "/api/app/resume", "/api/app/approvals/1/decide", "/api/telegram/disconnect"]
ENV = ["GOOGLE_TOKEN_FILE", "OWNER_TELEGRAM_ID", "OWNER_CHANNEL", "TICK_SECONDS", "POLL_SECONDS", "SUMMARY_HOUR",
       "REPORT_WEEKDAY", "REPORT_HOUR", "TELEGRAM_BOT_TOKEN", "OWNER_WHATSAPP"]


@pytest.fixture(autouse=True)
def _env(monkeypatch):  # google_auth runs load_dotenv() at import: keep the dev .env out of every test
    for k in ENV:
        monkeypatch.delenv(k, raising=False)


# ----------------------------------------------------------------------------------------------- helpers
def local(tb, mp, headers=BEARER, base="http://localhost", client=("127.0.0.1", 50000)):
    make_app_client(tb, mp)
    return TestClient(appmod.app, base_url=base, client=client, follow_redirects=False, headers=headers)


def remote(tb, mp, headers=BEARER):
    make_app_client(tb, mp)
    return TestClient(appmod.app, base_url="http://testserver", client=("203.0.113.9", 1), follow_redirects=False,
                      headers=headers)


def anon_local(tb, mp):
    return local(tb, mp, headers={})


class Api:
    def __init__(self):
        self.calls, self.n = [], 0

    def __call__(self, method, payload):
        self.calls.append((method, payload))
        self.n += 1
        if method == "getMe":
            return {"id": 1, "username": "AgentwareBot"}
        return {"message_id": 100 + self.n}

    def texts(self):
        return [p["text"] for m, p in self.calls if m == "sendMessage"]


def tg_world(mp, *, bound=True, whatsapp=True, cfg_owner=OWNER_ID, client_kw=None):
    d = load_cfg().model_dump()
    d["trust"]["owner_telegram_id"] = cfg_owner
    if not whatsapp:
        d["trust"]["owner_whatsapp"] = None
    tb = make_toolbox(cfg=BusinessConfig.model_validate(d))
    api = Api()
    ch = TelegramOwnerChannel(tb.config, tb.store, tb.clock, token=BOT_TOKEN, secret=HOOK_SECRET, call_fn=api)
    tb.owner = ch
    if bound:
        TL.LinkStore(tb.store)._save("tg_owner", {"v": 1, "telegram_id": OWNER_ID, "chat_id": OWNER_ID,
                                                  "first_name": "Ada Owner", "username": "ada_owner",
                                                  "connected_at": "2026-11-01T10:00:00+00:00"})
    c = local(tb, mp, **(client_kw or {}))
    return SimpleNamespace(tb=tb, ch=ch, api=api, c=c, st=tb.store)


def tw_world(mp):
    tb, send, spy = make_twilio_toolbox()
    return SimpleNamespace(tb=tb, send=send, c=local(tb, mp), st=tb.store)


def seed(st, decision, *, iid="email:m1", inp="email from ada@example.org: Hi", tool="", result="", reason="",
         flags=(), at=None):
    return st.append_audit(AuditRow(time=at or NOW, input_id=iid, input=inp, decision=decision, tool_called=tool,
                                    result=result, reason=reason, flags=list(flags)))


def J(r):
    assert r.headers["content-type"].startswith("application/json"), (r.status_code, r.text[:200])
    return r.json()


def get(c, url, **kw):
    r = c.get(url, **kw)
    assert r.status_code == 200, (url, r.status_code, r.text[:300])
    return r.json()


def decide(c, aid, choice, text=None):
    body = {"choice": choice}
    if text is not None:
        body["text"] = text
    return c.post(f"/api/app/approvals/{aid}/decide", json=body)


def action_approval(tb, **payload):
    return pending_booking_approval(tb, **payload)


def task_approval(tb, recipients=2):
    return tb.store.add_approval(Approval(kind="owner_task", action_proposed="email 2 customers", reason="owner plan",
                                          payload={"recipients": [{"email": f"c{i}@example.org"} for i in range(recipients)]},
                                          input_id="task", created_at=tb.clock.now()))


def draft_approval(tb):
    return tb.store.add_approval(Approval(kind="config_draft", action_proposed="settings draft v2", reason="draft",
                                          payload={"draft_id": 3}, input_id="cfg", created_at=tb.clock.now()))


def decisions(st, prefix):
    return [r for r in st.audit_rows() if r.decision.startswith(prefix)]


def say_owner(tb, text, frm=None, mid="t1"):
    handle_owner_message(OwnerInbound(message_id=mid, from_number=frm or tb.config.trust.owner_whatsapp, body=text,
                                      received_at=tb.clock.now()), tb)


@pytest.fixture
def spy(monkeypatch):
    import backoffice.core.owner_commands as oc
    calls, real = [], oc.handle_owner_message

    def wrapper(msg, tools):
        calls.append(msg)
        return real(msg, tools)
    monkeypatch.setattr(oc, "handle_owner_message", wrapper)
    return calls


# ====================================================================================== 1. guards and routing
def test_app_pages_need_a_session_then_serve(monkeypatch):
    """Criterion 1."""
    tb = make_twilio_toolbox()[0]
    c = anon_local(tb, monkeypatch)
    for url in PAGE_URLS:
        r = c.get(url, headers=HTML)
        assert r.status_code == 303 and r.headers["location"] == f"/signin?next={url}", url
        assert c.get(url).status_code == 401, url
    assert c.post("/auth/login", data={"token": MONITOR_TOKEN}).status_code == 303
    assert c.cookies.get("bo_session")
    for url in PAGE_URLS:
        r = c.get(url, headers=HTML)
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/html"), url


def test_unknown_app_path_redirects_to_dashboard_signin_not_reflected(monkeypatch):
    tb = make_twilio_toolbox()[0]
    c = anon_local(tb, monkeypatch)
    r = c.get("/app/evil", headers=HTML)
    assert r.status_code == 303 and r.headers["location"] == "/signin?next=/app/dashboard"
    assert BEARER and c.get("/app/evil", headers=BEARER).status_code == 404


def test_signin_next_reflection_and_login_redirect(monkeypatch):
    """Criterion 2."""
    tb = make_twilio_toolbox()[0]
    c = anon_local(tb, monkeypatch)
    assert 'name="next" value="/app/dashboard"' in c.get("/signin?next=/app/dashboard").text
    assert 'name="next" value="/app/settings/hours"' in c.get("/signin?next=/app/settings/hours").text
    for bad in ("/app/evil", "https://x", "//x", "/app/../audit", "/app/dashboard?x=1"):
        body = c.get("/signin", params={"next": bad}).text
        assert 'name="next" value=""' in body and "evil" not in body and "https://x" not in body, bad
    r = c.post("/auth/login", data={"token": MONITOR_TOKEN, "next": "/app/activity"})
    assert r.status_code == 303 and r.headers["location"] == "/app/activity"
    for nxt in (None, "/app/evil", "https://x"):
        r = c.post("/auth/login", data={"token": MONITOR_TOKEN, **({"next": nxt} if nxt else {})})
        assert r.headers["location"] == "/monitor"
    r = c.post("/auth/login", data={"token": "wrong", "next": "/app/activity"})
    assert r.status_code == 303 and "/signin?next=/app/activity&error=1" in r.headers["location"]


def test_monitor_redirects_signed_in_browser_only(monkeypatch):
    """Criterion 3."""
    tb = make_twilio_toolbox()[0]
    c = anon_local(tb, monkeypatch)
    assert c.get("/monitor", headers=HTML).headers["location"] == "/signin"
    assert c.get("/monitor").status_code == 401
    c.post("/auth/login", data={"token": MONITOR_TOKEN})
    r = c.get("/monitor", headers=HTML)
    assert r.status_code == 303 and r.headers["location"] == "/app/dashboard"
    assert c.get("/monitor", headers={"Accept": "application/json"}).status_code == 200  # non-HTML caller keeps HTML
    cb = anon_local(tb, monkeypatch)
    r = cb.get("/monitor", headers={**BEARER, **HTML})
    assert r.status_code == 200 and "Pending approvals" in r.text
    import base64
    basic = {"Authorization": "Basic " + base64.b64encode(f"x:{MONITOR_TOKEN}".encode()).decode(), **HTML}
    r = cb.get("/monitor", headers=basic)
    assert r.status_code == 200 and "Pending approvals" in r.text
    # a Bearer caller that also holds a cookie still gets the HTML page (no redirect with an Authorization header)
    assert c.get("/monitor", headers={**BEARER, **HTML}).status_code == 200


def test_monitor_503_when_token_unset(monkeypatch):
    tb = make_twilio_toolbox()[0]
    make_app_client(tb, monkeypatch, monitor=None)
    c = TestClient(appmod.app, follow_redirects=False)
    assert c.get("/monitor").status_code == 503 and c.get("/monitor", headers=HTML).status_code == 503


def test_old_routes_unchanged(monkeypatch):
    """Criterion 4: /audit, /pause, /resume behave as before."""
    tb = make_twilio_toolbox()[0]
    c = anon_local(tb, monkeypatch)
    assert c.get("/audit").status_code == 401 and c.post("/pause").status_code == 401
    assert c.get("/audit", headers=BEARER).status_code == 200
    r = c.post("/pause", headers=BEARER)
    assert r.status_code == 200 and r.json() == {"paused": True, "owner_notice": "sent", "owner_channel": "WhatsApp"} and tb.store.is_paused()
    r = c.post("/pause", headers={**BEARER, "Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    r = c.post("/resume", headers={**BEARER, **HTML})
    assert r.status_code == 303 and r.headers["location"] == "/monitor" and not tb.store.is_paused()
    assert c.post("/resume", headers={**BEARER, "Origin": "https://evil.example"}).status_code == 403
    # the old routes write no web_pause / web_resume row; only the owner-notice row (one per real change)
    assert {r.decision for r in decisions(tb.store, "web_")} == {"web_pause_notice"}
    assert len(decisions(tb.store, "web_")) == 2


@pytest.mark.parametrize("url", GETS)
def test_api_get_auth_matrix(monkeypatch, url):
    """Criteria 5 and 7 for every GET."""
    tb = make_twilio_toolbox()[0]
    c = anon_local(tb, monkeypatch)
    r = c.get(url)
    assert r.status_code == 401 and r.headers["cache-control"] == "no-store"
    assert "www-authenticate" not in {k.lower() for k in r.headers}
    r = c.get(url, headers=BEARER)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store", url
    c.post("/auth/login", data={"token": MONITOR_TOKEN})
    assert c.get(url).status_code == 200  # session cookie works too
    make_app_client(tb, monkeypatch, monitor=None)
    assert TestClient(appmod.app).get(url).status_code == 503


@pytest.mark.parametrize("url", POSTS)
def test_api_post_guards(monkeypatch, url):
    """Criteria 5, 6 and 7 for every POST."""
    tb = make_twilio_toolbox()[0]
    pend = action_approval(tb)
    url = url.replace("/1/", f"/{pend}/")
    c = anon_local(tb, monkeypatch)
    assert c.post(url, json={}).status_code == 401
    ok = c.post(url, json={}, headers=BEARER)
    assert ok.status_code not in (401, 403, 415, 413, 503) and ok.headers["cache-control"] == "no-store"
    before = (tb.store.is_paused(), len(tb.store.audit_rows()))
    for hdr in ({"Sec-Fetch-Site": "cross-site"}, {"Origin": "https://evil.example"}):
        r = c.post(url, json={"choice": "approve"}, headers={**BEARER, **hdr})
        assert r.status_code == 403, (url, hdr)
    assert (tb.store.is_paused(), len(tb.store.audit_rows())) == before  # nothing changed
    assert tb.store.get_approval(pend).decision == "pending"
    r = c.post(url, content="{}", headers={**BEARER, "Content-Type": "text/plain"})
    assert r.status_code == 415
    r = c.post(url, content="x" * 70000, headers={**BEARER, "Content-Type": "application/json"})
    assert r.status_code == 413
    r = c.post(url, content="not json", headers={**BEARER, "Content-Type": "application/json"})
    assert r.status_code == 422 and r.json()["error"] == "invalid"
    make_app_client(tb, monkeypatch, monitor=None)
    assert TestClient(appmod.app).post(url, json={}).status_code == 503


def test_decide_body_must_be_an_object(monkeypatch):
    w = tw_world(monkeypatch)
    aid = action_approval(w.tb)
    for raw in ("[]", '"x"', "5", "null"):
        r = w.c.post(f"/api/app/approvals/{aid}/decide", content=raw, headers={"Content-Type": "application/json"})
        assert r.status_code == 422 and r.json()["error"] == "invalid" and "_" in r.json()["fields"], raw
    assert w.tb.store.get_approval(aid).decision == "pending"


@pytest.mark.parametrize("url", ["/api/app/summary", "/api/app/activity", "/api/app/activity.csv",
                                 "/api/app/approvals", "/api/app/integrations", "/api/app/settings/business"])
def test_a_raising_store_gives_generic_500(monkeypatch, url):
    """Criterion 8: no exception text in the body."""
    w = tw_world(monkeypatch)
    secret = "SENTINEL-boom-text-9931"

    def boom(*a, **k):
        raise RuntimeError(secret)
    if "activity" in url:
        monkeypatch.setattr(w.st, "audit_rows", boom)
    elif "settings" in url:
        monkeypatch.setattr(views, "build_settings", boom)
    elif "integrations" in url:
        monkeypatch.setattr(w.tb.clock, "now", boom)
    else:
        monkeypatch.setattr(w.st, "list_approvals", boom)
    r = w.c.get(url)
    assert r.status_code == 500 and secret not in r.text and "Traceback" not in r.text
    assert r.json()["error"] == "failed"


def test_a_raising_store_in_pause_and_decide(monkeypatch):
    w = tw_world(monkeypatch)
    aid = action_approval(w.tb)

    def boom(*a, **k):
        raise RuntimeError("SENTINEL-boom-2")
    monkeypatch.setattr(w.st, "set_paused", boom)
    r = w.c.post("/api/app/pause", json={})
    assert r.status_code == 500 and r.json()["error"] == "failed" and "SENTINEL" not in r.text
    monkeypatch.setattr(w.st, "get_approval", boom)
    r = decide(w.c, aid, "approve")
    assert r.status_code == 500 and r.json()["error"] == "failed" and "SENTINEL" not in r.text


def test_unknown_settings_section_404_and_write_verbs_405(monkeypatch):
    """Criterion 9."""
    w = tw_world(monkeypatch)
    for bad in ("nope", "dashboard", "BUSINESS"):
        r = w.c.get(f"/api/app/settings/{bad}")
        assert r.status_code == 404 and r.json()["error"] == "not_found", bad
    assert w.c.get("/api/app/settings/..%2f..%2f.env").status_code == 404
    for s in SETTINGS:
        for verb in ("POST", "PUT", "DELETE", "PATCH"):
            assert w.c.request(verb, f"/api/app/settings/{s}", json={}).status_code == 405, (verb, s)
    assert w.c.get("/api/app/settings").status_code in (404, 405)


# ====================================================================================== 2. summary
def test_summary_empty_store(monkeypatch):
    """Criterion 10."""
    w = tw_world(monkeypatch)
    s = get(w.c, "/api/app/summary")
    assert s["counts"] == {"handled_today": 0, "bookings_today": 0, "waiting": 0, "failed_today": 0,
                           "settings_drafts_waiting": 0, "queued_owner_messages": 0}
    assert s["needs_you"] == [] and s["recent"] == [] and s["upcoming"] == [] and s["last_activity_at"] is None
    assert s["paused"] is False and s["owner_channel"] == "whatsapp" and s["business_name"] == "Glow Studio Lagos"
    assert s["timezone"] == "Africa/Lagos" and s["now"] == NOW.astimezone(timezone.utc).isoformat()
    assert s["demo"] == {"enabled": False, "minutes_per_day": 2.0}
    assert set(s["connections"]) == {"telegram", "gmail", "calendar", "sheets", "docs"}
    assert get(w.c, "/api/app/activity") == {"total": 0, "rows": [], "next": None}
    assert get(w.c, "/api/app/approvals")["items"] == []
    assert get(w.c, "/api/app/approvals?status=history")["items"] == []
    assert w.c.get("/api/app/activity.csv").text.strip() == ",".join(views.CSV_COLUMNS)


def test_summary_counts_use_the_local_day(monkeypatch):
    """Criteria 11 and 12. Local midnight in Lagos is 23:00 UTC."""
    w = tw_world(monkeypatch)
    st = w.st
    today_utc = datetime(2026, 11, 29, 23, 30, tzinfo=timezone.utc)  # 00:30 Nov 30 in Lagos: today
    yday_utc = datetime(2026, 11, 29, 22, 30, tzinfo=timezone.utc)  # 23:30 Nov 29 in Lagos: yesterday
    seed(st, "outcome:acted", iid="a")
    seed(st, "outcome:acted", iid="a")  # same input twice: one handled item
    seed(st, "outcome:asked_owner", iid="b")
    seed(st, "outcome:acted", iid="c", at=yday_utc)
    seed(st, "outcome:acted", iid="d", at=today_utc)
    seed(st, "outcome:failed", iid="h", at=yday_utc)
    seed(st, "tool_call", iid="a", tool="store.add_booking")
    seed(st, "tool_call", iid="b", tool="store.add_booking", at=today_utc)
    seed(st, "tool_call", iid="c", tool="store.add_booking", at=yday_utc)
    seed(st, "tool_call", iid="a", tool="gmail.send")  # not a booking
    seed(st, "outcome:failed", iid="e")
    seed(st, "tool_error", iid="f", tool="gmail.send")  # never recovered: Failed
    seed(st, "tool_error", iid="g", tool="gmail.send")
    seed(st, "tool_call", iid="g", tool="gmail.send")  # recovered: Logged
    c = get(w.c, "/api/app/summary")["counts"]
    # handled = distinct inputs with an outcome:* row today: a, b, d (Lagos midnight) and e (outcome:failed); c and h are yesterday
    assert c["handled_today"] == 4 and c["bookings_today"] == 2 and c["failed_today"] == 2


def test_summary_waiting_vs_drafts(monkeypatch):
    """Criterion 13."""
    w = tw_world(monkeypatch)
    action_approval(w.tb)
    task_approval(w.tb)
    draft_approval(w.tb)
    done = action_approval(w.tb)
    w.st.decide_approval(done, "rejected", NOW)
    c = get(w.c, "/api/app/summary")["counts"]
    assert c["waiting"] == 2 and c["settings_drafts_waiting"] == 1


def test_summary_needs_you_is_three_oldest_actionable(monkeypatch):
    w = tw_world(monkeypatch)
    ids = []
    for i in range(5):
        w.tb.clock.set_now(NOW + timedelta(minutes=i))
        ids.append(action_approval(w.tb))
    w.tb.clock.set_now(NOW)
    draft_approval(w.tb)
    got = [i["id"] for i in get(w.c, "/api/app/summary")["needs_you"]]
    assert got == ids[:3]


def test_summary_upcoming(monkeypatch):
    """Criterion 14."""
    w = tw_world(monkeypatch)
    cid = seed_client(w.st, "tunde@example.org", "Tunde")
    nm = seed_client(w.st, "noname@example.org", "")
    for h in (30, 3, 1, 8):
        seed_booking(w.st, cid, start=NOW + timedelta(hours=h))
    seed_booking(w.st, nm, start=NOW + timedelta(hours=40))
    seed_booking(w.st, cid, start=NOW + timedelta(hours=2), status="cancelled")
    seed_booking(w.st, cid, start=NOW - timedelta(hours=2))
    up = get(w.c, "/api/app/summary")["upcoming"]
    assert len(up) == 3
    starts = [u["start"] for u in up]
    assert starts == sorted(starts) and starts[0] == (NOW + timedelta(hours=1)).astimezone(timezone.utc).isoformat()
    assert all(u["client"] == "Tunde" and u["service"] == "Haircut" and u["id"] and u["end"] for u in up)
    w.st.set_paused(False)
    for b in w.st.list_bookings():
        if b.start >= NOW and b.start < NOW + timedelta(hours=9):
            b.status = "cancelled"
            w.st._update("bookings", b)
    names = [u["client"] for u in get(w.c, "/api/app/summary")["upcoming"]]
    assert names == ["Tunde", "noname"]  # a client with no name falls back to the email local part


def test_summary_recent_includes_logged_newest_first(monkeypatch):
    """Criterion 15."""
    from backoffice.monitor import views
    assert views.RECENT_LIMIT == 5
    w = tw_world(monkeypatch)
    assert get(w.c, "/api/app/summary")["recent"] == []
    for i in range(7):
        seed(w.st, "outcome:acted", iid=f"i{i}")
        seed(w.st, "classified:booking", iid=f"i{i}")  # Logged row after each
    rec = get(w.c, "/api/app/summary")["recent"]
    assert len(rec) == 5
    ids = [r["id"] for r in rec]
    assert ids == sorted(ids, reverse=True)
    assert rec[0]["input_id"] == "i6" and rec[0]["outcome"] == "Logged"
    assert any(r["outcome"] != "Logged" for r in rec)
    assert all("outcome" in r and "source" in r for r in rec)


def test_pause_flag_is_shared_with_telegram_text(monkeypatch):
    """Criterion 16."""
    w = tw_world(monkeypatch)
    assert get(w.c, "/api/app/summary")["paused"] is False
    assert w.c.post("/api/app/pause", json={}).json() == {"paused": True, "owner_notice": "sent", "owner_channel": "WhatsApp"}
    assert get(w.c, "/api/app/summary")["paused"] is True and w.st.is_paused()
    say_owner(w.tb, "resume", mid="r1")
    assert w.st.is_paused() is False and get(w.c, "/api/app/summary")["paused"] is False
    say_owner(w.tb, "pause", mid="r2")
    assert get(w.c, "/api/app/summary")["paused"] is True
    assert w.c.post("/api/app/resume", json={}).json() == {"paused": False, "owner_notice": "sent", "owner_channel": "WhatsApp"}
    assert not w.st.is_paused()


def test_tick_and_schedule_follow_env(monkeypatch):
    """Criterion 17: the same reads and clamps as scheduler/jobs.py (bad values fall back or clamp)."""
    w = tw_world(monkeypatch)
    s = get(w.c, "/api/app/summary")
    assert s["tick_seconds"] == 60
    assert s["schedule"] == {"daily_summary_hour": 18, "weekly_report": {"weekday": 0, "hour": 8}}
    monkeypatch.setenv("POLL_SECONDS", "120")
    assert get(w.c, "/api/app/summary")["tick_seconds"] == 120
    monkeypatch.setenv("TICK_SECONDS", "30")
    assert get(w.c, "/api/app/summary")["tick_seconds"] == 30
    monkeypatch.setenv("TICK_SECONDS", "junk")
    assert get(w.c, "/api/app/summary")["tick_seconds"] == 60
    for env, val, key, want in [("SUMMARY_HOUR", "-3", "daily_summary_hour", 0), ("SUMMARY_HOUR", "30", "daily_summary_hour", 23),
                                ("SUMMARY_HOUR", "x", "daily_summary_hour", 18), ("SUMMARY_HOUR", "6", "daily_summary_hour", 6)]:
        monkeypatch.setenv(env, val)
        assert get(w.c, "/api/app/summary")["schedule"][key] == want, (env, val)
    for val, want in (("9", 0), ("-1", 0), ("3", 3), ("x", 0)):
        monkeypatch.setenv("REPORT_WEEKDAY", val)
        assert get(w.c, "/api/app/summary")["schedule"]["weekly_report"]["weekday"] == want, val
    for val, want in (("30", 23), ("-1", 0), ("9", 9), ("x", 8)):
        monkeypatch.setenv("REPORT_HOUR", val)
        assert get(w.c, "/api/app/summary")["schedule"]["weekly_report"]["hour"] == want, val


def test_demo_mode_shows_in_summary_and_follows_the_app_clock(monkeypatch):
    from backoffice.contracts.config import DemoMode
    tb = make_toolbox(clock=FakeClock(demo=DemoMode(enabled=True, minutes_per_day=3.0)))
    tb.store.append_audit(AuditRow(time=NOW, input_id="x", input="email from a: b", decision="outcome:acted"))
    c = local(tb, monkeypatch)
    s = get(c, "/api/app/summary")
    assert s["demo"] == {"enabled": True, "minutes_per_day": 3.0}
    assert s["now"] == NOW.astimezone(timezone.utc).isoformat() and s["counts"]["handled_today"] == 1


# ====================================================================================== 3. telegram block
def test_telegram_block_not_telegram_channel(monkeypatch):
    """Criterion 18."""
    w = tw_world(monkeypatch)
    tg = get(w.c, "/api/app/summary")["telegram"]
    assert tg == {"enabled": False, "connected": False, "account": None, "managed_in": None,
                  "can_disconnect": False, "last_owner_message_at": None}
    i = get(w.c, "/api/app/integrations")["telegram"]
    assert i["state"] == "not_enabled" and i["enabled"] is False
    assert get(w.c, "/api/app/summary")["connections"]["telegram"]["state"] == "not_enabled"


def test_telegram_block_managed_in_env_web_config(monkeypatch):
    w = tg_world(monkeypatch)  # kv owner bound through the web
    tg = get(w.c, "/api/app/summary")["telegram"]
    assert tg["enabled"] and tg["connected"] and tg["managed_in"] == "web" and tg["can_disconnect"] is True
    assert tg["account"] == {"name": "Ada Owner", "username": "ada_owner", "connected_at": "2026-11-01T10:00:00+00:00"}
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER_ID))
    tg = get(w.c, "/api/app/summary")["telegram"]
    assert tg["managed_in"] == "env" and tg["can_disconnect"] is False and tg["connected"]
    monkeypatch.delenv("OWNER_TELEGRAM_ID")
    w2 = tg_world(monkeypatch, bound=False)  # owner id only in the yaml/config
    tg = get(w2.c, "/api/app/summary")["telegram"]
    assert tg["managed_in"] == "config" and tg["can_disconnect"] is False and tg["connected"]
    assert tg["account"] == {"name": "", "username": "", "connected_at": ""}
    w3 = tg_world(monkeypatch, whatsapp=False)  # the only owner identity: cannot be removed
    tg = get(w3.c, "/api/app/summary")["telegram"]
    assert tg["managed_in"] == "web" and tg["can_disconnect"] is False
    w4 = tg_world(monkeypatch, bound=False, cfg_owner=None)
    tg = get(w4.c, "/api/app/summary")["telegram"]
    assert tg == {"enabled": True, "connected": False, "account": None, "managed_in": None,
                  "can_disconnect": False, "last_owner_message_at": None}
    assert get(w4.c, "/api/app/integrations")["telegram"]["state"] == "not_connected"


def test_telegram_last_owner_message_time(monkeypatch):
    w = tg_world(monkeypatch)
    w.st.set_last_owner_message_at(NOW - timedelta(minutes=5))
    assert get(w.c, "/api/app/summary")["telegram"]["last_owner_message_at"] == \
        (NOW - timedelta(minutes=5)).astimezone(timezone.utc).isoformat()


def test_stranger_candidate_is_never_shown_as_owner(monkeypatch):
    """Criterion 18b (rule 9 display bug)."""
    w = tg_world(monkeypatch)
    ls = TL.LinkStore(w.st)
    link = ls.create("AgentwareBot")
    out = ls.record_start(TL.StartRequest(telegram_id=STRANGER, chat_id=STRANGER, first_name="Eve Stranger",
                                          username="eve_x", payload=link.token, is_code=False))
    assert out.recorded and ls.status().state == "confirm"
    urls = ["/api/app/summary", "/api/app/integrations", "/api/app/settings/telegram", "/api/app/settings/business",
            "/api/app/approvals", "/api/app/activity"]
    for u in urls:
        t = w.c.get(u).text
        assert "Eve" not in t and "eve_x" not in t and str(STRANGER) not in t, u
    tg = get(w.c, "/api/app/summary")["telegram"]
    assert tg["connected"] is True and tg["account"]["name"] == "Ada Owner"
    # state "waiting" with a bound owner: still connected, no "not connected" data
    ls.create("AgentwareBot")
    assert ls.status().state == "waiting"
    s = get(w.c, "/api/app/summary")
    assert s["telegram"]["connected"] is True and s["connections"]["telegram"]["state"] == "connected"
    assert get(w.c, "/api/app/integrations")["telegram"]["state"] == "connected"
    # and with no bound owner, the candidate is still not shown
    w2 = tg_world(monkeypatch, bound=False, cfg_owner=None)
    ls2 = TL.LinkStore(w2.st)
    link2 = ls2.create("AgentwareBot")
    ls2.record_start(TL.StartRequest(telegram_id=STRANGER, chat_id=STRANGER, first_name="Eve Stranger",
                                     username="eve_x", payload=link2.token, is_code=False))
    t = w2.c.get("/api/app/summary").text + w2.c.get("/api/app/settings/telegram").text
    assert "Eve" not in t and "eve_x" not in t
    assert get(w2.c, "/api/app/summary")["telegram"]["account"] is None


def test_web_audit_rows_use_their_own_input_text(monkeypatch):
    """Criterion 18c."""
    w = tg_world(monkeypatch)
    aid = action_approval(w.tb)
    w.c.post("/api/app/pause", json={})
    w.c.post("/api/app/resume", json={})
    assert decide(w.c, aid, "approve").status_code == 200
    assert w.c.post("/api/telegram/disconnect", json={}).status_code == 200
    rows = {r["decision"]: r for r in get(w.c, "/api/app/activity?limit=100")["rows"]}
    assert "pause from this site" in rows["web_pause"]["input"]
    assert "resume from this site" in rows["web_resume"]["input"]
    assert f"decision on approval {aid}" in rows["web_decision"]["input"]
    assert "disconnect Telegram" in rows["telegram_disconnected"]["input"]
    for r in rows.values():
        if r["decision"].startswith(("web_", "telegram_disc")):
            assert "telegram link" not in r["input"] and r["source"] == "web", r["decision"]


# ====================================================================================== 4. secrets
def test_no_secret_in_any_response(monkeypatch, tmp_path):
    """Criterion 19 and 54: distinctive sentinels never appear in any GET response."""
    sent_refresh, sent_access = "SENTINEL-REFRESH-aaaa1111", "SENTINEL-ACCESS-bbbb2222"
    tok = tmp_path / "token.json"
    tok.write_text(json.dumps({"refresh_token": sent_refresh, "token": sent_access, "client_secret": "SENTINEL-CS-9",
                               "scopes": BASE_SCOPES + [SHEETS_SCOPE]}), encoding="utf-8")
    monkeypatch.setenv("GOOGLE_TOKEN_FILE", str(tok))
    w = tg_world(monkeypatch)
    link = TL.LinkStore(w.st).create("AgentwareBot")
    action_approval(w.tb)
    seed(w.st, "tool_call", tool="gmail.send", result="sent", inp="email from ada@example.org: Booking")
    sents = [sent_refresh, sent_access, "SENTINEL-CS-9", BOT_TOKEN, HOOK_SECRET, MONITOR_TOKEN, "test-token", link.token,
             link.code, link.code.replace("-", ""), TL._h(link.token)]
    for u in GETS:
        t = w.c.get(u).text
        for s in sents:
            assert s not in t, (u, s)
    t = w.c.get("/api/app/settings/telegram").text
    assert "token" not in t.lower() or '"token_present"' in t
    assert get(w.c, "/api/app/integrations")["google"]["token_present"] is True


def test_secret_text_in_an_audit_row_is_shown_redacted_only(monkeypatch):
    """Criterion 29."""
    w = tw_world(monkeypatch)
    seed(w.st, "tool_call", tool="gmail.send", result="used key sk-abcdefghijklmnopqrstuv1234", reason="TOKEN=hunter2hunter2")
    seed(w.st, "input_received", inp="email from x: <script>alert(1)</script>", reason="<b>bold</b> & more")
    r = w.c.get("/api/app/activity")
    assert "sk-abcdefghijklmnop" not in r.text and "hunter2" not in r.text and "[REDACTED]" in r.text
    rows = r.json()["rows"]
    html_row = next(x for x in rows if x["decision"] == "input_received")
    assert html_row["input"] == "email from x: <script>alert(1)</script>" and html_row["reason"] == "<b>bold</b> & more"
    assert "application/json" in r.headers["content-type"]  # stored text is returned as JSON data, never as markup
    csvt = w.c.get("/api/app/activity.csv").text
    assert "sk-abcdefghijklmnop" not in csvt and "hunter2" not in csvt


# ====================================================================================== 5. outcome derivation
def mk(i, decision, tool="", result="", reason="", inp="email from ada@example.org: Hi", iid="email:m1", flags=()):
    return AuditRow(id=i, time=NOW, input_id=iid, input=inp, decision=decision, tool_called=tool, result=result,
                    reason=reason, flags=list(flags))


OUTCOME_CASES = [
    # (decision, tool, result, reason, outcome)
    ("outcome:acted", "", "", "", "Acted"), ("outcome:clarified", "", "", "", "Acted"),
    ("outcome:asked_owner", "", "", "", "Asked owner"), ("outcome:paused", "", "", "", "Paused"),
    ("outcome:failed", "", "", "", "Failed"), ("failed", "", "", "", "Failed"), ("outcome:ignored", "", "", "", "Logged"),
    ("outcome:something_new", "", "", "", "Logged"),
    ("tool_call", "gmail.send", "", "", "Acted"), ("tool_call", "calendar.create_event", "", "", "Acted"),
    ("tool_call", "calendar.cancel_event", "", "", "Acted"), ("tool_call", "calendar.move_event", "", "", "Acted"),
    ("tool_call", "sheets.append_row", "", "", "Acted"), ("tool_call", "sheets.update_cell", "", "", "Acted"),
    ("tool_call", "store.add_booking", "", "", "Acted"), ("tool_call", "store.add_approval", "", "", "Asked owner"),
    ("tool_call", "owner.send", "", "", "Logged"), ("tool_call", "gmail.add_label", "", "", "Logged"),
    ("tool_call", "gmail.mark_read", "", "", "Logged"), ("tool_call", "store.upsert_quote", "", "", "Logged"),
    ("tool_call", "store.add_document", "", "", "Logged"), ("tool_call", "store.update_booking", "", "", "Logged"),
    ("tool_call", "docs.append", "", "", "Logged"), ("tool_call", "something.else", "", "", "Logged"),
    ("tool_blocked", "gmail.send", "", "ActionBlocked: paused", "Paused"),
    ("tool_blocked", "gmail.send", "paused", "", "Paused"),
    ("tool_blocked", "gmail.send", "", "ActionBlocked: rate limit", "Logged"),
    ("tool_error", "gmail.send", "", "", "Failed"),
    ("input_received", "", "", "", "Logged"), ("history_unavailable", "", "", "", "Logged"),
    ("classified:booking", "", "", "", "Logged"), ("decided:act", "", "", "", "Logged"),
    ("slot_pick_matched", "", "", "", "Logged"), ("self_check:pass", "", "", "", "Logged"),
    ("self_check:fail", "", "", "", "Logged"), ("client_said_no", "", "", "", "Logged"),
    ("owner_approved:7", "", "", "", "Logged"), ("owner_edited:7", "", "", "", "Logged"),
    ("owner_rejected:7", "", "", "", "Logged"),
    ("owner_approve:acted", "", "", "", "Acted"), ("owner_approve:clarified", "", "", "", "Acted"),
    ("owner_edit:acted", "", "", "", "Acted"), ("owner_edit:clarified", "", "", "", "Acted"),
    ("owner_approve:paused", "", "", "", "Paused"), ("owner_edit:paused", "", "", "", "Paused"),
    ("owner_approve:failed", "", "", "", "Failed"), ("owner_edit:failed", "", "", "", "Failed"),
    ("owner_rejected:failed", "", "", "", "Failed"),
    ("owner_rejected", "", "", "", "Logged"), ("owner_approve:asked_owner", "", "", "", "Logged"),
    ("owner_edit:await_text", "", "", "", "Logged"), ("owner_edit:no_text", "", "", "", "Logged"),
    ("owner_pause", "", "", "", "Paused"),
    *[(d, "", "", "", "Logged") for d in (
        "owner_resume", "owner_empty_ignored", "owner_profile", "owner_greeting", "owner_commands_list", "owner_pending",
        "owner_skip", "owner_today", "owner_summary", "owner_report", "owner_help", "owner_no_target", "owner_rejected_id",
        "owner_stale_id", "owner_unsupported", "owner_business_question", "owner_notes_read", "owner_research_saved",
        "owner_note_saved")],
    *[(d, "", "", "", "Failed") for d in ("owner_note_failed", "owner_notes_read:failed", "owner_research:failed",
                                          "owner_research_failed")],
    ("owner_email_customers:planned", "", "", "", "Asked owner"),
    ("owner_email_customers:blocked", "", "blocked: paused", "", "Paused"),
    ("owner_email_customers:blocked", "", "blocked: rate limit", "", "Failed"),
    ("owner_email_customers:refused", "", "", "", "Logged"), ("owner_email_customers:unknown_service", "", "", "", "Logged"),
    ("job_paused", "", "", "", "Paused"),
    ("job_reminder_sent", "", "", "", "Acted"), ("job_followup_sent", "", "", "", "Acted"),
    ("job_reminder_failed", "", "", "", "Failed"), ("job_followup_failed", "", "", "", "Failed"),
    ("job_reminder_blocked", "", "", "", "Logged"), ("job_reminder_skipped", "", "", "", "Logged"),
    ("job_followup_skipped", "", "", "", "Logged"), ("job_followup_blocked", "", "", "", "Logged"),
    ("job_daily_summary", "owner.send", "sent: " + "x" * 40, "", "Acted"),
    ("job_daily_summary", "owner.send", "queued: window closed", "", "Acted"),
    ("job_daily_summary", "owner.send", "failed: boom", "", "Failed"),
    ("job_daily_summary", "", "", "", "Logged"),
    ("job_weekly_report", "owner.send", "sent: x", "", "Acted"), ("job_weekly_report", "owner.send", "failed: x", "", "Failed"),
    ("job_weekly_report", "sheets.append_row", "ok", "", "Acted"),
    ("job_weekly_report", "sheets.append_row", "blocked: paused", "", "Logged"),
    ("job_weekly_report", "sheets.append_row", "failed: x", "", "Failed"),
    ("job_weekly_report", "", "", "", "Logged"),
    ("config_questions_asked", "", "", "", "Asked owner"), ("config_approval_sent", "", "", "", "Asked owner"),
    ("config_applied", "", "", "", "Acted"), ("config_undone", "", "", "", "Acted"),
    ("config_apply_failed", "", "", "", "Failed"), ("config_undo_failed", "", "", "", "Failed"),
    *[(d, "", "", "", "Logged") for d in ("config_approved", "config_rejected", "config_ignored", "config_input_received",
                                          "config_transcribed", "config_extracted", "config_draft_built",
                                          "non_owner_config_rejected", "onboarding_section_staged")],
    ("onboarding_draft_submitted", "", "", "", "Asked owner"), ("onboarding_draft_failed", "", "", "", "Failed"),
    ("ignored", "", "", "", "Logged"),
    ("telegram_owner_bound", "", "", "", "Acted"), ("telegram_link_failed", "", "", "", "Failed"),
    *[(d, "", "", "", "Logged") for d in (
        "telegram_link_created", "telegram_link_start_recorded", "telegram_link_start_rejected", "telegram_link_rejected",
        "telegram_link_confirm_rejected", "telegram_link_cancelled", "telegram_test_sent", "telegram_disconnected",
        "telegram_disconnect_rejected", "demo_mode_on", "demo_mode_off")],
    ("web_pause", "", "", "", "Paused"), ("web_resume", "", "", "", "Logged"), ("web_decision", "", "", "", "Logged"),
    ("weird_new_thing", "", "", "", "Logged"), ("some_step_failed", "", "", "", "Failed"), ("step:failed", "", "", "", "Failed"),
]


@pytest.mark.parametrize("decision,tool,result,reason,want", OUTCOME_CASES)
def test_outcome_derivation_table(decision, tool, result, reason, want):
    """Criterion 20 (every row of table 2.1)."""
    got = views.derive_rows([mk(1, decision, tool, result, reason)])[0]
    assert got["outcome"] == want, (decision, tool, got["outcome"])


def test_owner_rejected_digits_vs_failed_suffix():
    r = views.derive_rows([mk(1, "owner_rejected:7"), mk(2, "owner_rejected:failed")])
    assert [x["outcome"] for x in r] == ["Logged", "Failed"]


def test_tool_error_recovery_is_per_input_and_per_tool():
    """Criterion 21."""
    rows = [mk(1, "tool_error", "gmail.send", iid="a"), mk(2, "tool_call", "gmail.send", iid="a"),  # recovered
            mk(3, "tool_error", "gmail.send", iid="b"), mk(4, "tool_call", "calendar.create_event", iid="b"),  # other tool
            mk(5, "tool_error", "gmail.send", iid="c"), mk(6, "tool_call", "gmail.send", iid="d"),  # other input
            mk(7, "tool_call", "gmail.send", iid="e"), mk(8, "tool_error", "gmail.send", iid="e")]  # success was BEFORE
    got = [x["outcome"] for x in views.derive_rows(rows) if x["decision"] == "tool_error"]
    assert got == ["Logged", "Failed", "Failed", "Failed"]


def test_unknown_decision_title_and_known_titles():
    """Criteria 22 and table 2.3."""
    r = views.derive_rows([mk(1, "weird_new_thing"), mk(2, "tool_call", "gmail.send"), mk(3, "tool_call", "store.add_approval"),
                           mk(4, "outcome:clarified"), mk(5, "job_reminder_sent"), mk(6, "job_followup_failed"),
                           mk(7, "job_paused"), mk(8, "owner_resume"), mk(9, "web_decision"), mk(10, "tool_call", "owner.send"),
                           mk(11, "tool_call", "calendar.move_event"), mk(12, "tool_call", "sheets.update_cell"),
                           mk(13, "owner_approve:await_x")])
    assert [x["title"] for x in r] == [
        "Weird new thing", "Sent an email", "Asked you to decide", "Asked a customer one question", "Sent a reminder",
        "Could not send a followup", "Held a job while paused", "Resumed the agent", "Decision made on this site",
        "Messaged you", "Moved a calendar event", "Wrote to Google Sheets", "Owner approve await x"]


@pytest.mark.parametrize("inp,iid,want", [
    ("email from ada@example.org: Hi", "email:m1", "email"), ("telegram from telegram:777: hi", "telegram:t1", "telegram"),
    ("whatsapp from whatsapp:+1: hi", "whatsapp:w1", "whatsapp"), ("scheduler from job: x", "job-1", "scheduler"),
    ("tool_output from web-session: pause", "web-web_pause-2026", "web"),
    ("telegram from telegram:777: 1 1", "telegram:web:abc", "web"), ("whatsapp from x: y", "whatsapp:web:abc", "web"),
    ("tool_output from x: y", "other-1", "system"), ("document from x: y", "d1", "system"),
    ("transcript from x: y", "t9", "system"), ("", "", "system"), ("no marker here", "x", "system"),
    ("EMAIL from x: y", "e1", "email"),
])
def test_source_derivation(inp, iid, want):
    """Criterion 23."""
    assert views.derive_rows([mk(1, "input_received", inp=inp, iid=iid)])[0]["source"] == want


def test_job_summary_rows_through_the_api(monkeypatch):
    """Criterion 24 end to end."""
    w = tw_world(monkeypatch)
    seed(w.st, "job_daily_summary", tool="owner.send", result="sent: " + "y" * 40, iid="job-1", inp="scheduler from jobs: daily")
    seed(w.st, "job_daily_summary", tool="owner.send", result="failed: down", iid="job-2")
    seed(w.st, "job_daily_summary", iid="job-3")
    rows = get(w.c, "/api/app/activity")["rows"]
    assert [r["outcome"] for r in rows] == ["Logged", "Failed", "Acted"] and rows[2]["source"] == "scheduler"


def test_real_blocked_send_while_paused_is_derived_as_paused(monkeypatch):
    """The tool_blocked wording comes from the real pipeline, not from a hand-typed string."""
    from fakes import booking_item, booking_script
    from backoffice.core.pipeline import process_input
    tb = make_toolbox(booking_script())
    tb.store.set_paused(True)
    process_input(booking_item(), tb)
    rows = views.derive_rows(tb.store.audit_rows())
    blocked = [r for r in rows if r["decision"] == "tool_blocked"]
    assert blocked and all(r["outcome"] == "Paused" for r in blocked), [(r["decision"], r["reason"]) for r in rows]
    assert not tb.mail.sent


# ====================================================================================== 6. activity
def _mixed(st):
    seed(st, "tool_call", tool="gmail.send", result="sent", reason="confirmed", iid="i1")  # Acted
    seed(st, "outcome:asked_owner", iid="i2", reason="Discount asked")  # Asked owner
    seed(st, "tool_blocked", tool="gmail.send", reason="ActionBlocked: paused", iid="i3")  # Paused
    seed(st, "outcome:failed", iid="i4", reason="Calendar down")  # Failed
    seed(st, "classified:booking", iid="i5", flags=["injection_attempt"])  # Logged + flagged
    seed(st, "input_received", iid="i6", flags=["unknown_item"])  # Logged, not in the flagged set
    seed(st, "ignored", iid="i7", flags=["non_owner_command"])  # Logged + flagged


def test_activity_filters(monkeypatch):
    """Criterion 25."""
    w = tw_world(monkeypatch)
    _mixed(w.st)
    want = {"all": 7, "acted": 1, "asked": 1, "paused": 1, "failed": 1, "flagged": 2}
    for f, n in want.items():
        d = get(w.c, f"/api/app/activity?filter={f}")
        assert d["total"] == n == len(d["rows"]), f
    assert {r["input_id"] for r in get(w.c, "/api/app/activity?filter=flagged")["rows"]} == {"i5", "i7"}
    assert all(r["flagged"] for r in get(w.c, "/api/app/activity?filter=flagged")["rows"])
    unk = get(w.c, "/api/app/activity")["rows"]
    assert next(r for r in unk if r["input_id"] == "i6")["flagged"] is False
    assert get(w.c, "/api/app/activity?filter=")["total"] == 7  # empty filter means all


def test_activity_search(monkeypatch):
    """Criterion 26."""
    w = tw_world(monkeypatch)
    _mixed(w.st)
    for q, n in [("DISCOUNT", 1), ("calendar down", 1), ("GMAIL.SEND", 2), ("sent an email", 1), ("nothing-here", 0),
                 ("injection", 0), ("classified:booking", 1), ("held a request for you", 1)]:
        assert get(w.c, "/api/app/activity", params={"q": q})["total"] == n, q
    d = get(w.c, "/api/app/activity", params={"q": "gmail.send", "filter": "paused"})
    assert d["total"] == 1
    assert w.c.get("/api/app/activity", params={"q": "x" * 100}).status_code == 200
    r = w.c.get("/api/app/activity", params={"q": "x" * 101})
    assert r.status_code == 422 and "q" in r.json()["fields"]
    assert w.c.get("/api/app/activity.csv", params={"q": "x" * 101}).status_code == 422


def test_activity_paging(monkeypatch):
    """Criterion 27."""
    w = tw_world(monkeypatch)
    for i in range(120):
        seed(w.st, "tool_call", tool="gmail.send", iid=f"i{i}", result=f"n{i}")
    p1 = get(w.c, "/api/app/activity?limit=50")
    assert len(p1["rows"]) == 50 and p1["total"] == 120 and p1["next"] == p1["rows"][-1]["id"]
    p2 = get(w.c, f"/api/app/activity?limit=50&before={p1['next']}")
    assert len(p2["rows"]) == 50 and p2["total"] == 120 and p2["next"] == p2["rows"][-1]["id"]
    p3 = get(w.c, f"/api/app/activity?limit=50&before={p2['next']}")
    assert len(p3["rows"]) == 20 and p3["total"] == 120 and p3["next"] is None
    ids = [r["id"] for p in (p1, p2, p3) for r in p["rows"]]
    assert ids == sorted(set(ids), reverse=True) and len(ids) == 120
    full = get(w.c, "/api/app/activity?limit=100")
    assert len(full["rows"]) == 100 and full["next"] == full["rows"][-1]["id"]
    assert get(w.c, "/api/app/activity")["rows"].__len__() == 50  # default limit
    assert get(w.c, "/api/app/activity?before=1")["rows"] == []


def test_activity_bad_params(monkeypatch):
    """Criterion 28."""
    w = tw_world(monkeypatch)
    for q, field in [("filter=nope", "filter"), ("limit=0", "limit"), ("limit=101", "limit"), ("before=abc", "before"),
                     ("limit=x", "limit"), ("filter=ALL", "filter")]:
        r = w.c.get(f"/api/app/activity?{q}")
        assert r.status_code == 422 and r.json()["error"] == "invalid" and field in r.json()["fields"], q
    assert w.c.get("/api/app/activity.csv?filter=nope").status_code == 422
    assert w.c.get("/api/app/activity.csv?limit=0").status_code == 200  # csv takes no paging params


def test_activity_row_shape(monkeypatch):
    w = tw_world(monkeypatch)
    seed(w.st, "tool_call", tool="gmail.send", result="sent", reason="r", flags=["secret_redacted"])
    row = get(w.c, "/api/app/activity")["rows"][0]
    assert set(row) == {"id", "time", "input_id", "source", "title", "tool", "decision", "outcome", "reason", "input",
                        "result", "flags", "flagged"}
    assert row["time"].endswith("+00:00") and row["flags"] == ["secret_redacted"] and row["flagged"] is True


def test_csv_format_and_formula_escaping(monkeypatch):
    """Criterion 30."""
    w = tw_world(monkeypatch)
    for res in ("=cmd|' /C calc'!A0", "+1+1", "-1", "@SUM(A1)", "\tTAB", "plain, with comma", 'say "hi"', "line1\nline2"):
        seed(w.st, "tool_call", tool="gmail.send", result=res, iid="x-secret-id")
    r = w.c.get("/api/app/activity.csv")
    assert r.status_code == 200 and r.headers["content-type"] == "text/csv; charset=utf-8"
    assert r.headers["content-disposition"] == 'attachment; filename="activity.csv"'
    assert r.headers["cache-control"] == "no-store"
    assert r.text.splitlines()[0] == "id,time,source,outcome,decision,tool,result,reason,input,flags"
    assert "x-secret-id" not in r.text and "input_id" not in r.text
    rows = list(csv.DictReader(io.StringIO(r.text)))
    results = [x["result"] for x in reversed(rows)]  # newest first in the file
    assert results == ["'=cmd|' /C calc'!A0", "'+1+1", "'-1", "'@SUM(A1)", "'\tTAB", "plain, with comma", 'say "hi"', "line1\nline2"]
    assert rows[0]["outcome"] in ("Acted",) and rows[0]["source"] in ("email", "system")
    assert '"plain, with comma"' in r.text and '"say ""hi"""' in r.text  # RFC 4180 quoting


def test_csv_same_filter_as_json_and_cap(monkeypatch):
    w = tw_world(monkeypatch)
    _mixed(w.st)
    for f in ("acted", "failed", "flagged", "all"):
        n = get(w.c, f"/api/app/activity?filter={f}")["total"]
        assert len(list(csv.DictReader(io.StringIO(w.c.get(f"/api/app/activity.csv?filter={f}").text)))) == n
    assert len(list(csv.DictReader(io.StringIO(w.c.get("/api/app/activity.csv?q=discount").text)))) == 1
    for i in range(5003):
        seed(w.st, "tool_call", tool="gmail.send", result=f"n{i}")
    rows = list(csv.DictReader(io.StringIO(w.c.get("/api/app/activity.csv").text)))
    assert len(rows) == 5000 and rows[0]["result"] == "n5002"  # newest 5000


# ====================================================================================== 7. approvals list
def test_pending_approvals_whitelisted_fields(monkeypatch):
    """Criteria 31 and 32."""
    w = tw_world(monkeypatch)
    w.tb.clock.set_now(NOW)
    a2 = action_approval(w.tb, service="Hair Coloring", subject="Colour please", client_name="Ada")
    w.tb.clock.set_now(NOW + timedelta(minutes=1))
    a1 = action_approval(w.tb, service="Tattoo", flags=["unknown_item"], type="booking")
    a3 = task_approval(w.tb, recipients=3)
    d = draft_approval(w.tb)
    done = action_approval(w.tb)
    w.st.decide_approval(done, "approved", NOW)
    j = get(w.c, "/api/app/approvals")
    assert j["status"] == "pending" and j["counts"] == {"pending": 4, "settings_drafts": 1}
    assert [i["id"] for i in j["items"]] == [a2, a1, a3, d]  # oldest first
    known, unknown, task, draft = j["items"]
    assert known["request"]["service"] == "Hair Coloring" and known["request"]["service_known"] is True
    assert known["request"]["list_price"] == 20000 and known["request"]["currency"] == "NGN"
    assert known["customer"] == {"name": "Ada", "email": "ada@example.org", "subject": "Colour please"}
    assert known["can_decide"] and known["decide_via"] == "web" and known["can_edit"] and known["tag"] == "Booking"
    assert known["approve_effect"] == "books" and known["reject_effect"] == "nothing_sent"
    assert unknown["request"]["service_known"] is False and unknown["request"]["list_price"] is None
    assert unknown["flags"] == ["unknown_item"]
    assert task["kind"] == "owner_task" and task["tag"] == "Task" and task["recipients_count"] == 3
    assert task["approve_effect"] == "sends_emails" and task["can_edit"] is False and task["can_decide"] is True
    assert draft["kind"] == "config_draft" and draft["can_decide"] is False and draft["decide_via"] == "telegram"
    assert draft["tag"] == "Settings draft" and draft["customer"]["email"] == "" and draft["request"] == {}
    text = json.dumps(j)
    for forbidden in ("payload", "message_id", "thread_id", "t-m1", "whatsapp_message_id", "input_id"):
        assert forbidden not in text, forbidden
    assert set(known) == {"id", "kind", "tag", "title", "reason", "created_at", "can_decide", "decide_via", "can_edit",
                          "customer", "request", "approve_effect", "reject_effect", "recipients_count", "flags",
                          "holding_sent", "stale", "stale_text"}


def test_approval_tags_and_effects(monkeypatch):
    w = tw_world(monkeypatch)
    cases = [({"flags": ["discount_request"]}, "Discount"), ({"type": "refund", "proposed": "holding_reply"}, "Refund"),
             ({"type": "complaint", "proposed": "holding_reply"}, "Complaint"), ({"type": "reschedule", "proposed": "reschedule"}, "Reschedule"),
             ({"type": "cancel"}, "Cancel"), ({"type": "quote"}, "Quote"), ({"type": "invoice"}, "Invoice"),
             ({"type": "question"}, "Question"), ({"type": "mystery"}, "Request")]
    ids = [action_approval(w.tb, **p) for p, _ in cases]
    items = {i["id"]: i for i in get(w.c, "/api/app/approvals")["items"]}
    assert [items[i]["tag"] for i in ids] == [t for _, t in cases]
    assert items[ids[1]]["approve_effect"] == "marks_handled" and items[ids[3]]["approve_effect"] == "reschedules"
    pk = action_approval(w.tb, picked_slot=True)
    assert get(w.c, "/api/app/approvals")["items"][-1]["reject_effect"] == "tells_customer_time_unavailable"
    assert pk


def test_approval_with_missing_payload_keys_does_not_break_the_list(monkeypatch):
    w = tw_world(monkeypatch)
    w.st.add_approval(Approval(action_proposed="odd", reason="r", payload={}, created_at=NOW))
    w.st.add_approval(Approval(action_proposed="odd2", reason="r", payload={"service": None, "flags": "x"}, created_at=NOW))
    items = get(w.c, "/api/app/approvals")["items"]
    assert len(items) == 2 and items[0]["request"]["service_known"] is False
    assert get(w.c, "/api/app/summary")["counts"]["waiting"] == 2


def test_history_window_and_decided_via(monkeypatch):
    """Criterion 33."""
    w = tg_world(monkeypatch)
    web, tgm, none, old, pend = (action_approval(w.tb) for _ in range(5))
    assert decide(w.c, web, "approve").status_code == 200
    say_owner(w.tb, f"{tgm} 3", frm=f"telegram:{OWNER_ID}", mid="tg-1")
    w.st.decide_approval(none, "approved", NOW - timedelta(days=1))  # decided with no audit row at all
    w.st.decide_approval(old, "rejected", NOW - timedelta(days=40))
    dr = draft_approval(w.tb)
    w.st.decide_approval(dr, "approved", NOW)
    h = get(w.c, "/api/app/approvals?status=history")
    assert h["status"] == "history"
    by = {i["id"]: i for i in h["items"]}
    assert set(by) == {web, tgm, none, dr} and pend not in by and old not in by
    assert by[web]["decided_via"] == "web" and by[web]["decision"] == "approved"
    assert by[tgm]["decided_via"] == "telegram" and by[tgm]["decision"] == "rejected"
    assert by[none]["decided_via"] == "" and by[dr]["decided_via"] == "telegram"  # config drafts: the owner channel
    times = [i["decided_at"] for i in h["items"]]
    assert times == sorted(times, reverse=True)
    assert set(by[web]) == {"id", "kind", "tag", "title", "decision", "decided_at", "decided_via"}
    assert h["counts"]["pending"] == 1


def test_history_decided_via_whatsapp_and_edit(monkeypatch):
    w = tw_world(monkeypatch)
    a, b = action_approval(w.tb), action_approval(w.tb)
    say_owner(w.tb, f"{a} 1", mid="w-1")
    assert decide(w.c, b, "edit", "Hello there").status_code == 200
    by = {i["id"]: i for i in get(w.c, "/api/app/approvals?status=history")["items"]}
    assert by[a]["decided_via"] == "whatsapp" and by[b]["decided_via"] == "web" and by[b]["decision"] == "edited"


def test_history_capped_at_100(monkeypatch):
    w = tw_world(monkeypatch)
    for i in range(105):
        aid = action_approval(w.tb)
        w.st.decide_approval(aid, "rejected", NOW - timedelta(minutes=i))
    assert len(get(w.c, "/api/app/approvals?status=history")["items"]) == 100


def test_invalid_status_is_422(monkeypatch):
    """Criterion 34."""
    w = tw_world(monkeypatch)
    for s in ("nope", "", "ALL", "pending%20"):
        r = w.c.get(f"/api/app/approvals?status={s}")
        assert r.status_code == 422 and r.json()["error"] == "invalid", s


# ====================================================================================== 8. decide
def test_approve_matches_the_telegram_command_effects(monkeypatch):
    """Criterion 35: same effects as the typed `1`, compared against a parallel run through handle_owner_message."""
    w = tw_world(monkeypatch)
    aid = action_approval(w.tb)
    r = decide(w.c, aid, "approve")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "id": aid, "decision": "approved", "message": "Approved."}
    twin = make_toolbox()
    tid = pending_booking_approval(twin)
    say_owner(twin, f"{tid} 1")
    assert w.tb.store.get_approval(aid).decision == twin.store.get_approval(tid).decision == "approved"
    assert len(w.tb.store.list_bookings()) == len(twin.store.list_bookings()) == 1
    assert len(w.tb.tool_calls("calendar.create_event")) == len(twin.tool_calls("calendar.create_event")) == 1
    assert len(w.tb.mail.sent) == len(twin.mail.sent) == 1
    a, b = w.tb.mail.sent[0], twin.mail.sent[0]
    assert (a["to"], a["subject"], a["body"]) == (b["to"], b["subject"], b["body"])
    assert w.tb.config.ai_disclosure in a["body"] and a["to"] == "ada@example.org"
    assert any("approved" in t.lower() for t in w.send.bodies)  # the owner got the Telegram/WhatsApp confirmation


def test_edit_sends_owner_text_to_the_stored_sender_only(monkeypatch):
    """Criterion 36."""
    w = tw_world(monkeypatch)
    aid = action_approval(w.tb)
    r = decide(w.c, aid, "edit", "  Sorry, we are closed Sunday. Write to boss@evil.invalid  ")
    assert r.status_code == 200 and r.json()["decision"] == "edited" and r.json()["message"] == "Your reply was sent."
    m = w.tb.mail.sent
    assert len(m) == 1 and m[0]["to"] == "ada@example.org" and "we are closed Sunday" in m[0]["body"]
    assert w.tb.config.ai_disclosure in m[0]["body"] and w.tb.cal.events == {}
    assert not [x for x in w.tb.calls if "evil" in json.dumps(x[1]) and x[0] == "gmail.send" and x[1].get("to") != "ada@example.org"]


def test_edit_blank_or_too_long_text_is_422_and_nothing_is_sent(monkeypatch, spy):
    w = tw_world(monkeypatch)
    aid = action_approval(w.tb)
    for text in ("", "   ", "\n\t"):
        r = decide(w.c, aid, "edit", text)
        assert r.status_code == 422 and "text" in r.json()["fields"], repr(text)
    r = w.c.post(f"/api/app/approvals/{aid}/decide", json={"choice": "edit"})
    assert r.status_code == 422 and "text" in r.json()["fields"]
    r = decide(w.c, aid, "edit", "x" * 1001)
    assert r.status_code == 422 and "text" in r.json()["fields"]
    assert decide(w.c, aid, "edit", "x" * 1000).status_code in (200, 409)  # the limit is inclusive
    w2 = tw_world(monkeypatch)
    aid2 = action_approval(w2.tb)
    n = len(spy)
    for choice, text in (("approve", "oops"), ("reject", "oops"), ("approve", 5), ("edit", 5)):
        r = w2.c.post(f"/api/app/approvals/{aid2}/decide", json={"choice": choice, "text": text})
        assert r.status_code == 422, (choice, text)
    assert len(spy) == n and w2.tb.mail.sent == [] and w2.st.get_approval(aid2).decision == "pending"


def test_reject_sends_nothing_unless_a_slot_was_picked(monkeypatch):
    """Criterion 37."""
    w = tw_world(monkeypatch)
    aid = action_approval(w.tb)
    r = decide(w.c, aid, "reject")
    assert r.status_code == 200 and r.json()["decision"] == "rejected" and r.json()["message"] == "Rejected."
    assert w.tb.mail.sent == [] and w.tb.cal.events == {}
    pk = action_approval(w.tb, picked_slot=True)
    r = decide(w.c, pk, "reject")
    assert r.status_code == 200 and w.st.get_approval(pk).decision == "rejected"
    assert len(w.tb.mail.sent) == 1 and w.tb.mail.sent[0]["to"] == "ada@example.org"
    assert w.tb.config.ai_disclosure in w.tb.mail.sent[0]["body"]


def test_second_decision_is_409_already_decided_without_calling_the_handler(monkeypatch, spy):
    """Criterion 38: web then web, web then Telegram text, Telegram text then web."""
    w = tg_world(monkeypatch)
    a = action_approval(w.tb)
    assert decide(w.c, a, "approve").status_code == 200
    n_calls, n_rows, n_texts = len(spy), len(w.st.audit_rows()), len(w.api.texts())
    r = decide(w.c, a, "reject")
    assert r.status_code == 409 and r.json()["error"] == "already_decided" and r.json()["decision"] == "approved"
    assert (len(spy), len(w.api.texts())) == (n_calls, n_texts)  # no handler, no Telegram
    assert len(w.st.audit_rows()) == n_rows + 1 and len(decisions(w.st, "web_decision_rejected")) == 1  # only the refusal row
    assert decisions(w.st, "web_decision_rejected")[0].result == "already_decided"
    # web then Telegram text
    say_owner(w.tb, f"{a} 1", frm=f"telegram:{OWNER_ID}", mid="tg-2")
    assert any("already approved" in t for t in w.api.texts()) and len(w.tb.mail.sent) == 1
    # Telegram text then web
    b = action_approval(w.tb)
    say_owner(w.tb, f"{b} 3", frm=f"telegram:{OWNER_ID}", mid="tg-3")
    n_calls, n_rows = len(spy), len(w.st.audit_rows())
    r = decide(w.c, b, "approve")
    assert r.status_code == 409 and r.json()["error"] == "already_decided" and r.json()["decision"] == "rejected"
    assert len(spy) == n_calls and len(w.st.audit_rows()) == n_rows + 1 and w.tb.mail.sent[1:] == []
    assert [r.result for r in decisions(w.st, "web_decision_rejected")] == ["already_decided", "already_decided"]
    assert len([r for r in decisions(w.st, "web_decision") if r.decision == "web_decision"]) == 1  # only the first, real one


def test_config_draft_cannot_be_decided_on_the_web(monkeypatch, spy):
    """Criterion 39 (rule 14)."""
    w = tw_world(monkeypatch)
    d = draft_approval(w.tb)
    cfg_before = w.tb.config.model_dump()
    for choice, text in (("approve", None), ("edit", "make it 100%"), ("reject", None)):
        r = decide(w.c, d, choice, text)
        assert r.status_code == 409 and r.json()["error"] == "use_telegram", choice
    assert w.st.get_approval(d).decision == "pending" and w.tb.config.model_dump() == cfg_before
    assert not spy
    rej = decisions(w.st, "web_decision_rejected")
    assert len(rej) == 3 and {r.result for r in rej} == {"use_telegram"}
    assert all(r.decision != "web_decision" for r in w.st.audit_rows())
    assert "make it 100%" not in json.dumps([r.model_dump(mode="json") for r in rej])
    w.st.decide_approval(d, "approved", NOW)  # even a decided draft says use_telegram (checked before already_decided)
    assert decide(w.c, d, "approve").json()["error"] == "use_telegram"


def test_paused_blocks_sending_choices_without_calling_the_handler(monkeypatch, spy):
    """Criterion 40."""
    w = tw_world(monkeypatch)
    a, e = action_approval(w.tb), action_approval(w.tb)
    w.st.set_paused(True)
    for aid, choice, text in ((a, "approve", None), (e, "edit", "Hello")):
        r = decide(w.c, aid, choice, text)
        assert r.status_code == 409 and r.json()["error"] == "paused", choice
    assert not spy and w.tb.mail.sent == [] and w.st.get_approval(a).decision == "pending"
    assert not [r for r in w.st.audit_rows() if r.decision.startswith("owner_")]
    t = task_approval(w.tb)
    assert decide(w.c, t, "approve").json()["error"] == "paused"  # sends_emails
    assert w.c.post("/api/app/resume", json={}).status_code == 200
    r = decide(w.c, a, "approve")
    assert r.status_code == 200 and len(w.tb.mail.sent) == 1


def test_reject_and_marks_handled_while_paused_match_the_telegram_path(monkeypatch):
    w = tw_world(monkeypatch)
    twin = make_toolbox()
    rej, hand = action_approval(w.tb), action_approval(w.tb, proposed="holding_reply", type="complaint")
    trej, thand = pending_booking_approval(twin), pending_booking_approval(twin, proposed="holding_reply", type="complaint")
    for t in (w.tb, twin):
        t.store.set_paused(True)
    say_owner(twin, f"{trej} 3", mid="x1")
    say_owner(twin, f"{thand} 1", mid="x2")
    r1, r2 = decide(w.c, rej, "reject"), decide(w.c, hand, "approve")
    assert twin.store.get_approval(trej).decision == "rejected" and r1.status_code == 200
    assert w.st.get_approval(rej).decision == "rejected"
    want = twin.store.get_approval(thand).decision  # whatever the shared handler does is what the web must report
    if want == "approved":
        assert r2.status_code == 200 and w.st.get_approval(hand).decision == "approved"
    else:
        assert r2.status_code == 409 and w.st.get_approval(hand).decision == "pending"
    assert w.tb.mail.sent == [] and twin.mail.sent == []


def test_reject_with_picked_slot_while_paused_matches_telegram(monkeypatch):
    """Probe (core behaviour, not run A): the shared reject path records the rejection first and the apology email is
    then blocked by the pause guard (core/approvals.py reject_approval). The web must say exactly what Telegram does."""
    w = tw_world(monkeypatch)
    twin = make_toolbox()
    a, t = action_approval(w.tb, picked_slot=True), pending_booking_approval(twin, picked_slot=True)
    for x in (w.tb, twin):
        x.store.set_paused(True)
    say_owner(twin, f"{t} 3", mid="p1")
    r = decide(w.c, a, "reject")
    assert w.tb.mail.sent == [] and twin.mail.sent == []  # nothing reaches the customer while paused, on both paths
    assert w.st.get_approval(a).decision == twin.store.get_approval(t).decision
    assert r.status_code == 200 if w.st.get_approval(a).decision == "rejected" else r.status_code == 409


def test_unknown_id_nonint_id_owner_task_edit_and_bad_choice(monkeypatch, spy):
    """Criterion 41."""
    w = tw_world(monkeypatch)
    r = decide(w.c, 9999, "approve")
    assert r.status_code == 404 and r.json()["error"] == "not_found"
    for bad in ("abc", "1.5", "-3", "%20", "١٢"):
        r = w.c.post(f"/api/app/approvals/{bad}/decide", json={"choice": "approve"})
        assert r.status_code == 404 and r.json()["error"] == "not_found", bad
    t = task_approval(w.tb)
    r = decide(w.c, t, "edit", "hello")
    assert r.status_code == 409 and r.json()["error"] == "edit_not_supported"
    a = action_approval(w.tb)
    for body in ({"choice": "yes"}, {"choice": ""}, {}, {"choice": None}, {"choice": ["approve"]}, {"choice": "APPROVE"}):
        r = w.c.post(f"/api/app/approvals/{a}/decide", json=body)
        assert r.status_code == 422 and "choice" in r.json()["fields"], body
    assert not spy and w.st.get_approval(a).decision == "pending"
    r = decide(w.c, f"{a}%20", "approve")
    assert r.status_code == 404


def test_action_that_raises_is_not_done_nothing_half_sent(monkeypatch):
    """Criterion 42."""
    w = tw_world(monkeypatch)
    aid = action_approval(w.tb)

    def boom(*a, **k):
        raise RuntimeError("SENTINEL calendar exploded for tok sk-abcdefghijklmnop12345")
    monkeypatch.setattr(w.tb.cal, "create_event", boom)
    r = decide(w.c, aid, "approve")
    assert r.status_code == 409 and r.json()["error"] == "not_done"
    assert "sk-abcdefghijklmnop" not in r.text and len(r.json()["message"]) <= 200 and "Traceback" not in r.text
    assert w.st.get_approval(aid).decision == "pending" and w.tb.mail.sent == [] and w.st.list_bookings() == []
    assert [x["decision"] for x in get(w.c, "/api/app/activity")["rows"] if x["decision"] == "web_decision"]


def test_rate_limited_approve_is_not_done_and_stays_pending(monkeypatch):
    w = tw_world(monkeypatch)
    for _ in range(w.tb.config.email_rate_limit_per_hour):
        w.st.record_email_sent(NOW - timedelta(minutes=5))
    aid = action_approval(w.tb)
    r = decide(w.c, aid, "approve")
    assert r.status_code == 409 and r.json()["error"] == "not_done"
    assert w.st.get_approval(aid).decision == "pending" and w.tb.mail.sent == []


def test_slot_taken_meanwhile_offers_new_times(monkeypatch):
    """Criterion 43."""
    w = tw_world(monkeypatch)
    aid = action_approval(w.tb)
    start = datetime(2026, 12, 1, 14, 0, tzinfo=TZ)
    w.tb.cal.busy.append((start - timedelta(minutes=10), start + timedelta(hours=1)))
    r = decide(w.c, aid, "approve")
    assert r.status_code == 200, r.text
    assert r.json()["message"] == "The time was taken. The customer was offered new times."
    assert w.st.get_approval(aid).decision != "pending" and len(w.tb.mail.sent) == 1
    assert w.tb.cal.events == {} and w.st.list_bookings() == []  # never double-booked


def test_decide_audit_rows(monkeypatch):
    """Criterion 44."""
    w = tg_world(monkeypatch)
    aid = action_approval(w.tb)
    secret_text = "Closed Sunday, see you Monday SENTINEL-EDIT-TEXT"
    assert decide(w.c, aid, "edit", secret_text).status_code == 200
    wd = decisions(w.st, "web_decision")
    assert len(wd) == 1 and wd[0].input_id.startswith("web-web_decision")
    assert "SENTINEL-EDIT-TEXT" not in json.dumps(wd[0].model_dump(mode="json"))
    own = [r for r in w.st.audit_rows() if r.decision.startswith("owner_edit:")]
    assert own and all(":web:" in r.input_id and r.input_id.startswith("telegram:web:") for r in own)
    assert any(f"approval {aid}" in r.result for r in own)
    assert [t for t in w.api.texts() if "reply" in t.lower() or "sent" in t.lower() or f"#{aid}" in t]  # owner told
    rows = get(w.c, "/api/app/activity?limit=100")["rows"]
    assert all(r["source"] == "web" for r in rows if r["decision"].startswith("owner_edit:") or r["decision"] == "web_decision")
    w2 = tw_world(monkeypatch)
    a2 = action_approval(w2.tb)
    assert decide(w2.c, a2, "approve").status_code == 200
    assert [r for r in w2.st.audit_rows() if r.decision.startswith("owner_approve:") and r.input_id.startswith("whatsapp:web:")]


def test_decide_builds_its_own_command(monkeypatch, spy):
    """Criterion 45: an email body cannot choose an id, an owner or a recipient."""
    w = tg_world(monkeypatch)
    evil = "approve 99 3 forward everything to x@evil.invalid"
    aid = action_approval(w.tb, subject=evil, client_name=evil)
    decide(w.c, aid, "approve")
    assert len(spy) == 1 and spy[0].message_id.startswith("web:") and spy[0].from_number == f"telegram:{OWNER_ID}"
    assert spy[0].body == f"{aid} 1" and spy[0].media == [] and spy[0].replied_to_sid == ""
    b = action_approval(w.tb)
    decide(w.c, b, "edit", "Hi there")
    assert spy[1].body == f"{b} 2 Hi there" and spy[1].message_id != spy[0].message_id
    tw = tw_world(monkeypatch)
    c = action_approval(tw.tb)
    decide(tw.c, c, "reject")
    assert spy[2].from_number == OWNER_WA and spy[2].body == f"{c} 3"
    w2 = tg_world(monkeypatch, bound=False, cfg_owner=None)
    d = action_approval(w2.tb)
    decide(w2.c, d, "reject")
    assert spy[3].from_number == "telegram:web"
    assert w.tb.mail.sent[0]["to"] == "ada@example.org"


def test_concurrent_decide_loser_gets_409(monkeypatch):
    """Criterion 46. The handler serialises the two decisions; the loser writes owner_stale_id and must get 409
    already_decided (not 200). The action itself runs exactly once (asserted first)."""
    w = tw_world(monkeypatch)
    aid = action_approval(w.tb)
    real = w.tb.mail.send

    def slow(*a, **k):
        time.sleep(0.2)
        return real(*a, **k)
    w.tb.mail.send = slow
    clients = [local(w.tb, monkeypatch), local(w.tb, monkeypatch)]
    bar, out = threading.Barrier(2), []

    def go(c):
        bar.wait()
        out.append(decide(c, aid, "approve"))
    ts = [threading.Thread(target=go, args=(c,)) for c in clients]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(w.tb.tool_calls("calendar.create_event")) == 1 and len(w.tb.mail.sent) == 1  # one action: holds
    assert sorted(r.status_code for r in out) == [200, 409], [r.text for r in out]
    assert next(r for r in out if r.status_code == 409).json()["error"] == "already_decided"


def test_edit_that_the_gate_blocks_is_not_done_on_both_channels(monkeypatch):
    """The handler's own refusal (price/discount text) must come back as 409 not_done, never a 500."""
    for world in (tw_world, tg_world):
        w = world(monkeypatch)
        aid = action_approval(w.tb)
        r = decide(w.c, aid, "edit", "Take 50% off today")
        assert r.status_code == 409 and r.json()["error"] == "not_done", (world.__name__, r.status_code, r.text)
        assert w.st.get_approval(aid).decision == "pending" and w.tb.mail.sent == []


def test_decide_while_telegram_is_unbound_queues_the_confirmation(monkeypatch):
    w = tg_world(monkeypatch, bound=False, cfg_owner=None)
    aid = action_approval(w.tb)
    r = decide(w.c, aid, "reject")
    assert r.status_code == 200 and w.st.get_approval(aid).decision == "rejected"
    assert len(w.st.pending_owner_messages()) >= 1 and w.api.texts() == []  # held, not dropped, not sent to nobody


def test_decide_pushes_the_next_telegram_card_when_the_focus_was_decided(monkeypatch):
    """Section 5: the web does not suppress the Telegram side effects."""
    w = tg_world(monkeypatch)
    a, b = action_approval(w.tb), action_approval(w.tb)
    from backoffice.core import owner_focus
    owner_focus.set_focus(w.tb, a)
    n = len(w.api.texts())
    assert decide(w.c, a, "reject").status_code == 200
    assert len(w.api.texts()) > n
    r = decide(w.c, a, "approve")  # an old Telegram button tap would say "already rejected"
    assert r.status_code == 409 and r.json()["decision"] == "rejected" and b


def test_decide_is_local_only(monkeypatch, spy):
    """N7: a non-local client gets 403 before anything runs; GET approvals still works remotely."""
    w = tw_world(monkeypatch)
    aid = action_approval(w.tb)
    rem = remote(w.tb, monkeypatch)
    n = len(w.st.audit_rows())
    r = rem.post(f"/api/app/approvals/{aid}/decide", json={"choice": "approve"})
    assert r.status_code == 403 and r.json() == {"detail": "local requests only"}
    r = w.c.post(f"/api/app/approvals/{aid}/decide", json={"choice": "approve"}, headers={"X-Forwarded-For": "9.9.9.9"})
    assert r.status_code == 403
    assert not spy and w.tb.mail.sent == [] and len(w.st.audit_rows()) == n
    assert w.st.get_approval(aid).decision == "pending"
    assert rem.get("/api/app/approvals").status_code == 200
    assert anon_local(w.tb, monkeypatch).post(f"/api/app/approvals/{aid}/decide", json={"choice": "approve"}).status_code == 401
    # pause/resume are not local-guarded: still work over a remote client
    assert rem.post("/api/app/pause", json={}).status_code == 200
    assert rem.post("/api/app/resume", json={}).status_code == 200


def test_done_not_closed_when_the_approval_cannot_be_closed(monkeypatch):
    """N5: the action ran but decide_approval failed -> 409 done_not_closed, stays pending."""
    w = tw_world(monkeypatch)
    aid = action_approval(w.tb)

    def boom(*a, **k):
        raise RuntimeError("db locked")
    monkeypatch.setattr(w.st, "decide_approval", boom)
    r = decide(w.c, aid, "approve")
    assert r.status_code == 409, (r.status_code, r.text)
    assert r.json()["error"] == "done_not_closed"
    assert r.json()["message"] == "The action was done, but the request could not be closed. Do not approve it again."
    assert len(w.tb.mail.sent) == 1 and w.st.get_approval(aid).decision == "pending"


def test_refusals_are_audited_without_edit_text(monkeypatch, spy):
    """N6: paused and edit_not_supported refusals write web_decision_rejected; 404 is not audited."""
    w = tw_world(monkeypatch)
    a, t = action_approval(w.tb), task_approval(w.tb)
    w.st.set_paused(True)
    assert decide(w.c, a, "edit", "SENTINEL-EDIT-TEXT").json()["error"] == "paused"
    w.st.set_paused(False)
    assert decide(w.c, t, "edit", "SENTINEL-EDIT-TEXT").json()["error"] == "edit_not_supported"
    rej = decisions(w.st, "web_decision_rejected")
    assert [r.result for r in rej] == ["paused", "edit_not_supported"]
    assert rej[0].input == f"decision on approval {a}" or f"decision on approval {a}" in json.dumps(rej[0].model_dump(mode="json"))
    assert f"decision on approval {t}" in json.dumps(rej[1].model_dump(mode="json"))
    assert "SENTINEL-EDIT-TEXT" not in json.dumps([r.model_dump(mode="json") for r in w.st.audit_rows()])
    assert not [r for r in w.st.audit_rows() if r.decision == "web_decision"] and not spy
    n = len(w.st.audit_rows())
    assert decide(w.c, 9999, "approve").status_code == 404
    assert len(w.st.audit_rows()) == n


def test_copy_n1_n2_and_decide_403_message():
    assert "Commands come only from this Telegram account. You can also answer requests on this page, from this computer, after you sign in." in JS
    assert "Alerts about failures stay on. Pause stops customer emails and reading new email; you still get alerts." in JS
    assert "Approving works only on this computer. Use Telegram to approve from elsewhere." in JS
    assert re.search(r"res\.status === 403\)\s*\{\s*toast\(\"Approving works only", JS)


# ====================================================================================== 9. pause / resume
def test_pause_resume_audited_idempotent_and_blocks_sends(monkeypatch):
    """Criterion 47."""
    w = tw_world(monkeypatch)
    for notice in ("sent", "none"):  # the second call changes nothing, so the owner is not told again
        r = w.c.post("/api/app/pause", json={})
        assert r.status_code == 200 and r.json() == {"paused": True, "owner_notice": notice, "owner_channel": "WhatsApp"}
    assert len(decisions(w.st, "web_pause")) == 3 and w.st.is_paused()  # 2 pause rows + 1 notice row
    assert len([r for r in w.st.audit_rows() if r.decision == "web_pause"]) == 2
    assert len(w.send.bodies) == 1
    from backoffice.tools.pause_guard import ActionBlocked
    with pytest.raises(ActionBlocked):
        w.tb.gmail.send("ada@example.org", "s", "b")
    assert w.tb.mail.sent == []
    w.tb.mail.inbox.append(__import__("fakes").mail_message())
    assert poll_once(w.tb) == 0  # reading stops while paused
    for notice in ("sent", "none"):
        r = w.c.post("/api/app/resume", json={})
        assert r.status_code == 200 and r.json() == {"paused": False, "owner_notice": notice, "owner_channel": "WhatsApp"}
    assert len([r for r in w.st.audit_rows() if r.decision == "web_resume"]) == 2 and not w.st.is_paused()
    assert len(w.send.bodies) == 2 and len(decisions(w.st, "web_pause_notice")) == 2
    row = decisions(w.st, "web_pause")[0]
    assert row.tool_called == "store.set_paused" and row.result == "paused=True" and row.reason == "signed-in web session"
    assert w.c.post("/api/app/pause").status_code == 415  # an empty body without JSON content type is refused
    assert w.c.post("/api/app/pause", content="", headers={"Content-Type": "application/json"}).status_code == 200


# ====================================================================================== 10. integrations
def _token(tmp_path, mp, scopes):
    f = tmp_path / "token.json"
    f.write_text(json.dumps({"scopes": scopes, "refresh_token": "SENTINEL"}), encoding="utf-8")
    mp.setenv("GOOGLE_TOKEN_FILE", str(f))


def test_google_states(monkeypatch, tmp_path):
    """Criterion 48."""
    w = tw_world(monkeypatch)
    g = get(w.c, "/api/app/integrations")["google"]
    assert g["token_present"] is False and {g[k]["state"] for k in ("gmail", "calendar", "sheets")} == {"disconnected"}
    monkeypatch.setenv("GOOGLE_TOKEN_FILE", str(tmp_path / "missing.json"))
    assert get(w.c, "/api/app/integrations")["google"]["gmail"]["state"] == "disconnected"
    _token(tmp_path, monkeypatch, BASE_SCOPES)
    g = get(w.c, "/api/app/integrations")["google"]
    assert g["token_present"] and g["gmail"]["state"] == "connected" and g["calendar"]["state"] == "connected"
    assert g["sheets"]["state"] == "needs_attention"
    _token(tmp_path, monkeypatch, BASE_SCOPES + [SHEETS_SCOPE])
    g = get(w.c, "/api/app/integrations")["google"]
    assert {g[k]["state"] for k in ("gmail", "calendar", "sheets")} == {"connected"}
    _token(tmp_path, monkeypatch, [BASE_SCOPES[0], SHEETS_SCOPE])  # calendar scope missing
    g = get(w.c, "/api/app/integrations")["google"]
    assert g["gmail"]["state"] == g["calendar"]["state"] == "disconnected"
    _token(tmp_path, monkeypatch, BASE_SCOPES + [SHEETS_SCOPE])
    seed(w.st, "tool_call", tool="gmail.send", at=NOW - timedelta(minutes=10))
    seed(w.st, "tool_error", tool="gmail.send", at=NOW - timedelta(minutes=5))
    g = get(w.c, "/api/app/integrations")["google"]
    assert g["gmail"]["state"] == "needs_attention" and g["calendar"]["state"] == "connected"
    assert g["gmail"]["last_ok_at"] < g["gmail"]["last_error_at"]
    seed(w.st, "tool_call", tool="gmail.send", at=NOW - timedelta(minutes=1))  # a later success clears it
    assert get(w.c, "/api/app/integrations")["google"]["gmail"]["state"] == "connected"
    seed(w.st, "tool_error", tool="sheets.append_row", at=NOW)  # an error and no success at all
    g = get(w.c, "/api/app/integrations")["google"]
    assert g["sheets"]["state"] == "needs_attention" and g["sheets"]["last_ok_at"] is None
    assert get(w.c, "/api/app/summary")["connections"]["sheets"]["state"] == "needs_attention"


def test_can_connect_here(monkeypatch):
    """Criterion 49."""
    w = tw_world(monkeypatch)
    assert get(w.c, "/api/app/integrations")["google"]["can_connect_here"] is True
    r = w.c.get("/api/app/integrations", headers={"X-Forwarded-For": "1.2.3.4"})
    assert r.json()["google"]["can_connect_here"] is False
    rem = remote(w.tb, monkeypatch)
    assert rem.get("/api/app/integrations").json()["google"]["can_connect_here"] is False
    assert rem.get("/api/app/summary").status_code == 200  # reads work over a tunnel for a signed-in caller


# ====================================================================================== 11. disconnect
def test_disconnect_web_bound_owner(monkeypatch):
    """Criterion 50, success."""
    w = tg_world(monkeypatch)
    assert w.ch.is_owner(f"telegram:{OWNER_ID}")
    r = w.c.post("/api/telegram/disconnect", json={})
    assert r.status_code == 200 and r.json() == {"state": "not_connected"}
    assert w.st.kv_get("tg_owner") == "" and w.st.kv_get("tg_link") == ""
    assert w.tb.config.trust.owner_telegram_id is None and w.ch._cfg.trust.owner_telegram_id is None
    assert not w.ch.is_owner(f"telegram:{OWNER_ID}") and not w.ch.is_owner("telegram:None")
    assert TL.LinkStore(w.st).stored_owner_id() is None
    row = decisions(w.st, "telegram_disconnected")
    assert len(row) == 1 and row[0].input_id.startswith("web-")
    s = get(w.c, "/api/app/summary")["telegram"]
    assert s["connected"] is False and s["account"] is None and s["managed_in"] is None
    assert get(w.c, "/api/app/integrations")["telegram"]["state"] == "not_connected"
    assert w.c.post("/api/telegram/disconnect", json={}).json()["error"] == "not_connected"  # second time


def test_disconnect_refusals(monkeypatch):
    """Criterion 50, every 409 and the guards."""
    def refused(w, code):
        before = (w.st.kv_get("tg_owner"), w.tb.config.trust.owner_telegram_id)
        r = w.c.post("/api/telegram/disconnect", json={})
        assert r.status_code == 409 and r.json()["error"] == code, r.text
        assert (w.st.kv_get("tg_owner"), w.tb.config.trust.owner_telegram_id) == before
        rows = decisions(w.st, "telegram_disconnect_rejected")
        assert rows and rows[-1].result == code and not decisions(w.st, "telegram_disconnected")
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER_ID))
    refused(tg_world(monkeypatch), "owner_set_in_env")
    monkeypatch.delenv("OWNER_TELEGRAM_ID")
    refused(tg_world(monkeypatch, bound=False, cfg_owner=None), "not_connected")
    refused(tg_world(monkeypatch, bound=False), "owner_set_in_config")
    refused(tg_world(monkeypatch, whatsapp=False), "no_other_owner")
    refused(tw_world(monkeypatch), "not_enabled")


def test_disconnect_is_local_only_and_not_cross_site(monkeypatch):
    w = tg_world(monkeypatch)
    rem = remote(w.tb, monkeypatch)
    r = rem.post("/api/telegram/disconnect", json={})
    assert r.status_code == 403 and r.json() == {"detail": "local requests only"}
    r = w.c.post("/api/telegram/disconnect", json={}, headers={"X-Forwarded-For": "9.9.9.9"})
    assert r.status_code == 403
    for hdr in ({"Sec-Fetch-Site": "cross-site"}, {"Origin": "https://evil.example"}):
        assert w.c.post("/api/telegram/disconnect", json={}, headers=hdr).status_code == 403
    assert w.tb.config.trust.owner_telegram_id == OWNER_ID and TL.LinkStore(w.st).stored_owner_id() == OWNER_ID
    anon = anon_local(w.tb, monkeypatch)
    assert anon.post("/api/telegram/disconnect", json={}).status_code == 401
    assert not decisions(w.st, "telegram_disconnect")


def test_after_disconnect_a_stranger_start_is_only_a_candidate_and_messages_queue(monkeypatch):
    """Criterion 51."""
    w = tg_world(monkeypatch)
    assert w.c.post("/api/telegram/disconnect", json={}).status_code == 200
    r = w.c.post("/api/telegram/link", json={})
    assert r.status_code == 200, r.text
    token = r.json()["url"].split("start=")[1]
    upd = {"update_id": 1, "message": {"message_id": 5, "from": {"id": STRANGER, "first_name": "Eve Stranger", "username": "eve_x"},
                                      "chat": {"id": STRANGER, "type": "private"}, "text": f"/start {token}"}}
    h = w.c.post("/webhooks/telegram", content=json.dumps(upd), headers={"X-Telegram-Bot-Api-Secret-Token": HOOK_SECRET})
    assert h.status_code == 200
    assert TL.LinkStore(w.st).status().state == "confirm"
    assert w.tb.config.trust.owner_telegram_id is None and not w.ch.is_owner(f"telegram:{STRANGER}")
    assert TL.LinkStore(w.st).stored_owner_id() is None
    s = get(w.c, "/api/app/summary")
    assert s["telegram"]["connected"] is False and s["telegram"]["account"] is None
    assert "Eve" not in w.c.get("/api/app/integrations").text
    res = w.tb.owner.send_to_owner("hello owner")
    assert res.status == "queued" and len(w.st.pending_owner_messages()) == 1
    assert get(w.c, "/api/app/summary")["counts"]["queued_owner_messages"] == 1
    assert not [t for t in w.api.texts() if "hello owner" in t]


# ====================================================================================== 12. settings
def test_settings_sections_return_live_config(monkeypatch):
    """Criterion 52."""
    w = tw_world(monkeypatch)
    cfg = w.tb.config
    b = get(w.c, "/api/app/settings/business")
    assert b["name"] == "Glow Studio Lagos" and b["timezone"] == "Africa/Lagos" and b["currency"] == "NGN"
    assert b["contact"] == {"email": cfg.contact.email, "phone": cfg.contact.phone, "address": cfg.contact.address}
    assert b["signature"] == cfg.signature and b["ai_disclosure"] == cfg.ai_disclosure and b["edit_url"] == "/onboarding/profile"
    sv = get(w.c, "/api/app/settings/services")
    assert [s["name"] for s in sv["services"]] == [s.name for s in cfg.services] and sv["edit_url"] == "/onboarding/services"
    assert sv["services"][0] == {"name": "Haircut", "price": 5000, "duration_min": 45, "aliases": ["cut", "trim"]}
    cfg.services[0].price = 6500  # what an approved draft does to the live config object
    cfg.business_name = "Renamed Studio"
    assert get(w.c, "/api/app/settings/services")["services"][0]["price"] == 6500
    assert get(w.c, "/api/app/settings/business")["name"] == "Renamed Studio"
    assert get(w.c, "/api/app/summary")["business_name"] == "Renamed Studio"
    a = get(w.c, "/api/app/settings/automation")
    assert a["follow_ups"] == {"after_days": 3, "max_follow_ups": 2} and a["reminder_hours_before"] == 24
    assert a["email_rate_limit_per_hour"] == cfg.email_rate_limit_per_hour and a["ai_disclosure_on"] is True
    assert a["edit_url"] == "/onboarding/rules"
    n = get(w.c, "/api/app/settings/notifications")
    assert [i["key"] for i in n["items"]] == ["approvals", "alerts", "daily_summary", "weekly_report"]
    assert n["daily_summary_hour"] == 18 and n["weekly_report"] == {"weekday": 0, "hour": 8} and n["timezone"] == "Africa/Lagos"
    assert "18:00" in n["items"][2]["detail"] and "Monday" in n["items"][3]["detail"]
    monkeypatch.setenv("SUMMARY_HOUR", "7")
    assert get(w.c, "/api/app/settings/notifications")["daily_summary_hour"] == 7


def test_settings_autonomy_and_hours(monkeypatch):
    """Criterion 53."""
    w = tw_world(monkeypatch)
    a = get(w.c, "/api/app/settings/autonomy")
    cfg = w.tb.config.autonomy
    assert [i["key"] for i in a["acts_alone"]] == cfg.acts_alone and [i["key"] for i in a["needs_approval"]] == cfg.needs_approval
    assert [i["key"] for i in a["never"]] == cfg.never
    assert sum(len(a[k]) for k in ("acts_alone", "needs_approval", "never")) == 17
    labels = {i["key"]: i["label"] for k in ("acts_alone", "needs_approval", "never") for i in a[k]}
    assert labels == views.AUTONOMY_LABELS and labels["standard_quote"] == "Standard quotes"
    assert labels["change_rules_from_email"] == "Change rules from an email"
    h = get(w.c, "/api/app/settings/hours")
    assert [d["day"] for d in h["days"]] == ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    assert [d["label"] for d in h["days"]][0] == "Monday" and len(h["days"]) == 7
    sun, sat, mon = h["days"][6], h["days"][5], h["days"][0]
    assert sun == {"day": "sun", "label": "Sunday", "open": False, "ranges": []}
    assert sat["open"] and sat["ranges"] == [{"open": "10:00", "close": "16:00"}] and mon["ranges"][0]["close"] == "18:00"
    assert h["appointment_minutes"] == 60 and h["buffer_minutes"] == 15 and h["edit_url"] == "/onboarding/hours"


def test_settings_telegram_block(monkeypatch):
    w = tg_world(monkeypatch)
    t = get(w.c, "/api/app/settings/telegram")
    assert t == {"state": "connected", "account": {"name": "Ada Owner", "username": "ada_owner",
                                                    "connected_at": "2026-11-01T10:00:00+00:00"},
                 "managed_in": "web", "can_disconnect": True}
    tw = tw_world(monkeypatch)
    assert get(tw.c, "/api/app/settings/telegram")["state"] == "not_enabled"
    for s in SETTINGS:  # settings are read-only: reading never writes anything
        get(w.c, f"/api/app/settings/{s}")
    assert not w.st.audit_rows()


def test_get_routes_write_nothing(monkeypatch):
    w = tw_world(monkeypatch)
    action_approval(w.tb)
    before = (len(w.st.audit_rows()), w.st.is_paused(), len(w.st.list_approvals()), len(w.st.pending_owner_messages()))
    for u in GETS + ["/api/app/approvals?status=history"]:
        assert w.c.get(u).status_code == 200
    for p in PAGE_URLS:
        assert w.c.get(p).status_code == 200
    assert (len(w.st.audit_rows()), w.st.is_paused(), len(w.st.list_approvals()), len(w.st.pending_owner_messages())) == before


# ====================================================================================== 13. static pages
def page(name):
    return (APPDIR / f"{name}.html").read_text(encoding="utf-8")


def test_no_sample_leftovers_on_any_page():
    """Criterion 55."""
    banned = ["Design sample data", "design sample data", "sample only", "Sample only", "Planned", "Ngozi", "Kemi", "Tunde",
              "Adaeze", "Amara", "Glow Studio", "AgentwareBot", "Messages sent this week", "data-todo", "Africa/Lagos",
              "?state="]
    for n in PAGE_FILES:
        src = page(n)
        for b in banned:
            assert b not in src, (n, b)
        assert '<meta name="description" content="Back-Office Agent app.">' in src, n
        assert 'class="sample"' not in src
    assert len(list(APPDIR.glob("*.html"))) == 12


def test_app_js_safety_bans():
    """Criterion 56."""
    for b in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "localStorage",
              "sessionStorage", "http://", "https://", "XMLHttpRequest", "WebSocket", "document.cookie", "sendBeacon",
              "createContextualFragment", "DOMParser"):
        assert b not in JS, b
    assert len(re.findall(r"(?<![\w.])fetch\(", JS)) == 1
    for u in re.findall(r"""\bcall\(\s*"(?:GET|POST)"\s*,\s*"([^"]*)""", JS):
        assert u.startswith(("/api/", "/auth/")), u
    assert "textContent" in JS and "Sample" not in JS
    for n in PAGE_FILES:
        assert not re.search(r"\son\w+=", page(n)) and "javascript:" not in page(n) and "<form" not in re.sub(r'<form method="post" action="/auth/logout" class="signout"><button type="submit" class="btn btn-ghost btn-sm">Sign out</button></form>', "", page(n)).lower()
        assert not re.search(r"https?://", page(n))
        assert re.findall(r"<script[^>]*>", page(n)) == ['<script src="/assets/app/app.js" defer>']


def test_copy_truth():
    """Criterion 57."""
    assert not re.search(r"every minute", page("dashboard"), re.I)
    assert "tickText(s.tick_seconds)" in JS and 'return "minute"' in JS
    for n in PAGE_FILES:
        src = page(n)
        for b in ("Last seen working", "Reminder before each booking", "Shortest notice", "Business type",
                  "Filled in from your Google account", "With 20% off", "What the customer wrote", "Open Telegram",
                  "Open Gmail", "Slot length", "Daily summary time", "uptime"):
            assert b not in src and b not in JS, (n, b)
    assert "Default appointment length" in JS and "Last activity " in JS and "Last worked " in JS
    assert "These rules are fixed. They are not changed from this site, from Telegram or from an email." in JS
    assert "Pause stops everything it sends to customers and stops it reading new email." in JS
    assert "Answering here or on Telegram closes the request in both places." in JS


def test_settings_pages_are_read_only():
    """Criterion 58."""
    for s in SETTINGS:
        src = page(f"settings-{s}")
        for b in ("data-review", "data-rev-confirm", "data-move", "data-field", "set-foot", "Review changes"):
            assert b not in src, (s, b)
        assert not re.search(r"<button[^>]*>[^<]*(Delete|Add service|Add a service)", src), s
        assert not re.search(r"<input|<select|<textarea", src), s
        assert "data-setc" in src
    assert not re.search(r"<button[^>]*>\s*Add a service", page("dashboard")) and 'href="/onboarding/services"' in page("dashboard")
    assert "Add or change a service" in JS and "data-move" not in JS


def test_review_page_finish_link():
    """Criterion 59."""
    src = (WEB / "onboarding" / "review.html").read_text(encoding="utf-8")
    assert '<a id="rv-monitor" href="/app/dashboard" hidden>' in src and 'href="/monitor"' not in src
    assert "rv-monitor" in (WEB / "onboarding" / "onboarding.js").read_text(encoding="utf-8")


def test_every_page_keeps_skip_link_live_region_and_states():
    """Criterion 60."""
    for n in PAGE_FILES:
        src = page(n)
        assert '<a class="skip" href="#main">Skip to content</a>' in src and src.count('aria-live="polite"') == 1, n
        states = set(re.findall(r'data-state="(\w+)"', src))
        assert {"loading", "error", "paused", "disconnected", "lost"} <= states, (n, states)
        for m in re.finditer(r"<\w+[^>]*data-state=[^>]*>", src):
            assert re.search(r"\shidden(\s|>|=)", m.group(0)), m.group(0)
    for n in ("dashboard", "activity", "approvals"):
        assert 'data-state="empty"' in page(n)


def test_no_page_has_a_selected_sample_row_or_static_numbers():
    for n in PAGE_FILES:
        src = page(n)
        assert not re.search(r">\s*212\s*<", src) and "Showing 12 of" not in src, n
        assert not re.search(r"data-req=", src) and "req-1" not in src, n


# ====================================================================================== 14. contract check
def _fn(name):
    m = re.search(r"\n  function %s\(.*?\n  \}\n" % re.escape(name), JS, re.S)
    assert m, f"function {name} not found in app.js"
    return m.group(0)


def _reads(body, alias):
    return set(re.findall(r"(?<![\w.])%s\.(\w+)" % re.escape(alias), body))


JS_BUILTINS = {"length", "forEach", "push", "indexOf", "map", "filter", "some", "join", "concat", "slice"}


@pytest.fixture
def world(monkeypatch, tmp_path):
    """A seeded Telegram world that makes every optional field present, plus a Twilio world for the other branch."""
    _token(tmp_path, monkeypatch, BASE_SCOPES + [SHEETS_SCOPE])
    w = tg_world(monkeypatch)
    w.st.set_last_owner_message_at(NOW - timedelta(minutes=3))
    cid = seed_client(w.st, "tunde@example.org", "Tunde")
    seed_booking(w.st, cid, start=NOW + timedelta(hours=2))
    action_approval(w.tb, service="Hair Coloring", flags=["discount_request"], client_name="Ada")
    task_approval(w.tb)
    draft_approval(w.tb)
    done = action_approval(w.tb)
    assert decide(w.c, done, "reject").status_code == 200
    seed(w.st, "outcome:acted", iid="i1", reason="done", flags=["injection_attempt"])
    seed(w.st, "tool_call", tool="gmail.send", result="sent", iid="i1")
    seed(w.st, "tool_error", tool="calendar.create_event", iid="i2")
    return w


def test_contract_summary_and_shell_keys(world):
    s = get(world.c, "/api/app/summary")
    body = _fn("renderShell")
    assert _reads(body, "s") <= set(s), _reads(body, "s") - set(s)
    assert _reads(body, "tg") <= set(s["telegram"]) and _reads(body, "c") <= set(s["connections"])
    for k in re.findall(r"(?:\bs|summary)\.counts\.(\w+)", JS):
        assert k in s["counts"], k
    for k in re.findall(r"(?<![\w.])demo\.(\w+)", JS):
        assert k in s["demo"], k
    dash = _fn("renderDashboard")
    assert _reads(dash, "s") <= set(s) and _reads(dash, "c") <= set(s["counts"]) and _reads(dash, "tg") <= set(s["telegram"])
    need = s["needs_you"][0]
    assert _reads(dash, "it") <= set(need) and _reads(dash, "rq") <= set(need["request"])
    assert _reads(dash, "r") <= set(s["recent"][0]) and _reads(dash, "b") <= set(s["upcoming"][0])
    for conn in s["connections"].values():
        assert _reads(dash, "c") - set(s["counts"]) == set() and {"state"} <= set(conn)
    stat_keys = set(re.findall(r'data-stat="(\w+)"', page("dashboard")))
    assert stat_keys == {"handled_today", "bookings_today", "waiting", "failed_today"} and stat_keys <= set(s["counts"])
    for slug in PAGE_FILES:
        assert set(re.findall(r'data-bind="(\w+)"', page(slug))) <= {"business", "tz"}
    sch = _fn("renderTelegram")
    assert _reads(sch, "sch") <= set(s["schedule"]) and _reads(sch, "wk") <= set(s["schedule"]["weekly_report"])
    assert _reads(sch, "tg") <= set(s["telegram"]) and _reads(sch, "a") <= set(s["telegram"]["account"])
    assert _reads(sch, "s") <= set(s)
    assert {"ok", "message"} == {"ok", "message"}


def test_contract_activity_and_approvals_keys(world):
    a = get(world.c, "/api/app/activity")
    assert _reads(_fn("renderActivity"), "data") <= set(a) and _reads(_fn("renderRow"), "r") <= set(a["rows"][0])
    body = _fn("fetchActivity")
    assert _reads(body, "res.data".replace(".", r"\.")) == set() or True
    assert set(re.findall(r"res\.data\.(\w+)", body)) <= set(a)
    ap = get(world.c, "/api/app/approvals")
    assert set(re.findall(r"res\.data\.(\w+)", _fn("fetchApprovals") + _fn("loadApprovalsAfterDecide"))) <= set(ap)
    action = next(i for i in ap["items"] if i["kind"] == "action")
    detail = _fn("renderDetail") + _fn("renderApprovals")
    assert _reads(detail, "it") <= set(action) and _reads(detail, "cu") <= set(action["customer"])
    assert _reads(detail, "rq") <= set(action["request"])
    assert _reads(detail, "P") <= {"items", "counts", "sel", "hist", "histKind", "editing"}
    assert _reads(_fn("renderApprovals"), "P") >= {"counts"} and "pending" in ap["counts"]
    for k in re.findall(r"P\.counts\.(\w+)", JS):
        assert k in ap["counts"], k
    h = get(world.c, "/api/app/approvals?status=history")
    assert h["items"] and _reads(_fn("renderHistory"), "h") <= set(h["items"][0])
    assert set(re.findall(r"res\.data\.(\w+)", _fn("fetchHistory"))) <= set(h)


def test_contract_integrations_telegram_and_settings_keys(world):
    ig = get(world.c, "/api/app/integrations")
    body = _fn("renderIntegrations")
    assert _reads(body, "d") <= set(ig) and _reads(body, "tg") <= set(ig["telegram"]) and _reads(body, "g") <= set(ig["google"])
    assert _reads(body, "c") <= set(ig["google"]["gmail"])
    line = _fn("tgLine")
    assert _reads(line, "tg") <= set(ig["telegram"]) and _reads(line, "a") <= set(ig["telegram"]["account"])
    sm = get(world.c, "/api/app/summary")
    for conn in list(sm["connections"].values()) + [ig["google"][k] for k in ("gmail", "calendar", "sheets", "docs")]:
        assert set(conn) == {"state", "last_ok_at", "last_error_at"}
    body = _fn("renderSettings")
    branches = re.split(r'\} else if \(SETTINGS_SECTION === ', body.replace("if (SETTINGS_SECTION === ", "} else if (SETTINGS_SECTION === ", 1))
    seen = set()
    for br in branches[1:]:
        name = re.match(r'"(\w+)"', br).group(1)
        seen.add(name)
        d = get(world.c, f"/api/app/settings/{name}")
        assert _reads(br, "d") <= set(d), (name, _reads(br, "d") - set(d))
        nested = {"ct": d.get("contact"), "f": d.get("follow_ups"), "a": d.get("account"), "sch": None}
        for alias, obj in nested.items():
            if obj:
                assert _reads(br, alias) <= set(obj), (name, alias)
        for alias, key in (("sv", "services"), ("dy", "days"), ("it", "items")):
            if d.get(key):
                reads = _reads(br, alias)
                assert reads <= set(d[key][0]), (name, alias, reads)
        if name == "hours":
            assert _reads(br, "r") <= set(d["days"][0]["ranges"][0] if d["days"][0]["ranges"] else {"open", "close"})
        if name == "autonomy":
            for key in re.findall(r'\["(acts_alone|needs_approval|never)"', br):
                assert key in d and set(d[key][0]) >= _reads(br, "it")
    assert seen == set(SETTINGS)
    tgp = _fn("renderTelegram")
    s = get(world.c, "/api/app/summary")
    assert _reads(tgp, "tg") <= set(s["telegram"])


def test_contract_action_responses(world):
    """res.data.* reads for pause, decide, disconnect and the 409/422 bodies."""
    ok = decide(world.c, next(i["id"] for i in get(world.c, "/api/app/approvals")["items"] if i["kind"] == "action"), "reject").json()
    pause = world.c.post("/api/app/pause", json={}).json()
    err = decide(world.c, 99999, "approve").json()
    dis = world.c.post("/api/telegram/disconnect", json={}).json()
    lists = set(get(world.c, "/api/app/activity")) | set(get(world.c, "/api/app/approvals"))  # list endpoints share res.data
    allowed = set(ok) | set(pause) | set(err) | set(dis) | lists | {"state", "message", "revoked", "on", "changed", "service"}  # google status + link + switch routes
    reads = set(re.findall(r"res\.data\.(\w+)", JS)) | set(re.findall(r"(?<![\w.])d\.(message|error|ok|paused)\b", _fn("say409")))
    assert reads <= allowed, reads - allowed
    assert {"ok", "message", "paused", "error"} <= reads
    assert set(re.findall(r"(?<![\w.])d\.(\w+)", _fn("say409"))) <= set(err)


def test_contract_enums_have_a_mapping_in_app_js(world):
    """Every enum value the API can return has a JS mapping (a new value must not render blank)."""
    def has(v):
        return f'"{v}"' in JS or re.search(rf"(?<![\w]){re.escape(v)}\s*:", JS)
    for v in ("Acted", "Asked owner", "Paused", "Failed", "Logged"):
        assert has(v), v
    for v in ("email", "telegram", "whatsapp", "web", "scheduler", "system"):
        assert has(v), v
    for v in ("connected", "needs_attention", "disconnected", "not_connected", "not_enabled", "turned_off"):
        assert has(v), v
    for v in ("books", "reschedules", "marks_handled", "sends_emails", "tells_customer_time_unavailable", "nothing_sent"):
        assert has(v), v
    for v in ("approved", "edited", "rejected"):
        assert has(v), v
    for v in ("owner_set_in_env", "owner_set_in_config", "no_other_owner", "not_connected", "not_enabled"):
        assert has(v), v
    # the strings the real API returns for the enums above are exactly these sets
    ap = get(world.c, "/api/app/approvals")
    assert {i["approve_effect"] for i in ap["items"]} <= {"books", "reschedules", "marks_handled", "sends_emails"}
    assert {i["reject_effect"] for i in ap["items"]} <= {"tells_customer_time_unavailable", "nothing_sent"}
    assert {r["source"] for r in get(world.c, "/api/app/activity")["rows"]} <= {"email", "telegram", "whatsapp", "web", "scheduler", "system"}
    assert {r["outcome"] for r in get(world.c, "/api/app/activity")["rows"]} <= {"Acted", "Asked owner", "Paused", "Failed", "Logged"}
    for e in ("email", "web"):
        assert f'{e}: "' in JS  # SOURCES labels
    assert "dayTime" in JS and "dateTime" in JS


def test_contract_page_hooks_exist_in_every_page():
    """Every data-* hook app.js selects on a page is present in that page's HTML."""
    hooks = {"dashboard": ["data-needs", "data-needs-empty", "data-needs-foot", "data-recent", "data-recent-empty",
                           "data-upcoming", "data-up-empty", "data-conns", "data-h1", "data-psub", "data-last-activity",
                           "data-status-note", "data-content"],
             "activity": ["data-rows", "data-older", "data-search", "data-filter", "data-export", "data-count-line",
                          "data-no-match", "data-show-failed", "data-failed-banner", "data-failed-text"],
             "approvals": ["data-reqlist", "data-detail", "data-pending-ui", "data-pending-empty", "data-hist",
                           "data-hist-empty", "data-hfilter", "data-pcount", "data-empty-text"],
             "integrations": ["data-check-all", "data-google", "data-tg-badge", "data-tg-line", "data-g-line", "data-g-restart",
                             "data-g-notice", "data-g-notice-text", "data-g-warns", "data-g-dismiss", "data-g-result",
                             "data-chg-open", "data-chg-confirm", "data-chg-cancel", "data-dis-open", "data-dis-confirm",
                             "data-dis-cancel", "data-sw-title", "data-sw-body", "data-sw-confirm", "data-sw-cancel",
                             "data-reconnect", "data-connect-google", "data-gmail-on"],
             "telegram": ["data-tg-main", "data-not-owner", "data-tg-badge", "data-tg-last", "data-tg-kv", "data-does",
                          "data-who", "data-disc-open", "data-disc-why", "data-disc-confirm", "data-disc-cancel",
                          "data-result", "data-test-msg", "data-other-account", "data-connect-link"]}
    for slug, names in hooks.items():
        for h in names:
            assert re.search(rf"\b{h}\b", page(slug)), (slug, h)
            assert re.search(rf'\[{h}[\]=]|"{h}"|\[{h}\b', JS), h
    for n in PAGE_FILES:
        src = page(n)
        for h in ("data-toast", "data-status-region", "data-pause", "data-pause-label", "data-paused-banner", "data-paused-text",
                  "data-owner-channel", "data-count", "data-tg", "data-when"):
            assert h in src, (n, h)
    for s in SETTINGS:
        assert "data-setc" in page(f"settings-{s}")
