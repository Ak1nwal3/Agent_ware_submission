<<<<<<< HEAD
"""Google Calendar client. Business hours/buffer come from the BusinessConfig."""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ..contracts.config import BusinessConfig
from ..contracts.tools import CalendarEvent

_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


class GoogleCalendarClient:
    def __init__(self, cfg: BusinessConfig, service=None, calendar_id: str | None = None):
        if service is None:
            from googleapiclient.discovery import build
            from .google_auth import get_credentials
            service = build("calendar", "v3", credentials=get_credentials(), cache_discovery=False)
        self._svc, self._cfg = service, cfg
        self._cal = calendar_id or os.environ.get("GOOGLE_CALENDAR_ID", "primary")
        self._tz = ZoneInfo(cfg.timezone)

    def _busy(self, start: datetime, end: datetime) -> list:
        body = {"timeMin": start.isoformat(), "timeMax": end.isoformat(), "timeZone": self._cfg.timezone,
                "items": [{"id": self._cal}]}
        res = self._svc.freebusy().query(body=body).execute()
        return res["calendars"][self._cal].get("busy", [])

    def is_free(self, start: datetime, end: datetime) -> bool:
        buf = timedelta(minutes=self._cfg.buffer_minutes)
        return not self._busy(start - buf, end + buf)

    def find_free_slots(self, day: datetime, minutes: int, limit: int = 3) -> list[datetime]:
        day = day.astimezone(self._tz)
        out: list[datetime] = []
        for offset in range(14):  # shortcut: searches 14 days ahead, then gives up
            d = day + timedelta(days=offset)
            for r in self._cfg.hours.get(_DAYS[d.weekday()], []):
                oh, om = map(int, r.open.split(":"))
                ch, cm = map(int, r.close.split(":"))
                t = d.replace(hour=oh, minute=om, second=0, microsecond=0)
                close = d.replace(hour=ch, minute=cm, second=0, microsecond=0)
                while t + timedelta(minutes=minutes) <= close and len(out) < limit:
                    if t >= day and self.is_free(t, t + timedelta(minutes=minutes)):
                        out.append(t)
                    t += timedelta(minutes=30)  # shortcut: 30-min grid, one freebusy call per candidate
            if len(out) >= limit:
                break
        return out

    def _when(self, dt: datetime) -> dict:
        return {"dateTime": dt.isoformat(), "timeZone": self._cfg.timezone}

    def create_event(self, event: CalendarEvent) -> str:
        body = {"summary": event.title, "start": self._when(event.start), "end": self._when(event.end)}
        if event.attendee_email:
            body["attendees"] = [{"email": event.attendee_email}]
        return self._svc.events().insert(calendarId=self._cal, body=body).execute()["id"]

    def move_event(self, event_id: str, start: datetime, end: datetime) -> None:
        self._svc.events().patch(calendarId=self._cal, eventId=event_id,
                                 body={"start": self._when(start), "end": self._when(end)}).execute()

    def cancel_event(self, event_id: str) -> None:  # calendar events only; email is never deleted
        self._svc.events().delete(calendarId=self._cal, eventId=event_id).execute()
=======
"""Placeholder Calendar client for M1.

Implements ``contracts.tools.CalendarClient`` in memory, so booking works without Google
OAuth or network access. The real Calendar API client is swapped in at the ``Toolbox``
construction site after M1.

Behaviour:
- ``hours`` comes from ``BusinessConfig.hours`` (missing day = closed).
- ``buffer_minutes`` is enforced between back-to-back events.
- ``create_event`` refuses an overlapping slot, like a real calendar would.
- ``cancel_event`` removes a *calendar event* only; email is never deleted (rule 4).
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from itertools import count

from ..contracts.config import TimeRange, Weekday
from ..contracts.tools import CalendarEvent

_WEEKDAYS: tuple[Weekday, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DEFAULT_HOURS: dict[Weekday, list[TimeRange]] = {
    d: [TimeRange(open="09:00", close="18:00")] for d in _WEEKDAYS
}


def _at(day: datetime, hhmm: str) -> datetime:
    return day.replace(hour=int(hhmm[:2]), minute=int(hhmm[3:5]), second=0, microsecond=0)


class InMemoryCalendarClient:
    def __init__(
        self,
        hours: dict[Weekday, list[TimeRange]] | None = None,
        buffer_minutes: int = 0,
        grid_minutes: int = 30,
    ) -> None:
        self._events: dict[str, CalendarEvent] = {}
        self._hours = hours if hours is not None else _DEFAULT_HOURS
        self._buffer = timedelta(minutes=buffer_minutes)
        self._grid = timedelta(minutes=max(1, grid_minutes))
        self._ids = count(1)

    # ---- inspection (not part of CalendarClient) --------------------------------------
    @property
    def events(self) -> list[CalendarEvent]:
        return list(self._events.values())

    def get_event(self, event_id: str) -> CalendarEvent | None:
        return self._events.get(event_id)

    # ---- CalendarClient ---------------------------------------------------------------
    def is_free(self, start: datetime, end: datetime) -> bool:
        if end <= start:
            return False
        return not self._overlaps_any(start, end)

    def find_free_slots(self, day: datetime, minutes: int, limit: int = 3) -> list[datetime]:
        """Earliest free starts on ``day`` inside opening hours, on a fixed grid."""
        if minutes <= 0 or limit <= 0:
            return []
        weekday = _WEEKDAYS[day.weekday()]
        duration = timedelta(minutes=minutes)
        slots: list[datetime] = []
        for window in self._hours.get(weekday, []):
            cursor = _at(day, window.open)
            close = _at(day, window.close)
            while cursor + duration <= close:
                if self.is_free(cursor, cursor + duration):
                    slots.append(cursor)
                    if len(slots) >= limit:
                        return slots
                cursor += self._grid
        return slots

    def create_event(self, event: CalendarEvent) -> str:
        if not self.is_free(event.start, event.end):
            raise ValueError("slot not free")
        event_id = f"evt-{next(self._ids)}"
        self._events[event_id] = event.model_copy(update={"id": event_id})
        return event_id

    def move_event(self, event_id: str, start: datetime, end: datetime) -> None:
        event = self._events[event_id]  # KeyError = unknown event
        if end <= start:
            raise ValueError("end before start")
        if self._overlaps_any(start, end, exclude=event_id):
            raise ValueError("slot not free")
        self._events[event_id] = event.model_copy(update={"start": start, "end": end})

    def cancel_event(self, event_id: str) -> None:
        self._events.pop(event_id, None)

    # ---- internals --------------------------------------------------------------------
    def _overlaps_any(self, start: datetime, end: datetime, exclude: str | None = None) -> bool:
        for event_id, event in self._events.items():
            if event_id == exclude:
                continue
            busy_start = event.start - self._buffer
            busy_end = event.end + self._buffer
            if busy_start < end and start < busy_end:
                return True
        return False
>>>>>>> ca2eb7e (messages)
