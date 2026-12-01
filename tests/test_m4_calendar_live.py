"""M4 criterion 16 (carried-in): a saved config reaches the calendar without a restart.

`build_tools` hands `GoogleCalendarClient` a live config provider, so hours/buffer changed by an
onboarding apply are visible on the next `find_free_slots`/`is_free` call.
"""
from datetime import timedelta

from fakes import NOW, FakeClock, load_cfg

from backoffice.store.sqlite import SqliteStore
from backoffice.tools import factory
from backoffice.tools.calendar import GoogleCalendarClient


class FakeFreeBusy:
    """No busy blocks: slot availability comes only from the configured opening hours."""

    def __init__(self):
        self.queries = 0

    def freebusy(self):
        return self

    def query(self, body):
        self.body = body
        return self

    def execute(self):
        self.queries += 1
        return {"calendars": {"primary": {"busy": []}}}


def test_build_tools_calendar_sees_a_saved_config_without_a_restart(monkeypatch):
    monkeypatch.delenv("GOOGLE_CALENDAR_ID", raising=False)
    # machine independent: pretend a base-scope token is saved so the fake client path is taken
    monkeypatch.setattr(factory, "_base_connected", lambda: True)
    service = FakeFreeBusy()
    real = GoogleCalendarClient
    monkeypatch.setattr(factory, "GmailClient", lambda *a, **k: object())
    monkeypatch.setattr(factory, "GoogleCalendarClient",
                        lambda cfg, **kw: real(cfg, service=service, **kw))

    cfg = load_cfg()
    store = SqliteStore(":memory:")
    _mail, calendar, _sheets = factory.build_tools(cfg, store, FakeClock())

    before = calendar.find_free_slots(NOW, 45, limit=3)
    assert [s.strftime("%H:%M") for s in before] == ["09:00", "09:30", "10:00"]
    assert all(s.date() == NOW.date() for s in before)

    new_cfg = cfg.model_copy(deep=True)
    new_cfg.hours["mon"] = []  # close Monday: the next call must use this, not the start-up copy
    store.save_config(new_cfg)

    after = calendar.find_free_slots(NOW, 45, limit=3)
    assert after and all(s.date() == (NOW + timedelta(days=1)).date() for s in after)
    assert service.queries > len(before)
