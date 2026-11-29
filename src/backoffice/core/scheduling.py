<<<<<<< HEAD
"""Slot choice and the booking email template. Prices come from find_service only (rule 2)."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from backoffice.contracts.config import BusinessConfig, Service
from backoffice.contracts.llm_steps import Extraction
from backoffice.contracts.tools import CalendarClient

_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _tz(cfg: BusinessConfig):
    try:
        return ZoneInfo(cfg.timezone)
    except Exception:  # shortcut: tzdata missing on Windows -> fixed UTC+1, install `tzdata` to fix
        return timezone(timedelta(hours=1))


def local(cfg: BusinessConfig, dt: datetime) -> datetime:
    return dt.replace(tzinfo=_tz(cfg)) if dt.tzinfo is None else dt.astimezone(_tz(cfg))


def duration_min(cfg: BusinessConfig, svc: Service | None) -> int:
    return svc.duration_min if svc else cfg.appointment_minutes


def in_hours(cfg: BusinessConfig, start: datetime, end: datetime) -> bool:
    s, e = local(cfg, start), local(cfg, end)
    if s.date() != e.date():
        return False
    return any(r.open <= s.strftime("%H:%M") and e.strftime("%H:%M") <= r.close
               for r in cfg.hours.get(_DAYS[s.weekday()], []))


def choose_slot(cfg: BusinessConfig, calendar: CalendarClient, extraction: Extraction,
                now: datetime) -> tuple[datetime, datetime] | None:
    svc = cfg.find_service(extraction.service or "")
    dur = timedelta(minutes=duration_min(cfg, svc))
    buf = timedelta(minutes=cfg.buffer_minutes)
    if extraction.requested_start is not None:
        s = local(cfg, extraction.requested_start)
        if s > now and in_hours(cfg, s, s + dur) and calendar.is_free(s - buf, s + dur + buf):
            return s, s + dur
        day = s
    else:
        day = local(cfg, now)
    for cand in calendar.find_free_slots(day, int(dur.total_seconds() // 60), 3):
        c = local(cfg, cand)
        if c > now:
            return c, c + dur
    return None


def clean_name(name: str | None) -> str:
    """Names are untrusted data: keep a short plain-letters name or fall back."""
    n = (name or "").strip()
    return n if re.fullmatch(r"[A-Za-z][A-Za-z .'\-]{0,39}", n) else "there"


def render_booking_email(cfg: BusinessConfig, service: Service, start: datetime, end: datetime,
                         client_name: str | None) -> tuple[str, str, list[tuple[str, float]]]:
    s, e = local(cfg, start), local(cfg, end)
    when = f"{s.strftime('%A %d %B %Y')}, {s.strftime('%H:%M')} to {e.strftime('%H:%M')}"
    price = f"{cfg.currency} {service.price:,.0f}"
    body = (f"Hi {clean_name(client_name)},\n\n"
            f"Your appointment at {cfg.business_name} is confirmed.\n\n"
            f"Service: {service.name}\nWhen: {when}\nPrice: {price}\n\n"
            f"If you need to change it, just reply to this email.\n\n"
            f"{cfg.signature}\n\n{cfg.ai_disclosure}")
    return f"Booking confirmed: {service.name}", body, [(service.name, service.price)]


def render_clarify_email(cfg: BusinessConfig, client_name: str | None, question: str) -> str:
    return (f"Hi {clean_name(client_name)},\n\nThanks for contacting {cfg.business_name}. {question}\n\n"
            f"{cfg.signature}\n\n{cfg.ai_disclosure}")
=======
"""Slot choice and outbound email text, rendered in code.

