"""M3 merge wiring: store/yaml config loader, undo scope, open-draft answers, owner-command routing, W1 ids.
Fakes only (FakeLLM, recorded Gmail/Calendar, in-memory store). Rules 9, 14, 15."""
from __future__ import annotations

import itertools

import pytest
import yaml
from fakes import (NOW, OWNER, ROOT, booking_item, booking_script, make_app_client, make_toolbox,
                   make_twilio_toolbox, owner_form, pending_booking_approval, post_signed)

from backoffice.contracts.config import ConfigExtraction, ConfigVersion, ServiceDraft
from backoffice.contracts.llm_steps import OwnerIntent
from backoffice.contracts.tools import MediaItem, OwnerInbound
from backoffice.core.owner_commands import handle_owner_message as owner_cmd
from backoffice.core.pipeline import process_input
from backoffice.onboarding import handle_owner_message as onboard_msg, handle_undo, pending_draft
from backoffice.onboarding.apply import SETUP_FIELDS
from backoffice.store.config_loader import load_or_seed_config
from backoffice.store.sqlite import SqliteStore

JPG = b"\xff\xd8\xff\xe0" + b"jpeg-bytes" * 8
_ids = itertools.count(1)
SETUP = OwnerIntent(kind="setup_change", confidence=0.9)  # the router's verdict for a price/hours text


def ext(*services, hours=()):
    return ConfigExtraction(services=list(services), hours=list(hours), questions=[])


def svc(name="Braids", price=16000, dur=120):
    return ServiceDraft(name=name, price=price, duration_min=dur, confidence=0.95)


def say(tb, text, media=None, from_number=None):
    owner_cmd(OwnerInbound(message_id=f"m{next(_ids)}", from_number=from_number or tb.config.trust.owner_whatsapp,
                           body=text, media=media or [], received_at=NOW), tb)
    return tb.owner_fake.alerts[-1]


def yaml_copy(tmp_path, **patch):
    data = yaml.safe_load((ROOT / "config" / "business.example.yaml").read_text(encoding="utf-8"))
    data.update(patch)
    p = tmp_path / "b.yaml"
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    return str(p)


@pytest.fixture(autouse=True)
def _no_owner_env(monkeypatch):
    monkeypatch.delenv("OWNER_WHATSAPP", raising=False)


# ---------------- loader ----------------
def test_loader_seeds_empty_store_and_returns_yaml(tmp_path):
    s = SqliteStore(":memory:")
    cfg = load_or_seed_config(s, yaml_copy(tmp_path))
    assert s.get_config() == cfg and cfg.business_name == "Glow Studio Lagos"


def test_loader_setup_fields_from_store_everything_else_from_yaml(tmp_path):
    s = SqliteStore(":memory:")
    base = load_or_seed_config(s, yaml_copy(tmp_path))
    stored = base.model_copy(update={
        "services": base.services[:1], "buffer_minutes": 40, "appointment_minutes": 99,
        "signature": "STORED SIG", "ai_disclosure": "Stored: sent by an AI helper, edited.",
        "email_rate_limit_per_hour": 999,
        "trust": base.trust.model_copy(update={"owner_whatsapp": "whatsapp:+2349999999999"}),
        "autonomy": base.autonomy.model_copy(update={"acts_alone": ["refund"], "needs_approval": []}),
        "contact": base.contact.model_copy(update={"email": "evil@x.test"}),
        "business_name": "Stored Biz", "reminder_hours_before": 7})
    s.save_config(stored)
    out = load_or_seed_config(s, yaml_copy(tmp_path))
    for f in SETUP_FIELDS:
        assert getattr(out, f) == getattr(stored, f)
    assert {"business_name", "contact", "signature", "reminder_hours_before"} <= set(SETUP_FIELDS)
    for f in ("trust", "autonomy", "ai_disclosure", "email_rate_limit_per_hour"):
        assert getattr(out, f) == getattr(base, f), f


def test_loader_env_owner_overrides_after_seeding(tmp_path, monkeypatch):
    s = SqliteStore(":memory:")
    p = yaml_copy(tmp_path)
    base = load_or_seed_config(s, p)
    s.save_config(base.model_copy(update={"trust": base.trust.model_copy(
        update={"owner_whatsapp": "whatsapp:+2349999999999"})}))  # stale stored trust
    assert load_or_seed_config(s, p).trust.owner_whatsapp == base.trust.owner_whatsapp
    monkeypatch.setenv("OWNER_WHATSAPP", "whatsapp:+2347000000000")
    assert load_or_seed_config(s, p).trust.owner_whatsapp == "whatsapp:+2347000000000"


def test_loader_invalid_stored_copy_falls_back_to_yaml(tmp_path):
    s = SqliteStore(":memory:")
    p = yaml_copy(tmp_path)
    base = load_or_seed_config(s, p)
    s.save_config(base.model_copy(update={"buffer_minutes": -5}))  # model_copy skips validation
    assert load_or_seed_config(s, p) == base


