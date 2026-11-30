"""M4 merged onto M2d/M3: replay guard, menus, routing, acts_alone, stale reminder write, store dedupe, focus."""
import inspect
import itertools
from datetime import timedelta
from pathlib import Path

from fakes import NOW, make_toolbox, pending_booking_approval, seed_booking, seed_client, seed_thread

from backoffice.contracts.tools import OwnerInbound
from backoffice.core import owner_commands, owner_mail, proactive
from backoffice.core import owner_text as OT
from backoffice.core.owner_commands import handle_owner_message

_ids = itertools.count(1)


def say(tb, text, mid=None):
    n = len(tb.owner_fake.alerts)
    handle_owner_message(OwnerInbound(message_id=mid or f"SMw{next(_ids)}", from_number=tb.config.trust.owner_whatsapp,
                                      body=text, received_at=NOW), tb)
    return tb.owner_fake.alerts[n:]


def test_replayed_sid_sends_one_owner_message_and_one_sheets_row():
    for cmd, n_msgs in (("summary", 1), ("report", 1), ("today", 1)):
        tb = make_toolbox()
        seed_booking(tb.store, seed_client(tb.store), start=NOW + timedelta(hours=3))
        say(tb, cmd, mid="SMdup")
        say(tb, cmd, mid="SMdup")
        assert len(tb.owner_fake.alerts) == n_msgs, cmd
        assert len(tb.tool_calls("sheets.append_row")) == (1 if cmd == "report" else 0), cmd


def test_menus_mention_the_reports():
    tb = make_toolbox()
    for text in (OT.commands(), OT.greeting(tb.config)):
        low = text.lower()
        assert "today" in low and "summary" in low and "report" in low


def test_today_is_not_pending_and_skips_the_intent_router():
    assert not owner_commands._PENDING.match("today")
    tb = make_toolbox()
    out = say(tb, "today")
    assert out and tb.fake_llm.seen == []


def _no_alone_cfg(tb):
    al = [a for a in tb.config.autonomy.acts_alone if a not in ("reminder", "follow_up")]
    tb.config = tb.config.model_copy(update={"autonomy": tb.config.autonomy.model_copy(update={"acts_alone": al})})


def test_reminder_not_in_acts_alone_is_skipped_and_audited():
    tb = make_toolbox()
    _no_alone_cfg(tb)
    b = seed_booking(tb.store, seed_client(tb.store), start=NOW + timedelta(hours=3))
    res = proactive.send_appointment_reminder(tb, b)
    assert res.outcome == "ignored" and tb.mail.sent == [] and not tb.tool_calls("gmail.send")
    assert [r.decision for r in tb.store.audit_rows(f"job:reminder:{b.id}")] == ["job_reminder_skipped"]


def test_followup_not_in_acts_alone_is_skipped_and_audited():
    tb = make_toolbox()
    _no_alone_cfg(tb)
    cid = seed_client(tb.store)
    t = seed_thread(tb.store, "g1", cid, last_activity=NOW - timedelta(days=10))
    res = proactive.send_followup(tb, t)
    assert res.outcome == "ignored" and tb.mail.sent == []
    assert "job_followup_skipped" in [r.decision for r in tb.store.audit_rows(f"job:followup:thread:{t.id}")]
    assert all(c[0] != "gmail.send" for c in tb.calls)


def test_reminder_flag_write_respects_a_cancel_after_the_tick_read():
    tb = make_toolbox()
    cid = seed_client(tb.store)
    stale = seed_booking(tb.store, cid, start=NOW + timedelta(hours=3))
    ok = seed_booking(tb.store, cid, start=NOW + timedelta(hours=5))
    cancelled = stale.model_copy(update={"status": "cancelled"})  # webhook thread cancels after the tick read
    tb.store.update_booking(cancelled)
    proactive._set_reminder_sent(tb, stale)  # the tick still holds status="confirmed"
    proactive._set_reminder_sent(tb, ok)
    rows = {b.id: b for b in tb.store.bookings_between(NOW, NOW + timedelta(days=1))}
    assert rows[stale.id].status == "cancelled" and rows[stale.id].reminder_sent is False
    assert rows[ok.id].status == "confirmed" and rows[ok.id].reminder_sent is True


def test_single_list_threads_and_owner_mail_skips_declined_clients():
    root = Path(__file__).resolve().parents[1] / "src" / "backoffice"
    for f in ("contracts/db.py", "store/sqlite.py"):
        assert (root / f).read_text(encoding="utf-8").count("def list_threads") == 1, f
    assert "status" in inspect.signature(type(make_toolbox().store).list_threads).parameters
    tb = make_toolbox()
    yes = seed_client(tb.store, "yes@example.org", "Yes")
    no = seed_client(tb.store, "no@example.org", "No")
    seed_thread(tb.store, "g-no", no, status="stopped", client_said_no=True)
    seed_thread(tb.store, "g-yes", yes)
    assert owner_mail._recipients(tb, None) == ["yes@example.org"]
    assert len(tb.store.list_threads()) == 2 and len(tb.store.list_threads("stopped")) == 1


def test_focus_mode_and_daily_summary_coexist():
    tb = make_toolbox()
    aid = pending_booking_approval(tb)
    summ = say(tb, "summary")
    assert f"#{aid}" not in summ[0]
    card = say(tb, "pending")
    assert f"#{aid}" in card[0]
    say(tb, "yes")
    assert tb.store.get_approval(aid).decision == "approved" and len(tb.mail.sent) == 1
