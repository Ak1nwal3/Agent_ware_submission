"""exec-p3 acceptance tests (docs/plans/exec-p3.md section 7). One test per criterion, numbered t01..t23 (24 = owner live check).

Markers: STORE = needs runtime-builder's SqliteStore methods (xfail only while they are missing, so it turns real by itself).
All core tests are real since exec-p3 core landed (no xfail markers left).

PORT LIST (existing tests that use check= / autonomy_decided= / _PASSED; port after core-builder lands, 8 lines in 2 files):
  tests/test_executor_p1.py:32    kw.setdefault("autonomy_decided", True)                  (helper)
  tests/test_executor_p1.py:168   test_kind_not_in_acts_alone_is_queued_unless_autonomy_decided
  tests/test_outbox_p2.py:86      kw.setdefault("autonomy_decided", True)                  (run() helper, used by most P2 tests)
  tests/test_outbox_p2.py:654     X.execute(..., check=bad)
  tests/test_outbox_p2.py:657     X.execute(..., check=bad)
  tests/test_outbox_p2.py:751     X.execute(a, tb2, autonomy_decided=True)
  (no test uses _PASSED by name. COUNT: 6 lines, 2 files; run() and the P1 helper feed many more tests indirectly.)
"""
from __future__ import annotations

import json
import re
import threading
from datetime import timedelta
from pathlib import Path

import pytest
from fakes import NOW, FakeOutboxStore, make_toolbox, seed_client
from pydantic import ValidationError

from backoffice.contracts.actions import (ApprovedAction, BookArgs, CancelArgs, OwnerTaskPlan, RescheduleArgs, bind,
                                          canonical_json)
from backoffice.contracts.db import Approval, OutboxEntry, OutboxStep
from backoffice.contracts.tools import OwnerInbound
from backoffice.store.sqlite import SqliteStore

SRC = Path(__file__).resolve().parents[1] / "src" / "backoffice"
ADA = "ada@example.org"
HAS_STORE = all(hasattr(SqliteStore, n) for n in ("decide_approval_if_pending", "reopen_approval", "outbox_for_input"))
STORE = pytest.mark.xfail(not HAS_STORE, reason="P3 runtime store pending", strict=False)


# ---- helpers
def bound_book(tb, price_name="Haircut", hours=24, body=None, thread="t-m1"):
    """An ApprovedAction(BookArgs) approval stored the way P3 core stores it (contracts only)."""
    cid = seed_client(tb.store, ADA)
    s = NOW + timedelta(hours=hours)
    price = tb.config.find_service(price_name).price
    args = BookArgs(service=price_name, start=s, end=s + timedelta(minutes=45), client_name="Ada", subject="Booked",
                    body=body or f"Hello Ada, you are booked.\nHaircut NGN {price:,.0f}\n{tb.config.ai_disclosure}",
                    line_items=[(price_name, price)], to=ADA, thread_id=thread, client_id=cid)
    return add_bound(tb, ApprovedAction(proposed="confirm_booking", type="booking", args=args, reply_to=ADA,
                                        thread_id=thread, message_id="m1", subject="Booking", client_name="Ada",
                                        service=price_name))


def add_bound(tb, aa: ApprovedAction, **kw) -> int:
    j, h = bind(aa)
    return tb.store.add_approval(Approval(action_proposed="booking from ada", reason="test", input_id="m1",
                                          created_at=tb.clock.now(), action_json=j, action_hash=h, **kw))


def say(tb, text):
    from fakes import owner_cmd as handle_owner_message
    handle_owner_message(OwnerInbound(from_number=tb.config.trust.owner_whatsapp, body=text, received_at=NOW), tb)
    return tb.owner_fake.alerts[-1]


def set_price(tb, name, price):
    for s in tb.config.services:
        if s.name == name:
            object.__setattr__(s, "price", price) if getattr(s, "model_config", {}).get("frozen") else setattr(s, "price", price)


def entry(key="k", input_id="m1", **kw):
    kw = {"created_at": NOW, "updated_at": NOW, **kw}
    return OutboxEntry(key=key, kind="send_reply", origin="email", input_id=input_id, **kw)


