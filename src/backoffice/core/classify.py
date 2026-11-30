"""Step 1: classify + extract. Invalid output -> unclear."""
from __future__ import annotations

from backoffice.contracts.llm_steps import Classification, Extraction
from backoffice.contracts.pipeline import InboundItem, Toolbox

from . import prompts


def classify_and_extract(item: InboundItem, clean_text: str, tools: Toolbox,
                         clean_subject: str | None = None, history=(), attachments: str = "",
                         images=None) -> tuple[Classification, Extraction]:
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
        ext = (tools.llm.complete(prompts.EXTRACT_SYSTEM, user, Extraction, images=images) if images
               else tools.llm.complete(prompts.EXTRACT_SYSTEM, user, Extraction))
    except Exception:
        ext = Extraction.unclear()
    return cls, ext
