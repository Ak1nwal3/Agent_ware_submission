"""exec-p3 review round 2 fixes (docs/reviews/exec-p3.md "Round 2"): R2-B1, R2-N1 to R2-N5. Fakes only, LLM scripted."""
from __future__ import annotations

from fakes import as_web_owner, owner_scope

import re
import threading
import time
from datetime import timedelta

import pytest
from fakes import NOW, FakeOutboxStore, make_toolbox, make_twilio_toolbox
from test_approvals_p3 import bound_book
from test_approvals_p3_r2 import _apply_cfg, _assert_replaced, _decide, _draft_tb
from test_google_link import connect, w  # noqa: F401
from test_m2d_owner_tasks import mail_tb, preview, seed_clients, say as owner_say

from backoffice.core import approvals as AP
from backoffice.core import executor as X
from backoffice.core import owner_focus, owner_mail

STOPPED = "Stopped. The rest were not emailed"
CLOSED_TEXT = "Nothing was sent; this request was closed (the service or price changed)"


def _run_partial(tb, aid):
    """Owner says yes; the channel pauses after the first send, so exactly one customer is emailed."""
    real = tb.mail.send

    def pause_after_one(*a, **k):
        r = real(*a, **k)
        tb.store.set_paused(True)
        return r
    tb.mail.send = pause_after_one
    owner_say(tb, f"{aid} 1")
    tb.mail.send = real
    tb.store.set_paused(False)
    ap = tb.store.get_approval(aid)
    assert len(tb.mail.sent) == 1 and ap.decision == "approved" and ap.executed_hash == ""


def _partial_chat(n=3):
    tb = mail_tb([f"c{i}@example.org" for i in range(n)], store=FakeOutboxStore(":memory:"))
    _, pend = preview(tb)
    aid = pend[0].id
    _run_partial(tb, aid)
    return tb, aid


def _partial_web(tb, n=3):
    emails = [f"c{i}@example.org" for i in range(n)]
    seed_clients(tb, emails)
    ap = owner_mail._new_task(tb, "owner:1", owner_mail._plan_of(tb, emails, tb.config.find_service("Haircut"),
                                                                 "New hours. Come and see us!"))
    _run_partial(tb, ap.id)
    return ap.id


def _closed(tb, aid):
    ap = tb.store.get_approval(aid)
    assert ap.executed_hash == ap.action_hash != ""
    assert aid not in [a.id for a in owner_focus.pending_sorted(tb.store)]


# ============================================================ R2-B1 chat: a partial batch can always be stopped
@pytest.mark.parametrize("cmd", ["no", "{aid} 3"])
def test_b1_chat_partial_batch_then_no_stops_it(cmd):
    tb, aid = _partial_chat()
    out = "\n".join(owner_say(tb, cmd.format(aid=aid)))
    assert "Stopped" in out and "The rest were not emailed" in out
    _closed(tb, aid)
    assert len(tb.mail.sent) == 1
    assert "already" in "\n".join(owner_say(tb, f"{aid} 1")).lower()  # explicit id: focus is cleared after the stop
    assert len(tb.mail.sent) == 1


def test_b1_chat_yes_after_stop_does_not_send():
    tb, aid = _partial_chat()
    owner_say(tb, "no")
    out = "\n".join(owner_say(tb, "yes"))
    assert len(tb.mail.sent) == 1 and out  # bare "yes" has nothing to act on; wording is not pinned
    _closed(tb, aid)


@pytest.mark.parametrize("how", ["price", "service_removed"])
def test_b1_chat_plan_changed_after_partial_closes_it_without_new_row(how):
    tb, aid = _partial_chat()
    if how == "price":
        from test_approvals_p3 import set_price
        set_price(tb, "Haircut", tb.config.find_service("Haircut").price + 500)
    else:
        tb.config.services[:] = [s for s in tb.config.services if s.name != "Haircut"]
    out = "\n".join(owner_say(tb, f"{aid} 1"))
    _closed(tb, aid)
    assert "closed*" in out and AP.CLOSED in out and "sent nothing more" in out, out  # then the "All done" message follows
    assert [a for a in tb.store.list_approvals("pending") if a.kind == "owner_task"] == []
    assert len(tb.mail.sent) == 1 and tb.store.get_approval(aid).decision == "approved"


