"""exec-p5 review round 1 fixes (docs/reviews/exec-p5.md): B1-B4, NIT 2-9, and the unfocused voice follow-up. Fakes only."""
from __future__ import annotations

from datetime import datetime, timedelta

import httpx
import openai
import pytest
from fakes import (NOW, TZ, FakeLLM, booking_item, booking_script, make_toolbox, pending_booking_approval, seed_booking,
                   seed_client)
from test_p5_email import SAT, _clarify_ask, booking, prices, run, tb_for
from test_p5_owner import (ADA, VOICE, ConfigExtraction, OwnerIntent, OwnerIntents, ext, intents, it, say, sunday,
                           tb_with, upcoming)
from test_p5_tools import FINAL, FakeClient, call, hybrid_tb, msg, tool_specs

from backoffice.contracts.db import Thread
from backoffice.contracts.llm_steps import Ask, Classification, Extraction
from backoffice.contracts.tools import CalendarEvent
from backoffice.core import owner_focus, read_tools
from backoffice.core.openai_client import OpenAILLM
from backoffice.core.owner_intent import route_many
from backoffice.core.pipeline import process_input
from backoffice.onboarding.apply import current_config


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL", "test-model")


def audits(tb, prefix, input_id=None):
    return [r for r in tb.store.audit_rows(input_id) if r.decision.startswith(prefix)]


# ============================================================ B1 voice never edits the blocklist
def test_b1_voice_block_leaves_blocklist_alone_and_typed_block_works():
    tb = make_toolbox(transcript="block spam@x.com")
    before = list(current_config(tb).blocklist)
    out = say(tb, "", VOICE)
    assert list(current_config(tb).blocklist) == before and len(out) == 1
    assert "type" in out[0].lower() and "spam@x.com" not in str(current_config(tb).blocklist)
    say(tb, "block spam@x.com")
    assert "spam@x.com" in current_config(tb).blocklist


# ============================================================ B2 multi-ask in a reschedule thread
def test_b2_multi_ask_in_a_reschedule_thread_gives_one_owner_card_and_no_move():
    tb = tb_for([booking(), Ask(type="unclear", summary="add a unicorn ride")])
    b = upcoming(tb)
    tb.store.upsert_thread(Thread(gmail_thread_id="t-m1", last_activity=NOW, offered_booking_id=b.id,
                                  offered_slots=[SAT], offered_service="Cornrows"))
    run(tb)
    assert tb.tool_calls("calendar.move_event") == [] and tb.tool_calls("calendar.create_event") == []
    assert [m for m in tb.mail.sent if "moved" in m["subject"].lower() or "booked" in m["subject"].lower()] == []
    assert len(tb.store.list_approvals("pending")) == 1
    assert tb.store.get_booking(b.id).status == "confirmed"


def test_b2_plain_multi_ask_email_is_unaffected():
    tb = tb_for([booking(), prices()])
    run(tb)
    assert len(tb.mail.sent) == 1 and tb.store.list_approvals() == [] and len(tb.tool_calls("calendar.create_event")) == 1


# ============================================================ B3 exact names, ids only if typed
def two_adas(tb):
    return upcoming(tb), upcoming(tb, "ada.obi@example.org", "Ada Obi", hours=48, event="ev2")


def test_b3_ann_does_not_match_joanna():
    tb = tb_with(it("cancel_booking", client="Ann"))
    b = upcoming(tb, "joanna@example.org", "Joanna")
    out = say(tb, "cancel Ann")
    assert tb.store.get_booking(b.id).status == "confirmed" and tb.mail.sent == []
    assert tb.tool_calls("calendar.cancel_event") == [] and out and "Cancelled" not in out[0]


def test_b3_router_booking_id_not_in_the_text_is_not_used():
    tb = tb_with(it("cancel_booking", booking_id=2))
    b1, b2 = two_adas(tb)
    out = say(tb, "cancel the late one")
    assert {tb.store.get_booking(b.id).status for b in (b1, b2)} == {"confirmed"} and tb.mail.sent == [] and out


