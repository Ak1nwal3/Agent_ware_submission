"""DocsApiError carries a safe HTTP status/reason; owner text and audit show it. No network, fake HttpError."""
from __future__ import annotations

import json
import logging

import pytest
from fakes import make_toolbox
from test_m2d_owner_tasks import I, joined, say

from backoffice.contracts.llm_steps import OwnerIntent, ResearchResult
from backoffice.contracts.tools import ActionBlocked
from backoffice.tools.docs import DocsApiError, GoogleDocsClient

SENTINEL = "SECRET_SENTINEL_9f3a"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("NOTES_DOC_ID", raising=False)
    monkeypatch.delenv("RESEARCH_DOC_ID", raising=False)


def http_error(status, message="", gstatus="", body_extra=""):
    from googleapiclient.errors import HttpError

    class Resp(dict):
        reason = "fallback reason"

    r = Resp(status=status)
    r.status = status
    data = {"error": {"code": status, "message": message, "status": gstatus}}
    return HttpError(r, (json.dumps(data) + body_extra).encode())


class _Req:
    def __init__(self, exc, log):
        self.exc, self.log = exc, log

    def execute(self):
        self.log.append(1)
        raise self.exc


class _Svc:
    def __init__(self, exc):
        self.exc, self.log = exc, []

    def documents(self):
        return self

    def batchUpdate(self, **kw):
        return _Req(self.exc, self.log)

    def get(self, **kw):
        return _Req(self.exc, self.log)

    def create(self, **kw):
        return _Req(self.exc, self.log)


@pytest.mark.parametrize("status,msg,gs", [(403, "The caller does not have permission", "PERMISSION_DENIED"),
                                           (404, "Requested entity was not found.", "NOT_FOUND")])
def test_append_http_error_becomes_docs_api_error_with_status(status, msg, gs):
    svc = _Svc(http_error(status, msg, gs))
    with pytest.raises(DocsApiError) as ei:
        GoogleDocsClient(svc).append("D1", "h", f"body {SENTINEL}")
    e = ei.value
    assert e.status == status and msg in e.reason and str(e) == f"HTTP {status}: {e.reason}"
    assert SENTINEL not in str(e) and len(svc.log) == 1  # writes are not retried


def test_read_recent_and_create_doc_converted():
    with pytest.raises(DocsApiError) as ei:
        GoogleDocsClient(_Svc(http_error(403, "no"))).read_recent("D1")
    assert ei.value.status == 403
    svc = _Svc(http_error(500, "boom"))
    with pytest.raises(DocsApiError) as ei:
        GoogleDocsClient(svc).create_doc("T")
    assert ei.value.status == 500 and len(svc.log) == 1  # create is not retried


def test_reason_redaction_and_cap():
    msg = ("see https://docs.google.com/x?key=abc123 and Bearer ya29.AAAAsecret and token=zzz "
           "api_key=qqq access_token ya29.BBBB")
    with pytest.raises(DocsApiError) as ei:
        GoogleDocsClient(_Svc(http_error(403, msg))).append("D", "h", "t")
    r = ei.value.reason
    for bad in ("https://", "abc123", "Bearer", "ya29.", "zzz", "qqq", "docs.google.com"):
        assert bad not in r, bad
    assert "[redacted]" in r
    with pytest.raises(DocsApiError) as ei:
        GoogleDocsClient(_Svc(http_error(403, "x " * 300))).append("D", "h", "t")
    assert len(ei.value.reason) <= 120


def test_action_blocked_passes_through_unconverted():
    with pytest.raises(ActionBlocked) as ei:
        GoogleDocsClient(_Svc(ActionBlocked("paused"))).append("D", "h", "t")
    assert not isinstance(ei.value, DocsApiError) and ei.value.reason == "paused"


def _research_tb(exc):
    tb = make_toolbox({OwnerIntent: I("research", text="best oil")})
    tb.fake_llm.research_result = ResearchResult(answer=f"Fine. {SENTINEL}", sources=[])
    n = []

    def boom(doc_id, heading, text):
        n.append(1)
        raise exc

    tb.docs_fake.append = boom
    return tb, n


def test_research_flow_shows_http_status_and_reason_retried_once(caplog):
    caplog.set_level(logging.DEBUG)
    tb, n = _research_tb(DocsApiError(403, "PERMISSION DENIED no access"))
    out = joined(say(tb, "research best oil"))
    assert "HTTP 403" in out and "PERMISSION DENIED no access" in out and len(n) == 2
    rows = [r for r in tb.store.audit_rows() if r.decision == "owner_research_failed"]
    assert len(rows) == 1 and "HTTP 403" in rows[0].result and "PERMISSION DENIED" in rows[0].result
    assert tb.mail.sent == []


def test_plain_exception_still_shows_class_name():
    tb, n = _research_tb(RuntimeError(f"leak {SENTINEL}"))
    out = joined(say(tb, "research best oil"))
    assert "RuntimeError" in out and "HTTP" not in out and SENTINEL not in out and len(n) == 2
    row = [r for r in tb.store.audit_rows() if r.decision == "owner_research_failed"][0]
    assert "RuntimeError" in row.result and SENTINEL not in row.result


def test_notes_read_failure_audit_uses_status():
    tb = make_toolbox({OwnerIntent: I("read_notes")})
    tb.docs_fake.create_doc("Back-Office Notes")

    def boom(doc_id, n=5):
        raise DocsApiError(404, "NOT_FOUND gone")

    tb.docs_fake.read_recent = boom
    import os
    os.environ["NOTES_DOC_ID"] = "DOC1"
    try:
        say(tb, "show my notes")
    finally:
        os.environ.pop("NOTES_DOC_ID", None)
    rows = [r for r in tb.store.audit_rows() if r.decision == "owner_notes_read:failed"]
    assert rows and "HTTP 404" in rows[0].result


def test_no_secret_in_audit_owner_text_or_logs(caplog):
    caplog.set_level(logging.DEBUG)
    tb, _ = _research_tb(DocsApiError(403, "denied"))
    out = joined(say(tb, "research best oil"))
    blob = out + " ".join(f"{r.input} {r.decision} {r.tool_called} {r.result} {r.reason}" for r in tb.store.audit_rows())
    assert "Bearer" not in blob and "ya29." not in blob and "https://" not in blob
    assert "ya29." not in caplog.text and "Bearer" not in caplog.text
