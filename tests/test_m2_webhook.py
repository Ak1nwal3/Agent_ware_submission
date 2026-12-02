"""M2 criteria 1-3, 4 (webhook retry), 10, 14: /webhooks/twilio/whatsapp. Needs backoffice.app (runtime-builder)."""
from datetime import timedelta

import pytest
from fakes import (WEBHOOK_PATH, make_app_client, make_twilio_toolbox, owner_form, pending_booking_approval,
                   post_signed)

pytest.importorskip("multipart")
OTHER = "whatsapp:+2348999999999"


@pytest.fixture
def env(monkeypatch):
    tb, send, spy = make_twilio_toolbox()
    return tb, send, spy, make_app_client(tb, monkeypatch)


def snap(tb):
    return (len(tb.store.audit_rows()), tb.store.last_owner_message_at(), tb.store.is_paused())


@pytest.mark.parametrize("how", ["missing", "wrong", "other_url", "testserver_url", "monitor_token"])
def test_bad_signature_403_no_side_effects(env, how):
    tb, send, spy, c = env
    form = owner_form("pause", NumMedia="1", MediaUrl0="https://api.twilio.com/m", MediaContentType0="image/jpeg")
    before = snap(tb)
    if how == "missing":
        r = post_signed(c, form, sig=None)
    elif how == "wrong":
        r = post_signed(c, form, sig="AAAA")
    elif how == "other_url":
        r = post_signed(c, form, url="https://other.example.test" + WEBHOOK_PATH)
    elif how == "testserver_url":
        r = post_signed(c, form, url="http://testserver" + WEBHOOK_PATH)
    else:
        r = post_signed(c, form, sig="test-monitor")
    assert r.status_code == 403
    assert spy.urls == [] and send.sent == [] and snap(tb) == before


def test_monitor_bearer_does_not_replace_signature(env):
    tb, send, spy, c = env
    r = c.post(WEBHOOK_PATH, data=owner_form("pause"), headers={"Authorization": "Bearer test-monitor"})
    assert r.status_code == 403 and not tb.store.is_paused()


def test_non_owner_ignored_and_audited_no_command_run(env):
    tb, send, spy, c = env
    aid = pending_booking_approval(tb)
    last = tb.clock.now() - timedelta(hours=1)
    tb.store.set_last_owner_message_at(last)
    for body in ("pause", f"{aid} 1"):
        r = post_signed(c, owner_form(body, from_=OTHER, NumMedia="1", MediaUrl0="https://api.twilio.com/m",
                                      MediaContentType0="audio/ogg"))
        assert r.status_code == 200
    assert not tb.store.is_paused() and tb.store.get_approval(aid).decision == "pending"
    assert send.sent == [] and tb.mail.sent == [] and spy.urls == []
    assert tb.store.last_owner_message_at() == last
    rows = [x for x in tb.store.audit_rows() if "non_owner_command" in x.flags]
    assert len(rows) == 2 and all("pause" not in x.input for x in rows)


def test_unsigned_non_owner_is_403_and_not_audited(env):
    tb, send, spy, c = env
    r = post_signed(c, owner_form("pause", from_=OTHER), sig=None)
    assert r.status_code == 403 and not any("non_owner_command" in x.flags for x in tb.store.audit_rows())


@pytest.mark.parametrize("missing", ["PUBLIC_BASE_URL", "TWILIO_AUTH_TOKEN"])
def test_missing_env_503_never_skips_check(monkeypatch, missing):
    tb, send, spy = make_twilio_toolbox()
    c = make_app_client(tb, monkeypatch, **{"public_url" if missing == "PUBLIC_BASE_URL" else "auth": None})
    assert post_signed(c, owner_form("pause")).status_code == 503 and not tb.store.is_paused()
    assert post_signed(c, owner_form("pause"), sig=None).status_code in (403, 503)


def test_owner_pause_via_webhook_updates_window_and_replies(env):
    tb, send, spy, c = env
    tb.store.set_last_owner_message_at(tb.clock.now() - timedelta(hours=30))
    r = post_signed(c, owner_form("pause"))
    assert r.status_code == 200 and tb.store.is_paused()
    assert tb.store.last_owner_message_at() == tb.clock.now()
    assert any("stopped" in b for b in send.bodies)


def test_duplicate_delivery_sends_one_customer_email(env):
    tb, send, spy, c = env
    aid = pending_booking_approval(tb)
    f = owner_form(f"{aid} 1")
    assert post_signed(c, f).status_code == 200 and post_signed(c, f).status_code == 200
    assert len(tb.mail.sent) == 1  # exec-p2: the same message id is dropped by the message claim
    # a NEW message (new id) asking again still gets the "already approved" answer, no second effect
    assert post_signed(c, owner_form(f"{aid} 1", sid="SM2")).status_code == 200
    assert len(tb.mail.sent) == 1 and any("already approved" in b for b in send.bodies)


def test_queue_delivered_before_command_in_order(monkeypatch):
    tb, send, spy = make_twilio_toolbox(set_window=False)
    for t in ("alert one", "alert two"):
        tb.owner.send_to_owner(t)
    assert send.sent == [] and len(tb.store.pending_owner_messages()) == 2
    c = make_app_client(tb, monkeypatch)
    post_signed(c, owner_form("hi"))
    assert send.bodies[:2] == ["alert one", "alert two"] and "Hi, I am" in send.bodies[2]
    assert tb.store.pending_owner_messages() == []
