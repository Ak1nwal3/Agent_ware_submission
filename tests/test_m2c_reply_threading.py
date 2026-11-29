"""GmailClient.send threading headers (mocked service, no network)."""
import base64
from email import message_from_bytes
from unittest.mock import MagicMock

from backoffice.tools.gmail import GmailClient

DISCLOSURE = "Sent by an AI assistant."


def _client(subject="Table for 4", mid="<b@x>", refs="<a@x>"):
    hdrs = [{"name": "Subject", "value": subject}, {"name": "Message-ID", "value": mid}]
    if refs:
        hdrs.append({"name": "References", "value": refs})
    svc = MagicMock()
    users = svc.users.return_value
    users.threads.return_value.get.return_value.execute.return_value = {
        "messages": [{"payload": {"headers": [{"name": "Subject", "value": "old"}]}},
                     {"payload": {"headers": hdrs}}]}
    users.messages.return_value.send.return_value.execute.return_value = {"id": "m1"}
    return GmailClient(service=svc), users


def _send(users, g, subject="Booking confirmed", thread_id="t1"):
    g.send("cust@example.com", subject, "Hi\n\n" + DISCLOSURE, thread_id=thread_id)
    body = users.messages.return_value.send.call_args.kwargs["body"]
    return message_from_bytes(base64.urlsafe_b64decode(body["raw"])), body


def test_reply_headers_and_thread():
    g, users = _client()
    msg, body = _send(users, g)
    assert msg["Subject"] == "Re: Table for 4"
    assert msg["In-Reply-To"] == "<b@x>"
    assert msg["References"] == "<a@x> <b@x>"
    assert body["threadId"] == "t1"
    assert msg["To"] == "cust@example.com"
    assert DISCLOSURE in msg.get_payload()


def test_no_double_re_prefix():
    g, users = _client(subject="RE: Table for 4")
    assert _send(users, g)[0]["Subject"] == "RE: Table for 4"


def test_empty_thread_subject_keeps_passed():
    g, users = _client(subject="")
    assert _send(users, g)[0]["Subject"] == "Booking confirmed"


def test_newline_in_subject_collapsed():
    g, users = _client(subject="Table\r\nBcc: evil@x.com")
    msg, _ = _send(users, g)
    assert msg["Bcc"] is None
    assert "\n" not in msg["Subject"] and "\r" not in msg["Subject"]
    assert msg["Subject"] == "Re: Table Bcc: evil@x.com"


def test_no_thread_id_keeps_subject_and_skips_lookup():
    g, users = _client()
    msg, body = _send(users, g, thread_id=None)
    assert msg["Subject"] == "Booking confirmed"
    assert msg["In-Reply-To"] is None
    assert "threadId" not in body
    users.threads.return_value.get.assert_not_called()
