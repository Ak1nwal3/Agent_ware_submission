"""The single Clock. Demo mode compresses business durations (1 day -> minutes_per_day);
now() always returns the real time: Twilio windows, audit times and report dates stay real."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ..contracts.config import DemoMode

_MINUTES_PER_DAY = 24 * 60


class SystemClock:
    def __init__(self, tz: str = "Africa/Lagos", demo: DemoMode | None = None):
        self._tz = ZoneInfo(tz)
        self.demo = demo  # read by the /monitor badge

    def now(self) -> datetime:
        return datetime.now(self._tz)

    def delta(self, days: float = 0, hours: float = 0, minutes: float = 0) -> timedelta:
        """Business-time duration -> real duration to wait. Identity unless demo mode is enabled."""
        business = timedelta(days=days, hours=hours, minutes=minutes)
        factor = self._factor()
        return business * factor if factor != 1.0 else business

    def _factor(self) -> float:
        mpd = getattr(self.demo, "minutes_per_day", None)
        if not (self.demo and self.demo.enabled):
            return 1.0
        try:
            mpd = float(mpd)
        except (TypeError, ValueError):
            return 1.0
        if mpd <= 0:  # nonsense config: fall back to real time rather than firing everything at once
            return 1.0
        return mpd / _MINUTES_PER_DAY
