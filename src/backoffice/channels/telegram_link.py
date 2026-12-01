"""Telegram owner-link: a one-time token/code the web page shows, a stranger's /start that only records a
candidate, and a confirm step on the signed-in web page (rule 9, 13, 14). Token and code are stored HASHED
only (Store.kv "tg_link"); the bound owner lives in kv "tg_owner". No FastAPI, no network except
channel.call. Security timers use the wall clock on purpose (demo mode must not shorten them)."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel

LINK_TTL_SECONDS = 600
MAX_FAILS = 10
LinkState = Literal["none", "waiting", "confirm", "connected", "expired", "used", "blocked", "unreachable"]

_LINK_KEY, _OWNER_KEY = "tg_link", "tg_owner"
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
_START_RX = re.compile(r"/start(?:@[A-Za-z0-9_]{1,64})?\s+([A-Za-z0-9_-]{1,64})")
_CODE_RX = re.compile(r"([A-Za-z0-9]{3}-[A-Za-z0-9]{3})")
_BOT_RX = re.compile(r"[A-Za-z0-9_]{3,64}")
_USER_RX = re.compile(r"[A-Za-z0-9_]{0,32}")
_TERMINAL = ("connected", "expired", "used", "blocked", "unreachable")
_LOCK = threading.Lock()  # one lock for every read-modify-write (webhook thread vs web route)

TEST_TEXT = "Test message from your Back-Office Agent. Telegram is connected."
GREET_TEXT = "Connected. This chat now controls your Back-Office Agent. Approvals will arrive here."


class LinkError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class NewLink(BaseModel):
    token: str
    code: str
    url: str
    bot: str
    expires_in: int


class Candidate(BaseModel):
    telegram_id: int
    chat_id: int
    first_name: str
    username: str


class StartRequest(BaseModel):
    telegram_id: int
    chat_id: int
    first_name: str
    username: str
    payload: str
    is_code: bool


class StartOutcome(BaseModel):
    recorded: bool
    reason: str = ""


class LinkStatus(BaseModel):
    state: LinkState
    reason: str = ""
    expires_in: int | None = None
    candidate: Candidate | None = None
    owner: dict | None = None


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _clean_name(v) -> str:
    if not isinstance(v, str):
        return ""
    return "".join(c for c in v if unicodedata.category(c)[0] != "C")[:64]


def parse_start(update: dict) -> StartRequest | None:
    """A StartRequest only for a plain private /start <token> or a typed code from a human sender."""
    try:
        msg = update.get("message") if isinstance(update, dict) else None
        if not isinstance(msg, dict):
            return None
        chat, frm = msg.get("chat"), msg.get("from")
        if not isinstance(chat, dict) or not isinstance(frm, dict) or chat.get("type") != "private":
            return None
        if not _is_int(frm.get("id")) or not _is_int(chat.get("id")) or frm.get("is_bot") is True:
            return None
        if "forward_origin" in msg or "forward_from" in msg:
            return None
        text = msg.get("text")
        if not isinstance(text, str) or len(text) > 100:
            return None
        m = _START_RX.fullmatch(text)
        if m:
            payload, is_code = m.group(1), False
        else:
            m = _CODE_RX.fullmatch(text)
            if not m:
                return None
            payload, is_code = m.group(1).upper(), True
        uname = frm.get("username")
        uname = uname if isinstance(uname, str) and _USER_RX.fullmatch(uname) else ""
        return StartRequest(telegram_id=frm["id"], chat_id=chat["id"], first_name=_clean_name(frm.get("first_name")),
                            username=uname, payload=payload, is_code=is_code)
    except Exception:
        return None


def get_bot_username(channel) -> str:
    try:
        res = channel.call("getMe", {})
        name = res.get("username") if isinstance(res, dict) else None
    except Exception:
        raise LinkError("unreachable") from None
    if not isinstance(name, str) or not _BOT_RX.fullmatch(name):
        raise LinkError("unreachable")
    return name


def send_plain(channel, chat_id: int, text: str) -> bool:
    try:
        channel.call("sendMessage", {"chat_id": chat_id, "text": text})
        return True
    except Exception:
        return False


def _send_mapped(channel, chat_id: int, text: str) -> Literal["ok", "blocked", "unreachable"]:
    try:
        channel.call("sendMessage", {"chat_id": chat_id, "text": text})
        return "ok"
    except Exception as e:
        msg = str(e).lower()
        return "blocked" if ("403" in msg or "blocked" in msg) else "unreachable"


def send_test_message(channel, chat_id: int) -> Literal["ok", "blocked", "unreachable"]:
    return _send_mapped(channel, chat_id, TEST_TEXT)


def greet(channel, chat_id: int) -> Literal["ok", "blocked", "unreachable"]:
    return _send_mapped(channel, chat_id, GREET_TEXT)


def _h(value: str) -> str:
    return hashlib.sha256(b"tglink:" + value.encode()).hexdigest()


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_iso(s) -> datetime | None:
    try:
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


class LinkStore:
    def __init__(self, store, now_fn=None):
        self._s = store
        self._now = now_fn or (lambda: datetime.now(timezone.utc))

    # --- raw records (bad JSON = absent) ---
    def _load(self, key: str) -> dict | None:
        try:
            raw = self._s.kv_get(key)
            d = json.loads(raw) if raw else None
        except Exception:
            return None
        return d if isinstance(d, dict) else None

    def _save(self, key: str, rec: dict) -> None:
        self._s.kv_set(key, json.dumps(rec))

    def _expired(self, rec: dict) -> bool:
        exp = _parse_iso(rec.get("expires_at"))
        return exp is None or self._now() > exp

    def _expire_if_due(self, rec: dict) -> bool:
        """Persist expiry for a live record past its time. Call under the lock."""
        if rec.get("state") in ("waiting", "confirm") and self._expired(rec):
            rec["state"], rec["candidate"] = "expired", None
            self._save(_LINK_KEY, rec)
            return True
        return False

    def _cand(self, rec: dict) -> Candidate | None:
        try:
            c = rec.get("candidate")
            return Candidate(**{k: c[k] for k in ("telegram_id", "chat_id", "first_name", "username")}) if c else None
        except Exception:
            return None

    # --- API ---
    def create(self, bot_username: str) -> NewLink:
        token = secrets.token_urlsafe(7)
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
        code = f"{code[:3]}-{code[3:]}"
        now = self._now()
        rec = {"v": 1, "state": "waiting", "reason": "", "token_hash": _h(token), "code_hash": _h(code),
               "created_at": _iso(now), "expires_at": _iso(now + timedelta(seconds=LINK_TTL_SECONDS)),
               "fails": 0, "candidate": None}
        with _LOCK:
            self._save(_LINK_KEY, rec)
        return NewLink(token=token, code=code, url=f"https://t.me/{bot_username}?start={token}",
                       bot=bot_username, expires_in=LINK_TTL_SECONDS)

    def mark_unreachable(self) -> None:
        with _LOCK:
            self._save(_LINK_KEY, {"v": 1, "state": "unreachable", "reason": "", "candidate": None})

    def _owner_info(self) -> dict | None:
        o = self._load(_OWNER_KEY)
        if not o or not _is_int(o.get("telegram_id")):
            return None
        return {"name": str(o.get("first_name", "")), "username": str(o.get("username", "")),
                "connected_at": str(o.get("connected_at", ""))}

    def status(self) -> LinkStatus:
        with _LOCK:
            rec = self._load(_LINK_KEY)
            if rec:
                self._expire_if_due(rec)
        state = rec.get("state") if rec else None
        if state not in ("waiting", "confirm", "connected", "expired", "used", "blocked", "unreachable"):
            return LinkStatus(state="none", owner=self._owner_info())
        out = LinkStatus(state=state, reason=str(rec.get("reason") or ""))
        if state in ("waiting", "confirm"):
            exp = _parse_iso(rec.get("expires_at"))
            out.expires_in = max(0, int((exp - self._now()).total_seconds())) if exp else 0
        if state == "confirm":
            out.candidate = self._cand(rec)
        if state in _TERMINAL:
            out.owner = self._owner_info()
        return out

    def record_start(self, req: StartRequest) -> StartOutcome:
        with _LOCK:
            rec = self._load(_LINK_KEY)
            if not rec:
                return StartOutcome(recorded=False, reason="no_link")
            state = rec.get("state")
            if state in ("waiting", "confirm") and self._expire_if_due(rec):
                return StartOutcome(recorded=False, reason="expired")
            if state != "waiting":
                why = {"expired": "expired", "used": "used", "confirm": "used", "connected": "used"}.get(state, "not_waiting")
                return StartOutcome(recorded=False, reason=why)
            # both comparisons always run (no early exit)
            tok_ok = hmac.compare_digest(_h(req.payload), str(rec.get("token_hash", "")))
            code_ok = hmac.compare_digest(_h(req.payload.upper()), str(rec.get("code_hash", "")))
            if not (tok_ok or code_ok):
                rec["fails"] = int(rec.get("fails", 0)) + 1
                if rec["fails"] >= MAX_FAILS:
                    rec["state"], rec["reason"] = "expired", "locked"
                    self._save(_LINK_KEY, rec)
                    return StartOutcome(recorded=False, reason="locked")
                self._save(_LINK_KEY, rec)
                return StartOutcome(recorded=False, reason="no_match")
            rec["state"] = "confirm"
            rec["candidate"] = {"telegram_id": req.telegram_id, "chat_id": req.chat_id,
                                "first_name": req.first_name, "username": req.username,
                                "seen_at": _iso(self._now())}
            self._save(_LINK_KEY, rec)
            return StartOutcome(recorded=True)

    def confirm_candidate(self) -> Candidate:
        with _LOCK:
            rec = self._load(_LINK_KEY)
            if not rec or rec.get("state") != "confirm":
                raise LinkError("nothing_to_confirm")
            if self._expire_if_due(rec):
                raise LinkError("expired")
            cand = self._cand(rec)
            if cand is None:
                raise LinkError("nothing_to_confirm")
            return cand

    def commit_bind(self, cand: Candidate) -> int | None:
        with _LOCK:
            # Re-check under the lock: the greeting may have taken a while (cancel, new link, expiry).
            rec = self._load(_LINK_KEY)
            if not rec or rec.get("state") != "confirm" or self._expired(rec):
                raise LinkError("nothing_to_confirm")
            stored = self._cand(rec)
            if stored is None or stored.telegram_id != cand.telegram_id:
                raise LinkError("nothing_to_confirm")
            previous = self.stored_owner_id()
            self._save(_OWNER_KEY, {"v": 1, "telegram_id": cand.telegram_id, "chat_id": cand.chat_id,
                                    "first_name": cand.first_name, "username": cand.username,
                                    "connected_at": _iso(self._now())})
            rec["state"], rec["reason"], rec["candidate"] = "connected", "", None
            self._save(_LINK_KEY, rec)
            return previous

    def cancel(self) -> None:
        with _LOCK:
            rec = self._load(_LINK_KEY) or {"v": 1}
            rec["state"], rec["reason"], rec["candidate"] = "used", "unconfirmed", None
            self._save(_LINK_KEY, rec)

    def fail_delivery(self, state: Literal["blocked", "unreachable"]) -> None:
        if state not in ("blocked", "unreachable"):
            raise ValueError("state")
        with _LOCK:
            rec = self._load(_LINK_KEY) or {"v": 1}
            rec["state"], rec["candidate"] = state, None
            self._save(_LINK_KEY, rec)

    def stored_owner_id(self) -> int | None:
        o = self._load(_OWNER_KEY)
        return o["telegram_id"] if o and _is_int(o.get("telegram_id")) else None
