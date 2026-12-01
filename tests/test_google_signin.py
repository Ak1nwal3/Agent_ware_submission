"""google-signin: "Continue with Google" (local only) replaces the MONITOR_TOKEN password form.

Plan: docs/plans/google-signin.md (criteria 1-22). google_auth is faked at its three public functions for the route
tests; the thread itself (_run_signin) is run synchronously against a fake flow and a fake Gmail service. Never live.
"""
import re
import types

import pytest
from fakes import MONITOR_TOKEN, make_app_client, make_twilio_toolbox
from fastapi.testclient import TestClient

import backoffice.app as appmod
from backoffice.tools import google_auth

OWNER = "owner@example.test"
HTML = {"Accept": "text/html"}
BEARER = {"Authorization": f"Bearer {MONITOR_TOKEN}"}


class FakeSignin:
    """Stands in for google_auth.signin_*: records calls, returns whatever `snap` holds."""

    def __init__(self, mp):
        self.started, self.resets = [], 0
        self.snap = {"state": "pending", "email": "", "message": "wait"}
        mp.setattr(google_auth, "signin_in_background", self.start)
        mp.setattr(google_auth, "signin_status", lambda: dict(self.snap))
        mp.setattr(google_auth, "signin_reset", self.reset)

    def start(self, owner):
        self.started.append(owner)
        return {"state": "pending", "email": "", "message": "wait"}

    def reset(self):
        self.resets += 1
        self.snap = {"state": "idle", "email": "", "message": ""}

    def signed_in(self, email=OWNER):
        self.snap = {"state": "signed_in", "email": email, "message": "ok"}


@pytest.fixture(autouse=True)
def _no_hook_no_net(monkeypatch):
    google_auth.set_on_connected(None)
    import requests
    monkeypatch.setattr(requests, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("real requests.post")))
    appmod._nonces.clear()
    yield
    google_auth.set_on_connected(None)
    appmod._nonces.clear()


@pytest.fixture
def tb():
    return make_twilio_toolbox()[0]


def mk(tb, mp, *, client=("127.0.0.1", 50000), base="http://localhost", monitor=MONITOR_TOKEN):
    make_app_client(tb, mp, monitor=monitor)
    return TestClient(appmod.app, base_url=base, client=client, follow_redirects=False)


@pytest.fixture
def fs(monkeypatch):
    return FakeSignin(monkeypatch)


@pytest.fixture
def c(tb, monkeypatch, fs):
    return mk(tb, monkeypatch)


def cookie(r, name):
    m = re.search(name + r"=([^;]*)", r.headers.get("set-cookie", ""))
    return m.group(1) if m else None


def set_cookies(r):
    return " | ".join(v for k, v in r.headers.multi_items() if k.lower() == "set-cookie")


# ------------------------------------------------------------------------------------------ 1-4 start route
def test_start_unclaimed_passes_none_and_returns_202(c, fs):
    r = c.post("/auth/google/signin")
    assert r.status_code == 202 and r.json()["state"] == "pending"
    assert fs.started == [None]


def test_start_claimed_passes_stored_email(tb, c, fs):
    tb.store.kv_set("owner_google_email", OWNER)
    c.post("/auth/google/signin")
    assert fs.started == [OWNER]


def test_start_needs_no_session(c, fs):
    assert "bo_session" not in c.cookies
    assert c.post("/auth/google/signin").status_code == 202


@pytest.mark.parametrize("kw,hdr", [
    ({"client": ("203.0.113.9", 1)}, {}),
    ({}, {"Host": "abc.ngrok-free.app"}),
    ({}, {"Host": "localhost.evil.example"}),
    ({}, {"X-Forwarded-For": "1.2.3.4"}),
    ({}, {"X-Forwarded-Host": "evil.example"}),
    ({}, {"Forwarded": "for=1.2.3.4"}),
])
def test_non_local_start_and_status_403_nothing_started(tb, monkeypatch, fs, kw, hdr):
    cl = mk(tb, monkeypatch, **kw)
    r = cl.post("/auth/google/signin", headers=hdr)
    assert r.status_code == 403 and fs.started == [] and "set-cookie" not in r.headers
    fs.signed_in()
    r = cl.get("/auth/google/signin/status", headers={**hdr, "Cookie": "bo_signin=x"})
    assert r.status_code == 403 and "bo_session" not in set_cookies(r)
    assert fs.resets == 0


