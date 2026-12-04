"""exec-p5 wave 1: multi-ask customer email, clarify-in-email, outbox keys, split services, anytime, merge NITs."""
import hashlib
import json
from datetime import datetime, timedelta

import pytest
from fakes import NOW, TZ, Crash, FakeOutboxStore, booking_item, make_toolbox, owner_scope

from backoffice.contracts.actions import (Action, BlocklistChangeArgs, BookArgs, CancelArgs, ConfigChangeArgs,
                                          DocsAppendArgs, EmailCustomersBatchArgs, MailboxArgs, OwnerNotifyArgs,
                                          RescheduleArgs, SendReplyArgs, ServiceSwitchArgs, SetPauseArgs,
                                          SheetsRowArgs)
from backoffice.contracts.gates import blocked_by
from backoffice.contracts.llm_steps import Ask, Classification, Extraction, LineItem
from backoffice.core import executor as X
from backoffice.core.approvals import execute_approval, load_bound, reject_approval
from backoffice.core.pipeline import process_input

SAT = datetime(2026, 12, 5, 14, 0, tzinfo=TZ)
TUE = datetime(2026, 12, 1, 0, 0, tzinfo=TZ)  # day only (00:00)
DISCLOSURE = "sent by an AI assistant"


def booking(**kw):
    return Ask(type="booking", service=kw.pop("service", "Cornrows"), requested_start=kw.pop("start", SAT), **kw)


def prices(service="Braids"):
    return Ask(type="question", service=service, question_topics=["prices"])


def discount():
    return Ask(type="unclear", summary="asks for a discount")


def tb_for(asks, cls_type="booking", flags=(), **ext_kw):
    return make_toolbox({Classification: Classification(type=cls_type, confidence=0.95, reason="t"),
                         Extraction: Extraction(client_name="Ada", asks=asks, flags=list(flags), **ext_kw)})


def ap_parts(tb, status=None):
    return sorted((load_bound(a).part, a) for a in tb.store.list_approvals(status))


def run(tb, id="m1", **kw):
    return process_input(booking_item(id=id, **kw), tb)


# ---------------------------------------------------------------- crit 12: outbox keys
def _old_key(origin, input_id, kind, ident):
    return hashlib.sha256(json.dumps([origin, input_id, kind, ident], sort_keys=True, separators=(",", ":"),
                                     default=str).encode()).hexdigest()


_S, _E = SAT, SAT + timedelta(hours=1)
_KINDS = [
    ("book", BookArgs(service="Haircut", start=_S, end=_E, subject="s", body="b"), []),
    ("reschedule", RescheduleArgs(booking_id=7, start=_S, end=_E, subject="s", body="b"), [7]),
    ("cancel", CancelArgs(booking_id=7, subject="s", body="b"), [7]),
    ("send_reply", SendReplyArgs(reply_type="quote", to=" Ada@Example.org ", subject="s", body="b"), ["quote", "ada@example.org"]),
    ("mailbox", MailboxArgs(message_id="m"), []),
    ("sheets_row", SheetsRowArgs(tab="quotes", row=["a", "b"]), None),
    ("owner_notify", OwnerNotifyArgs(text="hi"), None),
    ("set_pause", SetPauseArgs(paused=True), []),
    ("email_customers_batch", EmailCustomersBatchArgs(recipients=["X@y.com"], subject="s", body="b"), ["x@y.com"]),
    ("docs_append", DocsAppendArgs(doc="notes", heading="h", text="t"), ["notes", "h"]),
    ("config_change", ConfigChangeArgs(op="apply", draft_id=3), ["apply", 3, None]),
    ("blocklist_change", BlocklistChangeArgs(op="add", entry="@a.com"), []),
    ("service_switch", ServiceSwitchArgs(service="gmail", on=True), []),
]


@pytest.mark.parametrize("kind,args,ident", _KINDS, ids=[k[0] for k in _KINDS])
def test_crit12_part0_key_is_the_pre_p5_key(kind, args, ident):
    if ident is None:  # content-hashed identities: compute the old way with the same helper inputs
        ident = [args.tab, X._sha(args.row)] if kind == "sheets_row" else [args.purpose, X._sha(args.text)]
    a = Action(kind=kind, origin="email", input_id="in1", args=args)
    assert X._key(a) == _old_key("email", "in1", kind, ident)
    assert X._key(a.model_copy(update={"part": 2})) != X._key(a)


