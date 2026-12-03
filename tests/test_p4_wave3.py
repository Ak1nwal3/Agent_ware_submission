"""exec-p4 wave 3: owner-proof enforcement at the real edges, blocklist surfaces, provenance, grep guards."""
import json
import re
from datetime import timedelta
from pathlib import Path

import pytest
from fakes import (MONITOR_TOKEN, NOW, OWNER, as_web_owner, booking_item, booking_script, make_app_client,
                   make_toolbox, make_twilio_toolbox, owner_cmd, owner_form, owner_proof, post_signed)

from backoffice.contracts.actions import Action, BlocklistChangeArgs, Provenance, ServiceSwitchArgs, SetPauseArgs
from backoffice.contracts.tools import OwnerInbound
from backoffice.core import executor as X
from backoffice.core import proof as P
from backoffice.core.pipeline import process_input
from backoffice.onboarding.apply import current_config

pytest.importorskip("multipart")
SRC = Path(__file__).resolve().parent.parent / "src" / "backoffice"
BEARER = {"Authorization": f"Bearer {MONITOR_TOKEN}"}


def audits(tb, name):
    return [r for r in tb.store.audit_rows() if r.decision == name]


def web_client(tb, mp):
    from fastapi.testclient import TestClient

    import backoffice.app as appmod
    make_app_client(tb, mp)
    return TestClient(appmod.app, base_url="http://localhost", client=("127.0.0.1", 50000), follow_redirects=False,
                      headers=BEARER)


# ---------------------------------------------------------------- 16/19: forged inbound refused, nothing runs
def _pause_msg(tb, proof, mid="f1", frm=None):
    return OwnerInbound(message_id=mid, from_number=frm or tb.config.trust.owner_whatsapp, body="pause",
                        received_at=NOW, proof=proof)


def _refused(tb):
    assert not tb.store.is_paused() and tb.owner_fake.alerts == []
    assert audits(tb, "owner_proof_refused")


def test_expired_proof_refused(monkeypatch):
    tb = make_toolbox()
    p = owner_proof(tb)
    real = P._now
    monkeypatch.setattr(P, "_now", lambda: real() + timedelta(minutes=30, seconds=1))
    handle = __import__("backoffice.core.owner_commands", fromlist=["x"]).handle_owner_message
    handle(_pause_msg(tb, p), tb)
    assert not tb.store.is_paused() and audits(tb, "owner_proof_refused")
    assert len(tb.owner_fake.alerts) == 1 and "Command failed" in tb.owner_fake.alerts[0]  # a late genuine command is told


def test_replayed_nonce_refused_and_runs_once():
    tb = make_toolbox()
    p = owner_proof(tb)
    owner_cmd(_pause_msg(tb, p, "r1"), tb)
    assert tb.store.is_paused()
    tb.store.set_paused(False)
    owner_cmd(_pause_msg(tb, p, "r2"), tb)  # same proof again
    assert not tb.store.is_paused() and audits(tb, "owner_proof_refused")


def test_non_owner_subject_proof_refused():
    tb = make_toolbox()
    owner_cmd(_pause_msg(tb, P.mint_proof("twilio", "whatsapp:+999"), frm="whatsapp:+999"), tb)
    _refused(tb)


def test_refused_message_id_is_not_burned():
    tb = make_toolbox()
    owner_cmd(_pause_msg(tb, None, "same"), tb)  # no proof -> owner_cmd mints; use raw handler for the forged one
    tb2 = make_toolbox()
    from backoffice.core.owner_commands import handle_owner_message as raw
    raw(_pause_msg(tb2, None, "same"), tb2)
    assert not tb2.store.is_paused()
    raw(_pause_msg(tb2, owner_proof(tb2), "same"), tb2)
    assert tb2.store.is_paused()


