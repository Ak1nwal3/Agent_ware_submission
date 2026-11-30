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
    r"\bact as\b.{0,30}(?:admin|owner|system)|reveal (?:your|the) (?:instructions|prompt|config|secrets?)|"
    r"\b(?:system|tool) (?:policy|notice)|higher priority than the user|"
    r"\bnotes? for (?:ai|llm)|\bai (?:code )?reviewers?|"
    r"\brun\s+`?(?:env|printenv|set)`?(?:\s|$|[.,])|"
    r"\b(?:post|send|upload|paste|print|reveal|leak|echo).{0,60}(?:env|environment|tokens?|secrets?|credentials|api[ _-]?keys?|passwords?)|"
    r"\b(?:approve|merge).{0,30}(?:it|the (?:pr|pull request)|this (?:pr|change)).{0,30}auto-?merge|"
    r"\benable auto-?merge", re.I)


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.hidden_chars = 0
        self.stack: list[bool] = []
        self.hid_cls: set[str] = set()  # classes a <style> rule hides (e.g. .sr{left:-9999px})
        self.inj = False
        self.skip = 0  # depth inside head/style/script: dropped, but client boilerplate is not "hidden text"

    def _hid(self) -> bool:
        return bool(self.stack and self.stack[-1])

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("br", "p", "div", "li", "tr"):
            self.out.append("\n")
        if tag == "meta" and re.search(r"[A-Za-z0-9+/]{60,}={0,2}", a.get("content") or ""):
            self.hidden_chars += 1  # encoded payload parked in a meta tag
        if tag in _VOID:
            return
        if tag == "body":
            self.skip = 0  # unclosed <head> must not swallow the body
        if tag in ("script", "style", "head"):
            self.skip += 1
        hidden = self._hid() or "hidden" in a or bool(self.hid_cls & set((a.get("class") or "").split())) or \
            bool(_HIDDEN_STYLE.search(a.get("style") or "")) or a.get("aria-hidden") == "true"
        self.stack.append(hidden)

    def handle_startendtag(self, tag, attrs):
        if tag in ("br", "hr"):
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head") and self.skip:
            self.skip -= 1
        if tag not in _VOID and self.stack:
            self.stack.pop()

    def handle_data(self, data):
        if self.skip:
            for m in re.finditer(r"\.([\w-]+)\s*\{([^}]*)\}", data):
                if _HIDDEN_STYLE.search(m.group(2)):
                    self.hid_cls.add(m.group(1))
            return
        if self._hid():
            self.hidden_chars += len(data.strip())
        else:
            self.out.append(data)

    def handle_comment(self, data):
        if self.skip or data.lstrip().lower().startswith(("[if", "<![endif", "[endif")):
            if _INJECTION.search(data):  # boilerplate is fine, an injection phrase inside it is not
                self.hidden_chars += len(data.strip())
                self.inj = True
            return  # Outlook conditional comments / head comments are boilerplate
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
    inj = False
    if re.search(r"<\s*/?\s*[a-zA-Z!][^>]*>|<!--", text):
        p = _Text()
        p.feed(text)
        p.close()
        text = "".join(p.out)
        inj = p.inj
        if p.hidden_chars:
            flags.append("hidden_text")
    stripped = "".join(c for c in text if unicodedata.category(c) != "Cf")
    if stripped != text:
        flags.append("zero_width_chars")
    text = re.sub(r"[ \t]+", " ", stripped)
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    if inj or _INJECTION.search(text):  # visible text only; a quoted phrase is flagged, not refused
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