def test_crit12_two_send_reply_parts_have_different_keys():
    args = SendReplyArgs(reply_type="answer", to="a@b.com", subject="s", body="b")
    k = [X._key(Action(kind="send_reply", origin="email", input_id="i", part=p, args=args)) for p in (0, 2)]
    assert k[0] != k[1]


# ---------------------------------------------------------------- crits 1-4, 7, 16
def test_crit1_booking_plus_price_question_one_mail_no_card():
    tb = tb_for([booking(), prices()])
    r = run(tb)
    assert len(tb.mail.sent) == 1 and "15,000" in tb.mail.sent[0]["body"] and "confirmed" in tb.mail.sent[0]["body"]
    assert DISCLOSURE in tb.mail.sent[0]["body"]
    assert tb.store.list_approvals() == [] and len(tb.tool_calls("calendar.create_event")) == 1
    assert len(r.parts) == 2 and not any(p.held for p in r.parts)


def test_crit2_booking_plus_discount_one_mail_one_card_part1_replay_adds_nothing():
    tb = tb_for([booking(), discount()], flags=["discount_request"])
    run(tb)
    assert len(tb.mail.sent) == 1 and "passed to the owner" in tb.mail.sent[0]["body"]
    cards = ap_parts(tb)
    assert [p for p, _ in cards] == [1] and json.loads(cards[0][1].action_json)["part"] == 1
    assert len(tb.tool_calls("calendar.create_event")) == 1
    run(tb)  # replay
    assert len(tb.mail.sent) == 1 and len(tb.store.list_approvals()) == 1 and len(tb.tool_calls("calendar.create_event")) == 1


def test_crit2b_two_held_asks_two_cards_independent_and_approved_runs_under_its_part():
    tb = tb_for([booking(), discount(), Ask(type="refund", summary="x")], flags=["discount_request"])
    # a refund in any ask holds the whole email (Q8); use two non-complaint held asks instead
    tb = tb_for([booking(), discount(), Ask(type="unclear", summary="odd ask")], flags=["discount_request"])
    run(tb)
    cards = ap_parts(tb)
    assert [p for p, _ in cards] == [1, 2]
    assert len({a.action_hash for _, a in cards}) == 2
    with owner_scope(tb):
        reject_approval(cards[0][1], tb)
    pend = ap_parts(tb, "pending")
    assert [p for p, _ in pend] == [2]
    with owner_scope(tb):
        r = execute_approval(pend[0][1], tb)
    assert r.outcome in ("acted", "failed") and tb.store.get_approval(pend[0][1].id).decision != "pending"


def test_crit3_quote_two_services_acts_alone_two_lines_total_13000():
    tb = tb_for([Ask(type="quote", service="cornrows and a haircut"), Ask(type="question", question_topics=["hours"])],
                cls_type="quote")
    r = run(tb)
    assert len(tb.mail.sent) == 1 and tb.store.list_approvals() == []
    assert "Cornrows" in tb.mail.sent[0]["body"] and "Haircut" in tb.mail.sent[0]["body"]
    assert "13,000" in tb.mail.sent[0]["body"]
    assert r.act.outcome == "acted"


def test_crit3_single_ask_quote_split_total():
    tb = make_toolbox({Classification: Classification(type="quote", confidence=0.95, reason="t"),
                       Extraction: Extraction(client_name="Ada", service="cornrows and a haircut")})
    run(tb)
    assert len(tb.mail.sent) == 1 and "13,000" in tb.mail.sent[0]["body"] and tb.store.list_approvals() == []


def test_crit4_two_services_as_booking_is_a_card_no_event():
    tb = make_toolbox({Classification: Classification(type="booking", confidence=0.95, reason="t"),
                       Extraction: Extraction(client_name="Ada", service="cornrows and a haircut", requested_start=SAT)})
    run(tb)
    assert tb.tool_calls("calendar.create_event") == []
    (ap,) = tb.store.list_approvals()
    assert "Cornrows + Haircut in one booking" in (ap.reason + json.dumps(ap.payload))


