from datetime import timedelta

from fakes import NOW, load_cfg

from backoffice.contracts.config import ConfigVersion
from backoffice.contracts.db import Approval, AuditRow, Booking, Client, Document, OwnerQueuedMessage, Quote, Thread
from backoffice.store.sqlite import SqliteStore


def test_roundtrips_and_reopen(tmp_path):
    p = str(tmp_path / "s.db")
    s = SqliteStore(p)
    aid = s.add_approval(Approval(action_proposed="a", reason="r", created_at=NOW, input_id="i"))
    s.decide_approval(aid, "approved", NOW)
    cid = s.upsert_client(Client(email="A@x.org"))
    assert s.upsert_client(Client(email="a@x.org", name="n")) == cid
    s.upsert_thread(Thread(gmail_thread_id="t", last_activity=NOW))
    s.upsert_thread(Thread(gmail_thread_id="t", last_activity=NOW, follow_ups_sent=1))
    s.add_booking(Booking(client_id=cid, service="Haircut", start=NOW, end=NOW + timedelta(hours=1)))
    qid = s.upsert_quote(Quote(client_id=cid, items=[], total=1.0))
    s.add_document(Document(type="invoice", vendor="v", amount=1, date="2026-01-01"))
    s.add_config_version(ConfigVersion(created_at=NOW, before={}, after={"a": 1}))
    mid = s.queue_owner_message(OwnerQueuedMessage(body="hi", created_at=NOW))
    s.set_paused(True)
    s.set_last_owner_message_at(NOW)
    s.record_email_sent(NOW)
    s.append_audit(AuditRow(time=NOW, input_id="i", input="in", decision="d", reason="r", flags=["hidden_text"]))
    s2 = SqliteStore(p)  # reopen
    assert s2.get_approval(aid).decision == "approved" and s2.list_approvals("pending") == []
    assert s2.get_thread("t").follow_ups_sent == 1 and qid
    assert len(s2.bookings_between(NOW - timedelta(hours=1), NOW + timedelta(hours=1))) == 1
    assert s2.bookings_between(NOW + timedelta(hours=1), NOW + timedelta(hours=2)) == []
    assert s2.is_paused() and s2.last_owner_message_at() == NOW
    assert s2.emails_sent_since(NOW - timedelta(hours=1)) == 1 and s2.emails_sent_since(NOW + timedelta(seconds=1)) == 0
    assert [m.id for m in s2.pending_owner_messages()] == [mid]
    s2.mark_owner_message_delivered(mid, NOW)
    assert s2.pending_owner_messages() == []
    assert s2.audit_rows("i")[0].flags == ["hidden_text"] and s2.audit_rows("nope") == []
    assert len(s2.list_config_versions()) == 1
    s2.set_paused(False)
    assert not SqliteStore(p).is_paused()  # no caching across handles


# ---- M2
def test_m2_approvals_queue_window_roundtrip_cross_thread(tmp_path):
    import threading
    from datetime import datetime, timezone
    from backoffice.contracts.db import Approval, OwnerQueuedMessage
    from backoffice.store.sqlite import SqliteStore
    st = SqliteStore(str(tmp_path / "t.db"))
    now = datetime(2026, 11, 30, 8, tzinfo=timezone.utc)
    aid = st.add_approval(Approval(action_proposed="a", reason="r", payload={"k": 1}, created_at=now))
    errs = []

    def work():
        try:
            st.decide_approval(aid, "approved", now)
            st.queue_owner_message(OwnerQueuedMessage(body="b", created_at=now))
        except Exception as e:  # pragma: no cover
            errs.append(e)
    t = threading.Thread(target=work)
    t.start()
    t.join()
    assert not errs and st.get_approval(aid).decision == "approved" and st.list_approvals("pending") == []
    ids = [st.queue_owner_message(OwnerQueuedMessage(body=x, created_at=now)) for x in "xy"]
    assert [m.body for m in st.pending_owner_messages()] == ["b", "x", "y"]
    st.mark_owner_message_delivered(ids[0], now)
    assert [m.body for m in st.pending_owner_messages()] == ["b", "y"]
    assert st.last_owner_message_at() is None
    st.set_last_owner_message_at(now)
    assert st.last_owner_message_at() == now


def test_owner_whatsapp_env_override(monkeypatch):
    from backoffice.store.config_loader import load_config
    monkeypatch.setenv("OWNER_WHATSAPP", "whatsapp:+2348111111111")
    assert load_config().trust.owner_whatsapp == "whatsapp:+2348111111111"


def test_config_roundtrip_after_reopen_and_versions(tmp_path):
    p = str(tmp_path / "cfg.db")
    s = SqliteStore(p)
    assert s.get_config() is None  # None until the first start seeds it
    cfg = load_cfg()
    s.save_config(cfg)
    assert SqliteStore(p).get_config() == cfg  # round-trip across handles

    vid = s.add_config_version(ConfigVersion(created_at=NOW, before=cfg.model_dump(mode="json"),
                                             after=cfg.model_dump(mode="json"), approval_id=1,
                                             source="draft:1"))
    version = SqliteStore(p).get_config_version(vid)
    assert version.id == vid and version.source == "draft:1" and version.approval_id == 1
    assert SqliteStore(p).get_config_version(vid + 999) is None  # unknown id
    assert s.get_config_version(0) is None


def test_corrupt_config_json_reads_as_none(tmp_path):
    s = SqliteStore(str(tmp_path / "bad.db"))
    s._kv_set("config_json", "{not valid json")  # private kv write is acceptable in a test
    assert s.get_config() is None


def test_load_or_seed_config_keeps_the_store_as_source_of_truth():
    from backoffice.store.config_loader import load_or_seed_config

    s = SqliteStore(":memory:")
    seeded = load_or_seed_config(s)  # first start: yaml seeds the store
    assert seeded == load_cfg() and s.get_config() == seeded

    # Once seeded, a bogus path is never read: the persisted config wins.
    assert load_or_seed_config(s, "does-not-exist.yaml") == seeded

    changed = seeded.model_copy(update={"appointment_minutes": 75})
    s.save_config(changed)
    assert load_or_seed_config(s, "does-not-exist.yaml") == changed
    assert s.get_config().appointment_minutes == 75
