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
