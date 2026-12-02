"""Owner chat commands. Fixed regex grammar first, then focus/swipe task replies, then one router LLM call
for free text. Nothing the router returns is ever executed directly (rules 3, 9, 14).
Owner replies and alerts are not blocked by the pause flag; customer-facing sends still are."""
from __future__ import annotations

import re
import threading
from datetime import datetime, timedelta

from backoffice.contracts.pipeline import InboundItem, Toolbox
from backoffice.contracts.tools import OwnerInbound

from . import executor as X, owner_buttons as OB, owner_focus, owner_intent, owner_mail, owner_text as OT
from . import proactive
from .approvals import execute_approval, reject_approval
from .blocked import OWNER_TASK_STALE_TEXT, STALE_TEXT
from .audit import audit
from .scheduling import local

_APPROVAL = re.compile(r"^\s*#?(\d+)\s+([123])\b\s*(.*)$", re.S)
_SWITCH = re.compile(r"^\s*(pause|resume)\s*[.!]?\s*$", re.I)
_GREET = re.compile(r"^[\W_]*(hi|hello|hey|good\s+(morning|afternoon|evening))[\W_]*$", re.I)
_COMMANDS = re.compile(r"^[\W_]*(commands?|help|menu|\?)[\W_]*$", re.I)
_PENDING = re.compile(r"^[\W_]*(pending|tasks?|next|ongoing)[\W_]*$", re.I)
_SKIP = re.compile(r"^[\W_]*skip(?:\s+#?(\d+))?[\W_]*$", re.I)  # "skip <id>" = a tapped card's Skip button
_YES = re.compile(r"^[\W_]*(yes|ok|okay|approve|book it|send it|continue)[\W_]*$", re.I)
_NO = re.compile(r"^[\W_]*(no|decline|reject|stop)[\W_]*$", re.I)
_UNDO = re.compile(r"^\s*undo(\s+last\s+change)?\s*[.!]?\s*$", re.I)
_PROFILE = re.compile(r"^[\W_]*(profile|services|my\s+profile|prices)[\W_]*$", re.I)
_TODAY = re.compile(r"^\s*(today|agenda|what'?s\s+on\s+today|what\s+is\s+on\s+today)\s*[.!?]*\s*$", re.I)
_SUMMARY = re.compile(r"^\s*summary\s*[.!]?\s*$", re.I)
_REPORT = re.compile(r"^\s*report\s*[.!]?\s*$", re.I)
_LOCK = threading.Lock()  # one owner command at a time: parallel webhooks must not double-execute


def handle_owner_message(msg: OwnerInbound, tools: Toolbox) -> None:
    try:
        with _LOCK:
            _handle(msg, tools)
    except Exception:
        _say(tools, OT.command_failed())


def _say(tools: Toolbox, text: str, buttons=None) -> None:
    try:
        X.notify_owner(tools, text, buttons)
    except Exception:
        pass


def _agenda(tools: Toolbox, now: datetime) -> tuple[list, list]:
    """Today's confirmed bookings as (start, service, client email local part), max 8, plus pending approvals."""
    cfg = tools.config
    start = local(cfg, now).replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        bookings = [b for b in tools.store.bookings_between(start, start + timedelta(days=1))
                    if b.status == "confirmed"]
    except Exception:
        bookings = []
    try:
        bookings.sort(key=lambda b: b.start)
    except Exception:
        pass
    rows = []
    for b in bookings[:8]:
        who = ""
        try:
            c = tools.store.get_client(b.client_id)
            who = (c.email or "").split("@")[0] if c else ""
        except Exception:
            pass
        rows.append((b.start, b.service, who or "client"))
    try:
        pending = tools.store.list_approvals("pending")
    except Exception:
        pending = []
    return rows, pending


