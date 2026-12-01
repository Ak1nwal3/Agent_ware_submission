"""Google Docs workspace (Notes, Research). Append-only: no method deletes or rewrites content."""
from __future__ import annotations

import re

_MARK = re.compile(r"(?m)^=== (.*) ===$")
_SECRET = re.compile(r"(?i)(bearer\s+\S+|https?://\S+|[?&][\w.-]+=\S*|\bya29\.\S+|\b(?:access_token|api[_-]?key|token)\b\S*)")


class DocsApiError(Exception):
    """Google Docs API failure. Safe to show the owner: only status and a short sanitized reason."""

    def __init__(self, status: int | None, reason: str):
        self.status = status
        self.reason = reason
        super().__init__(f"HTTP {status}: {reason}" if status is not None else reason)


def _reason(err) -> str:
    import json
    text = ""
    try:
        data = json.loads(err.content.decode("utf-8", "replace"))["error"]
        text = " ".join(str(x) for x in (data.get("status"), data.get("message")) if x)
    except Exception:
        text = str(getattr(getattr(err, "resp", None), "reason", "") or "")
    text = _SECRET.sub("[redacted]", " ".join(text.split()))
    return (text[:117] + "...") if len(text) > 120 else (text or "request failed")


class GoogleDocsClient:
    def __init__(self, service=None):
        if service is None:
            from googleapiclient.discovery import build
            from .google_auth import BASE_SCOPES, DOCS_SCOPE, get_credentials
            service = build("docs", "v1", credentials=get_credentials(BASE_SCOPES + [DOCS_SCOPE]),
                            cache_discovery=False)
        self._svc = service

    @staticmethod
    def _run(req, retry: bool = True):
        from googleapiclient.errors import HttpError
        try:
            try:
                return req.execute()
            except Exception:  # retry once (rule 11) for safe reads only; writes could duplicate
                if not retry:
                    raise
                return req.execute()
        except HttpError as e:
            status = getattr(getattr(e, "resp", None), "status", None)
            raise DocsApiError(int(status) if status is not None else None, _reason(e)) from None

    def create_doc(self, title: str) -> str:
        return self._run(self._svc.documents().create(body={"title": title}), retry=False)["documentId"]

    def append(self, doc_id: str, heading: str, text: str) -> None:
        heading = " ".join(heading.split())  # one line, so the entry marker stays parseable
        body = "\n".join(l if not _MARK.match(l) else " " + l for l in text.splitlines())  # text cannot forge a marker
        req = {"insertText": {"endOfSegmentLocation": {}, "text": f"\n=== {heading} ===\n{body}\n"}}
        self._run(self._svc.documents().batchUpdate(documentId=doc_id, body={"requests": [req]}))

    def read_recent(self, doc_id: str, n: int = 5) -> list[str]:
        doc = self._run(self._svc.documents().get(documentId=doc_id))
        text = "".join(e.get("textRun", {}).get("content", "")
                       for blk in doc.get("body", {}).get("content", [])
                       for e in blk.get("paragraph", {}).get("elements", []))
        parts = _MARK.split(text)  # [preamble, heading, body, heading, body, ...]
        entries = [f"{parts[i]}\n{parts[i + 1].strip()}".strip() for i in range(1, len(parts) - 1, 2)]
        return entries[-n:] if n > 0 else []
