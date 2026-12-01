"""Telegram bot owner channel (httpx). Env: TELEGRAM_BOT_TOKEN, TELEGRAM_WEBHOOK_SECRET, OWNER_TELEGRAM_ID.
The bot token is part of every API and file URL: it must never reach logs, audit rows or exceptions,
so every error is rebuilt from scratch (no chaining) with the token scrubbed.
CLI: python -m backoffice.channels.telegram whoami | set-webhook <public_url>"""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
import sys
from html import escape

import httpx

from ..contracts.db import OwnerQueuedMessage
from ..contracts.tools import Button, MediaItem, OwnerInbound, SendResult
from ..core.safety import redact_secrets

log = logging.getLogger("backoffice.telegram")
for _n in ("httpx", "httpcore"):  # their INFO lines contain request URLs = the bot token
    logging.getLogger(_n).setLevel(logging.WARNING)
MAX_MEDIA = 10 * 1024 * 1024
LIMIT = 4096
API = "https://api.telegram.org"
_BOLD = re.compile(r"\*([^*\n]+)\*")
# callback grammar (contracts/tools.py Button): data -> typed command
_CALLBACKS = [
    (re.compile(r"a:(\d{1,9}):([123])"), lambda m: f"{m[1]} {m[2]}"),
    (re.compile(r"s:(\d{1,9})"), lambda m: f"skip {m[1]}"),
    (re.compile(r"p:(yes|no)"), lambda m: m[1]),
    (re.compile(r"m:([a-z][a-z _-]{0,30})"), lambda m: m[1]),
]


class TelegramError(Exception):
    """Token-free error."""


def format_html(text: str) -> str:
    """Escape everything first (email text is data), then turn code-made *bold* into <b>."""
    return _BOLD.sub(r"<b>\1</b>", escape(text, quote=False))


def split_message(text: str) -> list[str]:
    """Raw-text chunks whose HTML form is <= 4096 chars, split on line boundaries."""
    chunks, cur = [], ""
    for line in text.split("\n"):
        for piece in [line[i:i + 700] for i in range(0, len(line), 700)] or [""]:  # 700*5 (&amp;) < 4096
            cand = cur + "\n" + piece if cur else piece
            if cur and len(format_html(cand)) > LIMIT:
                chunks.append(cur)
                cand = piece
            cur = cand
    chunks.append(cur)
    return [c for c in chunks if c.strip()] or [""]


def map_callback(data: str) -> str | None:
    for rx, fn in _CALLBACKS:
        m = rx.fullmatch(data or "")
        if m:
            return fn(m)
    return None


