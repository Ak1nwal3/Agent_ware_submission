<<<<<<< HEAD
"""FastAPI app + CLI. Run from repo root: PYTHONPATH=src;. python -m backoffice.app --once|--loop"""
from __future__ import annotations

import argparse

from fastapi import FastAPI

from .store.sqlite import SqliteStore

_store: SqliteStore | None = None


def get_store() -> SqliteStore:
    global _store
    if _store is None:
        _store = SqliteStore()
    return _store


app = FastAPI(title="AI Back-Office Agent")
# M1: no auth on /pause and /resume; bind to 127.0.0.1 only. M2 adds owner-only checks.


@app.get("/health")
def health():
    return {"ok": True, "paused": get_store().is_paused()}


@app.get("/audit")
def audit():
    return [r.model_dump(mode="json") for r in get_store().audit_rows()[-50:]]


@app.post("/pause")
def pause():
    get_store().set_paused(True)
    return {"paused": True}


@app.post("/resume")
def resume():
    get_store().set_paused(False)
    return {"paused": False}


def build_toolbox():
    from dotenv import load_dotenv
    load_dotenv()
    from .channels.console_owner import ConsoleOwnerChannel
    from .contracts.pipeline import Toolbox
    from .core.openai_client import OpenAILLM
    from .store.clock import SystemClock
    from .store.config_loader import load_config
    from .tools.factory import build_tools
    cfg = load_config()
    store, clock = get_store(), SystemClock(cfg.timezone)
    mail, cal, sheets = build_tools(cfg, store, clock)
    return Toolbox(config=cfg, store=store, gmail=mail, calendar=cal, sheets=sheets,
                   owner=ConsoleOwnerChannel(cfg), llm=OpenAILLM(), clock=clock)


def main(argv=None):
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--once", action="store_true")
    g.add_argument("--loop", action="store_true")
    args = ap.parse_args(argv)
    from traces.writer import dump_trace

    from .scheduler.poll import poll_once, run_loop
    tools = build_toolbox()
    if args.once:
        print(f"processed {poll_once(tools)} message(s)")
        print("trace:", dump_trace(tools.store))
        return
    import threading

    import uvicorn
    threading.Thread(target=lambda: uvicorn.run(app, host="127.0.0.1", port=8000), daemon=True).start()
    run_loop(tools, on_cycle=lambda: dump_trace(tools.store))
    dump_trace(tools.store)


if __name__ == "__main__":
    main()
