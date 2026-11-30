"""Telegram owner channel (docs/plans/telegram-channel.md criteria 1-16). httpx and the Bot API are mocked."""
import json
import logging
import re
from datetime import timedelta

import httpx
import pytest
from fakes import FakeClock, NOW, booking_item, booking_script, load_cfg, make_app_client, make_toolbox, pending_booking_approval
from pydantic import ValidationError

from backoffice.channels import telegram as T
from backoffice.channels.telegram import TelegramOwnerChannel, format_html, split_message
from backoffice.contracts.config import BusinessConfig, Trust
from backoffice.contracts.tools import Button, OwnerInbound
from backoffice.core import owner_buttons as OB
from backoffice.core.owner_commands import handle_owner_message
from backoffice.core.pipeline import process_input
from backoffice.store.sqlite import SqliteStore

pytest.importorskip("multipart")
OWNER, OTHER, TOKEN, SECRET = 777, 999, "123456:SECRETTOKENabcdef", "s3cret-header"
TG = f"telegram:{OWNER}"


def tg_cfg() -> BusinessConfig:
    d = load_cfg().model_dump()
    d["trust"]["owner_whatsapp"], d["trust"]["owner_telegram_id"] = None, OWNER
    return BusinessConfig.model_validate(d)


class Api:
    """call_fn replacement: records (method, payload); fail = {method: failures left}."""

    def __init__(self):
        self.calls, self.fail, self.n = [], {}, 0

    def __call__(self, method, payload):
        self.calls.append((method, payload))
        if self.fail.get(method, 0) > 0:
            self.fail[method] -= 1
            raise T.TelegramError(f"{method} down")
        self.n += 1
        return {"message_id": 100 + self.n}

    def of(self, method):
        return [p for m, p in self.calls if m == method]


def make_ch(store=None, api=None, download=None, clock=None):
    api = api or Api()
    return TelegramOwnerChannel(tg_cfg(), store or SqliteStore(":memory:"), clock or FakeClock(), token=TOKEN,
                                secret=SECRET, call_fn=api, download_fn=download), api


def upd(update_id=1, frm=OWNER, **msg):
    return {"update": json.dumps({"update_id": update_id, "message": {"message_id": 5, "from": {"id": frm},
                                                                     "chat": {"id": frm}, **msg}})}


def cb(data, update_id=2, frm=OWNER):
    return {"update": json.dumps({"update_id": update_id, "callback_query": {
        "id": "cq1", "from": {"id": frm}, "data": data, "message": {"message_id": 9, "chat": {"id": frm}}}})}


def tg_toolbox(**kw):
    tb = make_toolbox(cfg=tg_cfg(), **kw)
    ch, api = make_ch(store=tb.store, clock=tb.clock)
    tb.owner = ch
    return tb, ch, api


def sent_texts(api):
    return [p["text"] for p in api.of("sendMessage")]


# --- 1, 2 contracts
def test_trust_needs_an_owner_identity():
    with pytest.raises(ValidationError):
        Trust()
    assert Trust(owner_whatsapp="whatsapp:+2348012345678").owner_telegram_id is None
    assert Trust(owner_telegram_id=5).owner_whatsapp is None
    with pytest.raises(ValidationError):
        Trust(owner_whatsapp="bad")


def test_button_data_limit_is_64_bytes():
    Button(label="x", data="a" * 64)
    with pytest.raises(ValidationError):
        Button(label="x", data="a" * 65)
    with pytest.raises(ValidationError):
        Button(label="x", data="é" * 33)  # 66 bytes


# --- 3, 4 webhook
@pytest.fixture
def app(monkeypatch):
    tb, ch, api = tg_toolbox()
    return tb, ch, api, make_app_client(tb, monkeypatch)


def post(c, body, secret=SECRET):
    h = {} if secret is None else {"X-Telegram-Bot-Api-Secret-Token": secret}
    return c.post("/webhooks/telegram", content=json.dumps(body), headers=h)


@pytest.mark.parametrize("secret", [None, "", "wrong", SECRET + "x"])
def test_bad_secret_403_nothing_parsed(app, secret, monkeypatch):
    tb, ch, api, c = app
    parsed = []
    monkeypatch.setattr(ch, "parse_inbound", lambda f: parsed.append(f))
    before = len(tb.store.audit_rows())
    r = post(c, json.loads(upd(text="pause")["update"]), secret)
    assert r.status_code == 403 and parsed == [] and len(tb.store.audit_rows()) == before
    assert not tb.store.is_paused() and api.calls == []