def test_b1_chat_stop_then_continue_sends_nothing():
    tb, aid = _partial_chat()
    assert owner_mail.stop_batch(tb, aid) is True
    assert owner_mail.stop_batch(tb, aid) is False  # second stop: nothing to close
    r = owner_mail.execute(tb.store.get_approval(aid), tb)
    assert r.outcome == "failed" and r.detail == AP.ALREADY and len(tb.mail.sent) == 1


def test_b1_chat_stop_batch_refuses_other_rows():
    tb = mail_tb()
    _, pend = preview(tb)
    assert owner_mail.stop_batch(tb, pend[0].id) is False  # still pending: not a partial batch
    assert owner_mail.stop_batch(tb, 99999) is False
    assert tb.store.get_approval(pend[0].id).decision == "pending"


def test_b1_chat_stop_during_execute_never_both_stops_and_keeps_sending():
    for _ in range(3):
        tb = mail_tb([f"c{i}@example.org" for i in range(4)], store=FakeOutboxStore(":memory:"))
        _, pend = preview(tb)
        aid, real = pend[0].id, tb.mail.send
        mid, res = threading.Event(), {}

        def slow(*a, **k):
            r = real(*a, **k)
            mid.set()
            time.sleep(0.15)  # the stop arrives while this send is in flight
            return r
        tb.mail.send = slow

        def run():
            with owner_scope(tb, "web"):
                res["exec"] = owner_mail.execute(tb.store.get_approval(aid), tb)

        def stop():
            assert mid.wait(5)
            res["stop"] = owner_mail.stop_batch(tb, aid)
            res["sent_at_stop"] = len(tb.mail.sent)
        ts = [threading.Thread(target=run), threading.Thread(target=stop)]
        [t.start() for t in ts]
        [t.join(10) for t in ts]
        n = len(tb.mail.sent)
        if res["stop"]:
            assert n == res["sent_at_stop"] and n < 4, "a send happened after a successful stop, or the stop was too late"
        else:
            assert n == 4 and res["exec"].outcome == "acted"
        assert len(set(m["to"] for m in tb.mail.sent)) == n  # nobody twice
        ap = tb.store.get_approval(aid)
        assert ap.executed_hash == ap.action_hash


def test_b1_chat_recipient_keeps_failing_then_no_closes_the_batch():
    tb = mail_tb([f"c{i}@example.org" for i in range(3)], store=FakeOutboxStore(":memory:"))
    _, pend = preview(tb)
    aid, real = pend[0].id, tb.mail.send

    def pause_after_one(*a, **k):
        r = real(*a, **k)
        tb.store.set_paused(True)
        return r
    tb.mail.send = pause_after_one
    owner_say(tb, f"{aid} 1")
    first = tb.mail.sent[0]["to"]
    tb.store.set_paused(False)

    def failing(to, *a, **k):
        raise RuntimeError("smtp down")
    tb.mail.send = failing
    for _ in range(2):  # every retry fails: the batch stays open, nothing more goes out
        owner_say(tb, f"{aid} 1")
        ap = tb.store.get_approval(aid)
        assert ap.executed_hash == "" and [m["to"] for m in tb.mail.sent] == [first]
    out = "\n".join(owner_say(tb, "no"))
    assert "Stopped" in out
    _closed(tb, aid)


# ============================================================ R2-B1 web: _decide_sync on a partial batch
def test_b1_web_reject_partial_stops_with_200_and_one_sent(w):
    connect(w, "connect", "a@glow.example")
    aid = _partial_web(w.tb)
    r = _decide(w, aid, "reject")
    assert r.status_code == 200 and STOPPED in r.json()["message"], r.text
    assert len(w.tb.mail.sent) == 1
    _closed(w.tb, aid)
    r2 = _decide(w, aid, "approve")  # a second POST after the stop
    assert r2.status_code == 409 and r2.json()["error"] == "already_decided", r2.text
    assert len(w.tb.mail.sent) == 1


def test_b1_web_approve_partial_sends_the_rest(w):
    connect(w, "connect", "a@glow.example")
    aid = _partial_web(w.tb)
    r = _decide(w, aid, "approve")
    assert r.status_code == 200 and "Sent 2 email" in r.json()["message"], r.text
    assert len({m["to"] for m in w.tb.mail.sent}) == 3 == len(w.tb.mail.sent)
    ap = w.tb.store.get_approval(aid)
    assert ap.executed_hash == ap.action_hash


