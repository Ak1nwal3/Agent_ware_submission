"""M4 criteria 7-8: stop on "no" only inside a chase, no reply, and never chased again.

`declined` is LLM output; the pipeline only acts on it when the thread was already chased (or has a
sent quote). Outside a chase the same classification takes the normal path (owner), and a miss can
cost at most the remaining follow-up.
"""
import pytest
from datetime import timedelta

from fakes import (NOW, FakeClock, make_toolbox, seed_client, seed_quote, seed_thread,
                   suppress_owner_reports)

from backoffice.contracts.llm_steps import Classification
from backoffice.contracts.pipeline import InboundItem
from backoffice.core.pipeline import process_input
from backoffice.scheduler.jobs import run_due
from backoffice.store.sqlite import SqliteStore


def decline_script(declined: bool = True, typ: str = "question") -> dict:
    return {Classification: Classification(type=typ, confidence=0.9, declined=declined,
                                           reason="customer refuses the offer" if declined else "not a refusal")}


def hard_request_tb(typ: str):
    """A chased thread (follow-ups + sent quote) whose new mail is a real request, not a refusal."""
    tb = make_toolbox(decline_script(True, typ))
    cid = seed_client(tb.store)
    t = seed_thread(tb.store, "g-no", cid, last_activity=NOW - timedelta(days=4), follow_ups_sent=1)
    q = seed_quote(tb.store, cid, thread_id=t.id, sent_at=NOW - timedelta(days=5))
    return tb, t, q


def inbound(id="m-no", thread_id="g-no", body="No thanks, not interested.") -> InboundItem:
    return InboundItem(id=id, source="email", sender="ada@example.org", subject="Re: your message",
                       body_text=body, received_at=NOW, thread_id=thread_id)


def chased_tb(thread_id="g-no", follow_ups_sent=1, with_quote=True, declined=True):
    tb = make_toolbox(decline_script(declined))
    cid = seed_client(tb.store)
    t = seed_thread(tb.store, thread_id, cid, last_activity=NOW - timedelta(days=4),
                    follow_ups_sent=follow_ups_sent)
    q = seed_quote(tb.store, cid, thread_id=t.id, sent_at=NOW - timedelta(days=5)) if with_quote else None
    return tb, t, q


def test_declined_in_a_chased_thread_stops_it_and_declines_the_quote_without_a_reply():
    tb, t, q = chased_tb()
    it = inbound()
    res = process_input(it, tb)

    assert res.act.outcome == "ignored"
    assert tb.mail.sent == []                       # no reply to the customer
    assert it.id in tb.mail.read                    # handled: marked read
    th = tb.store.get_thread("g-no")
    assert th.client_said_no is True and th.status == "stopped"
    assert tb.store.list_quotes()[0].status == "declined"
    assert [r.decision for r in tb.store.audit_rows(it.id)].count("client_said_no") == 1
    assert res.owner_alert is None                  # nothing sent anywhere


def test_sent_quote_alone_counts_as_chase_context():
    tb, t, q = chased_tb(follow_ups_sent=0, with_quote=True)
    assert process_input(inbound(), tb).act.outcome == "ignored"
    assert tb.store.get_thread("g-no").status == "stopped"
    assert tb.store.list_quotes()[0].status == "declined"


@pytest.mark.parametrize("typ", ["cancel", "complaint"])
def test_declined_never_swallows_a_hard_request_type(typ):
    """A classifier that sets both `declined` and cancel/complaint must not stop chasing:
    the real request keeps its normal owner/holding path and the quote stays live."""
    tb, t, q = hard_request_tb(typ)
    it = inbound("m-hard", "g-no",
                 "No thanks. Please cancel my appointment." if typ == "cancel"
                 else "No thanks, I want to complain about the last visit.")
    res = process_input(it, tb)

    assert res.act.outcome == "asked_owner"          # normal handling, not the stop path
    th = tb.store.get_thread("g-no")
    assert th.client_said_no is False and th.status == "waiting_owner"
    assert tb.store.list_quotes()[0].status == "sent"
    assert [r.decision for r in tb.store.audit_rows(it.id)].count("client_said_no") == 0


def test_the_same_declined_on_a_fresh_thread_takes_the_normal_path():
    tb = make_toolbox(decline_script(True))
    cid = seed_client(tb.store)
    seed_thread(tb.store, "g-fresh", cid, last_activity=NOW - timedelta(days=1))
    it = inbound("m-fresh", "g-fresh", "No thanks, but what are your prices?")

    res = process_input(it, tb)
    assert res.act.outcome == "asked_owner"          # normal handling: owner decides
    th = tb.store.get_thread("g-fresh")
    assert th.status == "waiting_owner" and th.client_said_no is False
    assert tb.mail.sent == []
    assert [r.decision for r in tb.store.audit_rows("m-fresh")].count("client_said_no") == 0


def test_declined_false_with_no_problem_never_stops_a_chased_thread():
    tb, t, q = chased_tb(declined=False)
    it = inbound("m-ok", "g-no", "No problem, Tuesday works for me.")
    res = process_input(it, tb)

    assert res.act.outcome == "asked_owner"
    th = tb.store.get_thread("g-no")
    assert th.client_said_no is False and th.status == "waiting_owner"
    assert tb.store.list_quotes()[0].status == "sent"
    assert tb.mail.sent == []


def test_a_declined_thread_and_quote_are_never_chased_again_even_after_a_restart(tmp_path):
    path = tmp_path / "backoffice.db"
    store = SqliteStore(str(path))
    tb = make_toolbox(decline_script(True), store=store, clock=FakeClock(NOW))
    cid = seed_client(store)
    t = seed_thread(store, "g-no2", cid, last_activity=NOW - timedelta(days=4),
                    follow_ups_sent=1)
    seed_quote(store, cid, thread_id=t.id, sent_at=NOW - timedelta(days=5))
    assert process_input(inbound("m-stop", "g-no2"), tb).act.outcome == "ignored"

    later = NOW + timedelta(days=4)  # a due time for both chasers
    reopened = SqliteStore(str(path))
    tb2 = make_toolbox(store=reopened, clock=FakeClock(later))
    suppress_owner_reports(reopened, later)
    assert run_due(tb2) == []
    assert tb2.mail.sent == []
    assert reopened.get_thread("g-no2").status == "stopped"
    assert reopened.list_quotes()[0].status == "declined"