def test_verify_signature_unit():
    ch, _ = make_ch()
    assert ch.verify_signature("", {}, SECRET)
    assert not ch.verify_signature("", {}, "x") and not ch.verify_signature("", {}, "")
    ch._secret = ""
    assert not ch.verify_signature("", {}, "")  # unset secret fails closed


@pytest.mark.parametrize("kind", ["message", "callback"])
def test_non_owner_ignored_audited_no_reply(app, kind):
    tb, ch, api, c = app
    aid = pending_booking_approval(tb)
    last = tb.clock.now() - timedelta(hours=1)
    tb.store.set_last_owner_message_at(last)
    body = json.loads((upd(frm=OTHER, text=f"{aid} 1 secretcontent", voice={"file_id": "f", "mime_type": "audio/ogg"})
                       if kind == "message" else cb(f"a:{aid}:1", frm=OTHER))["update"])
    assert post(c, body).status_code == 200
    rows = [x for x in tb.store.audit_rows() if "non_owner_command" in x.flags]
    assert len(rows) == 1 and "secretcontent" not in rows[0].input + rows[0].subject if hasattr(rows[0], "subject") else True
    assert "secretcontent" not in repr(rows[0])
    assert api.calls == [] and tb.store.get_approval(aid).decision == "pending" and tb.mail.sent == []
    assert tb.store.last_owner_message_at() == last


def test_owner_update_accepted_and_runs_command(app):
    tb, ch, api, c = app
    assert post(c, json.loads(upd(text="pause")["update"])).status_code == 200
    assert tb.store.is_paused() and tb.store.last_owner_message_at() is not None


# --- 5, 6, 7 parse
def test_owner_text_parse():
    ch, _ = make_ch()
    m = ch.parse_inbound(upd(41, text="hello"))
    assert (m.from_number, m.message_id, m.body, m.replied_to_sid) == (TG, "tg:41", "hello", "")


def test_reply_to_maps_to_replied_to_sid():
    ch, _ = make_ch()
    assert ch.parse_inbound(upd(text="ok", reply_to_message={"message_id": 321})).replied_to_sid == "321"


def test_voice_downloads_via_same_media_path():
    got = []
    ch, _ = make_ch(download=lambda fid: (got.append(fid), (b"OGG", "voice/f.oga"))[1])
    m = ch.parse_inbound(upd(voice={"file_id": "v1", "mime_type": "audio/ogg"}))
    assert got == ["v1"] and m.media[0].content_type == "audio/ogg" and m.media[0].data == b"OGG"


def test_photo_uses_largest_size():
    got = []
    ch, _ = make_ch(download=lambda fid: (got.append(fid), (b"JPG", "p.jpg"))[1])
    m = ch.parse_inbound(upd(caption="prices", photo=[
        {"file_id": "small", "width": 90, "height": 90, "file_size": 1000},
        {"file_id": "big", "width": 1280, "height": 960, "file_size": 90000},
        {"file_id": "mid", "width": 320, "height": 240, "file_size": 9000}]))
    assert got == ["big"] and m.media[0].content_type == "image/jpeg" and m.body == "prices"


def test_getfile_then_download_through_httpx_mock(monkeypatch):
    calls = []

    def post_(url, json=None, timeout=None):
        calls.append(url)
        return httpx.Response(200, json={"ok": True, "result": {"file_path": "voice/a.oga", "file_size": 3}})

    def get_(url, timeout=None):
        calls.append(url)
        return httpx.Response(200, content=b"abc", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "post", post_)
    monkeypatch.setattr(httpx, "get", get_)
    ch = TelegramOwnerChannel(tg_cfg(), SqliteStore(":memory:"), FakeClock(), token=TOKEN, secret=SECRET)
    m = ch.parse_inbound(upd(voice={"file_id": "v", "mime_type": "audio/ogg"}))
    assert m.media[0].data == b"abc" and calls[0].endswith("/getFile") and "/file/bot" in calls[1]


