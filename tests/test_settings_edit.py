"""settings-edit: editable settings pages (plan docs/plans/settings-edit.md, test list 1-19, Decisions 1-4).

No network, no live API. Reuses the World harness (fake Telegram call_fn, in-memory store, recording fakes) from
tests/test_onboarding_live.py. Rule 14: nothing here may change the live config before the owner's Approve.
"""
import json
import re
from pathlib import Path

import pytest
from fakes import NOW, booking_item, booking_script, make_toolbox, pending_booking_approval, seed_booking, seed_client
from test_onboarding_live import OWNER, VALID, World, _env, mk, w  # noqa: F401  (fixtures)

from backoffice.contracts.config import ConfigDraft, FieldChange, BusinessConfig, apply_draft
from backoffice.contracts.tools import OwnerInbound
from fakes import owner_cmd
from backoffice.core.pipeline import process_input
from backoffice.onboarding import apply as ap
from backoffice.onboarding import draft, web
from backoffice.scheduler.jobs import run_due

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "src" / "backoffice" / "monitor" / "web"
JS = (WEB / "app" / "app.js").read_text(encoding="utf-8")
PROFILE = (WEB / "onboarding" / "profile.html").read_text(encoding="utf-8")


# ------------------------------------------------------------------ helpers
def rows(cfg, skip=()):
    return [{"name": s.name, "price": s.price, "duration_min": s.duration_min, "aliases": list(s.aliases)}
            for s in cfg.services if s.name not in skip]


