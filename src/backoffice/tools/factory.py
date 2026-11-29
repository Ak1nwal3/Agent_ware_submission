from __future__ import annotations

from .calendar import GoogleCalendarClient
from .gmail import GmailClient
from .pause_guard import GuardedCalendar, GuardedMail, GuardedSheets
from .sheets import NullSheets


def build_tools(cfg, store, clock):
    return (GuardedMail(GmailClient(), store, cfg, clock),
            GuardedCalendar(GoogleCalendarClient(cfg), store),
            GuardedSheets(NullSheets(), store))
