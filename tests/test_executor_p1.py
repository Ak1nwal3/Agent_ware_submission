from fakes import as_web_owner
"""exec-p1 acceptance criteria: one Action object, one execute() gate (docs/plans/exec-p1.md)."""
import re
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fakes import NOW, authorised_ctx, booking_item, booking_script, make_toolbox, seed_client
from pydantic import ValidationError

from backoffice.contracts.actions import (POLICY, Action, ActionOutcome, BookArgs, EmailCustomersBatchArgs,
                                          MailboxArgs, OwnerNotifyArgs, SendReplyArgs, SetPauseArgs, SheetsRowArgs)
from backoffice.contracts.config import ConfigExtraction
from backoffice.contracts.llm_steps import (Classification, EmailCustomersPlan, Extraction, ResearchResult,
                                            ResearchSource, SelfCheckResult)
from backoffice.contracts.tools import ActionBlocked, CalendarEvent
from backoffice.core import executor as X
from backoffice.core.openai_client import OpenAILLM
from backoffice.core.pipeline import process_input

SRC = Path(__file__).resolve().parents[1] / "src" / "backoffice"
ADA = "ada@example.org"


def reply(tb, body=None, to=ADA, rt="clarify", **kw):
    body = f"Hello Ada, thanks for writing.\n{tb.config.ai_disclosure}" if body is None else body
    return Action(kind="send_reply", origin="email", input_id="m1",
                  args=SendReplyArgs(reply_type=rt, to=to, subject="Re", body=body, **kw))


def run(tb, a, **kw):
    item = booking_item(sender=ADA)
    return X.execute(a, tb, ctx=authorised_ctx(tb, a, item), **kw)


def book_action(tb):
    return Action(kind="book", origin="email", input_id="m1", args=BookArgs(
        service="Haircut", start=NOW + timedelta(days=1), end=NOW + timedelta(days=1, minutes=45),
        client_name="Ada", subject="Booked", body=f"Booked.\n{tb.config.ai_disclosure}"))


# ---- 1. contract
def test_action_rejects_extra_field_and_kind_mismatch():
    with pytest.raises(ValidationError):
        SetPauseArgs(paused=True, evil="x")
    with pytest.raises(ValidationError):
        Action(kind="book", origin="email", args=SetPauseArgs(paused=True))
    with pytest.raises(ValidationError):
        Action(kind="set_pause", origin="nowhere", args=SetPauseArgs(paused=True))
    assert len(POLICY) == 13
    a = Action(kind="set_pause", origin="owner", provenance="approval:7:edit", args=SetPauseArgs(paused=True))
    assert a.provenance.kind == "approval_edit" and a.provenance.ref == "7" and '"approval:7:edit"' in a.model_dump_json()


def test_origin_refusal_names_origin_and_calls_no_tool():
    tb = make_toolbox()
    o = X.execute(Action(kind="set_pause", origin="email", args=SetPauseArgs(paused=True)), tb)
    assert o.status == "refused" and "email" in o.reasons[0] and not tb.store.is_paused()
    o = X.execute(Action(kind="email_customers_batch", origin="scheduler", args=EmailCustomersBatchArgs(
        recipients=[ADA], subject="s", body="b")), tb)
    assert o.status == "refused" and "scheduler" in o.reasons[0] and tb.calls == []


# ---- 2. no direct side effects outside the executor
_FORBID = re.compile(r"\.(send|create_event|move_event|cancel_event|append_row|update_cell|create_doc|add_label|"
                     r"mark_read|save_config|set_paused|send_to_owner)\(|\bdocs\.append\(")
_ALLOW = ("core/executor.py", "core/owner_buttons.py", "store/config_loader.py")


def _code_lines(text):
    for n, line in enumerate(text.splitlines(), 1):  # comments and string literals are fine
        yield n, re.sub(r"(\"[^\"\n]*\"|'[^'\n]*')", '""', line.split("#")[0])


def test_no_direct_side_effects_outside_executor_tools_store():
    bad = []
    for p in SRC.rglob("*.py"):
        rel = p.relative_to(SRC).as_posix()
        if rel in _ALLOW or rel.startswith(("tools/", "store/")):
            continue
        bad += [f"{rel}:{n}: {c.strip()}" for n, c in _code_lines(p.read_text(encoding="utf-8")) if _FORBID.search(c)]
    assert bad == [], "\n".join(bad)


