"""Owner WhatsApp commands. Fixed regex grammar, no LLM, nothing else is ever executed (rules 9, 14).
Owner replies and alerts are not blocked by the pause flag; customer-facing sends still are."""
from __future__ import annotations

import re
import threading

from backoffice.contracts.pipeline import InboundItem, Toolbox
from backoffice.contracts.tools import OwnerInbound

from . import owner_text as OT
from .approvals import execute_approval, reject_approval
from .audit import audit

_APPROVAL = re.compile(r"^\s*#?(\d+)\s+([123])\b\s*(.*)$", re.S)
_SWITCH = re.compile(r"^\s*(pause|resume)\s*[.!]?\s*$", re.I)
_HELP = re.compile(r"^\s*(hi|hello|hey|help|\?)\s*[.!?]*\s*$", re.I)
_UNDO = re.compile(r"^\s*undo(\s+last\s+change)?\s*[.!]?\s*$", re.I)
_PROFILE = re.compile(r"^[\W_]*(profile|services|my\s+profile|prices)[\W_]*$", re.I)
_LOCK =threading.Lock()  # one owner command at a time: parallel webhooks must not double-execute


def handle_owner_message(msg: OwnerInbound, tools: Toolbox) -> None:
    try:
        with _LOCK:
            _handle(msg, tools)
    except Exception:
        _say(tools, OT.command_failed())


def _say(tools: Toolbox, text: str) -> None:
    try:
        tools.owner.send_to_owner(text)
    except Exception:
        pass


def _handle(msg: OwnerInbound, tools: Toolbox) -> None:
    now, st = tools.clock.now(), tools.store
    text = (msg.body or "").strip()
    item = InboundItem(id=f"whatsapp:{int(msg.received_at.timestamp() * 1000)}", source="whatsapp",
                       sender=msg.from_number, subject=text[:120], received_at=now)

    def log(decision, result="", reason=""):
        audit(tools, item, decision, "owner.send", result, reason or "owner command")

    def pending() -> list:
        try:
            return [a.id for a in st.list_approvals("pending")]
        except Exception:
            return []

    m = _SWITCH.match(text)
    if m:
        on = m.group(1).lower() == "pause"
        st.set_paused(on)
        log("owner_pause" if on else "owner_resume", f"paused={on}", "owner command")
        _say(tools, OT.paused() if on else OT.resumed())
        return

    if _PROFILE.match(text) and not msg.media:  # read-only, live config, no LLM, no draft
        log("owner_profile", "profile shown", "owner command")
        for part in OT.profile(tools.config):
            _say(tools, part)
        return

    from backoffice import onboarding  # lazy: onboarding imports core.audit/safety

    def run(res) -> bool:
        if res.applied and res.config is not None:  # next booking must use the new prices
            tools.config = res.config
        return res.handled

    if msg.media:  # photo / voice note -> config draft, never the email pipeline
        if run(onboarding.handle_owner_message(msg, tools)):
            return
        _say(tools, OT.help_text(pending(), None))
        return
    if _UNDO.match(text):
        run(onboarding.handle_undo(msg, tools))
        return

    m = _APPROVAL.match(text)
    if not m:
        greet = bool(_HELP.match(text))
        if not greet and run(onboarding.handle_owner_message(msg, tools)):
            return
        log("owner_help", "greeting" if greet else "unrecognised", "not in the fixed command grammar")
        _say(tools, OT.help_text(pending(), None if greet else text))
        return
    aid, choice, extra = int(m.group(1)), m.group(2), m.group(3).strip()
    ap = st.get_approval(aid)
    if ap is None:
        log("owner_rejected_id", f"id {aid}", "no such approval")
        _say(tools, OT.no_such(aid, pending()))
        return
    if ap.kind == "config_draft":  # before the "already decided" check: superseded drafts get a redirect
        if choice == "2" and extra and ap.decision == "pending":  # text after "<id> 2" is the correction
            run(onboarding.handle_owner_message(
                msg.model_copy(update={"body": extra, "media": [],
                                       "message_id": f"{msg.message_id}:edit" if msg.message_id else ""}), tools))
        else:
            run(onboarding.handle_approval_reply(aid, choice, msg, tools))
        return
    if ap.decision != "pending":
        log("owner_stale_id", f"id {aid} is {ap.decision}", "already decided")
        _say(tools, OT.already(aid, ap.decision))
        return
    if ap.kind != "action":
        log("owner_unsupported", f"kind {ap.kind}", "unknown approval kind")
        _say(tools, OT.unsupported(aid))
        return

    if choice == "3":
        note = ""
        if ap.payload.get("picked_slot"):
            r = reject_approval(ap, tools)
            if r.detail == "not recorded":  # never tell the owner "rejected" when it is still pending
                log("owner_rejected:failed", f"approval {aid}", "rejection not saved")
                _say(tools, OT.not_done(aid, "I could not save the rejection."))
                return
            note = ("They were told that time is not available and asked for another time." if r.outcome == "acted"
                    else f"I could not email them ({OT.esc(r.detail, 80)}). Please reply to them yourself.")
        else:
            st.decide_approval(aid, "rejected", now)
        log("owner_rejected", f"approval {aid} rejected", note or "nothing sent to the customer")
        _say(tools, OT.rejected(aid, note))
        return
    if choice == "2" and not extra:
        log("owner_edit:no_text", f"approval {aid}", "edit needs text")
        _say(tools, OT.needs_text(aid))
        return
    r = execute_approval(ap, tools, extra if choice == "2" else None)
    log(f"owner_{'approve' if choice == '1' else 'edit'}:{r.outcome}", f"approval {aid}: {r.detail}", "owner decision")
    if r.outcome == "acted":
        st.decide_approval(aid, "approved" if choice == "1" else "edited", now)
        _say(tools, OT.approved(aid, r.detail) if choice == "1" else OT.edited(aid, ap.payload.get("sender", "")))
    elif r.outcome == "clarified":  # slot taken meanwhile: customer got new times, this approval is closed
        st.decide_approval(aid, "approved", now)
        _say(tools, OT.reoffered(aid, ap.payload.get("sender", ""), "offered them new times" in r.detail))
    else:  # paused/failed: the approval stays pending, nothing is lost
        _say(tools, OT.not_done(aid, r.detail))