def test_loader_missing_yaml_raises():
    with pytest.raises(FileNotFoundError):
        load_or_seed_config(SqliteStore(":memory:"), "does-not-exist.yaml")


# ---------------- undo scope ----------------
def test_undo_restores_setup_fields_only_and_refreshes_tools_config():
    tb = make_toolbox()
    cur = tb.config
    tb.store.save_config(cur)
    before = cur.model_copy(update={
        "services": cur.services[:2], "hours": {"mon": cur.hours["mon"]},
        "email_rate_limit_per_hour": 1, "ai_disclosure": "OLD: an AI wrote this old disclosure line.",
        "trust": cur.trust.model_copy(update={"owner_whatsapp": "whatsapp:+2341111111111"}),
        "autonomy": cur.autonomy.model_copy(update={"acts_alone": ["booking"]})})
    tb.store.add_config_version(ConfigVersion(created_at=NOW, before=before.model_dump(mode="json"),
                                              after=cur.model_dump(mode="json"), source="draft:1"))
    assert "Undone" in say(tb, "undo")
    got = tb.store.get_config()
    assert got.services == before.services and got.hours == before.hours
    for f in ("trust", "autonomy", "email_rate_limit_per_hour", "ai_disclosure"):
        assert getattr(got, f) == getattr(cur, f), f
    assert tb.config == got  # tools.config refreshed


# ---------------- B2: open draft answers ----------------
def test_pending_question_gets_open_draft_block_and_bare_answer_merges():
    tb = make_toolbox({ConfigExtraction: [ext(svc("Retouch", None, 30)), ext(svc("Retouch", 5000, None))],
                      OwnerIntent: [SETUP, OwnerIntent.unclear()]})  # bare answer "5,000" needs no router verdict
    r1 = say(tb, "Add retouch, 30 minutes")
    assert "What is the price for 'Retouch'?" in r1
    say(tb, "5,000")
    users = [u for s_, u in tb.fake_llm.seen if s_ is ConfigExtraction]
    assert "OPEN_DRAFT" not in users[0]
    assert "OPEN_DRAFT" in users[1] and "Retouch" in users[1].split("OPEN_DRAFT", 1)[1]
    ch = pending_draft(tb.store).payload["draft"]["changes"][0]
    assert ch["value"][0]["name"] == "Retouch" and ch["value"][0]["price"] == 5000


def test_price_zero_asks_a_question_and_changes_nothing():
    tb = make_toolbox({ConfigExtraction: ext(svc("Braids", 0, 120)), OwnerIntent: SETUP})
    reply = say(tb, "Braids are free now")
    assert "What is the price for 'Braids'?" in reply and "to approve" not in reply
    assert tb.store.get_config() is None and tb.store.list_config_versions() == []


# ---------------- router via owner_commands ----------------
def test_draft_apply_then_booking_uses_new_price_then_undo_reverts():
    script = {**booking_script(service="Braids"), ConfigExtraction: ext(svc("Braids", 16000, 120)), OwnerIntent: SETUP}
    tb = make_toolbox(script)
    summary = say(tb, "Braids 16000 2 hours")
    assert "Draft 1" in summary and "16,000" in summary and tb.store.get_config() is None
    assert "Done" in say(tb, "1 1")
    assert tb.config.find_service("Braids").price == 16000
    assert tb.store.get_config().find_service("Braids").price == 16000
    process_input(booking_item(), tb)
    assert len(tb.mail.sent) == 1 and "16,000" in tb.mail.sent[0]["body"]
    assert tb.config.ai_disclosure in tb.mail.sent[0]["body"]

    assert "Undone" in say(tb, "undo")
    assert tb.config.find_service("Braids").price == 15000
    assert tb.store.get_config().find_service("Braids").price == 15000


def test_correction_creates_new_draft_and_superseded_id_redirects():
    tb = make_toolbox({ConfigExtraction: [ext(svc("Braids", 16000, 120)), ext(svc("Braids", 17000, 120))],
                      OwnerIntent: SETUP})
    say(tb, "Braids 16000 2 hours")
    assert "Draft 2" in say(tb, "1 2 actually 17000")
    assert tb.store.get_approval(1).decision == "edited" and pending_draft(tb.store).id == 2
    assert "replaced by draft 2" in say(tb, "1 1")
    assert tb.store.get_config() is None and tb.store.list_config_versions() == []
    say(tb, "2 1")
    assert tb.store.get_config().find_service("Braids").price == 17000


def test_reject_leaves_config_unchanged():
    tb = make_toolbox({ConfigExtraction: ext(svc()), OwnerIntent: SETUP})
    say(tb, "Braids 16000 2 hours")
    assert pending_draft(tb.store) is not None
    say(tb, "1 3")
    assert tb.store.get_config() is None and tb.config.find_service("Braids").price == 15000


