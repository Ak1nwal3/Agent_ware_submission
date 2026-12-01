"""Website pause/resume tells the owner on the owner channel (add-on plan). Everything mocked; no live APIs."""
import re

import pytest
from fakes import make_toolbox, make_twilio_toolbox, MONITOR_TOKEN
from fastapi.testclient import TestClient

import backoffice.app as appmod
from backoffice.contracts.tools import OwnerInbound, SendResult
from backoffice.core import owner_text
from backoffice.core.owner_commands import handle_owner_message
from test_app_live import (APPDIR, BEARER, BOT_TOKEN, HTML, HOOK_SECRET, JS, local, tg_world, tw_world)  # noqa: F401

pytest.importorskip("multipart")
PREFIX = "From the website:\n"
ENVS = ["GOOGLE_TOKEN_FILE", "OWNER_TELEGRAM_ID", "OWNER_CHANNEL", "TELEGRAM_BOT_TOKEN", "OWNER_WHATSAPP"]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ENVS:
        monkeypatch.delenv(k, raising=False)


def notices(st):
    return [r for r in st.audit_rows() if r.decision == "web_pause_notice"]


def say_owner(tb, text, mid):
    handle_owner_message(OwnerInbound(message_id=mid, from_number=tb.config.trust.owner_whatsapp, body=text,
                                      received_at=tb.clock.now()), tb)


@pytest.mark.parametrize("path,paused,text", [("pause", True, owner_text.paused), ("resume", False, owner_text.resumed)])
def test_change_sends_one_message_and_one_audit_row(monkeypatch, path, paused, text):
    w = tw_world(monkeypatch)
    if not paused:
        w.st.set_paused(True)
    r = w.c.post(f"/api/app/{path}", json={})
    assert r.status_code == 200 and r.json() == {"paused": paused, "owner_notice": "sent", "owner_channel": "WhatsApp"}
    assert w.st.is_paused() is paused
    assert len(w.send.bodies) == 1 and w.send.bodies[0].startswith(PREFIX)
    assert w.send.bodies[0] == PREFIX + text()
    rows = notices(w.st)
    assert len(rows) == 1 and rows[0].result == "sent" and rows[0].tool_called == "owner.send_to_owner"


def test_repeat_without_change_sends_nothing(monkeypatch):
    w = tw_world(monkeypatch)
    assert w.c.post("/api/app/resume", json={}).json() == {"paused": False, "owner_notice": "none", "owner_channel": "WhatsApp"}
    assert w.send.bodies == [] and notices(w.st) == []
    assert w.c.post("/api/app/pause", json={}).json()["owner_notice"] == "sent"
    assert w.c.post("/api/app/pause", json={}).json() == {"paused": True, "owner_notice": "none", "owner_channel": "WhatsApp"}
    assert len(w.send.bodies) == 1 and len(notices(w.st)) == 1
    assert w.c.post("/api/app/resume", json={}).json()["owner_notice"] == "sent"
    assert w.c.post("/api/app/resume", json={}).json()["owner_notice"] == "none"
    assert len(w.send.bodies) == 2 and len(notices(w.st)) == 2


def test_old_routes_send_the_notice(monkeypatch):
    w = tw_world(monkeypatch)
    r = w.c.post("/pause", headers=BEARER)
    assert r.status_code == 200 and r.json() == {"paused": True, "owner_notice": "sent", "owner_channel": "WhatsApp"}
    r = w.c.post("/resume", headers={**BEARER, **HTML})  # browser form: redirect, notice still goes out
    assert r.status_code == 303 and r.headers["location"] == "/monitor" and not w.st.is_paused()
    assert [b[:len(PREFIX)] for b in w.send.bodies] == [PREFIX, PREFIX]
    assert w.send.bodies[0].endswith(owner_text.paused()) and w.send.bodies[1].endswith(owner_text.resumed())
    assert len(notices(w.st)) == 2
    # no change -> nothing more, on both routes
    assert w.c.post("/resume", headers=BEARER).json() == {"paused": False, "owner_notice": "none", "owner_channel": "WhatsApp"}
    assert w.c.post("/resume", headers={**BEARER, **HTML}).status_code == 303
    assert len(w.send.bodies) == 2


