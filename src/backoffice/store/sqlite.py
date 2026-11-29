<<<<<<< HEAD
"""SqliteStore: implements contracts.db.Store. Rows are stored as JSON with a key column for lookups."""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone

from ..contracts.config import ConfigVersion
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
            self._update("clients", c)
            return c.id
        return self._insert("clients", c, c.email.lower())

    def add_booking(self, b: Booking) -> int:
        return self._insert("bookings", b)

    def bookings_between(self, start: datetime, end: datetime) -> list[Booking]:
        return [b for b in self._all("bookings", Booking) if _ge(b.start, start) and not _ge(b.start, end)]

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
=======
"""SQLite implementation of ``contracts.db.Store`` (spec 9).

One connection guarded by a lock. Audit rows are redacted at write time (rule 13). Canaries
are allowed in audit rows (Trap Pack). Approval payloads are redacted as a second layer.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

from ..contracts.config import ConfigVersion
from ..contracts.db import (
    Approval, AuditRow, Booking, Client, Document, OwnerQueuedMessage, Quote, Thread,
)
from ..core.safety import redact_secrets

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time TEXT NOT NULL,
    input_id TEXT NOT NULL,
    input TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL DEFAULT '',
    tool_called TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    flags TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_audit_input ON audit_log(input_id);

CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL DEFAULT 'action',
    action_proposed TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    reason TEXT NOT NULL DEFAULT '',
    input_id TEXT NOT NULL DEFAULT '',
    whatsapp_message_id TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    decided_at TEXT
);

CREATE TABLE IF NOT EXISTS clients (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL UNIQUE,
    phone TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    gmail_thread_id TEXT NOT NULL UNIQUE,
    client_id INTEGER,
    type TEXT NOT NULL DEFAULT 'unclear',
    status TEXT NOT NULL DEFAULT 'open',
    follow_ups_sent INTEGER NOT NULL DEFAULT 0,
    client_said_no INTEGER NOT NULL DEFAULT 0,
    last_activity TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id INTEGER NOT NULL,
    service TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    calendar_event_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'confirmed',
    reminder_sent INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS quotes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id INTEGER NOT NULL,
    thread_id INTEGER,
    items TEXT NOT NULL DEFAULT '[]',
    total REAL NOT NULL,
    sent_at TEXT,
    follow_ups_sent INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'draft'
);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    vendor TEXT NOT NULL DEFAULT '',
    amount REAL NOT NULL,
    date TEXT NOT NULL DEFAULT '',
    sheets_row TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS owner_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    delivered_at TEXT
);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS email_sent (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS config_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    before TEXT NOT NULL,
    after TEXT NOT NULL,
    approval_id INTEGER,
    source TEXT NOT NULL DEFAULT ''
);
"""


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _scrub(value):
    """Redact secrets in approval payload strings (core already strips canaries)."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(v) for v in value]
    return value


class SQLiteStore:
    def __init__(self, path: str | Path = "backoffice.db") -> None:
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---- audit ------------------------------------------------------------------------
    def append_audit(self, row: AuditRow) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO audit_log(time, input_id, input, decision, tool_called, result, reason, flags) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (_iso(row.time), row.input_id, redact_secrets(row.input), redact_secrets(row.decision),
                 redact_secrets(row.tool_called), redact_secrets(row.result), redact_secrets(row.reason),
                 json.dumps(row.flags)),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def audit_rows(self, input_id: str | None = None) -> list[AuditRow]:
        with self._lock:
            sql, params = "SELECT * FROM audit_log", []
            if input_id is not None:
                sql += " WHERE input_id = ?"
                params.append(input_id)
            sql += " ORDER BY id"
            rows = self._conn.execute(sql, params).fetchall()
        return [self._audit_row(r) for r in rows]

    @staticmethod
    def _audit_row(r: sqlite3.Row) -> AuditRow:
        return AuditRow(id=r["id"], time=_dt(r["time"]), input_id=r["input_id"], input=r["input"],
                        decision=r["decision"], tool_called=r["tool_called"], result=r["result"],
                        reason=r["reason"], flags=json.loads(r["flags"] or "[]"))

    # ---- approvals --------------------------------------------------------------------
    def add_approval(self, a: Approval) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO approvals(kind, action_proposed, payload, reason, input_id, "
                "whatsapp_message_id, decision, created_at, decided_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (a.kind, redact_secrets(a.action_proposed),
                 json.dumps(_scrub(a.payload), default=str), redact_secrets(a.reason),
                 a.input_id, a.whatsapp_message_id, a.decision, _iso(a.created_at), _iso(a.decided_at)),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_approval(self, approval_id: int) -> Approval | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        return self._approval(r) if r else None

    def list_approvals(self, decision: str | None = None) -> list[Approval]:
        with self._lock:
            sql, params = "SELECT * FROM approvals", []
            if decision is not None:
                sql += " WHERE decision = ?"
                params.append(decision)
            sql += " ORDER BY id"
            rows = self._conn.execute(sql, params).fetchall()
        return [self._approval(r) for r in rows]

    def decide_approval(self, approval_id: int, decision: str, at: datetime) -> None:
        with self._lock:
            self._conn.execute("UPDATE approvals SET decision = ?, decided_at = ? WHERE id = ?",
                               (decision, _iso(at), approval_id))
            self._conn.commit()

    @staticmethod
    def _approval(r: sqlite3.Row) -> Approval:
        return Approval(id=r["id"], kind=r["kind"], action_proposed=r["action_proposed"],
                        payload=json.loads(r["payload"] or "{}"), reason=r["reason"],
                        input_id=r["input_id"], whatsapp_message_id=r["whatsapp_message_id"],
                        decision=r["decision"], created_at=_dt(r["created_at"]),
                        decided_at=_dt(r["decided_at"]))

    # ---- pause ------------------------------------------------------------------------
    def is_paused(self) -> bool:
        return self._get_kv("paused") == "1"

    def set_paused(self, paused: bool) -> None:
        self._set_kv("paused", "1" if paused else "0")

    # ---- owner 24h window + queue -----------------------------------------------------
    def last_owner_message_at(self) -> datetime | None:
        return _dt(self._get_kv("last_owner_at"))

    def set_last_owner_message_at(self, at: datetime) -> None:
        self._set_kv("last_owner_at", _iso(at) or "")

    def queue_owner_message(self, m: OwnerQueuedMessage) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO owner_queue(body, created_at, delivered_at) VALUES (?,?,?)",
                (m.body, _iso(m.created_at), _iso(m.delivered_at)))
            self._conn.commit()
            return int(cur.lastrowid)

    def pending_owner_messages(self) -> list[OwnerQueuedMessage]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM owner_queue WHERE delivered_at IS NULL ORDER BY id").fetchall()
        return [OwnerQueuedMessage(id=r["id"], body=r["body"], created_at=_dt(r["created_at"]),
                                   delivered_at=_dt(r["delivered_at"])) for r in rows]

    def mark_owner_message_delivered(self, message_id: int, at: datetime) -> None:
        with self._lock:
            self._conn.execute("UPDATE owner_queue SET delivered_at = ? WHERE id = ?",
                               (_iso(at), message_id))
            self._conn.commit()

    # ---- email rate limit -------------------------------------------------------------
    def emails_sent_since(self, since: datetime) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM email_sent WHERE at >= ?",
                                     (_iso(since),)).fetchone()
        return int(row["n"])

    def record_email_sent(self, at: datetime) -> None:
        with self._lock:
            self._conn.execute("INSERT INTO email_sent(at) VALUES (?)", (_iso(at),))
            self._conn.commit()

    # ---- clients / threads ------------------------------------------------------------
    def upsert_client(self, c: Client) -> int:
        with self._lock:
            existing = self._conn.execute("SELECT id FROM clients WHERE email = ?", (c.email,)).fetchone()
            if existing:
                self._conn.execute("UPDATE clients SET name = ?, phone = ?, notes = ? WHERE id = ?",
                                   (c.name, c.phone, c.notes, existing["id"]))
                self._conn.commit()
                return int(existing["id"])
            cur = self._conn.execute("INSERT INTO clients(name, email, phone, notes) VALUES (?,?,?,?)",
                                     (c.name, c.email, c.phone, c.notes))
            self._conn.commit()
            return int(cur.lastrowid)

    def upsert_thread(self, t: Thread) -> int:
        with self._lock:
            existing = self._conn.execute("SELECT id FROM threads WHERE gmail_thread_id = ?",
                                          (t.gmail_thread_id,)).fetchone()
            values = (t.client_id, t.type, t.status, t.follow_ups_sent, int(t.client_said_no),
                      _iso(t.last_activity))
            if existing:
                self._conn.execute(
                    "UPDATE threads SET client_id=?, type=?, status=?, follow_ups_sent=?, "
                    "client_said_no=?, last_activity=? WHERE id=?",
                    (*values, existing["id"]))
                self._conn.commit()
                return int(existing["id"])
            cur = self._conn.execute(
                "INSERT INTO threads(gmail_thread_id, client_id, type, status, follow_ups_sent, "
                "client_said_no, last_activity) VALUES (?,?,?,?,?,?,?)",
                (t.gmail_thread_id, *values))
            self._conn.commit()
            return int(cur.lastrowid)

    def get_thread(self, gmail_thread_id: str) -> Thread | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM threads WHERE gmail_thread_id = ?",
                                   (gmail_thread_id,)).fetchone()
        if not r:
            return None
        return Thread(id=r["id"], gmail_thread_id=r["gmail_thread_id"], client_id=r["client_id"],
                      type=r["type"], status=r["status"], follow_ups_sent=r["follow_ups_sent"],
                      client_said_no=bool(r["client_said_no"]), last_activity=_dt(r["last_activity"]))

    # ---- bookings / quotes / documents ------------------------------------------------
    def add_booking(self, b: Booking) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO bookings(client_id, service, start, end, calendar_event_id, status, reminder_sent) "
                "VALUES (?,?,?,?,?,?,?)",
                (b.client_id, b.service, _iso(b.start), _iso(b.end), b.calendar_event_id,
                 b.status, int(b.reminder_sent)))
            self._conn.commit()
            return int(cur.lastrowid)

    def bookings_between(self, start: datetime, end: datetime) -> list[Booking]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM bookings WHERE start >= ? AND start < ? ORDER BY start",
                (_iso(start), _iso(end))).fetchall()
        return [Booking(id=r["id"], client_id=r["client_id"], service=r["service"],
                        start=_dt(r["start"]), end=_dt(r["end"]),
                        calendar_event_id=r["calendar_event_id"], status=r["status"],
                        reminder_sent=bool(r["reminder_sent"])) for r in rows]

    def upsert_quote(self, q: Quote) -> int:
        with self._lock:
            values = (q.client_id, q.thread_id, json.dumps(q.items), q.total, _iso(q.sent_at),
                      q.follow_ups_sent, q.status)
            if q.id is not None:
                self._conn.execute(
                    "UPDATE quotes SET client_id=?, thread_id=?, items=?, total=?, sent_at=?, "
                    "follow_ups_sent=?, status=? WHERE id=?", (*values, q.id))
                self._conn.commit()
                return q.id
            cur = self._conn.execute(
                "INSERT INTO quotes(client_id, thread_id, items, total, sent_at, follow_ups_sent, status) "
                "VALUES (?,?,?,?,?,?,?)", values)
            self._conn.commit()
            return int(cur.lastrowid)

    def add_document(self, d: Document) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO documents(type, vendor, amount, date, sheets_row) VALUES (?,?,?,?,?)",
                (d.type, d.vendor, d.amount, d.date, d.sheets_row))
            self._conn.commit()
            return int(cur.lastrowid)

    # ---- config versions --------------------------------------------------------------
    def add_config_version(self, v: ConfigVersion) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO config_versions(created_at, before, after, approval_id, source) "
                "VALUES (?,?,?,?,?)",
                (_iso(v.created_at), json.dumps(v.before, default=str),
                 json.dumps(v.after, default=str), v.approval_id, v.source))
            self._conn.commit()
            return int(cur.lastrowid)

    def list_config_versions(self) -> list[ConfigVersion]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM config_versions ORDER BY id").fetchall()
        return [ConfigVersion(id=r["id"], created_at=_dt(r["created_at"]),
                              before=json.loads(r["before"]), after=json.loads(r["after"]),
                              approval_id=r["approval_id"], source=r["source"]) for r in rows]

    # ---- kv helpers -------------------------------------------------------------------
    def _get_kv(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def _set_kv(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute("INSERT INTO kv(key, value) VALUES (?,?) "
                               "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                               (key, value))
            self._conn.commit()
>>>>>>> ca2eb7e (messages)
