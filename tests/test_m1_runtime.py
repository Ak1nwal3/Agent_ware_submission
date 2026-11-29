"""Runtime tests: SQLite Store, config loading, owner queue, and the FastAPI wiring."""
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "src", ROOT / "tests"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from backoffice.app import build_runtime, create_app, load_config, poll_once  # noqa: E402
from backoffice.contracts import Classification, Decision, Extraction  # noqa: E402
from backoffice.contracts.config import ConfigVersion  # noqa: E402
from backoffice.contracts.db import Approval, AuditRow  # noqa: E402
from backoffice.contracts.tools import MailMessage  # noqa: E402
from backoffice.store.clock import DemoClock  # noqa: E402
from fakes import FakeClock, FakeLLM  # noqa: E402

T0 = datetime(2026, 1, 5, 9, 0)


def booking_llm() -> FakeLLM:
    return FakeLLM(
        classification=Classification(type="booking", confidence=0.95),
        extraction=Extraction(service="Braids", requested_start=datetime(2026, 1, 5, 10, 0),
                              client_name="Ada"),
        decision=Decision(action="act", proposed="confirm_booking"),
    )


@pytest.fixture
def runtime():
    rt = build_runtime(llm=booking_llm(), db_path=":memory:", clock=FakeClock(T0))
    yield rt
    rt.store.close()


def inbound_message(message_id="m1"):
    return MailMessage(id=message_id, thread_id="t1", sender="ada@example.com",
                       subject="Braids", body_text="Book braids Monday 10am", received_at=T0)


def test_poll_once_uses_the_sqlite_store(runtime):
    runtime.mail.add_inbound(inbound_message())

    results = poll_once(runtime)

    assert len(results) == 1 and results[0].act.outcome == "acted"
    rows = runtime.store.audit_rows("m1")
    assert rows and any(r.tool_called == "gmail.send" for r in rows)
    assert len(runtime.store.bookings_between(datetime(2026, 1, 5), datetime(2026, 1, 6))) == 1
    assert runtime.store.get_thread("t1").status == "done"
    assert runtime.store.emails_sent_since(T0 - timedelta(hours=1)) == 1
    assert poll_once(runtime) == []  # marked read, no duplicate


def test_store_redacts_audit_rows_and_approval_payloads(runtime):
    runtime.store.append_audit(AuditRow(time=T0, input_id="x", input="password=hunter2",
                                        decision="", tool_called="", result="", reason="",
                                        flags=[]))
    assert "hunter2" not in runtime.store.audit_rows("x")[0].input

    approval_id = runtime.store.add_approval(Approval(
        action_proposed="test", payload={"note": "password=hunter2"}, reason="why",
        created_at=T0))
    assert "hunter2" not in str(runtime.store.get_approval(approval_id).payload)


def test_pause_flag_and_email_counter(runtime):
    assert runtime.store.is_paused() is False
    runtime.store.set_paused(True)
    assert runtime.store.is_paused() is True
    runtime.store.set_paused(False)

    assert runtime.store.emails_sent_since(T0 - timedelta(hours=1)) == 0
    runtime.store.record_email_sent(T0)
    assert runtime.store.emails_sent_since(T0 - timedelta(hours=1)) == 1


def test_load_config_prefers_the_latest_version(runtime):
    data = runtime.config.model_dump()
    data["business_name"] = "Version Two"
    runtime.store.add_config_version(ConfigVersion(created_at=T0, before=runtime.config.model_dump(),
                                                   after=data, source="test"))
    assert load_config(runtime.store).business_name == "Version Two"


def test_local_owner_channel_queues_outside_the_24h_window(runtime):
    owner = runtime.tools.owner
    assert owner.send_to_owner("hello").status == "queued"  # no owner message yet
    assert len(runtime.store.pending_owner_messages()) == 1

    assert owner.deliver_queue() == 1
    assert runtime.store.pending_owner_messages() == []

    runtime.store.set_last_owner_message_at(T0)
    assert owner.send_to_owner("inside window").status == "sent"
    assert owner.sent == ["inside window"]


def test_demo_clock_compresses_days_to_minutes():
    assert DemoClock(minutes_per_day=2).delta(days=1) == timedelta(minutes=2)


def test_concurrent_polls_never_double_book(runtime):
    import threading

    runtime.mail.add_inbound(inbound_message("race-1"))
    results: list[list] = []
    threads = [threading.Thread(target=lambda: results.append(poll_once(runtime)))
               for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sum(len(r) for r in results) == 1          # one thread processed it, one saw nothing
    assert len(runtime.mail.sent) == 1
    assert len(runtime.store.bookings_between(datetime(2026, 1, 5), datetime(2026, 1, 6))) == 1


def test_app_http_endpoints():
    rt = build_runtime(llm=booking_llm(), db_path=":memory:", clock=FakeClock(T0))
    app = create_app(rt)
    try:
        with TestClient(app) as client:
            health = client.get("/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"
            assert health.json()["unread"] == 0

            added = client.post("/demo/inbound", json={
                "sender": "ada@example.com", "subject": "Braids",
                "body_text": "Book braids Monday 10am",
            })
            assert added.status_code == 200
            assert added.json()["unread"] == 1

            client.post("/demo/run")
            assert rt.store.audit_rows()  # processed by the run endpoint (or the poll loop)
            assert len(rt.store.bookings_between(datetime(2026, 1, 5), datetime(2026, 1, 6))) == 1

            monitor = client.get("/monitor")
            assert monitor.status_code == 200 and isinstance(monitor.json(), list)

            assert client.post("/pause").json()["paused"] is True
            assert rt.store.is_paused() is True
            assert client.post("/resume").json()["paused"] is False
    finally:
        rt.store.close()
