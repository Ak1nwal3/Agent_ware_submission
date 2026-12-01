"""SqliteStore: implements contracts.db.Store. Rows are stored as JSON with a key column for lookups."""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone

from ..contracts.config import BusinessConfig, ConfigVersion
from ..contracts.db import (Approval, AuditRow, Booking, Client, Document, OwnerQueuedMessage,
                            Quote, Thread)

_TABLES = ("audit", "approvals", "owner_queue", "threads", "clients", "bookings", "quotes",
           "documents", "config_versions")


def _redact(s: str) -> str:
    # lazy import so this module loads before core exists; failing here means no unredacted write
    from ..core.safety import redact_secrets
    return redact_secrets(s)


def _ge(a: datetime, b: datetime) -> bool:
    """a >= b, treating naive datetimes as UTC."""
    a = a if a.tzinfo else a.replace(tzinfo=timezone.utc)
    b = b if b.tzinfo else b.replace(tzinfo=timezone.utc)
    return a >= b


class SqliteStore:
    def __init__(self, path: str | None = None):
        path = path or os.environ.get("SQLITE_PATH", "data/backoffice.db")
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.RLock()
        with self._lock:
            for t in _TABLES:
                self._db.execute(f"CREATE TABLE IF NOT EXISTS {t} (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                                 " key TEXT, data TEXT NOT NULL)")
            self._db.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
            self._db.execute("CREATE TABLE IF NOT EXISTS email_sent (at TEXT NOT NULL)")
            self._db.commit()

    # -- helpers
    def _insert(self, table, model, key=None) -> int:
        with self._lock:
            rid = self._db.execute(f"INSERT INTO {table} (key, data) VALUES (?, ?)", (key, "{}")).lastrowid
            model.id = rid
            self._db.execute(f"UPDATE {table} SET data=? WHERE id=?", (model.model_dump_json(), rid))
            self._db.commit()
            return rid

    def _update(self, table, model):
        with self._lock:
            self._db.execute(f"UPDATE {table} SET data=? WHERE id=?", (model.model_dump_json(), model.id))
            self._db.commit()

    def _all(self, table, cls, where="", args=()):
        with self._lock:
            rows = self._db.execute(f"SELECT data FROM {table} {where} ORDER BY id", args).fetchall()
        return [cls.model_validate_json(r[0]) for r in rows]

    def _kv_get(self, k):
        with self._lock:
            r = self._db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return r[0] if r else None

    def _kv_set(self, k, v):
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (k, v))
            self._db.commit()

    def kv_get(self, k: str) -> str | None:
        return self._kv_get(k)

    def kv_set(self, k: str, v: str) -> None:
        self._kv_set(k, v)

    def list_clients(self) -> list[Client]:
        return self._all("clients", Client)

    # -- audit (append-only: no update/delete method exists)
    def append_audit(self, row: AuditRow) -> int:
        row = row.model_copy(update={f: _redact(getattr(row, f)) for f in
                                     ("input", "decision", "tool_called", "result", "reason")})
        return self._insert("audit", row, row.input_id)

    def audit_rows(self, input_id: str | None = None) -> list[AuditRow]:
        if input_id is None:
            return self._all("audit", AuditRow)
        return self._all("audit", AuditRow, "WHERE key=?", (input_id,))

    # -- approvals
    def add_approval(self, a: Approval) -> int:
        return self._insert("approvals", a)

    def get_approval(self, approval_id: int) -> Approval | None:
        r = self._all("approvals", Approval, "WHERE id=?", (approval_id,))
        return r[0] if r else None

    def list_approvals(self, decision: str | None = None) -> list[Approval]:
        return [a for a in self._all("approvals", Approval) if decision is None or a.decision == decision]

    def decide_approval(self, approval_id: int, decision: str, at: datetime) -> None:
        a = self.get_approval(approval_id)
        if a is None:
            raise KeyError(approval_id)
        a.decision, a.decided_at = decision, at
        self._update("approvals", a)

    # -- pause flag: read from the DB on every call, no cache
    def is_paused(self) -> bool:
        return self._kv_get("paused") == "1"

    def set_paused(self, paused: bool) -> None:
        self._kv_set("paused", "1" if paused else "0")

    # -- owner window + queue
    def last_owner_message_at(self) -> datetime | None:
        v = self._kv_get("last_owner_message_at")
        return datetime.fromisoformat(v) if v else None

    def set_last_owner_message_at(self, at: datetime) -> None:
        self._kv_set("last_owner_message_at", at.isoformat())

    def queue_owner_message(self, m: OwnerQueuedMessage) -> int:
        return self._insert("owner_queue", m)

    def pending_owner_messages(self) -> list[OwnerQueuedMessage]:
        return [m for m in self._all("owner_queue", OwnerQueuedMessage) if m.delivered_at is None]

    def mark_owner_message_delivered(self, message_id: int, at: datetime) -> None:
        for m in self._all("owner_queue", OwnerQueuedMessage, "WHERE id=?", (message_id,)):
            m.delivered_at = at
            self._update("owner_queue", m)

    # -- email rate limit
    def emails_sent_since(self, since: datetime) -> int:
        with self._lock:
            rows = self._db.execute("SELECT at FROM email_sent").fetchall()
        return sum(1 for (a,) in rows if _ge(datetime.fromisoformat(a), since))

    def record_email_sent(self, at: datetime) -> None:
        with self._lock:
            self._db.execute("INSERT INTO email_sent (at) VALUES (?)", (at.isoformat(),))
            self._db.commit()

    # -- records
    def upsert_thread(self, t: Thread) -> int:
        old = self.get_thread(t.gmail_thread_id)
        if old:
            t.id = old.id
            # rule 7 monotonic: a stale write must not clear "no" or lower the follow-up count
            t.client_said_no = t.client_said_no or old.client_said_no
            t.follow_ups_sent = max(t.follow_ups_sent, old.follow_ups_sent)
            self._update("threads", t)
            return t.id
        return self._insert("threads", t, t.gmail_thread_id)

    def get_thread(self, gmail_thread_id: str) -> Thread | None:
        r = self._all("threads", Thread, "WHERE key=?", (gmail_thread_id,))
        return r[0] if r else None

    def upsert_client(self, c: Client) -> int:
        r = self._all("clients", Client, "WHERE key=?", (c.email.lower(),))
        if r:
            c.id = r[0].id
            # blank incoming fields must not wipe stored values (e.g. sheets_row -> duplicate sheet rows)
            for f in ("name", "phone", "notes", "sheets_row"):
                if not getattr(c, f):
                    setattr(c, f, getattr(r[0], f))
            self._update("clients", c)
            return c.id
        return self._insert("clients", c, c.email.lower())

    def add_booking(self, b: Booking) -> int:
        return self._insert("bookings", b)

    def bookings_between(self, start: datetime, end: datetime) -> list[Booking]:
        return [b for b in self._all("bookings", Booking) if _ge(b.start, start) and not _ge(b.start, end)]

    def list_bookings(self, client_id: int | None = None, status: str | None = None) -> list[Booking]:
        return [b for b in self._all("bookings", Booking)
                if (client_id is None or b.client_id == client_id) and (status is None or b.status == status)]

    def upsert_quote(self, q: Quote) -> int:
        if q.id is not None:
            self._update("quotes", q)
            return q.id
        return self._insert("quotes", q)

    def add_document(self, d: Document) -> int:
        return self._insert("documents", d)

    def add_config_version(self, v: ConfigVersion) -> int:
        return self._insert("config_versions", v)

    def list_config_versions(self) -> list[ConfigVersion]:
        return self._all("config_versions", ConfigVersion)

    # -- live business config (M3): kv["config_json"] is the source of truth after the seed
    def get_config(self) -> BusinessConfig | None:
        raw = self._kv_get("config_json")
        if not raw:
            return None
        try:
            return BusinessConfig.model_validate_json(raw)
        except ValueError:  # corrupt or outdated JSON must not break start-up
            return None

    def save_config(self, cfg: BusinessConfig) -> None:
        self._kv_set("config_json", cfg.model_dump_json())  # one INSERT OR REPLACE + commit

    def get_config_version(self, version_id: int) -> ConfigVersion | None:
        r = self._all("config_versions", ConfigVersion, "WHERE id=?", (version_id,))
        return r[0] if r else None

    # -- proactive jobs (M4): row reads for chasing/reports
    def get_client(self, client_id: int) -> Client | None:
        r = self._all("clients", Client, "WHERE id=?", (client_id,))
        return r[0] if r else None

    def update_booking(self, b: Booking) -> None:
        if b.id is None:
            raise ValueError("update_booking needs a stored booking (id is None)")
        self._update("bookings", b)  # update only: never inserts a row

    def list_quotes(self, status: str | None = None) -> list[Quote]:
        return [q for q in self._all("quotes", Quote) if status is None or q.status == status]

    def list_documents(self) -> list[Document]:
        return self._all("documents", Document)

    def list_threads(self, status: str | None = None) -> list[Thread]:
        return [t for t in self._all("threads", Thread) if status is None or t.status == status]

    def clear_sheets_refs(self) -> int:
        """Blank `sheets_row` on every client, quote and document (after a Google account change the
        old row numbers would overwrite other rows in the new sheet). Returns rows changed."""
        changed = 0
        with self._lock:
            for table, cls in (("clients", Client), ("quotes", Quote), ("documents", Document)):
                for m in self._all(table, cls):
                    if getattr(m, "sheets_row", ""):
                        m.sheets_row = ""
                        self._update(table, m)
                        changed += 1
        return changed

    # -- job watermarks (same kv table as the pause flag)
    def get_state(self, key: str) -> str | None:
        return self._kv_get(key)  # None when missing; never raises

    def set_state(self, key: str, value: str) -> None:
        self._kv_set(key, value)
