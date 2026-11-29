"""Audit helper: one row per step, second-layer redaction (Store redacts again)."""
from __future__ import annotations

from backoffice.contracts.db import AuditRow
from backoffice.contracts.pipeline import InboundItem, Toolbox

from .safety import redact_secrets as _r


def audit(tools: Toolbox, item: InboundItem, decision: str, tool_called: str = "", result: str = "",
          reason: str = "", flags=()) -> None:
    summary = f"{item.source} from {item.sender}: {item.subject}"[:300]
    try:
        tools.store.append_audit(AuditRow(
            time=tools.clock.now(), input_id=item.id, input=_r(summary), decision=_r(str(decision))[:1000],
            tool_called=tool_called, result=_r(str(result))[:1000], reason=_r(reason or "n/a")[:1000],
            flags=[str(f) for f in flags]))
    except Exception:  # shortcut: an audit-write failure must not break the pipeline; runtime's store should alert
        pass