@pytest.mark.parametrize("hdr", [{"Sec-Fetch-Site": "cross-site"}, {"Origin": "https://evil.example"}])
def test_cross_site_start_403(c, fs, hdr):
    r = c.post("/auth/google/signin", headers=hdr)
    assert r.status_code == 403 and fs.started == [] and "set-cookie" not in r.headers


def test_same_origin_start_allowed(c, fs):
    assert c.post("/auth/google/signin", headers={"Origin": "http://localhost"}).status_code == 202


def test_nonce_cookie_flags_random_and_https_secure(tb, monkeypatch, fs):
    cl = mk(tb, monkeypatch)
    r1, r2 = cl.post("/auth/google/signin"), cl.post("/auth/google/signin")
    sc = r1.headers["set-cookie"].lower()
    assert "httponly" in sc and "samesite=strict" in sc and "max-age=600" in sc and "secure" not in sc
    n1, n2 = cookie(r1, "bo_signin"), cookie(r2, "bo_signin")
    assert n1 and n2 and n1 != n2 and len(n1) >= 32
    cs = mk(tb, monkeypatch, base="https://localhost")
    assert "secure" in cs.post("/auth/google/signin").headers["set-cookie"].lower()


# ------------------------------------------------------------------------------------------ 5-6, 14 claim / owner
def test_first_sign_in_claims_ownership_and_sets_session(tb, c, fs):
    c.post("/auth/google/signin")
    fs.signed_in("Owner@Example.TEST")
    r = c.get("/auth/google/signin/status")
    assert r.json()["state"] == "signed_in" and r.json()["next"] == "/monitor"
    assert tb.store.kv_get("owner_google_email") == OWNER  # lowercased
    sc = set_cookies(r).lower()
    assert "bo_session=" in sc and "httponly" in sc and "samesite=strict" in sc and "max-age=43200" in sc
    assert c.get("/audit").status_code == 200  # the cookie is a real session
    assert fs.resets == 1


def test_next_is_allow_listed(c, fs):
    c.post("/auth/google/signin")
    fs.signed_in()
    r = c.get("/auth/google/signin/status", params={"next": "/app/dashboard"})
    assert r.json()["next"] == "/app/dashboard"
    for bad in ("https://evil.example", "//evil.example", "/audit", "/signup", "javascript:1"):
        c.post("/auth/google/signin")
        fs.signed_in()
        assert c.get("/auth/google/signin/status", params={"next": bad}).json()["next"] == "/monitor", bad


def test_same_owner_signs_in_again_owner_unchanged(tb, c, fs):
    tb.store.kv_set("owner_google_email", OWNER)
    c.post("/auth/google/signin")
    fs.signed_in(OWNER)
    r = c.get("/auth/google/signin/status")
    assert r.json()["state"] == "signed_in" and "bo_session=" in set_cookies(r)
    assert tb.store.kv_get("owner_google_email") == OWNER


def test_runtime_double_check_different_email_no_session(tb, c, fs):
    tb.store.kv_set("owner_google_email", OWNER)
    c.post("/auth/google/signin")
    fs.signed_in("intruder@example.test")
    r = c.get("/auth/google/signin/status")
    assert r.json()["state"] == "wrong_account" and "bo_session" not in set_cookies(r)
    assert "intruder" not in r.text
    assert tb.store.kv_get("owner_google_email") == OWNER
    assert c.get("/audit").status_code == 401


@pytest.mark.parametrize("state", ["wrong_account", "partial", "cancelled", "error", "pending"])
def test_non_success_states_returned_no_session_no_claim(tb, c, fs, state):
    c.post("/auth/google/signin")
    fs.snap = {"state": state, "email": "", "message": "m"}
    r = c.get("/auth/google/signin/status")
    assert r.status_code == 200 and r.json()["state"] == state and "next" not in r.json()
    assert "bo_session" not in set_cookies(r) and not tb.store.kv_get("owner_google_email")
    assert c.get("/audit").status_code == 401


