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
