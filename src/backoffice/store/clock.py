<<<<<<< HEAD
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
=======
"""The only source of time (AGENTS.md). Demo mode compresses days into minutes."""
from __future__ import annotations

from datetime import datetime, timedelta

from ..contracts.config import BusinessConfig


class SystemClock:
    def now(self) -> datetime:
        return datetime.now()

    def delta(self, days: float = 0, hours: float = 0, minutes: float = 0) -> timedelta:
        return timedelta(days=days, hours=hours, minutes=minutes)


class DemoClock(SystemClock):
    """``delta(days=1)`` becomes ``minutes_per_day`` real minutes (spec §5 demo mode)."""

    def __init__(self, minutes_per_day: float = 2.0) -> None:
        self._minutes_per_day = max(0.01, float(minutes_per_day))

    def delta(self, days: float = 0, hours: float = 0, minutes: float = 0) -> timedelta:
        return timedelta(minutes=days * self._minutes_per_day + minutes, hours=hours)


def build_clock(cfg: BusinessConfig) -> SystemClock:
    if cfg.demo_mode.enabled:
        return DemoClock(cfg.demo_mode.minutes_per_day)
    return SystemClock()
>>>>>>> ca2eb7e (messages)
