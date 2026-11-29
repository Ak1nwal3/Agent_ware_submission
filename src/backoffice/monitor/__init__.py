<<<<<<< HEAD
"""Monitor page: M6. M1 exposes /audit, /pause, /resume from app.py."""
=======
"""Monitor stub for M1: recent audit rows as JSON. The live page is M6."""
from __future__ import annotations

from ..contracts.db import Store


def recent_activity(store: Store, limit: int = 50) -> list[dict]:
    rows = store.audit_rows()[-max(1, limit):]
    return [
        {
            "id": r.id,
            "time": r.time.isoformat() if r.time else None,
            "input_id": r.input_id,
            "input": r.input,
            "decision": r.decision,
            "tool_called": r.tool_called,
            "result": r.result,
            "reason": r.reason,
            "flags": r.flags,
        }
        for r in rows
    ]
>>>>>>> ca2eb7e (messages)