def test_signed_in_with_empty_email_gives_no_session(tb, c, fs):
    c.post("/auth/google/signin")
    fs.signed_in("")
    r = c.get("/auth/google/signin/status")
    assert r.json()["state"] != "signed_in" and "bo_session" not in set_cookies(r)
    assert not tb.store.kv_get("owner_google_email")


# ------------------------------------------------------------------------------------------ 9-10 nonce binding
def test_status_without_or_with_wrong_nonce_no_session(tb, monkeypatch, fs):
    cl = mk(tb, monkeypatch)
    cl.post("/auth/google/signin")
    fs.signed_in()
    for h in ({}, {"Cookie": "bo_signin=not-the-nonce"}, {"Cookie": "bo_signin="}):
        cl.cookies.clear()
        r = cl.get("/auth/google/signin/status", headers=h)
        assert r.status_code == 403 and "bo_session" not in set_cookies(r), h
    assert fs.snap["state"] == "signed_in" and fs.resets == 0  # untouched for the real browser
    assert not tb.store.kv_get("owner_google_email")


def test_expired_nonce_rejected(tb, c, fs, monkeypatch):
    r = c.post("/auth/google/signin")
    fs.signed_in()
    real = appmod.time.time()
    monkeypatch.setattr(appmod.time, "time", lambda: real + 601)
    assert c.get("/auth/google/signin/status").status_code == 403
    assert "bo_session" not in c.cookies


def test_nonce_is_single_use(tb, c, fs):
    r = c.post("/auth/google/signin")
    nonce = cookie(r, "bo_signin")
    fs.signed_in()
    ok = c.get("/auth/google/signin/status")
    assert "bo_session=" in set_cookies(ok) and fs.resets == 1
    fs.signed_in()  # google_auth holds signed_in again, the stale cookie is replayed
    r = c.get("/auth/google/signin/status", headers={"Cookie": f"bo_signin={nonce}"})
    assert r.status_code == 403 and "bo_session" not in set_cookies(r)


def test_old_nonce_does_not_work_for_a_second_browser_flow(tb, monkeypatch, fs):
    a, b = mk(tb, monkeypatch), mk(tb, monkeypatch)
    a.post("/auth/google/signin")
    fs.signed_in()
    assert b.get("/auth/google/signin/status").status_code == 403  # b never started a sign-in


# ------------------------------------------------------------------------------------------ 12 hook, 13 no leaks
def test_signed_in_state_is_visible_only_after_hook_ran_in_order(tb, monkeypatch):
    """google_auth calls the hook with kind 'signin' once, before the state flips to signed_in."""
    order = []
    google_auth.set_on_connected(lambda kind: order.append(("hook", kind)))
    _FakeGoogle(monkeypatch, tb).run(owner=None, on_set=lambda st: order.append(("state", st)))
    assert order[0] == ("hook", "signin") and order[-1] == ("state", "signed_in") and order.count(("hook", "signin")) == 1


def test_hook_kind_signin_auto_links(tb, monkeypatch):
    from backoffice.monitor import google_link
    seen = []
    monkeypatch.setattr(appmod, "_tools", tb)
    monkeypatch.setattr(google_link, "on_connected", lambda tools, kind: (seen.append(kind),
                                                                           tools.store.kv_set("google_account", "A@x.test")))
    appmod._google_hook("signin")
    assert seen == ["signin"]
    assert tb.store.kv_get("owner_google_email") in (None, "")  # sign-in itself claims in the status route


def test_no_secret_in_responses_audit_or_logs(tb, c, fs, caplog):
    key = appmod._session_key()
    fs.snap = {"state": "pending", "email": "", "message": "wait"}
    with caplog.at_level("DEBUG"):
        r1 = c.post("/auth/google/signin")
        fs.signed_in()
        r2 = c.get("/auth/google/signin/status")
    blob = r1.text + r2.text + caplog.text + " ".join(str(r.__dict__) for r in tb.store.audit_rows())
    assert key not in blob and MONITOR_TOKEN not in blob and "refresh_token" not in blob.lower()
    assert any(r.decision == "web_signin" for r in tb.store.audit_rows())


