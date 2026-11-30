"""Owner menu: greeting / commands / pending. Read-only, no LLM, no draft. Fakes only. Rules 9, 10, 13."""
from __future__ import annotations

import itertools
from datetime import datetime, timedelta

import pytest
from fakes import NOW, OWNER, make_app_client, make_toolbox, make_twilio_toolbox, owner_form, pending_booking_approval, post_signed

from backoffice.contracts.config import ConfigExtraction, ServiceDraft
from backoffice.contracts.db import Approval
from backoffice.contracts.llm_steps import OwnerIntent
from backoffice.contracts.tools import MediaItem, OwnerInbound
from backoffice.core.owner_commands import handle_owner_message as owner_cmd

_ids = itertools.count(1)
JPG = b"\xff\xd8\xff\xe0" + b"jpeg-bytes" * 8


def say(tb, text, media=None, from_number=None):
    n = len(tb.owner_fake.alerts)
    owner_cmd(OwnerInbound(message_id=f"u{next(_ids)}", from_number=from_number or OWNER, body=text,
                           media=media or [], received_at=NOW), tb)
    return tb.owner_fake.alerts[n:]


def decisions(tb):
    return [r.decision for r in tb.store.audit_rows()]


def add(tb, kind="action", summary="x", created=None, **payload):
    if kind == "action":
        payload = {"sender": "ada@example.org", "type": "booking", "flags": [], **payload}
    return tb.store.add_approval(Approval(kind=kind, action_proposed=summary, payload=payload, reason="t",
                                          created_at=created or tb.clock.now()))


@pytest.mark.parametrize("w", ["pending", "Tasks", "ONGOING!", "task"])
def test_pending_aliases_list_task(w):
    tb = make_toolbox()
    aid = pending_booking_approval(tb)
    out = say(tb, w)
    assert len(out) == 1 and "*Task 1 of 1*" in out[0] and f"*#{aid}*" in out[0]
    assert "Reply *yes*, *no*" in out[0] and "*skip*" in out[0]
    assert "owner_pending" in decisions(tb) and tb.fake_llm.seen == []


def test_pending_empty():
    tb = make_toolbox()
    out = say(tb, "pending")
    assert len(out) == 1 and "Nothing is waiting on you." in out[0]


def test_two_approvals_oldest_first_with_options():
    tb = make_toolbox()
    new = add(tb, created=NOW)
    old = add(tb, created=NOW - timedelta(hours=3), sender="old@example.org")
    out = say(tb, "pending")  # one card at a time, oldest first
    assert len(out) == 1 and "*Task 1 of 2*" in out[0] and f"*#{old}*" in out[0] and f"*#{new}*" not in out[0]
    nxt = say(tb, "skip")
    assert len(nxt) == 1 and "*Task 2 of 2*" in nxt[0] and f"*#{new}*" in nxt[0]


def test_kind_labels_plain_words():
    tb = make_toolbox()
    add(tb, kind="config_draft", summary="Add service Braids 15000\nmore", draft_id=1)
    c = add(tb, type="complaint")
    r = add(tb, type="refund")
    s = add(tb, picked_slot=True)
    u = add(tb, flags=["unknown_item"], service="Tattoo")
    m = say(tb, "pending")[0]
    for _ in range(4):
        m += " | " + say(tb, "skip")[0]  # walk all five cards
    assert "setup draft" in m and "Add service Braids 15000" in m and "more" not in m
    assert f"*#{c}* - complaint" in m and f"*#{r}* - refund" in m
    assert f"*#{s}* - slot picked" in m and f"*#{u}* - unknown item" in m and "not on your price list" in m


def test_hostile_text_stripped_and_price_from_config():
    tb = make_toolbox()
    add(tb, sender="*evil*_x_@e.example", service="Cornrows", price=1, claimed_price=1)
    m = say(tb, "pending")[0]
    assert "*evil" not in m and "_x_" not in m and "evilx@e.example" in m
    assert "NGN 8,000" in m and "NGN 1 " not in m and "claimed" not in m


