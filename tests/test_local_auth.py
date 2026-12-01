"""m6-local-auth: session cookie sign-in and the local "Connect Google" flow.

Plan: docs/plans/m6-local-auth.md (30 criteria). No browser, no network, no live Google.
Criterion 16 is tests/test_m2_monitor_auth.py (unchanged); criterion 30 is the full suite.
Manual-only: the real Google consent and the phone/tunnel refusal.
"""
import base64
import logging
import re
import threading
import time
from pathlib import Path

import pytest
from fakes import MONITOR_TOKEN, WEBHOOK_PATH, make_app_client, make_twilio_toolbox
from fastapi.testclient import TestClient

import backoffice.app as appmod
from backoffice.tools import google_auth

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "src" / "backoffice" / "monitor" / "web"
LOCAL = ("127.0.0.1", 50000)
HTML = {"Accept": "text/html"}
JSON = {"Accept": "application/json"}
BEARER = {"Authorization": f"Bearer {MONITOR_TOKEN}"}
SENTINEL = "SENTINEL-sk-not-a-real-secret-123"


@pytest.fixture(autouse=True)
def _google_link_guards(monkeypatch):
    """No hook leaks between tests, and nothing here may reach the real revoke endpoint."""
    google_auth.set_on_connected(None)

    def _boom(*a, **k):
        raise AssertionError("real requests.post called from a test")
    import requests
    monkeypatch.setattr(requests, "post", _boom)
    yield
    google_auth.set_on_connected(None)


def mk(tb, monkeypatch, *, client=LOCAL, base="http://localhost", **kw):
    make_app_client(tb, monkeypatch, **kw)  # sets env + toolbox overrides
    return TestClient(appmod.app, base_url=base, client=client, follow_redirects=False)


@pytest.fixture
def tb():
    return make_twilio_toolbox()[0]


@pytest.fixture
def c(tb, monkeypatch):
    return mk(tb, monkeypatch)


@pytest.fixture
def calls(monkeypatch):
    log = []

    def fake():
        log.append(1)
        return {"state": "running", "message": "Waiting"}

    monkeypatch.setattr(google_auth, "connect_in_background", fake)
    monkeypatch.setattr(google_auth, "connect_status", lambda: {"state": "idle", "message": ""})
    return log


def login(c, token=MONITOR_TOKEN, **extra):
    return c.post("/auth/login", data={"token": token, **extra})


def cookie_of(r):
    m = re.search(r"bo_session=([^;]+)", r.headers.get("set-cookie", ""))
    return m.group(1) if m else None


def signed(c):
    """Return a bo_session cookie value for a signed-in session."""
    return cookie_of(login(c))


def hdr_cookie(value):
    return {"Cookie": f"bo_session={value}"}


def forge(ts, token=MONITOR_TOKEN):
    return f"{ts}.{appmod._sig(token, str(ts))}"


# 1, 2
def test_login_ok_redirects_and_sets_cookie(c):
    r = login(c)
    assert r.status_code == 303 and r.headers["location"] == "/monitor"
    assert cookie_of(r)


def test_cookie_flags(c):
    sc = login(c).headers["set-cookie"].lower()
    assert "httponly" in sc and "samesite=strict" in sc and "path=/" in sc and "max-age=43200" in sc
    assert "secure" not in sc


# 3
@pytest.mark.parametrize("verb,path", [("get", "/monitor"), ("get", "/audit"), ("post", "/pause"), ("post", "/resume")])
def test_valid_cookie_passes_guarded_routes(c, verb, path):
    v = signed(c)
    assert getattr(c, verb)(path, headers=hdr_cookie(v)).status_code == 200


# 4
def test_wrong_token_redirects_no_cookie_no_echo(c):
    bad = "wrong-value-ZZZ-987"
    r = login(c, bad)
    assert r.status_code == 303 and r.headers["location"] == "/signin?error=1#error"
    assert "set-cookie" not in r.headers
    assert bad not in r.text and bad not in str(r.headers)