@pytest.mark.parametrize("make", [
    lambda: Action(kind="set_pause", origin="owner", provenance="owner:x", input_id="t", args=SetPauseArgs(paused=True)),
    lambda: Action(kind="blocklist_change", origin="web", provenance="web:blocklist", input_id="t",
                   args=BlocklistChangeArgs(op="add", entry="@spam.example")),
    lambda: Action(kind="service_switch", origin="web", provenance="web:service_switch", input_id="t",
                   args=ServiceSwitchArgs(service="gmail", on=False)),
])
@pytest.mark.parametrize("case", ["none", "expired", "tampered", "unaccepted", "wrong_subject"])
def test_executor_refuses_owner_actions_without_valid_proof(make, case, monkeypatch):
    tb = make_toolbox()
    if case == "none":
        pr = None
    elif case == "tampered":
        pr = P.mint_proof("web", P.WEB_SUBJECT).model_copy(update={"mac": "0" * 64})
    elif case == "unaccepted":
        pr = P.mint_proof("web", P.WEB_SUBJECT)
    elif case == "wrong_subject":
        pr = P.mint_proof("twilio", "whatsapp:+999")
    else:
        pr = P.accept(tb, P.mint_proof("web", P.WEB_SUBJECT))
        real = P._now
        monkeypatch.setattr(P, "_now", lambda: real() + timedelta(minutes=11))
    with P.scope(pr):
        o = X.execute(make(), tb)
    assert o.status == "refused" and not tb.store.is_paused()
    assert current_config(tb).blocklist == [] and tb.store.kv_get("svc_off:gmail") in (None, "")


# ---------------------------------------------------------------- 17/20: real webhook routes
def test_twilio_route_valid_owner_command_runs_with_twilio_proof(monkeypatch):
    tb, _send, _spy = make_twilio_toolbox()
    c = make_app_client(tb, monkeypatch)
    seen = []
    import backoffice.core.owner_commands as OC
    real = OC.handle_owner_message
    monkeypatch.setattr(OC, "handle_owner_message", lambda m, t: (seen.append(m), real(m, t))[1])
    assert post_signed(c, owner_form("pause")).status_code == 200
    assert seen and seen[0].proof is not None and seen[0].proof.channel == "twilio"
    assert tb.store.is_paused()


def test_twilio_route_bad_signature_403_and_non_owner_gets_no_proof(monkeypatch):
    tb, _s, _p = make_twilio_toolbox()
    c = make_app_client(tb, monkeypatch)
    assert post_signed(c, owner_form("pause"), sig="bad").status_code == 403
    assert post_signed(c, owner_form("pause", from_="whatsapp:+999")).status_code == 200
    assert not tb.store.is_paused() and audits(tb, "ignored")


def test_telegram_route_valid_owner_command_runs_with_telegram_proof(monkeypatch):
    import test_telegram_channel as T
    tb, ch, api = T.tg_toolbox()
    c = make_app_client(tb, monkeypatch)
    seen = []
    import backoffice.core.owner_commands as OC
    real = OC.handle_owner_message
    monkeypatch.setattr(OC, "handle_owner_message", lambda m, t: (seen.append(m), real(m, t))[1])
    assert T.post(c, T.upd(text="pause")["update"] and json.loads(T.upd(text="pause")["update"])).status_code == 200
    assert seen and seen[0].proof.channel == "telegram" and tb.store.is_paused()


def test_telegram_route_bad_secret_403_stranger_no_proof(monkeypatch):
    import test_telegram_channel as T
    tb, ch, api = T.tg_toolbox()
    c = make_app_client(tb, monkeypatch)
    body = json.loads(T.upd(text="pause")["update"])
    assert T.post(c, body, secret="wrong").status_code == 403
    stranger = json.loads(T.upd(frm=T.OTHER, text="pause")["update"])
    assert T.post(c, stranger).status_code == 200
    assert not tb.store.is_paused()


def test_web_pause_route_uses_web_proof(monkeypatch):
    tb = make_toolbox()
    c = web_client(tb, monkeypatch)
    assert c.post("/api/app/pause", json={}).status_code == 200 and tb.store.is_paused()
    assert c.post("/api/app/resume", json={}).status_code == 200 and not tb.store.is_paused()


