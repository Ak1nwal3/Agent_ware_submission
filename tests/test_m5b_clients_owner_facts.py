"""M5b acceptance criteria 1-10 (docs/plans/m5b-clients-and-owner-facts.md). Fakes only: fake LLM JSON, fake Google service."""
import pytest
from fakes import NOW, booking_item, booking_script, make_app_client, make_toolbox, make_twilio_toolbox, owner_form, post_signed
from test_m5_records import (D, FakeService, booked_tb, booking_row, mailitem, noenv, run,  # noqa: F401 (noenv is a fixture)
                             script)

from backoffice.contracts.llm_steps import OwnerIntent
from backoffice.contracts.tools import OwnerInbound
from backoffice.core.owner_commands import handle_owner_message
from backoffice.store.sqlite import SqliteStore
from backoffice.tools.sheets import GoogleSheetsClient


# ---- criterion 6: Clients tab on the real client (fake Google service)
def test_6_missing_clients_tab_added_once_with_headers_then_append(noenv):
    store, svc = SqliteStore(":memory:"), FakeService()
    store.kv_set("sheets_id", "S")
    svc.existing = ["Quotes", "Invoices & Receipts", "Weekly"]
    c = GoogleSheetsClient(svc, store)
    c.append_row("clients", ["Ada"])
    c.append_row("clients", ["Bo"])  # same process: no further checks
    assert svc.names() == ["get", "batchUpdate", "update", "append", "append"]
    assert svc.calls[1][1]["body"] == {"requests": [{"addSheet": {"properties": {"title": "Clients"}}}]}
    hdr = svc.calls[2][1]
    assert hdr["range"] == "'Clients'!A1" and hdr["valueInputOption"] == "RAW"
    assert hdr["body"]["values"] == [["Name", "Email", "Bookings", "Last visit", "Services", "Updated"]]


def test_6_tab_present_issues_no_addsheet(noenv):
    store, svc = SqliteStore(":memory:"), FakeService()
    store.kv_set("sheets_id", "S")
    GoogleSheetsClient(svc, store).append_row("clients", ["Ada"])
    assert svc.names() == ["get", "append"]


def test_6_create_includes_clients_with_six_headers(noenv):
    svc = FakeService()
    GoogleSheetsClient(svc, SqliteStore(":memory:")).append_row("clients", ["Ada"])
    cl = [s for s in svc.calls[0][1]["body"]["sheets"] if s["properties"]["title"] == "Clients"]
    assert len(cl) == 1 and len(cl[0]["data"][0]["rowData"][0]["values"]) == 6
    assert svc.names() == ["create", "append"]  # created tabs are known: no get / addSheet


def test_5_no_delete_clear_methods_and_formula_guard(noenv):
    assert not [n for n in dir(GoogleSheetsClient) if any(w in n.lower() for w in ("delete", "clear", "remove", "trash"))]
    svc, store = FakeService(), SqliteStore(":memory:")
    store.kv_set("sheets_id", "S")
    GoogleSheetsClient(svc, store).append_row("clients", ['=HYPERLINK("http://evil","x")', "a@x.org", 1, "", "Haircut", "now"])
    assert svc.calls[-1][1]["body"]["values"][0][0].startswith("'=HYPERLINK")


# ---- criteria 1-4: client row sync through the pipeline
def client_of(tb, email="ada@example.org"):
    return next(c for c in tb.store.list_clients() if c.email == email)


def last_updates(tb):
    return {col: v for _, _, col, v in tb.sheets_fake.updates[-6:]}


def test_1_first_booking_appends_client_row_and_stores_ref():
    tb = make_toolbox(booking_script(start=D(12, 1, 14)))
    run(tb, booking_item(id="b1", thread_id="TB1"))
    rows = [r for t, r in tb.sheets_fake.rows if t == "clients"]
    assert len(rows) == 1 and rows[0][1:5] == ["ada@example.org", 1, "", "Haircut"] and rows[0][5]
    assert len(tb.tool_calls("sheets.append_row")) == 1 and tb.sheets_fake.updates == []
    assert client_of(tb).sheets_row == "r1"


