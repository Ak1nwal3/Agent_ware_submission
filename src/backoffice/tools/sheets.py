<<<<<<< HEAD
"""M1 stub; the real Sheets client lands in M5."""
from __future__ import annotations

import logging

log = logging.getLogger(__name__)


class NullSheets:
    def append_row(self, tab, row) -> str:
        log.info("NullSheets.append_row tab=%s cols=%d", tab, len(row))
        return f"null:{tab}:0"

    def update_cell(self, tab, row_ref, column, value) -> None:
        log.info("NullSheets.update_cell tab=%s", tab)
=======
"""Sheets stub for M1.

The M1 slice never writes to Sheets (quotes/invoices land in M5), so both methods fail
loudly instead of pretending to persist. Replace with the real Sheets client in M5.
"""
from __future__ import annotations

from typing import Literal


class SheetsStub:
    def append_row(self, tab: Literal["quotes", "invoices", "receipts", "clients", "report"],
                   row: list[str | float | int]) -> str:
        raise NotImplementedError("Sheets is wired in M5")

    def update_cell(self, tab: str, row_ref: str, column: str, value: str | float | int) -> None:
        raise NotImplementedError("Sheets is wired in M5")
>>>>>>> ca2eb7e (messages)
