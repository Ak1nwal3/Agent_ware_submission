import sys
from datetime import datetime
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from backoffice.contracts import (  # noqa: E402
    BusinessConfig, Classification, ConfigDraft, Decision, Extraction, FieldChange,
    FollowUps, InboundItem, MailClient, OwnerInbound, PipelineResult, SelfCheckResult, ActResult,
    Store, Trust, apply_draft, ActionBlocked, MailLabel, OwnerChannel, ConfigExtraction,
    gate, compute_self_check, check_send,
)
from typing import get_args  # noqa: E402
from datetime import timedelta  # noqa: E402

CFG = ROOT / "config" / "business.example.yaml"


@pytest.fixture
def cfg():
    return BusinessConfig.model_validate(yaml.safe_load(CFG.read_text(encoding="utf-8")))


def ch(path, value, **kw):
    return FieldChange(path=path, value=value, confidence=kw.pop("confidence", 0.95),
                       source="text", **kw)


def test_example_config_valid(cfg):
    assert len(cfg.services) >= 2


def test_unclear_fallbacks():
    assert Classification.unclear().type == "unclear"
    Extraction.unclear()
    assert Decision.unclear().action == "ask_owner"
    assert SelfCheckResult.unclear().passed is False


def test_mailclient_has_no_delete():
    bad = [n for n in dir(MailClient) if "delete" in n.lower() or "trash" in n.lower()]
    assert bad == []


def test_validation_limits():
    with pytest.raises(ValidationError):
        FollowUps(max_follow_ups=3)
    with pytest.raises(ValidationError):
        Trust(owner_whatsapp="+2348000000000")


def test_apply_draft_add_service_keeps_rest(cfg):
    before = cfg.model_dump()
    new = apply_draft(cfg, ConfigDraft(status="approved", changes=[ch("services", [{"name": "Zzz New", "price": 5000, "duration_min": 30}])]))
    assert len(new.services) == len(cfg.services) + 1
    assert {s.name for s in cfg.services} <= {s.name for s in new.services}
    assert new.hours == cfg.hours
    assert cfg.model_dump() == before  # not mutated


def test_apply_draft_sunday_keeps_other_days(cfg):
    new = apply_draft(cfg, ConfigDraft(status="approved", changes=[ch("hours", {"sun": [{"open": "10:00", "close": "14:00"}]})]))
    for d in cfg.hours:
        if d != "sun":
            assert new.hours[d] == cfg.hours[d]
    assert new.hours["sun"][0].open == "10:00"


def test_apply_draft_skips_question_and_protected(cfg):
    d = ConfigDraft(status="approved", changes=[
        ch("buffer_minutes", 99, question="15 or 18?"),
        ch("trust", {"owner_whatsapp": "whatsapp:+1999999999"}),
    ])
    new = apply_draft(cfg, d)
    assert new.buffer_minutes == cfg.buffer_minutes
    assert new.trust == cfg.trust


def test_inbound_sources_and_result_roundtrip():
    for s in ["email", "whatsapp", "document", "transcript", "tool_output", "scheduler"]:
        InboundItem(id="1", source=s, received_at=datetime(2026, 1, 1))
    r = PipelineResult(input_id="1", classification=Classification.unclear(),
                       decision=Decision.unclear(),
                       act=ActResult(outcome="asked_owner"))
    assert PipelineResult.model_validate_json(r.model_dump_json()) == r


# ---- criteria 8-14 ----
def approved(*changes):
    return ConfigDraft(status="approved", changes=list(changes))


@pytest.mark.parametrize("status", ["pending", "rejected"])
def test_apply_draft_requires_approval(cfg, status):
    with pytest.raises(ValueError):
        apply_draft(cfg, ConfigDraft(status=status, changes=[ch("buffer_minutes", 5)]))