def test_non_owner_parse_never_downloads_or_answers():
    ch, api = make_ch(download=lambda f: pytest.fail("download for non-owner"))
    m = ch.parse_inbound(upd(frm=OTHER, voice={"file_id": "v"}))
    assert m.media == [] and not ch.is_owner(m.from_number) and api.calls == []


# --- 8, 10 callbacks
@pytest.mark.parametrize("data,body", [("a:14:1", "14 1"), ("a:14:2", "14 2"), ("a:14:3", "14 3"), ("s:14", "skip 14"),
                                        ("p:yes", "yes"), ("p:no", "no"), ("m:pending", "pending"),
                                        ("m:resume", "resume")])
def test_callback_grammar(data, body):
    ch, api = make_ch()
    m = ch.parse_inbound(cb(data))
    assert m.body == body and m.from_number == TG and m.message_id == "tg:2"
    assert len(api.of("answerCallbackQuery")) == 1
    if data.startswith("s:"):  # skip leaves the card pending, so its buttons stay
        assert api.of("editMessageReplyMarkup") == []
        return
    assert len(api.of("editMessageReplyMarkup")) == 1
    assert api.of("editMessageReplyMarkup")[0]["reply_markup"] == {"inline_keyboard": []}


@pytest.mark.parametrize("data", ["", "x:1", "a:14:9", "a:1:1; rm", "m:Pending", "m:" + "a" * 40, "a:14:1\n", None])
def test_unknown_callback_is_empty_body_and_quiet(data):
    ch, api = make_ch()
    m = ch.parse_inbound(cb(data))
    assert m.body == "" and api.of("editMessageReplyMarkup") == [] and len(api.of("answerCallbackQuery")) == 1
    tb, _, _ = tg_toolbox()
    handle_owner_message(m, tb)
    assert tb.owner_fake.alerts == [] and any(r.decision == "owner_empty_ignored" for r in tb.store.audit_rows())


def test_tap_equals_typed_approval():
    (a, _, _), (b, _, _) = tg_toolbox(), tg_toolbox()
    ida, idb = pending_booking_approval(a), pending_booking_approval(b)
    ch, _ = make_ch()
    handle_owner_message(ch.parse_inbound(cb(f"a:{ida}:1")), a)
    handle_owner_message(OwnerInbound(from_number=TG, body=f"{idb} 1", received_at=NOW), b)
    assert a.store.get_approval(ida).decision == b.store.get_approval(idb).decision == "approved"
    assert len(a.mail.sent) == len(b.mail.sent) == 1 and a.mail.sent[0]["body"] == b.mail.sent[0]["body"]


# --- 9 replay
def test_replayed_update_and_double_tap_do_not_approve_twice():
    tb, ch, api = tg_toolbox()
    aid = pending_booking_approval(tb)
    for _ in range(3):
        handle_owner_message(ch.parse_inbound(cb(f"a:{aid}:1", update_id=50)), tb)
    assert len(tb.mail.sent) == 1 and len(tb.tool_calls("calendar.create_event")) == 1
    handle_owner_message(ch.parse_inbound(cb(f"a:{aid}:1", update_id=51)), tb)  # fresh tap on a decided card
    assert len(tb.mail.sent) == 1 and any(r.decision == "owner_stale_id" for r in tb.store.audit_rows())


# --- 11, 12, 13 send
def test_html_escape_and_bold():
    assert format_html("*Hi* <b>x</b> <script>&") == "<b>Hi</b> &lt;b&gt;x&lt;/b&gt; &lt;script&gt;&amp;"
    ch, api = make_ch()
    ch.send_to_owner("*Task* from <a href='http://evil'>click</a> & <b>bold</b>")
    t = api.of("sendMessage")[0]
    assert t["parse_mode"] == "HTML"
    assert t["text"] == "<b>Task</b> from &lt;a href='http://evil'&gt;click&lt;/a&gt; &amp; &lt;b&gt;bold&lt;/b&gt;"


def test_split_at_4096_in_order():
    ch, api = make_ch()
    text = "\n".join(f"line {i} " + "&" * 60 for i in range(400))
    r = ch.send_to_owner(text)
    sent = sent_texts(api)
    assert r.status == "sent" and len(sent) > 1 and all(len(s) <= 4096 for s in sent)
    got = [ln for s in sent for ln in s.replace("&amp;", "&").split("\n")]
    assert got == text.split("\n")
    assert len(split_message("x" * 10000)) >= 3 and all(len(format_html(c)) <= 4096 for c in split_message("&" * 9000))


