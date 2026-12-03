"""exec-p4 review round 1 fixes (B1, N1-N11)."""
import email
import secrets
from datetime import timedelta

import pytest
from fakes import (NOW, OWNER, Crash, booking_item, make_toolbox, owner_cmd, owner_proof, owner_scope,
                   pending_booking_approval)
from test_m2d_owner_tasks import joined, mail_tb, preview, say

from backoffice.contracts.actions import (Action, ApprovedAction, BlocklistChangeArgs, BookArgs, SendReplyArgs,
                                          ServiceSwitchArgs, SetPauseArgs, bind)
from backoffice.contracts.db import Approval
from backoffice.contracts.tools import OwnerInbound
from backoffice.core import executor as X
from backoffice.core import proof as P
from backoffice.core.pipeline import process_input
from backoffice.onboarding.apply import current_config
from backoffice.tools.mail_auth import parse_auth


def _advance(monkeypatch, minutes):
    real = P._now
    monkeypatch.setattr(P, "_now", lambda: real() + timedelta(minutes=minutes))
    return real


# ---------------------------------------------------------------- B1 / N1 (criterion 24)
def test_batch_outliving_proof_ttl_stops_partly_sent_and_continue_finishes(monkeypatch):
    tb = mail_tb(["ada@example.org", "bola@example.org", "cy@example.org"])
    _, pend = preview(tb)
    aid = pend[0].id
    real, realnow = tb.mail.send, P._now

    def slow(*a, **k):
        r = real(*a, **k)
        monkeypatch.setattr(P, "_now", lambda: realnow() + timedelta(minutes=11))
        return r
    tb.mail.send = slow
    out = joined(say(tb, "yes"))
    assert len(tb.mail.sent) == 1 and "Sent 1 email" in out and "2 waiting" in out
    assert "timed out" in out
    assert "owner_proof" not in out and "owner\\_proof" not in out and "self-check" not in out
    ap = tb.store.get_approval(aid)
    assert ap.decision == "approved" and not ap.executed_hash  # still claimed, not finished
    monkeypatch.setattr(P, "_now", realnow)
    tb.mail.send = real
    say(tb, "continue", mid="SMc2")
    assert sorted(m["to"] for m in tb.mail.sent) == ["ada@example.org", "bola@example.org", "cy@example.org"]


# ---------------------------------------------------------------- N2 / R2-N1: TTL runs from accept
def test_proof_minted_9_minutes_before_accept_still_runs_after_2_more_minutes(monkeypatch):
    tb = make_toolbox()
    p = owner_proof(tb)
    real = _advance(monkeypatch, 9)
    P.accept(tb, p)
    monkeypatch.setattr(P, "_now", lambda: real() + timedelta(minutes=11))
    with P.scope(p):
        o = X.execute(Action(kind="set_pause", origin="owner", provenance="owner:x", input_id="t",
                             args=SetPauseArgs(paused=True)), tb)
    assert o.status == "done" and tb.store.is_paused()


def test_accepted_proof_is_refused_12_minutes_after_accept(monkeypatch):
    tb = make_toolbox()
    p = P.accept(tb, owner_proof(tb))
    _advance(monkeypatch, 12)
    with P.scope(p):
        o = X.execute(Action(kind="set_pause", origin="owner", provenance="owner:x", input_id="t",
                             args=SetPauseArgs(paused=True)), tb)
    assert o.status == "refused" and "owner_proof_expired" in o.reasons[0] and not tb.store.is_paused()


def test_proof_minted_31_minutes_before_accept_says_command_failed_tampered_and_replayed_stay_silent(monkeypatch):
    tb = make_toolbox()
    old = owner_proof(tb)
    real = _advance(monkeypatch, 31)
    owner_cmd(OwnerInbound(message_id="o31", from_number=OWNER, body="pause", received_at=NOW, proof=old), tb)
    assert not tb.store.is_paused() and "Command failed" in joined(tb.owner_fake.alerts)
    monkeypatch.setattr(P, "_now", real)
    n = len(tb.owner_fake.alerts)
    bad = owner_proof(tb).model_copy(update={"mac": "0" * 64})
    owner_cmd(OwnerInbound(message_id="otamper", from_number=OWNER, body="pause", received_at=NOW, proof=bad), tb)
    good = owner_proof(tb)
    P.accept(tb, good)
    owner_cmd(OwnerInbound(message_id="oreplay", from_number=OWNER, body="pause", received_at=NOW, proof=good), tb)
    assert len(tb.owner_fake.alerts) == n and not tb.store.is_paused()


