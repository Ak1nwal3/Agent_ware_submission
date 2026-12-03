"""FastAPI app + CLI. Run from repo root: PYTHONPATH=src;. python -m backoffice.app --once|--loop"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from .store.sqlite import SqliteStore

_store: SqliteStore | None = None


def get_store() -> SqliteStore:
    global _store
    if _store is None:
        _store = SqliteStore()
    return _store


app = FastAPI(title="AI Back-Office Agent")
WEBHOOK_PATH = "/webhooks/twilio/whatsapp"
_tools = None


def get_toolbox():
    global _tools
    if _tools is None:
        _tools = build_toolbox()
    return _tools


def _web_scope(tools):
    """Proof for a signed-in web action (D1: minted only in this file). Call only inside a route that already passed
    _authorize; the caller runs execute() inside the returned scope."""
    from .core import proof as P
    return P.scope(P.accept(tools, P.mint_proof("web", P.WEB_SUBJECT)))


SESSION_COOKIE = "bo_session"
SESSION_MAX_AGE = 43200
# App pages. File names come from these tuples, never from the request.
APP_SLUGS = ("dashboard", "activity", "approvals", "integrations", "telegram")
APP_SETTINGS = ("business", "services", "hours", "automation", "autonomy", "notifications", "telegram")
NEXT_ALLOWED = (("/monitor", "/onboarding", "/app")
                + tuple(f"/app/{s}" for s in APP_SLUGS) + tuple(f"/app/settings/{s}" for s in APP_SETTINGS))


_key_lock = threading.Lock()


def _session_key() -> str:
    """Random per-install signing key, created once in the store. Never printed or returned."""
    st = get_store()
    with _key_lock:
        key = st.kv_get("session_key")
        if not key:
            key = secrets.token_hex(32)
            st.kv_set("session_key", key)
    return key


def _sig(key: str, ts: str) -> str:
    return hmac.new(key.encode(), ("session:" + ts).encode(), hashlib.sha256).hexdigest()


def _make_session(key: str | None = None) -> str:
    ts = str(int(time.time()))  # wall clock on purpose: demo mode must not shorten a session
    return f"{ts}.{_sig(key or _session_key(), ts)}"


def _valid_session(request: Request, key: str | None = None) -> bool:
    try:
        raw = request.cookies.get(SESSION_COOKIE, "")
        parts = raw.split(".")
        if len(parts) != 2 or not parts[0].isascii() or not parts[0].isdigit():
            return False
        ts, sig = parts
        if not hmac.compare_digest(sig.encode(), _sig(key or _session_key(), ts).encode()):
            return False
        age = time.time() - int(ts)
        return -60 <= age <= SESSION_MAX_AGE
    except Exception:
        return False


def _cross_site(request: Request) -> bool:
    origin = request.headers.get("origin")
    return (request.headers.get("sec-fetch-site") == "cross-site"
            or bool(origin and urlparse(origin).netloc != request.headers.get("host", "")))


def _authorize(request: Request, redirect_to: str | None = None, challenge: bool = True) -> None:
    token = os.environ.get("MONITOR_TOKEN", "")  # optional: script access by Bearer/Basic only
    if request.method not in ("GET", "HEAD", "OPTIONS") and _cross_site(request):
        raise HTTPException(403, "cross-site request rejected")
    got = ""
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        got = auth[7:].strip()
    elif auth.lower().startswith("basic "):
        try:
            got = base64.b64decode(auth[6:]).decode().partition(":")[2]
        except Exception:
            got = ""
    if (token and got and hmac.compare_digest(got.encode(), token.encode())) or _valid_session(request):
        return
    if redirect_to and not auth and "text/html" in request.headers.get("accept", ""):
        raise HTTPException(303, "sign in", headers={"Location": redirect_to})
    raise HTTPException(401, "unauthorized",
                        headers={"WWW-Authenticate": 'Basic realm="monitor"'} if challenge else None)


def require_token(request: Request) -> None:
    """Signed session cookie, or MONITOR_TOKEN via Bearer/Basic when it is set (scripts);
    rejects cross-site POSTs. Browsers asking for HTML on /monitor are redirected to /signin."""
    _authorize(request, "/signin" if request.url.path == "/monitor" and request.method == "GET" else None)


def _is_local_request(request: Request) -> bool:
    if not request.client or request.client.host not in ("127.0.0.1", "::1"):
        return False
    host = request.headers.get("host", "")
    hostname = host[1:host.index("]")] if host.startswith("[") and "]" in host else host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if hostname not in ("localhost", "127.0.0.1", "::1"):
        return False
    return not any(h in request.headers for h in ("x-forwarded-for", "x-forwarded-host", "forwarded"))


def require_local_session(request: Request) -> None:
    if request.method == "POST" and _cross_site(request):
        raise HTTPException(403, "cross-site request rejected")
    if not _is_local_request(request):
        raise HTTPException(403, "local requests only")
    _authorize(request, "/signin", challenge=False)


MAX_API_BODY = 65536


class BadJsonBody(Exception):
    """A POST/PUT body that is not JSON. Answered as 422 invalid on every /api route."""


@app.exception_handler(BadJsonBody)
async def _bad_json(request: Request, exc: BadJsonBody):
    return JSONResponse({"error": "invalid", "message": "Check the highlighted fields.",
                         "fields": {"_": "Send a JSON object."}}, status_code=422)


async def _api_checks(request: Request, local: bool) -> None:
    """Session (no browser Basic prompt), optional local-only, JSON content type and a body cap."""
    _authorize(request, None, challenge=False)
    if local and not _is_local_request(request):
        raise HTTPException(403, "local requests only")
    if request.method in ("POST", "PUT"):
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise HTTPException(415, "send application/json")
        try:
            if int(request.headers.get("content-length", "0") or 0) > MAX_API_BODY:
                raise HTTPException(413, "body too large")
        except ValueError:
            raise HTTPException(400, "bad content-length") from None
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_API_BODY:
                raise HTTPException(413, "body too large")
        request._body = body  # lets the route read it again
        if body.strip():
            try:
                json.loads(body)
            except (ValueError, UnicodeDecodeError):
                raise BadJsonBody() from None


async def require_api_session(request: Request) -> None:
    await _api_checks(request, local=False)


async def require_api_local_session(request: Request) -> None:
    await _api_checks(request, local=True)


def require_page_session(request: Request) -> None:
    _authorize(request, "/signin?next=/onboarding")


def require_app_page_session(request: Request) -> None:
    path = request.url.path
    _authorize(request, f"/signin?next={path}" if path in NEXT_ALLOWED else "/signin?next=/app/dashboard")


@app.middleware("http")
async def _api_no_store(request: Request, call_next):
    resp = await call_next(request)
    if request.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def _safe_next(value: object) -> str:
    return value if isinstance(value, str) and value in NEXT_ALLOWED else "/monitor"


_SIGNIN_COOKIE = "bo_signin"
_SIGNIN_TTL = 600
_nonces: dict[str, float] = {}  # nonce -> expiry (wall clock); single use
_nonce_lock = threading.Lock()


def _signin_guard(request: Request) -> None:
    if request.method == "POST" and _cross_site(request):
        raise HTTPException(403, "cross-site request rejected")
    if not _is_local_request(request):
        raise HTTPException(403, "local requests only")


def _nonce_ok(nonce: str) -> bool:
    now = time.time()
    with _nonce_lock:
        for n in [n for n, exp in _nonces.items() if exp < now]:
            del _nonces[n]
        return bool(nonce) and nonce in _nonces


def _signin_audit(state: str, reason: str) -> None:
    try:
        _audit_web(get_toolbox(), "web_signin", "google.signin", state, reason, subject="sign in")
    except Exception:
        pass


@app.post("/auth/google/signin", include_in_schema=False)
def auth_google_signin(request: Request):
    _signin_guard(request)
    from .tools import google_auth
    snap = google_auth.signin_in_background((get_store().kv_get("owner_google_email") or "").strip().lower() or None)
    nonce = secrets.token_urlsafe(32)
    with _nonce_lock:
        _nonces[nonce] = time.time() + _SIGNIN_TTL
    _signin_audit(str(snap.get("state", "")), "sign-in started from the local page")
    resp = JSONResponse({"state": snap.get("state", "pending"), "message": snap.get("message", "")}, status_code=202)
    resp.set_cookie(_SIGNIN_COOKIE, nonce, max_age=_SIGNIN_TTL, path="/", httponly=True, samesite="strict",
                    secure=request.url.scheme == "https")
    return resp


@app.get("/auth/google/signin/status", include_in_schema=False)
def auth_google_signin_status(request: Request, next: str = ""):
    _signin_guard(request)
    nonce = request.cookies.get(_SIGNIN_COOKIE, "")
    if not _nonce_ok(nonce):
        raise HTTPException(403, "no sign-in in progress")
    from .tools import google_auth
    snap = google_auth.signin_status()
    state, message = str(snap.get("state", "idle")), str(snap.get("message", ""))
    out = {"state": state, "message": message}
    if state == "signed_in":
        st = get_store()
        email = str(snap.get("email") or "").strip().lower()
        owner = (st.kv_get("owner_google_email") or "").strip().lower()
        if not email:
            out = {"state": "error", "message": message}
        elif owner and email != owner:
            out = {"state": "wrong_account", "message": message}  # double check; google_auth already refuses
        else:
            if not owner:
                st.kv_set("owner_google_email", email)
            with _nonce_lock:
                _nonces.pop(nonce, None)
            resp = JSONResponse({"state": "signed_in", "message": message, "next": _safe_next(next)})
            resp.set_cookie(SESSION_COOKIE, _make_session(), max_age=SESSION_MAX_AGE, path="/",
                            httponly=True, samesite="strict", secure=request.url.scheme == "https")
            resp.delete_cookie(_SIGNIN_COOKIE, path="/")
            google_auth.signin_reset()
            _signin_audit("signed_in", "owner signed in with Google" + ("" if owner else " (claimed ownership)"))
            return resp
    if state in ("signed_in", "wrong_account", "partial", "cancelled", "error"):
        google_auth.signin_reset()
        _signin_audit(out["state"], "sign-in did not complete")
    return out


@app.post("/auth/logout", include_in_schema=False)
def auth_logout(request: Request):
    if _cross_site(request):
        raise HTTPException(403, "cross-site request rejected")
    resp = RedirectResponse("/signin", status_code=303)
    resp.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="strict",
                       secure=request.url.scheme == "https")
    return resp


@app.post("/auth/google/connect", include_in_schema=False, dependencies=[Depends(require_local_session)])
async def auth_google_connect(request: Request):
    from .tools import google_auth
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    reconnect = False
    if ctype == "application/json":  # only an explicit JSON {"reconnect": true} forces a new consent
        body = await _json_body(request)
        reconnect = isinstance(body, dict) and body.get("reconnect") is True
    if reconnect:
        snap = google_auth.reconnect_in_background()
        try:
            _audit_web(get_toolbox(), "google_reconnect_started", "google.reconnect", snap.get("state", ""),
                       "signed-in local web page", subject="reconnect Google")
        except Exception:
            pass  # the audit is best effort; the consent has already started
        return JSONResponse(snap, status_code=202)
    snap = google_auth.connect_in_background()  # unchanged: no arguments
    if "text/html" in request.headers.get("accept", ""):
        return RedirectResponse("/signup#status", status_code=303)
    return JSONResponse(snap, status_code=202)


@app.get("/auth/google/status", include_in_schema=False, dependencies=[Depends(require_local_session)])
def auth_google_status():
    from .tools import google_auth
    return google_auth.connect_status()


@app.get("/health")
def health():
    return {"ok": True}  # no state leaked on the open endpoint


@app.get("/audit", dependencies=[Depends(require_token)])
def audit():
    return [r.model_dump(mode="json") for r in get_store().audit_rows()[-50:]]


def _notify_owner_pause(tools, paused: bool, changed: bool) -> str:
    """Tell the owner on Telegram that the website changed the pause state. Never raises, never undoes the pause."""
    if not changed:
        return "none"
    try:
        from .core import owner_text
        from .core.executor import notify_owner
        body = owner_text.paused() if paused else owner_text.resumed()
        res = notify_owner(tools, "From the website:\n" + body, origin="web", swallow=True)
        status = getattr(res, "status", "")
        notice = status if status in ("sent", "queued") else "failed"
    except Exception:
        notice = "failed"
    _audit_web(tools, "web_pause_notice", "owner.send_to_owner", notice,
               "owner told the pause state changed from the website",
               subject="pause notice" if paused else "resume notice")
    return notice


def _switch(request: Request, paused: bool):
    st = get_store()
    changed = st.is_paused() != paused
    from .core.executor import pause as exec_pause, unwrap
    with _web_scope(get_toolbox()):
        unwrap(exec_pause(get_toolbox(), paused, origin="web"))
    try:
        notice = _notify_owner_pause(get_toolbox(), paused, changed)
    except Exception:
        notice = "failed"
    if "text/html" in request.headers.get("accept", ""):
        return RedirectResponse("/monitor", status_code=303)
    return {"paused": paused, "owner_notice": notice, "owner_channel": _channel_label()}


@app.post("/pause", dependencies=[Depends(require_token)])
def pause(request: Request):
    return _switch(request, True)


@app.post("/resume", dependencies=[Depends(require_token)])
def resume(request: Request):
    return _switch(request, False)


def _demo_badge() -> str:
    """One line on /monitor when the demo clock is on. Never crashes (fakes may have no demo)."""
    try:
        demo = getattr(getattr(get_toolbox(), "clock", None), "demo", None)
        if demo is not None and getattr(demo, "enabled", False):
            return f'<p class="demo">Demo mode: 1 day = {float(demo.minutes_per_day):g} min</p>'
    except Exception:
        pass
    return ""


@app.get("/monitor", response_class=HTMLResponse, dependencies=[Depends(require_token)])
def monitor(request: Request):
    if (_valid_session(request) and "authorization" not in request.headers
            and "text/html" in request.headers.get("accept", "")):
        return RedirectResponse("/app/dashboard", status_code=303)
    st, e = get_store(), html.escape
    badge = _demo_badge()
    paused = st.is_paused()
    appr = "".join(f"<tr><td>{a.id}</td><td>{e(a.action_proposed)}</td><td>{e(a.reason)}</td></tr>"
                   for a in st.list_approvals("pending")) or "<tr><td colspan=3>none</td></tr>"
    q = "".join(f"<li>{e(m.body)}</li>" for m in st.pending_owner_messages()) or "<li>none</li>"
    rows = "".join(f"<tr><td>{e(str(r.time))}</td><td>{e(r.decision)}</td><td>{e(r.tool_called)}</td>"
                   f"<td>{e(r.result)}</td><td>{e(r.reason)}</td><td>{e(','.join(r.flags))}</td></tr>"
                   for r in reversed(st.audit_rows()[-50:]))
    btn = "resume" if paused else "pause"
    try:
        from .monitor.views import outbox_attention
        ob = "".join(f"<tr><td>{e(r['key'])}</td><td>{e(r['kind'])}</td><td>{e(r['input_id'])}</td>"
                     f"<td>{e(r['status'])}</td><td>{e(r['step'])}</td><td>{e(r['updated_at'])}</td></tr>"
                     for r in outbox_attention(st, get_toolbox().clock.now())) or "<tr><td colspan=6>none</td></tr>"
    except Exception:
        ob = "<tr><td colspan=6>unavailable</td></tr>"
    return (f'<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=5><title>Monitor</title>'
            f'<h1>Back-office agent: {"PAUSED" if paused else "running"}</h1>'
            f'<form method=post action=/{btn}?nonce={secrets.token_hex(8)}><button>{btn.title()}</button></form>'
            f'<form method=post action=/auth/logout><button>Sign out</button></form>'
            f'{badge}'
            f'<h2>Pending approvals</h2><table border=1><tr><th>id<th>action<th>why</tr>{appr}</table>'
            f'<h2>Outbox: stuck or unconfirmed</h2><table border=1><tr><th>key<th>kind<th>input<th>state<th>step<th>updated</tr>{ob}</table>'
            f'<p>Owner channel: {_channel_label()}</p>'
            f'<h2>Queued owner messages ({_channel_label()})</h2><p>window closed or send failed: delivered when the owner next messages</p><ul>{q}</ul>'
            f'<h2>Recent audit</h2><table border=1><tr><th>time<th>decision<th>tool<th>result<th>why<th>flags</tr>{rows}</table>')


def _channel_label() -> str:
    return "Telegram" if os.environ.get("OWNER_CHANNEL", "twilio").lower() == "telegram" else "WhatsApp"


# Static pages. The landing and sign-in pages are public; /onboarding and /app need a session.
WEB_DIR = Path(__file__).parent / "monitor" / "web"


def _page(name: str) -> FileResponse:
    return FileResponse(WEB_DIR / name, media_type="text/html")


@app.get("/", include_in_schema=False)
def landing_page():
    return _page("index.html")


@app.get("/signin", include_in_schema=False)
def signin_page(next: str = ""):
    # `next` is reflected only if it is one of the fixed paths (never user text).
    body = (WEB_DIR / "signin.html").read_text(encoding="utf-8")
    nxt = next if next in NEXT_ALLOWED else ""
    return HTMLResponse(body.replace('name="next" value=""', f'name="next" value="{nxt}"'))


@app.get("/signup", include_in_schema=False)
def signup_page():
    return RedirectResponse("/signin", status_code=303)


# Onboarding pages. GET only, session required. The pages read and write only through /api/*.
# The file name comes from this tuple, never from the request.
ONBOARDING_SLUGS = ("welcome", "profile", "services", "hours", "rules", "telegram", "review")


@app.get("/onboarding", include_in_schema=False, dependencies=[Depends(require_page_session)])
def onboarding_index():
    return _page("onboarding/welcome.html")


@app.get("/onboarding/{slug}", include_in_schema=False, dependencies=[Depends(require_page_session)])
def onboarding_page(slug: str):
    if slug not in ONBOARDING_SLUGS:
        raise HTTPException(404, "not found")
    return _page(f"onboarding/{ONBOARDING_SLUGS[ONBOARDING_SLUGS.index(slug)]}.html")


# ---- Telegram link + onboarding API (JSON). The web session only STAGES values and confirms the
# Telegram account; only the owner's Approve on Telegram writes config (rule 14). ----------------
def _err(status: int, code: str, message: str = "", fields: dict | None = None) -> JSONResponse:
    body: dict = {"error": code, "message": message}
    if fields is not None:
        body["fields"] = fields
    return JSONResponse(body, status_code=status)


def _telegram(tools):
    """The owner channel when it is the Telegram one (same predicate as onboarding/web.py)."""
    owner = getattr(tools, "owner", None)
    if callable(getattr(owner, "set_owner_id", None)):
        return owner
    return None


def _link_store():
    from .channels.telegram_link import LinkStore
    return LinkStore(get_store())


def _env_owner_id() -> int | None:
    raw = os.environ.get("OWNER_TELEGRAM_ID", "").strip()
    return int(raw) if raw.lstrip("-").isdigit() else None


def _audit_web(tools, decision: str, tool: str = "", result: str = "", reason: str = "", flags=(),
               subject: str = "telegram link") -> None:
    try:
        from .contracts.pipeline import InboundItem
        from .core.audit import audit
        now = tools.clock.now()
        audit(tools, InboundItem(id=f"web-{decision}-{now.isoformat()}", source="tool_output", sender="web-session",
                                 subject=subject, received_at=now), decision, tool, result, reason, flags)
    except Exception:
        pass  # an audit failure must not break the route


async def _json_body(request: Request):
    try:
        raw = await request.body()
        return json.loads(raw) if raw.strip() else {}
    except (ValueError, UnicodeDecodeError):
        return None


def _account(info: dict | None) -> dict | None:
    if not info:
        return None
    return {"name": str(info.get("name", "")), "username": str(info.get("username", "")),
            "connected_at": str(info.get("connected_at", ""))}


def _cfg_owner_id():
    try:
        return get_toolbox().config.trust.owner_telegram_id
    except Exception:
        return None


def _link_view() -> dict:
    """Status rules from the plan, first match wins. Never holds the token or the code."""
    ls = _link_store().status()
    env = _env_owner_id()
    live = ls.state in ("waiting", "confirm")
    out = {"state": ls.state, "reason": ls.reason, "expires_in": ls.expires_in if live else None,
           "bot": None, "account": None}
    if ls.state == "confirm" and ls.candidate:
        out["account"] = {"name": ls.candidate.first_name, "username": ls.candidate.username, "connected_at": ""}
    elif env is not None and not live:
        out.update(state="connected", reason="", account={"name": "", "username": "", "connected_at": ""})
    elif ls.state == "connected" or (not live and ls.owner):
        out.update(state="connected", reason="", account=_account(ls.owner) or
                   {"name": "", "username": "", "connected_at": ""})
    elif not live and _cfg_owner_id() is not None:  # set in the yaml: managed outside the web, still connected
        out.update(state="connected", reason="", account={"name": "", "username": "", "connected_at": ""})
    return out


@app.post("/api/telegram/link", include_in_schema=False, dependencies=[Depends(require_api_local_session)])
def api_telegram_link():
    from .channels.telegram_link import LinkError, get_bot_username
    tools = get_toolbox()
    ch = _telegram(tools)
    if ch is None:
        _audit_web(tools, "telegram_link_rejected", "", "not_enabled", "Telegram is not the owner channel")
        return _err(409, "not_enabled", "Telegram is not the owner channel.")
    if _env_owner_id() is not None:
        _audit_web(tools, "telegram_link_rejected", "", "owner_set_in_env", "owner id is set in the environment file")
        return _err(409, "owner_set_in_env", "The owner is set in the environment file.")
    ls = _link_store()
    try:
        bot = get_bot_username(ch)
    except LinkError:
        ls.mark_unreachable()
        _audit_web(tools, "telegram_link_failed", "telegram.getMe", "unreachable", "bot lookup failed")
        return _err(502, "unreachable", "Could not reach Telegram.")
    new = ls.create(bot)
    _audit_web(tools, "telegram_link_created", "store.kv_set", f"expires_in={new.expires_in}",
               "owner link made; token and code are not logged")
    return {"state": "waiting", "url": new.url, "code": new.code, "bot": new.bot, "expires_in": new.expires_in}


@app.get("/api/telegram/link/status", include_in_schema=False, dependencies=[Depends(require_api_local_session)])
def api_telegram_status():
    return _link_view()


@app.post("/api/telegram/link/confirm", include_in_schema=False, dependencies=[Depends(require_api_local_session)])
async def api_telegram_confirm(request: Request):
    body = await _json_body(request)
    answer = body.get("answer") if isinstance(body, dict) else None
    if answer not in ("yes", "no"):
        return _err(422, "invalid", "Answer yes or no.", {"answer": "Answer yes or no."})
    return await run_in_threadpool(_confirm_sync, answer)  # greeting and queue delivery block on the network


def _confirm_sync(answer: str):
    from .channels.telegram_link import LinkError, greet
    tools = get_toolbox()
    ch = _telegram(tools)
    if ch is None:
        _audit_web(tools, "telegram_link_confirm_rejected", "", "not_enabled", "Telegram is not the owner channel")
        return _err(409, "not_enabled", "Telegram is not the owner channel.")
    ls = _link_store()
    if answer == "no":
        if ls.status().state != "confirm":
            _audit_web(tools, "telegram_link_confirm_rejected", "", "nothing_to_confirm", "no account was waiting")
            return _err(409, "nothing_to_confirm", "No account is waiting for confirmation.")
        ls.cancel()
        _audit_web(tools, "telegram_link_cancelled", "store.kv_set", "cancelled", "owner said this is not their account")
        return {"state": "used", "reason": "unconfirmed"}
    try:
        cand = ls.confirm_candidate()
    except LinkError as e:
        _audit_web(tools, "telegram_link_confirm_rejected", "", e.code, "confirm refused")
        if e.code == "expired":
            return _err(410, "expired", "The link expired. Make a new link.")
        return _err(409, "nothing_to_confirm", "No account is waiting for confirmation.")
    outcome = greet(ch, cand.chat_id)
    if outcome != "ok":
        ls.fail_delivery(outcome)
        _audit_web(tools, "telegram_link_failed", "telegram.sendMessage", outcome, "greeting not delivered; nothing bound")
        return _err(502, outcome, "Telegram did not accept the message.")
    try:
        previous = ls.commit_bind(cand)
    except LinkError as e:  # cancelled, replaced or expired while the greeting was being sent
        _audit_web(tools, "telegram_link_confirm_rejected", "", e.code, "confirm refused")
        if e.code == "expired":
            return _err(410, "expired", "The link expired. Make a new link.")
        return _err(409, "nothing_to_confirm", "No account is waiting for confirmation.")
    tools.config.trust.owner_telegram_id = cand.telegram_id  # the live config AND the channel's own object
    ch.set_owner_id(cand.telegram_id)
    rebound = previous is not None and previous != cand.telegram_id
    _audit_web(tools, "telegram_owner_bound", "store.kv_set", f"telegram_id={cand.telegram_id}",
               "owner confirmed on the signed-in web page", ["owner_rebound"] if rebound else [])
    try:
        ch.deliver_queue()
    except Exception:
        pass
    view = _link_view()
    return {"state": "connected", "account": view["account"]}


@app.post("/api/telegram/test", include_in_schema=False, dependencies=[Depends(require_api_local_session)])
def api_telegram_test():
    from .channels.telegram_link import send_test_message
    tools = get_toolbox()
    ch = _telegram(tools)
    if ch is None:
        return _err(409, "not_enabled", "Telegram is not the owner channel.")
    owner_id = tools.config.trust.owner_telegram_id
    if owner_id is None:
        return JSONResponse({"ok": False, "reason": "no_owner"}, status_code=409)
    res = send_test_message(ch, owner_id)
    _audit_web(tools, "telegram_test_sent", "telegram.sendMessage", res, "test message to the owner")
    if res == "ok":
        return {"ok": True}
    return JSONResponse({"ok": False, "reason": res}, status_code=502)


@app.get("/api/onboarding/state", include_in_schema=False, dependencies=[Depends(require_api_session)])
def api_onboarding_state():
    from .onboarding import web
    tools = get_toolbox()
    tg = {"enabled": _telegram(tools) is not None, "state": "none", "account": None}
    if tg["enabled"]:
        v = _link_view()
        tg.update(state=v["state"], account=v["account"])
    try:
        from .tools import google_auth
        google = bool(google_auth.is_connected())
    except Exception:
        google = False
    from .monitor.views import _google_account
    return {"config": web.config_view(tools), "staged": web.staged_sections(tools), "telegram": tg,
            "google": {"connected": google}, "google_email": _google_account(tools),
            "submit": web.submit_status(tools)}


@app.put("/api/onboarding/{section}", include_in_schema=False, dependencies=[Depends(require_api_session)])
async def api_onboarding_put(section: str, request: Request):
    from .onboarding import web
    if section not in web.SECTIONS:
        return _err(404, "not_found", "Unknown section.")
    body = await _json_body(request)
    if body is None:
        return _err(422, "invalid", "Check the highlighted fields.", {"_": "Send a JSON object."})
    try:
        return web.stage_section(get_toolbox(), section, body)
    except web.SectionError as e:
        return _err(422, "invalid", "Check the highlighted fields.", dict(e.fields))
    except Exception:
        return _err(500, "failed", "Something went wrong. Try again.")


@app.post("/api/onboarding/submit", include_in_schema=False, dependencies=[Depends(require_api_session)])
async def api_onboarding_submit(request: Request):
    from .onboarding import web
    body = await _json_body(request)
    sections = None
    if body is None or not isinstance(body, dict):
        return _err(422, "invalid", "Send a JSON object, or no body.")
    if body.get("sections") is not None:
        raw = body["sections"]
        if (not isinstance(raw, list) or not raw or not all(isinstance(x, str) and x in web.SECTIONS for x in raw)):
            return _err(422, "invalid", "Pick sections from profile, services, hours or rules.")
        sections = tuple(dict.fromkeys(raw))
    res = web.submit_staged(get_toolbox(), sections=sections) if sections else web.submit_staged(get_toolbox())
    if res.ok:
        return {"state": "pending", "approval_id": res.approval_id, "changes": res.changes, "delivery": res.delivery}
    msgs = {"no_owner": (409, "telegram_not_connected", "Connect Telegram first."),
            "nothing_staged": (409, "nothing_staged", "Save at least one step first."),
            "nothing_changed": (409, "nothing_changed", "Nothing differs from your current settings.")}
    status, code, msg = msgs.get(res.reason, (500, "failed", "Something went wrong. Try again."))
    return _err(status, code, msg)


@app.get("/api/onboarding/submit/status", include_in_schema=False, dependencies=[Depends(require_api_session)])
def api_onboarding_submit_status():
    from .onboarding import web
    return web.submit_status(get_toolbox())



# ---- /app pages (session required) and their JSON API (plan m6-app-live). Read routes are plain `def`
# (threadpool); every view is wrapped so an exception becomes a generic 500, never a stack or message. ------
@app.get("/app", include_in_schema=False, dependencies=[Depends(require_app_page_session)])
def app_index():
    return _page("app/dashboard.html")


@app.get("/app/settings/{section}", include_in_schema=False, dependencies=[Depends(require_app_page_session)])
def app_settings_page(section: str):
    if section not in APP_SETTINGS:
        raise HTTPException(404, "not found")
    return _page(f"app/settings-{APP_SETTINGS[APP_SETTINGS.index(section)]}.html")


@app.get("/app/{slug}", include_in_schema=False, dependencies=[Depends(require_app_page_session)])
def app_page(slug: str):
    if slug not in APP_SLUGS:
        raise HTTPException(404, "not found")
    return _page(f"app/{APP_SLUGS[APP_SLUGS.index(slug)]}.html")


def _view_guard(fn):
    import functools

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except HTTPException:
            raise
        except Exception:
            return _err(500, "failed", "Something went wrong. Try again.")
    return wrapper


def _telegram_block(tools) -> dict:
    """The bound owner only (never the link candidate, never a token or code)."""
    from .monitor.views import iso
    ch = _telegram(tools)
    if ch is None:
        return {"enabled": False, "connected": False, "account": None, "managed_in": None,
                "can_disconnect": False, "last_owner_message_at": None}
    cfg = tools.config
    cfg_id = cfg.trust.owner_telegram_id
    connected = cfg_id is not None
    env = _env_owner_id()
    stored = None
    info = None
    try:
        ls = _link_store()
        stored = ls.stored_owner_id()
        if stored is not None and stored == cfg_id:
            info = ls._owner_info()
    except Exception:
        stored = None
    managed = ("env" if env is not None else "web" if stored is not None
               else "config" if cfg_id is not None else None)
    account = None
    if connected:
        account = _account(info) or {"name": "", "username": "", "connected_at": ""}
    try:
        last = iso(tools.store.last_owner_message_at())
    except Exception:
        last = None
    return {"enabled": True, "connected": connected, "account": account, "managed_in": managed,
            "can_disconnect": managed == "web" and cfg.trust.owner_whatsapp is not None,
            "last_owner_message_at": last}


@app.get("/api/app/summary", include_in_schema=False, dependencies=[Depends(require_api_session)])
@_view_guard
def api_app_summary():
    from .monitor import views
    tools = get_toolbox()
    return views.build_summary(tools, _telegram_block(tools))


def _activity_params(request: Request, paged: bool):
    from .monitor import views
    qp = request.query_params
    return views.validate_activity(qp.get("filter"), qp.get("q"), qp.get("before"), qp.get("limit"), paged)


@app.get("/api/app/activity", include_in_schema=False, dependencies=[Depends(require_api_session)])
@_view_guard
def api_app_activity(request: Request):
    from .monitor import views
    p, fields = _activity_params(request, True)
    if fields:
        return _err(422, "invalid", "Check the highlighted fields.", fields)
    return views.build_activity(get_toolbox(), p["filter"], p["q"], p["before"], p["limit"])


@app.get("/api/app/activity.csv", include_in_schema=False, dependencies=[Depends(require_api_session)])
@_view_guard
def api_app_activity_csv(request: Request):
    from .monitor import views
    p, fields = _activity_params(request, False)
    if fields:
        return _err(422, "invalid", "Check the highlighted fields.", fields)
    body = views.activity_csv(get_toolbox(), p["filter"], p["q"])
    return Response(body, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="activity.csv"'})


@app.get("/api/app/approvals", include_in_schema=False, dependencies=[Depends(require_api_session)])
@_view_guard
def api_app_approvals(request: Request):
    from .monitor import views
    status = request.query_params.get("status", "pending")
    if status not in ("pending", "history"):
        return _err(422, "invalid", "Check the highlighted fields.", {"status": "Use pending or history."})
    tools = get_toolbox()
    return views.build_approvals(tools, status, "telegram" if _telegram(tools) is not None else "whatsapp")


@app.get("/api/app/integrations", include_in_schema=False, dependencies=[Depends(require_api_session)])
@_view_guard
def api_app_integrations(request: Request):
    from .monitor import views
    tools = get_toolbox()
    return views.build_integrations(tools, _telegram_block(tools), _is_local_request(request))


@app.get("/api/app/settings/{section}", include_in_schema=False, dependencies=[Depends(require_api_session)])
@_view_guard
def api_app_settings(section: str):
    from .monitor import views
    tools = get_toolbox()
    out = views.build_settings(tools, section, _telegram_block(tools)) if section in views.SETTINGS_SECTIONS else None
    if out is None:
        return _err(404, "not_found", "Unknown settings page.")
    return out


def _set_pause(paused: bool):
    tools = get_toolbox()
    changed = tools.store.is_paused() != paused
    from .core.executor import pause as exec_pause, unwrap
    with _web_scope(tools):
        unwrap(exec_pause(tools, paused, origin="web"))
    _audit_web(tools, "web_pause" if paused else "web_resume", "store.set_paused", f"paused={paused}",
               "signed-in web session", subject="pause from this site" if paused else "resume from this site")
    return {"paused": paused, "owner_notice": _notify_owner_pause(tools, paused, changed),
            "owner_channel": _channel_label()}


@app.post("/api/app/pause", include_in_schema=False, dependencies=[Depends(require_api_session)])
@_view_guard
def api_app_pause():
    return _set_pause(True)


@app.post("/api/app/resume", include_in_schema=False, dependencies=[Depends(require_api_session)])
@_view_guard
def api_app_resume():
    return _set_pause(False)


@app.post("/api/telegram/disconnect", include_in_schema=False, dependencies=[Depends(require_api_local_session)])
@_view_guard
def api_telegram_disconnect():
    tools = get_toolbox()
    ch = _telegram(tools)
    cfg = tools.config

    def refuse(status: int, code: str, message: str):
        _audit_web(tools, "telegram_disconnect_rejected", "", code, "disconnect refused", subject="disconnect Telegram")
        return _err(status, code, message)

    if ch is None:
        return refuse(409, "not_enabled", "Telegram is not the owner channel.")
    if _env_owner_id() is not None:
        return refuse(409, "owner_set_in_env", "The owner is set in the environment file.")
    stored = _link_store().stored_owner_id()
    if stored is None and cfg.trust.owner_telegram_id is None:
        return refuse(409, "not_connected", "Telegram is already disconnected.")
    if stored is None:
        return refuse(409, "owner_set_in_config", "The owner is set in the configuration file.")
    if cfg.trust.owner_whatsapp is None:
        return refuse(409, "no_other_owner", "This is the only owner login, so it cannot be removed here.")
    tools.store.kv_set("tg_owner", "")
    tools.store.kv_set("tg_link", "")
    cfg.trust.owner_telegram_id = None
    ch.set_owner_id(None)  # the channel's own config object (hint says int; Python does not enforce it)
    _audit_web(tools, "telegram_disconnected", "store.kv_set", "owner cleared", "signed-in local web page",
               subject="disconnect Telegram")
    return {"state": "not_connected"}


# ---- Google link: change account, disconnect, per-service switches (plan m6-google-link) -----------
GOOGLE_SERVICES = ("gmail", "calendar", "sheets", "docs")


def _google_token_present() -> bool:
    from .tools import google_auth
    tf = os.getenv("GOOGLE_TOKEN_FILE") or ""
    return bool(tf and os.path.exists(tf) and google_auth._saved_scopes(tf))


def _google_refuse(tools, decision: str, status: int, code: str, message: str, subject: str):
    _audit_web(tools, decision, "", code, "refused", subject=subject)
    return _err(status, code, message)


def _google_hook(kind: str) -> None:
    """Consent finished: rebuild in place and clean up. Registered by build_toolbox, never at import."""
    from .monitor import google_link
    tools = _tools
    if tools is None:  # no toolbox yet: nothing to rebuild, ask for a restart instead
        try:
            st = get_store()
            st.kv_set("google_restart_needed", "1")
        except Exception:
            pass
        return
    google_link.on_connected(tools, kind)
    if kind in ("connect", "reconnect", "change"):  # the owner follows an in-app account move; disconnect keeps it
        try:
            new = (tools.store.kv_get("google_account") or "").strip().lower()
            if new:
                tools.store.kv_set("owner_google_email", new)
        except Exception:
            pass


MSG_NOT_REMOVED = "Could not remove the saved Google sign-in. Delete the token file by hand and try again."
DISCONNECT_TEXT = {
    True: "Google is disconnected. The agent's access was removed on Google's side too.",
    False: "Google is disconnected on this computer. Google could not be reached to remove access there. "
           "You can remove it at myaccount.google.com/permissions."}


@_view_guard
def _google_disconnect_sync(tools, body):
    from .tools import factory, google_auth
    sub = "disconnect Google"
    if not isinstance(body, dict) or body.get("confirm") is not True:
        return _google_refuse(tools, "google_disconnect_rejected", 422, "confirm_required",
                              "Confirm to disconnect Google.", sub)
    if google_auth.connect_status().get("state") == "running":
        return _google_refuse(tools, "google_disconnect_rejected", 409, "connect_running",
                              "Finish or cancel the Google sign-in first.", sub)
    if not _google_token_present():
        return _google_refuse(tools, "google_disconnect_rejected", 409, "not_connected",
                              "Google is already disconnected.", sub)
    res = google_auth.disconnect()
    if res.get("state") == "running":
        return _google_refuse(tools, "google_disconnect_rejected", 409, "connect_running",
                              "Finish or cancel the Google sign-in first.", sub)
    if res.get("state") == "error" or res.get("removed") is False:
        _audit_web(tools, "google_disconnect_failed", "google.revoke", "token_not_removed", "token could not be removed",
                   subject=sub)
        return _err(500, "token_not_removed", MSG_NOT_REMOVED)
    revoked = bool(res.get("revoked"))
    factory.rebuild_google(tools)  # no token now: every Google guard goes offline
    tools.store.kv_set("google_account", "")  # google_account_last is kept on purpose
    _audit_web(tools, "google_disconnect", "google.revoke", "revoked" if revoked else "not_revoked",
               "signed-in local web page", subject=sub)
    return {"state": "disconnected", "revoked": revoked, "message": DISCONNECT_TEXT[revoked]}


@app.post("/api/google/disconnect", include_in_schema=False, dependencies=[Depends(require_api_local_session)])
async def api_google_disconnect(request: Request):
    body = await _json_body(request)
    return await run_in_threadpool(_google_disconnect_sync, get_toolbox(), body)


@_view_guard
def _google_change_sync(tools, body):
    from .monitor import google_link
    from .tools import factory, google_auth
    sub = "change Google account"
    if not isinstance(body, dict) or body.get("confirm") is not True:
        return _google_refuse(tools, "google_change_rejected", 422, "confirm_required",
                              "Confirm to change the email account.", sub)
    if google_auth.connect_status().get("state") == "running":
        return _google_refuse(tools, "google_change_rejected", 409, "connect_running",
                              "Finish or cancel the Google sign-in first.", sub)
    creds = os.getenv("GOOGLE_CREDENTIALS_FILE")
    if not creds or not os.path.isfile(creds):  # nothing is revoked in this case
        return _google_refuse(tools, "google_change_rejected", 409, "cannot_start", google_auth._MSG_NO_CREDS, sub)
    if not os.getenv("GOOGLE_TOKEN_FILE"):
        return _google_refuse(tools, "google_change_rejected", 409, "cannot_start", google_auth._MSG_NO_TOKEN_VAR, sub)
    google_link.remember_current_account(tools)  # so the change can be detected afterwards
    res = google_auth.change_account_in_background()
    if res.get("state") == "error":
        if res.get("message") == MSG_NOT_REMOVED:
            _audit_web(tools, "google_change_failed", "google.revoke", "token_not_removed", "token could not be removed",
                       subject=sub)
            return _err(500, "token_not_removed", MSG_NOT_REMOVED)
        return _google_refuse(tools, "google_change_rejected", 409, "cannot_start",
                              str(res.get("message") or "Could not start the Google sign-in."), sub)
    revoked = bool(res.get("revoked"))
    factory.rebuild_google(tools)  # token is gone: nothing can send from the old account meanwhile
    tools.store.kv_set("google_account", "")
    _audit_web(tools, "google_change_started", "google.revoke", "revoked" if revoked else "not_revoked",
               "signed-in local web page", subject=sub)
    return JSONResponse({"state": "running", "message": "Waiting for you to choose an account on Google's screen.",
                         "revoked": revoked}, status_code=202)


@app.post("/api/google/change-account", include_in_schema=False, dependencies=[Depends(require_api_local_session)])
async def api_google_change_account(request: Request):
    body = await _json_body(request)
    return await run_in_threadpool(_google_change_sync, get_toolbox(), body)


@app.get("/api/app/blocklist", include_in_schema=False, dependencies=[Depends(require_api_session)])
@_view_guard
def api_app_blocklist():
    return _blocklist_view(get_toolbox())


def _blocklist_view(tools):
    from .onboarding.apply import current_config
    return {"entries": sorted(current_config(tools).blocklist),
            "builtin": "no-reply, do-not-reply, mailer-daemon, postmaster, bounce addresses are always skipped"}


@app.post("/api/app/blocklist", include_in_schema=False, dependencies=[Depends(require_api_local_session)])
async def api_app_blocklist_change(request: Request):
    body = await _json_body(request)
    return await run_in_threadpool(_blocklist_sync, get_toolbox(), body)


@_view_guard
def _blocklist_sync(tools, body):
    from pydantic import ValidationError

    from .contracts.actions import Action, BlocklistChangeArgs, Provenance
    from .core.executor import execute
    if not isinstance(body, dict):
        return _err(422, "invalid", "Check the highlighted fields.", {"_": "Send a JSON object."})
    try:
        args = BlocklistChangeArgs(op=body.get("op"), entry=body.get("entry"))
    except ValidationError:
        return _err(422, "invalid", "Check the highlighted fields.", {"entry": "Use name@example.com or @example.com."})
    ts = int(tools.clock.now().timestamp() * 1000)
    with _web_scope(tools):
        out = execute(Action(kind="blocklist_change", origin="web", provenance=Provenance(kind="web", ref="blocklist"),
                             input_id=f"web:blocklist:{ts}", args=args), tools, reason="signed-in local web page")
    if out.status == "refused":
        return _err(409, "refused", "That is your own address or domain, or the list is full.")
    if out.status != "done":
        return _err(500, "failed", "Something went wrong. Try again.")
    return _blocklist_view(tools)


@app.post("/api/app/integrations/{service}/switch", include_in_schema=False,
          dependencies=[Depends(require_api_local_session)])
async def api_app_service_switch(service: str, request: Request):
    body = await _json_body(request)
    return await run_in_threadpool(_service_switch_sync, get_toolbox(), service, body)


@_view_guard
def _service_switch_sync(tools, service: str, body):
    from .monitor import views
    from .tools import google_auth
    if service not in GOOGLE_SERVICES:
        return _err(404, "not_found", "Unknown service.")
    if not isinstance(body, dict):
        return _err(422, "invalid", "Check the highlighted fields.", {"_": "Send a JSON object."})
    on = body.get("on")
    if not isinstance(on, bool):
        return _err(422, "invalid", "Check the highlighted fields.", {"on": "true or false"})
    if on and not google_auth.is_connected():
        return _err(409, "not_connected", "Connect Google first.")
    from .contracts.actions import Action, Provenance, ServiceSwitchArgs
    from .core.executor import execute
    st = tools.store
    with _web_scope(tools):
        out = execute(Action(kind="service_switch", origin="web", provenance=Provenance(kind="web", ref="service_switch"),
                             input_id=f"web:service_switch:{service}", args=ServiceSwitchArgs(service=service, on=on)),
                      tools, reason="signed-in local web page")
    if out.status != "done":
        return _err(409, "refused", "That change was not allowed.")
    changed = bool(out.result.get("changed"))
    if changed:
        _audit_web(tools, "web_service_switch", "store.kv_set", f"{service}={'on' if on else 'off'}",
                   "signed-in local web page", subject=f"{service} switch")
    off = views.svc_off_set(tools)
    state = views.google_states(st.audit_rows(), off)[service]["state"]
    return {"service": service, "on": on, "changed": changed, "state": state}


@app.post("/api/google/notice/dismiss", include_in_schema=False, dependencies=[Depends(require_api_local_session)])
@_view_guard
def api_google_notice_dismiss():
    get_toolbox().store.kv_set("google_change_notice", "")
    return {"state": "dismissed"}


@app.post("/api/app/approvals/{approval_id}/decide", include_in_schema=False,
          dependencies=[Depends(require_api_local_session)])
async def api_app_decide(approval_id: str, request: Request):
    body = await _json_body(request)
    if not isinstance(body, dict):
        return _err(422, "invalid", "Check the highlighted fields.", {"_": "Send a JSON object."})
    choice, text = body.get("choice"), body.get("text")
    fields: dict = {}
    if choice not in ("approve", "edit", "reject"):
        fields["choice"] = "Choose approve, edit or reject."
    elif text is not None and not isinstance(text, str):
        fields["text"] = "Text must be a string."
    elif isinstance(text, str) and len(text) > 1000:
        fields["text"] = "Keep it under 1000 characters."
    elif choice == "edit" and not (isinstance(text, str) and text.strip()):
        fields["text"] = "Write the reply you want to send."
    elif choice != "edit" and text not in (None, ""):
        fields["text"] = "Text is only for edit."
    if fields:
        return _err(422, "invalid", "Check the highlighted fields.", fields)
    if not (approval_id.isascii() and approval_id.isdigit()):
        return _err(404, "not_found", "No such request.")
    try:
        return await run_in_threadpool(_decide_sync, get_toolbox(), int(approval_id), choice, (text or "").strip(),
                                    body.get("nonce") if isinstance(body.get("nonce"), str) else "")
    except Exception:
        return _err(500, "failed", "Something went wrong. Try again.")


def _decide_sync(tools, aid: int, choice: str, text: str, body_nonce: str = ""):
    import uuid

    from .contracts.tools import OwnerInbound
    from .core.owner_commands import handle_owner_message
    from .monitor import views
    st, cfg = tools.store, tools.config
    ap = st.get_approval(aid)
    if ap is None:
        return _err(404, "not_found", "No such request.")
    def refused(code: str):
        _audit_web(tools, "web_decision_rejected", "", code, "pre-check refused", subject=f"decision on approval {aid}")

    if ap.kind == "config_draft":
        refused("use_telegram")
        return _err(409, "use_telegram", "Answer settings drafts on Telegram.")
    partial = ap.kind == "owner_task" and ap.decision == "approved" and not ap.executed_hash  # partly sent batch
    if ap.decision != "pending" and not partial:
        refused("already_decided")
        return JSONResponse({"error": "already_decided", "decision": ap.decision, "message":
                             "A newer request replaced this one." if ap.decision == "superseded"
                             else "This request was already answered."}, status_code=409)
    if choice in ("approve", "edit") and ap.id in views.stale_approval_ids(tools):
        refused("stale_approval")
        from .core.blocked import OWNER_TASK_STALE_TEXT
        return _err(409, "stale_approval", OWNER_TASK_STALE_TEXT if ap.kind == "owner_task" else views.STALE_TEXT)
    if ap.kind == "owner_task" and choice == "edit":
        refused("edit_not_supported")
        return _err(409, "edit_not_supported", "This request cannot be edited.")
    if st.is_paused() and views.sends_something(ap, choice):
        refused("paused")
        return _err(409, "paused", "The agent is paused. Resume it first.")
    _audit_web(tools, "web_decision", "owner_commands.handle_owner_message", f"approval {aid} {choice}",
               "signed-in web session decides as the owner", subject=f"decision on approval {aid}")
    tg = _telegram(tools) is not None
    owner = (f"telegram:{cfg.trust.owner_telegram_id}" if cfg.trust.owner_telegram_id is not None else "telegram:web") \
        if tg else (cfg.trust.owner_whatsapp or "whatsapp:web")
    nonce = body_nonce if re.fullmatch(r"[A-Za-z0-9_-]{8,64}", body_nonce or "") else uuid.uuid4().hex
    mid = f"web:{nonce}:decide:{aid}"  # same per-render nonce = same key (double tap); a new render gets a new one
    cmd = {"approve": f"{aid} 1", "edit": f"{aid} 2 {text}", "reject": f"{aid} 3"}[choice]
    from .core import proof as P
    handle_owner_message(OwnerInbound(message_id=mid, from_number=owner, body=cmd, media=[],
                                      received_at=tools.clock.now(), replied_to_sid="",
                                      proof=P.mint_proof("web", P.WEB_SUBJECT)), tools)
    iid = f"{'telegram' if owner.startswith('telegram:') else 'whatsapp'}:{mid}"
    after = st.get_approval(aid)
    rows = st.audit_rows(iid)
    if any(r.decision == "owner_stale_id" for r in rows):  # lost a race: the other decision ran the action
        return JSONResponse({"error": "already_decided", "message": "This request was already answered.",
                             "decision": after.decision if after is not None else ap.decision}, status_code=409)
    if after is not None and after.decision == "superseded":  # nothing was sent: a newer card replaced this one
        new = next((a.id for a in st.list_approvals() if a.supersedes == aid), None)
        msg = f"Nothing was sent; #{new} replaced it" if new else "Nothing was sent; this request was closed (the service or price changed)"
        return JSONResponse({"ok": False, "error": "superseded", "id": aid, "decision": "superseded",
                             "message": msg}, status_code=409)
    if partial or (ap.kind == "owner_task" and choice == "approve"):
        from .core import owner_text as OT
        if any((r.decision or "").startswith("owner_task_stopped") for r in rows):
            return {"ok": True, "id": aid, "decision": "approved", "message":
                    "Stopped. The rest were not emailed. Customers already emailed stay emailed."}
        acted = next((r for r in reversed(rows) if (r.decision or "").startswith("owner_approve:acted")), None)
        if acted is not None:
            try:
                # the audit result is cut at 200 chars, so only the counts come from it; failed addresses come
                # from the per-recipient outbox rows of this approval (input_id "approval:<id>", status "failed")
                # full detail is in `decision` ("owner_approve:acted..."/"approval N: ..." capped 1000); fall back to result
                det = next((x for x in (acted.decision, acted.result) if re.match(r"approval \d+: ", x or "")), acted.result or "")
                parts = det.split(": ", 1)[-1].split("|", 5)
                sent, failed, rest, why = parts[:4]
                # 6th field = blocked recipients skipped (old 4/5-field strings have none); may be cut at 200 chars
                skipped = [a for a in (parts[5] if len(parts) > 5 else "").split(",") if "@" in a]
                bad = []
                for e in st.outbox_for_input(f"approval:{aid}"):
                    if e.status == "failed":
                        try:
                            bad.append(json.loads(e.action_json)["args"]["recipients"][0])
                        except (ValueError, KeyError, IndexError, TypeError):
                            pass
                msg = OT.plan_result(int(sent), int(failed), int(rest), why, bad, skipped)
            except ValueError:
                msg = "Done."
            return {"ok": True, "id": aid, "decision": after.decision if after else "approved",
                    "message": re.sub(r"[*_]", "", msg)}
        closed = next((r for r in reversed(rows) if (r.decision or "").startswith("owner_approve:")), None)
        if partial and closed is not None:
            detail = ((closed.result or "").split(": ", 1)[-1])[:200]
            # code matches the state: only a closed batch (executed_hash set) is "closed"; a paused or still-open partial is not
            code = "paused" if closed.decision == "owner_approve:paused" else "closed" if after is not None and after.executed_hash else "not_done"
            return _err(409, code, detail or "Not done. It is still waiting for you.")
    if after is not None and after.decision != "pending":
        if any(r.decision == "owner_approve:clarified" for r in rows):
            msg = "The time was taken. The customer was offered new times."
        else:
            msg = {"approved": "Approved.", "edited": "Your reply was sent.", "rejected": "Rejected."}.get(
                after.decision, "Done.")
        return {"ok": True, "id": aid, "decision": after.decision, "message": msg}
    key = None
    for r in reversed(rows):
        d = r.decision or ""
        if d.startswith(("owner_approve:", "owner_edit:", "owner_rejected")) or d == "owner_stale_id":
            key = r
            break
    if key is None:
        return _err(500, "failed", "Something went wrong. Try again.")
    d = key.decision
    if d.endswith(":paused"):
        return _err(409, "paused", "The agent is paused. Resume it first.")
    if d == "owner_stale_id":
        return _err(409, "already_decided", "This request was already answered.")
    if d in ("owner_approve:failed", "owner_edit:failed", "owner_rejected:failed"):
        res = key.result or ""
        pre = f"approval {aid}: "
        detail = (res[len(pre):] if res.startswith(pre) else res)[:200]
        if detail.startswith("error: "):  # raw exception class name from a failed claim
            detail = "I could not record your decision; nothing was sent. Please try again."
        return _err(409, "not_done", detail or "Not done. It is still waiting for you.")
    if d.endswith((":acted", ":clarified")):  # the action ran but the approval could not be closed
        return _err(409, "done_not_closed",
                    "The action was done, but the request could not be closed. Do not approve it again.")
    return _err(409, "not_done", "Not done. It is still waiting for you.")


def _handle_owner(form: dict, tools, proof=None) -> None:
    from .core.owner_commands import handle_owner_message
    tools.owner.deliver_queue()
    handle_owner_message(tools.owner.parse_inbound(form).model_copy(update={"proof": proof}), tools)


@app.post(WEBHOOK_PATH)
async def twilio_webhook(request: Request, background: BackgroundTasks):
    base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
    if not base or not os.environ.get("TWILIO_AUTH_TOKEN"):
        raise HTTPException(503, "webhook not configured")  # fail closed
    tools = get_toolbox()
    verify = getattr(tools.owner, "verify_signature", None)
    form = {k: str(v) for k, v in (await request.form()).items()}
    if not base or verify is None or not verify(base + WEBHOOK_PATH, form,
                                                request.headers.get("X-Twilio-Signature", "")):
        raise HTTPException(403, "bad signature")
    if not tools.owner.is_owner(form.get("From", "")):
        from .contracts.pipeline import InboundItem
        from .core.audit import audit
        now = tools.clock.now()
        audit(tools, InboundItem(id=f"whatsapp:{int(now.timestamp() * 1000)}", source="whatsapp",
                                 sender=form.get("From", ""), subject="(content not logged)", received_at=now),
              "ignored", "", "no reply sent", "only the owner number can give commands", ["non_owner_command"])
    else:
        tools.store.set_last_owner_message_at(tools.clock.now())
        from .core import proof as P
        background.add_task(_handle_owner, form, tools, P.mint_proof("twilio", form["From"]))
    return Response('<?xml version="1.0" encoding="UTF-8"?><Response></Response>', media_type="text/xml")


@app.post("/webhooks/telegram")
async def telegram_webhook(request: Request, background: BackgroundTasks):
    tools = get_toolbox()
    verify = getattr(tools.owner, "verify_signature", None)
    if verify is None or not verify("", {}, request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")):
        raise HTTPException(403, "bad secret")  # before any parsing (rule 15)
    raw = (await request.body()).decode("utf-8", "replace")
    try:  # peek the sender only; media download happens in the background task
        upd = json.loads(raw)
        sender = next((upd[k]["from"]["id"] for k in ("message", "callback_query") if k in upd), None)
    except (ValueError, KeyError, TypeError):
        return {"ok": True}  # valid secret but unusable body: 200 so Telegram doesn't retry
    frm = f"telegram:{sender}" if sender is not None else ""
    if tools.owner.is_owner(frm):
        from .channels.telegram_link import parse_start
        req = parse_start(upd)
        if req is not None:  # a Start with a payload: link flow only, never the pipeline (keeps the token out of audit and LLM)
            _link_start(req, frm, tools, background, owner=True)
            return {"ok": True}
        tools.store.set_last_owner_message_at(tools.clock.now())
        from .core import proof as P
        background.add_task(_handle_owner, {"update": raw}, tools, P.mint_proof("telegram", frm))
        return {"ok": True}
    _stranger(upd, frm, tools, background)
    return {"ok": True}


_REPLY_LOCK = threading.Lock()
LINK_OK_REPLY = "Almost done. Go back to the web page and confirm this account."
LINK_FAIL_REPLY = "This link did not work. Make a new link on the web page and try again."


def _reply_allowed(store) -> bool:
    """At most 10 stranger replies per 60 s (wall clock), so a flood cannot make the bot spam."""
    now = datetime.now(timezone.utc)
    with _REPLY_LOCK:
        n, start = 0, now
        try:
            rec = json.loads(store.kv_get("tg_reply_window") or "")
            st = datetime.fromisoformat(rec["start"])
            if (now - st).total_seconds() < 60:
                n, start = int(rec["n"]), st
        except Exception:
            pass
        if n >= 10:
            return False
        store.kv_set("tg_reply_window", json.dumps({"start": start.isoformat(), "n": n + 1}))
        return True


def _stranger(upd, frm: str, tools, background: BackgroundTasks) -> None:
    """A non-owner sender. The only thing that is ever processed is a /start with a link token or code,
    and that only records a candidate the signed-in owner must confirm on the web page (rule 9)."""
    from .channels.telegram_link import parse_start
    from .contracts.pipeline import InboundItem
    from .core.audit import audit
    req = parse_start(upd)
    if req is None:
        now = tools.clock.now()
        item = InboundItem(id=f"telegram:{int(now.timestamp() * 1000)}", source="telegram", sender=frm,
                           subject="(content not logged)", received_at=now)
        audit(tools, item, "ignored", "", "no reply sent", "only the owner can give commands", ["non_owner_command"])
        return
    _link_start(req, frm, tools, background, owner=False)


def _link_start(req, frm: str, tools, background: BackgroundTasks, owner: bool) -> None:
    """Record a Start for the link flow. A bound owner pressing Start on a new link goes the same way: the
    candidate moves to 'confirm' and the signed-in web page still has to say Yes (relink to the same account)."""
    from .channels.telegram_link import LinkStore, send_plain
    from .contracts.pipeline import InboundItem
    from .core.audit import audit
    now = tools.clock.now()
    item = InboundItem(id=f"telegram:{int(now.timestamp() * 1000)}", source="telegram", sender=frm,
                       subject="(content not logged)", received_at=now)
    flags = [] if owner else ["non_owner_command"]
    who = "owner pressed Start; " if owner else ""
    outcome = LinkStore(tools.store).record_start(req)
    if outcome.recorded:
        audit(tools, item, "telegram_link_start_recorded", "store.kv_set", f"telegram_id={req.telegram_id}",
              who + "candidate recorded; the owner must confirm on the web page", flags)
    else:
        audit(tools, item, "telegram_link_start_rejected", "", f"telegram_id={req.telegram_id}, reason={outcome.reason}",
              who + "link token or code did not match a live link", flags)
    if tools.store.is_paused() or not _reply_allowed(tools.store):
        return  # rule 12: no outgoing message while paused
    background.add_task(send_plain, tools.owner, req.chat_id, LINK_OK_REPLY if outcome.recorded else LINK_FAIL_REPLY)


# The mount path /assets matches no other route, so it shadows nothing.
app.mount("/assets", StaticFiles(directory=WEB_DIR), name="assets")


def _build_docs_or_none(cfg, store, clock):
    """Docs is optional: skipped (None) unless the saved token already has the Docs scope, so
    startup never opens a consent flow for it."""
    try:
        from .tools.factory import build_docs
        from .tools.google_auth import BASE_SCOPES, DOCS_SCOPE, _saved_scopes
        if not set(BASE_SCOPES + [DOCS_SCOPE]) <= _saved_scopes(os.getenv("GOOGLE_TOKEN_FILE") or ""):
            raise RuntimeError("token lacks the Docs scope")
        return build_docs(cfg, store, clock)
    except Exception as e:  # never block or crash startup
        print(f"Docs disabled ({type(e).__name__}): run python -m backoffice.tools.google_auth")
        return None


def _build_sheets_or_null(cfg, store, clock, null_sheets):
    """Real Sheets only if the saved token already has the Sheets scope; never prompts at startup."""
    try:
        from .tools.factory import build_sheets
        from .tools.google_auth import BASE_SCOPES, SHEETS_SCOPE, _saved_scopes
        if not set(BASE_SCOPES + [SHEETS_SCOPE]) <= _saved_scopes(os.getenv("GOOGLE_TOKEN_FILE") or ""):
            raise RuntimeError("token lacks the Sheets scope")
        return build_sheets(cfg, store, clock)
    except Exception as e:
        print(f"Sheets disabled ({type(e).__name__}): run python -m backoffice.tools.google_auth")
        return null_sheets


def build_toolbox():
    from dotenv import load_dotenv
    load_dotenv()
    from .contracts.pipeline import Toolbox
    from .core.openai_client import OpenAILLM
    from .store.clock import SystemClock
    from .store.config_loader import load_or_seed_config
    from .tools.factory import build_owner_channel, build_tools
    store = get_store()
    cfg = load_or_seed_config(store)
    # DEMO_MODE=1|true|yes overrides demo_mode.enabled at startup (config stays the default).
    demo = cfg.demo_mode
    if os.environ.get("DEMO_MODE", "").strip().lower() in ("1", "true", "yes"):
        demo = cfg.demo_mode.model_copy(update={"enabled": True})
    clock = SystemClock(cfg.timezone, demo)
    mail, cal, null_sheets = build_tools(cfg, store, clock)  # build_tools already returns GuardedSheets(NullSheets)
    sheets = _build_sheets_or_null(cfg, store, clock, null_sheets)
    docs = _build_docs_or_none(cfg, store, clock)
    try:  # one hook, registered here (not at import) so tests that import the app never get a live hook
        from .tools import google_auth
        google_auth.set_on_connected(_google_hook)
    except Exception:
        pass
    global _tools
    _tools = Toolbox(config=cfg, store=store, gmail=mail, calendar=cal, sheets=sheets, docs=docs,
                   owner=build_owner_channel(cfg, store, clock), llm=OpenAILLM(), clock=clock)
    return _tools


def _audit_startup(tools) -> None:
    """Best-effort audit row so the demo mode state is visible on /monitor and in traces."""
    try:
        from .contracts.pipeline import InboundItem
        from .core.audit import audit
        now = tools.clock.now()
        demo = getattr(getattr(tools, "clock", None), "demo", None)
        on = bool(getattr(demo, "enabled", False))
        audit(tools, InboundItem(id=f"startup:{now.isoformat()}", source="scheduler",
                                sender="scheduler", subject="startup", received_at=now),
              "demo_mode_on" if on else "demo_mode_off", "", "on" if on else "off", "M4 demo clock")
    except Exception:
        pass  # a startup audit failure must never stop the app


def main(argv=None):
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--once", action="store_true")
    g.add_argument("--loop", action="store_true")
    args = ap.parse_args(argv)
    from traces.writer import RunTrace

    from .scheduler.poll import run_loop, run_once
    tools = build_toolbox()
    trace = RunTrace(tools.store)
    _audit_startup(tools)
    if args.once:
        processed, jobs = run_once(tools)
        print(f"processed {processed} message(s)")
        print(f"{len(jobs)} proactive job(s) acted" + (f": {', '.join(jobs)}" if jobs else ""))
        print("trace:", trace.flush())
        return
    import threading

    import uvicorn
    threading.Thread(target=lambda: uvicorn.run(app, host="127.0.0.1", port=8000), daemon=True).start()
    run_loop(tools, on_cycle=trace.flush)
    trace.flush()


if __name__ == "__main__":
    main()
