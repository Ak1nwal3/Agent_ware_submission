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