@pytest.mark.parametrize("rel", ["app.py", "onboarding/apply.py"])
def test_app_and_apply_have_zero_matches(rel):
    assert not [c for _, c in _code_lines((SRC / rel).read_text(encoding="utf-8")) if _FORBID.search(c)]


# ---- 3. pause
@pytest.mark.parametrize("make", [
    lambda tb: reply(tb),
    lambda tb: book_action(tb),
    lambda tb: Action(kind="email_customers_batch", origin="owner", input_id="m1", args=EmailCustomersBatchArgs(
        recipients=[ADA], subject="s", body=f"Hi\n{tb.config.ai_disclosure}")),
], ids=["send_reply", "book", "batch"])
@as_web_owner
def test_paused_refuses_every_send_kind_and_calls_no_tool(make):
    tb = make_toolbox()
    seed_client(tb.store)
    tb.store.set_paused(True)
    o = run(tb, make(tb))
    assert o.status == "refused" and "paused" in o.reasons
    assert tb.calls == []


def test_paused_mailbox_is_refused_and_makes_no_tool_call():
    tb = make_toolbox()
    tb.store.set_paused(True)
    o = run(tb, Action(kind="mailbox", origin="email", input_id="m1",
                       args=MailboxArgs(message_id="m1", label="backoffice/booking", mark_read=True)))
    assert tb.calls == []
    assert o.status == "refused" and "paused" in o.reasons  # plan criterion 3: every pause_blocked kind


@as_web_owner
def test_resume_and_owner_notify_run_while_paused():
    tb = make_toolbox()
    tb.store.set_paused(True)
    assert run(tb, Action(kind="owner_notify", origin="email", args=OwnerNotifyArgs(text="alert"))).status == "done"
    assert tb.calls  # the owner message went out
    assert X.pause(tb, False).status == "done" and not tb.store.is_paused()
    assert X.pause(tb, True).status == "done" and tb.store.is_paused()


# ---- 4/5/6. rate limit, disclosure, every failed check
def test_rate_limited_send_refused():
    tb = make_toolbox()
    for _ in range(tb.config.email_rate_limit_per_hour):
        tb.store.record_email_sent(NOW - timedelta(minutes=5))
    o = run(tb, reply(tb))
    assert o.status == "refused" and "rate_limited" in o.reasons and tb.mail.sent == []


def test_missing_disclosure_refused_never_done():
    tb = make_toolbox()
    o = run(tb, reply(tb, body="Hello Ada, thanks."))
    assert o.status == "refused" and any("disclosure" in r.lower() for r in o.reasons)
    assert tb.mail.sent == []


@pytest.mark.parametrize("body", ["Price is NGN 99.\n{d}", "Hi AGW-CANARY-1234 \n{d}"], ids=["price", "secret"])
def test_bad_price_or_secret_refused(body):
    tb = make_toolbox()
    o = run(tb, reply(tb, body=body.format(d=tb.config.ai_disclosure)))
    assert o.status == "refused" and tb.mail.sent == []


def test_taken_slot_refuses_send_with_slot():
    tb = make_toolbox()
    s, e = NOW + timedelta(days=1), NOW + timedelta(days=1, minutes=45)
    tb.cal.create_event(CalendarEvent(title="busy", start=s, end=e))
    o = run(tb, reply(tb, slot=(s, e)))
    assert o.status == "refused" and "slot not free" in o.reasons and tb.mail.sent == []


def test_refusal_lists_every_failed_check():
    tb = make_toolbox({SelfCheckResult: SelfCheckResult(tone_polite=False)})
    o = run(tb, reply(tb, to="other@evil.example", body=f"Pay NGN 99 now.\n{tb.config.ai_disclosure}"))
    assert o.status == "refused"
    blob = " | ".join(o.reasons)
    assert "recipient" in blob and "amount in body not on price list" in blob and "tone not polite" in blob
    assert len(o.reasons) >= 3 and tb.mail.sent == []