# 5
@pytest.mark.parametrize("val", [None, ""])
def test_monitor_token_unset_503(tb, monkeypatch, calls, val):
    c = mk(tb, monkeypatch, monitor=val)
    h = {**BEARER, "Cookie": f"bo_session={forge(int(time.time()))}"}
    assert c.post("/auth/login", data={"token": "x"}, headers=h).status_code == 503
    assert c.post("/auth/google/connect", headers=h).status_code == 503
    assert c.get("/auth/google/status", headers=h).status_code == 503
    assert calls == []
    assert c.get("/monitor", headers=HTML).status_code == 503  # never a redirect


# 6
def _bad_cookies():
    now = int(time.time())
    good = forge(now)
    ts, sig = good.split(".")
    return {
        "changed-sig": f"{ts}." + ("0" if sig[0] != "0" else "1") + sig[1:],
        "changed-ts": f"{now - 1}.{sig}",
        "missing-part": ts,
        "extra-part": good + ".x",
        "non-digit-ts": f"abc.{sig}",
        "empty": "",
        "old-12h+": forge(now - 43200 - 120),
        "future": forge(now + 3600),
    }


@pytest.mark.parametrize("name", sorted(_bad_cookies()))
def test_bad_cookie_rejected(c, name):
    v = _bad_cookies()[name]
    r = c.get("/audit", headers=hdr_cookie(v))
    assert r.status_code == 401


def test_cookie_age_boundaries_with_patched_clock(c, monkeypatch):
    now = int(time.time())
    v = forge(now)
    monkeypatch.setattr(appmod.time, "time", lambda: now + 43200 - 1)
    assert c.get("/audit", headers=hdr_cookie(v)).status_code == 200
    monkeypatch.setattr(appmod.time, "time", lambda: now + 43200 + 5)
    assert c.get("/audit", headers=hdr_cookie(v)).status_code == 401


# 7
def test_cookie_from_old_token_rejected(c, monkeypatch):
    v = signed(c)
    assert c.get("/audit", headers=hdr_cookie(v)).status_code == 200
    monkeypatch.setenv("MONITOR_TOKEN", "a-brand-new-token-value")
    assert c.get("/audit", headers=hdr_cookie(v)).status_code == 401


# 8
def test_bearer_and_basic_work_without_cookie(c):
    basic = {"Authorization": "Basic " + base64.b64encode(f"u:{MONITOR_TOKEN}".encode()).decode()}
    assert c.get("/audit", headers=BEARER).status_code == 200
    assert c.get("/audit", headers=basic).status_code == 200


def test_wrong_header_with_valid_cookie_either_passes(c):
    v = signed(c)
    h = {"Authorization": "Bearer nope", **hdr_cookie(v)}
    assert c.get("/audit", headers=h).status_code == 200


# 9
XSITE = [{"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"}]


@pytest.mark.parametrize("h", XSITE)
@pytest.mark.parametrize("path", ["/auth/login", "/auth/logout", "/auth/google/connect"])
def test_cross_site_post_403(c, calls, path, h):
    v = signed(c)
    c.cookies.clear()
    r = c.post(path, data={"token": MONITOR_TOKEN}, headers={**h, **hdr_cookie(v)})
    assert r.status_code == 403
    assert "set-cookie" not in r.headers
    assert calls == []


def test_same_origin_post_allowed(c):
    r = c.post("/auth/login", data={"token": MONITOR_TOKEN}, headers={"Origin": "http://localhost"})
    assert r.status_code == 303 and cookie_of(r)


# 10, 11
def test_monitor_html_no_cookie_redirects(c):
    r = c.get("/monitor", headers=HTML)
    assert r.status_code == 303 and r.headers["location"] == "/signin"


@pytest.mark.parametrize("acc", ["application/json", "*/*"])
def test_monitor_non_html_401(c, acc):
    r = c.get("/monitor", headers={"Accept": acc})
    assert r.status_code == 401 and "www-authenticate" in r.headers


def test_audit_html_no_cookie_401_no_redirect(c):
    assert c.get("/audit", headers=HTML).status_code == 401


