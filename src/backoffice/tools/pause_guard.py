"""Single choke point: every write checks the pause flag (rule 12); sends go through gates.check_send."""
from __future__ import annotations

import weakref

from ..contracts.gates import check_send
from ..contracts.tools import ActionBlocked


_CALENDARS: "weakref.WeakSet" = weakref.WeakSet()


def _booking_confirmed(store) -> None:
    """A customer email went out, so any event created before it is no longer an in-flight booking:
    it loses the rollback exemption (a later customer cancel must respect pause / the Calendar switch)."""
    for cal in list(_CALENDARS):
        if cal._store is store:
            cal._created.clear()


class OfflineClient:
    """Stands in for a real client while Google is disconnected: every method raises not_connected."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        def _blocked(*_a, **_k):
            raise ActionBlocked("not_connected")
        return _blocked


_LIVE = weakref.WeakSet()


def mark_all_offline() -> None:
    """Every live guard goes offline (used before a consent starts, so nothing sends from the old account)."""
    for g in list(_LIVE):
        try:
            g.mark_offline()
        except Exception:
            pass


class _Paused:
    _store = None
    _svc_name = ""

    def __new__(cls, *a, **k):
        self = super().__new__(cls)
        _LIVE.add(self)
        return self

    def _pause(self) -> None:
        if self._store.is_paused():
            raise ActionBlocked("paused")

    def _svc(self) -> None:
        # exactly "1" means off; a store without kv_get (minimal fake) counts as on
        kv_get = getattr(self._store, "kv_get", None)
        if kv_get is not None and kv_get(f"svc_off:{self._svc_name}") == "1":
            raise ActionBlocked(f"service_off:{self._svc_name}")

    def swap_inner(self, inner) -> None:
        self._i = inner

    def mark_offline(self) -> None:
        self.swap_inner(OfflineClient())


class GuardedMail(_Paused):
    _svc_name = "gmail"

    def __init__(self, inner, store, cfg, clock):
        self._i, self._store, self._cfg, self._clock = inner, store, cfg, clock

    def list_unread(self, max_results: int = 20):
        self._svc()
        return self._i.list_unread(max_results)

    def get_thread(self, thread_id, limit: int = 6):
        self._svc()
        return self._i.get_thread(thread_id, limit)  # read only: no pause check

    def send(self, to, subject, body, thread_id=None) -> str:
        self._pause()
        self._svc()
        check_send(self._store, self._cfg, self._clock, body)
        mid = self._i.send(to, subject, body, thread_id)
        self._store.record_email_sent(self._clock.now())
        _booking_confirmed(self._store)
        return mid

    def create_draft(self, to, subject, body) -> str:
        self._pause()
        self._svc()
        check_send(self._store, self._cfg, self._clock, body)
        return self._i.create_draft(to, subject, body)  # drafts are not sent: not counted for the rate limit

    def add_label(self, message_id, label) -> None:
        self._pause()
        self._svc()
        self._i.add_label(message_id, label)

    def mark_read(self, message_id) -> None:
        self._pause()
        self._svc()
        self._i.mark_read(message_id)


class GuardedCalendar(_Paused):
    _svc_name = "calendar"

    def __init__(self, inner, store):
        self._i, self._store = inner, store
        self._created: set[str] = set()  # shortcut: per-process only; a restart loses rollback rights
        _CALENDARS.add(self)  # a successful customer send prunes _created (booking confirmed)

    def swap_inner(self, inner) -> None:
        self._i = inner
        self._created.clear()

    def is_free(self, start, end, ignore_event_id=None):
        self._svc()
        return self._i.is_free(start, end, ignore_event_id)

    def find_free_slots(self, day, minutes, limit=3):
        self._svc()
        return self._i.find_free_slots(day, minutes, limit)

    def create_event(self, event) -> str:
        self._pause()
        self._svc()
        eid = self._i.create_event(event)
        self._created.add(eid)
        return eid

    def move_event(self, event_id, start, end) -> None:
        self._pause()
        self._svc()
        self._i.move_event(event_id, start, end)

    def cancel_event(self, event_id) -> None:
        if event_id not in self._created:  # rolling back our own just-created event is allowed while paused
            self._pause()
            self._svc()
        self._i.cancel_event(event_id)
        self._created.discard(event_id)


class GuardedDocs(_Paused):
    _svc_name = "docs"

    def __init__(self, inner, store):
        self._i, self._store = inner, store

    def create_doc(self, title) -> str:
        self._pause()
        self._svc()
        return self._i.create_doc(title)

    def append(self, doc_id, heading, text) -> None:
        self._pause()
        self._svc()
        self._i.append(doc_id, heading, text)

    def read_recent(self, doc_id, n: int = 5):
        self._svc()
        return self._i.read_recent(doc_id, n)  # read only: no pause check


class GuardedSheets(_Paused):
    _svc_name = "sheets"

    def __init__(self, inner, store):
        self._i, self._store = inner, store

    def append_row(self, tab, row) -> str:
        self._pause()
        self._svc()
        return self._i.append_row(tab, row)

    def update_cell(self, tab, row_ref, column, value) -> None:
        self._pause()
        self._svc()
        self._i.update_cell(tab, row_ref, column, value)
