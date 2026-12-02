"""The tick: poll unread mail through the pipeline, then run the due proactive jobs.

Both halves are isolated (a failure in one never skips the other) and neither raises, so the
scheduler keeps ticking whatever the outside world does.
"""
from __future__ import annotations

import logging
import os

from ..contracts.pipeline import InboundItem, Toolbox
from ..contracts.tools import ActionBlocked

log = logging.getLogger("poll")


def _done(rows, unfinished: bool = False) -> bool:
    """Done only with a final outcome other than 'paused'. Audit rows without one count as done only when the
    outbox has no unfinished row for the message; otherwise it is re-run so the executor resumes or marks it stuck."""
    finals = [r.decision for r in rows if r.decision.startswith("outcome:")]
    if not finals:
        return bool(rows) and not unfinished
    return finals[-1] != "outcome:paused"


MAX_RERUNS = 3  # an input whose outbox rows were claimed more than 1 + MAX_RERUNS times is given up on


def _unfinished_inputs(tools) -> tuple[set[str], set[str], set[str]]:
    """(input_ids to re-run, input_ids given up on, input_ids with a stuck row). A failed+stuck row is FINAL: ANY
    stuck row makes its input done (never re-run, never re-classified; the owner was already alerted).
    Running, pending and plain-failed rows are unfinished; their `attempts` count the re-runs.
    A store without an outbox (minimal fake) has none."""
    try:
        rows = [e for e in tools.store.outbox_list("!done", 100000) if e.input_id]
    except Exception:
        return set(), set(), set()
    unfinished, capped, stuck = set(), set(), set()
    for e in rows:
        if e.status == "failed" and e.result.get("stuck"):
            stuck.add(e.input_id)
        if e.status == "done" or (e.status == "failed" and e.result.get("stuck")):
            continue
        (capped if e.attempts > MAX_RERUNS else unfinished).add(e.input_id)
    return unfinished - capped - stuck, capped - stuck, stuck


def _alert_capped(tools, m) -> None:
    try:
        from ..core import executor
        executor.notify_owner(
            tools, f"I gave up on the email \"{m.subject}\" (id {m.id}) after {MAX_RERUNS} re-runs; it needs you. "
            "If the outbox row shows a done create_event, a calendar event may exist without a confirmation email.",
            origin="scheduler", purpose="alert", reason="input capped", swallow=True)
    except Exception:
        log.exception("capped alert failed")


def _sweep(tools) -> None:
    """Mark orphaned running rows stuck and alert once. Never breaks a tick."""
    try:
        from ..core import executor
        fn = getattr(executor, "sweep_orphans", None)  # core-builder adds it; absent = no-op
        if fn:
            fn(tools)
    except Exception:
        log.exception("sweep_orphans failed")


def _kv_get(tools, key: str) -> str:
    try:
        return tools.store.kv_get(key) or ""
    except Exception:  # a store without kv (minimal test fake) simply has no flag
        return ""


def _kv_set(tools, key: str, value: str) -> None:
    try:
        tools.store.kv_set(key, value)
    except Exception:
        pass


def _audit_once(tools, input_id: str, decision: str, tool: str, result: str, reason: str, input_text: str) -> None:
    try:
        from ..core.audit import audit
        now = tools.clock.now()
        item = InboundItem(id=f"{input_id}:{now.isoformat()}", source="scheduler", sender="scheduler",
                           subject=input_text, received_at=now)
        audit(tools, item, decision, tool, result, reason)
    except Exception:
        pass  # a failed audit write must not stop the tick


def _note_skip(tools, reason: str) -> None:
    """Gmail is switched off or Google is not connected: one audit row per state change, never per tick."""
    if _kv_get(tools, "poll_skip") == reason:
        return
    _kv_set(tools, "poll_skip", reason)
    _audit_once(tools, f"poll-skip:{reason}", "poll_skipped", "gmail.list_unread", reason,
                "Gmail is switched off or Google is not connected; polling resumes on its own",
                "mail polling")


def poll_once(tools: Toolbox) -> int:
    """Process unread mail through the pipeline. Returns the number of messages processed."""
    from ..core.pipeline import process_input  # lazy: core may still be in progress
    if tools.store.is_paused():
        return 0
    done = 0
    _sweep(tools)
    try:
        msgs = tools.gmail.list_unread(20)
    except ActionBlocked as b:
        _note_skip(tools, str(b.reason))
        return 0
    if _kv_get(tools, "poll_skip"):
        _kv_set(tools, "poll_skip", "")
    unfinished, capped, stuck = _unfinished_inputs(tools)
    for m in msgs:
        try:
            if m.id in stuck:
                continue
            if m.id in capped:  # no progress after MAX_RERUNS re-runs: stop, say so once (monitor card shows it too)
                if not _kv_get(tools, f"rerun_capped:{m.id}"):
                    _kv_set(tools, f"rerun_capped:{m.id}", "1")
                    _audit_once(tools, m.id, "rerun_capped", "poll", f"gave up after {MAX_RERUNS} re-runs",
                                "no progress; needs the owner", m.subject)
                    _alert_capped(tools, m)
                continue
            if _done(tools.store.audit_rows(m.id), m.id in unfinished):  # idempotent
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


def run_tick(tools: Toolbox) -> int:
    """One scheduler tick; returns the number of mail messages processed."""
    try:
        return poll_once(tools)
    except Exception:
        log.exception("poll once failed")
        return 0


def tick_seconds() -> int:
    """TICK_SECONDS (default 60); POLL_SECONDS is honoured when TICK_SECONDS is unset."""
    raw = os.environ.get("TICK_SECONDS") or os.environ.get("POLL_SECONDS") or "60"
    try:
        every = int(str(raw).strip())
    except (TypeError, ValueError):
        return 60
    return max(1, every)


def run_once(tools: Toolbox) -> tuple[int, list[str]]:
    """poll_once + run_due for `--once` and tests. Returns (messages processed, job keys acted on)."""
    from .jobs import run_due
    processed = run_tick(tools)
    try:
        jobs = run_due(tools)
    except Exception:  # run_due promises never to raise; belt and braces for the tick
        log.exception("run_due failed")
        jobs = []
    return processed, jobs


def run_loop(tools: Toolbox, every_seconds: int | None = None, on_cycle=None) -> None:
    from apscheduler.schedulers.blocking import BlockingScheduler

    from .jobs import run_due

    every = every_seconds or tick_seconds()
    _sweep(tools)  # startup: a previous runner may have died mid-action

    def job():
        run_tick(tools)  # poll errors are logged inside
        try:
            run_due(tools)
        except Exception:
            log.exception("run_due failed")
        if on_cycle:
            try:
                on_cycle()
            except Exception:
                log.exception("on_cycle failed")
    s = BlockingScheduler()
    s.add_job(job, "interval", seconds=every, next_run_time=tools.clock.now(), max_instances=1)
    try:
        s.start()
    except (KeyboardInterrupt, SystemExit):
        pass
