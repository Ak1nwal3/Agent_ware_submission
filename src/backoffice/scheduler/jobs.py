"""Proactive scheduler jobs (M4): reminders, quote/reply chasing, daily summary, weekly report.

`run_due(tools, now=None)` selects due work from the Store, calls one core.proactive function per
entity (core owns the guarded send, the self-check and the per-entity audit row) and returns the
job keys it dispatched. Every job is isolated and `run_due` never raises, so one bad row can never
stop the tick. Idempotency comes from the entity flags (`reminder_sent`, `follow_ups_sent`,
`status`) and the store watermarks; the scheduler itself never sends anything.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta

log = logging.getLogger("scheduler.jobs")

# Outcomes that mean the entity is handled now: watermark may move, no retry on the next tick.
_DONE_OUTCOMES = {"acted", "queued", "sent"}
_MAX_TICK_JOBS = 200  # hard stop for a corrupt dataset; the next tick continues


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _as(ref: datetime, dt: datetime | None) -> datetime | None:
    """Normalize dt to ref's tz-awareness. Ordering only: stored values are never rewritten."""
    if dt is None:
        return None
    if ref.tzinfo is None:
        return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=ref.tzinfo)


def _parse_dt(raw: str | None) -> datetime | None:
    """Watermarks are strings: garbage means "no watermark", never a crash."""
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None


def _outcome(res) -> str:
    if isinstance(res, str):
        return res
    return str(getattr(res, "outcome", "") or "")


def _done(res) -> bool:
    return _outcome(res) in _DONE_OUTCOMES


def _core():
    """Lazy import: core.proactive is built by core-builder; nothing is imported on an idle tick."""
    from importlib import import_module
    return import_module("..core.proactive", __package__)


def _cap(due: list, job: str) -> list:
    """Bound one job's work per tick: a corrupt dataset must never flood the mail queue."""
    if len(due) > _MAX_TICK_JOBS:
        log.warning("%s: %d due entities, handling the first %d this tick", job, len(due), _MAX_TICK_JOBS)
        return due[:_MAX_TICK_JOBS]
    return due


def appointment_reminders(tools, now: datetime) -> list[str]:
    """One reminder per confirmed, future, not-yet-reminded booking inside the reminder window."""
    cfg, acted = tools.config, []
    horizon = now + tools.clock.delta(hours=cfg.reminder_hours_before)
    due = []
    for b in tools.store.bookings_between(now, horizon):
        start = _as(now, b.start)
        if b.status == "confirmed" and not b.reminder_sent and start is not None and start > now:
            due.append(b)
    if not due:
        return acted
    send_appointment_reminder = _core().send_appointment_reminder
    for b in _cap(due, "reminders"):
        try:
            res = send_appointment_reminder(tools, b)
        except Exception:
            log.exception("reminder for booking %s failed", b.id)
            continue
        if b.id is None:
            continue
        if _done(res):  # core's _set_reminder_sent already flags it (re-read, safe)
            acted.append(f"reminder:{b.id}")
    return acted


def quote_chasing(tools, now: datetime) -> list[str]:
    """Sent quotes whose follow-up delay elapsed, once per quote, capped by max_follow_ups."""
    cfg, store, acted = tools.config, tools.store, []
    max_fups = cfg.follow_ups.max_follow_ups
    threads = {t.id: t for t in store.list_threads()}
    due = []
    for q in store.list_quotes("sent"):
        if q.sent_at is None or q.follow_ups_sent >= max_fups or q.thread_id is None:
            continue
        thread = threads.get(q.thread_id)
        if thread is None or thread.status == "stopped" or thread.client_said_no:
            continue
        sent_at = _as(now, q.sent_at)
        if sent_at is None:
            continue
        anchor = sent_at
        if q.follow_ups_sent > 0:
            # the first chase does not move sent_at: wait another full period after it
            anchor = max(anchor, _as(now, thread.last_activity) or sent_at)
        if anchor + tools.clock.delta(days=cfg.follow_ups.after_days) > now:
            continue
        due.append((q, thread))
    if not due:
        return acted
    send_followup = _core().send_followup
    for q, thread in _cap(due, "quote_chasing"):
        try:
            res = send_followup(tools, thread, q)
        except Exception:
            log.exception("quote follow-up for quote %s failed", q.id)
            continue
        if _done(res) and q.id is not None:
            acted.append(f"followup:quote:{q.id}")
    return acted


def reply_chasing(tools, now: datetime) -> list[str]:
    """Threads waiting on the client with no sent quote (quote chasing owns those)."""
    cfg, store, acted = tools.config, tools.store, []
    max_fups = cfg.follow_ups.max_follow_ups
    # any quote owns its thread, whatever its status: a chase blocked/stopped earlier this tick must
    # not make the same thread eligible for a reply chase too
    quoted = {q.thread_id for q in store.list_quotes() if q.thread_id is not None}
    due = []
    # re-read AFTER the quote sends: a quote sent this tick changes the thread and the quote set
    for t in store.list_threads("waiting_client"):
        if t.client_said_no or t.follow_ups_sent >= max_fups or t.id is None or t.id in quoted:
            continue
        last = _as(now, t.last_activity)
        if last is None or last + tools.clock.delta(days=cfg.follow_ups.after_days) > now:
            continue
        due.append(t)
    if not due:
        return acted
    send_followup = _core().send_followup
    for t in _cap(due, "reply_chasing"):
        try:
            res = send_followup(tools, t, None)
        except Exception:
            log.exception("thread follow-up for thread %s failed", t.id)
            continue
        if _done(res):
            acted.append(f"followup:thread:{t.id}")
    return acted