def test_b3_router_approval_id_not_in_the_text_is_not_used():
    tb = tb_with(it("approve_or_reject", approval_id=1, task_action="approve"))
    aid = pending_booking_approval(tb)
    say(tb, "yes please do the booking")
    assert tb.store.get_approval(aid).decision == "pending" and tb.mail.sent == []


def test_b3_typed_booking_id_works():
    tb2 = tb_with(it("cancel_booking", booking_id=12))
    cid = seed_client(tb2.store, "z@example.org", "Zed")
    for _ in range(11):
        seed_booking(tb2.store, cid, start=NOW - timedelta(days=9), status="cancelled")
    target = upcoming(tb2)
    assert target.id == 12
    say(tb2, "cancel booking 12")
    assert tb2.store.get_booking(12).status == "cancelled" and [m["to"] for m in tb2.mail.sent] == [ADA]


def test_b3_two_adas_or_no_match_give_a_list_and_nothing_happens():
    tb = tb_with(it("cancel_booking", client="Ada"))
    b1, b2 = two_adas(tb)
    out = say(tb, "cancel Ada")
    assert "Which one?" in out[0] and "1." in out[0] and tb.mail.sent == []
    assert {tb.store.get_booking(b.id).status for b in (b1, b2)} == {"confirmed"}
    tb.fake_llm.script[OwnerIntents] = intents(it("cancel_booking", client="Nobody"))
    out = say(tb, "cancel Nobody")
    assert "can't find" in out[0] and tb.mail.sent == []


@pytest.mark.parametrize("name,which", [("Ada Obi", 1), ("Obi", 1), ("ada obi", 1)])
def test_b3_full_name_and_one_word_each_match_one(name, which):
    tb = tb_with(it("cancel_booking", client=name))
    b1, b2 = two_adas(tb)
    say(tb, f"cancel {name}")
    assert tb.store.get_booking(b2.id).status == "cancelled" and tb.store.get_booking(b1.id).status == "confirmed"
    assert [m["to"] for m in tb.mail.sent] == ["ada.obi@example.org"]


# ============================================================ B4 the tool specs are strict for the real SDK
def test_b4_tool_specs_pass_the_sdk_strict_check():
    from openai.lib._parsing._completions import validate_input_tools
    seen = {}

    class Capture(FakeClient):
        def _parse(self, **kw):
            seen.update(kw)
            return super()._parse(**kw)
    OpenAILLM(Capture(msg(content=FINAL))).complete_with_tools("s", "u", Extraction, tool_specs(), lambda n, a: "")
    assert seen["tools"] and all(t["function"]["strict"] is True for t in seen["tools"])
    validate_input_tools(seen["tools"])  # raises ValueError for a non-strict function tool


# ============================================================ NIT 2 only API errors retry and fall back
def api_err():
    return openai.APIConnectionError(request=httpx.Request("POST", "http://x"))


@pytest.mark.parametrize("bad", [ValueError("x"), msg(content="not json")], ids=["value_error", "bad_json"])
def test_nit2_value_error_and_bad_json_give_unclear_one_call_no_fallback(bad):
    c = FakeClient(bad)
    e = OpenAILLM(c).complete_with_tools("s", "u", Extraction, tool_specs(), lambda n, a: "")
    assert c.n == 1 and "extraction unavailable" in e.issues and not any(i.startswith("llm_error") for i in e.issues)
    tb = hybrid_tb(FakeClient(bad))
    process_input(booking_item(), tb)
    assert audits(tb, "read_tools_fallback") == [] and [s for s, _ in tb.fake_llm.seen if s is Extraction] == []


def test_nit2_api_connection_error_retries_once_and_falls_back():
    c = FakeClient(api_err())
    e = OpenAILLM(c).complete_with_tools("s", "u", Extraction, tool_specs(), lambda n, a: "")
    assert c.n == 2 and any(i.startswith("llm_error: APIConnectionError") for i in e.issues)
    tb = hybrid_tb(FakeClient(api_err()))
    process_input(booking_item(), tb)
    assert audits(tb, "read_tools_fallback") and len([s for s, _ in tb.fake_llm.seen if s is Extraction]) == 1


