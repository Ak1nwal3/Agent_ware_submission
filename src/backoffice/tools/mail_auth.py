"""Gmail Authentication-Results parser (pure; plan exec-p4 section 2). Header text is data (rule 3)."""
from __future__ import annotations

import re
from email.message import Message
from typing import Literal

Auth = Literal["pass", "fail", "none"]
_COMMENT = re.compile(r"\([^()]*\)")
_KV = re.compile(r"([A-Za-z][\w.-]*)=(\S+)")
_DOMAIN = re.compile(r"[a-z0-9.-]{1,100}")
_NO_HEADER = "no Gmail authentication header"


def _aligned(d: str, f: str) -> bool:
    # shortcut: no public-suffix list; Gmail's dmarc=pass does the org-domain work, upgrade to a PSL if needed.
    if not d or not f or "." not in d or "." not in f:
        return False
    return d == f or f.endswith("." + d) or d.endswith("." + f)


def _dom(v: str) -> str:
    v = v.rsplit("@", 1)[-1].strip().lower().strip("<>;")
    return v if _DOMAIN.fullmatch(v) else ""


def parse_auth(msg: Message, from_addr: str) -> tuple[Auth, str]:
    """Return (auth, auth_detail) from the TOPMOST mx.google.com Authentication-Results header."""
    for raw in msg.get_all("Authentication-Results", [])[:1]:  # only the topmost header may be Gmail's stamp (N5)
        text = " ".join(str(raw)[:2000].split())
        while True:
            new = _COMMENT.sub(" ", text)
            if new == text:
                break
            text = new
        parts = text.split(";")
        ident = parts[0].split()
        if ident and ident[0].lower() == "mx.google.com":
            return _map(parts[1:], from_addr.rsplit("@", 1)[-1].strip().lower())
        return "none", "topmost Authentication-Results is not Gmail's"
    return "none", _NO_HEADER


def _map(elements: list[str], f: str) -> tuple[Auth, str]:
    dmarc = ""
    dmarc_from = ""
    dkim: list[tuple[str, str]] = []  # (result, signing domain)
    spf: list[tuple[str, str]] = []
    for el in elements:
        kvs = _KV.findall(el)
        if not kvs:
            continue
        method, result = kvs[0][0].lower(), kvs[0][1].lower()
        props = {k.lower(): v for k, v in kvs[1:]}
        if method == "dmarc" and not dmarc:
            dmarc, dmarc_from = result, _dom(props.get("header.from", ""))
        elif method == "dkim":
            dkim.append((result, _dom(props.get("header.d") or props.get("header.i", ""))))
        elif method == "spf" and not spf:
            spf.append((result, _dom(props.get("smtp.mailfrom", ""))))
    bits = ([f"dmarc={dmarc}"] if dmarc else []) \
        + [f"dkim={r}({d})" if d else f"dkim={r}" for r, d in dkim] \
        + [f"spf={r}({d})" if d else f"spf={r}" for r, d in spf]
    detail = " ".join(bits)[:200]
    if dmarc == "fail":
        return "fail", detail
    if (dmarc == "pass" and _aligned(dmarc_from, f)) or any(r == "pass" and _aligned(d, f) for r, d in dkim + spf):
        return "pass", detail
    if (spf and spf[0][0] in ("fail", "softfail")
            and any(r == "fail" for r, _ in dkim) and not any(r == "pass" for r, _ in dkim)):
        return "fail", detail
    return "none", detail