# ---------------------------------------------------------------- N3
def test_approved_booking_records_survive_expiry_after_the_book_step(monkeypatch):
    tb = make_toolbox()
    aid = pending_booking_approval(tb)
    realnow, orig = P._now, tb.cal.create_event

    def slow(ev):
        r = orig(ev)
        monkeypatch.setattr(P, "_now", lambda: realnow() + timedelta(minutes=11))
        return r
    tb.cal.create_event = slow
    out = say(tb, f"{aid} 1")
    assert len(tb.tool_calls("calendar.create_event")) == 1 and len(tb.mail.sent) == 1
    assert tb.tool_calls("gmail.add_label") and tb.tool_calls("sheets.append_row")
    assert not any("could not finish" in o for o in out), out


def _expired_scope(tb, monkeypatch):
    p = P.accept(tb, owner_proof(tb))
    _advance(monkeypatch, 11)
    return P.scope(p)


@pytest.mark.parametrize("action", [
    Action(kind="send_reply", origin="owner", provenance="owner:x", input_id="t",
           args=SendReplyArgs(reply_type="answer", to="ada@example.org", subject="Hi", body="Hello there")),
    Action(kind="blocklist_change", origin="owner", provenance="owner:x", input_id="t",
           args=BlocklistChangeArgs(op="add", entry="@spam.example")),
    Action(kind="service_switch", origin="owner", provenance="owner:x", input_id="t",
           args=ServiceSwitchArgs(service="gmail", on=False)),
    Action(kind="set_pause", origin="owner", provenance="owner:x", input_id="t", args=SetPauseArgs(paused=True)),
], ids=lambda a: a.kind)
def test_expired_proof_still_refuses_customer_facing_and_config_actions(action, monkeypatch):
    tb = make_toolbox()
    with _expired_scope(tb, monkeypatch):
        o = X.execute(action, tb)
    assert o.status == "refused" and tb.mail.sent == [] and not tb.store.is_paused()
    assert current_config(tb).blocklist == [] and not tb.store.kv_get("svc_off:gmail")


# ---------------------------------------------------------------- N4 / N5
def _auth(headers, frm="x@biz.com"):
    raw = "".join(f"Authentication-Results: {h}\n" for h in headers) + "\nbody"
    return parse_auth(email.message_from_string(raw), frm)[0]


@pytest.mark.parametrize("headers, want", [
    (["mx.google.com; dmarc=pass header.from=biz.com"], "pass"),
    (["mx.google.com; dmarc=pass header.from=evil.com"], "none"),
    (["mx.google.com; dmarc=pass"], "none"),
    (["mx.google.com; dmarc=fail header.from=evil.com"], "fail"),
    (["other.example; spf=pass", "mx.google.com; dmarc=pass header.from=biz.com"], "none"),
    (["mx.google.com; dmarc=pass header.from=biz.com", "other.example; dmarc=fail"], "pass"),
    (["spoof.example; dmarc=pass header.from=biz.com"], "none"),
])
def test_parse_auth_alignment_and_topmost_header(headers, want):
    assert _auth(headers) == want


# ---------------------------------------------------------------- N6
def test_block_commands_with_trailing_punctuation_and_list_phrases():
    tb = make_toolbox()
    say(tb, "block @spam.com.")
    assert "@spam.com" in current_config(tb).blocklist
    for phrase in ("block list", "blocklist."):
        out = joined(say(tb, phrase))
        assert "@spam.com" in out and "not an address" not in out.lower()
    say(tb, "block a@b.com")
    say(tb, "unblock a@b.com!")
    assert "a@b.com" not in current_config(tb).blocklist and "@spam.com" in current_config(tb).blocklist


# ---------------------------------------------------------------- N7
def test_blocked_invoice_gets_blocked_label_and_is_still_recorded():
    from backoffice.contracts.config import BusinessConfig  # noqa: F401
    from backoffice.contracts.llm_steps import Classification, Extraction
    from backoffice.contracts.tools import Attachment
    tb = make_toolbox({Classification: Classification(type="invoice", confidence=0.9),
                       Extraction: Extraction(vendor="Lagos Supplies", amount=1075.0, subtotal=1000.0, tax=75.0,
                                              currency="NGN", document_date="2026-11-25", invoice_number="INV-9")})
    tb.config.blocklist.append("@supplier.example")
    item = booking_item(sender="billing@supplier.example", subject="Invoice", body="Invoice attached",
                        attachments=[Attachment(name="inv.txt", mime="text/plain", data=b"Vendor Lagos Supplies total 1075")])
    process_input(item, tb)
    labels = [c[1]["label"] for c in tb.tool_calls("gmail.add_label")]
    assert "backoffice/blocked" in labels and "backoffice/invoice" not in labels
    assert len(tb.store.list_documents()) == 1 and tb.tool_calls("sheets.append_row") and tb.mail.sent == []