# ============================================================ NIT 3 a low-confidence leftover is silent
def test_nit3_low_confidence_leftover_next_to_a_clear_intent_is_silent():
    low = OwnerIntent(kind="add_note", confidence=0.2, text="shaky")
    tb = tb_with(it("add_note", text="solid note"), low)
    got, cut = route_many(tb, "x")
    assert [i.text for i in got] == ["solid note"] and cut == 0
    out = "\n".join(say(tb, "note solid note and something else"))  # one intent: the doc-created notice is its own message
    assert "Saved to your Notes" in out and "did not do" not in out
    assert sum(len(d["entries"]) for d in tb.docs_fake.docs.values()) == 1


# ============================================================ NIT 4/5 thread status and clarify_count
def test_nit4_acting_plus_clarify_leaves_the_thread_waiting_on_the_client():
    tb = tb_for([prices(), _clarify_ask()])
    run(tb)
    assert len(tb.mail.sent) == 1 and tb.store.get_thread("t-m1").status == "waiting_client"


def test_nit5_clarify_count_resets_after_a_booking():
    tb = make_toolbox(booking_script())
    tb.store.upsert_thread(Thread(gmail_thread_id="t-m1", last_activity=NOW, clarify_count=2))
    process_input(booking_item(), tb)
    assert len(tb.tool_calls("calendar.create_event")) == 1 and tb.store.get_thread("t-m1").clarify_count == 0
    tb = tb_for([booking(), prices()])  # same through the multi path
    tb.store.upsert_thread(Thread(gmail_thread_id="t-m1", last_activity=NOW, clarify_count=1))
    run(tb)
    assert len(tb.tool_calls("calendar.create_event")) == 1 and tb.store.get_thread("t-m1").clarify_count == 0


# ============================================================ NIT 6 taken time + question: one mail, fresh times
def test_nit6_taken_slot_plus_price_question_one_mail_with_price_and_fresh_times():
    tb = tb_for([booking(), prices()])
    tb.cal.busy.append((SAT, SAT + timedelta(hours=2)))
    run(tb)
    price = f"{tb.config.find_service('Braids').price:,.0f}"
    assert len(tb.mail.sent) == 1 and price in tb.mail.sent[0]["body"]
    assert tb.tool_calls("calendar.create_event") == [] and tb.store.list_approvals() == []
    th = tb.store.get_thread("t-m1")
    assert th.offered_slots and tb.store.kv_get("offer_kind:t-m1") == "taken"


# ============================================================ NIT 7 a raising read tool is audited
def test_nit7_raising_read_tool_writes_an_error_audit_row():
    tb = make_toolbox()
    item = booking_item()
    _, run_tool = read_tools.build(tb, item, 0, [])
    with pytest.raises(ValueError):
        run_tool("free_slots", {"day": "not-a-day", "service": "Haircut"})
    rows = audits(tb, "read_tool:free_slots", "m1")
    assert len(rows) == 1 and "error" in rows[0].result


# ============================================================ NIT 8 moving by less than the duration
def test_nit8_move_a_booking_15_minutes_later_is_accepted():
    tue10 = datetime(2026, 12, 1, 10, 0, tzinfo=TZ)
    tb = tb_with(it("reschedule_booking", client="Ada", new_start=datetime(2026, 12, 1, 10, 15)))
    cid = seed_client(tb.store, ADA, "Ada")
    b = seed_booking(tb.store, cid, start=tue10)  # 45 min
    tb.cal.events["ev1"] = CalendarEvent(title="Haircut", start=b.start, end=b.end)
    b.calendar_event_id = "ev1"
    tb.store.update_booking(b)
    out = say(tb, "move ada to 10:15")
    assert len(tb.mail.sent) == 1 and tb.store.get_booking(b.id).status == "moved" and "Moved" in out[0]


# ============================================================ NIT 9 voice yes applies a focused draft, says what it heard
def test_nit9_voice_yes_with_a_focused_draft_applies_it_and_says_heard():
    tb = tb_with(it("setup_change"), script={ConfigExtraction: ext(("Braids", 16000))}, transcript="yes")
    say(tb, "Braids are now 16,000")
    owner_focus.set_focus(tb, tb.store.list_approvals("pending")[0].id)
    out = say(tb, "", VOICE)
    assert tb.store.get_config() is not None and tb.store.get_config().find_service("Braids").price == 16000
    assert any("Heard" in t for t in out)


