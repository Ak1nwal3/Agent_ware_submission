<<<<<<< HEAD
"""Gmail client. No delete/trash/untrash method exists, and labels are allow-listed (rule 4)."""
from __future__ import annotations

import base64
from datetime import datetime, timezone
from email import message_from_bytes
from email.message import EmailMessage
from email.utils import parseaddr
from typing import get_args

from ..contracts.tools import Attachment, MailLabel, MailMessage

QUERY = "is:unread in:inbox -label:backoffice/done"
_ALLOWED = set(get_args(MailLabel))


def _decode(payload: bytes, charset: str | None) -> str:
    try:
        return payload.decode(charset or "utf-8")
    except (UnicodeDecodeError, LookupError):
        return payload.decode("cp1252", errors="replace")  # shortcut: cp1252 is the only fallback


class GmailClient:
    def __init__(self, service=None):
        if service is None:
            from googleapiclient.discovery import build
            from .google_auth import get_credentials
            service = build("gmail", "v1", credentials=get_credentials(), cache_discovery=False)
        self._users = service.users()
        self._labels: dict[str, str] = {}
        self._me: str | None = None

    def _my_address(self) -> str:
        if self._me is None:
            self._me = self._users.getProfile(userId="me").execute().get("emailAddress", "").lower()
        return self._me

    def list_unread(self, max_results: int = 20) -> list[MailMessage]:
        res = self._users.messages().list(userId="me", q=QUERY, maxResults=max_results).execute()
        out = []
        for ref in res.get("messages", []):
            raw = self._users.messages().get(userId="me", id=ref["id"], format="raw").execute()
            m = self._parse(ref["id"], raw)
            if m.sender.lower() != self._my_address():  # skip our own mail (loop guard)
                out.append(m)
        return out

    def _parse(self, mid: str, raw: dict) -> MailMessage:
        msg = message_from_bytes(base64.urlsafe_b64decode(raw["raw"] + "=="))
        text = html = ""
        atts: list[Attachment] = []
        for part in msg.walk():
            if part.is_multipart():
                continue
            ctype, name = part.get_content_type(), part.get_filename()
            data = part.get_payload(decode=True) or b""
            if name or ctype == "text/calendar":
                atts.append(Attachment(name=name or "invite.ics", mime=ctype, data=data))
            elif ctype == "text/plain":
                text += _decode(data, part.get_content_charset())
            elif ctype == "text/html":
                html += _decode(data, part.get_content_charset())
        ts = int(raw.get("internalDate", 0)) / 1000
        return MailMessage(
            id=mid, thread_id=raw.get("threadId", mid), sender=parseaddr(msg.get("From", ""))[1],
            to=[a for _, a in (parseaddr(x) for x in msg.get("To", "").split(",")) if a],
            subject=str(msg.get("Subject", "")), body_text=text, body_html=html, attachments=atts,
            received_at=datetime.fromtimestamp(ts, tz=timezone.utc))

    def _mime(self, to: str, subject: str, body: str, thread_id: str | None) -> EmailMessage:
        m = EmailMessage()
        m["To"], m["Subject"] = to, subject
        if thread_id:
            t = self._users.threads().get(userId="me", id=thread_id, format="metadata",
                                          metadataHeaders=["Message-ID"]).execute()
            hdrs = t["messages"][-1]["payload"]["headers"]
            mid = next((h["value"] for h in hdrs if h["name"].lower() == "message-id"), "")
            if mid:
                m["In-Reply-To"] = mid
                m["References"] = mid
        m.set_content(body)
        return m

    @staticmethod
    def _enc(m: EmailMessage) -> str:
        return base64.urlsafe_b64encode(m.as_bytes()).decode()

    def send(self, to: str, subject: str, body: str, thread_id: str | None = None) -> str:
        req = {"raw": self._enc(self._mime(to, subject, body, thread_id))}
        if thread_id:
            req["threadId"] = thread_id
        return self._users.messages().send(userId="me", body=req).execute()["id"]

    def create_draft(self, to: str, subject: str, body: str) -> str:
        msg = {"raw": self._enc(self._mime(to, subject, body, None))}
        return self._users.drafts().create(userId="me", body={"message": msg}).execute()["id"]

    def _label_id(self, name: str) -> str:
        if not self._labels:
            for l in self._users.labels().list(userId="me").execute().get("labels", []):
                self._labels[l["name"]] = l["id"]
        if name not in self._labels:
            self._labels[name] = self._users.labels().create(userId="me", body={"name": name}).execute()["id"]
        return self._labels[name]

    def add_label(self, message_id: str, label: MailLabel) -> None:
        if label not in _ALLOWED:
            raise ValueError(f"label not allowed: {label!r}")
        self._users.messages().modify(userId="me", id=message_id,
                                      body={"addLabelIds": [self._label_id(label)]}).execute()

    def mark_read(self, message_id: str) -> None:
        self._users.messages().modify(userId="me", id=message_id, body={"removeLabelIds": ["UNREAD"]}).execute()
