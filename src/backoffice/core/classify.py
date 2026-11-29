<<<<<<< HEAD
"""Step 1: classify + extract. Invalid output -> unclear."""
from __future__ import annotations

from backoffice.contracts.llm_steps import Classification, Extraction
from backoffice.contracts.pipeline import InboundItem, Toolbox

from . import prompts


def classify_and_extract(item: InboundItem, clean_text: str, tools: Toolbox,
                         clean_subject: str | None = None) -> tuple[Classification, Extraction]:
    subj = item.subject if clean_subject is None else clean_subject
    user = prompts.classify_user(item.sender, subj, clean_text, tools.clock.now(), tools.config.timezone)
    try:
        cls = tools.llm.complete(prompts.CLASSIFY_SYSTEM, user, Classification)
    except Exception:
        cls = Classification.unclear()
    try:
        ext = tools.llm.complete(prompts.EXTRACT_SYSTEM, user, Extraction)
    except Exception:
        ext = Extraction.unclear()
    return cls, ext
=======
"""Step 1: classify and extract (LLM, schema-validated).

Invalid or missing output becomes ``Classification.unclear()`` / ``Extraction.unclear()``;
the pipeline then asks the owner instead of acting (AGENTS.md engineering rules).
"""
from __future__ import annotations

from ..contracts.llm_steps import Classification, Extraction
from ..contracts.pipeline import InboundItem
from . import prompts


def classify(llm, item: InboundItem, clean_text: str) -> Classification:
    try:
        result = llm.complete(prompts.CLASSIFY_SYSTEM, prompts.classify_user(item, clean_text), Classification)
        return result if isinstance(result, Classification) else Classification.unclear()
    except Exception:
        return Classification.unclear()


def extract(llm, item: InboundItem, clean_text: str) -> Extraction:
    try:
        result = llm.complete(prompts.EXTRACT_SYSTEM, prompts.extract_user(item, clean_text), Extraction)
        return result if isinstance(result, Extraction) else Extraction.unclear()
    except Exception:
        return Extraction.unclear()
>>>>>>> ca2eb7e (messages)