# ------------------------------------------------------------------------------------------ 14-19 sessions / authz
def test_session_key_random_hex_persisted_and_reused(tb, monkeypatch):
    mk(tb, monkeypatch)
    assert tb.store.kv_get("session_key") is None
    v = appmod._make_session()
    key = tb.store.kv_get("session_key")
    assert re.fullmatch(r"[0-9a-f]{64}", key)
    assert appmod._session_key() == key and key != MONITOR_TOKEN
    cl = mk(tb, monkeypatch)
    cl.cookies.set("bo_session", v)
    assert cl.get("/audit").status_code == 200
    assert tb.store.kv_get("session_key") == key  # a new client / restart does not rotate it


def test_cookie_minted_before_a_new_store_object_still_validates(tmp_path, monkeypatch):
    from backoffice.store.sqlite import SqliteStore
    db = tmp_path / "s.db"
    st1 = SqliteStore(str(db))
    monkeypatch.setattr(appmod, "get_store", lambda: st1)
    v = appmod._make_session()
    st2 = SqliteStore(str(db))
    monkeypatch.setattr(appmod, "get_store", lambda: st2)
    req = types.SimpleNamespace(cookies={"bo_session": v})
    assert appmod._valid_session(req)


def test_cookie_signed_with_monitor_token_rejected_everywhere(tb, monkeypatch):
    cl = mk(tb, monkeypatch)
    ts = str(int(appmod.time.time()))
    old = f"{ts}.{appmod._sig(MONITOR_TOKEN, ts)}"
    cl.cookies.set("bo_session", old)
    assert cl.get("/audit").status_code == 401
    r = cl.get("/monitor", headers=HTML)
    assert r.status_code == 303 and r.headers["location"] == "/signin"


def test_auth_login_gone_and_signup_redirects(c):
    assert c.post("/auth/login", data={"token": MONITOR_TOKEN}).status_code in (404, 405)
    r = c.get("/signup")
    assert r.status_code == 303 and r.headers["location"] == "/signin"
    assert "/signup" not in appmod.NEXT_ALLOWED


def test_bearer_only_when_monitor_token_set(tb, monkeypatch, fs):
    cl = mk(tb, monkeypatch)
    for path in ("/audit",):
        assert cl.get(path, headers=BEARER).status_code == 200
        assert cl.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert cl.post("/pause", headers=BEARER).status_code == 200
    assert cl.post("/resume", headers=BEARER).status_code == 200
    un = mk(tb, monkeypatch, monitor=None)
    assert un.get("/audit", headers=BEARER).status_code == 401
    assert un.get("/audit", headers={"Authorization": "Bearer "}).status_code == 401
    assert un.post("/pause", headers=BEARER).status_code == 401 and not tb.store.is_paused()
    un.cookies.set("bo_session", appmod._make_session())
    assert un.get("/audit").status_code == 200  # cookie sessions work without a token
    assert un.get("/monitor", headers=HTML).status_code == 303  # to the app, never a 503


def test_browser_pages_redirect_to_signin_without_session(c):
    for path in ("/monitor", "/app/dashboard", "/onboarding"):
        r = c.get(path, headers=HTML)
        assert r.status_code == 303 and r.headers["location"].startswith("/signin"), path


# ------------------------------------------------------------------------------------------ 20 account moves
@pytest.mark.parametrize("kind", ["connect", "reconnect", "change"])
def test_in_app_account_move_updates_owner(tb, monkeypatch, kind):
    from backoffice.monitor import google_link
    monkeypatch.setattr(appmod, "_tools", tb)
    tb.store.kv_set("owner_google_email", OWNER)
    monkeypatch.setattr(google_link, "on_connected",
                        lambda tools, k: tools.store.kv_set("google_account", "New.Owner@Example.test"))
    appmod._google_hook(kind)
    assert tb.store.kv_get("owner_google_email") == "new.owner@example.test"


def test_empty_account_never_overwrites_owner(tb, monkeypatch):
    from backoffice.monitor import google_link
    monkeypatch.setattr(appmod, "_tools", tb)
    tb.store.kv_set("owner_google_email", OWNER)
    monkeypatch.setattr(google_link, "on_connected", lambda tools, k: tools.store.kv_set("google_account", ""))
    appmod._google_hook("change")
    assert tb.store.kv_get("owner_google_email") == OWNER