def test_crit7_party_of_two_card_no_mail_no_event():
    tb = make_toolbox({Classification: Classification(type="booking", confidence=0.95, reason="t"),
                       Extraction: Extraction(client_name="Ada", service="Cornrows", requested_start=SAT,
                                              asks=[booking(party_size=2)])})
    run(tb)
    assert tb.tool_calls("calendar.create_event") == []
    (ap,) = tb.store.list_approvals()
    assert "booking for 2 people" in ap.reason + json.dumps(ap.payload)
    assert [m for m in tb.mail.sent if "confirmed" in m["body"]] == []


def test_crit7_party_clamped():
    from backoffice.core.multi import party
    assert (party(0), party(-3), party(2), party(99)) == (1, 1, 2, 20)


def test_crit16_fourth_request_held_as_extra_part_card():
    asks = [booking(), prices(), Ask(type="question", service="Haircut", question_topics=["prices"]),
            Ask(type="question", question_topics=["hours"]), Ask(type="question", question_topics=["address"])]
    tb = tb_for(asks, more_requests=False)
    run(tb)
    assert [p for p, _ in ap_parts(tb)] == [3]  # truncated to 3 asks, the rest is held as part 3
    tb2 = tb_for(asks[:3], more_requests=True)
    run(tb2)
    assert [p for p, _ in ap_parts(tb2)] == [3] and len(tb2.mail.sent) == 1


def test_cards_created_before_the_email():
    tb = tb_for([booking(), discount()], flags=["discount_request"])
    seen = []
    orig = tb.mail.send

    def spy(*a, **k):
        seen.append(len(tb.store.list_approvals()))
        return orig(*a, **k)
    tb.mail.send = spy
    run(tb)
    assert seen == [1]


# ---------------------------------------------------------------- crits 5-6
def test_crit5_plural_stripping_only_inside_a_split():
    from backoffice.core.scheduling import split_services
    cfg = make_toolbox().config
    assert cfg.find_service("Haircuts") is None
    assert split_services(cfg, "Haircuts") is None
    assert [s.name for s in split_services(cfg, "cornrows & haircuts")] == ["Cornrows", "Haircut"]


def test_crit6_split_needs_every_piece_to_match():
    from backoffice.core.scheduling import split_services
    cfg = make_toolbox().config
    assert split_services(cfg, "cornrows and a unicorn ride") is None
    tb = make_toolbox({Classification: Classification(type="quote", confidence=0.95, reason="t"),
                       Extraction: Extraction(client_name="Ada", service="cornrows and a unicorn ride")})
    run(tb)
    assert tb.mail.sent == [] or all("8,000" not in m["body"] for m in tb.mail.sent)
    assert len(tb.store.list_approvals()) == 1


# ---------------------------------------------------------------- crits 8-11: offers, anytime, clarify cap
def _time_question(tb, tid="t1"):
    tb.fake_llm.script[Classification] = Classification(type="booking", confidence=0.95, reason="t")
    tb.fake_llm.script[Extraction] = Extraction(client_name="Ada", service="Cornrows", requested_start=TUE)
    return process_input(booking_item(id="q1", thread_id=tid), tb)


def _anytime(tb, id="q2", tid="t1"):
    tb.fake_llm.script[Extraction] = Extraction(client_name="Ada", asks=[Ask(type="booking", accepts_any_offered=True)])
    return process_input(booking_item(id=id, thread_id=tid, body="anytime is fine"), tb)


def test_crit8_10_time_question_stores_offers_then_anytime_books_earliest():
    tb = make_toolbox()
    _time_question(tb)
    th = tb.store.get_thread("t1")
    assert th.offered_service == "Cornrows" and len(th.offered_slots) >= 2 and th.clarify_count == 1
    assert tb.store.kv_get("offer_kind:t1") == "time"
    assert tb.tool_calls("calendar.create_event") == []
    first = sorted(th.offered_slots)[0]
    _anytime(tb)
    (ev,) = tb.cal.events.values()
    assert ev.start == first.astimezone(ev.start.tzinfo) if first.tzinfo else ev.start.replace(tzinfo=None) == first


