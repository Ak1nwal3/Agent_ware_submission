"""exec-p3 review round 3 fixes (docs/reviews/exec-p3.md "Round 3 fix check"): R3-B1, R3-N1, R3-N2, R3-N3, R3-N5."""
from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from fakes import NOW
from test_approvals_p3_r2 import _decide, _draft_tb
from test_approvals_p3_r3 import _alerts, _partial_chat, _partial_web, _stranded, _text, _closed
from test_google_link import connect, w  # noqa: F401
from test_m2d_owner_tasks import say as owner_say

from backoffice.core import executor as X
from backoffice.core import owner_mail

BUSY = "A send is still in progress for #{i}; try again in a minute."


def _hold_lock():
    """Hold owner_mail._BATCH_LOCK from another thread until released."""
    got, release = threading.Event(), threading.Event()

    def run():
        with owner_mail._BATCH_LOCK:
            got.set()
            release.wait(10)
    t = threading.Thread(target=run)
    t.start()
    assert got.wait(5)

    def free():
        release.set()
        t.join(10)
    return free


# ============================================================ R3-B1
def test_b1_approved_stranded_draft_alerts_once_and_edited_never(tmp_path):
    tb, i = _stranded(tmp_path, "a.db")
    X.sweep_orphans(tb)
    X.sweep_orphans(tb)
    assert _alerts(tb) == [_text(i)]
    tb2, j = _stranded(tmp_path, "e.db", decision="edited")
    X.sweep_orphans(tb2)
    assert _alerts(tb2) == []


# ============================================================ R3-N1 lock
def test_n1_stop_batch_times_out_when_lock_busy_and_changes_nothing():
    tb, aid = _partial_chat()
    before = tb.store.get_approval(aid)
    free = _hold_lock()
    try:
        assert owner_mail.stop_batch(tb, aid, timeout=0.1) is None
    finally:
        free()
    after = tb.store.get_approval(aid)
    assert (after.decision, after.executed_hash) == (before.decision, before.executed_hash) and after.executed_hash == ""


def test_n1_chat_stop_while_lock_busy_replies_busy_then_stops_when_free(monkeypatch):
    tb, aid = _partial_chat()
    real = owner_mail.stop_batch
    monkeypatch.setattr(owner_mail, "stop_batch", lambda t, i, timeout=30.0: real(t, i, timeout=0.1))
    free = _hold_lock()
    try:
        out = "\n".join(owner_say(tb, f"{aid} 3"))
        assert BUSY.format(i=aid) in out and "Stopped" not in out
        assert tb.store.get_approval(aid).executed_hash == ""
    finally:
        free()
    out = "\n".join(owner_say(tb, f"{aid} 3"))
    assert "Stopped" in out
    _closed(tb, aid)
    assert len(tb.mail.sent) == 1


def test_n1_build_service_passes_http_with_inner_timeout(monkeypatch):
    import googleapiclient.discovery as disc
    from backoffice.tools import google_auth as GA
    seen = {}
    monkeypatch.setattr(disc, "build", lambda *a, **k: seen.update(args=a, kw=k) or object())

    class Creds:
        pass
    GA.build_service("gmail", "v1", Creds())
    http = seen["kw"]["http"]
    assert GA.API_TIMEOUT_SECONDS == 45
    assert http.http.timeout == GA.API_TIMEOUT_SECONDS


def test_n1_gmail_timeout_makes_send_raise_not_return_an_id():
    from backoffice.tools.gmail import GmailClient

    class Req:
        def execute(self):
            raise TimeoutError("timed out")

    class Obj:
        def __getattr__(self, name):
            return lambda *a, **k: Obj() if name != "send" else Req()

    class Svc:
        def users(self):
            return Obj()
    with pytest.raises(TimeoutError):
        GmailClient(Svc()).send("a@example.org", "s", "b")


