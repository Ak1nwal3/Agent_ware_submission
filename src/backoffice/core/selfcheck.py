"""Step 3: self-check. Everything computed in code except tone_polite (one LLM call, cached by body hash)."""
from __future__ import annotations

import hashlib

from backoffice.contracts.gates import compute_self_check
from backoffice.contracts.llm_steps import SelfCheckResult
from backoffice.contracts.pipeline import InboundItem, Toolbox

from . import prompts
from .safety import redact_secrets

_CACHE_MAX = 256


def _tone(tools: Toolbox, body: str, raise_on_error: bool) -> bool:
    """Tone depends only on the body, so a real LLM answer is cached per LLM client (never an error fallback)."""
    key = hashlib.sha256(body.encode()).hexdigest()
    try:
        cache = vars(tools.llm).setdefault("_tone_cache", {})
    except TypeError:  # an LLM object without __dict__: no cache
        cache = {}
    if key in cache:
        return cache[key]
    try:
        # SelfCheckResult is the contract schema for this step; only tone_polite is read from it.
        tone = tools.llm.complete(prompts.TONE_SYSTEM, prompts.tone_user(body), SelfCheckResult).tone_polite
    except Exception:
        if raise_on_error:
            raise
        return False
    if len(cache) >= _CACHE_MAX:
        cache.pop(next(iter(cache)))
    cache[key] = tone
    return tone


def self_check(item: InboundItem, tools: Toolbox, *, to: str, body: str, line_items=(), slot=None,
               raise_on_error: bool = False, own_event_id: str | None = None,
               skip_tone: bool = False) -> SelfCheckResult:
    """Proactive jobs pass raise_on_error=True so a transient model fault is retried on a later tick
    instead of looking like a genuine tone failure (which would drop the entity). The email pipeline
    keeps the M1 default: an invalid/unavailable check is a failed check and nothing is sent.
    skip_tone: a resumed outbox row whose body already passed tone before its first step (exec-p3 2.3)."""
    tone = True if skip_tone else _tone(tools, body, raise_on_error)
    return compute_self_check(tools.config, item, to=to, body=body, tone_polite=tone, line_items=line_items,
                              slot=slot, calendar=tools.calendar, redact=redact_secrets, own_event_id=own_event_id)