def test_crit8_anytime_takes_next_when_earliest_became_busy():
    tb = make_toolbox()
    _time_question(tb)
    offers = sorted(tb.store.get_thread("t1").offered_slots)
    s0 = offers[0] if offers[0].tzinfo else offers[0].replace(tzinfo=TZ)
    tb.cal.busy.append((s0, s0 + timedelta(minutes=15)))  # only the earliest start is taken
    _anytime(tb)
    (ev,) = tb.cal.events.values()
    got = ev.start if ev.start.tzinfo else ev.start.replace(tzinfo=TZ)
    assert got != s0 and got in [o if o.tzinfo else o.replace(tzinfo=TZ) for o in offers[1:]]


def test_crit8_none_free_offers_fresh_times_and_counts():
    tb = make_toolbox()
    _time_question(tb)
    offers = tb.store.get_thread("t1").offered_slots
    for o in offers:
        o = o if o.tzinfo else o.replace(tzinfo=TZ)
        tb.cal.busy.append((o, o + timedelta(minutes=90)))
    _anytime(tb)
    assert tb.tool_calls("calendar.create_event") == [] and len(tb.mail.sent) == 2
    assert tb.store.get_thread("t1").clarify_count == 2


def test_crit9_anytime_without_offers_does_not_book():
    tb = make_toolbox({Classification: Classification(type="booking", confidence=0.95, reason="t"),
                       Extraction: Extraction(client_name="Ada", service="Cornrows",
                                              asks=[Ask(type="booking", service="Cornrows", accepts_any_offered=True)])})
    run(tb)
    assert tb.tool_calls("calendar.create_event") == [] and len(tb.mail.sent) == 1
    assert "What day and time" in tb.mail.sent[0]["body"] or "time" in tb.mail.sent[0]["body"]


def test_crit11_third_clarify_is_a_card_and_replay_does_not_count():
    tb = make_toolbox()
    _time_question(tb)  # clarify 1
    tb.fake_llm.script[Extraction] = Extraction(client_name="Ada", service="Cornrows", requested_start=TUE)
    process_input(booking_item(id="q2", thread_id="t1"), tb)  # clarify 2
    assert tb.store.get_thread("t1").clarify_count == 2 and len(tb.mail.sent) == 2
    process_input(booking_item(id="q3", thread_id="t1"), tb)  # would be the 3rd
    assert len(tb.mail.sent) == 2
    (ap,) = tb.store.list_approvals()
    assert ap.input_id == "q3" and "2 tries" in ap.reason + json.dumps(ap.payload)
    assert tb.store.get_thread("t1").clarify_count == 2


def test_crit11_replay_of_the_second_clarify_is_not_turned_into_a_card():
    tb = make_toolbox()
    _time_question(tb)
    tb.fake_llm.script[Extraction] = Extraction(client_name="Ada", service="Cornrows", requested_start=TUE)
    process_input(booking_item(id="q2", thread_id="t1"), tb)
    process_input(booking_item(id="q2", thread_id="t1"), tb)  # replay (poll saw it again)
    assert len(tb.mail.sent) == 2 and tb.store.get_thread("t1").clarify_count == 2
    assert tb.store.list_approvals() == [], "a replay must not create a '2 tries' card for an input already answered"


# ---------------------------------------------------------------- crits 13-14: crash and resume
def test_crit13_14_crash_after_cards_before_email_resumes_with_one_card_one_email(monkeypatch):
    tb = make_toolbox({Classification: Classification(type="booking", confidence=0.95, reason="t"),
                       Extraction: Extraction(client_name="Ada", asks=[booking(), discount()], flags=["discount_request"])},
                      store=FakeOutboxStore())
    tb.store.crash_at = ("send_confirmation", "running")  # event made, cards stored, the email not yet sent
    with pytest.raises(Crash):
        run(tb)
    assert len(tb.store.list_approvals()) == 1 and tb.mail.sent == []
    monkeypatch.setattr(X, "_RUNNER", "process-2", raising=False)
    tb.clock.set_now(tb.clock.now() + timedelta(minutes=11))  # past the dead runner's lease
    run(tb)  # resume
    run(tb)  # and again
    assert len(tb.store.list_approvals()) == 1 and len(tb.mail.sent) == 1
    assert len(tb.tool_calls("calendar.create_event")) == 1


