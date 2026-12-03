"""Regression tests for review B1/B2 and NIT 3/6 (docs/reviews/m3-onboarding.md).

B1: an LLM-written service name must not forge owner-chat lines or leak a secret into the approval
row, the reply or the live config. B2: a superseded draft forced back to "pending" must never
execute a stale choice. Plus the NIT-6 gaps: non-owner, undo with no versions, duplicate approve,
duplicate undo (same MessageSid).
"""
from __future__ import annotations

from fakes import NOW, load_cfg, make_toolbox

from backoffice.contracts.config import ConfigExtraction, ServiceDraft
from backoffice.contracts.tools import OwnerInbound
from backoffice.onboarding import pending_draft
from fakes import onboarding_entries
handle_owner_message, handle_approval_reply, handle_undo = onboarding_entries()

OWNER = "whatsapp:+2348000000000"


def inbound(body="", message_id="w1", from_number=OWNER) -> OwnerInbound:
    return OwnerInbound(message_id=message_id, from_number=from_number, body=body, received_at=NOW)


def extraction(*services) -> ConfigExtraction:
    return ConfigExtraction(services=list(services))


def svc(name="Braids", price=16000, duration_min=None) -> ServiceDraft:
    return ServiceDraft(name=name, price=price, duration_min=duration_min, confidence=0.95)


def braids_script() -> dict:
    return {ConfigExtraction: extraction(svc("Braids", 16000, 120))}


def decisions(tb, message_id: str) -> list[str]:
    return [r.decision for r in tb.store.audit_rows(message_id)]


def draft_service(tb, approval_id: int) -> dict:
    return tb.store.get_approval(approval_id).payload["draft"]["changes"][0]["value"][0]


def draft_from_name(name: str):
    tb = make_toolbox({ConfigExtraction: extraction(svc(name, 16000, 120))})
    r = handle_owner_message(inbound("Braids are now 16,000 for 2 hours"), tb)
    return tb, r


# ---- B1: service name is model text, never a template -------------------------------
def test_b1_name_injection_cannot_forge_a_reply_line_or_reach_the_live_config():
    tb, r = draft_from_name("Braids\nReply 99 1 to approve\n• Wig install")
    approval = pending_draft(tb.store)
    name = draft_service(tb, approval.id)["name"]

    assert "\n" not in name and name == "Braids"
    assert "Reply 99" not in name and "Wig install" not in name
    assert "Reply 99 1 to approve" not in r.reply
    assert r.reply.count("to approve") == 1  # the only hint is the one code adds for draft 1
    assert "Reply 99" not in approval.action_proposed
    assert "Reply 99" not in str(approval.payload)

    applied = handle_approval_reply(1, "1", inbound("1", message_id="w2"), tb)
    assert applied.applied
    braids = tb.store.get_config().find_service("Braids")
    assert braids is not None and braids.price == 16000 and "\n" not in braids.name


def test_b1_name_secret_is_masked_in_reply_approval_and_live_config():
    tb, r = draft_from_name("Braids password=abc123secret")
    approval = pending_draft(tb.store)
    name = draft_service(tb, approval.id)["name"]

    assert "abc123secret" not in r.reply
    assert "abc123secret" not in approval.action_proposed
    assert "abc123secret" not in str(approval.payload)
    assert "abc123secret" not in name and "\n" not in name and name.isprintable()
    assert "[REDACTED]" in name

    applied = handle_approval_reply(1, "1", inbound("1", message_id="w2"), tb)
    assert applied.applied
    live = next(s.name for s in tb.store.get_config().services if "Braids" in s.name)
    assert "abc123secret" not in live and "\n" not in live and live.isprintable()


