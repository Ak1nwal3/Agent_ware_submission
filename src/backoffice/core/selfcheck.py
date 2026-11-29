"""Step 3: self-check. Everything computed in code except tone_polite (one LLM call)."""
from __future__ import annotations

from backoffice.contracts.gates import compute_self_check
from backoffice.contracts.llm_steps import SelfCheckResult
from backoffice.contracts.pipeline import InboundItem, Toolbox

from . import prompts
from .safety import redact_secrets


def self_check(item: InboundItem, tools: Toolbox, *, to: str, body: str, line_items=(), slot=None,
               raise_on_error: bool = False) -> SelfCheckResult:
    """Proactive jobs pass raise_on_error=True so a transient model fault is retried on a later tick
    instead of looking like a genuine tone failure (which would drop the entity). The email pipeline
    keeps the M1 default: an invalid/unavailable check is a failed check and nothing is sent."""
    try:
        # SelfCheckResult is the contract schema for this step; only tone_polite is read from it.
        tone = tools.llm.complete(prompts.TONE_SYSTEM, prompts.tone_user(body), SelfCheckResult).tone_polite
    except Exception:
        if raise_on_error:
            raise
        tone = False
    return compute_self_check(tools.config, item, to=to, body=body, tone_polite=tone, line_items=line_items,
                              slot=slot, calendar=tools.calendar, redact=redact_secrets)