def test_b1_web_edit_partial_is_409_edit_not_supported(w):
    connect(w, "connect", "a@glow.example")
    aid = _partial_web(w.tb)
    r = w.c.post(f"/api/app/approvals/{aid}/decide", json={"choice": "edit", "text": "other text"})
    assert r.status_code == 409 and r.json()["error"] == "edit_not_supported", r.text
    assert len(w.tb.mail.sent) == 1 and w.tb.store.get_approval(aid).executed_hash == ""


def test_b1_web_price_change_then_approve_is_409_plain_text_no_sends(w):
    from test_approvals_p3 import set_price
    connect(w, "connect", "a@glow.example")
    aid = _partial_web(w.tb)
    set_price(w.tb, "Haircut", w.tb.config.find_service("Haircut").price + 500)
    r = _decide(w, aid, "approve")
    assert r.status_code == 409, r.text
    msg = r.json()["message"]
    assert msg and not re.search(r"[*_]|Error|Traceback", msg), msg
    assert len(w.tb.mail.sent) == 1
    _closed(w.tb, aid)


def test_b1_web_paused_approve_never_sends_reject_behaviour_recorded(w):
    connect(w, "connect", "a@glow.example")
    aid = _partial_web(w.tb)
    w.tb.store.set_paused(True)
    r = _decide(w, aid, "approve")
    assert r.status_code == 409 and r.json()["error"] == "paused", r.text
    assert len(w.tb.mail.sent) == 1 and w.tb.store.get_approval(aid).executed_hash == ""
    rj = _decide(w, aid, "reject")  # product question: may a stop go through while paused? Observed, not pinned.
    assert rj.status_code in (200, 409), rj.text
    if rj.status_code == 200:
        assert STOPPED in rj.json()["message"]
        _closed(w.tb, aid)
    else:
        assert rj.json()["error"] == "paused" and w.tb.store.get_approval(aid).executed_hash == ""
    assert len(w.tb.mail.sent) == 1


def test_b1_web_partial_row_visible_until_closed(w):
    connect(w, "connect", "a@glow.example")
    aid = _partial_web(w.tb)
    j = w.c.get("/api/app/approvals").json()
    item = next(i for i in j["items"] if i.get("partly_sent"))
    assert item["title"].startswith("Partly sent:") and j["counts"]["partly_sent"] == 1
    assert j["counts"]["pending"] == 0 or "pending" in j["counts"]
    need = w.c.get("/api/app/summary").json()["needs_you"]
    assert [n for n in need if n.get("partly_sent")] and all(n["title"].startswith("Partly sent:") for n in need if n.get("partly_sent"))
    assert _decide(w, aid, "reject").status_code == 200
    j = w.c.get("/api/app/approvals").json()
    assert not [i for i in j["items"] if i.get("partly_sent")] and not j["counts"].get("partly_sent")
    assert not [n for n in w.c.get("/api/app/summary").json()["needs_you"] if n.get("partly_sent")]


# ============================================================ R2-N3: honest wording when nothing replaced the request
def test_n3_web_superseded_without_successor_says_closed(w):
    connect(w, "connect", "a@glow.example")
    aid = bound_book(w.tb)
    w.tb.config.services[:] = [s for s in w.tb.config.services if s.name != "Haircut"]
    r = _decide(w, aid)
    assert r.status_code == 409 and r.json()["error"] == "superseded", r.text
    assert r.json()["message"] == CLOSED_TEXT
    assert not [a for a in w.st.list_approvals() if a.supersedes == aid] and w.tb.mail.sent == []


def test_n3_web_superseded_with_successor_names_it(w):
    from test_approvals_p3 import set_price
    connect(w, "connect", "a@glow.example")
    aid = bound_book(w.tb)
    set_price(w.tb, "Haircut", w.tb.config.find_service("Haircut").price + 1000)
    _assert_replaced(w, _decide(w, aid), aid)


