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
            from .google_auth import BASE_SCOPES, get_credentials
            service = build("gmail", "v1", credentials=get_credentials(BASE_SCOPES), cache_discovery=False)
        self._users = service.users()
        self._labels: dict[str, str] = {}
        self._me: str | None = None

    def _my_address(self) -> str:
        if self._me is None:
            self._me = self._users.getProfile(userId="me").execute().get("emailAddress", "").lower()
        return self._me

    def account_address(self) -> str:
        """Lowercased address of the signed-in mailbox (cached per client object)."""
        return self._my_address()

    def list_unread(self, max_results: int = 20) -> list[MailMessage]:
        res = self._users.messages().list(userId="me", q=QUERY, maxResults=max_results).execute()
        out = []
        for ref in res.get("messages", []):
            raw = self._users.messages().get(userId="me", id=ref["id"], format="raw").execute()
            m = self._parse(ref["id"], raw)
            if m.sender.lower() != self._my_address():  # skip our own mail (loop guard)
                out.append(m)
        return out

    def get_thread(self, thread_id: str, limit: int = 6) -> list[MailMessage]:
        t = self._users.threads().get(userId="me", id=thread_id, format="minimal").execute()
        out = []
        for ref in t.get("messages", [])[-limit:]:  # API returns oldest first
            raw = self._users.messages().get(userId="me", id=ref["id"], format="raw").execute()
            m = self._parse(ref["id"], raw)
            m.from_me = m.sender.lower() == self._my_address()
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
                                          metadataHeaders=["Message-ID", "Subject", "References"]).execute()
            hdrs = t["messages"][-1]["payload"]["headers"]
            h = lambda n: " ".join(next((x["value"] for x in hdrs if x["name"].lower() == n), "").split())
            mid, subj = h("message-id"), h("subject")
            if subj:  # customer's Gmail only threads on a matching subject
                del m["Subject"]
                m["Subject"] = subj if subj.lower().startswith("re:") else "Re: " + subj
            if mid:
                m["In-Reply-To"] = mid
                m["References"] = (h("references") + " " + mid).strip()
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
