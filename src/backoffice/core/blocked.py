"""Plain-language handling of ActionBlocked reasons (m6-google-link section 5.1). Pure, no I/O.
Hold reasons behave like a pause: nothing is dropped or half-sent, the work waits and is retried."""
from __future__ import annotations

STALE_TEXT = ("This email came to your previous Google account, so nothing was sent. "
              "Reject it, or write to the customer yourself.")
OWNER_TASK_STALE_TEXT = ("This bulk email was planned under your previous Google account, so nothing was sent. "
                         "Reject it and plan it again.")
STALE_KEY = "google_stale_approvals"  # kv: JSON list of approval ids from the previous account

_NAMES = {"gmail": "Gmail", "calendar": "Google Calendar", "sheets": "Google Sheets", "docs": "Google Docs"}


def is_hold(reason: str) -> bool:
    r = reason or ""
    return r.startswith("service_off:") or r == "not_connected"


def is_pause_like(reason: str) -> bool:
    """The outcome is `paused` (retry later), not `failed`: global pause or a hold."""
    return reason == "paused" or is_hold(reason)


def service_of(reason: str) -> str:
    """gmail | calendar | sheets | docs for service_off:<name>; google for not_connected (and anything else)."""
    r = reason or ""
    if r.startswith("service_off:"):
        name = r.split(":", 1)[1]
        if name in _NAMES:
            return name
    return "google"


def calendar_hold(reason: str) -> bool:
    return is_hold(reason) and service_of(reason) in ("calendar", "google")


def sheets_hold(reason: str) -> bool:
    return is_hold(reason) and service_of(reason) in ("sheets", "google")


def blocked_text(reason: str) -> str:
    r = reason or ""
    if r == "paused":
        return "I am paused (send resume)."
    if r == "rate_limited":
        return "the hourly email limit was reached"
    if r == "no_disclosure":
        return "the email was missing the AI notice"
    if r == "not_connected":
        return "Google is not connected. Connect it in Integrations."
    if r.startswith("service_off:"):
        name = _NAMES.get(r.split(":", 1)[1])
        if name:
            return f"{name} is switched off in Integrations."
    return "blocked"