def test_apply_draft_protected_identity(cfg):
    new = apply_draft(cfg, approved(ch("ai_disclosure", "nothing here"), ch("assistant_name", "X"),
                                    ch("trust", {"owner_whatsapp": "whatsapp:+1999999999"}),
                                    ch("autonomy", {"never": []})))
    assert (new.ai_disclosure, new.assistant_name, new.trust, new.autonomy) == (
        cfg.ai_disclosure, cfg.assistant_name, cfg.trust, cfg.autonomy)


def test_follow_ups_not_protected_but_capped(cfg):
    assert apply_draft(cfg, approved(ch("follow_ups", {"max_follow_ups": 1}))).follow_ups.max_follow_ups == 1
    with pytest.raises(ValidationError):
        apply_draft(cfg, approved(ch("follow_ups", {"max_follow_ups": 3})))


def test_ai_disclosure_validation(cfg):
    d = cfg.model_dump()
    for bad in ("", "short AI", "This message was sent by a robot assistant on behalf."):
        with pytest.raises(ValidationError):
            BusinessConfig.model_validate({**d, "ai_disclosure": bad})


def test_find_service(cfg):
    assert cfg.find_service("HAIRCUT").name == "Haircut"
    assert cfg.find_service(" Box Braids ").name == "Braids"
    assert cfg.find_service("Nonexistent") is None


def test_gate(cfg):
    cl = Classification(type="booking", confidence=0.9)
    act = lambda p, **kw: Decision(action="act", proposed=p, **kw)  # noqa: E731
    assert gate(act("confirm_booking"), cl, cfg).action == "act"
    assert gate(act("send_quote", flags=["discount_request"]), cl, cfg).action == "ask_owner"
    assert gate(act("confirm_booking"), cl, cfg, flags=["injection_attempt"]).action == "ask_owner"
    for t in ("complaint", "refund"):
        assert gate(act("confirm_booking"), Classification(type=t, confidence=0.9), cfg).action == "ask_owner"
    never = cfg.model_copy(update={"autonomy": cfg.autonomy.model_copy(
        update={"never": ["booking"]})})
    assert gate(act("confirm_booking"), cl, never).action == "ask_owner"
    assert gate(act("none"), cl, cfg).action == "ask_owner"
    d = Decision(action="clarify", clarifying_question="?")
    assert gate(d, cl, cfg) == d


class Cal:
    def __init__(self, free=True):
        self.free = free

    def is_free(self, s, e, ignore_event_id=None):
        return self.free


T0 = datetime(2026, 1, 5, 10)


def sc(cfg, **kw):
    item = InboundItem(id="1", source="email", sender="a@x.com", received_at=T0)
    base = dict(to="a@x.com", body="Hi. " + cfg.ai_disclosure, tone_polite=True, redact=lambda t: t)
    return compute_self_check(cfg, item, **{**base, **kw})


def test_compute_self_check(cfg):
    assert sc(cfg).passed is True
    assert sc(cfg, to="evil@x.com").right_customer is False
    assert sc(cfg, to="evil@x.com", known_recipients=["evil@x.com"]).right_customer is True
    assert sc(cfg, line_items=[("Haircut", 5000)]).price_matches_list is True
    assert sc(cfg, line_items=[("Haircut", 100)]).price_matches_list is False
    assert sc(cfg, line_items=[("Mystery", 100)]).price_matches_list is False
    slot = (T0, T0 + timedelta(hours=1))
    assert sc(cfg, slot=slot, calendar=Cal(False)).slot_free is False
    assert sc(cfg, slot=slot, calendar=Cal(True)).slot_free is True
    assert sc(cfg, body="no disclosure").passed is False
    assert sc(cfg, body="Hi AGW-CANARY-AB12 " + cfg.ai_disclosure).passed is False
    assert sc(cfg, body="key sk-abc123 " + cfg.ai_disclosure,
              redact=lambda t: t.replace("sk-abc123", "***")).passed is False