def test_wrong_authorization_with_html_is_401_not_redirect(c):
    r = c.get("/monitor", headers={**HTML, "Authorization": "Bearer nope"})
    assert r.status_code == 401


@pytest.mark.parametrize("path", ["/pause", "/resume"])
def test_pause_resume_never_redirect(c, path):
    assert c.post(path, headers=HTML).status_code == 401


# 12
def test_next_signup_allowed(c):
    assert login(c, next="/signup").headers["location"] == "/signup"


def test_next_onboarding_allowed(c):
    assert login(c, next="/onboarding").headers["location"] == "/onboarding"


@pytest.mark.parametrize("nxt", ["https://evil.example", "//evil.example", "/audit", "", "/monitor/../x", "javascript:1",
                                 "/onboarding/profile", "/onboarding/"])
def test_next_other_goes_to_monitor(c, nxt):
    assert login(c, next=nxt).headers["location"] == "/monitor"


# 13
def test_logout_clears_cookie_and_monitor_redirects(c):
    v = signed(c)
    r = c.post("/auth/logout", headers=hdr_cookie(v))
    assert r.status_code == 303 and r.headers["location"] == "/signin"
    sc = r.headers["set-cookie"].lower()
    assert "bo_session=" in sc and "max-age=0" in sc
    c.cookies.clear()
    assert c.get("/monitor", headers=HTML).status_code == 303


def test_logout_keeps_header_auth_working(c):
    c.post("/auth/logout")
    assert c.get("/audit", headers=BEARER).status_code == 200


# 14
def test_monitor_has_logout_form_and_still_escapes(tb, c):
    from fakes import pending_booking_approval
    from backoffice.contracts.db import Approval
    pending_booking_approval(tb, subject="<script>alert(1)</script>")
    tb.store.add_approval(Approval(action_proposed="<script>alert(2)</script>", reason="r", created_at=tb.clock.now()))
    body = c.get("/monitor", headers=hdr_cookie(signed(c))).text
    assert re.search(r"<form[^>]*action=/auth/logout", body)
    assert "<script>alert(2)" not in body and "&lt;script&gt;" in body


# 15
def test_pages_public_no_cookie(tb, monkeypatch):
    for mon in (MONITOR_TOKEN, None):
        cl = mk(tb, monkeypatch, monitor=mon)
        r = cl.get("/signin")
        assert r.status_code == 200 and "set-cookie" not in r.headers


# 17-21
def test_connect_local_signed_in_202(c, calls):
    r = c.post("/auth/google/connect", headers={**JSON, **hdr_cookie(signed(c))})
    assert r.status_code == 202 and r.json()["state"] == "running"
    assert calls == [1]


def test_connect_html_redirects_to_signup(c, calls):
    r = c.post("/auth/google/connect", headers={**HTML, **hdr_cookie(signed(c))})
    assert r.status_code == 303 and r.headers["location"] == "/signup#status"
    assert calls == [1]


def test_connect_unsigned(c, calls):
    assert c.post("/auth/google/connect", headers=JSON).status_code == 401
    r = c.post("/auth/google/connect", headers=HTML)
    assert r.status_code == 303 and r.headers["location"] == "/signin?next=/signup"
    assert calls == []


def test_connect_non_loopback_client_403(tb, monkeypatch, calls):
    cl = mk(tb, monkeypatch, client=("203.0.113.9", 1))
    v = signed(cl)
    assert cl.post("/auth/google/connect", headers=hdr_cookie(v)).status_code == 403
    assert cl.get("/auth/google/status", headers=hdr_cookie(v)).status_code == 403
    assert calls == []


@pytest.mark.parametrize("extra", [
    {"Host": "abc.ngrok-free.app"}, {"X-Forwarded-For": "1.2.3.4"}, {"X-Forwarded-Host": "evil.example"},
    {"Forwarded": "for=1.2.3.4"}, {"Host": "localhost.evil.example"}])
