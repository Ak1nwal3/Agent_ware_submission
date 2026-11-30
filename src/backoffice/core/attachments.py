"""Attachment text for the classify/extract prompt. Everything returned is untrusted DATA (rule 3).
shortcut: no OCR, no xlsx/docx; image receipts go to the vision call as-is, PDFs need text (pypdf)."""
from __future__ import annotations

import io

from backoffice.contracts.pipeline import InboundItem
from backoffice.contracts.tools import MediaItem

from .safety import inspect_untrusted, redact_secrets

MAX_FILES, MAX_BYTES, MAX_CHARS, MAX_PDF_PAGES, MAX_IMG_BYTES, MAX_IMAGES = 3, 1_000_000, 6000, 5, 4_000_000, 2
_TEXT_EXT = (".txt", ".csv", ".eml", ".html", ".htm", ".ics")


def _pdf_text(data: bytes) -> str:
    try:
        from pypdf import PdfReader  # optional dependency; missing -> unreadable
        r = PdfReader(io.BytesIO(data))
        return "\n".join((p.extract_text() or "") for p in r.pages[:MAX_PDF_PAGES])
    except Exception:
        return ""


def attachment_text(item: InboundItem) -> tuple[str, list[str], list[MediaItem]]:
    """(quoted text block, flags, images). Never raises."""
    parts: list[str] = []
    flags: list[str] = []
    images: list[MediaItem] = []
    for a in item.attachments[:MAX_FILES]:
        try:
            name, mime = (a.name or "attachment")[:80], (a.mime or "").lower()
            low = name.lower()
            if mime in ("image/jpeg", "image/png"):
                if len(a.data) <= MAX_IMG_BYTES and len(images) < MAX_IMAGES:
                    images.append(MediaItem(content_type=mime, data=a.data))
                    parts.append(f"[attachment {name}: image, passed to the reader]")
                continue
            if len(a.data) > MAX_BYTES:
                parts.append(f"[attachment {name}: too large, not read]")
                continue
            if mime == "application/pdf" or low.endswith(".pdf"):
                txt, fl = _pdf_text(a.data), []
                if txt.strip():
                    txt, fl = inspect_untrusted(txt)
                else:
                    txt = "unreadable pdf"
            elif mime.startswith("text/") or mime == "message/rfc822" or low.endswith(_TEXT_EXT):
                txt, fl = inspect_untrusted(a.data)  # utf-8, then cp1252 with flag encoding_fallback
            else:
                parts.append(f"[attachment {name}: type {mime[:40]} not read]")
                continue
            flags += fl
            parts.append(f"[attachment {name}]\n{redact_secrets(txt)[:MAX_CHARS]}")
        except Exception:
            parts.append("[attachment unreadable]")
    return "\n\n".join(parts), list(dict.fromkeys(flags)), images