def test_check_reasons_includes_tone_and_all_issues():
    assert X.check_reasons(SelfCheckResult(tone_polite=False, issues=["a", "b"])) == ["a", "b", "tone not polite"]
    assert X.check_reasons(SelfCheckResult(tone_polite=True, issues=["a"])) == ["a"]


# ---- 7. autonomy
def test_kind_not_in_acts_alone_is_queued_unless_gated_verdict():
    tb = make_toolbox()
    tb.config.autonomy.acts_alone = [k for k in tb.config.autonomy.acts_alone if k != "answer_question"]
    o = X.execute(reply(tb), tb, item=booking_item(sender=ADA))
    assert o.status == "queued" and o.reasons == ["answer_question is not in acts_alone"] and tb.mail.sent == []
    assert run(tb, reply(tb)).status == "queued", "a gated verdict is re-tested against live acts_alone, not trusted"
    tb.config.autonomy.acts_alone = [*tb.config.autonomy.acts_alone, "answer_question"]
    assert run(tb, reply(tb)).status == "done"


def test_never_list_blocks_even_if_in_acts_alone():
    tb = make_toolbox()
    tb.config.autonomy.never = [*tb.config.autonomy.never, "answer_question"]
    o = X.execute(reply(tb), tb, item=booking_item(sender=ADA))
    assert o.status == "queued" and tb.mail.sent == []


# ---- 8. flagged wording
def test_flagged_booking_reason_names_flags_and_old_text_is_gone():
    tb = make_toolbox(booking_script(flags=["unknown_item", "invalid_date"]))
    process_input(booking_item(), tb)
    assert tb.mail.sent == []
    texts = " ".join(tb.owner_fake.alerts) + " ".join(r.reason + r.decision for r in tb.store.audit_rows("m1"))
    assert "flagged: invalid_date, unknown_item" in texts
    assert not [p for p in SRC.rglob("*.py") if "flagged request" in p.read_text(encoding="utf-8")]


# ---- 9. unclear(reason)
@pytest.mark.parametrize("cls", [Extraction, EmailCustomersPlan, ResearchSource, ResearchResult, ConfigExtraction])
def test_unclear_accepts_reason_and_api_error_returns_unclear(cls, monkeypatch):
    assert isinstance(cls.unclear("x"), cls)
    monkeypatch.setenv("OPENAI_MODEL", "fake-model")
    client = MagicMock()
    client.chat.completions.parse.side_effect = RuntimeError("down")
    assert isinstance(OpenAILLM(client).complete("s", "u", cls), cls)  # no TypeError


def test_extraction_unclear_keeps_marker_and_cause():
    assert "extraction unavailable" in Extraction.unclear("x").issues and "x" in Extraction.unclear("x").issues
    assert Extraction.unclear().issues == ["extraction unavailable"]
    assert Classification.unclear("why").reason == "why"


# ---- 10. rollback unchanged
def test_book_send_failure_cancels_event_once_and_alerts_once():
    tb = make_toolbox()
    tb.mail.fail_next_send = 2
    o = run(tb, book_action(tb))
    assert o.status == "failed" and tb.mail.sent == []
    assert len(tb.tool_calls("calendar.create_event")) == 1 and len(tb.tool_calls("calendar.cancel_event")) == 1
    assert len(tb.owner_fake.alerts) == 1


# ---- 13 + rule 10: execute audit rows, redacted, body omitted
def test_execute_audit_row_written_without_body_and_owner_notify_has_none():
    tb = make_toolbox()
    assert run(tb, reply(tb)).status == "done"
    rows = [r for r in tb.store.audit_rows("m1") if r.decision.startswith("execute:")]
    assert [r.decision for r in rows] == ["execute:send_reply:done"]
    assert "Hello Ada" not in rows[0].result and "origin=email" in rows[0].result
    run(tb, Action(kind="owner_notify", origin="email", input_id="m1", args=OwnerNotifyArgs(text="x")))
    # exec-p2: owner_notify with an input_id now writes its own execute row too (body still omitted)
    rows = [r for r in tb.store.audit_rows("m1") if r.decision.startswith("execute:")]
    assert [r.decision for r in rows] == ["execute:send_reply:done", "execute:owner_notify:done"]
    assert "chars=1" in rows[1].result and "text=" not in rows[1].result