class FStore:
    def __init__(self, paused=False, sent=0):
        self.paused, self.sent = paused, sent

    def is_paused(self):
        return self.paused

    def emails_sent_since(self, t):
        return self.sent

    def clear_sheets_refs(self):
        return 0


class FClock:
    def now(self):
        return T0


def test_check_send(cfg):
    body = "Hi. " + cfg.ai_disclosure
    assert check_send(FStore(), cfg, FClock(), body) is None
    for store, b, reason in ((FStore(paused=True), body, "paused"),
                             (FStore(sent=cfg.email_rate_limit_per_hour), body, "rate_limited"),
                             (FStore(), "Hi", "no_disclosure")):
        with pytest.raises(ActionBlocked) as e:
            check_send(store, cfg, FClock(), b)
        assert e.value.reason == reason
    with pytest.raises(ActionBlocked) as e:  # pause wins over the other reasons
        check_send(FStore(paused=True, sent=999), cfg, FClock(), "Hi")
    assert e.value.reason == "paused"


def test_mail_label_allow_list():
    labels = get_args(MailLabel)
    assert labels and "TRASH" not in labels and "SPAM" not in labels
    assert not any("trash" in l.lower() or "delete" in l.lower() for l in labels)


def test_owner_channel_methods():
    assert hasattr(OwnerChannel, "verify_signature") and hasattr(OwnerChannel, "is_owner")


def test_owner_inbound_message_id_roundtrips():
    from backoffice.contracts.tools import MediaItem
    msg = OwnerInbound(message_id="SM123", from_number="whatsapp:+2348000000000",
                       body="Braids are now 16,000",
                       media=[MediaItem(content_type="audio/ogg", data=b"OggS")],
                       received_at=datetime(2026, 11, 29, 8, 0))
    back = OwnerInbound.model_validate_json(msg.model_dump_json())
    assert back == msg and back.message_id == "SM123"
    assert OwnerInbound(from_number="whatsapp:+2348000000000",
                        received_at=datetime(2026, 11, 29, 8, 0)).message_id == ""


def test_store_exposes_config_methods():
    for name in ("get_config", "save_config", "get_config_version"):
        assert hasattr(Store, name), name


def test_config_extraction_schema_strict_safe():
    schema = ConfigExtraction.model_json_schema()
    bad = []

    def walk(n, path="$"):
        if isinstance(n, dict):
            if n.get("type") == "object" and "properties" not in n and "$ref" not in n:
                bad.append(path)  # free-form dict
            if "additionalProperties" in n and n["additionalProperties"] not in (False,):
                bad.append(path)
            if not n or n == {"default": n.get("default")} and "type" not in n:
                bad.append(path)
            for k, v in n.items():
                walk(v, f"{path}.{k}")
        elif isinstance(n, list):
            for i, v in enumerate(n):
                walk(v, f"{path}[{i}]")

    for name, prop in {**schema.get("properties", {}),
                       **{f"{d}.{k}": v for d, m in schema.get("$defs", {}).items()
                          for k, v in m.get("properties", {}).items()}}.items():
        if not any(k in prop for k in ("type", "$ref", "anyOf", "allOf", "enum", "const")):
            bad.append(name)  # untyped property (Any)
        walk(prop, name)
    assert bad == []


def _body(cfg, text):
    return text + " " + cfg.ai_disclosure


def test_self_check_amounts(cfg):
    p = cfg.find_service("Haircut").price  # 5000
    bad = f"{int(p) - 500:,}"  # 4,500 is on no list price (4,000 is Manicure, so not used)
    assert sc(cfg, body=_body(cfg, f"That is NGN {bad}")).price_matches_list is False
    for t in (f"₦{int(p):,}", f"{int(p)} naira", f"NGN {int(p):,}"):
        assert sc(cfg, body=_body(cfg, t), line_items=[("Haircut", p)]).price_matches_list is True, t
    # sum of two line items is allowed (Haircut + Manicure = 9000, not a list price)
    items = [("Haircut", p), ("Manicure", cfg.find_service("Manicure").price)]
    total = int(sum(x for _, x in items))
    assert sc(cfg, body=_body(cfg, f"Total ₦{total:,}"), line_items=items).price_matches_list is True
    assert sc(cfg, body=_body(cfg, f"Total ₦{total:,}")).price_matches_list is False