# ============================ contracts + store (real) ============================
def test_t01_contracts_defaults_and_bind_stable():
    a = Approval(action_proposed="x", reason="r", created_at=NOW)
    assert (a.action_json, a.action_hash, a.executed_hash, a.config_version, a.supersedes) == ("", "", "", None, None)
    old = json.loads(a.model_dump_json())
    for k in ("action_json", "action_hash", "executed_hash", "config_version", "supersedes"):
        old.pop(k)
    assert Approval.model_validate(old).action_hash == ""  # a pre-P3 row loads
    assert Approval(action_proposed="x", reason="r", created_at=NOW, decision="superseded").decision == "superseded"
    assert RescheduleArgs(booking_id=1, start=NOW, end=NOW, subject="s", body="b").line_items == []
    assert CancelArgs(booking_id=1, subject="s", body="b").line_items == []
    assert OwnerTaskPlan(recipients=[ADA], note="n", subject="s", body="b").line_items == []
    aa = ApprovedAction(proposed="x", reply_to=ADA)
    assert bind(aa) == bind(ApprovedAction(proposed="x", reply_to=ADA))
    j, h = bind(aa)
    assert j == canonical_json(aa) and " " not in j.replace("x", "") and len(h) == 64
    assert bind(ApprovedAction(proposed="y", reply_to=ADA))[1] != h
    with pytest.raises(ValidationError):
        ApprovedAction(bogus=1)


def _pending(st, n=1):
    return [st.add_approval(Approval(action_proposed="x", reason="r", created_at=NOW)) for _ in range(n)]


@STORE
def test_t02_cas_reopen_outbox_for_input(tmp_path):
    st = SqliteStore(str(tmp_path / "a.db"))
    (aid,) = _pending(st)
    assert st.decide_approval_if_pending(aid, "approved", NOW) is True
    assert st.decide_approval_if_pending(aid, "rejected", NOW) is False and st.get_approval(aid).decision == "approved"
    assert st.decide_approval_if_pending(9999, "approved", NOW) is False
    assert st.reopen_approval(aid, "rejected") is False and st.get_approval(aid).decision == "approved"
    assert st.reopen_approval(aid, "approved") is True
    got = st.get_approval(aid)
    assert got.decision == "pending" and got.decided_at is None
    # two threads: exactly one winner
    (b,) = _pending(st)
    wins, bar = [], threading.Barrier(8)

    def go(i):
        bar.wait()
        wins.append(st.decide_approval_if_pending(b, "approved" if i % 2 else "rejected", NOW))
    ts = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert wins.count(True) == 1
    # outbox_for_input: only that input, oldest first, any state
    for k, inp, state, t in (("a", "m1", "done", 0), ("b", "m2", "done", 1), ("c", "m1", "failed", 2), ("d", "m1", "running", 3)):
        e = entry(k, inp, status=state, created_at=NOW + timedelta(seconds=t))
        st.outbox_claim(e, "p1")
        st.outbox_save(e)
    assert [e.key for e in st.outbox_for_input("m1")] == ["a", "c", "d"]
    assert st.outbox_for_input("nope") == []


# ============================ core (xfail until core-builder lands) ============================
def test_t03_tampered_action_json_refused():
    tb = make_toolbox()
    aid = bound_book(tb)
    a = tb.store.get_approval(aid)
    tampered = json.loads(a.action_json)
    tampered["reply_to"] = "evil@evil.test"
    tb.store._update("approvals", a.model_copy(update={"action_json": json.dumps(tampered)}))  # a DB writer, not the API
    n = len(tb.owner_fake.alerts)
    say(tb, f"{aid} 1")
    assert tb.mail.sent == [] and tb.cal.events == {}
    assert len(tb.owner_fake.alerts) == n + 1
    assert any("approval_tampered" in r.decision for r in tb.store.audit_rows())