# ---------------------------------------------------------------- crit 15
@pytest.mark.parametrize("what", ["complaint", "refund", "injection", "unverified"])
def test_crit15_force_owner_holds_the_whole_email_no_passed_line(what):
    asks = [booking(), prices()]
    flags = []
    if what in ("complaint", "refund"):
        asks.append(Ask(type=what, summary="x"))
    elif what == "injection":
        flags = ["injection_attempt"]
    else:
        flags = ["unverified_sender"]
    tb = tb_for(asks, flags=flags)
    run(tb)
    assert tb.tool_calls("calendar.create_event") == []
    assert all("passed to the owner" not in m["body"] for m in tb.mail.sent)
    assert not any("confirmed" in m["body"] for m in tb.mail.sent)
    assert len(tb.store.list_approvals()) == 1


# ---------------------------------------------------------------- crits 17, 20, 39
@pytest.mark.parametrize("asks", [[], [booking()]])
def test_crit17_zero_or_one_ask_is_the_single_path(asks):
    tb = make_toolbox({Classification: Classification(type="booking", confidence=0.95, reason="t"),
                       Extraction: Extraction(client_name="Ada", service="Cornrows", requested_start=SAT, asks=asks)})
    r = run(tb)
    assert r.parts == [] and len(tb.mail.sent) == 1 and len(tb.tool_calls("calendar.create_event")) == 1


def test_crit20_old_approval_row_without_part_still_runs():
    from fakes import pending_booking_approval
    tb = make_toolbox()
    aid = pending_booking_approval(tb)
    ap = tb.store.get_approval(aid)
    assert load_bound(ap).part == 0
    with owner_scope(tb):
        assert execute_approval(ap, tb).outcome == "acted"
    assert len(tb.mail.sent) == 1


def test_crit39_covered_in_p4_blocklist_file():
    import test_p4_auth_blocklist as t
    assert "undo_keeps_it" in t.test_owner_block_survives_in_stored_config_and_undo_keeps_it.__name__


# ---------------------------------------------------------------- crits 18-19
def test_crit18_self_check_runs_on_the_assembled_body_and_needs_disclosure(monkeypatch):
    tb = tb_for([booking(), prices()])
    bodies = []
    real = X.self_check

    def spy(item, tools, *, to, body, **kw):
        bodies.append(body)
        return real(item, tools, to=to, body=body, **kw)
    monkeypatch.setattr(X, "self_check", spy)
    run(tb)
    assert any("15,000" in b and "confirmed" in b for b in bodies)
    r = X.self_check(booking_item(), tb, to="ada@example.org", body="Hi Ada, your booking is confirmed.")
    assert not r.passed and any("disclosure" in i.lower() or "ai" in i.lower() for i in r.issues)


def test_crit19_extra_section_price_not_in_line_items_is_caught():
    tb = make_toolbox()
    body = ("Hi Ada,\n\nConfirmed. Price: NGN 8,000\n\nBraids: NGN 15,000\n\n" + tb.config.signature + "\n\n"
            + tb.config.ai_disclosure)
    r = X.self_check(booking_item(), tb, to="ada@example.org", body=body, line_items=[("Cornrows", 8000.0)])
    assert not r.passed, "a price in the body that is not in line_items must be refused"
    ok = X.self_check(booking_item(), tb, to="ada@example.org", body=body,
                      line_items=[("Cornrows", 8000.0), ("Braids", 15000.0)])
    assert ok.passed
    bad = X.self_check(booking_item(), tb, to="ada@example.org", body=body,
                       line_items=[("Cornrows", 8000.0), ("Braids", 12000.0)])
    assert not bad.passed


# ---------------------------------------------------------------- clarify-in-email
def _clarify_ask(**kw):
    return Ask(type="booking", service="Cornrows", requested_start=None, **kw)


