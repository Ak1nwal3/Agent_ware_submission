"""Step 1: classify + extract. Invalid output -> unclear."""
from __future__ import annotations

from backoffice.contracts.llm_steps import Classification, Extraction
from backoffice.contracts.pipeline import InboundItem, Toolbox

from . import prompts, read_tools
from .audit import audit

MAX_ASKS = 3


def _tools_ok(tools: Toolbox) -> bool:
    if not hasattr(tools.llm, "complete_with_tools"):
        return False
    try:
        return not tools.store.is_paused()
    except Exception:
        return False  # cannot tell: plain call, no new failure mode


def classify_and_extract(item: InboundItem, clean_text: str, tools: Toolbox,
                         clean_subject: str | None = None, history=(), attachments: str = "",
                         images=None, client_id: int = 0, flags=()) -> tuple[Classification, Extraction]:
    subj = item.subject if clean_subject is None else clean_subject
    user = prompts.classify_user(item.sender, subj, clean_text, tools.clock.now(), tools.config.timezone, history,
                                 attachments)
    try:
        cls = tools.llm.complete(prompts.CLASSIFY_SYSTEM, user, Classification)
    except Exception:
        cls = Classification.unclear()
    if cls.type not in ("invoice", "receipt"):
        images = None  # photos only matter for invoices/receipts
    try:  # images only reach the extraction call
        if images:
            ext = tools.llm.complete(prompts.EXTRACT_SYSTEM, user, Extraction, images=images)
        elif _tools_ok(tools):  # exec-p5: read-only lookups, extraction only, never while paused
            specs, run = read_tools.build(tools, item, client_id, list(history), flags)
            ext = tools.llm.complete_with_tools(prompts.EXTRACT_SYSTEM + prompts.EXTRACT_TOOLS_NOTE, user, Extraction,
                                                specs, run)
            if any(i.startswith("llm_error") for i in ext.issues):  # API/transport fault only (not a cap overrun or bad JSON)
                audit(tools, item, "read_tools_fallback", "llm.complete_with_tools", ext.issues[-1][:80],
                      "tool call failed; one plain extraction call instead", list(flags))
                ext = tools.llm.complete(prompts.EXTRACT_SYSTEM, user, Extraction)
        else:
            ext = tools.llm.complete(prompts.EXTRACT_SYSTEM, user, Extraction)
    except Exception:
        ext = Extraction.unclear()
    if len(ext.asks) > MAX_ASKS:  # strict schemas cannot say maxItems: cap in code, the rest goes to the owner
        ext = ext.model_copy(update={"asks": ext.asks[:MAX_ASKS], "more_requests": True})
    if ext.asks:
        ext = ext.model_copy(update={"asks": [a.model_copy(update={"party_size": max(1, min(20, a.party_size or 1))})
                                              for a in ext.asks]})
    return cls, ext