def test_buttons_become_inline_keyboard_on_last_chunk():
    ch, api = make_ch()
    ch.send_to_owner("a\n" * 3000, OB.task(14))
    sent = api.of("sendMessage")
    assert len(sent) > 1 and all("reply_markup" not in p for p in sent[:-1])
    assert sent[-1]["reply_markup"]["inline_keyboard"] == [
        [{"text": "Approve", "callback_data": "a:14:1"}, {"text": "Edit", "callback_data": "a:14:2"}],
        [{"text": "Reject", "callback_data": "a:14:3"}, {"text": "Skip", "callback_data": "s:14"}]]


def test_send_retries_once_then_succeeds():
    ch, api = make_ch()
    api.fail["sendMessage"] = 1
    assert ch.send_to_owner("hi").status == "sent" and len(api.of("sendMessage")) == 2


def test_send_fails_twice_queues_never_raises_and_delivers_later():
    st = SqliteStore(":memory:")
    ch, api = make_ch(store=st)
    api.fail["sendMessage"] = 2
    r = ch.send_to_owner("important")
    q = st.pending_owner_messages()
    assert r.status == "queued" and len(q) == 1 and "important" in q[0].body
    assert ch.deliver_queue() == 1 and st.pending_owner_messages() == []
    assert sent_texts(api)[-1] == "important"


def test_partial_failure_queues_only_the_remainder():
    st = SqliteStore(":memory:")
    ch, api = make_ch(store=st)
    text = "\n".join(f"l{i} " + "x" * 90 for i in range(120))
    chunks = split_message(text)
    assert len(chunks) >= 3
    orig, n = api.__call__, {"sent": 0}

    def flaky(method, payload):
        if method == "sendMessage" and n["sent"] >= 1:
            raise T.TelegramError("down")
        n["sent"] += 1
        return orig(method, payload)
    ch._call = flaky
    assert ch.send_to_owner(text).status == "queued"
    assert st.pending_owner_messages()[0].body == "\n".join(chunks[1:])


def test_send_without_owner_id_queues():
    ch, api = make_ch()
    ch._cfg = load_cfg()  # whatsapp-only config
    assert ch.send_to_owner("x").status == "queued" and api.calls == []


# --- 14 token never leaks
def _boom(url, **kw):
    raise httpx.ConnectError(f"cannot reach {url}")


def test_token_never_in_exception_logs_or_audit(monkeypatch, caplog):
    monkeypatch.setattr(httpx, "post", _boom)
    monkeypatch.setattr(httpx, "get", _boom)
    tb = make_toolbox(cfg=tg_cfg())
    ch = TelegramOwnerChannel(tg_cfg(), tb.store, tb.clock, token=TOKEN, secret=SECRET)
    tb.owner = ch
    caplog.set_level(logging.DEBUG)
    with pytest.raises(T.TelegramError) as ei:
        ch._http_call("sendMessage", {})
    assert TOKEN not in str(ei.value) + repr(ei.value) and ei.value.__cause__ is None and ei.value.__suppress_context__
    assert ch.send_to_owner("hi").status == "queued"
    ch.parse_inbound(upd(voice={"file_id": "v", "mime_type": "audio/ogg"}))
    handle_owner_message(OwnerInbound(from_number=TG, body="pause", received_at=NOW), tb)
    blob = caplog.text + "".join(m.body for m in tb.store.pending_owner_messages()) + \
        "".join(repr(r) for r in tb.store.audit_rows())
    assert TOKEN not in blob and "SECRETTOKEN" not in blob


def test_download_error_scrubbed(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda url, **k: httpx.Response(
        200, json={"ok": True, "result": {"file_path": "a/b", "file_size": 1}}))
    monkeypatch.setattr(httpx, "get", _boom)
    ch = TelegramOwnerChannel(tg_cfg(), SqliteStore(":memory:"), FakeClock(), token=TOKEN, secret=SECRET)
    with pytest.raises(T.TelegramError) as ei:
        ch._http_download("fid")
    assert TOKEN not in str(ei.value) and ei.value.__cause__ is None