Prices are never written by the LLM (rule 2): ``booking_confirmation`` reads
``Service.price`` through the caller's ``find_service`` result and returns the line items the
self-check must verify. Every customer email carries ``cfg.ai_disclosure`` (rule 8).
"""
from __future__ import annotations

from datetime import datetime, timedelta

from ..contracts.config import BusinessConfig, Service
from ..contracts.pipeline import InboundItem
from ..contracts.tools import CalendarClient

_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _naive(value: datetime) -> datetime:
    return value.replace(tzinfo=None) if value.tzinfo is not None else value


def _minutes(hhmm: str) -> int:
    return int(hhmm[:2]) * 60 + int(hhmm[3:5])


def _safe_name(name: str | None) -> str:
    if not name:
        return "there"
    return " ".join(name.replace("\r", " ").replace("\n", " ").split())[:80] or "there"


def format_amount(cfg: BusinessConfig, amount: float) -> str:
    if float(amount).is_integer():
        return f"{cfg.currency} {amount:,.0f}"
    return f"{cfg.currency} {amount:,.2f}"


def within_hours(cfg: BusinessConfig, start: datetime, end: datetime) -> bool:
    start, end = _naive(start), _naive(end)
    if start.date() != end.date():
        return False
    windows = cfg.hours.get(_WEEKDAYS[start.weekday()], [])
    start_min = start.hour * 60 + start.minute
    end_min = end.hour * 60 + end.minute + (1 if end.second or end.microsecond else 0)
    return any(_minutes(w.open) <= start_min and end_min <= _minutes(w.close) for w in windows)


def validate_slot(start: datetime | None, end: datetime | None, now: datetime) -> str | None:
    """Return a reason string when the requested time is unusable, else None."""
    if start is None:
        return "no requested start time"
    start = _naive(start)
    if start < _naive(now) - timedelta(minutes=5):
        return "requested time is in the past"
    if end is not None:
        end = _naive(end)
        if end <= start:
            return "end time is before the start time"
    return None


def pick_slot(
    calendar: CalendarClient,
    cfg: BusinessConfig,
    day: datetime,
    minutes: int,
    requested_start: datetime | None = None,
) -> tuple[datetime, datetime] | None:
    """Use the requested slot if it is inside opening hours and free; else the next free slot."""
    duration = timedelta(minutes=minutes)
    if requested_start is not None:
        start = _naive(requested_start)
        end = start + duration
        if within_hours(cfg, start, end) and calendar.is_free(start, end):
            return start, end
    free = calendar.find_free_slots(_naive(day), minutes, limit=1)
    if not free:
        return None
    start = free[0]
    return start, start + duration


def booking_confirmation(
    cfg: BusinessConfig,
    service: Service,
    start: datetime,
    end: datetime,
    client_name: str | None = None,
) -> tuple[str, str, list[tuple[str, float]]]:
    """Return ``(subject, body, line_items)``. Price text comes only from config."""
    start, end = _naive(start), _naive(end)
    subject = f"Booking confirmed: {service.name} at {cfg.business_name}"
    lines = [
        f"Hello {_safe_name(client_name)},",
        "",
        f"Your {service.name} appointment is confirmed.",
        "",
        f"Date: {start:%A %d %B %Y}",
        f"Time: {start:%H:%M} to {end:%H:%M}",
        f"Price: {format_amount(cfg, service.price)}",
    ]
    if cfg.contact.address:
        lines.append(f"Where: {cfg.contact.address}")
    lines += [
        "",
        "If this time no longer works, reply to this email and we will help.",
        "",
        cfg.signature,
        "",
        cfg.ai_disclosure,
    ]
    return subject, "\n".join(lines), [(service.name, float(service.price))]


def clarify_email(cfg: BusinessConfig, item: InboundItem, question: str) -> tuple[str, str]:
    subject = f"Re: {item.subject}" if item.subject else f"Question from {cfg.business_name}"
    body = "\n".join([
        "Hello,",
        "",
        " ".join(question.split()),
        "",
        cfg.signature,
        "",
        cfg.ai_disclosure,
    ])
    return subject, body


def holding_reply(cfg: BusinessConfig, item: InboundItem) -> tuple[str, str, list[tuple[str, float]]]:
    """Fixed template for complaints/refunds (M2 wires this to the approval flow)."""
    subject = f"Re: {item.subject}" if item.subject else f"We received your message: {cfg.business_name}"
    body = "\n".join([
        "Hello,",
        "",
        "Thank you for your message. We have received it and a member of the team will review it "
        "and get back to you as soon as possible.",
        "",
        cfg.signature,
        "",
        cfg.ai_disclosure,
    ])
    return subject, body, []
>>>>>>> ca2eb7e (messages)