def test_2_second_booking_updates_cells_not_append_and_dedups_services():
    tb = make_toolbox(booking_script(start=D(12, 1, 14)))
    run(tb, booking_item(id="b1", thread_id="TB1"))
    tb.fake_llm.script.update(booking_script(start=D(12, 2, 14)))  # same service again
    run(tb, booking_item(id="b2", thread_id="TB2"))
    u = last_updates(tb)
    assert len(tb.tool_calls("sheets.append_row")) == 1 and u["C"] == 2 and u["E"] == "Haircut"
    tb.fake_llm.script.update(booking_script(service="Manicure", start=D(12, 3, 14)))
    run(tb, booking_item(id="b3", thread_id="TB3"))
    assert last_updates(tb)["E"] == "Haircut, Manicure" and last_updates(tb)["C"] == 3
    assert all(ref == "r1" for _, ref, _, _ in tb.sheets_fake.updates) and len(tb.tool_calls("sheets.append_row")) == 1


def test_3_cancel_lowers_count_no_new_row():
    tb = booked_tb()
    script(tb, "cancel")
    run(tb, mailitem(id="c1", thread="TC1", body="please cancel"))
    u = last_updates(tb)
    assert u["C"] == 0 and u["E"] == "" and u["D"] == "" and tb.tool_calls("sheets.append_row") == []


def test_3_reschedule_updates_row_no_new_row():
    tb = booked_tb()
    script(tb, "reschedule", requested_start=D(12, 3, 11))
    r = run(tb, mailitem(id="r1", thread="TR1", body="move me"))
    assert r.act.outcome == "acted" and len(tb.sheets_fake.updates) == 6
    u = last_updates(tb)
    assert u["C"] == 1 and u["E"] == "Haircut" and u["F"] and tb.tool_calls("sheets.append_row") == []


def test_3_last_visit_uses_past_bookings_only():
    tb = booked_tb()
    tb.clock.set_now(D(12, 2, 9))  # after the 1 Dec booking
    tb.fake_llm.script.update(booking_script(service="Manicure", start=D(12, 3, 14)))
    run(tb, booking_item(id="b2", thread_id="TB2"))
    u = last_updates(tb)
    assert u["D"] == "2026-12-01" and u["C"] == 2 and u["E"] == "Haircut, Manicure"


def test_4_sheets_failure_first_booking_keeps_booking_and_audits():
    tb = make_toolbox(booking_script(start=D(12, 1, 14)))
    tb.sheets_fake.fail = 2
    r = run(tb, booking_item(id="b1", thread_id="TB1"))
    assert r.act.outcome == "acted" and len(tb.mail.sent) == 1 and len(tb.cal.events) == 1
    assert len(tb.store.list_bookings()) == 1 and client_of(tb).sheets_row == ""
    assert "tool_error" in [a.decision for a in tb.store.audit_rows("b1")]


def test_4_sheets_update_failure_does_not_break_cancel():
    tb = booked_tb()
    tb.sheets_fake.fail_update = 99
    script(tb, "cancel")
    r = run(tb, mailitem(id="c1", thread="TC1", body="cancel"))
    assert r.act.outcome == "acted" and booking_row(tb).status == "cancelled" and len(tb.mail.sent) == 1
    assert "tool_error" in [a.decision for a in tb.store.audit_rows("c1")]


def test_4_pause_after_send_blocks_sheet_but_booking_stands_and_audited():
    tb = make_toolbox(booking_script(start=D(12, 1, 14)))
    real = tb.gmail.send

    def send_then_pause(*a, **k):
        r = real(*a, **k)
        tb.store.set_paused(True)
        return r
    tb.gmail.send = send_then_pause
    run(tb, booking_item(id="b1", thread_id="TB1"))
    assert len(tb.mail.sent) == 1 and len(tb.store.list_bookings()) == 1 and len(tb.cal.events) == 1
    assert tb.sheets_fake.rows == [] and tb.tool_calls("sheets.append_row") == []
    assert "tool_blocked" in [a.decision for a in tb.store.audit_rows("b1")]


