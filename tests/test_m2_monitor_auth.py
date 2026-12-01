"""M2 criteria 11-12: token auth on /pause /resume /audit /monitor, CSRF, /health leaks nothing, escaping."""
import base64

import pytest
from fakes import MONITOR_TOKEN, booking_item, booking_script, make_app_client, make_twilio_toolbox, pending_booking_approval

from backoffice.contracts.db import Approval
from backoffice.core.pipeline import process_input

BEARER = {"Authorization": f"Bearer {MONITOR_TOKEN}"}
BASIC = {"Authorization": "Basic " + base64.b64encode(f"anyone:{MONITOR_TOKEN}".encode()).decode()}
ROUTES = [("get", "/audit"), ("get", "/monitor"), ("post", "/pause"), ("post", "/resume")]


@pytest.fixture
def env(monkeypatch):
    tb, send, spy = make_twilio_toolbox()
    return tb, make_app_client(tb, monkeypatch)


@pytest.mark.parametrize("verb,path", ROUTES)
def test_401_without_or_wrong_token_200_with(env, verb, path):
    tb, c = env
    f = getattr(c, verb)
    assert f(path).status_code == 401
    assert f(path, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert f(path, headers={"Authorization": "Basic " + base64.b64encode(b"u:nope").decode()}).status_code == 401
    assert not tb.store.is_paused()
    assert f(path, headers=BEARER).status_code == 200 and f(path, headers=BASIC).status_code == 200


@pytest.mark.parametrize("verb,path", ROUTES)
def test_token_unset_rejects_bearer_never_503(monkeypatch, verb, path):
    tb, send, spy = make_twilio_toolbox()
    c = make_app_client(tb, monkeypatch, monitor=None)
    assert getattr(c, verb)(path, headers=BEARER).status_code == 401
    assert getattr(c, verb)(path).status_code == 401
    assert not tb.store.is_paused()


def test_empty_token_rejects_empty_bearer(monkeypatch):
    tb, *_ = make_twilio_toolbox()
    c = make_app_client(tb, monkeypatch, monitor="")
    assert c.post("/pause", headers={"Authorization": "Bearer "}).status_code == 401
    assert not tb.store.is_paused()


@pytest.mark.parametrize("hdr", [{"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"}])
def test_cross_site_post_403_flag_unchanged(env, hdr):
    tb, c = env
    assert c.post("/pause", headers={**BEARER, **hdr}).status_code == 403
    assert not tb.store.is_paused()


def test_pause_and_resume_flip_flag(env):
    tb, c = env
    assert c.post("/pause", headers=BEARER).status_code == 200 and tb.store.is_paused()
    assert c.post("/resume", headers=BEARER).status_code == 200 and not tb.store.is_paused()


def test_health_open_and_leaks_nothing(env):
    tb, c = env
    tb.store.set_paused(True)
    r = c.get("/health")
    assert r.status_code == 200 and r.json() == {"ok": True}


def test_monitor_shows_queue_and_approvals_and_escapes(monkeypatch):
    tb, send, spy = make_twilio_toolbox(set_window=False)
    tb.owner.send_to_owner("queued alert ZZZ")
    pending_booking_approval(tb, subject="<script>alert(1)</script>")
    tb.store.add_approval(Approval(action_proposed="<script>alert(2)</script>", reason="r", created_at=tb.clock.now()))
    html = make_app_client(tb, monkeypatch).get("/monitor", headers=BEARER).text
    assert "queued alert ZZZ" in html and "window closed" in html
    assert "<script>alert(2)" not in html and "&lt;script&gt;" in html


def test_audit_has_no_secrets(env):
    tb, c = env
    tb.fake_llm.script.update(booking_script())
    process_input(booking_item(body="key sk-abcdef1234567890XYZ book me"), tb)
    assert "sk-abcdef1234567890XYZ" not in c.get("/audit", headers=BEARER).text
