"""Sheets records client. Append/update only: no delete or clear exists; batchUpdate is used solely for additive addSheet.
Pause is enforced by GuardedSheets (also covers the first-use spreadsheet create, which runs inside append)."""
from __future__ import annotations

import logging
import math
import os
import re
import threading

log = logging.getLogger(__name__)

TABS = {"quotes": "Quotes", "invoices": "Invoices & Receipts", "receipts": "Invoices & Receipts", "report": "Weekly", "clients": "Clients"}
HEADERS = {
    "Quotes": ["Date", "Quote", "Client", "Items", "Total", "Status", "Thread"],
    "Invoices & Receipts": ["Logged", "Type", "Vendor", "Amount", "Currency", "Document date", "Invoice no.", "Sender",
                            "Message id"],
    "Weekly": ["Week of", "Bookings", "Quotes sent", "Quotes won", "Documents", "Open issues"],
    "Clients": ["Name", "Email", "Bookings", "Last visit", "Services", "Updated"],
}
_CAP = 300
_CREATE_LOCK = threading.Lock()
_TABS_OK: set = set()  # (spreadsheet id, title) known to exist
_LEAD = "".join(chr(c) for c in range(33)) + "\x7f\xa0​﻿"


def _cell(v):
    if isinstance(v, bool) or v is None:
        return "" if v is None else str(v)
    if isinstance(v, (int, float)):
        return v if math.isfinite(v) else ""
    s = str(v)[:_CAP]
    # formula guard: look past leading whitespace/control chars (tab, CR, NBSP...) for = + - @
    return "'" + s if s.lstrip(_LEAD)[:1] in ("=", "+", "-", "@") or s[:1] in ("\t", "\r", "\n") else s


def _q(title: str) -> str:
    return "'" + title.replace("'", "''") + "'"


class NullSheets:
    def append_row(self, tab, row) -> str:
        log.info("NullSheets.append_row tab=%s cols=%d", tab, len(row))
        return f"null:{tab}:0"

    def update_cell(self, tab, row_ref, column, value) -> None:
        log.info("NullSheets.update_cell tab=%s", tab)


class GoogleSheetsClient:
    def __init__(self, service=None, store=None):
        if service is None:
            from googleapiclient.discovery import build
            from .google_auth import BASE_SCOPES, SHEETS_SCOPE, get_credentials
            service = build("sheets", "v4", credentials=get_credentials(BASE_SCOPES + [SHEETS_SCOPE]),
                            cache_discovery=False)
        self._svc, self._store = service, store

    def _lookup(self):
        return os.environ.get("SHEETS_ID") or (self._store.kv_get("sheets_id") if self._store else None)

    def _sheet_id(self) -> str:
        sid = self._lookup()
        if sid:
            return sid
        with _CREATE_LOCK:  # one creator at a time; re-check kv once we hold the lock
            return self._lookup() or self._create()

    def _create(self) -> str:
        cfg = self._store.get_config() if self._store else None
        title = f"{cfg.business_name if cfg else 'Business'} records"
        body = {"properties": {"title": title},
                "sheets": [{"properties": {"title": t}, "data": [{"startRow": 0, "startColumn": 0, "rowData": [
                    {"values": [{"userEnteredValue": {"stringValue": h}} for h in HEADERS[t]]}]}]}
                    for t in HEADERS]}
        made = self._svc.spreadsheets().create(body=body).execute()
        sid = made["spreadsheetId"]
        _TABS_OK.update((sid, t) for t in HEADERS)
        if self._store:
            self._store.kv_set("sheets_id", sid)
            self._store.kv_set("sheets_url", made.get("spreadsheetUrl")
                               or f"https://docs.google.com/spreadsheets/d/{sid}")
        return sid

    @staticmethod
    def _title(tab: str) -> str:
        if tab not in TABS:
            raise ValueError(f"unsupported sheet tab: {tab}")
        return TABS[tab]

    def _ensure_tab(self, sid: str, title: str) -> None:
        """Add a missing known tab (+ headers) to an existing spreadsheet. Additive only."""
        if (sid, title) in _TABS_OK:
            return
        with _CREATE_LOCK:
            if (sid, title) in _TABS_OK:
                return
            meta = self._svc.spreadsheets().get(spreadsheetId=sid, fields="sheets.properties.title").execute()
            if title not in [x["properties"]["title"] for x in meta.get("sheets", [])]:
                self._svc.spreadsheets().batchUpdate(
                    spreadsheetId=sid, body={"requests": [{"addSheet": {"properties": {"title": title}}}]}).execute()
                self._svc.spreadsheets().values().update(
                    spreadsheetId=sid, range=f"{_q(title)}!A1", valueInputOption="RAW",
                    body={"values": [HEADERS[title]]}).execute()
            _TABS_OK.add((sid, title))

    def append_row(self, tab, row) -> str:
        title = self._title(tab)
        sid = self._sheet_id()
        self._ensure_tab(sid, title)
        res = self._svc.spreadsheets().values().append(
            spreadsheetId=sid, range=f"{_q(title)}!A1", valueInputOption="RAW", insertDataOption="INSERT_ROWS",
            body={"values": [[_cell(c) for c in row]]}).execute()
        return (res.get("updates") or {}).get("updatedRange") or f"{title}!?"

    def update_cell(self, tab, row_ref, column, value) -> None:
        title = self._title(tab)
        m = re.search(r"[A-Z]+(\d+)(?::|$)", row_ref or "")
        if not m or not re.fullmatch(r"[A-Z]{1,3}", str(column)):
            raise ValueError("bad row ref or column")
        self._svc.spreadsheets().values().update(
            spreadsheetId=self._sheet_id(), range=f"{_q(title)}!{column}{m.group(1)}", valueInputOption="RAW",
            body={"values": [[_cell(value)]]}).execute()