def test_api_error_description_scrubbed(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda url, **k: httpx.Response(401, json={"ok": False, "description": f"bad {TOKEN}"}))
    ch, _ = make_ch()
    with pytest.raises(T.TelegramError) as ei:
        ch._http_call("sendMessage", {})
    assert TOKEN not in str(ei.value)


# --- env / factory / config
def test_factory_selects_telegram_case_insensitive(monkeypatch):
    from backoffice.tools.factory import build_owner_channel
    monkeypatch.setenv("OWNER_CHANNEL", " TeLeGram ")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", SECRET)
    assert isinstance(build_owner_channel(tg_cfg(), SqliteStore(":memory:"), None), TelegramOwnerChannel)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    with pytest.raises(RuntimeError):
        build_owner_channel(tg_cfg(), SqliteStore(":memory:"), None)
    monkeypatch.setenv("OWNER_CHANNEL", "twilio")
    monkeypatch.delenv("TWILIO_ACCOUNT_SID", raising=False)
    assert not isinstance(build_owner_channel(load_cfg(), SqliteStore(":memory:"), None), TelegramOwnerChannel)


def test_owner_telegram_id_env(monkeypatch):
    from backoffice.store.config_loader import load_config
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "12345")
    assert load_config().trust.owner_telegram_id == 12345
    for bad in ("your_id_here", "", "12a"):
        monkeypatch.setenv("OWNER_TELEGRAM_ID", bad)
        assert load_config().trust.owner_telegram_id is None


# --- 15 pause
def test_pause_blocks_customer_mail_on_telegram_but_owner_reply_goes():
    tb, ch, api = tg_toolbox(script=booking_script())
    handle_owner_message(OwnerInbound(from_number=TG, body="pause", received_at=NOW), tb)
    assert tb.store.is_paused() and api.of("sendMessage")  # the pause confirmation still reaches the owner
    assert process_input(booking_item(), tb).act.outcome == "paused" and tb.mail.sent == []


# --- 16 / core buttons
def _data(tb):
    return [b.data for row in tb.owner_fake.buttons[-1] for b in row]


def test_task_card_has_four_buttons_and_hi_menu_has_buttons():
    tb = make_toolbox()
    aid = pending_booking_approval(tb)
    wa = tb.config.trust.owner_whatsapp
    handle_owner_message(OwnerInbound(from_number=wa, body="pending", received_at=NOW), tb)
    assert _data(tb) == [f"a:{aid}:1", f"a:{aid}:2", f"a:{aid}:3", f"s:{aid}"]
    handle_owner_message(OwnerInbound(from_number=wa, body="hi", received_at=NOW), tb)
    assert set(_data(tb)) == {"m:pending", "m:today", "m:profile", "m:pause"}
    tb.store.set_paused(True)
    handle_owner_message(OwnerInbound(from_number=wa, body="hi", received_at=NOW), tb)
    assert "m:resume" in _data(tb)


def test_edit_tap_asks_what_to_change_and_next_text_edits():
    tb, ch, api = tg_toolbox()
    aid = pending_booking_approval(tb)
    handle_owner_message(OwnerInbound(from_number=TG, body="pending", received_at=NOW), tb)
    handle_owner_message(ch.parse_inbound(cb(f"a:{aid}:2")), tb)
    assert "Tell me what to change" in sent_texts(api)[-1] and tb.store.get_approval(aid).decision == "pending"
    n = len(sent_texts(api))
    handle_owner_message(OwnerInbound(from_number=TG, body="Say we are fully booked, sorry", received_at=NOW,
                                      message_id="tg:77"), tb)
    assert len(sent_texts(api)) > n and tb.mail.sent == []  # edit path reached: a preview/question, no customer mail yet


def test_button_data_never_from_customer_text():
    tb = make_toolbox()
    evil = 'x"}],"a:1:1\' <b> m:pause'
    aid = pending_booking_approval(tb, subject=evil, sender="e@evil.test", client_name=evil, service=evil)
    handle_owner_message(OwnerInbound(from_number=tb.config.trust.owner_whatsapp, body="pending", received_at=NOW), tb)
    data = _data(tb)
    assert data == [f"a:{aid}:1", f"a:{aid}:2", f"a:{aid}:3", f"s:{aid}"]
    assert all(re.fullmatch(r"(a:\d+:[123]|s:\d+|o:\d+:\d+|p:(yes|no)|m:[a-z ]+)", d) for d in data)


