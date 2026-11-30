"""FastAPI app + CLI. Run from repo root: PYTHONPATH=src;. python -m backoffice.app --once|--loop"""
from __future__ import annotations

import argparse
import base64
import hmac
import html
import json
import os
from pathlib import Path
from urllib.parse import urlparse

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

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


def require_token(request: Request) -> None:
    """MONITOR_TOKEN via Bearer or Basic (any username); 503 if unset; rejects cross-site POSTs."""
    token = os.environ.get("MONITOR_TOKEN", "")
    if not token:
        raise HTTPException(503, "MONITOR_TOKEN not configured")
    if request.method == "POST":
        origin = request.headers.get("origin")
        if (request.headers.get("sec-fetch-site") == "cross-site"
                or (origin and urlparse(origin).netloc != request.headers.get("host", ""))):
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
    if not hmac.compare_digest(got.encode(), token.encode()):
        raise HTTPException(401, "unauthorized", headers={"WWW-Authenticate": 'Basic realm="monitor"'})


@app.get("/health")
def health():
    return {"ok": True}  # no state leaked on the open endpoint


@app.get("/audit", dependencies=[Depends(require_token)])
def audit():
    return [r.model_dump(mode="json") for r in get_store().audit_rows()[-50:]]


def _switch(request: Request, paused: bool):
    get_store().set_paused(paused)
    if "text/html" in request.headers.get("accept", ""):
        return RedirectResponse("/monitor", status_code=303)
    return {"paused": paused}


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
def monitor():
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
    return (f'<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=5><title>Monitor</title>'
            f'<h1>Back-office agent: {"PAUSED" if paused else "running"}</h1>'
            f'<form method=post action=/{btn}><button>{btn.title()}</button></form>'
            f'{badge}'
            f'<h2>Pending approvals</h2><table border=1><tr><th>id<th>action<th>why</tr>{appr}</table>'
            f'<p>Owner channel: {_channel_label()}</p>'
            f'<h2>Queued owner messages ({_channel_label()})</h2><p>window closed or send failed: delivered when the owner next messages</p><ul>{q}</ul>'
            f'<h2>Recent audit</h2><table border=1><tr><th>time<th>decision<th>tool<th>result<th>why<th>flags</tr>{rows}</table>')


def _channel_label() -> str:
    return "Telegram" if os.environ.get("OWNER_CHANNEL", "twilio").lower() == "telegram" else "WhatsApp"


# Public static pages. They read no store and need no token.
WEB_DIR = Path(__file__).parent / "monitor" / "web"


def _page(name: str) -> FileResponse:
    return FileResponse(WEB_DIR / name, media_type="text/html")


@app.get("/", include_in_schema=False)
def landing_page():
    return _page("index.html")


@app.get("/signin", include_in_schema=False)
def signin_page():
    return _page("signin.html")


@app.get("/signup", include_in_schema=False)
def signup_page():
    return _page("signup.html")


# Onboarding sample pages. GET only, no token, no store, no toolbox.
# The file name comes from this tuple, never from the request.
ONBOARDING_SLUGS = ("welcome", "profile", "services", "hours", "rules", "telegram", "review")


@app.get("/onboarding", include_in_schema=False)
def onboarding_index():
    return _page("onboarding/welcome.html")


@app.get("/onboarding/{slug}", include_in_schema=False)
def onboarding_page(slug: str):
    if slug not in ONBOARDING_SLUGS:
        raise HTTPException(404, "not found")
    return _page(f"onboarding/{ONBOARDING_SLUGS[ONBOARDING_SLUGS.index(slug)]}.html")


def _handle_owner(form: dict, tools) -> None:
    from .core.owner_commands import handle_owner_message
    tools.owner.deliver_queue()
    handle_owner_message(tools.owner.parse_inbound(form), tools)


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
        background.add_task(_handle_owner, form, tools)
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
    if not tools.owner.is_owner(frm):
        from .contracts.pipeline import InboundItem
        from .core.audit import audit
        now = tools.clock.now()
        audit(tools, InboundItem(id=f"telegram:{int(now.timestamp() * 1000)}", source="telegram",
                                 sender=frm, subject="(content not logged)", received_at=now),
              "ignored", "", "no reply sent", "only the owner can give commands", ["non_owner_command"])
    else:
        tools.store.set_last_owner_message_at(tools.clock.now())
        background.add_task(_handle_owner, {"update": raw}, tools)
    return {"ok": True}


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
    global _tools
    _tools = Toolbox(config=cfg, store=store, gmail=mail, calendar=cal, sheets=sheets, docs=docs,
                   owner=build_owner_channel(cfg, store, clock), llm=OpenAILLM(), clock=clock)
    return _tools


def _audit_startup(tools) -> None:
    """Best-effort audit row so the demo mode state is visible on /monitor and in traces."""
    try:
# App sample pages (static, design sample data). GET only, no token, no store, no toolbox.
# File names come from these tuples, never from the request. Run B adds the other names.
APP_SLUGS = ("dashboard", "activity", "approvals", "integrations", "telegram")
APP_SETTINGS = ("business", "services", "hours", "automation", "autonomy", "notifications", "telegram")


@app.get("/app", include_in_schema=False)
def app_index():
    return _page("app/dashboard.html")


@app.get("/app/{slug}", include_in_schema=False)
def app_page(slug: str):
    if slug not in APP_SLUGS:
        raise HTTPException(404, "not found")
    return _page(f"app/{APP_SLUGS[APP_SLUGS.index(slug)]}.html")


@app.get("/app/settings/{section}", include_in_schema=False)
def app_settings_page(section: str):
    if section not in APP_SETTINGS:
        raise HTTPException(404, "not found")
    return _page(f"app/settings-{APP_SETTINGS[APP_SETTINGS.index(section)]}.html")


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
    from traces.writer import dump_trace

    from .scheduler.poll import run_loop, run_once
    tools = build_toolbox()
    _audit_startup(tools)
    if args.once:
        processed, jobs = run_once(tools)
        print(f"processed {processed} message(s)")
        print(f"{len(jobs)} proactive job(s) acted" + (f": {', '.join(jobs)}" if jobs else ""))
        print("trace:", dump_trace(tools.store))
        return
    import threading

    import uvicorn
    threading.Thread(target=lambda: uvicorn.run(app, host="127.0.0.1", port=8000), daemon=True).start()
    run_loop(tools, on_cycle=lambda: dump_trace(tools.store))
    dump_trace(tools.store)


if __name__ == "__main__":
    main()
