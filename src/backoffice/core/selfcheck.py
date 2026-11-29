"""Step 3: self-check. Everything computed in code except tone_polite (one LLM call)."""
from __future__ import annotations

from backoffice.contracts.gates import compute_self_check
from backoffice.contracts.llm_steps import SelfCheckResult
from backoffice.contracts.pipeline import InboundItem, Toolbox

from . import prompts
from .safety import redact_secrets


def self_check(item: InboundItem, tools: Toolbox, *, to: str, body: str, line_items=(), slot=None) -> SelfCheckResult:
    try:
        # SelfCheckResult is the contract schema for this step; only tone_polite is read from it.
        tone = tools.llm.complete(prompts.TONE_SYSTEM, prompts.tone_user(body), SelfCheckResult).tone_polite
    except Exception:
        tone = False
    return compute_self_check(tools.config, item, to=to, body=body, tone_polite=tone, line_items=line_items,
                              slot=slot, calendar=tools.calendar, redact=redact_secrets)