class TelegramOwnerChannel:
    def __init__(self, cfg, store, clock, *, token, secret, call_fn=None, download_fn=None):
        self._cfg, self._store, self._clock = cfg, store, clock
        self._token, self._secret = token, secret
        self._call = call_fn or self._http_call
        self._download = download_fn or self._http_download

    @classmethod
    def from_env(cls, cfg, store, clock, **kw):
        e = os.environ
        return cls(cfg, store, clock, token=e["TELEGRAM_BOT_TOKEN"], secret=e.get("TELEGRAM_WEBHOOK_SECRET", ""), **kw)

    # --- transport (injectable) ---
    def _scrub(self, s: str) -> str:
        return redact_secrets(s.replace(self._token, "***")) if self._token else redact_secrets(s)

    def _http_call(self, method: str, payload: dict) -> dict:
        try:
            r = httpx.post(f"{API}/bot{self._token}/{method}", json=payload, timeout=20)
            body = r.json()
        except Exception as e:  # httpx messages can embed the URL (token): rebuild
            raise TelegramError(f"{method}: {type(e).__name__}") from None
        if not body.get("ok"):
            raise TelegramError(f"{method}: {r.status_code} {self._scrub(str(body.get('description', '')))[:120]}")
        return body.get("result")

    def _http_download(self, file_id: str) -> tuple[bytes, str]:
        info = self._call("getFile", {"file_id": file_id})
        if int(info.get("file_size") or 0) > MAX_MEDIA:
            raise TelegramError("file too large")
        try:
            r = httpx.get(f"{API}/file/bot{self._token}/{info['file_path']}", timeout=30)
            r.raise_for_status()
        except Exception as e:
            raise TelegramError(f"download: {type(e).__name__}") from None
        return r.content, info["file_path"]

    # --- public helpers for the web link flow ---
    def call(self, method: str, payload: dict):
        """Public wrapper of the transport; always raises a token-free TelegramError."""
        try:
            return self._call(method, payload)
        except TelegramError:
            raise
        except Exception as e:
            raise TelegramError(f"{method}: {self._scrub(type(e).__name__)}") from None

    def set_owner_id(self, owner_id: int) -> None:
        self._cfg.trust.owner_telegram_id = owner_id

    # --- OwnerChannel ---
    def verify_signature(self, url: str, form: dict[str, str], signature: str) -> bool:
        if not signature or not self._secret.strip():
            return False
        return hmac.compare_digest(signature.encode(), self._secret.encode())

    def is_owner(self, from_number: str) -> bool:
        oid = self._cfg.trust.owner_telegram_id
        return oid is not None and (from_number or "").strip() == f"telegram:{oid}"

    def _send_chunks(self, chunks: list[str], buttons) -> tuple[list[str], str]:
        """Send in order; return (unsent chunks, last message id). One retry per chunk."""
        oid = self._cfg.trust.owner_telegram_id
        mid = ""
        for i, c in enumerate(chunks):
            payload = {"chat_id": oid, "text": format_html(c), "parse_mode": "HTML"}
            if buttons and i == len(chunks) - 1:
                payload["reply_markup"] = {"inline_keyboard": [[{"text": b.label, "callback_data": b.data} for b in row]
                                                               for row in buttons]}
            for attempt in range(2):
                try:
                    if oid is None:
                        raise TelegramError("owner_telegram_id not set")
                    mid = str(self._call("sendMessage", payload).get("message_id", ""))
                    break
                except Exception as e:
                    log.warning("telegram send failed: %s", self._scrub(type(e).__name__ + ": " + str(e)))
            else:
                return chunks[i:], mid
        return [], mid

    def send_to_owner(self, text: str, buttons: list[list[Button]] | None = None) -> SendResult:
        left, mid = self._send_chunks(split_message(redact_secrets(text)), buttons)
        if not left:
            return SendResult(status="sent", message_id=mid)
        try:  # only the unsent remainder is queued; a queue failure must not crash the caller
            self._store.queue_owner_message(OwnerQueuedMessage(body="\n".join(left), created_at=self._clock.now()))
        except Exception as e:
            log.warning("telegram queue failed: %s", self._scrub(type(e).__name__))
        return SendResult(status="queued")

    def deliver_queue(self) -> int:
        n = 0
        for m in self._store.pending_owner_messages():
            left, _ = self._send_chunks(split_message(m.body), None)
            if left:
                break  # keep order; remainder is retried next time (a partial may repeat, never drops)
            self._store.mark_owner_message_delivered(m.id, self._clock.now())
            n += 1
        return n

    def _media(self, file_id: str, ctype: str) -> list[MediaItem]:
        try:
            data, _ = self._download(file_id)
        except Exception as e:
            log.warning("media download failed: %s", self._scrub(type(e).__name__ + ": " + str(e)))
            return []
        return [MediaItem(content_type=ctype, data=data)] if len(data) <= MAX_MEDIA else []

    def _edit_buttons_off(self, msg: dict) -> None:
        try:
            self._call("editMessageReplyMarkup", {"chat_id": msg["chat"]["id"], "message_id": msg["message_id"],
                                                  "reply_markup": {"inline_keyboard": []}})
        except Exception as e:
            log.warning("remove buttons failed: %s", self._scrub(type(e).__name__ + ": " + str(e)))

    def parse_inbound(self, form: dict[str, str]) -> OwnerInbound:
        """Never downloads or answers for a non-owner sender (rule 9).
        Download-failed convention: an owner message with body=="" and media==[] (also stickers etc.) means
        "nothing usable arrived"; a voice/photo whose download failed looks exactly like that."""
        try:
            u = json.loads(form.get("update", ""))
        except ValueError:
            u = {}
        if not isinstance(u, dict):
            u = {}
        mid, now = f"tg:{u.get('update_id', '')}", self._clock.now()
        cq = u.get("callback_query")
        msg = (cq or {}).get("message") if cq else u.get("message")
        sender = ((cq or u.get("message") or {}).get("from")) or {}
        frm = f"telegram:{sender['id']}" if isinstance(sender.get("id"), int) else ""
        # forwarded text is third-party data, never an owner command (rule 3): treated like an unsupported update
        if (not frm or not self.is_owner(frm) or not isinstance(msg, dict)
                or (not cq and (msg.get("forward_origin") or msg.get("forward_from")))):
            return OwnerInbound(message_id=mid, from_number=frm, received_at=now)
        if cq:
            body = map_callback(cq.get("data", "")) or ""
            try:
                self._call("answerCallbackQuery", {"callback_query_id": cq.get("id", "")})
            except Exception as e:
                log.warning("answerCallbackQuery failed: %s", self._scrub(type(e).__name__))
            if body and not cq.get("data", "").startswith("s:"):  # skip leaves the card pending
                self._edit_buttons_off(msg)  # decided: card can't be tapped twice
            return OwnerInbound(message_id=mid, from_number=frm, body=body, received_at=now)
        media = []
        if isinstance(msg.get("voice"), dict) and str(msg["voice"].get("mime_type", "audio/ogg")).startswith("audio/"):
            media = self._media(msg["voice"]["file_id"], msg["voice"].get("mime_type", "audio/ogg"))
        elif msg.get("photo"):
            big = max(msg["photo"], key=lambda p: (p.get("file_size") or 0, p.get("width", 0) * p.get("height", 0)))
            media = self._media(big["file_id"], "image/jpeg")  # Telegram always re-encodes photos as JPEG
        rid = (msg.get("reply_to_message") or {}).get("message_id")
        return OwnerInbound(message_id=mid, from_number=frm, body=msg.get("text") or msg.get("caption") or "",
                            media=media, received_at=now, replied_to_sid=str(rid) if rid is not None else "")


