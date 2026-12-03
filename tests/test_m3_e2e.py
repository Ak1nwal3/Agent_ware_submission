"""M3 criterion 14: a config change is live for the next customer email; undo reverts it."""
from __future__ import annotations

from fakes import NOW, booking_script, mail_message, make_toolbox

from backoffice.contracts.config import ConfigExtraction, ServiceDraft
from backoffice.contracts.tools import OwnerInbound
from fakes import onboarding_entries
handle_owner_message, handle_approval_reply, handle_undo = onboarding_entries()
from backoffice.scheduler.poll import poll_once

OWNER = "whatsapp:+2348000000000"


def owner_msg(body: str, message_id: str) -> OwnerInbound:
    return OwnerInbound(message_id=message_id, from_number=OWNER, body=body, received_at=NOW)


def approve_braids_16000(tb) -> None:
    """Owner text update -> draft -> "<id> 1"; the store is now the source of truth."""
    script = {ConfigExtraction: ConfigExtraction(
        services=[ServiceDraft(name="Braids", price=16000, confidence=0.95)])}
    tb.fake_llm.script.update(script)
    handle_owner_message(owner_msg("Braids are now 16,000", "cfg1"), tb)
    result = handle_approval_reply(1, "1", owner_msg("1", "cfg2"), tb)
    assert result.applied and result.config.find_service("Braids").price == 16000


def booking_reply(tb, mail_id: str) -> str:
    """Fresh toolbox built from store.get_config(): the next customer email is priced live."""
    live = make_toolbox(booking_script(service="Braids"), cfg=tb.store.get_config(), store=tb.store)
    live.mail.inbox.append(mail_message(id=mail_id, subject="Braids booking",
                                        body="Can I book braids tomorrow at 2pm? Ada"))
    assert poll_once(live) == 1
    assert len(live.mail.sent) == 1
    assert live.config.ai_disclosure in live.mail.sent[0]["body"]
    return live.mail.sent[0]["body"]


def test_new_price_is_used_for_the_next_booking_email():
    tb = make_toolbox()
    approve_braids_16000(tb)

    body = booking_reply(tb, "b1")
    assert "NGN 16,000" in body
    assert "NGN 15,000" not in body


def test_undo_brings_the_old_price_back_for_the_next_booking_email():
    tb = make_toolbox()
    approve_braids_16000(tb)
    assert "NGN 16,000" in booking_reply(tb, "b1")

    undo = handle_undo(owner_msg("undo", "cfg3"), tb)
    assert undo.applied and undo.config.find_service("Braids").price == 15000

    body = booking_reply(tb, "b2")
    assert "NGN 15,000" in body
    assert "NGN 16,000" not in body