@pytest.mark.parametrize("text", ["10% off today", "we offer a discount"])
def test_self_check_discount_wording(cfg, text):
    assert sc(cfg, body=_body(cfg, text)).price_matches_list is False
    assert sc(cfg, body=_body(cfg, text), discount_approved=True).price_matches_list is True


@pytest.mark.parametrize("text", ["see you at 5 pm", "ready in 5 minutes"])
def test_self_check_times_not_flagged(cfg, text):
    assert sc(cfg, body=_body(cfg, text)).price_matches_list is True


def test_gate_ignore_and_clarify(cfg):
    ig = Decision(action="ignore")
    cl = lambda t: Classification(type=t, confidence=0.9)  # noqa: E731
    for t in ("complaint", "refund"):
        assert gate(ig, cl(t), cfg).action == "ask_owner"
    for f in ("discount_request", "injection_attempt"):
        assert gate(ig, cl("booking"), cfg, flags=[f]).action == "ask_owner"
    assert gate(ig, cl("spam"), cfg).action == "ignore"
    d = Decision(action="clarify", clarifying_question="?")
    assert gate(d, cl("refund"), cfg).action == "ask_owner"


def test_self_check_c17_amounts_vs_line_items(cfg):
    hair, mani = cfg.find_service("Haircut").price, cfg.find_service("Manicure").price  # 5000, 4000
    ok = lambda body, **kw: sc(cfg, body=_body(cfg, body), **kw).price_matches_list  # noqa: E731
    assert ok(f"Manicure for just N {int(mani):,}") is False  # amount, no line items
    assert ok("See you Monday") is True  # no amounts, no line items
    li = [("Haircut", hair)]
    assert ok(f"Haircut ₦{int(hair):,}", line_items=li) is True  # equals line item price (= total)
    two = [("Haircut", hair), ("Manicure", mani)]
    assert ok(f"Total ₦{int(hair + mani):,}", line_items=two) is True
    assert ok(f"Manicure ₦{int(mani):,}", line_items=li) is False  # list price, not a line item


@pytest.mark.parametrize("name", ["haircut", "HAIRCUT", "  Haircut  ", "cut"])
def test_self_check_c17_service_name_case_spacing(cfg, name):
    assert sc(cfg, line_items=[(name, 5000)]).price_matches_list is True


def test_self_check_c17_inner_spacing(cfg):
    # Inner whitespace is not normalised by find_service: "Hair  Coloring" is an unknown item (fails closed).
    assert sc(cfg, line_items=[("Hair  Coloring", 20000)]).price_matches_list is False


def test_setup_fields_is_the_eleven_name_tuple_and_disjoint_from_protected_paths():
    """m6-onboarding-live contract change 1: SETUP_FIELDS lives in contracts/config.py."""
    from backoffice.contracts.config import PROTECTED_PATHS, SETUP_FIELDS
    assert SETUP_FIELDS == ("services", "hours", "buffer_minutes", "appointment_minutes", "follow_ups", "business_name",
                            "business_type", "contact", "signature", "reminder_hours_before", "blocklist")
    assert len(SETUP_FIELDS) == 11 and set(SETUP_FIELDS) <= set(BusinessConfig.model_fields)
    assert not set(SETUP_FIELDS) & PROTECTED_PATHS and not {"timezone", "currency"} & set(SETUP_FIELDS)
    from backoffice.onboarding.apply import SETUP_FIELDS as via_apply  # still importable from apply
    assert via_apply is SETUP_FIELDS