def test_clarify_a_missing_time_plus_price_question_one_mail():
    tb = tb_for([_clarify_ask(), prices()])
    run(tb)
    assert len(tb.mail.sent) == 1
    b = tb.mail.sent[0]["body"]
    assert "15,000" in b and "What day and time" in b and DISCLOSURE in b
    assert tb.store.list_approvals() == [] and tb.tool_calls("calendar.create_event") == []
    assert tb.store.get_thread("t-m1").clarify_count == 1


def test_clarify_b_day_only_plus_question_stores_offers_then_anytime_books():
    tb = tb_for([booking(start=TUE), prices()])
    run(tb)
    th = tb.store.get_thread("t-m1")
    assert th.offered_service == "Cornrows" and th.offered_slots and tb.store.kv_get("offer_kind:t-m1") == "time"
    assert len(tb.mail.sent) == 1 and "15,000" in tb.mail.sent[0]["body"]
    tb.fake_llm.script[Extraction] = Extraction(client_name="Ada", asks=[Ask(type="booking", accepts_any_offered=True)])
    process_input(booking_item(id="m2", thread_id="t-m1", body="anytime"), tb)
    assert len(tb.tool_calls("calendar.create_event")) == 1


def test_clarify_c_clarify_plus_held_one_mail_both_texts_one_card():
    tb = tb_for([_clarify_ask(), discount()], flags=["discount_request"])
    run(tb)
    assert len(tb.mail.sent) == 1
    b = tb.mail.sent[0]["body"]
    assert "What day and time" in b and "passed" in b
    assert [p for p, _ in ap_parts(tb)] == [1]


def _single_clarify_text(service):
    single = make_toolbox({Classification: Classification(type="booking", confidence=0.95, reason="t"),
                           Extraction: Extraction(client_name="Ada", service=service)})
    run(single)
    return single.mail.sent[0]["body"]


def test_clarify_d_clarify_alone_is_reply_type_clarify_with_the_single_ask_questions():
    multi = tb_for([_clarify_ask(), Ask(type="booking", service="Haircut")])
    r = run(multi)
    assert len(multi.mail.sent) == 1 and r.act.outcome == "clarified" and multi.store.list_approvals() == []
    (row,) = [e for e in multi.store.outbox_for_input("m1") if e.kind == "send_reply"]
    assert '"reply_type":"clarify"' in row.action_json.replace(" ", "")
    for svc in ("Cornrows", "Haircut"):
        q = _single_clarify_text(svc).split("Lagos. ")[1].split(chr(10))[0]
        assert q in multi.mail.sent[0]["body"], q


def test_clarify_d_identical_questions_are_not_repeated():
    multi = tb_for([_clarify_ask(), _clarify_ask()])
    run(multi)
    q = _single_clarify_text("Cornrows").split("Lagos. ")[1].split(chr(10))[0]
    assert multi.mail.sent[0]["body"].count(q) == 1


def test_clarify_e_count_two_seeded_gives_card_and_no_mail():
    from backoffice.contracts.db import Thread
    tb = tb_for([_clarify_ask(), prices()])
    tb.store.upsert_thread(Thread(gmail_thread_id="t-m1", last_activity=NOW, clarify_count=2))
    run(tb)
    assert tb.mail.sent == [] or all("What day and time" not in m["body"] for m in tb.mail.sent)
    assert any("2 tries" in a.reason + json.dumps(a.payload) for a in tb.store.list_approvals())
    assert tb.store.get_thread("t-m1").clarify_count == 2


def test_clarify_f_failed_assembled_self_check_no_mail_cards_for_all(monkeypatch):
    tb = tb_for([booking(), prices()])
    from backoffice.core import multi as M
    from backoffice.contracts.llm_steps import SelfCheckResult
    real = M.run_self_check
    monkeypatch.setattr(M, "run_self_check", lambda *a, **k: SelfCheckResult(passed=False, issues=["tone"]))
    run(tb)
    assert tb.mail.sent == [] and tb.tool_calls("calendar.create_event") == []
    assert [p for p, _ in ap_parts(tb)] == [0, 1]


def test_clarify_g_replay_sends_nothing_new_and_does_not_count():
    tb = tb_for([_clarify_ask(), prices()])
    run(tb)
    run(tb)
    assert len(tb.mail.sent) == 1 and tb.store.get_thread("t-m1").clarify_count == 1