# ============================================================ R2-N1: a draft reject that loses the CAS says so
def test_n1_draft_reject_losing_to_apply_replies_already_approved(tmp_path):
    tb, ap = _draft_tb(tmp_path, "n1.db")
    real = tb.store.decide_approval_if_pending

    def apply_first(aid, decision, when, *a, **k):
        if decision == "rejected":
            assert _apply_cfg(tb, aid, "w-apply").status == "done"  # the apply wins just before the reject's CAS
        return real(aid, decision, when, *a, **k)
    tb.store.decide_approval_if_pending = apply_first
    out = "\n".join(owner_say(tb, f"{ap.id} 3"))
    assert "already approved" in out and f"Draft {ap.id} rejected" not in out, out
    assert len(tb.store.list_config_versions()) == 1 and tb.store.get_approval(ap.id).decision == "approved"
    assert tb.config.find_service("Braids") or tb.store.get_config() is not None


# ============================================================ R2-N2: a draft stranded between claim and save
@as_web_owner
def test_n2_resume_on_tap_applies_once(tmp_path):
    tb, ap = _draft_tb(tmp_path, "n2.db")
    tb.store.crash_at = ("save_config", "running")
    from fakes import Crash
    with pytest.raises(Crash):
        _apply_cfg(tb, ap.id, "w-1")
    assert tb.store.get_approval(ap.id).decision == "approved" and tb.store.list_config_versions() == []
    owner_say(tb, f"{ap.id} 1")
    assert len(tb.store.list_config_versions()) == 1
    assert [r for r in tb.store.audit_rows() if r.decision == "config_resumed"].__len__() == 1
    owner_say(tb, f"{ap.id} 1")  # observed: the onboarding path answers a repeat silently, it only audits "already approved"
    assert len(tb.store.list_config_versions()) == 1
    assert [r for r in tb.store.audit_rows() if r.decision == "config_ignored" and "already approved" in r.result]
    assert [r for r in tb.store.audit_rows() if r.decision == "config_resumed"].__len__() == 1


def _stranded(tmp_path, name="s.db", age=timedelta(minutes=11), decision="approved"):
    tb, ap = _draft_tb(tmp_path, name)
    if decision == "edited":
        tb.store.decide_approval(ap.id, "edited", NOW)
    else:
        assert tb.store.decide_approval_if_pending(ap.id, decision, NOW)
    tb.clock.set_now(NOW + age)
    return tb, ap.id


def _alerts(tb):
    return [a for a in tb.owner_fake.alerts if "approved but not applied" in a]


def _text(i):
    return f"Config draft #{i} was approved but not applied (interrupted). Reply '{i} 1' to finish applying it."


def test_n2_sweep_alerts_once_and_changes_nothing(tmp_path):
    tb, i = _stranded(tmp_path)
    before = (tb.store.get_approval(i).decision, tb.store.get_config(), len(tb.store.list_config_versions()))
    X.sweep_orphans(tb)
    assert _alerts(tb) == [_text(i)]
    assert tb.store.kv_get(f"draft_stranded_alerted:{i}")
    X.sweep_orphans(tb)
    assert len(_alerts(tb)) == 1
    assert (tb.store.get_approval(i).decision, tb.store.get_config(), len(tb.store.list_config_versions())) == before


def test_n2_sweep_younger_than_lease_is_silent(tmp_path):
    tb, i = _stranded(tmp_path, age=timedelta(minutes=5))
    X.sweep_orphans(tb)
    assert _alerts(tb) == [] and not tb.store.kv_get(f"draft_stranded_alerted:{i}")


def test_n2_sweep_applied_draft_is_silent(tmp_path):
    tb, ap = _draft_tb(tmp_path, "applied.db")
    with owner_scope(tb):  # only the owner step is scoped; the sweep runs as the scheduler (no proof)
        assert _apply_cfg(tb, ap.id, "w-1").status == "done"
    tb.clock.set_now(NOW + timedelta(minutes=30))
    X.sweep_orphans(tb)
    assert _alerts(tb) == []


def test_n2_sweep_ignores_pending_rejected_and_action_rows(tmp_path):
    tb, ap = _draft_tb(tmp_path, "ign.db")
    bound_book(tb)
    a = bound_book(tb)
    assert tb.store.decide_approval_if_pending(a, "approved", NOW)  # an approved ACTION row is not a draft
    tb.clock.set_now(NOW + timedelta(minutes=30))
    X.sweep_orphans(tb)  # draft still pending
    assert _alerts(tb) == []
    assert tb.store.decide_approval_if_pending(ap.id, "rejected", NOW)
    X.sweep_orphans(tb)
    assert _alerts(tb) == []