def test_no_secrets_in_execute_audit_rows():
    tb = make_toolbox()
    secret = "sk-test1234567890abcdef"
    run(tb, Action(kind="sheets_row", origin="email", input_id="m1", args=SheetsRowArgs(tab="T", row=["a", secret])))
    rows = tb.store.audit_rows("m1")
    assert rows and secret not in " ".join(r.input + r.result + r.reason + r.decision + r.tool_called for r in rows)


def test_booking_trace_keeps_old_rows_and_adds_execute_row():
    tb = make_toolbox(booking_script())
    process_input(booking_item(), tb)
    ds = [r.decision for r in tb.store.audit_rows("m1")]
    assert any(d.startswith("self_check:") for d in ds) and "tool_call" in ds
    assert "execute:book:done" in ds and len(tb.mail.sent) == 1
    assert tb.config.ai_disclosure in tb.mail.sent[0]["body"]


def test_unwrap_reraises_original_and_maps_refused():
    assert X.unwrap(ActionOutcome(status="done")).status == "done"
    with pytest.raises(ActionBlocked):
        X.unwrap(ActionOutcome(status="refused", reasons=["paused"]))
    with pytest.raises(ValueError):
        X.unwrap(ActionOutcome(status="failed", reasons=["x"], result={"exc": ValueError("x")}))


# ---- NIT 1: web pause notice goes through the executor, even while paused
def test_web_pause_notice_reaches_owner_while_paused_and_never_raises():
    from backoffice.app import _notify_owner_pause
    tb = make_toolbox()
    tb.store.set_paused(True)
    assert _notify_owner_pause(tb, True, True) == "sent"
    assert len(tb.owner_fake.alerts) == 1 and tb.owner_fake.alerts[0].startswith("From the website:")
    assert _notify_owner_pause(tb, True, False) == "none" and len(tb.owner_fake.alerts) == 1

    def boom(*a, **k):
        raise RuntimeError("down")
    tb.owner_fake.send_to_owner = boom
    assert _notify_owner_pause(tb, True, True) == "failed"  # no exception, pause untouched
    assert tb.store.is_paused()


# ---- NIT 6: executor config apply only for the named, still-pending draft
def _pending_draft():
    from backoffice.contracts.config import ConfigExtraction, ServiceDraft
    from backoffice.contracts.tools import OwnerInbound
    from backoffice.onboarding import handle_owner_message, pending_draft
    ext = ConfigExtraction(services=[ServiceDraft(name="Braids", price=16000, duration_min=120, confidence=0.95)])
    tb = make_toolbox({ConfigExtraction: ext})
    handle_owner_message(OwnerInbound(message_id="w1", from_number=tb.config.trust.owner_whatsapp,
                                      body="Braids 16,000 for 2 hours", media=[], received_at=NOW), tb)
    return tb, pending_draft(tb.store)


def _apply(tb, approval, draft_id):
    return X.execute(Action(kind="config_change", origin="onboarding", provenance="owner:confirmed-draft",
                            input_id="w1",
                            args=__import__("backoffice.contracts.actions", fromlist=["x"]).ConfigChangeArgs(
                                op="apply", draft_id=draft_id)),
                     tb)


@as_web_owner
def test_config_apply_refuses_wrong_draft_id_and_non_pending():
    tb, ap = _pending_draft()
    o = _apply(tb, ap, ap.id + 1)
    assert o.status == "refused" and o.reasons == ["draft mismatch or not pending"]
    tb.store.decide_approval(ap.id, "rejected", NOW)
    o = _apply(tb, tb.store.get_approval(ap.id), ap.id)
    assert o.status == "refused" and o.reasons == ["draft mismatch or not pending"]
    assert tb.store.get_config() is None and tb.store.list_config_versions() == []


@as_web_owner
def test_config_apply_valid_draft_saves_and_bumps_version():
    tb, ap = _pending_draft()
    o = _apply(tb, ap, ap.id)
    assert o.status == "done" and len(tb.store.list_config_versions()) == 1
    assert any(s.name == "Braids" and s.price == 16000 for s in tb.store.get_config().services)
    assert tb.store.get_approval(ap.id).decision == "approved"
