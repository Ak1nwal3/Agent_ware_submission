"""M4 criterion 1: the demo clock compresses business durations only, never `now()`.

Formula: wait = business duration * (minutes_per_day / 1440). minutes_per_day=2 gives
3 business days = 6 real minutes, 24 business hours = 2 real minutes, 30 business minutes = 2.5 s.
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fakes import FakeClock

from backoffice.contracts.config import DemoMode
from backoffice.store.clock import SystemClock

LAGOS = "Africa/Lagos"


def demo(minutes_per_day: float = 2.0) -> DemoMode:
    return DemoMode(enabled=True, minutes_per_day=minutes_per_day)


def test_demo_clock_compresses_days_hours_and_minutes():
    clock = SystemClock(LAGOS, demo=demo())
    assert clock.delta(days=3) == timedelta(minutes=6)
    assert clock.delta(hours=24) == timedelta(minutes=2)
    assert clock.delta(minutes=30) == timedelta(seconds=2.5)


def test_demo_clock_sums_components_before_compressing():
    clock = SystemClock(LAGOS, demo=demo())
    assert clock.delta(days=1, hours=12) == timedelta(minutes=3)


@pytest.mark.parametrize("kwargs", [{}, {"days": 3}, {"hours": 24}, {"minutes": 30}])
def test_disabled_demo_mode_is_identity(kwargs):
    clock = SystemClock(LAGOS, demo=DemoMode(enabled=False, minutes_per_day=2))
    expected = timedelta(**{"days": kwargs.get("days", 0), "hours": kwargs.get("hours", 0),
                            "minutes": kwargs.get("minutes", 0)})
    assert clock.delta(**kwargs) == expected
    assert SystemClock(LAGOS).delta(**kwargs) == expected  # no DemoMode at all


@pytest.mark.parametrize("mpd", [0, 0.0, -1, -1440])
def test_nonsense_minutes_per_day_falls_back_to_identity(mpd):
    clock = SystemClock(LAGOS, demo=demo(mpd))
    assert clock.delta(days=3) == timedelta(days=3)
    assert clock.delta(hours=24) == timedelta(hours=24)


def test_now_is_real_and_aware_in_the_config_timezone():
    for dm in (None, demo()):
        clock = SystemClock(LAGOS, demo=dm)
        before = datetime.now(ZoneInfo(LAGOS)) - timedelta(seconds=2)
        now = clock.now()
        assert now.tzinfo == ZoneInfo(LAGOS)
        assert now.utcoffset() == timedelta(hours=1)
        assert before <= now <= datetime.now(ZoneInfo(LAGOS)) + timedelta(seconds=2)
        # demo mode never moves "now": only delta() is compressed
        assert (clock.delta(days=1) == timedelta(minutes=2)) is bool(dm and dm.enabled)


def test_fake_clock_demo_math_matches_system_clock():
    now = datetime(2026, 11, 30, 8, 0, tzinfo=ZoneInfo(LAGOS))
    fake = FakeClock(now, demo=demo())
    assert fake.now() == now
    assert fake.delta(days=3) == timedelta(minutes=6)
    assert fake.delta(hours=24) == timedelta(minutes=2)
    assert fake.delta(minutes=30) == timedelta(seconds=2.5)
    later = now + timedelta(minutes=6)
    fake.set_now(later)
    assert fake.now() == later


def test_fake_clock_without_demo_is_identity():
    fake = FakeClock()
    assert fake.delta(days=3) == timedelta(days=3)
    assert fake.delta(hours=24) == timedelta(hours=24)
    assert FakeClock(demo=DemoMode(enabled=False, minutes_per_day=2)).delta(days=1) == timedelta(days=1)
    assert FakeClock(demo=DemoMode(enabled=True, minutes_per_day=0)).delta(days=1) == timedelta(days=1)
