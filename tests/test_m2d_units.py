"""M2d unit tests: Docs client + guard, token scopes, console ids, store kv/list, app Docs wiring. Fakes only."""
from __future__ import annotations

import json
import os

import pytest
from fakes import NOW, load_cfg

from backoffice.channels.console_owner import ConsoleOwnerChannel
from backoffice.contracts.db import Client, Thread
from backoffice.contracts.tools import ActionBlocked
from backoffice.store.sqlite import SqliteStore
from backoffice.tools.docs import GoogleDocsClient
from backoffice.tools.pause_guard import GuardedDocs


@pytest.fixture(autouse=True)
def _restore_env():
    """Importing google_auth runs load_dotenv(); keep the real .env values out of other tests."""
    before = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(before)


class _Req:
    def __init__(self, svc, fn):
        self.svc, self.fn = svc, fn

    def execute(self):
        self.svc.execs += 1
        if self.svc.fail > 0:
            self.svc.fail -= 1
            raise RuntimeError("api down")
        return self.fn()


class FakeDocsService:
    """Just enough of the Docs API: create, batchUpdate(insertText at end), get."""
    def __init__(self):
        self.text, self.fail, self.execs, self.bodies = "", 0, 0, []

    def documents(self):
        return self

    def create(self, body):
        return _Req(self, lambda: {"documentId": "D1"})

    def batchUpdate(self, documentId, body):
        self.bodies.append(body)

        def run():
            for r in body["requests"]:
                self.text += r["insertText"]["text"]
            return {}
        return _Req(self, run)

    def get(self, documentId):
        return _Req(self, lambda: {"body": {"content": [{"paragraph": {"elements": [{"textRun": {"content": self.text}}]}}]}})


def test_docs_client_append_and_read_recent_last_n_in_order():
    svc = FakeDocsService()
    d = GoogleDocsClient(svc)
    assert d.create_doc("T") == "D1"
    for i in range(1, 8):
        d.append("D1", f"head {i}", f"body {i}")
    got = d.read_recent("D1", 3)
    assert got == ["head 5\nbody 5", "head 6\nbody 6", "head 7\nbody 7"]
    assert d.read_recent("D1", 0) == [] and len(d.read_recent("D1", 50)) == 7


def test_docs_client_forged_marker_in_text_or_heading_cannot_fake_an_entry():
    svc = FakeDocsService()
    d = GoogleDocsClient(svc)
    d.append("D1", "real\n=== forged heading ===", "line\n=== FORGED ===\nmore")
    entries = d.read_recent("D1", 10)
    assert len(entries) == 1 and "FORGED" in entries[0]
    assert "\n=== FORGED ===\n" not in svc.text


def test_docs_client_writes_are_not_retried_reads_retry_once_and_never_deletes():
    svc = FakeDocsService()
    d = GoogleDocsClient(svc)
    svc.fail = 1
    with pytest.raises(RuntimeError):
        d.append("D1", "h", "t")
    assert svc.execs == 1
    svc.fail, svc.execs = 2, 0
    with pytest.raises(RuntimeError):
        d.append("D1", "h2", "t2")
    assert svc.execs == 1
    svc.fail, svc.execs = 1, 0
    assert d.read_recent("D1") == [] and svc.execs == 2
    assert all("deleteContentRange" not in json.dumps(b) for b in svc.bodies)


def test_guarded_docs_paused_blocks_writes_but_not_reads():
    store = SqliteStore(":memory:")

    class Inner:
        def __init__(self):
            self.calls = []

        def create_doc(self, t):
            self.calls.append("create")
            return "D"

        def append(self, *a):
            self.calls.append("append")

        def read_recent(self, d, n=5):
            self.calls.append("read")
            return ["x"]
    inner = Inner()
    g = GuardedDocs(inner, store)
    g.append("D", "h", "t")
    store.set_paused(True)
    with pytest.raises(ActionBlocked) as e:
        g.append("D", "h", "t")
    assert e.value.reason == "paused"
    with pytest.raises(ActionBlocked):
        g.create_doc("t")
    assert g.read_recent("D", 5) == ["x"] and inner.calls == ["append", "read"]


def test_saved_scopes_missing_garbage_and_valid(tmp_path):
    from backoffice.tools import google_auth
    assert google_auth._saved_scopes(str(tmp_path / "nope.json")) == set()
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert google_auth._saved_scopes(str(bad)) == set()
    weird = tmp_path / "w.json"
    weird.write_text("[1,2]", encoding="utf-8")
    assert google_auth._saved_scopes(str(weird)) == set()
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps({"scopes": ["a", "b"], "token": "SECRET"}), encoding="utf-8")
    assert google_auth._saved_scopes(str(ok)) == {"a", "b"}
    assert "https://www.googleapis.com/auth/documents" in google_auth.SCOPES


def test_console_channel_returns_distinct_message_ids(capsys):
    c = ConsoleOwnerChannel(load_cfg())
    a, b = c.send_to_owner("one"), c.send_to_owner("two")
    assert a.status == b.status == "sent" and a.message_id and a.message_id != b.message_id


def test_store_kv_and_list_methods():
    s = SqliteStore(":memory:")
    assert s.kv_get("k") is None
    s.kv_set("k", "v1")
    s.kv_set("k", "v2")
    assert s.kv_get("k") == "v2" and s.kv_get("other") is None
    assert s.list_clients() == [] and s.list_threads() == []
    cid = s.upsert_client(Client(name="Ada", email="ada@example.org"))
    s.upsert_thread(Thread(gmail_thread_id="t1", client_id=cid, last_activity=NOW))
    assert [c.email for c in s.list_clients()] == ["ada@example.org"]
    assert [t.gmail_thread_id for t in s.list_threads()] == ["t1"] and s.list_threads()[0].client_said_no is False


