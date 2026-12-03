"""exec-p3 review round 1 fixes (docs/reviews/exec-p3.md): B1, B2, N2-N4, N6-N9, N12-N14. Fakes only, LLM scripted."""
from __future__ import annotations

from fakes import as_web_owner, owner_scope

import hashlib
import json
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fakes import NOW, TZ, FakeOutboxStore, booking_script, make_toolbox, mail_message, pending_booking_approval, seed_client
from test_approvals_p3 import ADA, add_bound, bound_book, say, set_price
from test_google_link import connect, w  # noqa: F401
from test_m2d_owner_tasks import mail_tb, preview, say as owner_say

from backoffice.contracts.actions import ApprovedAction, BookArgs, OwnerTaskPlan, bind
from backoffice.contracts.db import Approval
from backoffice.core import approvals as AP
from backoffice.core import executor as X
from backoffice.core import owner_mail

SRC = Path(__file__).resolve().parents[1] / "src" / "backoffice"


def _decide(w, aid, choice="approve"):
    return w.c.post(f"/api/app/approvals/{aid}/decide", json={"choice": choice})


def _assert_replaced(w, r, aid):
    new = [a for a in w.st.list_approvals() if a.supersedes == aid]
    assert len(new) == 1
    j = r.json()
    assert r.status_code == 409 and j["error"] == "superseded", r.text
    assert j["message"] == f"Nothing was sent; #{new[0].id} replaced it"
    assert w.tb.mail.sent == [] and w.tb.cal.events == {} and w.tb.tool_calls("calendar.create_event") == []
    assert w.st.get_approval(aid).decision == "superseded"


# ============================================================ B1: web route never says "Approved." for nothing
def test_b1_web_price_changed_booking_is_superseded_not_approved(w):
    connect(w, "connect", "a@glow.example")
    aid = bound_book(w.tb)
    set_price(w.tb, "Haircut", w.tb.config.find_service("Haircut").price + 1000)
    _assert_replaced(w, _decide(w, aid), aid)


def test_b1_web_held_booking_prepared_is_superseded_not_approved(w):
    connect(w, "connect", "a@glow.example")
    aid = add_bound(w.tb, ApprovedAction(proposed="confirm_booking", type="booking", args=None, reply_to=ADA,
                                         thread_id="t-m1", message_id="m1", subject="Booking", client_name="Ada",
                                         service="Haircut", picked_slot=True,
                                         requested_start=datetime(2026, 12, 1, 14, 0, tzinfo=TZ)))
    _assert_replaced(w, _decide(w, aid), aid)


def test_b1_web_legacy_rebind_is_superseded_not_approved(w):
    connect(w, "connect", "a@glow.example")
    p = {"proposed": "confirm_booking", "sender": ADA, "thread_id": "t-m1", "type": "booking", "flags": [],
         "message_id": "m1", "subject": "Booking", "service": "Haircut", "client_name": "Ada", "holding_sent": False,
         "requested_start": (NOW + timedelta(hours=24)).isoformat()}
    aid = w.st.add_approval(Approval(action_proposed="booking from ada", reason="old", payload=p, input_id="m1",
                                     created_at=NOW))  # pre-P3: no action_hash
    _assert_replaced(w, _decide(w, aid), aid)


def test_b1_web_owner_task_price_changed_is_superseded(w):
    connect(w, "connect", "a@glow.example")
    from test_m2d_owner_tasks import seed_clients
    seed_clients(w.tb, [ADA])
    svc = w.tb.config.find_service("Haircut")
    ap = owner_mail._new_task(w.tb, "owner:1", owner_mail._plan_of(w.tb, [ADA], svc, "New hours. Come and see us!"))
    set_price(w.tb, "Haircut", svc.price + 500)
    _assert_replaced(w, _decide(w, ap.id), ap.id)


