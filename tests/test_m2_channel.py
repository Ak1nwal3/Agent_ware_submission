"""M2 criterion 10 + TwilioOwnerChannel: 24h window, queue, order, redaction, media, owner match."""
from datetime import timedelta

from fakes import (AUTH_TOKEN, OWNER, PUBLIC_URL, FakeClock, FakeTwilioSend, SpyGet, load_cfg, make_twilio_toolbox,
                   owner_form, sign_twilio)

from backoffice.channels.twilio_whatsapp import TwilioOwnerChannel, compute_signature
from backoffice.store.sqlite import SqliteStore


def chan(set_window=True, clock=None):
    clock = clock or FakeClock()
    st, send, spy = SqliteStore(":memory:"), FakeTwilioSend(), SpyGet()
    if set_window:
        st.set_last_owner_message_at(clock.now())
    c = TwilioOwnerChannel(load_cfg(), st, clock, account_sid="ACx", auth_token=AUTH_TOKEN,
                           from_number="whatsapp:+14155238886", send_fn=send, http_get=spy)
    return c, st, send, spy, clock


def test_signer_matches_channel_implementation():
    form = {"From": OWNER, "Body": "hi", "MessageSid": "SM1"}
    assert sign_twilio(PUBLIC_URL + "/x", form) == compute_signature(AUTH_TOKEN, PUBLIC_URL + "/x", form)


def test_verify_signature_accepts_good_rejects_bad_and_empty():
    c = chan()[0]
    form = owner_form("hi")
    good = sign_twilio("https://u.test/w", form)
    assert c.verify_signature("https://u.test/w", form, good)
    assert not c.verify_signature("https://u.test/w", form, "")
    assert not c.verify_signature("https://u.test/w", form, good[::-1])
    assert not c.verify_signature("https://other.test/w", form, good)


def test_inside_window_sends_to_owner_only():
    c, st, send, *_ = chan()
    assert c.send_to_owner("hello").status == "sent"
    assert send.sent == [(OWNER, "hello")] and st.pending_owner_messages() == []


def test_no_owner_message_yet_queues():
    c, st, send, *_ = chan(set_window=False)
    assert c.send_to_owner("hello").status == "queued"
    assert send.sent == [] and [m.body for m in st.pending_owner_messages()] == ["hello"]


def test_25h_old_window_queues():
    clock = FakeClock()
    c, st, send, *_ = chan(clock=clock)
    clock._now += timedelta(hours=25)
    assert c.send_to_owner("late").status == "queued" and send.sent == []


def test_send_error_63016_queues_without_raising():
    c, st, send, *_ = chan()
    send.fail = True
    assert c.send_to_owner("x").status == "queued"
    assert len(st.pending_owner_messages()) == 1


def test_deliver_queue_in_order_marks_delivered_and_stops_at_first_failure():
    c, st, send, *_ = chan(set_window=False)
    for t in ("a", "b", "c"):
        c.send_to_owner(t)
    st.set_last_owner_message_at(c._clock.now())
    assert c.deliver_queue() == 3 and send.bodies == ["a", "b", "c"] and st.pending_owner_messages() == []
    send.fail = True
    c.send_to_owner("d")  # queued
    assert c.deliver_queue() == 0 and [m.body for m in st.pending_owner_messages()] == ["d"]


def test_secrets_redacted_in_sent_text():
    c, _, send, *_ = chan()
    c.send_to_owner("key sk-abcdef1234567890XYZ end")
    assert "sk-abcdef1234567890XYZ" not in send.bodies[0]


def test_media_only_from_twilio_host_is_downloaded():
    c, _, _, spy, _ = chan()
    form = owner_form("", NumMedia="2", MediaUrl0="https://evil.example/a.jpg", MediaContentType0="image/jpeg",
                      MediaUrl1="https://api.twilio.com/2010/media/1", MediaContentType1="image/jpeg")
    msg = c.parse_inbound(form)
    assert spy.urls == ["https://api.twilio.com/2010/media/1"] and len(msg.media) == 1


def test_is_owner_exact_match():
    c = chan()[0]
    assert c.is_owner(OWNER) and not c.is_owner("whatsapp:+2348000000001") and not c.is_owner("+2348000000000")
    assert not c.is_owner("")


def test_alert_through_toolbox_queues_when_window_closed():
    tb, send, _ = make_twilio_toolbox(set_window=False)
    tb.owner.send_to_owner("x")
    assert send.sent == [] and len(tb.store.pending_owner_messages()) == 1


def test_window_is_23h30():  # review B2
    for mins, expect in ((23 * 60 + 29, "sent"), (23 * 60 + 31, "queued")):
        clock = FakeClock()
        c, st, send, *_ = chan(clock=clock)
        clock._now += timedelta(minutes=mins)
        assert c.send_to_owner("x").status == expect