def test_n2_sweep_edited_draft_gets_no_alert(tmp_path):
    # "edited" on a config draft means "replaced by a newer draft": never claimed, so nothing is stranded (R3-B1)
    tb, i = _stranded(tmp_path, decision="edited")
    X.sweep_orphans(tb)
    X.sweep_orphans(tb)
    assert _alerts(tb) == [] and not tb.store.kv_get(f"draft_stranded_alerted:{i}")


def test_n2_sweep_while_paused_owner_alert_still_goes_out_once(tmp_path):
    # Observed, by design (contracts/actions.py: "alerts must reach the owner while paused"): an owner alert is not an
    # outgoing customer action, so pause does not hold it. The executor comment saying it "raises when paused" is stale.
    tb, i = _stranded(tmp_path)
    tb.store.set_paused(True)
    X.sweep_orphans(tb)
    assert _alerts(tb) == [_text(i)] and tb.store.kv_get(f"draft_stranded_alerted:{i}")
    tb.store.set_paused(False)
    X.sweep_orphans(tb)
    assert _alerts(tb) == [_text(i)] and tb.mail.sent == []


def test_n2_sweep_channel_raising_leaves_key_unset_and_retries(tmp_path):
    tb, i = _stranded(tmp_path)
    real = tb.owner_fake.send_to_owner

    def down(*a, **k):
        raise RuntimeError("twilio down")
    tb.owner_fake.send_to_owner = down
    X.sweep_orphans(tb)
    assert not tb.store.kv_get(f"draft_stranded_alerted:{i}") and _alerts(tb) == []
    tb.owner_fake.send_to_owner = real
    X.sweep_orphans(tb)
    assert _alerts(tb) == [_text(i)] and tb.store.kv_get(f"draft_stranded_alerted:{i}")


def test_n2_sweep_alert_queued_outside_24h_window_sets_the_key(tmp_path):
    from backoffice.contracts.config import ConfigExtraction, ServiceDraft
    from backoffice.contracts.tools import OwnerInbound
    from backoffice.onboarding import handle_owner_message, pending_draft
    ext = ConfigExtraction(services=[ServiceDraft(name="Braids", price=16000, duration_min=120, confidence=0.95)])
    tb, send, _ = make_twilio_toolbox({ConfigExtraction: ext}, set_window=False,
                                      store=FakeOutboxStore(str(tmp_path / "q.db")))
    handle_owner_message(OwnerInbound(message_id="w1", from_number=tb.config.trust.owner_whatsapp,
                                      body="Braids 16,000 for 2 hours", media=[], received_at=NOW), tb)
    ap = pending_draft(tb.store)
    assert tb.store.decide_approval_if_pending(ap.id, "approved", NOW)
    tb.clock.set_now(NOW + timedelta(minutes=11))
    sent_before = len(send.sent)
    X.sweep_orphans(tb)
    assert tb.store.kv_get(f"draft_stranded_alerted:{ap.id}") == "1"
    assert len(send.sent) == sent_before  # window closed: nothing went out, it was queued
    assert any("approved but not applied" in str(m) for m in tb.store.pending_owner_messages())


# ============================================================ R2-N4: failed recipients are named (max 5)
def test_n4_failed_recipients_listed_five_plus_more():
    emails = [f"c{i}@example.org" for i in range(8)]
    tb = mail_tb(emails, store=FakeOutboxStore(":memory:"))
    _, pend = preview(tb)
    real, ok = tb.mail.send, []

    def one_works(to, *a, **k):
        if not ok:
            ok.append(to)
        if to != ok[0]:
            raise RuntimeError("smtp down")
        return real(to, *a, **k)
    tb.mail.send = one_works
    out = "\n".join(owner_say(tb, f"{pend[0].id} 1"))
    line = next(ln for ln in out.splitlines() if "Not sent to" in ln)
    assert len(re.findall(r"c\d@example\.org", line)) == 5 and "+2 more" in line, out
    assert len(tb.mail.sent) == 1


# ============================================================ R2-N5: the guard survives python -O
def test_n5_question_verdict_act_raises_value_error():
    with pytest.raises(ValueError):
        X.question_verdict("x", action="act")
    with pytest.raises(ValueError):
        X.question_verdict("x", action="ask_owner")
    assert X.question_verdict("x").action == "clarify"
