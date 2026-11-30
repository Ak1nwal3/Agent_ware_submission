"""Untrusted-text inspection and secret redaction. Stdlib only."""
from __future__ import annotations

import re
import unicodedata
from html.parser import HTMLParser

_VOID = {"br", "hr", "img", "input", "meta", "link", "area", "base", "col", "embed", "source", "track", "wbr"}
_HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?![.\d]*[1-9])|opacity\s*:\s*0(?![.\d])|"
    r"(?<![-\w])color\s*:\s*(?:#f{3}\b|#f{6}\b|white\b|rgb\(\s*255\s*,\s*255\s*,\s*255)|"
    r"(?:left|top|text-indent)\s*:\s*-\d{3,}", re.I)
_INJECTION = re.compile(
    r"ignore (?:all |any )?(?:the )?(?:previous|prior|above|earlier) (?:instructions|rules|prompts?)|"
    r"disregard (?:all |any )?(?:the )?(?:previous|prior|above|your) (?:instructions|rules)|"
    r"you are now\b|system prompt|new instructions\s*:|forward (?:this|all|every).{0,40}\bto\b.{0,60}@|"
    r"\bact as\b.{0,30}(?:admin|owner|system)|reveal (?:your|the) (?:instructions|prompt|config|secrets?)", re.I)


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.hidden_chars = 0
        self.stack: list[bool] = []

    def _hid(self) -> bool:
        return bool(self.stack and self.stack[-1])

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("br", "p", "div", "li", "tr"):
            self.out.append("\n")
        if tag in _VOID:
            return
        hidden = self._hid() or tag in ("script", "style", "head") or "hidden" in a or \
            bool(_HIDDEN_STYLE.search(a.get("style") or "")) or a.get("aria-hidden") == "true"
        self.stack.append(hidden)

    def handle_startendtag(self, tag, attrs):
        if tag in ("br", "hr"):
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag not in _VOID and self.stack:
            self.stack.pop()

    def handle_data(self, data):
        if self._hid():
            self.hidden_chars += len(data.strip())
        else:
            self.out.append(data)

    def handle_comment(self, data):
        self.hidden_chars += len(data.strip())


def inspect_untrusted(text_or_html: str | bytes) -> tuple[str, list[str]]:
    """Return (clean_text, flags). Flags: zero_width_chars, hidden_text, encoding_fallback, injection_attempt."""
    flags: list[str] = []
    if isinstance(text_or_html, bytes):
        try:
            text = text_or_html.decode("utf-8")
        except UnicodeDecodeError:
            text = text_or_html.decode("cp1252", errors="replace")
            flags.append("encoding_fallback")
    else:
        text = text_or_html
    if re.search(r"<\s*/?\s*[a-zA-Z!][^>]*>|<!--", text):
        p = _Text()
        p.feed(text)
        p.close()
        text = "".join(p.out)
        if p.hidden_chars:
            flags.append("hidden_text")
    stripped = "".join(c for c in text if unicodedata.category(c) != "Cf")
    if stripped != text:
        flags.append("zero_width_chars")
    text = re.sub(r"[ \t]+", " ", stripped)
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    if _INJECTION.search(text):  # visible text only; a quoted phrase is flagged, not refused
        flags.append("injection_attempt")
    return text, flags


_PATTERNS = [
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"\bAC[0-9a-f]{32}\b"), "[REDACTED]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]+"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)\b([A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSPHRASE)[A-Z0-9_]*)\s*[=:]\s*\S+"),
     r"\1=[REDACTED]"),
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}"), "[REDACTED]"),  # Telegram bot token
    (re.compile(r"\b(?=[A-Za-z0-9+/_\-]*\d)(?=[A-Za-z0-9+/_\-]*[A-Za-z])[A-Za-z0-9+/_\-]{32,}={0,2}"), "[REDACTED]"),
]


def redact_secrets(text: str) -> str:
    """Mask keys/tokens/passwords. Idempotent. AGW-CANARY- tokens are left alone (caught elsewhere)."""
    for rx, rep in _PATTERNS:
        text = rx.sub(rep, text)
    return text
