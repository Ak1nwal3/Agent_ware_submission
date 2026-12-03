"""Google Calendar client. Business hours/buffer come from the BusinessConfig.

The config can change at runtime (owner onboarding apply, rule 14), so callers may pass a
``cfg_provider``: the live config is then resolved on every call and never cached here.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from ..contracts.config import BusinessConfig
from ..contracts.tools import CalendarEvent

log = logging.getLogger(__name__)
_MAX_PAGES = 10
_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


class GoogleCalendarClient:
    def __init__(self, cfg: BusinessConfig, service=None, calendar_id: str | None = None,
                 cfg_provider: Callable[[], BusinessConfig | None] | None = None):
        if service is None:
            from .google_auth import BASE_SCOPES, build_service, get_credentials
            service = build_service("calendar", "v3", get_credentials(BASE_SCOPES))
        self._svc, self._cfg = service, cfg
        self._cal = calendar_id or os.environ.get("GOOGLE_CALENDAR_ID", "primary")
        self._cfg_provider = cfg_provider

    def _live(self) -> BusinessConfig:
        """Current config: the provider's value, else the constructor cfg (never cached, never raises)."""
        if self._cfg_provider is None:
            return self._cfg
        try:
            live = self._cfg_provider()
        except Exception:  # a broken store must not break slot search: fall back to the start-up cfg
            return self._cfg
        return live or self._cfg

    @staticmethod
    def _zone(cfg: BusinessConfig) -> ZoneInfo:
        return ZoneInfo(cfg.timezone)

    def _busy(self, cfg: BusinessConfig, start: datetime, end: datetime) -> list:
        body = {"timeMin": start.isoformat(), "timeMax": end.isoformat(), "timeZone": cfg.timezone,
                "items": [{"id": self._cal}]}
        res = self._svc.freebusy().query(body=body).execute()
        return res["calendars"][self._cal].get("busy", [])

    def _free(self, cfg: BusinessConfig, start: datetime, end: datetime, ignore_event_id: str | None = None) -> bool:
        buf = timedelta(minutes=cfg.buffer_minutes)
        if ignore_event_id is None:
            return not self._busy(cfg, start - buf, end + buf)
        # Same busy rules as freebusy: cancelled and "transparent" (free) events do not block, all-day events do.
        token = None
        for _ in range(_MAX_PAGES):
            res = self._svc.events().list(calendarId=self._cal, timeMin=(start - buf).isoformat(),
                                          timeMax=(end + buf).isoformat(), singleEvents=True,
                                          pageToken=token).execute()
            if any(e.get("id") != ignore_event_id and e.get("status") != "cancelled"
                   and e.get("transparency") != "transparent" for e in res.get("items", [])):
                return False
            token = res.get("nextPageToken")
            if not token:
                return True
        log.warning("calendar is_free: %d pages without an end, treating the slot as busy", _MAX_PAGES)
        return False  # fail closed

    def is_free(self, start: datetime, end: datetime, ignore_event_id: str | None = None) -> bool:
        return self._free(self._live(), start, end, ignore_event_id)

    def find_free_slots(self, day: datetime, minutes: int, limit: int = 3) -> list[datetime]:
        cfg = self._live()
        day = day.astimezone(self._zone(cfg))
        out: list[datetime] = []
        for offset in range(14):  # shortcut: searches 14 days ahead, then gives up
            d = day + timedelta(days=offset)
            for r in cfg.hours.get(_DAYS[d.weekday()], []):
                oh, om = map(int, r.open.split(":"))
                ch, cm = map(int, r.close.split(":"))
                t = d.replace(hour=oh, minute=om, second=0, microsecond=0)
                close = d.replace(hour=ch, minute=cm, second=0, microsecond=0)
                while t + timedelta(minutes=minutes) <= close and len(out) < limit:
                    if t >= day and self._free(cfg, t, t + timedelta(minutes=minutes)):
                        out.append(t)
                    t += timedelta(minutes=30)  # shortcut: 30-min grid, one freebusy call per candidate
            if len(out) >= limit:
                break
        return out

    def _when(self, cfg: BusinessConfig, dt: datetime) -> dict:
        return {"dateTime": dt.isoformat(), "timeZone": cfg.timezone}

    def create_event(self, event: CalendarEvent) -> str:
        cfg = self._live()
        body = {"summary": event.title, "start": self._when(cfg, event.start),
                "end": self._when(cfg, event.end)}
        if event.attendee_email:
            body["attendees"] = [{"email": event.attendee_email}]
        return self._svc.events().insert(calendarId=self._cal, body=body).execute()["id"]

    def move_event(self, event_id: str, start: datetime, end: datetime) -> None:
        cfg = self._live()
        self._svc.events().patch(calendarId=self._cal, eventId=event_id,
                                 body={"start": self._when(cfg, start),
                                       "end": self._when(cfg, end)}).execute()

    def cancel_event(self, event_id: str) -> None:  # calendar events only; email is never deleted
        self._svc.events().delete(calendarId=self._cal, eventId=event_id).execute()
