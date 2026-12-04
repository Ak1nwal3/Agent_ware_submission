from datetime import datetime, timezone
from types import SimpleNamespace as NS

from backoffice.contracts.db import Thread
from backoffice.monitor import views
from backoffice.store.sqlite import SqliteStore


def test_clarify_count_roundtrip_and_old_row(tmp_path):
    st = SqliteStore(str(tmp_path / "t.db"))
    t = Thread(gmail_thread_id="g1", last_activity=datetime(2026, 1, 1, tzinfo=timezone.utc), clarify_count=2)
    st.upsert_thread(t)
    assert st.get_thread("g1").clarify_count == 2
    # an old JSON blob without the field reads 0
    st._db.execute("UPDATE threads SET data=json_remove(data,'$.clarify_count')")
    st._db.commit()
    assert SqliteStore(str(tmp_path / "t.db")).get_thread("g1").clarify_count == 0


def test_part_text(monkeypatch):
    import backoffice.core.approvals as ap
    ap_ = NS(kind="action")
    for part, want in ((0, ""), (1, "Part 2 of this email.")):
        monkeypatch.setattr(ap, "load_bound", lambda a, p=part: NS(part=p))
        assert views._part_text(ap_) == want
    assert views._part_text(NS(kind="config_draft")) == ""


def test_approval_item_shows_part_2_for_a_real_hashed_part_1_card():
    from fakes import NOW, TZ, booking_item, make_toolbox
    from backoffice.contracts.actions import ApprovedAction, bind
    from backoffice.contracts.db import Approval
    tb = make_toolbox()
    aa = ApprovedAction(proposed="none", type="unclear", reply_to="ada@example.org", thread_id="t1", message_id="m1",
                        subject="Booking", part=1)
    j, h = bind(aa)
    ap = tb.store.get_approval(tb.store.add_approval(Approval(
        action_proposed="x", reason="asks for a discount", payload={}, input_id="m1", created_at=NOW,
        action_json=j, action_hash=h)))
    item = views.approval_item(ap, tb.config)
    assert "Part 2 of this email." in item["reason"] and "asks for a discount" in item["reason"]
    aa0 = aa.model_copy(update={"part": 0})  # a part-0 card renders as before
    j0, h0 = bind(aa0)
    ap0 = tb.store.get_approval(tb.store.add_approval(Approval(
        action_proposed="x", reason="r0", payload={}, input_id="m2", created_at=NOW, action_json=j0, action_hash=h0)))
    assert "Part" not in views.approval_item(ap0, tb.config)["reason"]