def test_disconnect_keeps_owner_so_signin_stays_restricted(tb, monkeypatch, fs):
    tb.store.kv_set("owner_google_email", OWNER)
    tb.store.kv_set("google_account", OWNER)
    from backoffice.monitor import google_link
    monkeypatch.setattr(appmod, "_tools", tb)
    monkeypatch.setattr(google_link, "on_connected", lambda tools, k: None)
    appmod._google_hook("disconnect")
    assert tb.store.kv_get("owner_google_email") == OWNER
    cl = mk(tb, monkeypatch)
    cl.post("/auth/google/signin")
    assert fs.started[-1] == OWNER


# ------------------------------------------------------------------------------------------ google_auth thread
class _FakeGoogle:
    """Runs google_auth._run_signin synchronously with a fake consent flow and Gmail profile."""

    def __init__(self, mp, tb, *, scopes=None, email=OWNER, flow_error=None, tmp=None):
        import tempfile
        self.tmp = tmp or tempfile.mkdtemp()
        self.token = f"{self.tmp}/token.json"
        self.revoked, self.mp = [], mp
        mp.setenv("GOOGLE_CREDENTIALS_FILE", f"{self.tmp}/credentials.json")
        mp.setenv("GOOGLE_TOKEN_FILE", self.token)
        creds = types.SimpleNamespace(scopes=list(google_auth.SCOPES if scopes is None else scopes),
                                      refresh_token="NEW-REFRESH", token="NEW-ACCESS",
                                      to_json=lambda: '{"refresh_token": "NEW-REFRESH"}')
        error = flow_error

        class Flow:
            @staticmethod
            def from_client_secrets_file(path, scopes):
                return Flow()

            def run_local_server(self, **kw):
                assert kw.get("prompt") == "select_account"
                if error:
                    raise error
                return creds

        class Exec:
            def execute(self):
                return {"emailAddress": email}

        svc = types.SimpleNamespace(users=lambda: types.SimpleNamespace(getProfile=lambda userId: Exec()))
        import google_auth_oauthlib.flow as gaf
        import googleapiclient.discovery as gad
        mp.setattr(gaf, "InstalledAppFlow", Flow)
        mp.setattr(gad, "build", lambda *a, **k: svc)
        mp.setattr(google_auth, "_post_revoke", lambda tok: self.revoked.append(tok) or True)
        google_auth.signin_reset()

    def run(self, owner, on_set=None):
        if on_set:
            orig = google_auth._signin_set
            self.mp.setattr(google_auth, "_signin_set", lambda st, *a, **k: (on_set(st), orig(st, *a, **k)))
        google_auth._run_signin(owner)
        return google_auth.signin_status()


def test_thread_first_signin_writes_token_and_signs_in(tb, monkeypatch):
    g = _FakeGoogle(monkeypatch, tb, email="Owner@Example.test")
    st = g.run(None)
    assert st["state"] == "signed_in" and st["email"] == OWNER
    assert "NEW-REFRESH" in open(g.token).read() and g.revoked == []


def test_thread_same_owner_signs_in(tb, monkeypatch):
    st = _FakeGoogle(monkeypatch, tb).run(OWNER.upper())
    assert st["state"] == "signed_in" and st["email"] == OWNER


def test_thread_wrong_account_refused_token_not_written_and_revoked(tb, monkeypatch):
    g = _FakeGoogle(monkeypatch, tb, email="intruder@example.test")
    open(g.token, "w").write("OLD-TOKEN")
    st = g.run(OWNER)
    assert st["state"] == "wrong_account" and st["email"] == "" and "intruder" not in str(st)
    assert open(g.token).read() == "OLD-TOKEN"  # existing link untouched
    assert g.revoked == ["NEW-REFRESH"]


def test_thread_wrong_account_no_token_file_stays_absent(tb, monkeypatch):
    import os
    g = _FakeGoogle(monkeypatch, tb, email="intruder@example.test")
    g.run(OWNER)
    assert not os.path.exists(g.token)


def test_thread_partial_scopes_nothing_written(tb, monkeypatch):
    import os
    g = _FakeGoogle(monkeypatch, tb, scopes=list(google_auth.SCOPES)[:1])
    st = g.run(None)
    assert st["state"] == "partial" and st["email"] == "" and not os.path.exists(g.token) and g.revoked == []


