<<<<<<< HEAD
"""Single choke point: every write checks the pause flag (rule 12); sends go through gates.check_send."""
from __future__ import annotations

from ..contracts.gates import check_send
from ..contracts.tools import ActionBlocked


class _Paused:
    _store = None

    def _pause(self) -> None:
        if self._store.is_paused():
            raise ActionBlocked("paused")


class GuardedMail(_Paused):
    def __init__(self, inner, store, cfg, clock):
        self._i, self._store, self._cfg, self._clock = inner, store, cfg, clock

    def list_unread(self, max_results: int = 20):
        return self._i.list_unread(max_results)

    def send(self, to, subject, body, thread_id=None) -> str:
        check_send(self._store, self._cfg, self._clock, body)
        mid = self._i.send(to, subject, body, thread_id)
        self._store.record_email_sent(self._clock.now())
        return mid

    def create_draft(self, to, subject, body) -> str:
        check_send(self._store, self._cfg, self._clock, body)
        return self._i.create_draft(to, subject, body)  # drafts are not sent: not counted for the rate limit

    def add_label(self, message_id, label) -> None:
        self._pause()
        self._i.add_label(message_id, label)

    def mark_read(self, message_id) -> None:
        self._pause()
        self._i.mark_read(message_id)


class GuardedCalendar(_Paused):
    def __init__(self, inner, store):
        self._i, self._store = inner, store
        self._created: set[str] = set()  # shortcut: per-process only; a restart loses rollback rights

    def is_free(self, start, end):
        return self._i.is_free(start, end)

    def find_free_slots(self, day, minutes, limit=3):
        return self._i.find_free_slots(day, minutes, limit)

    def create_event(self, event) -> str:
        self._pause()
        eid = self._i.create_event(event)
        self._created.add(eid)
        return eid

    def move_event(self, event_id, start, end) -> None:
        self._pause()
        self._i.move_event(event_id, start, end)

    def cancel_event(self, event_id) -> None:
        if event_id not in self._created:  # rolling back our own just-created event is allowed while paused
            self._pause()
        self._i.cancel_event(event_id)
        self._created.discard(event_id)


class GuardedSheets(_Paused):
    def __init__(self, inner, store):
        self._i, self._store = inner, store

    def append_row(self, tab, row) -> str:
        self._pause()
        return self._i.append_row(tab, row)

    def update_cell(self, tab, row_ref, column, value) -> None:
        self._pause()
        self._i.update_cell(tab, row_ref, column, value)
=======
"""The single choke point for outbound email (rules 7, 8, 12).

``PauseGuardedMail`` wraps any ``MailClient``. Every outbound effect goes through
``contracts.gates.check_send`` first: paused -> rate limit -> AI disclosure. It then calls
the real client and records the send for the hourly counter.

Core maps ``ActionBlocked`` to ``ActResult``:
- ``paused`` -> outcome ``paused``
- ``rate_limited`` / ``no_disclosure`` -> outcome ``failed``
and writes an audit row either way.
"""
from __future__ import annotations

import logging

from ..contracts.config import BusinessConfig
from ..contracts.db import Store
from ..contracts.gates import check_send
from ..contracts.tools import ActionBlocked, Clock, MailClient, MailMessage, MailLabel

_log = logging.getLogger(__name__)


class PauseGuardedMail:
    def __init__(self, inner: MailClient, store: Store, config: BusinessConfig, clock: Clock) -> None:
        self._inner = inner
        self._store = store
        self._config = config
        self._clock = clock

    # Reads are not outgoing effects; the pause flag stops actions, not observation.
    def list_unread(self, max_results: int = 20) -> list[MailMessage]:
        return self._inner.list_unread(max_results)

    def send(self, to: str, subject: str, body: str, thread_id: str | None = None) -> str:
        check_send(self._store, self._config, self._clock, body)
        message_id = self._inner.send(to, subject, body, thread_id)
        try:
            self._store.record_email_sent(self._clock.now())
        except Exception:
            # The email is already out. Raising here would make core retry and send a duplicate,
            # which is worse than an under-counted rate limit (rule 11: never half-send twice).
            _log.exception("failed to record sent email; counter may undercount")
        return message_id

    def create_draft(self, to: str, subject: str, body: str) -> str:
        # A draft is still an outbound artefact: same pause/rate/disclosure gate, but it is
        # not an outgoing email so it does not consume the hourly send budget.
        check_send(self._store, self._config, self._clock, body)
        return self._inner.create_draft(to, subject, body)

    def add_label(self, message_id: str, label: MailLabel) -> None:
        if self._store.is_paused():  # labels mutate the mailbox (rule 12)
            raise ActionBlocked("paused")
        self._inner.add_label(message_id, label)

    def mark_read(self, message_id: str) -> None:
        self._inner.mark_read(message_id)


def guarded_mail(inner: MailClient, store: Store, config: BusinessConfig, clock: Clock) -> MailClient:
    """Build the guarded client used by the app. Tests can inject the same wrapper."""
    return PauseGuardedMail(inner, store, config, clock)
>>>>>>> ca2eb7e (messages)
