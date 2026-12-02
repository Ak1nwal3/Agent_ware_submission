from __future__ import annotations

import os
from datetime import datetime


def dump_trace(store, path: str | None = None) -> str:
    """Write audit rows as JSONL. Rows are already redacted by Store.append_audit."""
    path = path or os.path.join("traces", f"m1-{datetime.now():%Y%m%d-%H%M%S}.jsonl")
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in store.audit_rows():
            f.write(r.model_dump_json() + "\n")
    return path


class RunTrace:
    """One append-only file per run, holding only rows created after construction."""

    def __init__(self, store, path: str | None = None):
        self.store = store
        self.path = path or os.path.join("traces", f"run-{datetime.now():%Y%m%d-%H%M%S}.jsonl")
        self.last_id = max((r.id or 0 for r in store.audit_rows()), default=0)

    def flush(self) -> str:
        """Append rows newer than last_id. Never raises; no new rows means the file is untouched."""
        try:
            new = [r for r in self.store.audit_rows() if (r.id or 0) > self.last_id]
            if new:
                os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as f:
                    for r in new:
                        f.write(r.model_dump_json() + "\n")
                self.last_id = max(r.id or 0 for r in new)
        except Exception as e:
            print("trace write failed:", type(e).__name__)
        return self.path