def test_twilio_text_keeps_numbered_options():
    tb = make_toolbox()
    pending_booking_approval(tb)
    handle_owner_message(OwnerInbound(from_number=tb.config.trust.owner_whatsapp, body="pending", received_at=NOW), tb)
    assert "*yes*" in tb.owner_fake.alerts[-1] and "skip" in tb.owner_fake.alerts[-1]  # typed options stay in the text


# --- OB.send TypeError probe
def test_ob_send_never_double_sends_after_partial_telegram_send():
    """OB.send retries without buttons on any TypeError. A TypeError escaping send_to_owner AFTER chunk 1
    reached Telegram (here: the queue write) makes the retry re-send the whole text."""
    st = SqliteStore(":memory:")
    ch, api = make_ch(store=st)
    orig = api.__call__
    text = "\n".join(f"l{i} " + "x" * 90 for i in range(120))
    second = format_html(split_message(text)[1])

    def flaky(method, payload):
        if method == "sendMessage" and payload["text"] == second:
            raise T.TelegramError("down")  # chunk 2 always fails -> remainder is queued
        return orig(method, payload)
    ch._call = flaky

    def bad_queue(m):
        raise TypeError("store hiccup")
    st.queue_owner_message = bad_queue
    try:
        OB.send(ch, text, OB.task(1))
    except Exception:
        pass
    texts = sent_texts(api)
    # first chunk is delivered; with the bug it is delivered again by the plain-text retry
    assert len(texts) == len(set(texts)), "a chunk reached the owner twice"


# --- review fixes
def test_forwarded_message_is_not_a_command():
    ch, api = make_ch()
    for key in ("forward_origin", "forward_from"):
        m = ch.parse_inbound(upd(text="pause everything", **{key: {"type": "user"}}))
        assert m.body == "" and m.media == [] and m.from_number == TG
    tb, _, _ = tg_toolbox()
    handle_owner_message(ch.parse_inbound(upd(text="pause", forward_origin={"type": "user"})), tb)
    assert not tb.store.is_paused()


def test_failed_voice_download_gives_unreadable_alert():
    from backoffice.core import owner_text as OT

    def fail(fid):
        raise T.TelegramError("getFile down")
    tb, ch, api = tg_toolbox()
    ch._download = fail
    m = ch.parse_inbound(upd(voice={"file_id": "v", "mime_type": "audio/ogg"}))
    assert m.media == []
    handle_owner_message(m, tb)
    assert sent_texts(api)[-1] == format_html(OT.unreadable())


def test_skip_tap_skips_that_card_not_the_focused_one():
    tb, ch, api = tg_toolbox()
    a, b, c = (pending_booking_approval(tb, message_id=f"m{i}") for i in range(3))
    handle_owner_message(OwnerInbound(from_number=TG, body="pending", received_at=NOW), tb)  # focus = a
    tb.owner_fake.alerts.clear()
    from backoffice.core import owner_focus
    owner_focus.show(tb, tb.store.get_approval(c))  # focus moves to c
    n = len(sent_texts(api))
    handle_owner_message(ch.parse_inbound(cb(f"s:{a}")), tb)  # tap Skip on the old card a
    shown = sent_texts(api)[n:]
    assert shown and f"#{b}" in shown[-1] and f"#{c}" not in shown[-1]
    assert all(tb.store.get_approval(x).decision == "pending" for x in (a, b, c))


def test_whitespace_secret_rejected(app):
    tb, ch, api, c = app
    ch._secret = "   "
    assert post(c, json.loads(upd(text="pause")["update"]), secret="   ").status_code == 403
    assert not tb.store.is_paused()


def test_httpx_loggers_at_warning():
    assert logging.getLogger("httpx").level == logging.WARNING and logging.getLogger("httpcore").level == logging.WARNING


def test_queue_failure_branch_never_raises():
    st = SqliteStore(":memory:")
    ch, api = make_ch(store=st)
    api.fail["sendMessage"] = 9

    def bad(m):
        raise RuntimeError("db locked")
    st.queue_owner_message = bad
    r = ch.send_to_owner("x")
    assert r.status != "sent"