=======
"""Placeholder Gmail client for M1.

Implements ``contracts.tools.MailClient`` with a deterministic in-memory mailbox, so the
M1 vertical slice runs end to end without OAuth or network access. The real Gmail API
client is swapped in at the ``Toolbox`` construction site once M1 is proven.

Rules enforced here:
- No delete capability at all (rule 4): there is no delete/trash method.
- ``add_label`` rejects anything outside the ``MailLabel`` allow-list (B5), including
  ``TRASH`` and ``SPAM``, at runtime as well as in the type hints.
- The mailbox is lock-protected: the FastAPI poll thread and request handlers share it.
"""
from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import datetime
from itertools import count
from typing import get_args

from ..contracts.tools import MailLabel, MailMessage

_ALLOWED_LABELS = frozenset(get_args(MailLabel))


class InMemoryMailClient:
    """A recording ``MailClient``. Seeding helpers are for tests/demo, not part of the Protocol."""

    def __init__(self, now: Callable[[], datetime] = datetime.now, sender: str = "me@business.example") -> None:
        self._now = now
        self._sender = sender
        self._lock = threading.RLock()
        self._inbox: dict[str, MailMessage] = {}
        self._read: set[str] = set()
        self._labels: dict[str, set[str]] = {}
        self._sent: list[MailMessage] = []
        self._drafts: list[dict[str, str]] = []
        self._ids = count(1)

    # ---- seeding / inspection (not part of MailClient) --------------------------------
    def add_inbound(self, message: MailMessage) -> None:
        """Put a message in the inbox; ``list_unread`` will return it until marked read."""
        with self._lock:
            self._inbox[message.id] = message

    @property
    def sent(self) -> list[MailMessage]:
        """Everything this client has sent, oldest first (for audit/monitor/tests)."""
        with self._lock:
            return list(self._sent)

    @property
    def drafts(self) -> list[dict[str, str]]:
        with self._lock:
            return [dict(d) for d in self._drafts]

    def labels_for(self, message_id: str) -> set[str]:
        with self._lock:
            return set(self._labels.get(message_id, set()))

    # ---- MailClient -------------------------------------------------------------------
    def list_unread(self, max_results: int = 20) -> list[MailMessage]:
        if max_results <= 0:
            return []
        with self._lock:
            unread = [m for mid, m in self._inbox.items() if mid not in self._read]
        return unread[:max_results]

    def send(self, to: str, subject: str, body: str, thread_id: str | None = None) -> str:
        with self._lock:
            message_id = f"sent-{next(self._ids)}"
            self._sent.append(MailMessage(
                id=message_id,
                thread_id=thread_id or message_id,
                sender=self._sender,
                to=[to],
                subject=subject,
                body_text=body,
                received_at=self._now(),
            ))
            return message_id

    def add_label(self, message_id: str, label: MailLabel) -> None:
        if label not in _ALLOWED_LABELS:  # runtime backstop for the Literal allow-list (B5)
            raise ValueError(f"label not allowed: {label!r}")
        with self._lock:
            if message_id not in self._inbox:
                raise KeyError(f"unknown message: {message_id}")
            self._labels.setdefault(message_id, set()).add(label)

    def mark_read(self, message_id: str) -> None:
        with self._lock:
            self._read.add(message_id)

    def create_draft(self, to: str, subject: str, body: str) -> str:
        with self._lock:
            draft_id = f"draft-{next(self._ids)}"
            self._drafts.append({"id": draft_id, "to": to, "subject": subject, "body": body})
            return draft_id
>>>>>>> ca2eb7e (messages)