def test_long_list_splits_without_cutting_blocks():
    tb = make_toolbox()
    ids = [add(tb, created=NOW - timedelta(minutes=i), sender=f"c{i}@example.org") for i in range(30)]
    out = say(tb, "pending")
    for _ in range(29):
        out += say(tb, "skip")
    assert len(out) == 30 and all(len(p) <= 1200 for p in out)  # one whole card per message
    for k, p in enumerate(out, 1):
        assert f"*Task {k} of 30*" in p and p.count("*Who:*") == p.count("*Waiting since:*") == 1
    for i in ids:
        assert sum(f"*#{i}*" in p for p in out) == 1


def test_audit_rows_for_all_three():
    tb = make_toolbox()
    for t in ("hi", "commands", "pending"):
        say(tb, t)
    assert {"owner_greeting", "owner_commands_list", "owner_pending"} <= set(decisions(tb))


@pytest.mark.parametrize("t", ["hi", "menu", "pending"])
def test_no_llm_no_draft(t):
    tb = make_toolbox({ConfigExtraction: ConfigExtraction(services=[ServiceDraft(name="B", price=1)])})
    say(tb, t)
    assert tb.fake_llm.seen == [] and tb.store.list_approvals() == []


def test_media_with_hi_goes_to_onboarding():
    tb = make_toolbox({ConfigExtraction: ConfigExtraction(
        services=[ServiceDraft(name="Braids", price=16000, duration_min=120)])})
    out = say(tb, "hi", media=[MediaItem(content_type="image/jpeg", data=JPG)])
    assert any("Draft" in o for o in out) and tb.fake_llm.seen_images


def test_non_owner_gets_nothing(monkeypatch):
    tb, send, _ = make_twilio_toolbox()
    c = make_app_client(tb, monkeypatch)
    for t in ("hi", "pending", "commands"):
        post_signed(c, owner_form(t, from_="whatsapp:+2349999999999"))
    assert send.sent == [] and not {"owner_greeting", "owner_pending", "owner_commands_list"} & set(decisions(tb))


def test_existing_commands_still_work():
    tb = make_toolbox()
    a, b = pending_booking_approval(tb), pending_booking_approval(tb)
    say(tb, f"{a} 1")
    say(tb, f"{b} 3")
    assert tb.store.get_approval(a).decision == "approved" and tb.store.get_approval(b).decision == "rejected"
    say(tb, "pause")
    assert tb.store.is_paused()
    say(tb, "resume")
    assert not tb.store.is_paused()
    assert "Glow Studio Lagos" in say(tb, "profile")[0]
    assert say(tb, "undo")  # replies, never raises


@pytest.mark.parametrize("t", ["open 9 to 6 on Sunday", "help me add braids 15000", "tasks: braids 15k",
                               "hi, add retouch 5000"])
def test_setup_text_with_menu_words_reaches_onboarding(t):
    tb = make_toolbox({ConfigExtraction: ConfigExtraction(services=[ServiceDraft(name="B", price=1)]),
                       OwnerIntent: OwnerIntent(kind="setup_change", confidence=0.9)})
    out = say(tb, t)
    assert any(s is OwnerIntent for s, _ in tb.fake_llm.seen)  # not an exact menu word: the router decides
    assert any(s is ConfigExtraction for s, _ in tb.fake_llm.seen)
    assert not any("Nothing is waiting on you." in o for o in out)
    assert not {"owner_pending", "owner_commands_list", "owner_greeting"} & set(decisions(tb))


def test_bare_open_is_not_pending_list():
    tb = make_toolbox()
    pending_booking_approval(tb)
    say(tb, "open")
    assert "owner_pending" not in decisions(tb)


def test_pending_order_uses_real_datetimes():
    from datetime import timezone
    tb = make_toolbox()
    # 10:00+05:00 == 05:00Z (earlier); 08:00Z is later, though its string sorts before "10:00+05:00"
    early = add(tb, created=datetime(2026, 1, 1, 10, 0, tzinfo=timezone(timedelta(hours=5))), sender="early@example.org")
    late = add(tb, created=datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc), sender="late@example.org")
    m = say(tb, "pending")[0]
    assert f"*#{early}*" in m and f"*#{late}*" not in m  # the real-earlier one is task 1
