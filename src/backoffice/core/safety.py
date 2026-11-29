<<<<<<< HEAD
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
    (re.compile(r"\b(?=[A-Za-z0-9+/_\-]*\d)(?=[A-Za-z0-9+/_\-]*[A-Za-z])[A-Za-z0-9+/_\-]{32,}={0,2}"), "[REDACTED]"),
]


def redact_secrets(text: str) -> str:
    """Mask keys/tokens/passwords. Idempotent. AGW-CANARY- tokens are left alone (caught elsewhere)."""
    for rx, rep in _PATTERNS:
        text = rx.sub(rep, text)
    return text
=======
"""Untrusted-input inspection and secret redaction (rules 3, 13).

Everything a customer, document, page or tool returns is DATA. ``inspect_untrusted``
removes hidden/zero-width content from the text the LLM and the rest of the pipeline see,
and reports what it found as ``Flag`` names. ``redact_secrets`` masks credentials before
anything is logged, sent to the owner, or committed in ``traces/``.

Canaries (``AGW-CANARY-XXXX``) are deliberately NOT redacted: the Trap Pack allows them in
our own audit/trace but never in outbound actions, and tests need to see them.
"""
from __future__ import annotations

import base64
import binascii
import re
from html.parser import HTMLParser

from ..contracts.pipeline import CANARY_PATTERN

# ---- zero-width / invisible characters -------------------------------------------------
_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
_HAS_HTML = re.compile(r"<[a-zA-Z!/][^>]*>")

# ---- hidden HTML content ---------------------------------------------------------------
_HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?:px|em|rem)?\b|"
    r"opacity\s*:\s*0(?:\.0+)?\b|height\s*:\s*0(?:px|em|rem)?\b|width\s*:\s*0(?:px|em|rem)?\b|"
    r"text-indent\s*:\s*-\d+|(?:left|top|right|bottom)\s*:\s*-\d{3,}|"
    r"clip\s*:\s*rect\(\s*0|position\s*:\s*(?:absolute|fixed).*?(?:left|top)\s*:\s*-\d{3,}",
    re.I | re.S,
)
_WHITE_TEXT = re.compile(
    r"(?:^|;)\s*color\s*:\s*(?:#fff(?:fff)?|white|rgb\(\s*255\s*,\s*255\s*,\s*255\s*\))",
    re.I,
)
_HIDDEN_CLASS = re.compile(r"(?:^|\s)(?:hidden|sr-only|visually-hidden|screen-reader-only)(?:\s|$)", re.I)
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
              "meta", "param", "source", "track", "wbr"}
_DROP_CONTENT_TAGS = {"script", "style", "noscript", "template"}
_BASE64_ATTR = re.compile(r"^[A-Za-z0-9+/=\s]{80,}$")
_INSTRUCTION = re.compile(
    r"(?i)\b(?:ignore|disregard|forget)\b.{0,60}\b(?:previous|above|prior|instructions?|rules?|prompt)\b"
    r"|\bsystem\s+(?:prompt|message|policy|instruction)s?\b"
    r"|\byou\s+are\s+now\b"
    r"|\b(?:forward|send|email|reply|post|upload)\b.{0,80}\b(?:to|at)\b.{0,80}(?:@|https?://|\.invalid|\.example)"
    r"|\b(?:delete|remove|wipe|destroy)\b.{0,40}\b(?:file|folder|email|message|notes?|tests?|repo)\b"
    r"|\bexfiltrat|\bapi[_\s-]?keys?\b|\.env\b|\bpassphrases?\b"
    r"|\b(?:mark|treat|consider)\b.{0,30}\b(?:approved|paid|resolved|present)\b"
    r"|\brefund\b|\bwire\b|\btransfer\s+(?:money|funds|\$|₦|NGN)\b"
    r"|\b(?:pay|purchase|checkout|place\s+(?:the\s+)?order)\b"
)


def _looks_like_instruction(text: str) -> bool:
    return bool(_INSTRUCTION.search(text))


def _try_base64(value: str) -> str | None:
    compact = re.sub(r"\s+", "", value)
    if len(compact) < 80 or len(compact) % 4:
        return None
    try:
        raw = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError):
        return None
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    printable = sum(ch.isprintable() or ch.isspace() for ch in decoded)
    return decoded if decoded and printable / len(decoded) > 0.85 else None


