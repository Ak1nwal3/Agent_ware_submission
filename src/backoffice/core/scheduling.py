"""Slot choice and the booking email template. Prices come from find_service only (rule 2)."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from backoffice.contracts.config import BusinessConfig, Service
from backoffice.contracts.llm_steps import Extraction
from backoffice.contracts.tools import ActionBlocked, CalendarClient

from .blocked import calendar_hold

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


def is_day_only(cfg: BusinessConfig, dt: datetime) -> bool:
    """No time of day given: local 00:00, or the model answered 00:00Z.
    shortcut: a real 01:00 Lagos request is also outside hours, so nothing legitimate is lost."""
    l = local(cfg, dt)
    if (l.hour, l.minute) == (0, 0):
        return True
    return dt.tzinfo is not None and (dt.astimezone(timezone.utc).hour, dt.astimezone(timezone.utc).minute) == (0, 0)


def choose_slot(cfg: BusinessConfig, calendar: CalendarClient, extraction: Extraction,
                now: datetime) -> tuple[datetime, datetime] | None:
    svc = cfg.find_service(extraction.service or "")
    dur = timedelta(minutes=duration_min(cfg, svc))
    if extraction.requested_start is not None:
        s = local(cfg, extraction.requested_start)
        if not is_day_only(cfg, extraction.requested_start):  # explicit time: that slot or nothing, never another
            ok = s > now and in_hours(cfg, s, s + dur) and calendar.is_free(s, s + dur)  # the calendar client owns the buffer
            return (s, s + dur) if ok else None
        day = s
    else:
        day = local(cfg, now)
    for cand in calendar.find_free_slots(day, int(dur.total_seconds() // 60), 3):
        c = local(cfg, cand)
        if c > now:
            return c, c + dur
    return None


def _day(d: datetime) -> str:
    return d.strftime("%a %d %b")


def time_slots(cfg: BusinessConfig, calendar: CalendarClient, svc: Service, s: datetime, now: datetime
               ) -> list[datetime]:
    """The free slots on day s that render_time_question offers (also stored on the Thread, exec-p5). May raise."""
    midnight = s.replace(hour=0, minute=0, second=0, microsecond=0)
    dur = duration_min(cfg, svc)
    cands = [local(cfg, x) for x in calendar.find_free_slots(max(midnight, local(cfg, now)), dur, 3)]
    return [x for x in cands if x.date() == s.date() and x > now
            and in_hours(cfg, x, x + timedelta(minutes=dur))][:3]


def render_time_question(cfg: BusinessConfig, calendar: CalendarClient, svc: Service, s: datetime,
                         now: datetime) -> str:
    """Fixed templates, no LLM, no prices. s is local; 00:00 means no time given."""
    day = _day(s)
    c = f"Sorry, we have no free slot on {day}. Which other day suits you?"
    try:
        slots = time_slots(cfg, calendar, svc, s, now)
    except Exception as e:
        if isinstance(e, ActionBlocked) and calendar_hold(e.reason):
            raise  # calendar off: no customer email with unchecked times; the caller turns this into an owner ask
        rng = cfg.hours.get(_DAYS[s.weekday()], [])
        if not rng:
            return c
        return f"What time on {day} suits you? We are open {rng[0].open} to {rng[-1].close}."
    if not slots:
        return c
    t = [x.strftime("%H:%M") for x in slots]
    at = t[0] if len(t) == 1 else ", ".join(t[:-1]) + " or " + t[-1]
    a = f"We can fit your {svc.name} on {day} at {at}. Which time suits you?"
    return a if is_day_only(cfg, s) else f"{s.strftime('%H:%M')} is outside our opening hours. " + a


def _at(d: datetime) -> str:
    return f"{_day(d)} at {d.strftime('%H:%M')}"


def render_offer_question(cfg: BusinessConfig, calendar: CalendarClient, svc: Service, s: datetime,
                          now: datetime) -> tuple[str, list[datetime]]:
    """Fixed text, no LLM, no price. Returns the question and the slots offered (stored on the Thread)."""
    dur = duration_min(cfg, svc)
    try:
        n = local(cfg, now)
        cands = [local(cfg, x) for x in calendar.find_free_slots(max(s, n), dur, 3)]
        slots = [x for x in cands if x > n and x != s and in_hours(cfg, x, x + timedelta(minutes=dur))][:3]
    except Exception as e:
        if isinstance(e, ActionBlocked) and calendar_hold(e.reason):
            raise
        slots = []
    if not slots:
        return "Sorry, that time is already taken. Which other day or time suits you?", []
    t = [_at(x) for x in slots]
    lst = t[0] if len(t) == 1 else ", ".join(t[:-1]) + " or " + t[-1]
    word = "time" if len(t) == 1 else "times"
    verb = "is" if len(t) == 1 else "are"
    return (f"Sorry, {_at(s)} is already taken. The next free {word} for your {svc.name} {verb} {lst}. "
            "Please reply with the one you would like."), slots


def render_slot_declined_email(cfg: BusinessConfig, client_name: str | None, when: str) -> tuple[str, str]:
    """Fixed text: no price, no promise, no slot list (avoids a loop)."""
    body = (f"Hi {clean_name(client_name)},\n\nThank you for choosing a time. Unfortunately we cannot confirm "
            f"{when} for you. Please reply with another day or time that suits you and we will check it."
            f"\n\n{cfg.signature}\n\n{cfg.ai_disclosure}")
    return f"Re: your message to {cfg.business_name}", body


def clean_name(name: str | None) -> str:
    """Names are untrusted data: keep a short plain-letters name or fall back."""
    n = (name or "").strip()
    return n if re.fullmatch(r"[A-Za-z][A-Za-z .'\-]{0,39}", n) else "there"


def render_booking_email(cfg: BusinessConfig, service: Service, start: datetime, end: datetime,
                         client_name: str | None, extra_sections: tuple[str, ...] | list[str] = ()
                         ) -> tuple[str, str, list[tuple[str, float]]]:
    """extra_sections (exec-p5): code-rendered paragraphs for the other requests of the same email. Any price in
    them must ALSO go into the BookArgs line_items so the price check covers it (the caller does that)."""
    s, e = local(cfg, start), local(cfg, end)
    when = f"{s.strftime('%A %d %B %Y')}, {s.strftime('%H:%M')} to {e.strftime('%H:%M')}"
    price = f"{cfg.currency} {service.price:,.0f}"
    body = (f"Hi {clean_name(client_name)},\n\n"
            f"Your appointment at {cfg.business_name} is confirmed.\n\n"
            f"Service: {service.name}\nWhen: {when}\nPrice: {price}\n\n"
            + "".join(f"{x}\n\n" for x in extra_sections)
            + f"If you need to change it, just reply to this email.\n\n"
            f"{cfg.signature}\n\n{cfg.ai_disclosure}")
    return f"Booking confirmed: {service.name}", body, [(service.name, service.price)]


def render_clarify_email(cfg: BusinessConfig, client_name: str | None, question: str) -> str:
    return (f"Hi {clean_name(client_name)},\n\nThanks for contacting {cfg.business_name}. {question}\n\n"
            f"{cfg.signature}\n\n{cfg.ai_disclosure}")


def render_holding_email(cfg: BusinessConfig, client_name: str | None) -> tuple[str, str]:
    """Fixed template for complaints/refunds: no prices, no promise of any outcome (rules 2, 5)."""
    body = (f"Hi {clean_name(client_name)},\n\n"
            f"Thank you for your message to {cfg.business_name}. We have received it, and a person will "
            f"review it and reply to you.\n\n{cfg.signature}\n\n{cfg.ai_disclosure}")
    return f"Re: your message to {cfg.business_name}", body


def _tail(cfg: BusinessConfig) -> str:
    return f"{cfg.signature}\n\n{cfg.ai_disclosure}"


def quote_rows(cfg: BusinessConfig, lines: list[tuple[Service, int]]) -> tuple[str, float]:
    rows = "\n".join(f"{s.name}: {q} x {cfg.currency} {s.price:,.0f}" for s, q in lines)
    return rows, sum(s.price * q for s, q in lines)


def render_quote_email(cfg: BusinessConfig, client_name: str | None, lines: list[tuple[Service, int]]):
    """Fixed text: only list unit prices and their total appear (rule 2). Returns subject, body, line_items, total."""
    cur = cfg.currency
    rows, total = quote_rows(cfg, lines)
    body = (f"Hi {clean_name(client_name)},\n\nThank you for your interest in {cfg.business_name}. "
            f"Here is your quote:\n\n{rows}\n\nTotal: {cur} {total:,.0f}\n\n"
            f"These are our current prices. To book, just reply to this email with a day and time.\n\n{_tail(cfg)}")
    return f"Quote from {cfg.business_name}", body, [(s.name, s.price) for s, q in lines for _ in range(q)], total


def render_cancel_email(cfg: BusinessConfig, client_name: str | None, service: str, start: datetime) -> tuple[str, str]:
    s = local(cfg, start)
    body = (f"Hi {clean_name(client_name)},\n\nYour {service} appointment on {_at(s)} at {cfg.business_name} "
            f"has been cancelled as you asked. If you would like to book again, just reply to this email."
            f"\n\n{_tail(cfg)}")
    return f"Booking cancelled: {service}", body


def render_reschedule_email(cfg: BusinessConfig, service: Service, start: datetime, end: datetime,
                            client_name: str | None) -> tuple[str, str, list[tuple[str, float]]]:
    s, e = local(cfg, start), local(cfg, end)
    when = f"{s.strftime('%A %d %B %Y')}, {s.strftime('%H:%M')} to {e.strftime('%H:%M')}"
    body = (f"Hi {clean_name(client_name)},\n\nYour appointment at {cfg.business_name} has been moved.\n\n"
            f"Service: {service.name}\nNew time: {when}\nPrice: {cfg.currency} {service.price:,.0f}\n\n"
            f"If you need to change it again, just reply to this email.\n\n{_tail(cfg)}")
    return f"Booking moved: {service.name}", body, [(service.name, service.price)]


def answer_parts(cfg: BusinessConfig, topics, services: list[Service]) -> tuple[list[str], list[tuple[str, float]]]:
    """The config-only paragraphs of an answer (shared by the answer email and multi-ask sections)."""
    parts, items = [], []
    if "hours" in topics:
        rows = []
        for d, lab in zip(_DAYS, ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")):
            rng = cfg.hours.get(d, [])
            rows.append(f"{lab}: " + (", ".join(f"{r.open}-{r.close}" for r in rng) if rng else "closed"))
        parts.append("Opening hours:\n" + "\n".join(rows))
    if "address" in topics and cfg.contact.address:
        parts.append(f"Address: {cfg.contact.address}")
    if "contact" in topics:
        c = [x for x in (cfg.contact.email, cfg.contact.phone) if x]
        if c:
            parts.append("Contact: " + ", ".join(c))
    if "prices" in topics:
        parts.append("Prices:\n" + "\n".join(f"{s.name}: {cfg.currency} {s.price:,.0f} ({s.duration_min} min)" for s in services))
        items = [(s.name, s.price) for s in services]
    elif "services" in topics:
        parts.append("Our services:\n" + "\n".join(f"{s.name} ({s.duration_min} min)" for s in services))
    return parts, items


def render_answer_email(cfg: BusinessConfig, client_name: str | None, topics, services: list[Service]
                        ) -> tuple[str, list[tuple[str, float]]]:
    """Answer built from config only. services = the ones to list; topics decide what is shown."""
    parts, items = answer_parts(cfg, topics, services)
    if not parts:  # config has nothing for these topics: caller asks the owner
        return "", []
    body = (f"Hi {clean_name(client_name)},\n\nThank you for contacting {cfg.business_name}.\n\n"
            + "\n\n".join(parts) + f"\n\n{_tail(cfg)}")
    return body, items


_ZW = re.compile("[​-‏‪-‮⁠-⁤﻿]")


def render_owner_reply_email(cfg: BusinessConfig, text: str) -> tuple[str, str]:
    body = f"{_ZW.sub('', text).strip()}\n\n{cfg.signature}\n\n{cfg.ai_disclosure}"
    return f"Re: your message to {cfg.business_name}", body


_SPLIT = re.compile(r"\s*(?:,|&|\+|\band\b)\s*", re.I)
_ART = re.compile(r"^(?:a|an|the|some)\s+", re.I)


def split_services(cfg: BusinessConfig, name: str | None) -> list[Service] | None:
    """exec-p5: "cornrows and a haircut" -> both services. Only when there are 2+ pieces and EVERY piece matches the
    price list; plural stripping ("haircuts") happens only here, never in find_service. None = not a split."""
    pieces = [p for p in (_ART.sub("", x.strip()) for x in _SPLIT.split(name or "")) if p]
    if len(pieces) < 2:
        return None
    found = []
    for p in pieces:
        s = cfg.find_service(p) or (cfg.find_service(p[:-1]) if p.lower().endswith("s") else None)
        if s is None:
            return None
        found.append(s)
    return found


def quote_names(cfg: BusinessConfig, ext: Extraction) -> list[tuple[str, int]]:
    """(service name, quantity) pairs a quote is for: the items, else a split service, else the single service."""
    if ext.items:
        return [(li.name, li.quantity) for li in ext.items]
    sp = split_services(cfg, ext.service) if cfg.find_service(ext.service or "") is None else None
    return [(s.name, 1) for s in sp] if sp else [(ext.service, 1)] if ext.service else []