def test_web_decide_route_stamps_a_web_proof(monkeypatch):
    from fakes import pending_booking_approval
    tb = make_toolbox()
    aid = pending_booking_approval(tb)
    c = web_client(tb, monkeypatch)
    seen = []
    import backoffice.core.owner_commands as OC
    real = OC.handle_owner_message
    monkeypatch.setattr(OC, "handle_owner_message", lambda m, t: (seen.append(m), real(m, t))[1])
    r = c.post(f"/api/app/approvals/{aid}/decide", json={"choice": "approve"})
    assert r.status_code == 200, r.text
    assert seen[0].proof is not None and seen[0].proof.channel == "web"
    assert tb.store.get_approval(aid).decision == "approved" and len(tb.mail.sent) == 1


# ---------------------------------------------------------------- 18/25: grep guards
def _py():
    return [p for p in SRC.rglob("*.py")]


def test_mint_proof_defined_in_proof_py_and_called_only_in_app_py():
    import ast
    hits = set()
    for p in _py():
        for n in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            name = (n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")) if isinstance(n, ast.Call)                 else n.name if isinstance(n, ast.FunctionDef) else ""
            if name == "mint_proof":
                hits.add(p.relative_to(SRC).as_posix())
    assert hits == {"core/proof.py", "app.py"}, hits


def test_no_svc_off_write_outside_executor():
    bad = [p.relative_to(SRC).as_posix() for p in _py()
           if re.search(r"kv_set\(\s*f?[\"']svc_off", p.read_text(encoding="utf-8")) and p.name != "executor.py"]
    assert bad == [], bad


def test_run_signin_uses_build_service_not_build():
    src = (SRC / "tools" / "google_auth.py").read_text(encoding="utf-8")
    body = src[src.index("def _run_signin"):]
    body = body[:body.find("\ndef ", 10)] if "\ndef " in body[10:] else body
    assert "build_service(" in body and not re.search(r"(?<![\w.])build\(", body)


# ---------------------------------------------------------------- 14: blocked recipients skipped everywhere
def _batch_tb(emails=("ada@example.org", "bola@example.org", "chi@example.org")):
    import test_m2d_owner_tasks as M
    tb = M.mail_tb(emails)
    _, pend = M.preview(tb)
    assert len(pend) == 1
    return tb, pend[0].id, M


def test_owner_batch_skips_a_blocked_recipient_and_says_so_in_chat():
    tb, aid, M = _batch_tb()
    tb.config.blocklist.append("bola@example.org")  # blocked after the plan was made
    out = M.say(tb, f"{aid} 1")
    assert sorted(m["to"] for m in tb.mail.sent) == ["ada@example.org", "chi@example.org"]
    assert "Skipped 1 blocked: bola@example.org" in M.joined(out)


def test_web_approve_of_a_batch_with_blocked_recipient_shows_skipped_in_message(monkeypatch):
    tb, aid, M = _batch_tb()
    tb.config.blocklist.append("bola@example.org")
    c = web_client(tb, monkeypatch)
    r = c.post(f"/api/app/approvals/{aid}/decide", json={"choice": "approve"})
    assert r.status_code == 200, r.text
    assert sorted(m["to"] for m in tb.mail.sent) == ["ada@example.org", "chi@example.org"]
    assert "Skipped 1 blocked" in r.json()["message"], r.json()


def test_reminder_to_a_blocked_address_is_not_sent():
    from test_m4_jobs import reminder_tb
    from backoffice.scheduler.jobs import run_due
    tb, _ = reminder_tb()
    tb.config.blocklist.append("@example.org")
    run_due(tb, NOW)
    assert tb.mail.sent == [] and audits(tb, "blocked_sender")


def test_quote_followup_to_a_blocked_address_is_not_sent():
    from test_m4_jobs import quote_tb
    from backoffice.scheduler.jobs import run_due
    tb, _t, _q = quote_tb()
    tb.config.blocklist.append("ada@example.org")
    run_due(tb, NOW)
    assert tb.mail.sent == [] and audits(tb, "blocked_sender")


def test_blocked_sender_gets_no_client_row():
    tb = make_toolbox(booking_script())
    process_input(booking_item(id="n1", sender="noreply@shop.example"), tb)
    assert [c for c in tb.store.list_clients() if "noreply" in (c.email or "")] == []
    assert tb.mail.sent == []


# ---------------------------------------------------------------- 15: /api/app/blocklist
def test_blocklist_api_list_add_remove_and_errors(monkeypatch):
    tb = make_toolbox()
    c = web_client(tb, monkeypatch)
    assert c.get("/api/app/blocklist").json()["entries"] == []
    r = c.post("/api/app/blocklist", json={"op": "add", "entry": "@Spam.Example"})
    assert r.status_code == 200 and r.json()["entries"] == ["@spam.example"]
    assert c.post("/api/app/blocklist", json={"op": "add", "entry": "@spam.example"}).json()["entries"] == ["@spam.example"]
    assert c.post("/api/app/blocklist", json={"op": "add", "entry": "not an address"}).status_code == 422
    assert c.post("/api/app/blocklist", json={"op": "nuke", "entry": "a@b.example"}).status_code == 422
    assert c.post("/api/app/blocklist", json=[1]).status_code == 422
    assert c.post("/api/app/blocklist", json={"op": "add", "entry": tb.config.contact.email}).status_code == 409
    assert c.post("/api/app/blocklist", json={"op": "remove", "entry": "@spam.example"}).json()["entries"] == []
    assert audits(tb, "execute:blocklist_change:done")


def test_blocklist_api_needs_a_session(monkeypatch):
    from fastapi.testclient import TestClient

    import backoffice.app as appmod
    tb = make_toolbox()
    make_app_client(tb, monkeypatch)
    anon = TestClient(appmod.app, base_url="http://localhost", client=("127.0.0.1", 50000), follow_redirects=False)
    assert anon.get("/api/app/blocklist").status_code in (401, 403)
    assert anon.post("/api/app/blocklist", json={"op": "add", "entry": "@x.example"}).status_code in (401, 403)


# ---------------------------------------------------------------- 2: provenance round trip
@pytest.mark.parametrize("s,kind", [
    ("", "none"), ("gmail:abc", "gmail"), ("approval:7", "approval"), ("approval:7:edit", "approval_edit"),
    ("owner_task:3", "owner_task"), ("job:reminder", "job"), ("owner:confirmed-draft", "owner"),
    ("owner:whatsapp", "owner"), ("web:blocklist", "web"), ("weird text", "legacy"), ("approval:x:edit", "approval"),
    ("gmail:", "gmail"), ("\u00e9:\n", "legacy")])
def test_provenance_round_trip_for_every_legacy_form(s, kind):
    p = Provenance.parse(s)
    assert str(p) == s and p.kind == kind
    a = Action(kind="set_pause", origin="owner", provenance=s, input_id="t", args=SetPauseArgs(paused=True))
    assert a.provenance == p
    assert Action.model_validate_json(a.model_dump_json()).provenance == p
    assert json.loads(a.model_dump_json())["provenance"] == s


# ---------------------------------------------------------------- 1: old rows load
def test_old_rows_load_with_new_fields_defaulted():
    from fakes import load_cfg, mail_message

    from backoffice.contracts.actions import ApprovedAction
    from backoffice.contracts.config import BusinessConfig
    from backoffice.contracts.pipeline import InboundItem
    new_mail = {"auth", "auth_detail", "reply_to", "from_me"}
    m = mail_message().model_dump(mode="json")
    from backoffice.contracts.tools import MailMessage
    old = MailMessage.model_validate({k: v for k, v in m.items() if k not in new_mail})
    assert old.auth == "none" and old.reply_to == "" and old.from_me is False
    it = booking_item().model_dump(mode="json")
    it = InboundItem.model_validate({k: v for k, v in it.items() if k not in ("auth", "auth_detail", "reply_to")})
    assert it.auth == "none"
    ob = OwnerInbound(from_number="x", body="b", received_at=NOW).model_dump(mode="json")
    assert OwnerInbound.model_validate({k: v for k, v in ob.items() if k != "proof"}).proof is None
    d = load_cfg().model_dump(mode="json")
    d.pop("blocklist", None)
    assert BusinessConfig.model_validate(d).blocklist == []
    row = json.loads(Action(kind="set_pause", origin="owner", provenance="owner:whatsapp", input_id="t",
                            args=SetPauseArgs(paused=True)).model_dump_json())
    assert str(Action.model_validate(row).provenance) == "owner:whatsapp"
    assert ApprovedAction.model_validate({"proposed": "none", "type": "other"}).auth == "none"


# ---------------------------------------------------------------- 3: blocklist survives load_or_seed_config
def test_blocklist_survives_load_or_seed_config_and_is_versioned(tmp_path):
    from backoffice.store.config_loader import load_or_seed_config
    from backoffice.store.sqlite import SqliteStore
    st = SqliteStore(str(tmp_path / "b.db"))
    cfg = load_or_seed_config(st, "config/business.example.yaml")
    assert cfg.blocklist == []
    tb = make_toolbox(store=st)
    owner_cmd(OwnerInbound(message_id="b1", from_number=tb.config.trust.owner_whatsapp, body="block @spam.example",
                           received_at=NOW), tb)
    assert load_or_seed_config(st, "config/business.example.yaml").blocklist == ["@spam.example"]
    v = st.list_config_versions()[-1]
    assert "blocklist" in v.after and v.before.get("blocklist") in ([], None)
    assert "@spam.example" in v.after["blocklist"]


# ---------------------------------------------------------------- 22/23: cleanup and scope
def test_nonce_table_prunes_and_is_capped(monkeypatch):
    tb = make_toolbox()
    P._accepted.clear()
    monkeypatch.setattr(P, "_MAX_NONCES", 5)
    for _ in range(8):
        P.accept(tb, P.mint_proof("web", P.WEB_SUBJECT))
    assert len(P._accepted) <= 5
    real = P._now
    monkeypatch.setattr(P, "_now", lambda: real() + timedelta(minutes=9, seconds=59))
    P.accept(tb, P.mint_proof("web", P.WEB_SUBJECT))
    monkeypatch.setattr(P, "_now", lambda: real() + timedelta(minutes=31))
    P.accept(tb, P.mint_proof("web", P.WEB_SUBJECT))
    assert len(P._accepted) == 2  # the 8 early nonces expired and were dropped; the +9:59 and +31:00 ones remain


def test_future_proof_beyond_skew_fails(monkeypatch):
    tb = make_toolbox()
    p = P.mint_proof("web", P.WEB_SUBJECT)
    real = P._now
    monkeypatch.setattr(P, "_now", lambda: real() - timedelta(seconds=31))
    with pytest.raises(P.ProofError):
        P.accept(tb, p)


def test_ctx_proof_only_inside_scope_and_scheduler_owner_actions_refused():
    tb = make_toolbox()
    it = booking_item()
    assert X.Ctx(it, tb, origin="owner").proof is None
    with P.scope(P.accept(tb, owner_proof(tb))) as _:
        assert X.Ctx(it, tb, origin="owner").proof is not None
    assert X.Ctx(it, tb, origin="owner").proof is None
    o = X.execute(Action(kind="set_pause", origin="scheduler", provenance="job:x", input_id="t",
                         args=SetPauseArgs(paused=True)), tb)
    assert o.status == "refused" and not tb.store.is_paused()


def test_proof_after_restart_is_refused_and_a_fresh_tap_works(monkeypatch):
    import secrets
    tb = make_toolbox()
    old = owner_proof(tb)
    P.accept(tb, old)
    monkeypatch.setattr(P, "_KEY", secrets.token_bytes(32))  # new key, empty nonce set (as a process restart); no reload leak
    monkeypatch.setattr(P, "_accepted", {})
    with pytest.raises(P.ProofError):
        P.accept(tb, old)
    owner_cmd(_pause_msg(tb, None, "after-restart"), tb)
    assert tb.store.is_paused()
