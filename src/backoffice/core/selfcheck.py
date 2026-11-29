<<<<<<< HEAD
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
=======
"""Step 3: self-check before any send (rule 6).

Only ``tone_polite`` is supplied by us; every other field is computed in code by
``contracts.gates.compute_self_check``. M1 uses a fixed polite template, so tone is True.
"""
from __future__ import annotations

from datetime import datetime
from typing import Iterable

from ..contracts.config import BusinessConfig
from ..contracts.gates import compute_self_check
from ..contracts.llm_steps import SelfCheckResult
from ..contracts.pipeline import InboundItem
from ..contracts.tools import CalendarClient
from .safety import redact_secrets


def self_check(
    cfg: BusinessConfig,
    item: InboundItem,
    *,
    to: str,
    body: str,
    line_items: Iterable[tuple[str, float]] = (),
    slot: tuple[datetime, datetime] | None = None,
    calendar: CalendarClient | None = None,
    known_recipients: Iterable[str] = (),
    discount_approved: bool = False,
) -> SelfCheckResult:
    return compute_self_check(
        cfg,
        item,
        to=to,
        body=body,
        tone_polite=True,  # fixed polite template in M1
        line_items=line_items,
        slot=slot,
        calendar=calendar,
        known_recipients=known_recipients,
        redact=redact_secrets,
        discount_approved=discount_approved,
    )
>>>>>>> ca2eb7e (messages)
