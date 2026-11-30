"""Owner WhatsApp 'profile' command: read-only, live config, no LLM, no draft. Fakes only. Rules 9, 13."""
from __future__ import annotations

import itertools

import pytest
from fakes import NOW, OWNER, make_app_client, make_toolbox, make_twilio_toolbox, owner_form, post_signed

from backoffice.contracts.config import ConfigExtraction, Service, ServiceDraft
from backoffice.contracts.llm_steps import OwnerIntent
from backoffice.contracts.tools import MediaItem, OwnerInbound
from backoffice.core import owner_text as OT
from backoffice.core.owner_commands import handle_owner_message as owner_cmd

_ids = itertools.count(1)
JPG = b"\xff\xd8\xff\xe0" + b"jpeg-bytes" * 8


def say(tb, text, media=None, from_number=None):
    n = len(tb.owner_fake.alerts)
    owner_cmd(OwnerInbound(message_id=f"p{next(_ids)}", from_number=from_number or OWNER, body=text,
                           media=media or [], received_at=NOW), tb)
    return tb.owner_fake.alerts[n:]


def decisions(tb):
    return [r.decision for r in tb.store.audit_rows()]


@pytest.mark.parametrize("text", ["profile", " Profile! ", "SERVICES", "my profile", "prices?"])
def test_profile_variants_show_setup_without_llm_or_draft(text):
    tb = make_toolbox()
    out = say(tb, text)
    assert len(out) == 1
    m = out[0]
    for want in ("Glow Studio Lagos", "NGN 15,000", "180 min", "box braids", "Sun: closed"):
        assert want in m, want
    assert tb.fake_llm.seen == []
    assert tb.store.list_approvals("pending") == [] and tb.store.list_approvals("approved") == []
    assert "owner_profile" in decisions(tb)


def test_owner_number_masked():
    tb = make_toolbox()
    m = say(tb, "profile")[0]
    assert "***" + OWNER[-3:] in m and OWNER not in m and OWNER[-10:] not in m


def test_profile_reflects_config_after_approved_price_change():
    tb = make_toolbox({ConfigExtraction: ConfigExtraction(
        services=[ServiceDraft(name="Braids", price=16000, duration_min=180, confidence=0.95)],
        hours=[], questions=[]), OwnerIntent: OwnerIntent(kind="setup_change", confidence=0.9)})
    assert "Draft 1" in say(tb, "Braids now 16000")[-1]
    say(tb, "1 1")
    m = say(tb, "profile")[0]
    assert "NGN 16,000" in m and "NGN 15,000" not in m and "Haircut" in m  # other services kept


def test_many_services_split_every_line_intact():
    tb = make_toolbox()
    svcs = [Service(name=f"Service number {i:03d}", price=1000 + i, duration_min=30 + i % 5, aliases=["alias x"])
            for i in range(100)]
    tb.config = tb.config.model_copy(update={"services": svcs})
    out = say(tb, "profile")
    assert len(out) > 1 and all(len(p) <= 1200 for p in out)
    lines = [ln for p in out for ln in p.splitlines()]
    for s in svcs:
        want = f"- {s.name}: NGN {s.price:,.0f}, {s.duration_min} min (also: alias x)"
        assert want in lines, want  # present whole, never cut across messages


def test_media_with_profile_body_goes_to_onboarding():
    tb = make_toolbox()
    say(tb, "profile", media=[MediaItem(content_type="image/jpeg", data=JPG)])
    assert "owner_profile" not in decisions(tb)
    assert any(s is ConfigExtraction for s, _ in tb.fake_llm.seen)


def test_profile_please_is_not_the_command():
    tb = make_toolbox()
    out = say(tb, "profile please")
    assert "owner_profile" not in decisions(tb) and not any("*Services*" in m for m in out)


def test_non_owner_via_signed_webhook_gets_no_profile(monkeypatch):
    tb, send, _ = make_twilio_toolbox()
    c = make_app_client(tb, monkeypatch)
    post_signed(c, owner_form("profile", from_="whatsapp:+2349999999999"))
    assert send.sent == [] and "owner_profile" not in decisions(tb)
    post_signed(c, owner_form("profile", sid="SM2"))  # control: the owner does get it
    assert any("Glow Studio Lagos" in b for _, b in send.sent)


def test_help_lists_profile_and_undo():
    h = OT.commands()
    assert "*profile*" in h and "*undo*" in h


def test_markup_in_service_name_is_escaped():
    tb = make_toolbox()
    tb.config = tb.config.model_copy(update={"services": [Service(name="*Bold_Name*", price=1, duration_min=5)]})
    m = say(tb, "profile")[0]
    assert "BoldName" in m and "*Bold" not in m and "_Name" not in m
