"""Inline buttons for owner messages. Data comes only from code values (approval ids, fixed commands),
never from email/customer text. Channels without buttons (Twilio) ignore them; text keeps the options."""
from __future__ import annotations

from backoffice.contracts.tools import Button


def _b(label: str, data: str) -> Button:
    return Button(label=label, data=data)


def task(aid: int) -> list[list[Button]]:
    aid = int(aid)
    return [[_b("Approve", f"a:{aid}:1"), _b("Edit", f"a:{aid}:2")],
            [_b("Reject", f"a:{aid}:3"), _b("Skip", f"s:{aid}")]]


def yes_cancel(aid: int) -> list[list[Button]]:
    aid = int(aid)  # explicit id, so a tap can never land on another task
    return [[_b("Yes, do it", f"a:{aid}:1"), _b("Cancel", f"a:{aid}:3")]]


def menu(paused: bool) -> list[list[Button]]:
    return [[_b("Pending", "m:pending"), _b("Today", "m:today")],
            [_b("Profile", "m:profile"), _b("Resume", "m:resume") if paused else _b("Pause", "m:pause")]]


def send(owner, text: str, buttons: list[list[Button]] | None = None):
    """send_to_owner with optional buttons. No fallback: a retry after a partial send would double-send."""
    return owner.send_to_owner(text, buttons=buttons)