# ============================================================ R3-N2 web: failed addresses come from outbox rows
def test_n2_web_continue_lists_first_five_untruncated_plus_more_with_matching_counts(w):
    connect(w, "connect", "a@glow.example")
    tb = w.tb
    n = 9
    emails = [f"customer.nm{i:02d}.long@example.org" for i in range(n)]
    from test_m2d_owner_tasks import seed_clients
    from backoffice.core import owner_mail as OM
    seed_clients(tb, emails)
    ap = OM._new_task(tb, "owner:1", OM._plan_of(tb, emails, tb.config.find_service("Haircut"), "New hours. Come and see us!"))
    from test_approvals_p3_r3 import _run_partial
    _run_partial(tb, ap.id)
    first = tb.mail.sent[0]["to"]
    rest = [e for e in emails if e != first]
    ok, bad = rest[0], rest[1:]  # 1 more goes out, 7 fail
    real = tb.mail.send

    def send(to, *a, **k):
        if to in bad:
            raise RuntimeError("smtp down")
        return real(to, *a, **k)
    tb.mail.send = send
    r = _decide(w, ap.id, "approve")
    assert r.status_code == 200, r.text
    msg = r.json()["message"]
    assert "Sent 1 email" in msg and "7 could not be sent" in msg, msg
    shown = msg.split("Not sent to: ", 1)[1]
    got = [e.strip() for e in shown.split(". ", 1)[0].split(" +")[0].split(",")]
    assert len(got) == 5 and all(g in bad for g in got), msg  # whole addresses, none cut
    assert "+2 more" in msg, msg
    assert [m["to"] for m in tb.mail.sent] == [first, ok]


# ============================================================ R3-N3 web error codes
def test_n3_web_open_partial_continue_fails_is_409_not_done_not_closed(w):
    connect(w, "connect", "a@glow.example")
    aid = _partial_web(w.tb)

    def down(*a, **k):
        raise RuntimeError("smtp down")
    w.tb.mail.send = down
    r = _decide(w, aid, "approve")
    assert r.status_code == 409 and r.json()["error"] == "not_done", r.text
    ap = w.tb.store.get_approval(aid)
    assert ap.executed_hash == "" and len(w.tb.mail.sent) == 1  # still open, nothing new went out


def test_n3_web_continue_with_nothing_new_still_open_is_not_done(w):
    # continue that returns ALREADY/stale text while the row is open must not claim "closed"
    connect(w, "connect", "a@glow.example")
    aid = _partial_web(w.tb)
    w.st.kv_set("google_stale_approvals", f"[{aid}]")
    r = _decide(w, aid, "approve")
    assert r.status_code == 409 and r.json()["error"] != "closed", r.text
    assert w.tb.store.get_approval(aid).executed_hash == "" and len(w.tb.mail.sent) == 1


def test_n3_web_paused_continue_is_409_paused(w):
    connect(w, "connect", "a@glow.example")
    aid = _partial_web(w.tb)
    w.tb.store.set_paused(True)
    r = _decide(w, aid, "approve")
    assert r.status_code == 409 and r.json()["error"] == "paused", r.text
    assert w.tb.store.get_approval(aid).executed_hash == ""


def test_n3_web_plan_mismatch_closes_batch_and_returns_409_closed(w):
    from test_approvals_p3 import set_price
    connect(w, "connect", "a@glow.example")
    aid = _partial_web(w.tb)
    set_price(w.tb, "Haircut", w.tb.config.find_service("Haircut").price + 500)
    r = _decide(w, aid, "approve")
    assert r.status_code == 409 and r.json()["error"] == "closed", r.text
    _closed(w.tb, aid)


# ============================================================ R3-N5 repeated "N 1" on an applied draft
def test_n5_repeat_approve_on_applied_draft_replies_already_approved_and_applies_once(tmp_path):
    tb, ap = _draft_tb(tmp_path, "n5.db")
    owner_say(tb, f"{ap.id} 1")
    assert len(tb.store.list_config_versions()) == 1
    out = "\n".join(owner_say(tb, f"{ap.id} 1"))
    assert "already approved" in out.lower(), out
    assert len(tb.store.list_config_versions()) == 1