# ============================================================ reviewer gap: unfocused voice follow-up
def test_unfocused_photo_draft_then_voice_follow_up_gives_one_merged_pending_draft():
    from backoffice.contracts.tools import MediaItem
    tb = make_toolbox({OwnerIntents: intents(it("setup_change")), ConfigExtraction: [ext(("Braids", 16000)), sunday()]},
                      transcript="also open Sundays 10 to 2")
    say(tb, "", [MediaItem(content_type="image/jpeg", data=b"\xff\xd8\xff\xe0" + b"x" * 40)])
    assert owner_focus.focus_id(tb.store) is None
    before = tb.store.get_config()
    say(tb, "", VOICE)
    drafts = [a for a in tb.store.list_approvals() if a.kind == "config_draft"]
    pend = [a for a in drafts if a.decision == "pending"]
    assert len(pend) == 1 and len(drafts) == 2 and "Braids" in pend[0].action_proposed and "Sun" in pend[0].action_proposed
    assert [a.decision for a in drafts if a is not pend[0]] == ["edited"] and tb.store.get_config() == before


# ============================================================ round 3: ids only when typed as ids; numbered replies; no leak
def world(tb, n):
    """Ada = booking 1; Bob's upcoming booking = id n; the ids in between are cancelled fillers."""
    upcoming(tb)
    cid = seed_client(tb.store, "z@example.org", "Zed")
    for _ in range(n - 2):
        seed_booking(tb.store, cid, start=NOW - timedelta(days=9), status="cancelled")
    bob = upcoming(tb, "bob@example.org", "Bob", hours=48, event="evB")
    assert bob.id == n
    return bob


def st(tb, bid):
    return tb.store.get_booking(bid).status


@pytest.mark.parametrize("text,kind,kw,n", [
    ("cancel Ada's 3pm", "cancel_booking", {}, 3),
    ("move Ada to 12:00", "reschedule_booking", {"new_start": datetime(2026, 12, 1, 14, 0)}, 12),
    ("cancel 3.30", "cancel_booking", {}, 3),
])
def test_r3_a_time_is_never_taken_as_an_id(text, kind, kw, n):
    tb = tb_with(it(kind, client="Ada", booking_id=n, **kw))
    bob = world(tb, n)
    say(tb, text)
    assert st(tb, bob.id) == "confirmed" and st(tb, 1) in ("cancelled", "moved")
    assert [m["to"] for m in tb.mail.sent] == [ADA]


def fill_cards(tb, n, **last):
    for _ in range(n - 1):
        aid = pending_booking_approval(tb)
        assert tb.store.decide_approval_if_pending(aid, "rejected", NOW)
    assert pending_booking_approval(tb, **last) == n


def test_r3_same_id_on_two_intent_kinds_is_refused_for_both_but_ada_resolves_by_name():
    tb = tb_with(it("approve_or_reject", approval_id=12, task_action="approve"),
                 it("cancel_booking", booking_id=12, client="Ada"))
    bob = world(tb, 12)
    fill_cards(tb, 12)
    out = "\n".join(say(tb, "approve 12 and cancel Ada"))
    assert tb.store.get_approval(12).decision == "pending" and "Which one?" in out and "#12" in out
    assert st(tb, bob.id) == "confirmed" and st(tb, 1) == "cancelled"
    assert [m["to"] for m in tb.mail.sent] == [ADA]


def test_r3_approve_12_and_cancel_ada_with_no_booking_id_approves_the_card_and_cancels_by_name():
    tb = tb_with(it("approve_or_reject", approval_id=12, task_action="approve"), it("cancel_booking", client="Ada"))
    bob = world(tb, 12)
    fill_cards(tb, 12)
    say(tb, "approve 12 and cancel Ada")
    assert tb.store.get_approval(12).decision == "approved"
    assert st(tb, bob.id) == "confirmed" and st(tb, 1) == "cancelled"