# ---- criteria 7-10: owner price / hours questions
def ask(tb, text="q", from_number=None):
    n = len(tb.owner_fake.alerts)
    handle_owner_message(OwnerInbound(from_number=from_number or tb.config.trust.owner_whatsapp, body=text,
                                      received_at=NOW, message_id=f"qq{n}"), tb)
    return "\n".join(tb.owner_fake.alerts[n:])


def OI(**kw):
    return OwnerIntent(kind="business_question", confidence=0.9, **kw)


def test_7_prices_for_two_items_with_code_total():
    tb = make_toolbox({OwnerIntent: OI(query="prices", items=["braids", "manicure"], text="INJECTED 1")})
    out = ask(tb, "How much for braids and a manicure")
    assert "Braids - NGN 15,000" in out and "Manicure - NGN 4,000" in out and "Total - NGN 19,000" in out
    assert "INJECTED" not in out and tb.mail.sent == [] and tb.store.get_config() is None
    assert "owner_business_question" in [r.decision for r in tb.store.audit_rows()]


def test_8_unknown_item_and_alias():
    tb = make_toolbox({OwnerIntent: [OI(query="prices", items=["massage"]), OI(query="prices", items=["cut"]),
                                     OI(query="prices", items=["massage", "braids"])]})
    assert "massage: not on your price list" in ask(tb, "a")
    assert "Haircut - NGN 5,000" in ask(tb, "b")
    mixed = ask(tb, "c")
    assert "not on your price list" in mixed and "Braids - NGN 15,000" in mixed and "Total" not in mixed


def test_8_no_items_lists_whole_price_list_without_total():
    tb = make_toolbox({OwnerIntent: OI(query="prices")})
    out = ask(tb)
    assert all(f"{s.name} - NGN" in out for s in tb.config.services) and "Total" not in out


def test_8_item_text_is_escaped_and_capped():
    tb = make_toolbox({OwnerIntent: OI(query="prices", items=["*bold* " + "x" * 200])})
    out = ask(tb)
    assert "not on your price list" in out and "*bold*" not in out and "x" * 100 not in out


def test_9_hours_saturday_closed_sunday_and_all_days():
    tb = make_toolbox({OwnerIntent: [OI(query="hours", day="sat"), OI(query="hours", day="sun"), OI(query="hours")]})
    sat = ask(tb, "What time do we open on Saturday")
    assert "Sat: 10:00-16:00" in sat and "Mon" not in sat
    sun = ask(tb, "sunday?")
    assert "Sun: closed" in sun and "Mon" not in sun
    allw = ask(tb, "hours")
    assert all(d in allw for d in ("Mon: 09:00-18:00", "Sat: 10:00-16:00", "Sun: closed"))


def test_10_non_owner_price_question_ignored_and_logged(monkeypatch):
    pytest.importorskip("multipart")
    tb, send, _spy = make_twilio_toolbox({OwnerIntent: OI(query="prices", items=["braids"])})
    c = make_app_client(tb, monkeypatch)
    r = post_signed(c, owner_form("how much for braids?", from_="whatsapp:+2348999999999"))
    assert r.status_code == 200 and send.sent == [] and not any(s is OwnerIntent for s, _ in tb.fake_llm.seen)
    assert [x for x in tb.store.audit_rows() if "non_owner_command" in x.flags]


def test_10_invalid_or_query_less_intent_falls_to_menu():
    tb = make_toolbox({OwnerIntent: OwnerIntent.unclear()})
    assert "*Commands*" in ask(tb, "gibberish")
    tb2 = make_toolbox({OwnerIntent: OI(query=None)})
    assert "*Commands*" in ask(tb2, "huh")