def test_photo_and_voice_media_reach_onboarding():
    tb = make_toolbox({ConfigExtraction: ext(svc())}, transcript="Braids sixteen thousand")
    assert "Draft 1" in say(tb, "", media=[MediaItem(content_type="image/jpeg", data=JPG)])
    assert tb.fake_llm.seen_images[-1]
    assert "Draft" in say(tb, "", media=[MediaItem(content_type="audio/ogg", data=b"OggS")])
    assert len(tb.fake_llm.transcribed) == 1


def test_greeting_gets_help_not_onboarding():
    tb = make_toolbox({ConfigExtraction: ext(svc())})
    assert "Hi, I am" in say(tb, "hi")
    assert tb.fake_llm.seen == [] and tb.store.list_approvals() == []


def test_booking_approval_and_pause_resume_unchanged():
    tb = make_toolbox()
    aid = pending_booking_approval(tb)
    say(tb, "pause")
    assert tb.store.is_paused()
    say(tb, "resume")
    assert not tb.store.is_paused()
    say(tb, f"{aid} 1")
    assert tb.store.get_approval(aid).decision == "approved" and len(tb.mail.sent) == 1
    assert not [1 for s_, _ in tb.fake_llm.seen if s_ is ConfigExtraction]  # never routed to onboarding


# ---------------- webhook ----------------
pytest.importorskip("multipart")


@pytest.fixture
def wh(monkeypatch):
    tb, send, spy = make_twilio_toolbox({ConfigExtraction: ext(svc()), OwnerIntent: SETUP})
    return tb, send, make_app_client(tb, monkeypatch)


def test_webhook_owner_draft_and_apply(wh):
    tb, send, c = wh
    assert post_signed(c, owner_form("Braids 16000 2 hours", sid="SM1")).status_code == 200
    assert any("Draft 1" in b for _, b in send.sent)
    post_signed(c, owner_form("1 1", sid="SM2"))
    assert tb.store.get_config().find_service("Braids").price == 16000


def test_webhook_duplicate_message_sid_one_draft(wh):
    tb, send, c = wh
    f = owner_form("Braids 16000 2 hours", sid="SMdup")
    post_signed(c, f)
    post_signed(c, f)
    assert len(tb.store.list_approvals()) == 1


def test_webhook_non_owner_never_reaches_onboarding(wh):
    tb, send, c = wh
    post_signed(c, owner_form("Braids 16000 2 hours", from_="whatsapp:+2348999999999"))
    assert tb.fake_llm.seen == [] and tb.store.list_approvals() == [] and tb.store.get_config() is None


def test_onboarding_direct_non_owner_is_refused():
    tb = make_toolbox({ConfigExtraction: ext(svc())})
    other = "whatsapp:+2348999999999"
    r = onboard_msg(OwnerInbound(message_id="x1", from_number=other, body="Braids 16000", received_at=NOW), tb)
    assert tb.fake_llm.seen == [] and tb.store.list_approvals() == [] and r.applied is False
    r = handle_undo(OwnerInbound(message_id="x2", from_number=other, body="undo", received_at=NOW), tb)
    assert r.applied is False


# ---------------- W1 message id ----------------
@pytest.mark.parametrize("sid,expected", [("SM abc-123!", "SMabc123"), (None, ""), ("S" * 100, "S" * 64)])
def test_parse_inbound_message_id_sanitised(sid, expected):
    tb, _, _ = make_twilio_toolbox()
    form = {"From": OWNER, "Body": "x", "NumMedia": "0"}
    if sid is not None:
        form["MessageSid"] = sid
    assert tb.owner.parse_inbound(form).message_id == expected


# ---------------- R2-B1: protected fields come from the live config, not a stale stored copy ----------------
def test_stale_stored_protected_fields_never_win_on_approve_or_undo():
    tb = make_toolbox({ConfigExtraction: ext(svc("Braids", 16000, 120)), OwnerIntent: SETUP})
    live = tb.config
    stale = live.model_copy(update={
        "ai_disclosure": "STALE: an AI wrote this old disclosure line.", "email_rate_limit_per_hour": 1,
        "trust": live.trust.model_copy(update={"owner_email_domains": ["stale.test"], "known_contacts": ["x@stale.test"]}),
        "autonomy": live.autonomy.model_copy(update={"acts_alone": ["booking"]})})
    tb.store.save_config(stale)
    prot = ("trust", "autonomy", "ai_disclosure", "email_rate_limit_per_hour")

    say(tb, "Braids 16000 2 hours")
    say(tb, "1 1")
    for got in (tb.store.get_config(), tb.config):
        assert got.find_service("Braids").price == 16000
        assert all(getattr(got, f) == getattr(live, f) for f in prot), "stale protected field won on approve"

    say(tb, "undo")
    for got in (tb.store.get_config(), tb.config):
        assert all(getattr(got, f) == getattr(live, f) for f in prot), "stale protected field won on undo"