def test_t04_two_yes_one_booking_and_approve_vs_reject_one_winner(tmp_path):
    tb = make_toolbox(store=FakeOutboxStore(str(tmp_path / "r.db")))
    aid = bound_book(tb)
    bar = threading.Barrier(2)

    def go():
        bar.wait()
        say(tb, f"{aid} 1")
    ts = [threading.Thread(target=go) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(tb.tool_calls("calendar.create_event")) == 1 and len(tb.mail.sent) == 1
    assert any("already" in a.lower() for a in tb.owner_fake.alerts)
    bid = bound_book(tb, hours=48)
    res = []

    def mk(c):
        def f():
            bar.wait()
            res.append(say(tb, f"{bid} {c}"))
        return f
    ts = [threading.Thread(target=mk(c)) for c in (1, 3)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert tb.store.get_approval(bid).decision in ("approved", "rejected")
    assert sum("already" in r.lower() for r in res) == 1


def test_t05_price_changed_supersedes_and_new_card():
    tb = make_toolbox()
    aid = bound_book(tb)
    old_price = tb.config.find_service("Haircut").price
    set_price(tb, "Haircut", old_price + 1000)
    say(tb, f"{aid} 1")
    assert tb.mail.sent == [] and tb.cal.events == {}
    old = tb.store.get_approval(aid)
    assert old.decision == "superseded"
    new = [a for a in tb.store.list_approvals("pending") if a.supersedes == aid]
    assert len(new) == 1 and f"{old_price + 1000:,.0f}" in new[0].action_json
    msg = tb.owner_fake.alerts[-1]
    assert "Haircut" in msg and f"{old_price + 1000:,.0f}" in msg
    say(tb, f"{new[0].id} 1")
    assert len(tb.mail.sent) == 1 and f"{old_price + 1000:,.0f}" in tb.mail.sent[0]["body"]


def test_t06_slot_taken_reoffers_nothing_booked():
    tb = make_toolbox()
    aid = bound_book(tb)
    a = json.loads(tb.store.get_approval(aid).action_json)["args"]
    tb.cal.busy.append((NOW + timedelta(hours=24), NOW + timedelta(hours=24, minutes=45)))
    say(tb, f"{aid} 1")
    assert tb.tool_calls("calendar.create_event") == []
    assert len(tb.mail.sent) == 1 and tb.mail.sent[0]["to"] == ADA  # the re-offer with new times
    assert a["to"] == ADA


def test_t07_edit_sends_once_off_list_price_refused():
    tb = make_toolbox()
    aid = bound_book(tb)
    say(tb, f"{aid} 2 Thanks Ada, see you soon.")
    assert len(tb.mail.sent) == 1 and tb.mail.sent[0]["to"] == ADA
    a = tb.store.get_approval(aid)
    assert a.executed_hash and a.executed_hash != a.action_hash
    bid = bound_book(tb, hours=48)
    n = len(tb.mail.sent)
    reply = say(tb, f"{bid} 2 It will cost 5000 naira.")
    assert len(tb.mail.sent) == n and tb.store.get_approval(bid).decision == "pending"
    assert "price" in reply.lower()


def test_t08_resumed_row_with_stale_price_refused(tmp_path, monkeypatch):
    from backoffice.core import executor as X
    from backoffice.core.pipeline import process_input
    from fakes import Crash, booking_item, booking_script
    tb = make_toolbox(booking_script(), store=FakeOutboxStore(str(tmp_path / "s.db")))
    tb.store.crash_at = ("send_confirmation", "running")  # create_event is done, the process dies
    with pytest.raises(Crash):
        process_input(booking_item(), tb)
    set_price(tb, "Haircut", tb.config.find_service("Haircut").price + 1000)  # the list changed while we were down
    monkeypatch.setattr(X, "_RUNNER", "process-2", raising=False)
    tb.clock.set_now(tb.clock.now() + timedelta(minutes=11))
    n = len(tb.owner_fake.alerts)
    process_input(booking_item(), tb)
    assert tb.mail.sent == [] and len(tb.owner_fake.alerts) == n + 1 and "price" in tb.owner_fake.alerts[-1].lower()
    assert [e.status for e in tb.store.outbox_for_input("m1") if e.kind == "book"] == ["failed"]


def test_t09_card_text_from_action_json_not_payload():
    from backoffice.core import approvals as A
    tb = make_toolbox()
    aid = bound_book(tb)
    a = tb.store.get_approval(aid)
    before = A.card_text(tb, a)
    after = A.card_text(tb, a.model_copy(update={"payload": {"service": "Massage", "sender": "evil@evil.test"}}))
    assert before == after and "evil" not in after
    with pytest.raises(Exception):
        A.load_bound(a.model_copy(update={"action_json": a.action_json.replace(ADA, "x@y.test")}))


def test_t10_executor_creates_approval_replay_same_id():
    from backoffice.contracts.actions import Action
    from backoffice.core import executor as X
    from fakes import booking_item
    tb = make_toolbox()
    tb.config.autonomy.acts_alone.clear()  # nothing is allowed alone: the executor must queue
    cid = seed_client(tb.store, ADA)
    s = NOW + timedelta(hours=24)
    act = Action(kind="book", origin="email", input_id="m1", args=BookArgs(
        service="Haircut", start=s, end=s + timedelta(minutes=45), subject="Booked",
        body=f"Booked.\n{tb.config.ai_disclosure}", line_items=[("Haircut", tb.config.find_service("Haircut").price)],
        to=ADA, thread_id="t1", client_id=cid))
    r1 = X.execute(act, tb, item=booking_item())
    r2 = X.execute(act, tb, item=booking_item())
    assert r1.status == "queued" and r1.approval_id and r2.approval_id == r1.approval_id
    assert len(tb.store.list_approvals()) == 1 and tb.mail.sent == []


def test_t11_resume_without_passed_checks_and_own_event(tmp_path, monkeypatch):
    from backoffice.core import executor as X
    from backoffice.core.pipeline import process_input
    from fakes import Crash, booking_item, booking_script
    assert not hasattr(X, "_PASSED")
    assert "_PASSED" not in "".join(p.read_text(encoding="utf-8") for p in SRC.rglob("*.py"))
    # crash after create_event -> resume completes: one event, one confirmation; own event ignored by is_free.
    tb = make_toolbox(booking_script(), store=FakeOutboxStore(str(tmp_path / "c.db")))
    tb.store.crash_at = ("send_confirmation", "running")  # create_event is done, the process dies
    with pytest.raises(Crash):
        process_input(booking_item(), tb)
    monkeypatch.setattr(X, "_RUNNER", "process-2", raising=False)  # a new process takes the row over
    tb.clock.set_now(tb.clock.now() + timedelta(minutes=11))
    process_input(booking_item(), tb)
    assert len(tb.cal.events) == 1 and len(tb.mail.sent) == 1
    # foreign event in the slot: refused
    tb2 = make_toolbox(booking_script(), store=FakeOutboxStore(str(tmp_path / "d.db")))
    tb2.store.crash_at = ("send_confirmation", "running")  # create_event is done, the process dies
    with pytest.raises(Crash):
        process_input(booking_item(), tb2)
    ev = next(iter(tb2.cal.events.values()))
    tb2.cal.events["foreign"] = ev  # someone else holds the same slot
    tb2.clock.set_now(tb2.clock.now() + timedelta(minutes=11))
    process_input(booking_item(), tb2)
    assert tb2.mail.sent == []


# ---- carry-overs
def test_t12_poll_rerun_once_then_failed_alert_once():
    from backoffice.contracts.llm_steps import Classification
    from backoffice.scheduler.poll import poll_once
    from fakes import Crash, booking_script, mail_message
    tb = make_toolbox(booking_script())
    tb.mail.inbox = [mail_message()]
    real, calls = tb.fake_llm.complete, {"n": 0}

    def crashing(system, user, schema, images=None):
        if schema is Classification:
            calls["n"] += 1
            raise Crash("died in classify")
        return real(system, user, schema, images)
    tb.fake_llm.complete = crashing
    for _ in range(2):  # first run, then ONE re-run (audit rows exist, no outbox row, no final)
        with pytest.raises(Crash):
            poll_once(tb)
    assert calls["n"] == 2
    n = len(tb.owner_fake.alerts)
    poll_once(tb)  # gives up: outcome:failed + ONE alert
    assert calls["n"] == 2 and len(tb.owner_fake.alerts) == n + 1
    assert any(r.decision == "outcome:failed" for r in tb.store.audit_rows("m1"))
    poll_once(tb)
    poll_once(tb)
    assert calls["n"] == 2 and len(tb.owner_fake.alerts) == n + 1  # never touched again


def test_t13_cancel_crash_one_alert_and_cancel_event_rerunnable(monkeypatch):
    from backoffice.core import executor as X
    from fakes import Crash, authorised_ctx, booking_item
    from test_outbox_p2 import cancel, mk, resume_as_new_process, seed_booking_with_event
    tb = mk()
    b = seed_booking_with_event(tb)
    a = cancel(tb, b)
    tb.store.crash_at = ("store_cancelled", "running")  # after cancel_event is done, before the email
    with pytest.raises(Crash):
        X.execute(a, tb, ctx=authorised_ctx(tb, a, booking_item(id=a.input_id, sender=ADA)))
    resume_as_new_process(monkeypatch, tb)
    n = len(tb.owner_fake.alerts)
    X.sweep_orphans(tb)
    assert len(tb.owner_fake.alerts) == n + 1 and "calendar" in tb.owner_fake.alerts[-1].lower()
    X.sweep_orphans(tb)
    assert len(tb.owner_fake.alerts) == n + 1  # once only
    # the cancel_event row is still re-runnable (not stuck)
    assert X.execute(a, tb, ctx=authorised_ctx(tb, a, booking_item(id=a.input_id, sender=ADA))).status == "done"
    assert len(tb.tool_calls("calendar.cancel_event")) == 1


def test_t14_resume_and_poll_use_outbox_for_input(monkeypatch):
    from backoffice.core import executor as X
    from backoffice.core.executor import Ctx
    from backoffice.scheduler.poll import poll_once
    from fakes import booking_item
    tb = make_toolbox(store=FakeOutboxStore(":memory:"))

    def boom(*a, **k):
        raise AssertionError("outbox_list scanned")
    monkeypatch.setattr(tb.store, "outbox_list", boom)
    assert X.resume_unfinished(tb, "m1", Ctx(booking_item(), tb)) is None  # must not scan the table
    tb.mail.inbox = []
    poll_once(tb)  # sweep tolerates a failing outbox_list; the per-message lookup is outbox_for_input


# ---- authority
def test_t15_grep_authority_paths():
    exec_calls = []
    for p in SRC.rglob("*.py"):
        t = p.read_text(encoding="utf-8")
        for m in re.finditer(r"\bexecute\(", t):
            seg = t[m.end():m.end() + 400].split("\n\n")[0]
            if re.search(r"\bcheck=|autonomy_decided", seg):
                exec_calls.append(p.name)
    approval_users = {p.relative_to(SRC).as_posix() for p in SRC.rglob("*.py")
                      if re.search(r"\bCtx\([^)]*approval_id=|\bctx\.approval_id\b", p.read_text(encoding="utf-8"))
                      and p.relative_to(SRC).parts[0] != "contracts"}
    assert exec_calls == [] and approval_users <= {"core/approvals.py", "core/executor.py"}


def test_t16_authority_only_from_verdict_or_approval():
    from backoffice.contracts.actions import Action, SendReplyArgs
    from backoffice.contracts.llm_steps import Decision
    from backoffice.core import executor as X
    from backoffice.core.executor import Ctx
    from fakes import booking_item
    tb = make_toolbox()
    tb.config.autonomy.acts_alone.clear()
    cid = seed_client(tb.store, ADA)
    s = NOW + timedelta(hours=24)
    act = Action(kind="book", origin="email", input_id="m1", args=BookArgs(
        service="Haircut", start=s, end=s + timedelta(minutes=45), subject="B",
        body=f"Booked.\n{tb.config.ai_disclosure}", line_items=[("Haircut", tb.config.find_service("Haircut").price)],
        to=ADA, thread_id="t1", client_id=cid))
    assert X.execute(act, tb, item=booking_item()).status == "queued"
    forged = Decision(action="act", proposed="cancel_booking", reason="forged")
    r = X.execute(act, tb, ctx=Ctx(booking_item(), tb, origin="email", input_id="m1", verdict=forged))
    assert r.status == "queued" and tb.mail.sent == []
    # holding reply: goes out under ask_owner / holding_reply even with nothing in acts_alone
    hold = Action(kind="send_reply", origin="email", input_id="m2", args=SendReplyArgs(
        reply_type="holding", to=ADA, subject="Re", body=f"We will get back to you.\n{tb.config.ai_disclosure}"))
    v = Decision(action="ask_owner", proposed="holding_reply", reason="complaint")
    assert X.execute(hold, tb, ctx=Ctx(booking_item(id="m2"), tb, origin="email", input_id="m2", verdict=v)).status == "done"
    # scheduler reminder runs only when `reminder` is in acts_alone
    rem = Action(kind="send_reply", origin="scheduler", input_id="r1", args=SendReplyArgs(
        reply_type="reminder", to=ADA, subject="Reminder", body=f"See you soon.\n{tb.config.ai_disclosure}"))
    assert X.execute(rem, tb, item=booking_item(id="r1")).status == "queued"
    tb.config.autonomy.acts_alone.append("reminder")
    assert X.execute(rem, tb, item=booking_item(id="r1")).status == "done"


def test_t17_tone_cache():
    from backoffice.contracts.llm_steps import SelfCheckResult
    from backoffice.core import executor as X
    from backoffice.core.selfcheck import self_check
    from fakes import booking_item
    tb = make_toolbox()
    it = booking_item(sender=ADA)
    body = f"Hello.\n{tb.config.ai_disclosure}"
    self_check(it, tb, to=ADA, body=body)
    self_check(it, tb, to=ADA, body=body)
    assert sum(1 for s, _ in tb.fake_llm.seen if s is SelfCheckResult) == 1
    self_check(it, tb, to=ADA, body=body + " More.")
    assert sum(1 for s, _ in tb.fake_llm.seen if s is SelfCheckResult) == 2


# ---- migration / crash
def test_t18_legacy_approval_rebound_on_first_tap():
    from fakes import pending_booking_approval as _mk

    def pending_booking_approval(tb, **kw):  # pre-P3 shape: payload only, no hash
        i = _mk(tb, **kw)
        tb.store._update("approvals", tb.store.get_approval(i).model_copy(update={"action_json": "", "action_hash": ""}))
        return i
    tb = make_toolbox()
    aid = pending_booking_approval(tb)
    say(tb, f"{aid} 1")
    assert tb.mail.sent == [] and tb.cal.events == {}
    assert tb.store.get_approval(aid).decision == "superseded"
    new = [a for a in tb.store.list_approvals("pending") if a.supersedes == aid]
    assert len(new) == 1 and new[0].action_hash
    say(tb, f"{new[0].id} 1")
    assert len(tb.mail.sent) == 1
    bad = pending_booking_approval(tb, sender="", service="Nonexistent")
    say(tb, f"{bad} 1")
    assert tb.store.get_approval(bad).decision == "superseded"
    rej = pending_booking_approval(tb)
    say(tb, f"{rej} 3")
    assert tb.store.get_approval(rej).decision == "rejected"


def test_t19_claim_without_outbox_row_reopened_by_sweep():
    from backoffice.core import executor as X
    tb = make_toolbox(store=FakeOutboxStore(":memory:"))
    aid = bound_book(tb)
    assert tb.store.decide_approval_if_pending(aid, "approved", tb.clock.now())  # claimed, then the process died
    tb.clock.set_now(tb.clock.now() + timedelta(minutes=11))
    X.sweep_orphans(tb)
    assert tb.store.get_approval(aid).decision == "pending"
    say(tb, f"{aid} 1")
    assert len(tb.mail.sent) == 1 and len(tb.tool_calls("calendar.create_event")) == 1


def test_t20_config_draft_and_owner_task_binding():
    from backoffice.contracts.config import ConfigExtraction, ServiceDraft
    from backoffice.onboarding import draft as D, handle_owner_message, pending_draft
    ext = ConfigExtraction(services=[ServiceDraft(name="Locs Retwist", price=16000, duration_min=120, confidence=0.95)])
    tb = make_toolbox({ConfigExtraction: ext})
    handle_owner_message(OwnerInbound(message_id="w1", from_number=tb.config.trust.owner_whatsapp,
                                      body="Locs Retwist 16,000 for 2 hours", media=[], received_at=NOW), tb)
    ap = pending_draft(tb.store)
    assert ap.action_hash and D.draft_from(ap).changes  # bound, readable only through the verified action_json
    bad = json.loads(ap.action_json)
    bad["summary"] = "tampered"
    ap2 = ap.model_copy(update={"action_json": json.dumps(bad)})
    with pytest.raises(ValueError):
        D.draft_from(ap2)
    tb.store._update("approvals", ap2)
    say(tb, f"{ap.id} 1")
    assert tb.config.find_service("Locs Retwist") is None and tb.store.get_approval(ap.id).decision == "pending"
    # owner task: a tampered plan sends nothing
    from test_m2d_owner_tasks import mail_tb, preview
    tb = mail_tb()
    _, pend = preview(tb)
    t = pend[0]
    assert t.action_hash and OwnerTaskPlan.model_validate_json(t.action_json).recipients
    plan = json.loads(t.action_json)
    plan["recipients"] = ["evil@evil.test"]
    tb.store._update("approvals", t.model_copy(update={"action_json": json.dumps(plan)}))
    say(tb, "yes")
    assert tb.mail.sent == [] and tb.store.get_approval(t.id).decision == "pending"


# ---- executed_hash bookkeeping
def test_t24_reopened_failed_run_leaves_executed_hash_empty():
    tb = make_toolbox()
    aid = bound_book(tb)
    tb.store.set_paused(True)
    say(tb, f"{aid} 1")
    a = tb.store.get_approval(aid)
    assert a.decision == "pending" and a.executed_hash == "" and tb.mail.sent == []


def test_t25_reopened_then_successful_run_writes_executed_hash_once(monkeypatch):
    tb = make_toolbox()
    aid = bound_book(tb)
    writes = []
    real = tb.store.set_executed_hash
    monkeypatch.setattr(tb.store, "set_executed_hash", lambda i, h: (writes.append((i, h)), real(i, h))[1])
    tb.store.set_paused(True)
    say(tb, f"{aid} 1")
    assert writes == [] and tb.store.get_approval(aid).executed_hash == ""
    tb.store.set_paused(False)
    say(tb, f"{aid} 1")
    a = tb.store.get_approval(aid)
    assert writes == [(aid, a.action_hash)] and a.executed_hash == a.action_hash and len(tb.mail.sent) == 1


def test_t26_set_executed_hash_failure_never_undoes_or_repeats_the_send(monkeypatch):
    tb = make_toolbox()
    aid = bound_book(tb)

    def boom(*a, **k):
        raise RuntimeError("db locked")
    monkeypatch.setattr(tb.store, "set_executed_hash", boom)
    n = len(tb.owner_fake.alerts)
    say(tb, f"{aid} 1")
    assert len(tb.mail.sent) == 1 and len(tb.tool_calls("calendar.create_event")) == 1
    assert tb.store.get_approval(aid).decision == "approved"
    alerts_now = tb.owner_fake.alerts[n:]
    assert sum("could not record" in a.lower() for a in alerts_now) == 1
    say(tb, f"{aid} 1")  # a second tap is "already decided", never a second send
    assert len(tb.mail.sent) == 1 and len(tb.tool_calls("calendar.create_event")) == 1


# ---- regression gates
def test_t21_p1_p2_invariants_files_present():
    for f in ("test_executor_p1.py", "test_outbox_p2.py"):
        assert (Path(__file__).parent / f).exists()


def test_t22_t23_run_by_hand():
    """22: python -m pytest -q tests (>= 2071 passed / 1 skipped / 1 xfail). 23: python tests/traps/run_official.py (20/20)."""
