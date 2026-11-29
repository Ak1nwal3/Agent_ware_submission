"""The single Clock. Demo mode (days -> minutes) is M4; delta() is identity for now."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


class SystemClock:
    def __init__(self, tz: str = "Africa/Lagos"):
        self._tz = ZoneInfo(tz)

    def now(self) -> datetime:
        return datetime.now(self._tz)

    def delta(self, days: float = 0, hours: float = 0, minutes: float = 0) -> timedelta:
        return timedelta(days=days, hours=hours, minutes=minutes)
