"""Twilio WhatsApp sandbox owner channel (plain HTTP via httpx, no twilio SDK).
Env: TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_WHATSAPP_FROM, PUBLIC_BASE_URL (used by the webhook caller)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
from datetime import timedelta

import httpx

from ..contracts.db import OwnerQueuedMessage
from ..contracts.tools import MediaItem, OwnerInbound, SendResult
from ..core.safety import redact_secrets

log = logging.getLogger("backoffice.twilio")
MAX_MEDIA = 10 * 1024 * 1024
# Twilio reports 63016 asynchronously, so close the window early to avoid silent loss at the edge.
WINDOW = timedelta(hours=23, minutes=30)
MEDIA_PREFIX = "https://api.twilio.com/"
API = "https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"


def compute_signature(token: str, url: str, form: dict[str, str]) -> str:
    data = url + "".join(k + str(form[k]) for k in sorted(form))
    return base64.b64encode(hmac.new(token.encode(), data.encode(), hashlib.sha1).digest()).decode()


class TwilioOwnerChannel:
    def __init__(self, cfg, store, clock, *, account_sid, auth_token, from_number,
                 public_base_url="", send_fn=None, http_get=None):
        self._cfg, self._store, self._clock = cfg, store, clock
        self._sid, self._token, self._from = account_sid, auth_token, from_number
        self.public_base_url = public_base_url
        self._send = send_fn or self._http_send
        self._get = http_get or self._http_get

    @classmethod
    def from_env(cls, cfg, store, clock, **kw):
        e = os.environ
        return cls(cfg, store, clock, account_sid=e["TWILIO_ACCOUNT_SID"], auth_token=e["TWILIO_AUTH_TOKEN"],
                   from_number=e.get("TWILIO_WHATSAPP_FROM", "whatsapp:+14155238886"),
                   public_base_url=e.get("PUBLIC_BASE_URL", ""), **kw)

    # --- transport (injectable) ---
    def _http_send(self, to: str, body: str) -> str:
        r = httpx.post(API.format(sid=self._sid), auth=(self._sid, self._token), timeout=15,
                       data={"From": self._from, "To": to, "Body": body})
        r.raise_for_status()
        return r.json().get("sid", "")

    def _http_get(self, url: str) -> tuple[bytes, str]:
        r = httpx.get(url, auth=(self._sid, self._token), timeout=20, follow_redirects=False)
        if r.is_redirect:  # media is served from a CDN; never forward credentials there
            r = httpx.get(r.headers["location"], timeout=20)
        r.raise_for_status()
        return r.content, r.headers.get("content-type", "")

    # --- OwnerChannel ---
    def verify_signature(self, url: str, form: dict[str, str], signature: str) -> bool:
        if not signature or not self._token:
            return False
        return hmac.compare_digest(compute_signature(self._token, url, form), signature)

    def is_owner(self, from_number: str) -> bool:
        owner = self._cfg.trust.owner_whatsapp
        return owner is not None and (from_number or "").strip() == owner

    def _try_send(self, body: str) -> str | None:
        if not self._cfg.trust.owner_whatsapp:
            return None  # no WhatsApp owner configured: nothing to send to, so queue
        for _ in range(2):  # retry once
            try:
                return self._send(self._cfg.trust.owner_whatsapp, body) or ""
            except Exception as e:  # incl. 63016 window error; message never contains credentials
                log.warning("twilio send failed: %s", redact_secrets(type(e).__name__ + ": " + str(e)))
        return None

    def _in_window(self) -> bool:
        last = self._store.last_owner_message_at()
        return last is not None and self._clock.now() - last <= WINDOW

    def send_to_owner(self, text: str, buttons=None) -> SendResult:  # buttons ignored: text keeps numbered options
        body = redact_secrets(text)[:1500]
        if self._in_window():
            mid = self._try_send(body)
            if mid is not None:
                return SendResult(status="sent", message_id=mid)
        self._store.queue_owner_message(OwnerQueuedMessage(body=body, created_at=self._clock.now()))
        return SendResult(status="queued")

    def deliver_queue(self) -> int:
        n = 0
        for m in self._store.pending_owner_messages():
            if self._try_send(m.body) is None:
                break  # keep order: stop at first failure
            self._store.mark_owner_message_delivered(m.id, self._clock.now())
            n += 1
        return n

    def parse_inbound(self, form: dict[str, str]) -> OwnerInbound:
        media = []
        for i in range(min(int(form.get("NumMedia", "0") or 0), 10)):
            url, ctype = form.get(f"MediaUrl{i}", ""), form.get(f"MediaContentType{i}", "")
            if not url.startswith(MEDIA_PREFIX) or not ctype.startswith(("audio/", "image/")):
                continue
            try:
                data, _ = self._get(url)
            except Exception as e:
                log.warning("media download failed: %s", type(e).__name__)
                continue
            if len(data) <= MAX_MEDIA:
                media.append(MediaItem(content_type=ctype, data=data))
        mid = "".join(c for c in (form.get("MessageSid") or "").strip() if c.isascii() and c.isalnum())[:64]
        rsid = "".join(c for c in (form.get("OriginalRepliedMessageSid") or "").strip() if c.isascii() and c.isalnum())[:64]
        return OwnerInbound(message_id=mid, from_number=form.get("From", ""), body=form.get("Body", ""),
                            media=media, received_at=self._clock.now(), replied_to_sid=rsid)