def test_thread_cancelled_and_error_states(tb, monkeypatch):
    st = _FakeGoogle(monkeypatch, tb, flow_error=RuntimeError("access_denied SECRET-xyz")).run(None)
    assert st["state"] == "cancelled" and "SECRET" not in str(st)
    g = _FakeGoogle(monkeypatch, tb, email="")  # no email from Gmail
    st = g.run(None)
    assert st["state"] == "error" and st["email"] == ""
    import os
    assert not os.path.exists(g.token)


def test_thread_hook_exception_swallowed_still_signed_in(tb, monkeypatch):
    google_auth.set_on_connected(lambda kind: 1 / 0)
    assert _FakeGoogle(monkeypatch, tb).run(None)["state"] == "signed_in"


def test_in_background_prechecks_and_single_flight(tb, monkeypatch, tmp_path):
    google_auth.signin_reset()
    monkeypatch.setenv("GOOGLE_CREDENTIALS_FILE", str(tmp_path / "missing.json"))
    monkeypatch.setenv("GOOGLE_TOKEN_FILE", str(tmp_path / "t.json"))
    assert google_auth.signin_in_background(None)["state"] == "error"
    (tmp_path / "c.json").write_text("{}")
    monkeypatch.setenv("GOOGLE_CREDENTIALS_FILE", str(tmp_path / "c.json"))
    started = []

    class T:
        def __init__(self, **kw):
            started.append(kw)

        def start(self):
            pass
    monkeypatch.setattr(google_auth.threading, "Thread", T)
    assert google_auth.signin_in_background(None)["state"] == "pending"
    assert google_auth.signin_in_background(None)["state"] == "pending"
    assert len(started) == 1  # second call returns the snapshot, no second consent
    google_auth.signin_reset()
    assert google_auth.signin_status() == {"state": "idle", "email": "", "message": ""}


# ------------------------------------------------------------------ pending sign-in blocks other Google flows
_FLOWS = {
    "connect": lambda: google_auth.connect_in_background(),
    "reconnect": lambda: google_auth.reconnect_in_background(),
    "change": lambda: google_auth.change_account_in_background(),
    "disconnect": lambda: google_auth.disconnect(),
}


@pytest.mark.parametrize("flow", list(_FLOWS))
def test_pending_signin_blocks_other_google_flows_then_they_work(flow, tmp_path, monkeypatch):
    creds, tok = tmp_path / "c.json", tmp_path / "t.json"
    creds.write_text("{}")
    tok.write_text('{"refresh_token": "OLD"}')
    monkeypatch.setenv("GOOGLE_CREDENTIALS_FILE", str(creds))
    monkeypatch.setenv("GOOGLE_TOKEN_FILE", str(tok))
    revoked, started = [], []
    monkeypatch.setattr(google_auth, "_post_revoke", lambda t: revoked.append(t) or 200)
    monkeypatch.setattr(google_auth, "_go_offline", lambda: None)

    class T:
        def __init__(self, **kw):
            started.append(kw)

        def start(self):
            pass
    monkeypatch.setattr(google_auth.threading, "Thread", T)
    monkeypatch.setattr(google_auth, "is_connected", lambda: False)
    google_auth._state.update(state="idle", message="")
    before = dict(google_auth._state)

    google_auth._signin_set("pending")
    r = _FLOWS[flow]()
    assert r["state"] == "error" and r["message"] == google_auth._MSG_BUSY
    if flow == "disconnect":
        assert r["revoked"] is False
    assert google_auth._state == before and revoked == [] and started == []
    assert tok.read_text() == '{"refresh_token": "OLD"}'

    google_auth.signin_reset()  # sign-in finished
    r = _FLOWS[flow]()
    assert r.get("message") != google_auth._MSG_BUSY
    if flow == "disconnect":
        assert r["state"] == "disconnected" and revoked == ["OLD"]
    elif flow == "change":
        assert revoked == ["OLD"] and len(started) == 1
    else:
        assert len(started) == 1 and r["state"] == "running"
    google_auth._state.update(state="idle", message="")
