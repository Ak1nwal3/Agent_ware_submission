from __future__ import annotations

import logging
import os

from ..contracts.pipeline import InboundItem, Toolbox

log = logging.getLogger("poll")


def _done(rows) -> bool:
    """Skip ids already processed, except those whose last final outcome was 'paused' (retry after Resume)."""
    finals = [r.decision for r in rows if r.decision.startswith("outcome:")]
    return bool(rows) and (not finals or finals[-1] != "outcome:paused")


def poll_once(tools: Toolbox) -> int:
    """Process unread mail through the pipeline. Returns the number of messages processed."""
    from ..core.pipeline import process_input  # lazy: core may still be in progress
    if tools.store.is_paused():
        return 0
    done = 0
    for m in tools.gmail.list_unread(20):
        try:
            if _done(tools.store.audit_rows(m.id)):  # idempotent
                continue
            item = InboundItem(id=m.id, source="email", sender=m.sender, subject=m.subject,
                               body_text=m.body_text, body_html=m.body_html,
                               attachments=m.attachments, received_at=m.received_at,
                               thread_id=m.thread_id)
            process_input(item, tools)
            done += 1
        except Exception:
            log.exception("message %s failed", m.id)
    return done


def run_loop(tools: Toolbox, every_seconds: int | None = None, on_cycle=None) -> None:
    from apscheduler.schedulers.blocking import BlockingScheduler
    every = every_seconds or int(os.environ.get("POLL_SECONDS", "60"))

    def job():
        poll_once(tools)
        if on_cycle:
            on_cycle()
    s = BlockingScheduler()
    s.add_job(job, "interval", seconds=every, next_run_time=tools.clock.now(), max_instances=1)
    try:
        s.start()
    except (KeyboardInterrupt, SystemExit):
        pass
