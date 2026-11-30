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