=======
"""FastAPI wiring for M1: load config, build the Toolbox, poll the inbox, run the pipeline."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from fastapi import FastAPI
from pydantic import BaseModel

from .channels.local import LocalOwnerChannel
from .contracts.config import BusinessConfig
from .contracts.pipeline import InboundItem, PipelineResult, Toolbox
from .contracts.tools import MailMessage
from .core import OpenAIClient, process_input
from .monitor import recent_activity
from .store.clock import build_clock
from .store.sqlite import SQLiteStore
from .tools import InMemoryCalendarClient, InMemoryMailClient, SheetsStub, guarded_mail

_log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = ROOT / "config" / "business.example.yaml"
POLL_SECONDS = max(1.0, float(os.environ.get("BACKOFFICE_POLL_SECONDS", "60")))


@dataclass
class Runtime:
    tools: Toolbox
    mail: InMemoryMailClient
    store: SQLiteStore
    config: BusinessConfig
    poll_lock: threading.Lock = field(default_factory=threading.Lock)


def load_config(store: SQLiteStore, path: str | Path | None = None) -> BusinessConfig:
    """Active config: latest ConfigVersion.after, else the seed YAML (N10 decision)."""
    versions = store.list_config_versions()
    if versions:
        return BusinessConfig.model_validate(versions[-1].after)
    config_path = Path(path or os.environ.get("BACKOFFICE_CONFIG", DEFAULT_CONFIG))
    return BusinessConfig.model_validate(yaml.safe_load(config_path.read_text(encoding="utf-8")))


def build_runtime(llm=None, db_path: str | Path | None = None,
                  config_path: str | Path | None = None, clock=None) -> Runtime:
    store = SQLiteStore(db_path or os.environ.get("BACKOFFICE_DB", "backoffice.db"))
    config = load_config(store, config_path)
    clock = clock or build_clock(config)
    mail = InMemoryMailClient(now=clock.now)
    calendar = InMemoryCalendarClient(hours=config.hours, buffer_minutes=config.buffer_minutes)
    owner = LocalOwnerChannel(store, config, clock)
    tools = Toolbox(
        config=config,
        store=store,
        gmail=guarded_mail(mail, store, config, clock),
        calendar=calendar,
        sheets=SheetsStub(),
        owner=owner,
        llm=llm or OpenAIClient(),
        clock=clock,
    )
    return Runtime(tools=tools, mail=mail, store=store, config=config)


def poll_once(runtime: Runtime) -> list[PipelineResult]:
    """One inbox pass: every unread message goes through the same pipeline.

    The lock serialises the background loop and the demo endpoint so the same message can
    never be processed (and booked/emailed) twice.
    """
    results: list[PipelineResult] = []
    with runtime.poll_lock:
        for message in runtime.mail.list_unread(max_results=20):
            item = InboundItem(
                id=message.id,
                source="email",
                sender=message.sender,
                subject=message.subject,
                body_text=message.body_text,
                body_html=message.body_html,
                attachments=message.attachments,
                received_at=message.received_at,
                thread_id=message.thread_id,
            )
            results.append(process_input(item, runtime.tools))
    return results


async def _poll_loop(runtime: Runtime) -> None:
    while True:
        try:
            await asyncio.to_thread(poll_once, runtime)
        except Exception:
            _log.exception("gmail poll failed")
        await asyncio.sleep(POLL_SECONDS)


class DemoInbound(BaseModel):
    id: str | None = None
    sender: str
    subject: str = ""
    body_text: str = ""
    body_html: str = ""


def create_app(runtime: Runtime | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        own_runtime = runtime is None
        rt = runtime or build_runtime()
        application.state.runtime = rt
        task = asyncio.create_task(_poll_loop(rt))
        application.state.poll_task = task
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            if own_runtime:
                rt.store.close()

    application = FastAPI(title="Back-Office Agent", lifespan=lifespan)

    @application.get("/health")
    def health() -> dict:
        rt: Runtime = application.state.runtime
        return {
            "status": "ok",
            "business": rt.config.business_name,
            "paused": rt.store.is_paused(),
            "unread": len(rt.mail.list_unread()),
            "pending_owner": len(rt.store.pending_owner_messages()),
        }

    @application.post("/demo/inbound")
    def demo_inbound(payload: DemoInbound) -> dict:
        rt: Runtime = application.state.runtime
        message_id = payload.id or f"demo-{uuid.uuid4().hex[:12]}"
        rt.mail.add_inbound(MailMessage(
            id=message_id,
            thread_id=message_id,
            sender=payload.sender,
            subject=payload.subject,
            body_text=payload.body_text,
            body_html=payload.body_html,
            received_at=rt.tools.clock.now(),
        ))
        return {"id": message_id, "unread": len(rt.mail.list_unread())}

    @application.post("/demo/run")
    def demo_run() -> list[dict]:
        rt: Runtime = application.state.runtime
        return [r.model_dump(mode="json") for r in poll_once(rt)]

    @application.get("/monitor")
    def monitor(limit: int = 50) -> list[dict]:
        rt: Runtime = application.state.runtime
        return recent_activity(rt.store, limit)

    @application.post("/pause")
    def pause() -> dict:
        application.state.runtime.store.set_paused(True)
        return {"paused": True}

    @application.post("/resume")
    def resume() -> dict:
        application.state.runtime.store.set_paused(False)
        return {"paused": False}

    return application


app = create_app()


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    uvicorn.run("backoffice.app:app", host="127.0.0.1", port=8000, reload=False)
>>>>>>> ca2eb7e (messages)