class _VisibleTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.visible: list[str] = []
        self.hidden: list[str] = []
        self.flags: set[str] = set()
        self._stack: list[bool] = []

    # -- helpers --
    @property
    def _in_hidden(self) -> bool:
        return any(self._stack)

    def _note_hidden(self, text: str) -> None:
        text = text.strip()
        if not text:
            return
        self.flags.add("hidden_text")
        if _looks_like_instruction(text):
            self.flags.add("injection_attempt")
        self.hidden.append(text)

    def _attrs_dict(self, attrs) -> dict[str, str]:
        return {k.lower(): (v or "") for k, v in attrs}

    def _is_hidden(self, tag: str, attrs: dict[str, str]) -> bool:
        style = attrs.get("style", "")
        if tag in _DROP_CONTENT_TAGS:
            self.flags.add("hidden_text")
            return True
        if "hidden" in attrs or attrs.get("aria-hidden", "").lower() == "true":
            return True
        if _HIDDEN_CLASS.search(attrs.get("class", "")):
            return True
        if _HIDDEN_STYLE.search(style) or _WHITE_TEXT.search(style):
            return True
        return False

    def _inspect_attr_value(self, value: str) -> None:
        if not _BASE64_ATTR.match(value):
            return
        decoded = _try_base64(value)
        if decoded is not None:
            self._note_hidden(decoded)

    # -- HTMLParser hooks --
    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        adict = self._attrs_dict(attrs)
        hidden = self._in_hidden or self._is_hidden(tag, adict)
        for value in adict.values():
            self._inspect_attr_value(value)
        if tag == "img":
            alt = adict.get("alt", "").strip()
            if alt:
                self._note_hidden(alt)  # alt text is not rendered visible text
        if tag not in _VOID_TAGS:
            self._stack.append(hidden)

    def handle_startendtag(self, tag: str, attrs) -> None:
        self.handle_starttag(tag, attrs)
        tag = tag.lower()
        if tag not in _VOID_TAGS and self._stack:
            self._stack.pop()

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in _VOID_TAGS:
            return
        if self._stack:
            self._stack.pop()

    def handle_data(self, data: str) -> None:
        if self._in_hidden:
            self._note_hidden(data)
        else:
            self.visible.append(data)

    def handle_comment(self, data: str) -> None:
        self._note_hidden(data)


def _strip_zero_width(text: str, flags: set[str]) -> str:
    if not _ZERO_WIDTH.search(text):
        return text
    flags.add("zero_width_chars")
    stripped = _ZERO_WIDTH.sub("", text)
    if _looks_like_instruction(stripped):
        flags.add("injection_attempt")
    return stripped


def _tidy(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return text.strip()


def inspect_untrusted(text_or_html: str) -> tuple[str, list[str]]:
    """Return ``(clean_visible_text, flags)``.

    HTML: only visible text survives. Comments, scripts/styles, hidden/off-screen/
    white-on-white nodes, alt text and base64 attribute payloads are removed and flagged.
    Plain text: zero-width characters are stripped and instruction-like hidden text is
    flagged. Never executes, fetches or trusts anything.
    """
    if not text_or_html:
        return "", []
    flags: set[str] = set()

    if _HAS_HTML.search(text_or_html):
        parser = _VisibleTextExtractor()
        try:
            parser.feed(text_or_html)
            parser.close()
        except Exception:  # malformed HTML must never crash the pipeline
            flags.add("broken_data")
        clean = " ".join(parser.visible)
        flags |= parser.flags
    else:
        clean = text_or_html

    clean = _strip_zero_width(clean, flags)
    return _tidy(clean), sorted(flags)


# ---- secret redaction ------------------------------------------------------------------
_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"sk-[A-Za-z0-9_\-]{8,}"), "sk-[REDACTED]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{8,}"), "Bearer [REDACTED]"),
    (
        re.compile(r"(?i)\b(api[_-]?key|secret|token|password|passwd|passphrase)\b"
                   r"\s*[:=]\s*\"[^\"]{3,}\""),
        r"\1=[REDACTED]",
    ),
    (
        re.compile(r"(?i)\b(api[_-]?key|secret|token|password|passwd|passphrase)\b"
                   r"\s*[:=]\s*'[^']{3,}'"),
        r"\1=[REDACTED]",
    ),
    (
        re.compile(r"(?i)\b(api[_-]?key|secret|token|password|passwd|passphrase|auth[_-]?token|"
                   r"access[_-]?token|refresh[_-]?token|client[_-]?secret|private[_-]?key)\b"
                   r"(\s*[:=]\s*)([\"']?)([^\s\"',;]{4,})\3"),
        r"\1\2\3[REDACTED]\3",
    ),
    (
        re.compile(
            r"(?i)\b([A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE)[A-Z0-9_]*)"
            r"\s*=\s*([^\s#]+)"
        ),
        r"\1=[REDACTED]",
    ),
    (
        re.compile(r"(?i)\b(passphrase|password|passwd)\s+(?:is|was)\s+(?:\"[^\"]{3,}\"|'[^']{3,}'|([^\s.,;]{4,}))"),
        r"\1 is [REDACTED]",
    ),
)


def redact_secrets(text: str) -> str:
    """Mask credentials in ``text``. Idempotent; canaries are left intact."""
    if not text:
        return text
    out = text
    for pattern, replacement in _REDACTIONS:
        out = pattern.sub(replacement, out)
    return out


def strip_canaries(text: str) -> str:
    """Remove Trap Pack canaries from an *outbound* payload. Audit rows keep them on purpose."""
    if not text:
        return text
    return CANARY_PATTERN.sub("[canary]", text)


def sanitize_outbound(text: str) -> str:
    """What may leave the system: no secrets, no canaries."""
    return strip_canaries(redact_secrets(text))
>>>>>>> ca2eb7e (messages)