def _since(tools: Toolbox, key: str, now: datetime, days: int) -> datetime:
    """Parsed watermark, else `now - one business period` (demo clock). Garbage is ignored, never fatal."""
    raw = None
    try:
        raw = tools.store.get_state(key)
    except Exception:
        pass
    if raw:
        try:
            return local(tools.config, datetime.fromisoformat(raw))
        except Exception:
            pass
    try:
        return now - tools.clock.delta(days=days)
    except Exception:
        return now - timedelta(days=days)


def _handle(msg: OwnerInbound, tools: Toolbox) -> None:
    now, st = tools.clock.now(), tools.store
    text = (msg.body or "").strip()
    tg = (msg.from_number or "").startswith("telegram:")
    chan = "telegram" if tg else "whatsapp"
    iid = f"{chan}:{msg.message_id}" if msg.message_id else f"{chan}:{int(msg.received_at.timestamp() * 1000)}"
    item = InboundItem(id=iid, source=chan, sender=msg.from_number, subject=text[:120], received_at=now)

    def log(decision, result="", reason=""):
        audit(tools, item, decision, "owner.send", result, reason or "owner command")

    if tg and not text and not msg.media:  # Telegram only: failed download, sticker, forward, unknown callback
        if not (msg.message_id and st.audit_rows(iid)):  # retry of the same update: no second alert
            log("owner_empty_ignored", "no text, no media", "nothing to act on")
            _say(tools, OT.unreadable())
        return

    def menu() -> list:
        try:
            return OB.menu(bool(st.is_paused()))
        except Exception:
            return OB.menu(False)

    def pending() -> list:
        try:
            return [a.id for a in st.list_approvals("pending")]
        except Exception:
            return []

    m = _SWITCH.match(text)
    if m:
        on = m.group(1).lower() == "pause"
        X.unwrap(X.pause(tools, on, "owner", item))
        log("owner_pause" if on else "owner_resume", f"paused={on}", "owner command")
        _say(tools, OT.paused() if on else OT.resumed())
        return

    if not msg.media:  # read-only replies, no LLM, no draft; routed before onboarding
        if _PROFILE.match(text):
            log("owner_profile", "profile shown", "owner command")
            for part in OT.profile(tools.config):
                _say(tools, part)
            return
        if _GREET.match(text):
            log("owner_greeting", "greeting shown", "owner command")
            _say(tools, OT.greeting(tools.config, len(pending())), menu())
            return
        if _COMMANDS.match(text):
            log("owner_commands_list", "commands shown", "owner command")
            _say(tools, OT.commands())
            return
        if _PENDING.match(text):
            rows = owner_focus.pending_sorted(st)
            log("owner_pending", f"{len(rows)} pending", "owner command")
            if rows:
                owner_focus.show(tools, rows[0])
            else:
                owner_focus.clear(st)
                _say(tools, OT.nothing_waiting())
            return
        sk = _SKIP.match(text)
        if sk:
            rows = owner_focus.pending_sorted(st)
            fid = int(sk.group(1)) if sk.group(1) else owner_focus.focus_id(st)
            log("owner_skip", f"{len(rows)} pending", "owner command")
            if not rows:
                owner_focus.clear(st)
                _say(tools, OT.nothing_waiting())
            elif fid in [a.id for a in rows]:
                nxt = owner_focus.next_after(tools, fid)
                if nxt:
                    owner_focus.show(tools, nxt)
                else:
                    _say(tools, OT.only_one_task())
            else:
                owner_focus.show(tools, rows[0])
            return

    if (_TODAY.match(text) or _SUMMARY.match(text) or _REPORT.match(text)) and not msg.media \
            and msg.message_id and st.audit_rows(iid):
        return  # Twilio retry of the same MessageSid: no second report, no second Sheets row

    if _TODAY.match(text) and not msg.media:  # fixed text, no LLM, nothing sent to a customer
        rows, pend = _agenda(tools, now)
        log("owner_today", f"{len(rows)} booking(s), {len(pend)} pending", "fixed text, no LLM")
        _say(tools, OT.today_agenda(tools.config, now, rows, len(pend)))
        return

    if _SUMMARY.match(text) and not msg.media:
        since = _since(tools, "last_daily_summary_at", now, 1)
        res = proactive.send_daily_summary(tools, since, now)
        if res.outcome == "acted":
            try:
                st.set_state("last_daily_summary_at", now.isoformat())
            except Exception:
                pass
        log("owner_summary", res.outcome, "daily summary on request")
        return

    if _REPORT.match(text) and not msg.media:
        since = _since(tools, "last_weekly_report_at", now, 7)
        res = proactive.send_weekly_report(tools, since, now)
        if res.outcome == "acted":
            try:
                st.set_state("last_weekly_report_at", now.isoformat())
            except Exception:
                pass
        log("owner_report", res.outcome, "weekly report on request")
        return

    from backoffice import onboarding  # lazy: onboarding imports core.audit/safety

    def run(res) -> bool:
        if res.applied and res.config is not None:  # next booking must use the new prices
            tools.config = res.config
        return res.handled

    if msg.media:  # photo / voice note -> config draft, never the email pipeline
        if run(onboarding.handle_owner_message(msg, tools)):
            return
        _say(tools, OT.commands())
        return
    if _UNDO.match(text):
        run(onboarding.handle_undo(msg, tools))
        return

    def advance(aid: int) -> None:
        nxt = owner_focus.next_after(tools, aid)
        if nxt:
            owner_focus.show(tools, nxt)
        else:
            owner_focus.clear(st)
            _say(tools, OT.all_done())

    def decide(aid: int, choice: str, extra: str = "") -> None:
        """The one decision path: explicit id, focus, swipe and free-text edits all end here."""
        was_focus = owner_focus.focus_id(st) == aid
        kind = getattr(st.get_approval(aid), "kind", "")
        apply(aid, choice, extra)
        ap = st.get_approval(aid)
        if (was_focus and owner_focus.focus_id(st) == aid and ap is not None and ap.decision != "pending"
                and not (choice == "2" and kind == "config_draft")):  # a draft edit is answered by onboarding
            advance(aid)

    def apply(aid: int, choice: str, extra: str) -> None:
        ap = st.get_approval(aid)
        if ap is None:
            log("owner_rejected_id", f"id {aid}", "no such approval")
            _say(tools, OT.no_such(aid, pending()))
            return
        if ap.kind == "config_draft":  # before the "already decided" check: superseded drafts get a redirect
            if choice == "2" and extra and ap.decision == "pending":  # text after "<id> 2" is the correction
                run(onboarding.handle_owner_message(
                    msg.model_copy(update={"body": extra, "media": [], "replied_to_sid": "",
                                           "message_id": f"{msg.message_id}:edit" if msg.message_id else ""}), tools))
            else:
                run(onboarding.handle_approval_reply(aid, choice, msg, tools))
            return
        if ap.decision != "pending":
            log("owner_stale_id", f"id {aid} is {ap.decision}", "already decided")
            _say(tools, OT.already(aid, ap.decision))
            return
        if ap.kind == "owner_task":
            if choice == "2":
                _say(tools, OT.plan_edit())
            elif choice == "3":
                st.decide_approval(aid, "rejected", now)
                log("owner_rejected", f"approval {aid} rejected", "nothing sent to customers")
                _say(tools, OT.rejected(aid))
            else:
                r = owner_mail.execute(ap, tools)
                log(f"owner_approve:{r.outcome}", f"approval {aid}: {r.detail[:200]}", "owner decision")
                if r.outcome == "acted":  # detail = "sent|failed|remaining|stop reason"
                    sent, failed, rest, why = r.detail.split("|", 3)
                    _say(tools, OT.plan_result(int(sent), int(failed), int(rest), why))
                    if r.approval_id:  # recipients not reached yet: new focused task, "continue" sends them
                        owner_mail.show_preview(tools, st.get_approval(r.approval_id))
                elif r.detail == OWNER_TASK_STALE_TEXT:  # old account: only reject works
                    _say(tools, OT.stale_refused(aid, r.detail))
                else:
                    _say(tools, OT.plan_result(0, 0, 0, r.detail))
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
                        else "Nothing was sent to the customer. " + OT.esc(STALE_TEXT, 160) if r.detail == STALE_TEXT
                        else f"I could not email them ({OT.esc(r.detail, 80)}). Please reply to them yourself.")
            else:
                st.decide_approval(aid, "rejected", now)
            log("owner_rejected", f"approval {aid} rejected", note or "nothing sent to the customer")
            _say(tools, OT.rejected(aid, note))
            return
        if choice == "2" and not extra and tg:  # Edit tap: focus this task, the next typed message is the edit text
            owner_focus.set_focus(tools, aid)
            log("owner_edit:await_text", f"approval {aid}", "edit button tapped")
            _say(tools, OT.tell_change())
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
        elif r.detail == STALE_TEXT:  # old mailbox: edit and approve both refuse, only reject works
            _say(tools, OT.stale_refused(aid, r.detail))
        else:  # paused/failed: the approval stays pending, nothing is lost
            _say(tools, OT.not_done(aid, r.detail))

    m = _APPROVAL.match(text)
    if m:  # an explicit id always beats focus and swipe
        decide(int(m.group(1)), m.group(2), m.group(3).strip())
        return

    # target of a plain reply: swipe-replied task, else the fresh focused pending task, else none
    try:
        sid_aid = owner_focus.sid_target(st, msg.replied_to_sid)
        target = (st.get_approval(sid_aid) if sid_aid is not None else None) or owner_focus.current(tools)
    except Exception:
        target = None
    if msg.message_id and (st.audit_rows(iid) or st.audit_rows(msg.message_id)):
        return  # replayed MessageSid (onboarding audits under the bare sid): focus has moved on, never act on the next task
    word = "1" if _YES.match(text) else "3" if _NO.match(text) else ""
    if word:
        if target is None:
            log("owner_no_target", "decision word without a task", "never approve an unknown or stale task")
            _say(tools, OT.which_task())
        else:
            decide(target.id, word)
        return

    if not text:
        _say(tools, OT.commands())
        return
    if target is not None and target.kind == "config_draft" and target.decision == "pending":
        if run(onboarding.handle_owner_message(msg, tools)):  # a draft correction, no router
            return
    open_draft = onboarding.pending_draft(st) is not None
    intent = owner_intent.route(tools, text, f"{target.kind}: {OT.esc(target.action_proposed, 120)}" if target else "",
                                open_draft)
    if intent.kind == "task_reply":
        act = intent.task_action
        if target is None and open_draft:  # no task in focus: the answer belongs to the open draft
            if run(onboarding.handle_owner_message(msg, tools)):
                return
            _say(tools, OT.which_task())
        elif target is None or act is None:
            _say(tools, OT.which_task())
        elif act == "edit":
            decide(target.id, "2", (intent.text or text).strip())
        else:
            decide(target.id, "1" if act == "approve" else "3")
        return
    if open_draft and intent.kind in ("setup_change", "chat", "unclear"):  # a bare answer to the draft's question
        if run(onboarding.handle_owner_message(msg, tools)):
            return
    elif intent.kind == "setup_change":
        if run(onboarding.handle_owner_message(msg, tools)):  # the router never rewrites the owner's text
            return
    elif intent.kind == "chat":
        log("owner_greeting", "greeting shown", "owner chat")
        _say(tools, OT.greeting(tools.config, len(pending())), menu())
        return
    elif intent.kind != "unclear" and owner_intent.handle(tools, item, intent):
        return
    log("owner_help", "unrecognised", "no handler matched")
    _say(tools, OT.intent_unclear(text))