# ---------------------------------------------------------------- N8
def _card(tb, args):
    from backoffice.contracts.pipeline import InboundItem
    from backoffice.core import approvals as AP
    it = InboundItem(id="card1", source="email", sender="ada@example.org", subject="Q", received_at=NOW)
    return AP.create(X.Ctx(it, tb, origin="email"), args, X.AskInfo(proposed="reply", type="general"))


def test_approving_a_send_reply_card_to_a_since_blocked_address_sends_nothing():
    tb = make_toolbox()
    body = "Hello there. This message was sent by an AI assistant on behalf of Glow Studio Lagos."
    ap = _card(tb, SendReplyArgs(reply_type="answer", to="ada@example.org", subject="Hi", body=body))
    tb.config.blocklist.append("ada@example.org")
    say(tb, f"{ap.id} 1")
    assert tb.mail.sent == []
    rows = [r for r in tb.store.audit_rows() if r.decision == "execute:send_reply:refused"]
    assert rows and "blocked" in (rows[-1].result + rows[-1].reason).lower()


def test_approving_an_owner_task_batch_when_every_recipient_is_blocked_sends_nothing():
    tb = mail_tb(["ada@example.org", "bola@example.org"])
    _, pend = preview(tb)
    tb.config.blocklist.extend(["ada@example.org", "bola@example.org"])
    out = joined(say(tb, f"{pend[0].id} 1"))
    assert tb.mail.sent == [] and "blocked" in out.lower()


# ---------------------------------------------------------------- N9
def _view_item(tb, **ask):
    from backoffice.contracts.pipeline import InboundItem
    from backoffice.core import approvals as AP
    from backoffice.monitor.views import approval_item
    it = InboundItem(id="v1", source="email", sender="ada@example.org", subject="Q", received_at=NOW)
    ap = AP.create(X.Ctx(it, tb, origin="email"), None, X.AskInfo(proposed="reply", type="general", reason="why", **ask))
    return ap, approval_item(tb.store.get_approval(ap.id), tb.config)


@pytest.mark.parametrize("ask, has, hasnt", [
    (dict(auth="pass"), "Sender verified", "Reply-To"),
    (dict(auth="fail", auth_detail="spf=fail"), "Sender NOT verified (spf=fail)", "Reply-To"),
    (dict(auth="none"), "Sender check unavailable", "Reply-To"),
    (dict(auth="pass", reply_to_header="x@evil.com"), "Reply-To differs: x@evil.com", "zzz"),
    (dict(auth="pass", reply_to_header=""), "Sender verified", "Reply-To"),
])
def test_approval_item_shows_sender_check_in_reason(ask, has, hasnt):
    tb = make_toolbox()
    ap, item = _view_item(tb, **ask)
    assert has in item["reason"] and hasnt not in item["reason"] and item["reason"].startswith(ap.reason)


def test_approval_item_keys_unchanged_and_non_email_kinds_untouched():
    from backoffice.monitor.views import approval_item
    tb = make_toolbox()
    _, a = _view_item(tb, auth="pass")
    _, b = _view_item(tb, auth="none")
    assert set(a) == set(b)
    tb2 = mail_tb()
    _, pend = preview(tb2)
    t = tb2.store.get_approval(pend[0].id)
    assert approval_item(t, tb2.config)["reason"] == t.reason
    d = Approval(kind="config_draft", action_proposed="draft", reason="because", created_at=NOW, input_id="d1")
    d.id = tb2.store.add_approval(d)
    assert approval_item(tb2.store.get_approval(d.id), tb2.config)["reason"] == "because"


# ---------------------------------------------------------------- N10 (criteria 21 / 23)
def test_restart_leaves_card_pending_old_proof_refused_fresh_tap_approves(monkeypatch):
    tb = make_toolbox()
    aid = pending_booking_approval(tb)
    old = owner_proof(tb)
    P.accept(tb, old)
    monkeypatch.setattr(P, "_KEY", secrets.token_bytes(32))  # a restart: new key, empty nonce set
    monkeypatch.setattr(P, "_accepted", {})
    with pytest.raises(P.ProofError):
        P.accept(tb, old)
    owner_cmd(OwnerInbound(message_id="old1", from_number=OWNER, body=f"{aid} 1", received_at=NOW, proof=old), tb)
    assert tb.store.get_approval(aid).decision == "pending" and tb.mail.sent == []
    say(tb, f"{aid} 1")
    assert tb.store.get_approval(aid).decision == "approved" and len(tb.mail.sent) == 1