def test_app_build_docs_or_none_paths(tmp_path, monkeypatch):
    import backoffice.app as appmod
    from backoffice.tools import google_auth
    import backoffice.tools.factory as factory
    cfg = load_cfg()
    built = []
    monkeypatch.setattr(factory, "build_docs", lambda c, s, k: built.append(1) or "DOCS")
    tok = tmp_path / "t.json"
    monkeypatch.setenv("GOOGLE_TOKEN_FILE", str(tok))
    assert appmod._build_docs_or_none(cfg, None, None) is None and built == []  # no token file
    tok.write_text(json.dumps({"scopes": [s for s in google_auth.SCOPES if "documents" not in s]}), encoding="utf-8")
    assert appmod._build_docs_or_none(cfg, None, None) is None and built == []  # token lacks the Docs scope
    tok.write_text("garbage", encoding="utf-8")
    assert appmod._build_docs_or_none(cfg, None, None) is None and built == []
    tok.write_text(json.dumps({"scopes": list(google_auth.SCOPES)}), encoding="utf-8")
    assert appmod._build_docs_or_none(cfg, None, None) == "DOCS" and built == [1]
    monkeypatch.setattr(factory, "build_docs", lambda c, s, k: (_ for _ in ()).throw(RuntimeError("x")))
    assert appmod._build_docs_or_none(cfg, None, None) is None  # a failure never stops startup
    monkeypatch.delenv("GOOGLE_TOKEN_FILE")
    assert appmod._build_docs_or_none(cfg, None, None) is None


# ---- B2: Gmail/Calendar must never trigger consent just because Docs was added ----
class _Flow:
    started = 0

    @classmethod
    def from_client_secrets_file(cls, path, scopes):
        cls.scopes = list(scopes)
        return cls()

    def run_local_server(self, port=0):
        type(self).started += 1
        return _Creds(sorted(type(self).scopes), valid=True)


class _Creds:
    def __init__(self, scopes, valid=True, expired=False):
        self.scopes, self.valid, self.expired, self.refresh_token = scopes, valid, expired, "r"

    def refresh(self, request):
        self.valid, self.expired = True, False

    def to_json(self):
        return json.dumps({"scopes": self.scopes, "token": "T"})


@pytest.fixture
def auth(tmp_path, monkeypatch):
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib import flow as flow_mod
    from backoffice.tools import google_auth as ga
    tok = tmp_path / "token.json"
    monkeypatch.setenv("GOOGLE_TOKEN_FILE", str(tok))
    monkeypatch.setenv("GOOGLE_CREDENTIALS_FILE", str(tmp_path / "cred.json"))
    _Flow.started = 0
    monkeypatch.setattr(flow_mod, "InstalledAppFlow", _Flow)
    monkeypatch.setattr(Credentials, "from_authorized_user_file", staticmethod(
        lambda path, scopes: _Creds(list(scopes), valid=state["valid"], expired=not state["valid"])))
    state = {"valid": True}

    def put(scopes, valid=True):
        state["valid"] = valid
        tok.write_text(json.dumps({"scopes": scopes}), encoding="utf-8")
    return ga, put, tok


def test_b2_base_scopes_with_docs_token_or_base_token_start_no_flow(auth):
    ga, put, _ = auth
    put(ga.SCOPES)
    ga.get_credentials(ga.BASE_SCOPES)
    put(ga.BASE_SCOPES)
    ga.get_credentials(ga.BASE_SCOPES)
    assert _Flow.started == 0


def test_b2_default_scopes_with_base_only_token_starts_consent_flow(auth):
    ga, put, _ = auth
    put(ga.BASE_SCOPES)
    ga.get_credentials()
    assert _Flow.started == 1


def test_b2_refresh_under_base_scopes_keeps_docs_in_written_token(auth):
    ga, put, tok = auth
    put(ga.SCOPES, valid=False)
    ga.get_credentials(ga.BASE_SCOPES)
    assert _Flow.started == 0
    assert "https://www.googleapis.com/auth/documents" in json.loads(tok.read_text(encoding="utf-8"))["scopes"]


def test_b2_gmail_calendar_request_base_scopes_docs_requests_full(monkeypatch):
    import googleapiclient.discovery as disc
    from backoffice.tools import google_auth as ga
    from backoffice.tools.calendar import GoogleCalendarClient
    from backoffice.tools.gmail import GmailClient
    asked = []
    monkeypatch.setattr(ga, "get_credentials", lambda scopes=None: asked.append(scopes) or "creds")
    monkeypatch.setattr(disc, "build", lambda *a, **k: type("S", (), {"users": lambda s: None})())
    for make in (GmailClient, lambda: GoogleCalendarClient(load_cfg()), GoogleDocsClient):
        try:
            make()
        except Exception:
            pass  # only the scopes requested matter
    assert asked == [ga.BASE_SCOPES, ga.BASE_SCOPES, ga.BASE_SCOPES + [ga.DOCS_SCOPE]]  # Docs adds only its own scope
    assert ga.SCOPES == ga.BASE_SCOPES + [ga.DOCS_SCOPE, ga.SHEETS_SCOPE]
    assert ga.DOCS_SCOPE not in ga.BASE_SCOPES and ga.SHEETS_SCOPE not in ga.BASE_SCOPES


def test_b2_create_doc_executes_once_on_failure():
    svc = FakeDocsService()
    svc.fail = 5
    with pytest.raises(RuntimeError):
        GoogleDocsClient(svc).create_doc("T")
    assert svc.execs == 1
