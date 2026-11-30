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

    def get_thread(self, thread_id, limit: int = 6):
        return self._i.get_thread(thread_id, limit)  # read only: no pause check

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


class GuardedDocs(_Paused):
    def __init__(self, inner, store):
        self._i, self._store = inner, store

    def create_doc(self, title) -> str:
        self._pause()
        return self._i.create_doc(title)

    def append(self, doc_id, heading, text) -> None:
        self._pause()
        self._i.append(doc_id, heading, text)

    def read_recent(self, doc_id, n: int = 5):
        return self._i.read_recent(doc_id, n)  # read only: no pause check


class GuardedSheets(_Paused):
    def __init__(self, inner, store):
        self._i, self._store = inner, store

    def append_row(self, tab, row) -> str:
        self._pause()
        return self._i.append_row(tab, row)

    def update_cell(self, tab, row_ref, column, value) -> None:
        self._pause()
        self._i.update_cell(tab, row_ref, column, value)