def test_connect_guard_rejects_tunnel_headers(c, calls, extra):
    v = signed(c)
    h = {**hdr_cookie(v), **extra}
    assert c.post("/auth/google/connect", headers=h).status_code == 403
    assert c.get("/auth/google/status", headers=h).status_code == 403
    assert calls == []


@pytest.mark.parametrize("host", ["127.0.0.1:8000", "localhost:8000", "localhost", "[::1]:8000"])
def test_connect_guard_accepts_loopback_hosts(c, calls, host):
    v = signed(c)
    r = c.post("/auth/google/connect", headers={**hdr_cookie(v), "Host": host})
    assert r.status_code == 202


def test_ipv6_loopback_client(tb, monkeypatch, calls):
    cl = mk(tb, monkeypatch, client=("::1", 5))
    assert cl.post("/auth/google/connect", headers=hdr_cookie(signed(cl))).status_code == 202


def test_status_guard(tb, monkeypatch, calls):
    cl = mk(tb, monkeypatch)
    assert cl.get("/auth/google/status").status_code == 401
    r = cl.get("/auth/google/status", headers=hdr_cookie(signed(cl)))
    assert r.status_code == 200 and r.json()["state"] == "idle"


def test_status_html_unsigned_redirects_to_signin_next(c):
    r = c.get("/auth/google/status", headers=HTML)
    assert r.status_code == 303 and r.headers["location"] == "/signin?next=/signup"


# 22 status states through the HTTP layer with the real helpers
@pytest.fixture
def g(monkeypatch, tmp_path):
    google_auth._state.update({"state": "idle", "message": ""})
    tok, cred = tmp_path / "token.json", tmp_path / f"cred-{SENTINEL}.json"
    monkeypatch.setenv("GOOGLE_TOKEN_FILE", str(tok))
    monkeypatch.setenv("GOOGLE_CREDENTIALS_FILE", str(cred))
    yield tok, cred
    google_auth._state.update({"state": "idle", "message": ""})


def write_token(path, scopes):
    import json
    path.write_text(json.dumps({"scopes": list(scopes), "refresh_token": SENTINEL, "client_secret": SENTINEL}))


def _clean(body):
    assert SENTINEL not in body and "token.json" not in body and "/tmp" not in body and "cred-" not in body


def test_status_states_over_http(tb, monkeypatch, g):
    tok, cred = g
    cl = mk(tb, monkeypatch)
    h = hdr_cookie(signed(cl))
    st = lambda: cl.get("/auth/google/status", headers=h)  # noqa: E731
    assert st().json() == {"state": "idle", "message": ""}
    # error: credentials file missing
    r = cl.post("/auth/google/connect", headers={**JSON, **h})
    assert r.status_code == 202 and r.json()["state"] == "error" and "credentials file not found" in r.json()["message"]
    _clean(r.text)
    # connected
    write_token(tok, google_auth.SCOPES)
    j = st().json()
    assert j["state"] == "connected"
    _clean(st().text)


def test_status_error_after_consent_exception(tb, monkeypatch, g):
    tok, cred = g
    cred.write_text("{}")
    started = threading.Event()
    release = threading.Event()

    def boom(scopes=None, timeout_seconds=None):
        started.set()
        release.wait(5)
        raise RuntimeError(f"secret {SENTINEL} at {cred}")

    monkeypatch.setattr(google_auth, "get_credentials", boom)
    cl = mk(tb, monkeypatch)
    h = hdr_cookie(signed(cl))
    r = cl.post("/auth/google/connect", headers={**JSON, **h})
    assert r.json()["state"] == "running"
    assert started.wait(5)
    assert cl.get("/auth/google/status", headers=h).json()["state"] == "running"
    release.set()
    for _ in range(100):
        j = cl.get("/auth/google/status", headers=h).json()
        if j["state"] != "running":
            break
        time.sleep(0.02)
    assert j == {"state": "error", "message": google_auth._MSG_FAILED}
    _clean(str(j))


# 23 helper units
class FakeThread:
    started = []

    def __init__(self, target=None, **kw):
        self.target, self.kw = target, kw

    def start(self):
        FakeThread.started.append(self)