def day_hours(cfg, **over):
    out = {d: [{"open": r.open, "close": r.close} for r in cfg.hours.get(d, [])]
           for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
    out.update(over)
    return {"hours": out, "appointment_minutes": cfg.appointment_minutes, "buffer_minutes": cfg.buffer_minutes}


def fc(path, value):
    return FieldChange(path=path, value=value, confidence=1.0, source="text")


def approved(*changes):
    return ConfigDraft(changes=list(changes), status="approved")


def changes_of(w, aid):
    return ap.draft_from(w.store.get_approval(aid)).changes


def paths(changes):
    return [c.path for c in changes]


def staged(w, *secs):
    return {k: v for k, v in web.staged_sections(w.tb).items() if k in secs and v}


# ------------------------------------------------------------------ 1, 2: business email is server side
def test_01_profile_ignores_posted_email_and_stages_none():
    out = web._profile({"business_name": "Z", "email": "evil@evil.test", "phone": "1", "address": "a", "signature": "s"})
    assert "email" not in out and out == {"business_name": "Z", "phone": "1", "address": "a", "signature": "s"}
    # even a malformed posted email is tolerated and ignored (no error, no echo)
    out = web._profile({"business_name": "Z", "email": "a b@@", "signature": "s"})
    assert "email" not in out


def test_01_changes_use_google_email_only(w):
    cfg = w.tb.config
    st = {"profile": {"business_name": cfg.business_name, "phone": cfg.contact.phone, "address": cfg.contact.address,
                      "signature": cfg.signature, "email": "evil@evil.test"}}
    assert web.changes_from_sections(st, cfg) == []  # no google account: email kept, nothing changes
    ch = web.changes_from_sections(st, cfg, "Owner@Gmail.Test")
    assert len(ch) == 1 and ch[0].path == "contact" and ch[0].value["email"] == "owner@gmail.test"
    assert ch[0].value["phone"] == cfg.contact.phone
    for bad in ("nope", "a b@c.d", "@x.y", "x@", "a@@b", "", None):
        got = web.changes_from_sections(st, cfg, bad)
        assert got == [], bad  # falls back to the existing email


def test_02_submit_reads_kv_google_account_and_ignores_staged_email(w):
    cfg = w.tb.config
    body = {"business_name": cfg.business_name, "phone": "0800", "address": cfg.contact.address, "signature": cfg.signature,
            "email": "attacker@evil.test"}
    assert w.put("profile", body).status_code == 200
    assert "email" not in staged(w, "profile")["profile"]["data"]
    # an old staged blob that DID carry an email must not reach a change
    w.store.kv_set("onb_staged:profile", json.dumps({"section": "profile", "saved_at": NOW.isoformat(),
                                                    "data": {**body, "email": "attacker@evil.test"}}))
    w.store.kv_set("google_account", "me@gmail.test")
    r = w.submit()
    assert r.status_code == 200, r.text
    contact = next(c for c in changes_of(w, r.json()["approval_id"]) if c.path == "contact")
    assert contact.value["email"] == "me@gmail.test" and "attacker" not in json.dumps(contact.value)


def test_02_no_google_account_keeps_current_email(w):
    cfg = w.tb.config
    body = {"business_name": cfg.business_name, "phone": "0800", "address": "x", "signature": cfg.signature}
    assert w.put("profile", body).status_code == 200
    r = w.submit()
    contact = next(c for c in changes_of(w, r.json()["approval_id"]) if c.path == "contact")
    assert contact.value["email"] == cfg.contact.email


# ------------------------------------------------------------------ 3: scoped submit
def _two_sections(w):
    cfg = w.tb.config
    assert w.put("profile", {"business_name": "Scoped Co", "phone": "", "address": "", "signature": "Hi"}).status_code == 200
    svc = rows(cfg)
    svc[0]["price"] = 9999
    assert w.put("services", {"services": svc}).status_code == 200


def test_03_scoped_submit_sends_only_the_named_section(w):
    _two_sections(w)
    r = w.c.post("/api/onboarding/submit", json={"sections": ["profile"]})
    assert r.status_code == 200, r.text
    ps = paths(changes_of(w, r.json()["approval_id"]))
    assert "business_name" in ps and "services" not in ps


def test_03_no_sections_sends_everything_staged(w):
    _two_sections(w)
    r = w.submit()
    ps = paths(changes_of(w, r.json()["approval_id"]))
    assert "business_name" in ps and "services" in ps
    # no body at all behaves the same (wizard path, plan test 19)


def test_03_no_body_at_all_is_unchanged_wizard_behaviour(w):
    _two_sections(w)
    r = w.c.post("/api/onboarding/submit", content="", headers={"Content-Type": "application/json"})
    assert r.status_code == 200, r.text
    ps = paths(changes_of(w, r.json()["approval_id"]))
    assert "business_name" in ps and "services" in ps


@pytest.mark.parametrize("body", [{"sections": ["autonomy"]}, {"sections": ["profile", "trust"]}, {"sections": []},
                                  {"sections": "profile"}, {"sections": [1]}, {"sections": {"a": 1}}, {"sections": ["PROFILE"]}])
def test_03_bad_sections_422_nothing_sent(w, body):
    _two_sections(w)
    r = w.c.post("/api/onboarding/submit", json=body)
    assert r.status_code == 422, r.text
    assert w.approvals() == [] and w.api.sends(OWNER) == []


@pytest.mark.parametrize("raw", ["[]", '"x"', "5", "{bad json"])
def test_03_malformed_body_422(w, raw):
    _two_sections(w)
    r = w.c.post("/api/onboarding/submit", content=raw, headers={"Content-Type": "application/json"})
    assert r.status_code == 422, r.text
    assert w.approvals() == []


def test_03_scoped_section_not_staged_is_nothing_staged(w):
    _two_sections(w)
    r = w.c.post("/api/onboarding/submit", json={"sections": ["hours"]})
    assert r.status_code == 409 and r.json()["error"] == "nothing_staged"
    assert w.approvals() == []


# ------------------------------------------------------------------ 4: rule 14 end to end
def test_04_edit_review_submit_is_pending_and_config_unchanged_until_approve(w, monkeypatch):
    calls = []
    real = w.store.save_config
    monkeypatch.setattr(w.store, "save_config", lambda c: (calls.append(c), real(c))[1])
    before = w.store.get_config().model_dump_json()
    assert w.put("profile", {"business_name": "Edited Co", "phone": "", "address": "", "signature": "Hi"}).status_code == 200
    # "review" is client side only: nothing server side changes
    assert w.store.get_config().model_dump_json() == before
    r = w.c.post("/api/onboarding/submit", json={"sections": ["profile"]})
    assert r.status_code == 200 and r.json()["state"] == "pending"
    aid = r.json()["approval_id"]
    assert w.store.get_approval(aid).decision == "pending" and w.store.get_approval(aid).kind == "config_draft"
    assert w.store.get_config().model_dump_json() == before and calls == []
    assert w.tb.config.business_name != "Edited Co"
    assert w.owner_cb(f"a:{aid}:1").status_code == 200
    assert w.store.get_config().business_name == "Edited Co"


# ------------------------------------------------------------------ 5: status states
def test_05_submit_status_states(w):
    assert w.c.get("/api/onboarding/submit/status").json()["state"] == "none"
    w.put("profile", {"business_name": "S1", "phone": "", "address": "", "signature": "Hi"})
    aid = w.c.post("/api/onboarding/submit", json={"sections": ["profile"]}).json()["approval_id"]
    assert w.c.get("/api/onboarding/submit/status").json()["state"] == "pending"
    w.owner_cb(f"a:{aid}:1")
    assert w.c.get("/api/onboarding/submit/status").json() == {"state": "approved", "approval_id": aid}
    assert web.staged_sections(w.tb)["profile"] is None  # staging cleared on approve
    w.put("profile", {"business_name": "S2", "phone": "", "address": "", "signature": "Hi"})
    aid2 = w.c.post("/api/onboarding/submit", json={"sections": ["profile"]}).json()["approval_id"]
    w.owner_cb(f"a:{aid2}:3", uid=501)
    assert w.c.get("/api/onboarding/submit/status").json()["state"] == "rejected"
    assert w.store.get_config().business_name == "S1"


# ------------------------------------------------------------------ 6: hours
def test_06_grouped_hours_expand_to_per_day_payload_and_one_change_per_differing_day(w):
    cfg = w.tb.config
    # Monday to Friday kept as one group, Saturday moves to its own range, Sunday closed
    p = day_hours(cfg, sat=[{"open": "11:00", "close": "15:00"}], sun=[])
    r = w.put("hours", p)
    assert r.status_code == 200, r.text
    assert set(r.json()["data"]["hours"]) == {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
    ch = web.changes_from_sections(staged(w, "hours"), cfg)
    assert paths(ch) == ["hours"] and ch[0].value == {"sat": [{"open": "11:00", "close": "15:00"}]}


def test_06_one_day_split_yields_exactly_one_day_change(w):
    cfg = w.tb.config
    p = day_hours(cfg, wed=[{"open": "09:00", "close": "12:00"}, {"open": "13:00", "close": "18:00"}])
    assert w.put("hours", p).status_code == 200
    ch = web.changes_from_sections(staged(w, "hours"), cfg)
    assert len(ch) == 1 and list(ch[0].value) == ["wed"] and len(ch[0].value["wed"]) == 2


def test_06_group_change_hits_every_day_in_group(w):
    cfg = w.tb.config
    same = [{"open": "08:00", "close": "17:00"}]
    p = day_hours(cfg, mon=same, tue=same, wed=same, thu=same, fri=same)
    assert w.put("hours", p).status_code == 200
    ch = web.changes_from_sections(staged(w, "hours"), cfg)
    assert sorted(next(iter(c.value)) for c in ch) == ["fri", "mon", "thu", "tue", "wed"]


def test_06_invalid_range_422_with_day_key(w):
    cfg = w.tb.config
    r = w.put("hours", day_hours(cfg, mon=[{"open": "10:00", "close": "09:00"}]))
    assert r.status_code == 422 and "hours.mon.0.close" in r.json()["fields"]
    assert not w.kv("onb_staged:hours")


# ------------------------------------------------------------------ 7, 8: validation envelope
def test_07_422_envelope_no_echo_nothing_staged(w):
    secret = "ZZ-ECHO-CHECK-4242"
    r = w.put("services", {"services": [{"name": secret, "price": -5, "duration_min": 30, "aliases": []}],
                           "removed": [secret + "x"]})
    assert r.status_code == 422 and r.json()["error"] == "invalid" and "fields" in r.json()
    assert secret not in r.text and "4242" not in r.text
    assert not w.kv("onb_staged:services")


def test_08_max_follow_ups_above_two_rejected(w):
    r = w.put("rules", {"follow_ups": {"after_days": 3, "max_follow_ups": 3}, "reminder_hours_before": 24})
    assert r.status_code == 422 and "follow_ups.max_follow_ups" in r.json()["fields"]
    assert not w.kv("onb_staged:rules")


# ------------------------------------------------------------------ 9: double send
def test_09_double_send_same_approval_one_owner_message(w):
    w.put("profile", {"business_name": "Dbl Co", "phone": "", "address": "", "signature": "Hi"})
    a = w.c.post("/api/onboarding/submit", json={"sections": ["profile"]}).json()["approval_id"]
    n = len(w.api.sends(OWNER))
    b = w.c.post("/api/onboarding/submit", json={"sections": ["profile"]}).json()["approval_id"]
    assert a == b and len(w.api.sends(OWNER)) == n and len(w.approvals()) == 1


# ------------------------------------------------------------------ 10, 11: views and static checks
def test_10_business_view_returns_google_email_or_null(w):
    j = w.c.get("/api/app/settings/business").json()
    assert j["google_email"] is None
    w.store.kv_set("google_account", "me@gmail.test")
    j = w.c.get("/api/app/settings/business").json()
    assert j["google_email"] == "me@gmail.test"


@pytest.mark.parametrize("sec", ["autonomy", "notifications", "telegram"])
def test_10_read_only_pages_have_no_google_email_or_edit_markup(w, sec):
    r = w.c.get(f"/api/app/settings/{sec}")
    assert r.status_code == 200 and "google_email" not in r.json()
    page = (WEB / "app" / f"settings-{sec}.html").read_text(encoding="utf-8")
    assert "data-edit" not in page and ">Edit<" not in page


def test_10_edit_button_only_on_four_pages():
    m = re.search(r'var EDIT_SECTION = \{([^}]*)\}\[SETTINGS_SECTION\]', JS)
    assert m, "EDIT_SECTION map missing"
    keys = set(re.findall(r"(\w+)\s*:", m.group(1)))
    assert keys == {"business", "services", "hours", "automation"}
    assert not keys & {"autonomy", "notifications", "telegram"}
    assert "if (EDIT_SECTION) { host.appendChild(editBar()); }" in JS
    assert 'btn("Edit"' in JS and 'setAttribute("data-edit"' in JS
    # section map targets
    for page, sec in (("business", "profile"), ("services", "services"), ("hours", "hours"), ("automation", "rules")):
        assert f'{page}: "{sec}"' in m.group(1)
    for k in ("autonomy", "notifications", "telegram"):
        body = JS[JS.index(f'SETTINGS_SECTION === "{k}"'):]
        assert "editBar" not in body[:body.index("} else") if "} else" in body else 400]


def test_11_no_innerhtml_or_html_sinks_in_app_js():
    start = JS.index("settings editing: view -> editing")
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert banned not in JS, banned
        assert banned not in JS[start:], banned


def test_11_profile_html_has_no_email_input():
    assert 'name="email"' not in PROFILE and 'type="email"' not in PROFILE and "f-email" not in PROFILE


@pytest.mark.parametrize("verb,path,body", [("put", "/api/onboarding/profile", {"business_name": "x", "signature": "y"}),
                                            ("post", "/api/onboarding/submit", {"sections": ["profile"]})])
def test_11_unauthenticated_gets_session_error_and_nothing_staged(w, verb, path, body):
    c = w.remote()
    r = getattr(c, verb)(path, json=body)
    assert r.status_code in (401, 403, 302, 307), r.status_code
    assert not w.kv("onb_staged:profile") and w.approvals() == []


# ------------------------------------------------------------------ 13: removal staging
def test_13_removed_staged_with_rows_without_it(w):
    cfg = w.tb.config
    r = w.put("services", {"services": rows(cfg, skip=("Haircut",)), "removed": ["Haircut"]})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["removed"] == ["Haircut"]
    assert all(s["name"] != "Haircut" for s in r.json()["data"]["services"])
    assert w.store.get_config().find_service("Haircut") is not None  # staging never touches the live config


def test_13_name_in_rows_and_removed_is_422(w):
    cfg = w.tb.config
    r = w.put("services", {"services": rows(cfg), "removed": ["haircut"]})
    assert r.status_code == 422 and "services.removed.0" in r.json()["fields"]
    assert not w.kv("onb_staged:services")


@pytest.mark.parametrize("removed", [[""], ["  "], [5], ["x" * 81], ["bad\x07name"], "Haircut", {"a": 1},
                                     [f"S{i}" for i in range(51)]])
def test_13_bad_removed_is_422_nothing_staged(w, removed):
    r = w.put("services", {"services": rows(w.tb.config, skip=("Haircut",)), "removed": removed})
    assert r.status_code == 422 and any(k.startswith("services.removed") for k in r.json()["fields"]), r.text
    assert not w.kv("onb_staged:services")


def test_13_last_service_cannot_be_removed_from_web(w):
    cfg = w.tb.config
    r = w.put("services", {"services": [], "removed": [s.name for s in cfg.services]})
    assert r.status_code == 422 and "services" in r.json()["fields"]
    assert not w.kv("onb_staged:services")


def test_13_over_50_services_rejected(w):
    r = w.put("services", {"services": [{"name": f"S{i}", "price": 1, "duration_min": 5, "aliases": []} for i in range(51)]})
    assert r.status_code == 422 and "services" in r.json()["fields"]


def test_13_wizard_payload_with_fewer_rows_creates_no_removal(w):
    cfg = w.tb.config
    svc = rows(cfg, skip=("Braids", "Cornrows", "Facial"))
    svc[0]["price"] += 1000
    assert w.put("services", {"services": svc}).status_code == 200  # no "removed" key
    ch = web.changes_from_sections(staged(w, "services"), cfg)
    assert len(ch) == 1 and not any(i.get("remove") for c in ch for i in c.value)
    aid = w.c.post("/api/onboarding/submit", json={}).json()["approval_id"]
    w.owner_cb(f"a:{aid}:1")
    assert {s.name for s in w.store.get_config().services} == {s.name for s in cfg.services}  # rule 14 partial update


# ------------------------------------------------------------------ 14: removal changes
def test_14_changes_emit_exact_name_removal_only(w):
    cfg = w.tb.config
    st = {"services": {"services": rows(cfg, skip=("Haircut",)), "removed": ["haircut"]}}
    ch = web.changes_from_sections(st, cfg)
    assert len(ch) == 1 and ch[0].path == "services" and ch[0].value == [{"name": "Haircut", "remove": True}]
    assert ch[0].confidence == 1.0 and ch[0].question is None and ch[0].source == "text"
    from backoffice.contracts.config import unresolved
    assert unresolved(ConfigDraft(changes=ch)) == []


def test_14_alias_never_deletes(w):
    cfg = w.tb.config
    assert cfg.find_service("cut").name == "Haircut"  # alias resolves for lookups ...
    ch = web.changes_from_sections({"services": {"services": rows(cfg), "removed": ["cut", "trim", "colour"]}}, cfg)
    assert ch == []  # ... but never deletes


def test_14_gone_name_skipped_no_error(w):
    cfg = w.tb.config
    ch = web.changes_from_sections({"services": {"services": rows(cfg), "removed": ["Tattoo"]}}, cfg)
    assert ch == []


def test_14_kept_row_beats_removed_in_changes(w):
    cfg = w.tb.config  # a hand-built blob that bypasses validation still never removes a kept row
    ch = web.changes_from_sections({"services": {"services": rows(cfg), "removed": ["Haircut"]}}, cfg)
    assert ch == []


def test_14_duplicate_removed_names_one_change(w):
    cfg = w.tb.config
    ch = web.changes_from_sections({"services": {"services": rows(cfg, skip=("Haircut",)),
                                                 "removed": ["Haircut", "HAIRCUT"]}}, cfg)
    assert len(ch) == 1


# ------------------------------------------------------------------ 15: apply_draft
def test_15_apply_removes_only_named_service_after_approval(w):
    cfg = w.tb.config
    new = apply_draft(cfg, approved(fc("services", [{"name": "haircut", "remove": True}])))
    assert new.find_service("Haircut") is None
    assert [s.model_dump() for s in new.services] == [s.model_dump() for s in cfg.services if s.name != "Haircut"]
    for f in ("hours", "follow_ups", "autonomy", "trust", "reminder_hours_before", "appointment_minutes", "buffer_minutes",
              "business_name", "contact", "signature"):
        assert getattr(new, f) == getattr(cfg, f), f
    assert cfg.find_service("Haircut") is not None  # pure: input untouched


def test_15_alias_in_apply_does_not_delete(w):
    cfg = w.tb.config
    new = apply_draft(cfg, approved(fc("services", [{"name": "cut", "remove": True}])))
    assert new.services == cfg.services


def test_15_absent_name_noop_and_other_items_still_merge(w):
    cfg = w.tb.config
    new = apply_draft(cfg, approved(fc("services", [{"name": "Nope", "remove": True}]),
                                    fc("services", [{"name": "Facial", "price": 13000}])))
    assert new.find_service("Facial").price == 13000 and len(new.services) == len(cfg.services)


@pytest.mark.parametrize("status", ["pending", "rejected"])
def test_15_unapproved_draft_raises_nothing_changes(w, status):
    cfg = w.tb.config
    before = cfg.model_dump_json()
    d = ConfigDraft(changes=[fc("services", [{"name": "Haircut", "remove": True}])], status=status)
    with pytest.raises(ValueError):
        apply_draft(cfg, d)
    assert cfg.model_dump_json() == before


def test_15_removing_every_service_raises_and_old_config_kept(w):
    cfg = w.tb.config
    d = approved(fc("services", [{"name": s.name, "remove": True} for s in cfg.services]))
    with pytest.raises(ValueError, match="every service"):
        apply_draft(cfg, d)
    assert len(cfg.services) == 8


def test_15_remove_is_only_honoured_when_exactly_true(w):
    cfg = w.tb.config
    for flag in ("true", 1, "yes", None, False):
        new = apply_draft(cfg, approved(fc("services", [{"name": "Haircut", "remove": flag}])))
        assert new.find_service("Haircut") is not None, flag


def test_15_unresolved_and_protected_still_skipped(w):
    cfg = w.tb.config
    un = FieldChange(path="services", value=[{"name": "Haircut", "remove": True}], confidence=0.3, source="text",
                     question="Remove Haircut?")
    prot = fc("trust", {"owner_telegram_id": 1})
    new = apply_draft(cfg, approved(un, prot))
    assert new.find_service("Haircut") is not None and new.trust == cfg.trust


# ------------------------------------------------------------------ 16: removal end to end
def _stage_removal(w):
    cfg = w.tb.config
    assert w.put("services", {"services": rows(cfg, skip=("Haircut",)), "removed": ["Haircut"]}).status_code == 200
    r = w.c.post("/api/onboarding/submit", json={"sections": ["services"]})
    assert r.status_code == 200, r.text
    return r.json()["approval_id"]


def test_16_send_is_pending_only_approve_deletes_version_and_audit_written(w, monkeypatch):
    saves = []
    real = w.store.save_config
    monkeypatch.setattr(w.store, "save_config", lambda c: (saves.append(c), real(c))[1])
    before = w.store.get_config().model_copy(deep=True)
    aid = _stage_removal(w)
    assert saves == [] and w.store.get_config().find_service("Haircut") is not None
    assert "Removed: Haircut" in "\n".join(m["text"] for m in w.api.sends(OWNER))
    v0 = len(w.store.list_config_versions())
    assert w.owner_cb(f"a:{aid}:1").status_code == 200
    after = w.store.get_config()
    assert after.find_service("Haircut") is None
    assert [s.name for s in after.services] == [s.name for s in before.services if s.name != "Haircut"]
    assert after.hours == before.hours and after.follow_ups == before.follow_ups
    vs = w.store.list_config_versions()
    assert len(vs) == v0 + 1
    v = vs[-1] if vs[-1].approval_id == aid else next(x for x in vs if x.approval_id == aid)
    assert any(s["name"] == "Haircut" for s in v.before["services"])
    assert not any(s["name"] == "Haircut" for s in v.after["services"])
    assert w.audit("config_applied") or any("config" in r.decision for r in w.audit())
    assert w.tb.config.find_service("Haircut") is None  # live toolbox refreshed


def test_16_reject_leaves_haircut(w):
    aid = _stage_removal(w)
    w.owner_cb(f"a:{aid}:3", uid=501)
    assert w.store.get_config().find_service("Haircut") is not None and w.store.list_config_versions() == []


def test_16_superseded_leaves_haircut(w):
    aid = _stage_removal(w)
    w.put("profile", {"business_name": "Other", "phone": "", "address": "", "signature": "Hi"})
    aid2 = w.c.post("/api/onboarding/submit", json={"sections": ["profile"]}).json()["approval_id"]
    assert aid2 != aid
    w.owner_cb(f"a:{aid}:1", uid=502)  # the stale one must do nothing
    assert w.store.get_config().find_service("Haircut") is not None


def test_16_undo_restores_removed_service(w):
    aid = _stage_removal(w)
    w.owner_cb(f"a:{aid}:1")
    assert w.store.get_config().find_service("Haircut") is None
    w.owner_text("undo", OWNER, uid=601)
    back = w.store.get_config().find_service("Haircut")
    assert back is not None and back.price == 5000 and back.duration_min == 45 and back.aliases == ["cut", "trim"]


# ------------------------------------------------------------------ 17: display
def test_17_describe_removed_line():
    cfg = BusinessConfig.model_validate(__import__("fakes").load_cfg().model_dump())
    assert draft.describe(fc("services", [{"name": "Haircut", "remove": True}]), cfg) == "Removed: Haircut"
    out = draft.describe(fc("services", [{"name": "Hair\ncut\x07", "remove": True}]), cfg)
    assert out.startswith("Removed: ") and "\n" not in out and "\x07" not in out and "(new)" not in out
    # a normal update line is unchanged
    assert "Removed" not in draft.describe(fc("services", [{"name": "Haircut", "price": 6000}]), cfg)


def test_17_review_markup_for_removal_uses_textcontent():
    i = JS.index("Removed: ")
    chunk = JS[max(0, i - 600): i + 600]
    assert "innerHTML" not in chunk
    assert "textContent" in JS or "createTextNode" in chunk or "el(" in chunk
    assert "removed" in JS and "This stays removed" in JS


# ------------------------------------------------------------------ 18: aftermath
def _without_haircut(cfg):
    return apply_draft(cfg, approved(fc("services", [{"name": "Haircut", "remove": True}])))


def test_18_stored_rows_keep_their_text_after_deletion(w):
    cid = seed_client(w.store)
    b = seed_booking(w.store, cid, service="Haircut")
    from fakes import seed_quote
    q = seed_quote(w.store, cid, total=5000)
    aid = _stage_removal(w)
    w.owner_cb(f"a:{aid}:1")
    assert w.store.get_config().find_service("Haircut") is None
    assert w.store.bookings_between(NOW - __import__("datetime").timedelta(days=30), NOW + __import__("datetime").timedelta(days=30))[0].service == "Haircut"
    qs = w.store.list_quotes()
    assert qs[0].total == 5000 and qs[0].items[0]["name"] == "Haircut" and qs[0].items[0]["price"] == 5000


def test_18_new_request_for_deleted_service_goes_to_owner_no_price():
    cfg = _without_haircut(__import__("fakes").load_cfg())
    tb = make_toolbox(booking_script(service="Haircut"), cfg=cfg)
    r = process_input(booking_item(), tb)
    assert r.act.outcome == "asked_owner" and "unknown_item" in r.flags
    assert tb.mail.sent == [] and tb.tool_calls("calendar.create_event") == []
    assert all("5,000" not in m["body"] and "5000" not in m["body"] for m in tb.mail.sent)


def test_18_pending_booking_approved_after_deletion_does_not_send():
    from datetime import timedelta  # noqa: F401
    base = make_toolbox()
    aid = pending_booking_approval(base)
    live = make_toolbox(cfg=_without_haircut(base.config), store=base.store)
    owner_cmd(OwnerInbound(from_number=live.config.trust.owner_whatsapp, body=f"{aid} 1", received_at=NOW), live)
    assert base.store.get_approval(aid).decision == "superseded"
    assert live.mail.sent == [] and live.tool_calls("calendar.create_event") == []
    assert any("no longer on your price list" in a and "nothing was sent" in a for a in live.owner_fake.alerts)  # the owner is told, never silent


def test_18_reminder_for_booked_appointment_of_deleted_service_still_fires():
    from datetime import timedelta
    cfg = _without_haircut(__import__("fakes").load_cfg())
    tb = make_toolbox(cfg=cfg)
    cid = seed_client(tb.store)
    b = seed_booking(tb.store, cid, start=NOW + timedelta(hours=12), service="Haircut")
    from fakes import suppress_owner_reports
    suppress_owner_reports(tb.store, NOW)
    assert run_due(tb, NOW) == [f"reminder:{b.id}"] and len(tb.mail.sent) == 1


# ------------------------------------------------------------------ 19: wizard submit includes staged removed
def test_19_submit_without_sections_includes_staged_removed(w):
    cfg = w.tb.config
    w.put("services", {"services": rows(cfg, skip=("Haircut",)), "removed": ["Haircut"]})
    w.put("profile", {"business_name": "Both Co", "phone": "", "address": "", "signature": "Hi"})
    r = w.submit()
    assert r.status_code == 200
    ch = changes_of(w, r.json()["approval_id"])
    assert "business_name" in paths(ch)
    assert any(c.path == "services" and c.value == [{"name": "Haircut", "remove": True}] for c in ch)


# ------------------------------------------------------------------ review round 1 fixes
def _stage_and_submit_removal(w):
    return _stage_removal(w)


def _next_submit_has_no_sections(w):
    r = w.c.post("/api/onboarding/submit", json={})
    return r


def test_r1_rejected_removal_not_resent_by_wizard_submit(w):
    aid = _stage_removal(w)
    w.owner_cb(f"a:{aid}:3", uid=701)
    r = _next_submit_has_no_sections(w)
    assert r.status_code != 200 or "services" not in paths(changes_of(w, r.json()["approval_id"]))
    assert not [m for m in w.api.sends(OWNER) if "Removed: Haircut" in m["text"]][1:]
    assert w.store.get_config().find_service("Haircut") is not None


def test_r1_superseded_removal_not_resent_by_wizard_submit(w):
    aid = _stage_removal(w)
    w.store.decide_approval(aid, "edited", NOW)
    r = _next_submit_has_no_sections(w)
    assert r.status_code != 200 or "services" not in paths(changes_of(w, r.json()["approval_id"]))
    assert not json.loads(w.kv("onb_staged:services") or "{}")


def test_r1_staged_value_changed_after_submit_is_kept(w):
    aid = _stage_removal(w)
    cfg = w.tb.config
    svc = rows(cfg)
    svc[0]["price"] = 7777
    assert w.put("services", {"services": svc}).status_code == 200  # newer staging after submit
    w.owner_cb(f"a:{aid}:3", uid=702)
    w.c.get("/api/onboarding/submit/status")
    kept = json.loads(w.kv("onb_staged:services"))
    assert any(r["price"] == 7777 for r in kept["data"]["services"])


def test_r1_clearing_touches_kv_only_never_save_config(w, monkeypatch):
    saves = []
    monkeypatch.setattr(w.store, "save_config", lambda c: saves.append(c))
    aid = _stage_removal(w)
    w.store.decide_approval(aid, "rejected", NOW)
    assert w.c.get("/api/onboarding/submit/status").json()["state"] == "rejected"
    assert saves == [] and w.store.get_config().find_service("Haircut") is not None
    assert not (w.kv("onb_staged:services") or "")


def test_r1_price_correction_drops_remove_flag():
    cfg = BusinessConfig.model_validate(__import__("fakes").load_cfg().model_dump())
    old = [fc("services", [{"name": "Haircut", "remove": True}])]
    out = draft.merge_changes(old, [fc("services", [{"name": "Haircut", "price": 6000}])], cfg)
    assert len(out) == 1 and "remove" not in out[0].value[0] and out[0].value[0]["price"] == 6000
    cfg2 = apply_draft(cfg, ConfigDraft(changes=out, status="approved"))
    assert cfg2.find_service("Haircut") is not None and cfg2.find_service("Haircut").price == 6000
    # an explicit remove in the new change still wins
    out = draft.merge_changes(old, [fc("services", [{"name": "Haircut", "remove": True}])], cfg)
    assert out[0].value[0].get("remove") is True


def _fn_body(name):
    i = JS.index("function " + name)
    return JS[i:i + 700]


def test_r1_js_review_button_reenable_logic():
    assert "Add or change a service" not in JS
    # delete handler repaints then recomputes the button
    i = JS.index("dr.rows.splice(i, 1);")
    line = JS[i:JS.index("\n", i)]
    assert "paint();" in line and "updateReviewBtn()" in line
    # hours input clears the day-level key too
    assert 'clearErr("hours." + x)' in JS
    # button is disabled only for errors that have a registered field slot
    body = _fn_body("updateReviewBtn")
    assert "ST.reg[k] && ST.reg[k].slot" in body and "disabled" in body


def test_r1_js_business_email_display_and_review():
    assert 'd.google_email || ct.email' in JS
    assert "d.google_email && d.google_email !== c.email" in JS
    assert re.search(r'chg\("Business email", c\.email, d\.google_email\)', JS)


# ------------------------------------------------------------------ round 2 NITs
ONB_JS = (WEB / "onboarding" / "onboarding.js").read_text(encoding="utf-8")
WEB_PY = (ROOT / "src" / "backoffice" / "onboarding" / "web.py").read_text(encoding="utf-8")


def test_n1_state_returns_google_email(w):
    assert w.c.get("/api/onboarding/state").json()["google_email"] is None
    w.store.kv_set("google_account", "owner@glow.example")
    assert w.c.get("/api/onboarding/state").json()["google_email"] == "owner@glow.example"


def test_n2_wizard_review_uses_google_email_and_lists_removed():
    assert "j.google_email" in ONB_JS and "cfg.contact.email" not in ONB_JS
    assert '"Removed: " + n' in ONB_JS and '"Not live until you approve"' in ONB_JS


def test_n3_reset_err_banner_wired():
    assert "function resetErrBanner()" in JS
    m = re.search(r"function clearErr\(key\) \{.*?\n  \}", JS, re.S)
    assert m and "resetErrBanner()" in m.group(0)
    assert re.search(r"function cancelEdit\(\)[^\n]*resetErrBanner\(\)", JS)
    assert re.search(r'ST\.mode = "review";[^\n]*resetErrBanner\(\)', JS)


def test_n4_no_innerhtml():
    assert "innerHTML" not in JS and "innerHTML" not in ONB_JS


def test_n5_submit_reads_raw_sections_once_and_records_it(w, monkeypatch):
    w.put("profile", VALID["profile"]())
    calls, real = [], web._raw_sections

    def spy(tools, st):
        out = real(tools, st)
        calls.append(out)
        return out

    monkeypatch.setattr(web, "_raw_sections", spy)
    res = web._submit(w.tb)
    assert res.ok and len(calls) == 1 and calls[0]
    rec = json.loads(w.kv(web._SUBMIT))
    assert rec["sections"] == calls[0]
    assert "cleared" not in re.search(r"def _submit\(.*?\n    return SubmitResult\(ok=True", WEB_PY, re.S).group(0)


def test_n6_rule14_clear_is_kv_only(w, monkeypatch):
    w.put("profile", VALID["profile"]())
    web._submit(w.tb)
    v = w.store.list_config_versions()
    monkeypatch.setattr(w.store, "save_config", lambda *a, **k: pytest.fail("save_config called"))
    web._clear_decided(w.tb)
    web.staged_sections(w.tb)
    assert w.store.list_config_versions() == v


# ------------------------------------------------------------------ hours grouping (groupHours / groupLabel)
def test_app_js_defines_and_uses_group_helpers():
    assert re.search(r"function\s+groupHours\s*\(", JS)
    assert re.search(r"function\s+groupLabel\s*\(", JS)
    # hours view and editor both go through the shared helper
    assert len(re.findall(r"groupHours\(\s*d\.days\s*\)", JS)) >= 2
    assert "groupLabel(g.days)" in JS
    assert "innerHTML" not in JS


def _run_group_js(days):
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    start = JS.index("var HDAYS")
    end = JS.index("function kv(")
    src = JS[start:end] + "\nreturn {g: groupHours(days).map(function(x){return {days:x.days,open:x.open,label:groupLabel(x.days)};})};"
    script = ("var days=" + json.dumps(days) + ";var out=(function(){" + src + "})();console.log(JSON.stringify(out.g));")
    r = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _day(k, ranges):
    return {"day": k, "ranges": [{"open": o, "close": c} for o, c in ranges]}


def test_group_hours_weekdays_sat_sun_closed():
    wk = [("09:00", "17:00")]
    days = [_day(k, wk) for k in ("mon", "tue", "wed", "thu", "fri")] + [_day("sat", [("10:00", "14:00")]), _day("sun", [])]
    g = _run_group_js(days)
    assert [x["days"] for x in g] == [["mon", "tue", "wed", "thu", "fri"], ["sat"], ["sun"]]
    assert [x["label"] for x in g] == ["Monday to Friday", "Saturday", "Sunday"]
    assert [x["open"] for x in g] == [True, True, False]


def test_group_hours_non_contiguous_uses_comma_list():
    wk = [("09:00", "17:00")]
    days = [_day(k, wk) for k in ("mon", "tue", "wed")] + [_day("thu", [("12:00", "18:00")]), _day("fri", wk)]
    g = _run_group_js(days)
    assert [x["days"] for x in g] == [["mon", "tue", "wed", "fri"], ["thu"]]
    assert [x["label"] for x in g] == ["Monday, Tuesday, Wednesday, Friday", "Thursday"]


# ------------------------------------------------------------------ business_type field
def _prof(cfg, **over):
    return {"business_name": cfg.business_name, "phone": "", "address": "", "signature": "Hi", **over}


def test_bt_put_accepts_strips_and_stages(w):
    cfg = w.tb.config
    assert w.put("profile", _prof(cfg, business_type="  Barber shop  ")).status_code == 200
    assert staged(w, "profile")["profile"]["data"]["business_type"] == "Barber shop"
    assert w.put("profile", _prof(cfg, business_type="x" * 60)).status_code == 200


@pytest.mark.parametrize("val", ["x" * 61, "a\nb", "a\x00b", "a\tb", 123, ["a"], {"a": 1}, True])
def test_bt_put_rejects_bad(w, val):
    r = w.put("profile", _prof(w.tb.config, business_type=val))
    assert r.status_code == 422, (val, r.text)
    assert "business_type" in json.dumps(r.json())
    assert staged(w, "profile") == {}


@pytest.mark.parametrize("body", [{}, {"business_type": None}, {"business_type": ""}, {"business_type": "   "}])
def test_bt_missing_null_empty_never_wipes(w, body):
    cfg = w.tb.config
    assert cfg.business_type
    assert w.put("profile", _prof(cfg, business_name="Renamed Co", **body)).status_code == 200
    assert "business_type" not in staged(w, "profile")["profile"]["data"]
    st = staged(w, "profile")
    ch = web.changes_from_sections(st, cfg)
    assert "business_type" not in paths(ch) and "business_name" in paths(ch)
    r = w.submit()
    assert r.status_code == 200
    assert w.owner_cb(f"a:{r.json()['approval_id']}:1").status_code == 200
    assert w.store.get_config().business_type == cfg.business_type


def test_bt_changes_only_when_nonempty_and_different(w):
    cfg = w.tb.config
    base = {"business_name": cfg.business_name, "phone": cfg.contact.phone, "address": cfg.contact.address,
            "signature": cfg.signature}

    def run(**extra):
        return web.changes_from_sections({"profile": {"saved_at": "", "data": {**base, **extra}}}, cfg)
    assert run() == [] and run(business_type="") == [] and run(business_type="  ") == []
    assert run(business_type=cfg.business_type) == [] and run(business_type=f" {cfg.business_type} ") == []
    ch = run(business_type=" Nail bar ")
    assert [(c.path, c.value) for c in ch] == [("business_type", "Nail bar")]


def test_bt_apply_only_from_approved_and_touches_nothing_else(w):
    cfg = w.tb.config
    pending = ConfigDraft(changes=[fc("business_type", "Nail bar")], status="pending")
    with pytest.raises(Exception):
        apply_draft(cfg, pending)
    new = apply_draft(cfg, approved(fc("business_type", "Nail bar")))
    assert new.business_type == "Nail bar" and cfg.business_type != "Nail bar"
    d_old, d_new = cfg.model_dump(), new.model_dump()
    d_old.pop("business_type"); d_new.pop("business_type")
    assert d_old == d_new


def test_bt_views_return_it(w):
    cfg = w.tb.config
    assert web.config_view(w.tb)["business_type"] == cfg.business_type
    assert w.c.get("/api/app/settings/business").json()["business_type"] == cfg.business_type


def test_bt_describe_and_owner_correction_via_merge(w):
    cfg = w.tb.config
    assert draft.describe(fc("business_type", "Nail bar"), cfg) == "Business type: Nail bar"
    old = [fc("business_type", "Nail bar"), fc("business_name", "X")]
    merged = draft.merge_changes(old, [fc("business_type", "Hair salon")], cfg)
    assert [(c.path, c.value) for c in merged] == [("business_type", "Hair salon"), ("business_name", "X")]
    assert "Business type: Hair salon" in draft.render_summary(ConfigDraft(changes=merged), cfg, 5)


def test_bt_contracts():
    from backoffice.contracts.config import PROTECTED_PATHS, SETUP_FIELDS
    assert "business_type" in SETUP_FIELDS and "business_type" not in PROTECTED_PATHS


def test_bt_db_empty_stays_empty_until_draft(w):
    from backoffice.store.config_loader import load_or_seed_config
    assert w.tb.config.business_type  # yaml has one
    empty = w.tb.config.model_copy(update={"business_type": ""})
    w.store.save_config(empty)
    assert load_or_seed_config(w.store).business_type == ""  # stored wins over yaml
    assert load_or_seed_config(w.store).business_type == ""
    w.store.save_config(apply_draft(empty, approved(fc("business_type", "Nail bar"))))
    assert load_or_seed_config(w.store).business_type == "Nail bar"


def test_bt_profile_html_input():
    m = re.search(r'<input[^>]*name="business_type"[^>]*>', PROFILE)
    assert m and 'maxlength="60"' in m.group(0)


def test_bt_fgrid_view_layout():
    assert 'el("dl", "fgrid")' in JS
    i = JS.index('SETTINGS_SECTION === "business"')
    blk = JS[i:i + 900]
    order = ["Business name", "Business type", "Business email", "Business phone", "Address", "Timezone", "Currency"]
    pos = [blk.index(f'"{k}"') for k in order]
    assert pos == sorted(pos)
    assert '["Address", ct.address, true]' in blk  # full width
    for k in ("Business name", "Business type", "Business email", "Business phone", "Timezone", "Currency"):
        assert not re.search(r'\["%s",[^\]]*,\s*true\]' % k, blk), k
    assert "Assistant name" not in blk and "Assistant name" not in JS
    assert "innerHTML" not in JS