# --- CLI ---
def _cli(argv: list[str]) -> int:
    from dotenv import load_dotenv
    load_dotenv(dotenv_path=".env")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token or len(argv) < 2 or argv[1] not in ("whoami", "set-webhook"):
        print("usage: python -m backoffice.channels.telegram whoami | set-webhook <public_url>  (needs TELEGRAM_BOT_TOKEN)")
        return 2
    ch = TelegramOwnerChannel(None, None, None, token=token, secret=os.environ.get("TELEGRAM_WEBHOOK_SECRET", ""))
    try:
        if argv[1] == "whoami":
            ups = ch._call("getUpdates", {"limit": 20, "timeout": 0})
            senders = [(u.get("message") or u.get("callback_query") or {}).get("from") for u in ups]
            senders = [s for s in senders if s]
            if not senders:
                print("No messages yet: send your bot a message first (or remove the webhook, getUpdates is off while one is set).")
                return 1
            s = senders[-1]
            print(f"id={s['id']} name={s.get('first_name', '')} {s.get('last_name', '')}".rstrip(), f"username={s.get('username', '-')}")
            return 0
        if len(argv) < 3 or not os.environ.get("TELEGRAM_WEBHOOK_SECRET"):
            print("usage: set-webhook <public_url>  (needs TELEGRAM_WEBHOOK_SECRET)")
            return 2
        url = argv[2].rstrip("/")
        url = url if url.endswith("/webhooks/telegram") else url + "/webhooks/telegram"
        ch._call("setWebhook", {"url": url, "secret_token": ch._secret, "allowed_updates": ["message", "callback_query"]})
        print(f"webhook set: {url}")
        return 0
    except Exception as e:
        print("failed:", ch._scrub(str(e)))
        return 1


if __name__ == "__main__":
    sys.exit(_cli(sys.argv))