def daily_summary(tools, now: datetime) -> list[str]:
    """Once per business day, at or after SUMMARY_HOUR (default 18:00, clock timezone)."""
    hour = min(23, max(0, _env_int("SUMMARY_HOUR", 18)))
    target = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=hour)
    if now < target:
        return []
    store = tools.store
    last = _as(now, _parse_dt(store.get_state("last_daily_summary_at")))
    if last is not None and last >= target:
        return []  # already sent for this business day
    since = last if last is not None else now - tools.clock.delta(days=1)
    try:
        res = _core().send_daily_summary(tools, since, now)
    except Exception:
        log.exception("daily summary failed")
        return []
    if not _done(res):
        return []  # paused/rate limited/failed: retry on a later tick
    try:
        store.set_state("last_daily_summary_at", now.isoformat())
    except Exception:
        log.exception("could not store daily summary watermark")
        return []
    return [f"daily:{now.date().isoformat()}"]


def _weekly_target(now: datetime, weekday: int, hour: int) -> datetime:
    """Most recent occurrence (<= now) of `weekday` at `hour`."""
    day = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=hour)
    day -= timedelta(days=(day.weekday() - weekday) % 7)
    if day > now:
        day -= timedelta(days=7)
    return day


def weekly_report(tools, now: datetime) -> list[str]:
    """Once a week (default Monday 08:00), reporting since the previous report."""
    weekday = _env_int("REPORT_WEEKDAY", 0)
    if not 0 <= weekday <= 6:  # Monday=0; a bad env value must not crash the tick
        weekday = 0
    target = _weekly_target(now, weekday, min(23, max(0, _env_int("REPORT_HOUR", 8))))
    store = tools.store
    last = _as(now, _parse_dt(store.get_state("last_weekly_report_at")))
    if last is not None and last >= target:
        return []
    if last is not None and last.date() == now.date():
        return []  # never two reports on one day (a catch-up send just before the hour)
    since = last if last is not None else now - tools.clock.delta(days=7)
    try:
        res = _core().send_weekly_report(tools, since, now)
    except Exception:
        log.exception("weekly report failed")
        return []
    if not _done(res):
        return []
    try:
        store.set_state("last_weekly_report_at", now.isoformat())
    except Exception:
        log.exception("could not store weekly report watermark")
        return []
    iso = now.isocalendar()
    return [f"weekly:{iso.year}-W{iso.week:02d}"]


_JOBS = (appointment_reminders, quote_chasing, reply_chasing, daily_summary, weekly_report)
_MAIL_JOBS = (appointment_reminders, quote_chasing, reply_chasing)  # these send customer email


def _kv(tools, key: str) -> str:
    try:
        return tools.store.kv_get(key) or ""
    except Exception:
        return ""


def _mail_held(tools) -> str:
    """Why customer-mail jobs must wait ("" = they may run): Gmail switched off or Google not connected."""
    if _kv(tools, "svc_off:gmail") == "1":
        return "service_off:gmail"
    return _kv(tools, "poll_skip")


def _note_held(tools, now: datetime, reason: str) -> None:
    """One `jobs_held` audit row per state change, deduped through kv `jobs_held`."""
    if _kv(tools, "jobs_held") == reason:
        return
    try:
        tools.store.kv_set("jobs_held", reason)
        from ..contracts.pipeline import InboundItem
        from ..core.audit import audit
        item = InboundItem(id=f"jobs-held:{reason}:{now.isoformat()}", source="scheduler", sender="scheduler",
                           subject="proactive jobs", received_at=now)
        audit(tools, item, "jobs_held", "gmail.send", reason,
              "Gmail is switched off or Google is not connected; reminders and follow-ups wait and run later")
    except Exception:
        log.exception("could not note held jobs")


def run_due(tools, now: datetime | None = None) -> list[str]:
    """Run every due job once. Returns the job keys acted on; never raises.

    Order matters: reminders, quote chasing, reply chasing, then the summaries. Reply chasing
    re-reads the Store after quote chasing so the same thread is never chased twice.
    """
    try:
        now = now or tools.clock.now()
    except Exception:
        log.exception("scheduler has no clock")
        return []
    acted: list[str] = []
    held = _mail_held(tools)
    if held:
        _note_held(tools, now, held)
    elif _kv(tools, "jobs_held"):
        try:
            tools.store.kv_set("jobs_held", "")
        except Exception:
            pass
    for job in _JOBS:
        if held and job in _MAIL_JOBS:
            continue
        try:
            acted.extend(job(tools, now) or [])
        except Exception:
            log.exception("scheduler job %s failed", job.__name__)
    if acted:
        log.info("scheduler acted on %d job(s): %s", len(acted), ", ".join(acted[:20]))
    return acted