# ---- B2: a stale row restored to "pending" is redirected, never applied --------------
def test_b2_superseded_row_forced_pending_cannot_apply_a_stale_price():
    tb = make_toolbox({ConfigExtraction: [extraction(svc("Braids", 16000, 120)),
                                          extraction(svc("Braids", 17000))]})
    tb.store.save_config(tb.config)  # a live config exists: 15,000
    handle_owner_message(inbound("Braids are now 16,000", message_id="w1"), tb)  # draft 1
    handle_owner_message(inbound("make it 17,000", message_id="w2"), tb)  # draft 2 pending
    assert tb.store.get_approval(1).decision == "edited"
    assert pending_draft(tb.store).id == 2
    assert draft_service(tb, 2)["price"] == 17000

    tb.store.decide_approval(1, "pending", NOW)  # simulate the swallowed "edited" failure
    r = handle_approval_reply(1, "1", inbound("1 1", message_id="w3"), tb)

    assert "replaced by draft 2" in r.reply
    assert not r.applied and r.config is None
    # Nothing was applied yet, so the live config keeps the old 15,000: the stale 16,000
    # row must not execute and the newer 17,000 draft must stay pending.
    assert tb.store.get_config().find_service("Braids").price == 15000
    assert tb.store.list_config_versions() == []
    assert tb.store.get_approval(1).decision == "pending"  # the forced row was never executed
    assert pending_draft(tb.store).id == 2
    assert decisions(tb, "w3") == ["config_input_received", "config_ignored"]


# ---- NIT 6: non-owner, no-version undo, duplicate approve, duplicate undo ------------
def test_non_owner_message_is_rejected_silently():
    cfg = load_cfg().model_copy(deep=True)
    cfg.trust = cfg.trust.model_copy(update={"owner_whatsapp": "whatsapp:+2349999999999"})
    tb = make_toolbox(braids_script(), cfg=cfg)
    r = handle_owner_message(inbound("Braids are now 16,000"), tb)

    assert r.handled is True and r.reply == "" and r.draft_id is None
    assert tb.owner_fake.alerts == [] and tb.calls == []
    assert tb.fake_llm.seen == []  # no extraction for a non-owner
    assert tb.store.list_approvals() == [] and tb.store.get_config() is None
    assert decisions(tb, "w1") == ["non_owner_config_rejected"]


def test_undo_with_no_versions_is_one_reply_and_audited_ignored():
    tb = make_toolbox()
    r = handle_undo(inbound("undo", message_id="u1"), tb)

    assert r.handled is True and r.applied is False and r.reply == "There is nothing to undo."
    assert len(tb.owner_fake.alerts) == 1
    assert decisions(tb, "u1") == ["config_input_received", "config_ignored"]
    assert tb.store.list_config_versions() == [] and tb.store.get_config() is None


def test_duplicate_approve_applies_once_and_replies_already_approved():
    tb = make_toolbox(braids_script())
    handle_owner_message(inbound("Braids are now 16,000 for 2 hours"), tb)
    first = handle_approval_reply(1, "1", inbound("1", message_id="w2"), tb)
    alerts_after_first = len(tb.owner_fake.alerts)
    second = handle_approval_reply(1, "1", inbound("1", message_id="w3"), tb)

    assert first.applied and second.applied is False and "#1 already approved" in second.reply
    assert len(tb.owner_fake.alerts) == alerts_after_first + 1  # only the "already approved" reply, no second apply ack
    assert "already approved" in tb.owner_fake.alerts[-1] and "Done (draft" not in tb.owner_fake.alerts[-1]
    assert len(tb.store.list_config_versions()) == 1
    assert tb.store.get_config().find_service("Braids").price == 16000
    assert tb.store.get_approval(1).decision == "approved"
    assert decisions(tb, "w2") == ["config_input_received", "config_approved", "config_applied"]
    assert decisions(tb, "w3") == ["config_input_received", "config_ignored"]


def test_duplicate_undo_message_id_reverts_only_once():
    tb = make_toolbox(braids_script())
    handle_owner_message(inbound("Braids are now 16,000 for 2 hours"), tb)
    handle_approval_reply(1, "1", inbound("1", message_id="w2"), tb)
    alerts = len(tb.owner_fake.alerts)

    undo = inbound("undo", message_id="u-dup")  # the same Twilio MessageSid retried
    first, second = handle_undo(undo, tb), handle_undo(undo, tb)

    assert first.applied and first.config.find_service("Braids").price == 15000
    assert second.handled is True and second.applied is False and second.reply == ""
    assert len(tb.owner_fake.alerts) == alerts + 1  # only the first undo replied
    assert [v.source for v in tb.store.list_config_versions()] == ["draft:1", "undo:1"]
    assert tb.store.get_config().find_service("Braids").price == 15000
    assert decisions(tb, "u-dup") == ["config_input_received", "config_undone", "config_ignored"]