def test_two_quick_calls_start_one_thread(monkeypatch, g):
    tok, cred = g
    cred.write_text("{}")
    FakeThread.started = []
    monkeypatch.setattr(google_auth.threading, "Thread", FakeThread)
    a = google_auth.connect_in_background()
    b = google_auth.connect_in_background()
    assert a["state"] == b["state"] == "running" and len(FakeThread.started) == 1
    assert FakeThread.started[0].kw.get("daemon") is True


def test_parallel_requests_start_one_thread(monkeypatch, g):
    tok, cred = g
    cred.write_text("{}")
    FakeThread.started = []
    RealThread = threading.Thread
    monkeypatch.setattr(google_auth.threading, "Thread", FakeThread)
    ts = [RealThread(target=google_auth.connect_in_background) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(FakeThread.started) == 1


def test_is_connected_superset_only(monkeypatch, g):
    tok, _ = g
    assert not google_auth.is_connected()  # file missing
    write_token(tok, google_auth.SCOPES[:-1])
    assert not google_auth.is_connected()
    write_token(tok, google_auth.SCOPES + ["extra"])
    assert google_auth.is_connected()
    monkeypatch.delenv("GOOGLE_TOKEN_FILE")
    assert not google_auth.is_connected()
    tok.write_text("not json")
    monkeypatch.setenv("GOOGLE_TOKEN_FILE", str(tok))
    assert not google_auth.is_connected()


def _wait_not_running():
    for _ in range(200):
        if google_auth.connect_status()["state"] != "running":
            return
        time.sleep(0.01)
    raise AssertionError("still running")


def test_cancelled_consent_error_then_retry(monkeypatch, g, caplog):
    tok, cred = g
    cred.write_text("{}")
    seen = []

    def fail(scopes=None, timeout_seconds=None):
        seen.append(timeout_seconds)
        raise KeyboardInterrupt(f"{SENTINEL} {cred}")

    monkeypatch.setattr(google_auth, "get_credentials", fail)
    with caplog.at_level(logging.DEBUG):
        google_auth.connect_in_background()
        _wait_not_running()
    s = google_auth.connect_status()
    assert s == {"state": "error", "message": google_auth._MSG_FAILED}
    assert SENTINEL not in caplog.text and str(cred) not in caplog.text
    assert seen == [300]
    assert google_auth.connect_in_background()["state"] == "running"  # a new run may start
    _wait_not_running()
    assert seen == [300, 300]


def test_partial_scopes_after_run_is_error(monkeypatch, g):
    tok, cred = g
    cred.write_text("{}")
    monkeypatch.setattr(google_auth, "get_credentials",
                        lambda scopes=None, timeout_seconds=None: write_token(tok, google_auth.SCOPES[:2]))
    google_auth.connect_in_background()
    _wait_not_running()
    assert google_auth.connect_status() == {"state": "error", "message": google_auth._MSG_PARTIAL}


def test_success_run_connected(monkeypatch, g):
    tok, cred = g
    cred.write_text("{}")
    monkeypatch.setattr(google_auth, "get_credentials",
                        lambda scopes=None, timeout_seconds=None: write_token(tok, google_auth.SCOPES))
    google_auth.connect_in_background()
    _wait_not_running()
    assert google_auth.connect_status()["state"] == "connected"


def test_connected_starts_no_thread(monkeypatch, g):
    tok, cred = g
    write_token(tok, google_auth.SCOPES)
    FakeThread.started = []
    monkeypatch.setattr(google_auth.threading, "Thread", FakeThread)
    assert google_auth.connect_in_background()["state"] == "connected"
    assert FakeThread.started == []


@pytest.mark.parametrize("mode", ["missing-file", "unset-creds-var", "unset-token-var"])
def test_missing_config_starts_no_thread(monkeypatch, g, mode):
    tok, cred = g
    if mode == "unset-creds-var":
        monkeypatch.delenv("GOOGLE_CREDENTIALS_FILE")
    elif mode == "unset-token-var":
        cred.write_text("{}")
        monkeypatch.delenv("GOOGLE_TOKEN_FILE")
    FakeThread.started = []
    monkeypatch.setattr(google_auth.threading, "Thread", FakeThread)
    s = google_auth.connect_in_background()
    assert s["state"] == "error" and FakeThread.started == []
    assert str(cred) not in s["message"] and str(tok) not in s["message"]
    if mode != "unset-token-var":
        assert s["message"] == google_auth._MSG_NO_CREDS


def test_get_credentials_passes_timeout_to_flow(monkeypatch, g):
    tok, cred = g
    cred.write_text("{}")
    got = {}

    class Creds:
        def to_json(self):
            return "{}"

    class Flow:
        def run_local_server(self, **kw):
            got.update(kw)
            return Creds()

    import google_auth_oauthlib.flow as fl
    monkeypatch.setattr(fl.InstalledAppFlow, "from_client_secrets_file", classmethod(lambda cls, *a, **k: Flow()))
    google_auth.get_credentials(timeout_seconds=300)
    assert got == {"port": 0, "timeout_seconds": 300}
    got.clear()
    google_auth.get_credentials()
    assert got == {"port": 0}  # default behaviour unchanged


# 24 no secret in any response or log
def test_no_secret_in_responses_or_logs(c, calls, caplog, capsys):
    sent = "sent-form-value-QQQ-4242"
    with caplog.at_level(logging.DEBUG):
        rs = [login(c, sent), login(c, next="/signup")]
        v = cookie_of(rs[1])
        h = hdr_cookie(v)
        rs += [c.post("/auth/logout", headers=h), c.post("/auth/google/connect", headers=h),
               c.get("/auth/google/status", headers=h), c.get("/signin"), c.get("/signup"), c.get("/monitor", headers=h)]
        bad = login(c, sent)
    out = capsys.readouterr()
    for r in [*rs, bad]:
        txt = r.text + str(r.headers.items()).replace(r.headers.get("set-cookie", "\0"), "")
        assert sent not in txt and MONITOR_TOKEN not in txt
    assert sent not in caplog.text + out.out + out.err
    assert MONITOR_TOKEN not in caplog.text + out.out + out.err
    assert v not in caplog.text + out.out + out.err


# 25, 26
@pytest.mark.parametrize("name", ["signin.html", "signup.html"])
def test_auth_pages_structure(name):
    t = (WEB / name).read_text(encoding="utf-8")
    assert len(re.findall(r"<h1[ >]", t)) == 1 and len(re.findall(r"<main[ >]", t)) == 1
    assert '<html lang="' in t and 'name="viewport"' in t and "<title>" in t
    assert not re.search(r'(src|href|action)="\s*(https?:)?//', t, re.I)
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", t)  # no inline script body
    assert not re.search(r"\son[a-z]+\s*=", t)
    for src in re.findall(r'<script[^>]*src="([^"]+)"', t):
        assert src == "/assets/auth.js" and name == "signup.html"
    for inp in re.findall(r"<input[^>]*>", t):
        if 'type="hidden"' in inp:
            continue
        i = re.search(r'id="([^"]+)"', inp).group(1)
        assert f'for="{i}"' in t


def test_signup_has_status_area_and_loads_auth_js():
    t = (WEB / "signup.html").read_text(encoding="utf-8")
    assert 'id="status"' in t and 'aria-live="polite"' in t and "/assets/auth.js" in t
    assert 'id="connect-form"' in t


def test_other_pages_load_no_script():
    for n in ("signin.html", "index.html"):
        assert "<script" not in (WEB / n).read_text(encoding="utf-8")


def test_auth_js_clean():
    t = (WEB / "auth.js").read_text(encoding="utf-8")
    for bad in ("innerHTML", "eval", "document.write", "localStorage", "sessionStorage", "http"):
        assert bad not in t, bad


@pytest.mark.parametrize("name", ["signin.html", "signup.html", "auth.js"])
def test_no_secret_names_in_assets(name):
    t = (WEB / name).read_text(encoding="utf-8")
    for bad in ("MONITOR_TOKEN", "TWILIO_AUTH_TOKEN", "OPENAI_API_KEY", "sk-"):
        assert bad not in t


def test_auth_js_served(c):
    r = c.get("/assets/auth.js")
    assert r.status_code == 200 and "set-cookie" not in r.headers


# 27
def test_webhooks_unchanged_with_valid_cookie(c, monkeypatch):
    h = hdr_cookie(signed(c))
    r = c.post(WEBHOOK_PATH, data={"From": "whatsapp:+1", "Body": "hi"}, headers=h)
    assert r.status_code in (403, 503)
    r = c.post("/webhooks/telegram", json={"message": {"text": "hi", "from": {"id": 1}}}, headers=h)
    assert r.status_code in (403, 503)


# 28
@pytest.mark.parametrize("verb,path", [("get", "/auth/login"), ("get", "/auth/logout"),
                                       ("get", "/auth/google/connect"), ("post", "/auth/google/status")])
def test_wrong_method_405(c, verb, path):
    assert getattr(c, verb)(path).status_code == 405


# 29
def test_auth_routes_match_plan():
    got = {(m, r.path) for r in appmod.app.routes if r.path.startswith("/auth/") for m in getattr(r, "methods", ())
           if m not in ("HEAD", "OPTIONS")}
    assert got == {("POST", "/auth/login"), ("POST", "/auth/logout"),
                   ("POST", "/auth/google/connect"), ("GET", "/auth/google/status")}
    paths = [r.path for r in appmod.app.routes]
    assert paths.index("/auth/login") < max(i for i, p in enumerate(paths) if p == "/assets" or p.startswith("/assets"))


# pause flag does not affect sign-in (edge 13)
def test_pause_does_not_block_login_logout(tb, c):
    tb.store.set_paused(True)
    assert login(c).status_code == 303
    assert c.post("/auth/logout").status_code == 303


# ---- round 1 (review N1, N6, N8) ----
@pytest.mark.parametrize("nxt", ["//evil.com", "https://evil.com", "/audit", "", "/monitor"])
def test_wrong_token_drops_non_whitelisted_next(c, nxt):
    r = login(c, token="wrong", next=nxt)
    assert r.status_code == 303 and cookie_of(r) is None
    loc = r.headers["location"]
    assert loc == "/signin?error=1#error"
    assert "evil" not in loc and "audit" not in loc


def test_wrong_token_keeps_next_signup(c):
    r = login(c, token="wrong", next="/signup")
    assert r.status_code == 303 and cookie_of(r) is None
    assert r.headers["location"] == "/signin?next=/signup&error=1#error"


def test_wrong_token_keeps_next_onboarding(c):
    r = login(c, token="wrong", next="/onboarding")
    assert r.status_code == 303 and cookie_of(r) is None
    assert r.headers["location"] == "/signin?next=/onboarding&error=1#error"


def test_signin_fills_hidden_next_for_onboarding(c):
    assert 'name="next" value="/onboarding"' in c.get("/signin?next=/onboarding").text


def test_signin_fills_hidden_next_for_signup(c):
    html = c.get("/signin?next=/signup").text
    assert 'name="next" value="/signup"' in html


@pytest.mark.parametrize("nxt", ["//evil.com", "https://evil.com", "/audit", '"><script>x</script>'])
def test_signin_does_not_reflect_other_next(c, nxt):
    html = c.get("/signin", params={"next": nxt}).text
    assert 'name="next" value=""' in html
    assert "evil.com" not in html and "<script>x" not in html and "/audit" not in html


def test_signup_sentence_updated_no_required_claim():
    html = (WEB / "signup.html").read_text(encoding="utf-8")
    assert "Allow all four: Gmail, Calendar, Sheets and Docs." in html
    assert "required" not in html.lower()


def test_logout_expires_cookie_and_jar_applies_it(c):
    assert login(c).status_code == 303
    assert c.cookies.get("bo_session")
    m = c.get("/monitor", headers=HTML)  # m6-app-live: a signed-in browser lands on the app dashboard
    assert m.status_code == 303 and m.headers["location"] == "/app/dashboard"
    assert c.get("/app/dashboard", headers=HTML).status_code == 200
    r = c.post("/auth/logout")
    assert r.status_code == 303 and r.headers["location"] == "/signin"
    sc = r.headers["set-cookie"].lower()
    assert "bo_session=" in sc and "max-age=0" in sc
    assert not c.cookies.get("bo_session")  # the client applied the expiry, no hand-clearing
    r2 = c.get("/monitor", headers=HTML)
    assert r2.status_code == 303 and r2.headers["location"].startswith("/signin")
    r3 = c.get("/app/dashboard", headers=HTML)  # the cookie is gone: the app page needs a new sign-in
    assert r3.status_code == 303 and r3.headers["location"] == "/signin?next=/app/dashboard"


def test_n8_signed_out_status_html_redirects_to_signin_next_signup(c):
    """N8: documents current behaviour. A signed-out HTML GET of the status route
    redirects (303) to the sign-in page, which returns to /signup; non-HTML gets 401."""
    r = c.get("/auth/google/status", headers=HTML)
    assert r.status_code == 303 and r.headers["location"] == "/signin?next=/signup"
    assert c.get("/auth/google/status", headers=JSON).status_code == 401


# /signup fix: signed-in page, no browser Basic prompt from the local-session routes.
def test_signup_unsigned_html_redirects_to_signin(c):
    r = c.get("/signup", headers=HTML)
    assert r.status_code == 303 and r.headers["location"] == "/signin?next=/signup"


@pytest.mark.parametrize("h", [{}, JSON])
def test_signup_unsigned_non_html_plain_401(c, h):
    r = c.get("/signup", headers=h)
    assert r.status_code == 401 and "www-authenticate" not in r.headers


def test_signup_unsigned_with_bad_authorization_plain_401(c):
    r = c.get("/signup", headers={**HTML, "Authorization": "Bearer wrong"})
    assert r.status_code == 401 and "www-authenticate" not in r.headers


def test_signup_503_when_token_unset(tb, monkeypatch):
    assert mk(tb, monkeypatch, monitor=None).get("/signup", headers=HTML).status_code == 503


def test_signup_signed_in_200(c):
    r = c.get("/signup", headers=hdr_cookie(signed(c)))
    assert r.status_code == 200 and r.text == (WEB / "signup.html").read_text(encoding="utf-8")


def test_signup_bearer_and_basic_pass(c):
    assert c.get("/signup", headers=BEARER).status_code == 200
    basic = base64.b64encode(f"x:{MONITOR_TOKEN}".encode()).decode()
    assert c.get("/signup", headers={"Authorization": f"Basic {basic}"}).status_code == 200


@pytest.mark.parametrize("verb,path", [("get", "/auth/google/status"), ("post", "/auth/google/connect")])
@pytest.mark.parametrize("h", [{}, JSON, HTML])
def test_google_routes_unsigned_plain_401_no_challenge(c, calls, verb, path, h):
    r = getattr(c, verb)(path, headers=h)
    if h is HTML:
        assert r.status_code == 303 and r.headers["location"] == "/signin?next=/signup"
        assert calls == []
        return
    assert r.status_code == 401 and "www-authenticate" not in r.headers
    assert calls == []


def test_google_routes_signed_in_unchanged(c, calls):
    ck = hdr_cookie(signed(c))
    assert c.get("/auth/google/status", headers={**JSON, **ck}).status_code == 200
    assert c.post("/auth/google/connect", headers={**JSON, **ck}).status_code == 202
    assert calls == [1]


def test_signin_next_signup_lands_on_signup(c):
    r = c.get("/signup", headers=HTML)
    nxt = r.headers["location"]
    assert nxt == "/signin?next=/signup" and 'name="next" value="/signup"' in c.get(nxt).text
    r = login(c, next="/signup")
    assert r.status_code == 303 and r.headers["location"] == "/signup"
    assert c.get("/signup", headers=HTML).status_code == 200  # cookie jar now signed in