@pytest.mark.parametrize("route,hdr", [("/api/app/pause", {}), ("/pause", BEARER)])
def test_send_failure_keeps_pause_and_returns_200(monkeypatch, route, hdr):
    w = tw_world(monkeypatch)

    def boom(text, buttons=None):
        raise RuntimeError("network down")
    monkeypatch.setattr(w.tb.owner, "send_to_owner", boom)
    r = w.c.post(route, json={}, headers=hdr) if route.startswith("/api") else w.c.post(route, headers=hdr)
    assert r.status_code == 200 and r.json() == {"paused": True, "owner_notice": "failed", "owner_channel": "WhatsApp"}
    assert w.st.is_paused()
    rows = notices(w.st)
    assert len(rows) == 1 and rows[0].result == "failed"
    assert "network down" not in rows[0].model_dump_json()


def test_queued_result_reports_queued(monkeypatch):
    w = tw_world(monkeypatch)
    monkeypatch.setattr(w.tb.owner, "send_to_owner", lambda text, buttons=None: SendResult(status="queued"))
    r = w.c.post("/api/app/pause", json={})
    assert r.json() == {"paused": True, "owner_notice": "queued", "owner_channel": "WhatsApp"}
    assert [x.result for x in notices(w.st)] == ["queued"]


def test_closed_24h_window_queues_for_real(monkeypatch):
    w = tw_world(monkeypatch)
    w.st.set_last_owner_message_at(w.tb.clock.now().replace(year=2020))
    r = w.c.post("/api/app/pause", json={})
    assert r.json() == {"paused": True, "owner_notice": "queued", "owner_channel": "WhatsApp"} and w.send.bodies == []
    assert w.st.is_paused()


def test_pause_by_telegram_text_sends_no_website_notice(monkeypatch):
    w = tw_world(monkeypatch)
    say_owner(w.tb, "pause", "m1")
    say_owner(w.tb, "resume", "m2")
    assert w.st.is_paused() is False
    assert not [b for b in w.send.bodies if "From the website" in b]
    assert notices(w.st) == []
    assert w.send.bodies  # the normal confirmations still go out


def test_works_with_telegram_channel(monkeypatch):
    monkeypatch.setenv("OWNER_CHANNEL", "telegram")
    w = tg_world(monkeypatch)
    assert w.c.post("/api/app/pause", json={}).json() == {"paused": True, "owner_notice": "sent", "owner_channel": "Telegram"}
    assert w.c.post("/api/app/resume", json={}).json() == {"paused": False, "owner_notice": "sent", "owner_channel": "Telegram"}
    texts = w.api.texts()
    assert len(texts) == 2 and all("From the website" in t for t in texts)
    assert len(notices(w.st)) == 2


def test_no_secrets_and_nothing_to_customers(monkeypatch):
    w = tw_world(monkeypatch)
    w.c.post("/api/app/pause", json={})
    w.c.post("/api/app/resume", json={})
    blob = " ".join(w.send.bodies) + " ".join(r.model_dump_json() for r in w.st.audit_rows())
    for secret in (MONITOR_TOKEN, "test-token", "ACtest", BOT_TOKEN, HOOK_SECRET):
        assert secret not in blob
    assert w.tb.mail.sent == []  # the notice goes to the owner channel only, never to a customer
    assert [r.result for r in notices(w.st)] == ["sent", "sent"]  # status word only


def test_app_js_toasts_use_textcontent_only():
    assert 'toast(ch + " was told.")' in JS
    assert 'toast("The " + ch + " message is waiting to be delivered.")' in JS
    assert '"The agent is paused, but the " + ch + " message could not be sent."' in JS
    assert '"The agent has resumed, but the " + ch + " message could not be sent."' in JS
    assert 'res.data.owner_channel === "WhatsApp" ? "WhatsApp" : "Telegram"' in JS
    assert "ntc === \"sent\"" in JS and "ntc === \"queued\"" in JS
    assert 'ntc === "none"' not in JS  # none -> no toast
    assert "innerHTML" not in JS and "insertAdjacentHTML" not in JS and "document.write" not in JS
    assert re.search(r"function toast\(text\)\s*\{[^}]*t\.textContent = text", JS, re.S)