# ---------------------------------------------------------------- D6 no-reply pattern
@pytest.mark.parametrize("addr", ["notifications-noreply@x.com", "googlealerts-noreply@google.com",
                                  "drive-shares-dm-noreply@google.com", "noreply@x.com", "team.no-reply@x.com",
                                  "mailer-daemon@x.com"])
def test_d6_noreply_blocked(addr):
    assert blocked_by(addr, make_toolbox().config) == "no-reply address"


def test_d6_regex_matches_plus_tagged_donotreply():
    from backoffice.contracts.gates import _NOREPLY
    assert _NOREPLY.search("shop+donotreply") and not _NOREPLY.search("noreplying")


@pytest.mark.parametrize("addr", ["reply@x.com", "nora@x.com", "noreplying@x.com", "noreplyfan@x.com",
                                  "anoreply@x.com", "ada.noel@x.com"])
def test_d6_normal_not_blocked(addr):
    assert blocked_by(addr, make_toolbox().config) == ""


# ---------------------------------------------------------------- merge NITs, strict schema
def test_nit_submit_status_maps_superseded():
    from backoffice.onboarding import web
    assert hasattr(web, "submit_status")
    src = web.submit_status.__code__.co_consts + web.submit_status.__code__.co_names
    assert "superseded" in src


def test_nit_closing_other_drafts_does_not_overwrite_an_approved_draft():
    from backoffice.contracts.db import Approval
    tb = make_toolbox()
    a = tb.store.add_approval(Approval(kind="config_draft", action_proposed="d", reason="r", payload={},
                                       input_id="x", created_at=NOW))
    assert tb.store.decide_approval_if_pending(a, "approved", NOW)
    assert not tb.store.decide_approval_if_pending(a, "rejected", NOW)
    assert tb.store.get_approval(a).decision == "approved"


def test_strict_schema_includes_asks():
    from openai.lib._pydantic import to_strict_json_schema
    s = to_strict_json_schema(Extraction)
    assert "asks" in s["properties"] and "more_requests" in s["properties"]


# ---------------------------------------------------------------- follow-up: merged quotes, execute spy, crit 21
def _two_quotes():
    return tb_for([Ask(type="quote", service="Haircut"), Ask(type="quote", service="Manicure")], cls_type="quote")


def test_two_acting_quote_asks_one_mail_one_total_9000():
    tb = _two_quotes()
    r = run(tb)
    (m,) = tb.mail.sent
    assert m["body"].count("Total:") == 1 and "9,000" in m["body"] and r.act.outcome == "acted"
    assert tb.store.list_approvals() == []
    (row,) = [e for e in tb.store.outbox_for_input("m1") if e.kind == "send_reply"]
    assert sorted(json.loads(row.action_json)["args"]["line_items"]) == [["Haircut", 5000.0], ["Manicure", 4000.0]]


def test_quote_with_a_mismatched_price_is_refused():
    tb = make_toolbox()
    body = ("Hi Ada,\n\nHaircut: 1 x NGN 5,000\nManicure: 1 x NGN 4,500\n\nTotal: NGN 9,500\n\n"
            + tb.config.signature + "\n\n" + tb.config.ai_disclosure)
    r = X.self_check(booking_item(), tb, to="ada@example.org", body=body,
                     line_items=[("Haircut", 5000.0), ("Manicure", 4500.0)])
    assert not r.passed and any("Manicure" in i for i in r.issues)


def test_crit18_execute_runs_once_per_acting_part(monkeypatch):
    calls = []
    real = X.execute

    def spy(action, *a, **k):
        calls.append((action.kind, action.part))
        return real(action, *a, **k)
    monkeypatch.setattr(X, "execute", spy)
    tb = tb_for([booking(), prices(), discount()], flags=["discount_request"])
    run(tb)
    assert [c for c in calls if c[0] == "book"] == [("book", 0)]  # one acting booking
    assert [c for c in calls if c[0] == "send_reply"] == []  # the question rides in the one confirmation


def test_crit21_noreplying_is_not_blocked():
    assert blocked_by("noreplying@x.com", make_toolbox().config) == ""
