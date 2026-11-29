"""Tool implementations behind ``contracts.tools`` Protocols.

M1 ships in-memory placeholders (``InMemoryMailClient``, ``InMemoryCalendarClient``) plus
``SheetsStub``; the real Google clients replace them once M1 is proven end to end.
``guarded_mail`` is the only constructor the app should use for outbound email.
"""
from .calendar import InMemoryCalendarClient
from .gmail import InMemoryMailClient
from .pause_guard import PauseGuardedMail, guarded_mail
from .sheets import SheetsStub

__all__ = [
    "InMemoryCalendarClient",
    "InMemoryMailClient",
    "PauseGuardedMail",
    "SheetsStub",
    "guarded_mail",
]
