"""Proactive jobs: fixed-template reminders, follow-ups and owner reports.

No LLM-written customer text (rule 6/8): every customer body is a code template with
`cfg.signature` + `cfg.ai_disclosure` and no amounts. Recipients come from stored rows, never from
LLM text. The only model call in a proactive send is the existing `tone_polite` self-check.

Sends go through `act.Ctx` (one retry, audited) so pause / rate limit / AI-disclosure gates apply.
Never raises: every attempt audits with a `job:*` input id and returns an ActResult.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Callable

from backoffice.contracts.actions import Action, SendReplyArgs, SheetsRowArgs
from backoffice.contracts.db import Booking, Client, Quote, Thread
from backoffice.contracts.llm_steps import ActResult
from backoffice.contracts.pipeline import InboundItem, Toolbox
from backoffice.contracts.tools import ActionBlocked

from . import act as A
from . import owner_text as OT
from .audit import audit
from .blocked import blocked_text, is_hold, service_of
from .scheduling import clean_name, local
from . import executor as X

MAX_OWNER_TEXT = 1400  # WhatsApp reports stay well under the 1600 char message limit


# ---- small helpers ---------------------------------------------------------------------------
def _item(id: str, now: datetime, sender: str, subject: str, thread_id: str | None = None) -> InboundItem:
    return InboundItem(id=id, source="scheduler", sender=sender or "", subject=subject[:120],
                       received_at=now, thread_id=thread_id)


def _ge(a: datetime, b: datetime) -> bool:
    """a >= b, treating naive datetimes as UTC (same rule as the store)."""
    a = a if a.tzinfo else a.replace(tzinfo=timezone.utc)
    b = b if b.tzinfo else b.replace(tzinfo=timezone.utc)
    return a >= b


def _gt(a: datetime, b: datetime) -> bool:
    """a > b, treating naive datetimes as UTC (same rule as the store)."""
    a = a if a.tzinfo else a.replace(tzinfo=timezone.utc)
    b = b if b.tzinfo else b.replace(tzinfo=timezone.utc)
    return a > b


def _date_key(raw: str) -> str:
    """Document date -> ISO 'YYYY-MM-DD', or '' when it is not a date."""
    try:
        return date.fromisoformat((raw or "").strip()[:10]).isoformat()
    except Exception:
        return ""


def _client(tools: Toolbox, client_id) -> Client | None:
    try:
        return tools.store.get_client(client_id)
    except Exception:
        return None


def _client_email(tools: Toolbox, client_id) -> str:
    c = _client(tools, client_id)
    return (c.email or "").strip() if c else ""


def _greeting(client: Client | None) -> str:
    return clean_name(client.name if client else None)


def _safe(fn: Callable[[], None]) -> None:
    """A bookkeeping write must never break a job (the audit row already records what happened)."""
    try:
        fn()
    except Exception:
        pass


def _audit_facts(tools: Toolbox, since: datetime) -> list:
    try:
        return [r for r in tools.store.audit_rows() if _ge(r.time, since)]
    except Exception:
        return []


def _is_failure(decision: str) -> bool:
    d = decision or ""
    return d in ("failed", "tool_error") or d.endswith("_failed")


# ---- fixed customer templates (no prices, no LLM) -------------------------------------------
def _reminder_text(cfg, booking: Booking, client: Client | None) -> tuple[str, str]:
    s = local(cfg, booking.start)
    subject = f"Reminder: {booking.service} on {s.strftime('%a %d %b %Y')}"
    body = (f"Hi {_greeting(client)},\n\n"
            f"A reminder that your {booking.service} at {cfg.business_name} is booked for "
            f"{s.strftime('%A %d %B %Y')} at {s.strftime('%H:%M')}.\n"
            "If you need to change it, just reply to this email.\n\n"
            f"{cfg.signature}\n\n{cfg.ai_disclosure}")
    return subject, body


def _followup_thread_text(cfg, client: Client | None) -> tuple[str, str]:
    subject = f"Re: your message to {cfg.business_name}"
    body = (f"Hi {_greeting(client)},\n\n"
            "I am following up on my earlier message. If you still need anything, just reply to this "
            "email and we will help.\n\n"
            f"{cfg.signature}\n\n{cfg.ai_disclosure}")
    return subject, body


def _followup_quote_text(cfg, client: Client | None, when: str) -> tuple[str, str]:
    subject = f"Re: your message to {cfg.business_name}"
    body = (f"Hi {_greeting(client)},\n\n"
            f"I am following up on the quote I sent on {when}. If you would like to go ahead, just "
            "reply to this email and we will arrange it.\n\n"
            f"{cfg.signature}\n\n{cfg.ai_disclosure}")
    return subject, body


# ---- the single send path -------------------------------------------------------------------
def _deliver(tools: Toolbox, item: InboundItem, kind: str, to: str, subject: str, body: str,
             thread_id: str | None, sent_reason: str, label: str, mark_sent: Callable[[], None],
             mark_blocked: Callable[[], None], dedupe_within: timedelta) -> ActResult:
    """self-check -> guarded send. `kind` is 'reminder' or 'followup' (audit decision prefix)."""
    ctx = A.Ctx(item, tools, origin="scheduler")
    if {"reminder": "reminder", "followup": "follow_up"}[kind] not in tools.config.autonomy.acts_alone:
        audit(tools, item, f"job_{kind}_skipped", "", "not in acts_alone", "owner rules: not allowed alone", ())
        return ActResult(outcome="ignored", detail="not in acts_alone")
    try:  # rule 12: a pause stops the model call AND every mark, so Resume still sends exactly once
        paused = tools.store.is_paused()
    except Exception:  # a store hiccup must not crash: fall through to the normal (guarded) path
        paused = False
    if paused:
        audit(tools, item, "job_paused", "", "paused", "global pause; nothing sent, retried after resume", ())
        return ActResult(outcome="paused", detail="paused; nothing sent")

    try:  # belt-and-braces: a swallowed mark_sent failure must not resend the same entity
        now = tools.clock.now()
        for row in tools.store.audit_rows(item.id):
            if row.decision == f"job_{kind}_sent" and _gt(row.time, now - dedupe_within):
                # strict '>': a send exactly one full period ago is not a duplicate, so a legitimate
                # second follow-up on the boundary still goes out.
                audit(tools, item, f"job_{kind}_skipped", "", "already sent",
                      "already sent within this period", ())
                return ActResult(outcome="ignored", detail="already sent within this period")
    except Exception:  # a read failure falls through to the normal send path
        pass

    try:
        check = X.run_self_check(item, tools, to=to, body=body, raise_on_error=True, audit_row=False)
        issues = "; ".join(check.issues) or "template checked"
    except Exception as e:
        check, issues = None, f"self-check error ({type(e).__name__})"
    passed = bool(check is not None and check.passed)
    audit(tools, item, "self_check:" + ("pass" if passed else "fail"), "",
          check.model_dump_json() if check is not None else issues, issues, ctx.flags)

    def blocked(why: str) -> ActResult:
        audit(tools, item, f"job_{kind}_blocked", "self_check", why, "not sent to the customer", ctx.flags)
        ctx.alert(f"{label} was not sent: {why}. Nothing went to the customer.", f"{label} not sent")
        _safe(mark_blocked)
        return ActResult(outcome="failed", detail=why)

    if check is None:  # transient self-check fault: never drop the entity, retry on a later tick
        why = "self-check unavailable"
        audit(tools, item, f"job_{kind}_failed", "self_check", f"{why} ({issues})",
              "transient self-check fault; entity left due", ctx.flags)
        _alert_once(tools, ctx, f"job_scheck_alert:{item.id}", f"{label} not sent",
                    f"{label} could not be checked ({issues}). Nothing was sent and it will be retried.")
        return ActResult(outcome="failed", detail=why)

    if not passed:
        return blocked(f"self-check failed: {issues}")

    try:
        X.unwrap(X.execute(Action(kind="send_reply", origin="scheduler", provenance=f"job:{kind}", input_id=item.id,
                                  args=SendReplyArgs(reply_type={"reminder": "reminder", "followup": "follow_up"}[kind],
                                                     to=to, subject=subject, body=body, thread_id=thread_id)),
                           tools, ctx=ctx, check=check, reason=sent_reason))
    except ActionBlocked as b:
        if b.reason == "paused":
            audit(tools, item, "job_paused", "gmail.send", "paused", "global pause; nothing sent, retried after resume",
                  ctx.flags)
            return ActResult(outcome="paused", detail="paused; nothing sent")
        if is_hold(b.reason):  # switched off / not connected: wait and retry on a later tick, never drop, no alert
            audit(tools, item, "job_held", "gmail.send", f"held: {service_of(b.reason)}",
                  "service switched off or not connected; nothing sent, retried on a later tick", ctx.flags)
            return ActResult(outcome="paused", detail="held")
        if b.reason == "rate_limited":
            why = "rate limited; nothing sent, retried on a later tick"
            audit(tools, item, f"job_{kind}_failed", "gmail.send", why, "hourly email limit reached", ctx.flags)
            _rate_limit_alert(tools, ctx, label)
            return ActResult(outcome="failed", detail=why)
        audit(tools, item, f"job_{kind}_failed", "gmail.send", f"blocked: {b.reason}",
              "send gate refused the message", ctx.flags)
        ctx.alert(f"{label} blocked by the send gate ({blocked_text(b.reason)}). Nothing went to the customer.", f"{label} not sent")
        _safe(mark_blocked)
        return ActResult(outcome="failed", detail=b.reason)
    except Exception as e:
        why = "send failed twice"
        audit(tools, item, f"job_{kind}_failed", "gmail.send", f"{why} ({type(e).__name__})",
              "one retry already made; giving up on this attempt", ctx.flags)
        ctx.alert(f"{label} could not be sent after one retry ({type(e).__name__}). Nothing went to the "
                  "customer.", f"{label} not sent")
        _safe(mark_blocked)
        return ActResult(outcome="failed", detail=why)

    _safe(mark_sent)
    audit(tools, item, f"job_{kind}_sent", "gmail.send", "sent", sent_reason, ctx.flags)
    return ActResult(outcome="acted", detail=sent_reason)


def _alert_once(tools: Toolbox, ctx: A.Ctx, key: str, title: str, text: str) -> None:
    """At most one owner alert per entity per hour for a self-healing fault (state-key watermark)."""
    hour = tools.clock.now().strftime("%Y-%m-%dT%H")
    try:
        if tools.store.get_state(key) == hour:
            return
        tools.store.set_state(key, hour)
    except Exception:
        pass
    ctx.alert(text, title)


def _rate_limit_alert(tools: Toolbox, ctx: A.Ctx, label: str) -> None:
    """One alert per entity per hour: the entity stays due and is retried once the window clears."""
    _alert_once(tools, ctx, f"job_alert:{ctx.item.id}", "Email limit reached",
                f"{label} is waiting: the hourly email limit is reached. Nothing was sent and it will be "
                "retried when the limit clears.")


# ---- jobs -----------------------------------------------------------------------------------
def send_appointment_reminder(tools: Toolbox, booking: Booking) -> ActResult:
    now = tools.clock.now()
    client = _client(tools, booking.client_id)
    to = ((client.email or "").strip() if client else "")
    item = _item(f"job:reminder:{booking.id}", now, to, "appointment reminder")

    def skipped(why: str, handled: bool = False) -> ActResult:
        audit(tools, item, "job_reminder_skipped", "", why, "no reminder sent", ())
        if handled:
            _safe(lambda: _set_reminder_sent(tools, booking))
        return ActResult(outcome="ignored", detail=why)

    if booking.status != "confirmed":
        return skipped(f"booking is {booking.status}")
    if booking.reminder_sent:
        return skipped("reminder already sent")
    if _ge(now, booking.start):
        return skipped("booking is not in the future")
    if "@" not in to:
        return skipped("no stored client email", handled=True)

    subject, body = _reminder_text(tools.config, booking, client)
    return _deliver(tools, item, "reminder", to, subject, body, None,
                    sent_reason="appointment reminder inside the reminder window",
                    label="Reminder", mark_sent=lambda: _set_reminder_sent(tools, booking),
                    mark_blocked=lambda: _set_reminder_sent(tools, booking),
                    dedupe_within=timedelta(days=3650))  # a reminder is one per booking, ever


def _set_reminder_sent(tools: Toolbox, booking: Booking) -> None:
    # shortcut: no get_booking in the Store contract, so re-read by start time; only the flag changes on
    # the fresh row, and a booking cancelled meanwhile is left untouched.
    fresh = next((b for b in tools.store.bookings_between(booking.start, booking.start + timedelta(seconds=1))
                  if b.id == booking.id), None)
    if fresh is None or fresh.status != "confirmed":
        return
    fresh.reminder_sent = True
    tools.store.update_booking(fresh)


def _thread_by_id(tools: Toolbox, thread_id) -> Thread | None:
    try:
        for t in tools.store.list_threads():
            if t.id == thread_id:
                return t
    except Exception:
        pass
    return None


def _chase_due(tools: Toolbox, key: str, now: datetime) -> bool:
    """Rule 7 spacing: never chase the same entity twice inside one `after_days` period.

    The scheduler's quote due math uses `sent_at`, which does not move after a follow-up, so this
    watermark is the second line of defence against a double send (and survives a restart)."""
    try:
        raw = tools.store.get_state(key)
        if not raw:
            return True
        last = local(tools.config, datetime.fromisoformat(raw))
        return _ge(now, last + tools.clock.delta(days=tools.config.follow_ups.after_days))
    except Exception:  # no watermark, garbage, or no clock: fall through to the scheduler's check
        return True


def _mark_chase(tools: Toolbox, key: str, now: datetime) -> None:
    try:
        tools.store.set_state(key, now.isoformat())
    except Exception:
        pass


def send_followup(tools: Toolbox, thread: Thread, quote: Quote | None = None) -> ActResult:
    """Reply chase (thread) or quote chase (quote not None). Same fixed-template send path."""
    now = tools.clock.now()
    return _chase_quote(tools, thread, quote, now) if quote is not None else _chase_thread(tools, thread, now)


def _chase_thread(tools: Toolbox, thread: Thread, now: datetime) -> ActResult:
    cfg = tools.config
    client = _client(tools, thread.client_id) if thread else None
    to = ((client.email or "").strip() if client else "")
    gid = thread.gmail_thread_id if thread else ""
    item = _item(f"job:followup:thread:{thread.id if thread else None}", now, to, "reply follow-up", gid or None)
    tag = (thread.id if thread is not None and thread.id is not None
           else (thread.gmail_thread_id if thread else ""))
    key = f"job:followup:last:thread:{tag}"

    def skipped(why: str, handled: bool = False) -> ActResult:
        audit(tools, item, "job_followup_skipped", "", why, "no follow-up sent", ())
        if handled and thread is not None:
            _safe(lambda: _touch_thread(tools, thread, now))
        return ActResult(outcome="ignored", detail=why)

    if thread is None:
        return skipped("no thread row")
    if thread.client_said_no or thread.status == "stopped":
        return skipped("customer already declined")
    if thread.follow_ups_sent >= cfg.follow_ups.max_follow_ups:
        return skipped("follow-up limit reached")
    if not gid:
        return skipped("no gmail thread id", handled=True)
    if "@" not in to:
        return skipped("no stored client email", handled=True)
    if not _chase_due(tools, key, now):  # already chased inside this period: silent no-op, nothing attempted
        return ActResult(outcome="ignored", detail="follow-up period has not elapsed")

    subject, body = _followup_thread_text(cfg, client)

    def sent() -> None:
        thread.follow_ups_sent += 1
        thread.last_activity = now
        tools.store.upsert_thread(thread)
        _mark_chase(tools, key, now)

    return _deliver(tools, item, "followup", to, subject, body, gid,
                    sent_reason="reply chase in a thread waiting on the customer", label="Follow-up",
                    mark_sent=sent, mark_blocked=lambda: _touch_thread(tools, thread, now),
                    dedupe_within=tools.clock.delta(days=cfg.follow_ups.after_days))


def _touch_thread(tools: Toolbox, thread: Thread, now: datetime) -> None:
    """Mark handled without touching the send counter: re-due only after another full period."""
    thread.last_activity = now
    tools.store.upsert_thread(thread)


def _chase_quote(tools: Toolbox, thread: Thread | None, quote: Quote, now: datetime) -> ActResult:
    cfg = tools.config
    client = _client(tools, quote.client_id)
    to = ((client.email or "").strip() if client else "")
    th = thread if (thread is not None and thread.id == quote.thread_id) else _thread_by_id(tools, quote.thread_id)
    gid = th.gmail_thread_id if th else ""
    key = f"job:followup:last:quote:{quote.id}"
    item = _item(f"job:followup:quote:{quote.id}", now, to, "quote follow-up", gid or None)

    def skipped(why: str, handled: bool = False) -> ActResult:
        audit(tools, item, "job_followup_skipped", "", why, "no follow-up sent", ())
        if handled:
            _safe(lambda: _stop_quote(tools, quote))
        return ActResult(outcome="ignored", detail=why)

    if quote.status != "sent":
        return skipped(f"quote is {quote.status}")
    if quote.follow_ups_sent >= cfg.follow_ups.max_follow_ups:
        return skipped("follow-up limit reached")
    if quote.sent_at is None:
        return skipped("quote has no sent date")
    if not gid:
        return skipped("no gmail thread id", handled=True)
    if "@" not in to:
        return skipped("no stored client email", handled=True)
    if not _chase_due(tools, key, now):  # already chased inside this period: silent no-op, nothing attempted
        return ActResult(outcome="ignored", detail="follow-up period has not elapsed")

    when = local(cfg, quote.sent_at).strftime("%d %b %Y")
    subject, body = _followup_quote_text(cfg, client, when)

    def sent() -> None:
        quote.follow_ups_sent += 1
        tools.store.upsert_quote(quote)
        _mark_chase(tools, key, now)
        if th is not None:
            _touch_thread(tools, th, now)

    return _deliver(tools, item, "followup", to, subject, body, gid,
                    sent_reason="quote chase for a sent quote", label="Follow-up",
                    mark_sent=sent, mark_blocked=lambda: _stop_quote(tools, quote),
                    dedupe_within=tools.clock.delta(days=cfg.follow_ups.after_days))


def _stop_quote(tools: Toolbox, quote: Quote) -> None:
    """Stop chasing a quote whose follow-up was refused, without faking the send counter."""
    quote.status = "stopped"
    tools.store.upsert_quote(quote)


# ---- owner reports --------------------------------------------------------------------------
def _daily_facts(tools: Toolbox, since: datetime, now: datetime) -> dict:
    cfg = tools.config
    start = local(cfg, now).replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    try:
        bookings = len([b for b in tools.store.bookings_between(start, end) if b.status == "confirmed"])
    except Exception:
        bookings = 0
    try:
        quotes = tools.store.list_quotes()
    except Exception:
        quotes = []
    sent = sum(1 for q in quotes if q.sent_at is not None and _ge(q.sent_at, since))
    try:
        docs = tools.store.list_documents()
    except Exception:
        docs = []
    lo, hi = local(cfg, since).date().isoformat(), local(cfg, now).date().isoformat()
    documents = sum(1 for d in docs if _date_key(d.date) and lo <= _date_key(d.date) <= hi)
    try:
        pending = tools.store.list_approvals("pending")
    except Exception:
        pending = []
    approvals = [(a.id, a.action_proposed or "") for a in pending]
    rows = _audit_facts(tools, since)
    new_inputs = len({r.input_id for r in rows if r.decision == "input_received"})
    failures = sum(1 for r in rows if _is_failure(r.decision))
    return {"new_inputs": new_inputs, "bookings": bookings, "quotes_sent": sent, "documents": documents,
            "approvals": approvals, "failures": failures}


def _weekly_facts(tools: Toolbox, since: datetime, now: datetime) -> dict:
    cfg = tools.config
    try:
        bookings = len([b for b in tools.store.bookings_between(since, now) if b.status == "confirmed"])
    except Exception:
        bookings = 0
    try:
        quotes = tools.store.list_quotes()
    except Exception:
        quotes = []
    in_week = [q for q in quotes if q.sent_at is not None and _ge(q.sent_at, since) and not _ge(q.sent_at, now)]
    won = [q for q in in_week if q.status == "won"]
    try:
        docs = tools.store.list_documents()
    except Exception:
        docs = []
    lo, hi = local(cfg, since).date().isoformat(), local(cfg, now).date().isoformat()
    documents = sum(1 for d in docs if _date_key(d.date) and lo <= _date_key(d.date) <= hi)
    try:
        pending = len(tools.store.list_approvals("pending"))
    except Exception:
        pending = 0
    try:
        waiting_owner = len(tools.store.list_threads("waiting_owner"))
    except Exception:
        waiting_owner = 0
    rows = _audit_facts(tools, since)
    failures = sum(1 for r in rows if _is_failure(r.decision))
    return {"bookings": bookings, "quotes_sent": len(in_week), "quotes_won": len(won),
            "documents": documents, "open_issues": pending + waiting_owner, "failures": failures}


def _send_owner_text(tools: Toolbox, item: InboundItem, text: str, decision: str, reason: str) -> ActResult:
    """Owner-chat report through the queue-aware owner channel. Never raises."""
    ctx = A.Ctx(item, tools, origin="scheduler")
    try:
        res = X.notify_owner(tools, text, ctx=ctx, origin="scheduler", purpose="report", reason=reason)
        status = getattr(res, "status", "sent")
        audit(tools, item, decision, "owner.send", f"{status}: {len(text)} chars", reason, ())
        return ActResult(outcome="acted", detail=f"{reason} ({status})")
    except Exception as e:
        why = f"owner send failed ({type(e).__name__})"
        audit(tools, item, decision, "owner.send", f"failed: {type(e).__name__}", why, ())
        return ActResult(outcome="failed", detail=why)


def send_daily_summary(tools: Toolbox, since: datetime, now: datetime) -> ActResult:
    cfg = tools.config
    day = local(cfg, now).strftime("%Y-%m-%d")
    item = _item(f"job:daily:{day}", now, OT.owner_key(cfg), "daily summary")
    try:
        facts = _daily_facts(tools, since, now)
        text = OT.daily_summary(cfg.business_name, local(cfg, now).strftime("%a %d %b"), **facts)
    except Exception as e:
        why = f"summary facts unavailable ({type(e).__name__})"
        audit(tools, item, "job_daily_summary", "", why, "nothing sent to the owner", ())
        return ActResult(outcome="failed", detail=why)
    return _send_owner_text(tools, item, text, "job_daily_summary", "daily summary")


def send_weekly_report(tools: Toolbox, since: datetime, now: datetime) -> ActResult:
    cfg = tools.config
    iso = local(cfg, now).isocalendar()
    week = f"{iso.year}-W{iso.week:02d}"
    item = _item(f"job:weekly:{week}", now, OT.owner_key(cfg), "weekly report")
    try:
        facts = _weekly_facts(tools, since, now)
        text = OT.weekly_report(cfg.business_name, week, **facts)
    except Exception as e:
        why = f"report facts unavailable ({type(e).__name__})"
        audit(tools, item, "job_weekly_report", "", why, "nothing sent to the owner", ())
        return ActResult(outcome="failed", detail=why)

    result = _send_owner_text(tools, item, text, "job_weekly_report", "weekly report")

    row = [local(cfg, now).date().isoformat(), facts["bookings"], facts["quotes_sent"],
           facts["quotes_won"], facts["documents"], facts["open_issues"]]
    try:
        X.unwrap(X.execute(Action(kind="sheets_row", origin="scheduler", input_id=item.id,
                                  args=SheetsRowArgs(tab="report", row=row)), tools, item=item, autonomy_decided=True))
        audit(tools, item, "job_weekly_report", "sheets.append_row", "ok", "report row appended", ())
    except ActionBlocked as b:  # a Sheets failure never blocks the WhatsApp report
        audit(tools, item, "job_weekly_report", "sheets.append_row", f"blocked: {b.reason}",
              "WhatsApp report already sent", ())
    except Exception as e:
        audit(tools, item, "job_weekly_report", "sheets.append_row", f"failed: {type(e).__name__}",
              "WhatsApp report already sent", ())
    return result