def test_b1_web_claim_raises_gives_plain_message_card_stays_pending(w, monkeypatch):
    connect(w, "connect", "a@glow.example")
    aid = bound_book(w.tb)

    def boom(*a, **k):
        raise RuntimeError("db locked")
    monkeypatch.setattr(w.st, "decide_approval_if_pending", boom)
    r = _decide(w, aid)
    assert r.status_code == 409 and r.json()["error"] == "not_done", r.text
    assert "RuntimeError" not in r.text and "OperationalError" not in r.text
    assert "nothing was sent" in r.json()["message"].lower()
    assert w.st.get_approval(aid).decision == "pending" and w.tb.mail.sent == [] and w.tb.cal.events == {}


# ============================================================ B2: owner-task approval is claimed before any send
def test_b2_owner_task_reject_vs_approve_race_exactly_one_wins(tmp_path):
    for i in range(5):  # a few rounds: the race window is small
        tb = mail_tb(["ada@example.org", "bola@example.org"], store=FakeOutboxStore(str(tmp_path / f"r{i}.db")))
        _, pend = preview(tb)
        aid, bar, res = pend[0].id, threading.Barrier(2), {}

        def go(c):
            bar.wait()
            res[c] = "\n".join(owner_say(tb, f"{aid} {c}"))
        ts = [threading.Thread(target=go, args=(c,)) for c in (1, 3)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        final = tb.store.get_approval(aid).decision
        assert final in ("approved", "rejected")
        if final == "rejected":
            assert tb.mail.sent == [], "reject won: nothing may be sent"
            assert "already" in res[1].lower()
        else:
            assert len(tb.mail.sent) == 2
            assert "already" in res[3].lower()


def test_b2_claim_lost_execute_returns_already_and_sends_nothing(monkeypatch):
    tb = mail_tb()
    _, pend = preview(tb)
    monkeypatch.setattr(tb.store, "decide_approval_if_pending", lambda *a, **k: False)
    r = owner_mail.execute(pend[0], tb)
    assert r.outcome == "failed" and r.detail == AP.ALREADY
    assert tb.mail.sent == [] and tb.tool_calls("gmail.send") == []


def test_b2_partial_stop_is_approved_empty_hash_retry_sends_only_rest_then_sets_hash():
    tb = mail_tb([f"c{i}@example.org" for i in range(3)], store=FakeOutboxStore(":memory:"))
    _, pend = preview(tb)
    aid, real = pend[0].id, tb.mail.send

    def pause_after_one(*a, **k):
        r = real(*a, **k)
        tb.store.set_paused(True)
        return r
    tb.mail.send = pause_after_one
    owner_say(tb, f"{aid} 1")
    ap = tb.store.get_approval(aid)
    assert len(tb.mail.sent) == 1 and ap.decision == "approved" and ap.executed_hash == ""
    tb.mail.send = real
    tb.store.set_paused(False)
    owner_say(tb, f"{aid} 1")
    ap = tb.store.get_approval(aid)
    assert sorted(m["to"] for m in tb.mail.sent) == [f"c{i}@example.org" for i in range(3)]  # no repeats
    assert ap.decision == "approved" and ap.executed_hash == ap.action_hash
    owner_say(tb, f"{aid} 1")  # now it is really done
    assert len(tb.mail.sent) == 3


# ============================================================ N2: verdicts are never hand-made outside the gate
def _src(*dirs):
    for d in dirs:
        for f in sorted((SRC / d).rglob("*.py")):
            yield f, f.read_text(encoding="utf-8").splitlines()


def test_n2_no_hand_written_act_decision_outside_pipeline_and_decide():
    bad = []
    for f, lines in _src("core", "onboarding"):
        for i, ln in enumerate(lines, 1):
            if 'Decision(action="act"' in ln and not (f.name == "pipeline.py" and ('proposed="none"' in ln or 'proposed="triage_summary"' in ln)):
                bad.append(f"{f.name}:{i}: {ln.strip()}")
            if "Decision(action=action" in ln and f.name not in ("decide.py", "executor.py"):  # executor: question_verdict itself
                bad.append(f"{f.name}:{i}: {ln.strip()}")
    assert bad == []


def test_n2_every_ctx_verdict_assignment_is_the_decision_or_a_question():
    ok = re.compile(r"ctx\.verdict = (decision(\.model_copy\()?|(X\.)?question_verdict\()")
    bad, seen = [], 0
    for f, lines in _src("core", "onboarding"):
        for i, ln in enumerate(lines, 1):
            if re.search(r"\bverdict\s*=[^=]", ln) and "def " not in ln and not ln.lstrip().startswith("#"):
                seen += 1
                if not (ok.search(ln) or (f.name == "pipeline.py" and 'verdict=Decision(action="act", proposed="none", reason="resume")' in ln)):
                    bad.append(f"{f.name}:{i}: {ln.strip()}")
    assert seen >= 5 and bad == []


def test_n2_no_hand_written_clarify_or_ignore_verdict_outside_question_verdict():
    # decide/pipeline/records build the decision STEP's output (it reaches ctx.verdict only as `decision`, checked above);
    # every other file must go through X.question_verdict.
    bad = []
    for f, lines in _src("core", "onboarding"):
        if f.name in ("pipeline.py", "records.py", "decide.py"):
            continue
        for i, ln in enumerate(lines, 1):
            if re.search(r'Decision\(action="(clarify|ignore)"', ln) and not (f.name == "executor.py" and "action=action" in ln):
                bad.append(f"{f.name}:{i}: {ln.strip()}")
    assert bad == []


def test_n2_question_verdict_refuses_act():
    for a in ("act", "ask_owner"):
        with pytest.raises((AssertionError, ValueError)):
            X.question_verdict("x", action=a)
    assert X.question_verdict("x").action == "clarify" and X.question_verdict("x", "ignore").action == "ignore"


# ============================================================ N3: bound fields beat the display payload
START = datetime(2026, 12, 1, 14, 0, tzinfo=TZ)
OTHER = datetime(2026, 12, 1, 16, 0, tzinfo=TZ)


def _held_aa(**kw):
    return ApprovedAction(proposed="confirm_booking", type="booking", args=None, reply_to=ADA, thread_id="t-m1",
                          message_id="m1", subject="Booking", client_name="Ada", service="Haircut", picked_slot=True, **kw)


def test_n3_bound_fields_round_trip_through_bind():
    aa = _held_aa(requested_start=START, requested_end=START + timedelta(minutes=45), booking_id=7)
    j, h = bind(aa)
    back = ApprovedAction.model_validate_json(j)
    assert (back.requested_start, back.requested_end, back.booking_id) == (START, START + timedelta(minutes=45), 7)
    assert bind(back) == (j, h)


def test_n3_bound_start_beats_payload_in_card_text_and_held():
    tb = make_toolbox()
    aid = add_bound(tb, _held_aa(requested_start=START), payload={"requested_start": OTHER.isoformat()})
    text = AP.card_text(tb, tb.store.get_approval(aid))
    assert "14:00" in text and "16:00" not in text
    say(tb, f"{aid} 1")
    new = [a for a in tb.store.list_approvals("pending") if a.supersedes == aid]
    assert len(new) == 1 and AP.load_bound(new[0]).args.start == START
    assert tb.mail.sent == [] and tb.cal.events == {}


def test_n3_bound_booking_id_beats_payload_in_held_reschedule():
    from fakes import seed_booking
    tb = make_toolbox()
    cid = seed_client(tb.store, ADA)
    b = seed_booking(tb.store, cid, start=NOW + timedelta(hours=12))
    b.calendar_event_id = "ev1"
    tb.store.update_booking(b)
    aa = ApprovedAction(proposed="reschedule", type="reschedule", args=None, reply_to=ADA, thread_id="t-m1", message_id="m1",
                        subject="Move", client_name="Ada", service="Haircut", picked_slot=True, requested_start=START,
                        booking_id=b.id)
    bid = aa.booking_id
    aid = add_bound(tb, aa, payload={"booking_id": 99999, "requested_start": OTHER.isoformat()})
    say(tb, f"{aid} 1")
    new = [a for a in tb.store.list_approvals("pending") if a.supersedes == aid]
    assert len(new) == 1 and AP.load_bound(new[0]).args.booking_id == bid
    assert tb.mail.sent == []


def test_n3_legacy_bound_row_without_the_keys_falls_back_to_payload():
    tb = make_toolbox()
    old = _held_aa()  # bound before the 3 fields existed: they are None
    assert (old.requested_start, old.requested_end, old.booking_id) == (None, None, None)
    aid = add_bound(tb, old, payload={"requested_start": OTHER.isoformat()})
    assert "16:00" in AP.card_text(tb, tb.store.get_approval(aid))
    say(tb, f"{aid} 1")
    new = [a for a in tb.store.list_approvals("pending") if a.supersedes == aid]
    assert len(new) == 1 and AP.load_bound(new[0]).args.start == OTHER


def test_n3_old_shape_action_json_hashes_as_stored_string_and_redump_differs():
    tb = make_toolbox()
    aa = _held_aa()
    new_j, new_h = bind(aa)
    old = {k: v for k, v in json.loads(new_j).items() if k not in ("requested_start", "requested_end", "booking_id")}
    old_j = json.dumps(old, separators=(",", ":"), sort_keys=True)  # shape written before the fields existed
    old_h = hashlib.sha256(old_j.encode()).hexdigest()
    assert old_j != new_j and old_h != new_h  # re-dumping would change the hash: it must never be re-derived
    ap = Approval(action_proposed="x", reason="r", created_at=NOW, action_json=old_j, action_hash=old_h)
    assert AP.load_bound(ap) == aa
    aid = tb.store.add_approval(ap)
    assert AP.load_bound(tb.store.get_approval(aid)).proposed == "confirm_booking"


def test_n3_one_changed_byte_is_tampered():
    tb = make_toolbox()
    ap = tb.store.get_approval(bound_book(tb))
    for j in (ap.action_json.replace("Ada", "Adb", 1), ap.action_json[:-1] + " }"):
        with pytest.raises(AP.Tampered):
            AP.load_bound(ap.model_copy(update={"action_json": j}))


# ============================================================ N4: reject on a bound row uses the bound thread, not payload
def test_n4_reject_picked_slot_threads_on_bound_thread_id():
    tb = make_toolbox()
    s = NOW + timedelta(hours=24)
    args = BookArgs(service="Haircut", start=s, end=s + timedelta(minutes=45), client_name="Ada", subject="Booked",
                    body="x", line_items=[("Haircut", 5000)], to=ADA, thread_id="t-bound")
    aid = add_bound(tb, ApprovedAction(proposed="confirm_booking", type="booking", args=args, reply_to=ADA, thread_id="t-bound",
                                       message_id="m1", subject="Booking", client_name="Ada", service="Haircut", picked_slot=True),
                    payload={"thread_id": "t-payload", "sender": "evil@evil.test", "picked_slot": True,
                             "requested_start": s.isoformat(), "subject": "other"})
    say(tb, f"{aid} 3")
    assert tb.store.get_approval(aid).decision == "rejected"
    assert len(tb.mail.sent) == 1 and tb.mail.sent[0]["to"] == ADA and tb.mail.sent[0]["thread_id"] == "t-bound"


# ============================================================ N6: no nested approval inside an approval run
@as_web_owner
def test_n6_unauthorised_action_in_approval_run_refused_and_no_nested_approval():
    from backoffice.contracts.actions import Action
    from backoffice.contracts.pipeline import InboundItem
    tb = make_toolbox()
    aid = bound_book(tb)
    assert tb.store.decide_approval_if_pending(aid, "approved", NOW)  # claimed
    seen = AP.load_bound(tb.store.get_approval(aid)).args
    other = seen.model_copy(update={"start": seen.start + timedelta(hours=1), "end": seen.end + timedelta(hours=1)})  # not what was approved
    it = InboundItem(id=f"approval:{aid}", source="email", sender=ADA, subject="s", received_at=NOW)
    n = len(tb.store.list_approvals())
    o = X.execute(Action(kind="book", origin="owner", provenance=f"approval:{aid}", input_id=it.id, args=other), tb,
                  ctx=X.Ctx(it, tb, origin="owner", approval_id=aid), reason="t")
    assert o.status == "refused" and o.reasons == ["approval not verified"]
    assert len(tb.store.list_approvals()) == n and tb.mail.sent == [] and tb.cal.events == {}
    assert X.ran(tb, it.id) is False or tb.mail.sent == []


# ============================================================ N7: claimed approvals are not left stranded
def _slot_taken(tb):
    tb.cal.busy.append((NOW + timedelta(hours=24), NOW + timedelta(hours=24, minutes=45)))


def test_n7_failed_reoffer_self_check_leaves_approval_pending():
    from backoffice.contracts.llm_steps import SelfCheckResult
    tb = make_toolbox({SelfCheckResult: SelfCheckResult(tone_polite=False)})
    aid = bound_book(tb)
    _slot_taken(tb)
    say(tb, f"{aid} 1")
    got = tb.store.get_approval(aid)
    assert got.decision == "pending" and got.executed_hash == "" and tb.mail.sent == [] and tb.cal.events == {}


def test_n7_failed_reoffer_send_leaves_approval_pending():
    tb = make_toolbox()
    aid = bound_book(tb)
    _slot_taken(tb)

    def down(*a, **k):
        raise RuntimeError("smtp down")
    tb.mail.send = down
    say(tb, f"{aid} 1")
    got = tb.store.get_approval(aid)
    assert got.decision == "pending" and got.executed_hash == "" and tb.cal.events == {}


def test_n7_already_moved_sets_executed_hash_and_sweep_does_not_reopen():
    from backoffice.contracts.actions import RescheduleArgs
    from fakes import seed_booking
    tb = make_toolbox(store=FakeOutboxStore(":memory:"))
    cid = seed_client(tb.store, ADA)
    b = seed_booking(tb.store, cid, start=START, status="moved")
    b.calendar_event_id = "ev1"
    tb.store.update_booking(b)
    args = RescheduleArgs(booking_id=b.id, start=START, end=START + timedelta(minutes=45), subject="Moved",
                          body=f"Moved.\n{tb.config.ai_disclosure}", to=ADA, thread_id="t-m1")
    aid = add_bound(tb, ApprovedAction(proposed="reschedule", type="reschedule", args=args, reply_to=ADA, thread_id="t-m1",
                                       message_id="m1", subject="Move", client_name="Ada", service="Haircut"))
    say(tb, f"{aid} 1")
    got = tb.store.get_approval(aid)
    assert got.decision == "approved" and got.executed_hash == got.action_hash and tb.mail.sent == []
    tb.clock.set_now(tb.clock.now() + timedelta(minutes=11))
    X.sweep_orphans(tb)
    assert tb.store.get_approval(aid).decision == "approved"


# ============================================================ N8: closed approvals never say "Still pending"
def test_n8_service_gone_booking_approval_says_closed_not_still_pending():
    tb = make_toolbox()
    aid = bound_book(tb)
    tb.config.services[:] = [s for s in tb.config.services if s.name != "Haircut"]
    out = say(tb, f"{aid} 1")
    assert tb.store.get_approval(aid).decision == "superseded" and tb.mail.sent == []
    assert "Still pending" not in out and "no longer on your price list" in out


def test_n8_service_gone_owner_task_says_closed_not_still_pending():
    tb = mail_tb()
    _, pend = preview(tb)
    tb.config.services[:] = [s for s in tb.config.services if s.name != "Haircut"]
    out = "\n".join(owner_say(tb, f"{pend[0].id} 1"))
    assert tb.store.get_approval(pend[0].id).decision == "superseded" and tb.mail.sent == []
    assert "Still pending" not in out and "no longer on your price list" in out


# ============================================================ N9: poll re-runs unfinished work once, alerts once
def _poll_tb(monkeypatch, outbox_status=None, audit_rows=("failed",), kv=None):
    """A store with audit rows for m1 (+ an optional outbox row); process_input is a counter that finishes the work."""
    from backoffice.contracts.pipeline import InboundItem
    from backoffice.core.audit import audit
    from test_approvals_p3 import entry
    tb = make_toolbox(store=FakeOutboxStore(":memory:"))
    tb.mail.inbox = [mail_message()]
    it = InboundItem(id="m1", source="email", sender=ADA, subject="Booking", received_at=NOW)
    for d in audit_rows:
        audit(tb, it, d, "", "r", "why")
    if outbox_status:
        got, _ = tb.store.outbox_claim(entry(key="k1", input_id="m1"), "r1")
        tb.store.outbox_save(got.model_copy(update={"status": outbox_status}))
    for k, v in (kv or {}).items():
        tb.store.kv_set(k, v)
    runs = []
    import backoffice.core.pipeline as P

    def fake_process(item, tools):
        runs.append(item.id)
        for e in tools.store.outbox_for_input(item.id):  # the executor resumed it
            tools.store.outbox_save(e.model_copy(update={"status": "done"}))
        audit(tools, item, "outcome:acted", "", "finished", "resumed")
    monkeypatch.setattr(P, "process_input", fake_process)
    return tb, runs


@pytest.mark.parametrize("status", ["pending", "running"])
def test_n9_failed_audit_row_with_unfinished_outbox_row_is_rerun_once(monkeypatch, status):
    from backoffice.scheduler.poll import poll_once
    tb, runs = _poll_tb(monkeypatch, status)
    poll_once(tb)
    poll_once(tb)
    assert runs == ["m1"]


def test_n9_failed_audit_row_with_only_done_outbox_rows_is_not_rerun(monkeypatch):
    from backoffice.scheduler.poll import poll_once
    tb, runs = _poll_tb(monkeypatch, "done")
    poll_once(tb)
    poll_once(tb)
    assert runs == []


def test_n9_normal_completed_input_is_never_reprocessed(monkeypatch):
    from backoffice.scheduler.poll import poll_once
    tb, runs = _poll_tb(monkeypatch, "done", audit_rows=("classified:booking", "outcome:acted"))
    for _ in range(3):
        poll_once(tb)
    assert runs == []


def test_n9_give_up_alert_sent_exactly_once_across_two_polls(monkeypatch):
    from backoffice.scheduler.poll import poll_once
    tb, runs = _poll_tb(monkeypatch, None, audit_rows=("classified:booking",), kv={"rerun_np:m1": "1"})  # already re-run once
    n = len(tb.owner_fake.alerts)
    poll_once(tb)
    poll_once(tb)
    assert runs == [] and len(tb.owner_fake.alerts) == n + 1
    assert tb.store.kv_get("give_up:m1") == "1"
    assert any(r.decision == "outcome:failed" for r in tb.store.audit_rows("m1"))


# ============================================================ N12: the resume-refused alert names the calendar event
def test_n12_resume_refused_alert_contains_the_calendar_event_id(tmp_path, monkeypatch):
    from backoffice.core.pipeline import process_input
    from fakes import Crash, booking_item
    tb = make_toolbox(booking_script(), store=FakeOutboxStore(str(tmp_path / "s.db")))
    tb.store.crash_at = ("send_confirmation", "running")  # create_event is done, the process dies
    with pytest.raises(Crash):
        process_input(booking_item(), tb)
    (event_id,) = tb.cal.events
    set_price(tb, "Haircut", tb.config.find_service("Haircut").price + 1000)
    monkeypatch.setattr(X, "_RUNNER", "process-2", raising=False)
    tb.clock.set_now(tb.clock.now() + timedelta(minutes=11))
    process_input(booking_item(), tb)
    assert tb.mail.sent == [] and str(event_id) in tb.owner_fake.alerts[-1]


# ============================================================ N13: a config draft is claimed by CAS
def _draft_tb(tmp_path, name):
    from backoffice.contracts.config import ConfigExtraction, ServiceDraft
    from backoffice.contracts.tools import OwnerInbound
    from backoffice.onboarding import handle_owner_message, pending_draft
    ext = ConfigExtraction(services=[ServiceDraft(name="Braids", price=16000, duration_min=120, confidence=0.95)])
    tb = make_toolbox({ConfigExtraction: ext}, store=FakeOutboxStore(str(tmp_path / name)))
    handle_owner_message(OwnerInbound(message_id="w1", from_number=tb.config.trust.owner_whatsapp,
                                      body="Braids 16,000 for 2 hours", media=[], received_at=NOW), tb)
    return tb, pending_draft(tb.store)


def _apply_cfg(tb, draft_id, input_id):
    from backoffice.contracts.actions import Action, ConfigChangeArgs
    return X.execute(Action(kind="config_change", origin="onboarding", provenance="owner:confirmed-draft", input_id=input_id,
                            args=ConfigChangeArgs(op="apply", draft_id=draft_id)), tb)


def test_n13_two_concurrent_applies_give_exactly_one_version(tmp_path):
    for i in range(5):
        tb, ap = _draft_tb(tmp_path, f"a{i}.db")
        bar, res = threading.Barrier(2), []

        def go(n):
            bar.wait()
            with owner_scope(tb, "web"):  # contextvars do not cross threads
                res.append(_apply_cfg(tb, ap.id, f"w-{n}").status)  # two different owner messages: different input ids
        ts = [threading.Thread(target=go, args=(n,)) for n in (1, 2)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert res.count("done") == 1, res
        assert len(tb.store.list_config_versions()) == 1 and tb.store.get_approval(ap.id).decision == "approved"


def test_n13_apply_vs_reject_race_gives_exactly_one_outcome(tmp_path):
    for i in range(5):
        tb, ap = _draft_tb(tmp_path, f"r{i}.db")
        bar, res = threading.Barrier(2), {}

        def apply():
            bar.wait()
            res["apply"] = _apply_cfg(tb, ap.id, "w-1").status

        def reject():
            bar.wait()
            res["reject"] = tb.store.decide_approval_if_pending(ap.id, "rejected", NOW)
        ts = [threading.Thread(target=apply), threading.Thread(target=reject)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        versions, final = tb.store.list_config_versions(), tb.store.get_approval(ap.id).decision
        if res["reject"]:
            assert final == "rejected" and versions == [] and res["apply"] != "done"
        else:
            assert final == "approved" and len(versions) == 1 and res["apply"] == "done"


def test_n13_failing_apply_leaves_the_draft_pending_and_config_unchanged(tmp_path, monkeypatch):
    tb, ap = _draft_tb(tmp_path, "f.db")

    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(tb.store, "save_config", boom)
    o = _apply_cfg(tb, ap.id, "w-1")
    assert o.status != "done"
    assert tb.store.get_approval(ap.id).decision == "pending" and tb.store.list_config_versions() == []
    assert tb.store.get_config() is None


# ============================================================ N14: secrets never reach action_json
CANARY = "sk-abcdefghijklmnopqrstuvwxyz0123456789ABCD"


def test_n14_canary_secret_in_email_subject_not_stored_in_action_json():
    from backoffice.contracts.pipeline import InboundItem
    from backoffice.core import act as A
    tb = make_toolbox()
    it = InboundItem(id="m1", source="email", sender=ADA, subject=f"Booking, my key is {CANARY}", body_text="hi",
                     thread_id="t-m1", received_at=NOW)
    ap = AP.create(A.Ctx(it, tb), None, X.AskInfo(type="booking", proposed="confirm_booking", snippet=f"key {CANARY}"))
    got = tb.store.get_approval(ap.id)
    assert CANARY not in got.action_json and CANARY not in json.dumps(got.payload) and CANARY not in AP.card_text(tb, got)
    assert AP.load_bound(got).subject.startswith("Booking")