@pytest.mark.parametrize("text", ["cancel booking 12", "cancel booking #12.", "cancel 12"])
def test_r3_typed_ids_work(text):
    tb = tb_with(it("cancel_booking", booking_id=12))
    bob = world(tb, 12)
    say(tb, text)
    assert st(tb, bob.id) == "cancelled" and st(tb, 1) == "confirmed" and [m["to"] for m in tb.mail.sent] == ["bob@example.org"]


def test_r3_typed_booking_id_of_someone_else_than_the_named_client_acts_on_nothing():
    tb = tb_with(it("cancel_booking", booking_id=12, client="Ada"))
    bob = world(tb, 12)
    out = say(tb, "cancel booking 12")
    assert "Which one?" in out[0] and "not Ada's" in out[0]
    assert st(tb, bob.id) == "confirmed" and st(tb, 1) == "confirmed" and tb.mail.sent == []


def test_r3_typed_card_id_that_is_not_the_named_clients_approves_nothing():
    tb = tb_with(it("approve_or_reject", approval_id=12, client="Ada", task_action="approve"))
    fill_cards(tb, 12, sender="bob@example.org", client_name="Bob")
    out = say(tb, "approve task 12")
    assert "Which one?" in out[0] and "#12" in out[0] and tb.store.get_approval(12).decision == "pending"
    assert tb.mail.sent == []


@pytest.mark.parametrize("word,decision", [("1", "approved"), ("3", "rejected")])
def test_r3_numbered_replies_still_decide(word, decision):
    tb = make_toolbox()
    fill_cards(tb, 12)
    say(tb, f"12 {word}")
    assert tb.store.get_approval(12).decision == decision


def test_r3_one_clear_plus_two_unclear_runs_silently():
    tb = tb_with(it("add_note", text="solid"), OwnerIntent.unclear(), OwnerIntent(kind="add_note", confidence=0.1, text="x"))
    out = "\n".join(say(tb, "note solid, and uh"))
    assert "Saved to your Notes" in out and "did not do" not in out


def test_r3_five_clear_intents_run_three_and_say_two_more_not_done():
    tb = tb_with(*[it("add_note", text=f"note number {i}") for i in range(5)])
    out = say(tb, "five notes")
    assert len(out) == 1 and "did not do 2 more" in out[0]
    assert sum(len(d["entries"]) for d in tb.docs_fake.docs.values()) == 3


def test_r3_siblings_do_not_leak_into_the_next_message():
    tb = tb_with(it("approve_or_reject", approval_id=12, task_action="approve"), it("cancel_booking", booking_id=12, client="Ada"))
    bob = world(tb, 12)
    fill_cards(tb, 12)
    say(tb, "approve 12 and cancel Ada")
    tb.fake_llm.script[OwnerIntents] = intents(it("cancel_booking", booking_id=12))
    say(tb, "cancel booking 12")
    assert st(tb, bob.id) == "cancelled"


# ============================================================ R3-B1: an id must be written as an id, not as a date or time
@pytest.mark.parametrize("text,n", [
    ("cancel 12th", 12), ("cancel 12th Dec booking", 12), ("move 3 p.m. slot", 3), ("cancel 3 o'clock", 3),
    ("cancel 3 oclock", 3), ("number 5,000", 5), ("cancel 12-1pm", 12), ("cancel Ada's 3pm", 3), ("move Ada to 12:00", 12)])
def test_r3b1_typed_refuses_dates_and_times(text, n):
    from backoffice.core.owner_bookings import _typed
    assert _typed(n, text) is False


@pytest.mark.parametrize("text,n", [
    ("booking 12", 12), ("cancel #12", 12), ("booking 12.", 12), ("reschedule 12 to friday", 12), ("no. 12", 12),
    ("cancel 12", 12)])
def test_r3b1_typed_accepts_real_ids(text, n):
    from backoffice.core.owner_bookings import _typed
    assert _typed(n, text) is True


def test_r3b1_cancel_12th_with_a_router_id_and_no_client_cancels_nothing():
    tb = tb_with(it("cancel_booking", booking_id=12))
    bob = world(tb, 12)
    say(tb, "cancel 12th")
    assert st(tb, bob.id) == "confirmed" and st(tb, 1) == "confirmed" and tb.mail.sent == []
    assert tb.tool_calls("calendar.cancel_event") == []