def test_done_step_row_resumes_without_a_proof_and_sweep_runs_no_owner_row(monkeypatch):
    from backoffice.core.approvals import execute_approval
    from test_outbox_p2 import mk, resume_as_new_process
    tb = mk()
    aid = pending_booking_approval(tb)
    ap = tb.store.get_approval(aid)
    tb.store.crash_at = ("send_confirmation", "running")
    with owner_scope(tb), pytest.raises(Crash):
        execute_approval(ap, tb)
    resume_as_new_process(monkeypatch, tb)
    X.sweep_orphans(tb)  # scheduler path, no proof: must not execute the owner-origin row
    assert len(tb.tool_calls("calendar.create_event")) == 1 and tb.mail.sent == []  # only the owner alert goes out
    assert execute_approval(ap, tb).outcome == "acted"  # resume of an authorised row needs no proof
    assert len(tb.mail.sent) == 1 and len(tb.tool_calls("calendar.create_event")) == 1


# ---------------------------------------------------------------- N11
def test_scheduler_origin_owner_action_without_proof_is_refused_mid_web_scope():
    tb = make_toolbox()
    with owner_scope(tb, "web"):
        assert P.current() is not None
        with P.scope(None):  # a scheduler tick runs without the owner's proof, whatever scope called it
            o = X.execute(Action(kind="set_pause", origin="owner", provenance="job:x", input_id="t",
                                 args=SetPauseArgs(paused=True)), tb)
        assert o.status == "refused" and not tb.store.is_paused()
        o = X.execute(Action(kind="set_pause", origin="scheduler", provenance="job:x", input_id="t2",
                             args=SetPauseArgs(paused=True)), tb)
        assert o.status == "refused" and not tb.store.is_paused()


# ---------------------------------------------------------------- R2-B1: resume to a since-blocked customer
def test_resume_of_half_done_book_to_a_since_blocked_customer_alerts_once_and_is_terminal(monkeypatch):
    from test_outbox_p2 import mk, resume_as_new_process
    from backoffice.core.approvals import execute_approval
    tb = mk()
    aid = pending_booking_approval(tb)
    ap = tb.store.get_approval(aid)
    tb.store.crash_at = ("send_confirmation", "running")
    with owner_scope(tb), pytest.raises(Crash):
        execute_approval(ap, tb)
    resume_as_new_process(monkeypatch, tb)
    tb.config.blocklist.append("ada@example.org")
    n = len(tb.owner_fake.alerts)
    execute_approval(ap, tb)
    new = tb.owner_fake.alerts[n:]
    assert tb.mail.sent == [] and len(new) == 1 and "no email was sent" in new[0] and "event" in new[0].lower()
    ev = tb.tool_calls("calendar.create_event")[0][2]
    assert ev and str(ev) in new[0]
    row = next(e for e in tb.store.outbox_list() if e.kind == "book")
    assert row.result.get("resume_refused") or row.result.get("result", {}).get("resume_refused")
    execute_approval(ap, tb)
    assert tb.mail.sent == [] and len(tb.owner_fake.alerts) == n + 1


# ---------------------------------------------------------------- R2-N2: one alert for a refused label + Sheets step
def test_refused_label_and_sheets_steps_send_exactly_one_alert():
    from backoffice.contracts.actions import MailboxArgs, SheetsRowArgs
    from backoffice.contracts.pipeline import InboundItem
    tb = make_toolbox()
    it = InboundItem(id="rec1", source="email", sender="ada@example.org", subject="Q", received_at=NOW)
    ctx = X.Ctx(it, tb, origin="owner")
    bad = owner_proof(tb).model_copy(update={"mac": "0" * 64})
    n = len(tb.owner_fake.alerts)
    with P.scope(bad):
        for a in (Action(kind="mailbox", origin="owner", provenance="owner:x", input_id="rec1",
                         args=MailboxArgs(message_id="m1", label="backoffice/x")),
                  Action(kind="sheets_row", origin="owner", provenance="owner:x", input_id="rec1",
                         args=SheetsRowArgs(tab="Log", row=["a"]))):
            assert X.execute(a, tb, ctx=ctx).status == "refused"
    assert len(tb.owner_fake.alerts) == n + 1 and tb.tool_calls("gmail.add_label") == []


# ---------------------------------------------------------------- R3-B1: nonces outlive the TTL
def test_accepted_proof_replayed_after_11_minutes_is_replayed_not_accepted(monkeypatch):
    tb = make_toolbox()
    p = owner_proof(tb)
    P.accept(tb, p)
    _advance(monkeypatch, 11)
    with pytest.raises(P.ProofError) as e:
        P.accept(tb, p)
    assert e.value.code == "owner_proof_replayed"


def test_accepted_proof_replayed_after_31_minutes_is_expired(monkeypatch):
    tb = make_toolbox()
    p = owner_proof(tb)
    P.accept(tb, p)
    _advance(monkeypatch, 31)
    with pytest.raises(P.ProofError) as e:
        P.accept(tb, p)
    assert e.value.code == "owner_proof_expired"
