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
            from .google_auth import BASE_SCOPES, get_credentials
            service = build("calendar", "v3", credentials=get_credentials(BASE_SCOPES), cache_discovery=False)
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
