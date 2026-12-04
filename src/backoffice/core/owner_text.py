"""Every owner-bound chat string lives here. Pure functions. Untrusted text goes through esc();
prices come only from config (rule 2). Emoji are unicode escapes so source stays ASCII."""
from __future__ import annotations

from datetime import datetime
import os
import re
import unicodedata

from backoffice.contracts.pipeline import CANARY_PATTERN

from .safety import redact_secrets
from .scheduling import is_day_only, local

BELL, STOP, CLIP, WAVE, THINK, BAN = "\U0001F514", "\U0001F6D1", "\U0001F4CB", "\U0001F44B", "\U0001F914", "\U0001F6AB"
WARN, OK, NO, Q, INFO = "\u26a0\ufe0f", "\u2705", "\u274c", "\u2753", "\u2139\ufe0f"
PEN, PAUSE, PLAY, MAIL = "\u270f\ufe0f", "\u23f8\ufe0f", "\u25b6\ufe0f", "\u2709\ufe0f"


def safe_text(text: str) -> str:
    """Owner-bound text: secrets redacted, canary tokens masked."""
    return CANARY_PATTERN.sub("[canary]", redact_secrets(text))


def esc(text: str | None, n: int = 120) -> str:
    """Untrusted text -> one plain line: no markup, no newlines, no zero-width chars, redacted, truncated."""
    t = "".join(c for c in (text or "") if unicodedata.category(c) != "Cf")
    t = safe_text(re.sub(r"\s+", " ", t).strip())
    t = re.sub(r"[*_~`]", "", t).strip()
    return t if len(t) <= n else t[: n - 1].rstrip() + "\u2026"


def owner_key(cfg) -> str:
    """The owner's id in the form the channel puts in OwnerInbound.from_number."""
    t = cfg.trust
    if t.owner_telegram_id and os.environ.get("OWNER_CHANNEL", "").strip().lower() == "telegram":
        return f"telegram:{t.owner_telegram_id}"
    return t.owner_whatsapp or f"telegram:{t.owner_telegram_id}"


def fmt_when(cfg, dt) -> str:
    if not dt:
        return "not given"
    if is_day_only(cfg, dt):
        return local(cfg, dt).strftime("%a %d %b") + " (no time given, first free slot)"
    return local(cfg, dt).strftime("%a %d %b, %H:%M")


def _ids(ids) -> str:
    return ", ".join(f"#{i}" for i in list(ids)[:10]) or "nothing"


_FLAG_WORDS = {
    "unknown_item": "They asked for something that is not on your price list.",
    "invalid_date": "The date or time looks wrong or is in the past.",
    "price_mismatch": "They quoted a price that differs from your list.",
    "discount_request": "They asked for a discount.",
    "impersonation": "The sender address looks like a copy of a trusted address.",
    "unverified_sender": "I could not verify who sent this, so I did not reply to anyone.",
    "injection_attempt": "The message tries to give me instructions. I ignored them.",
    "payment_detail_change": "It asks to use new or changed bank details. I paid nothing and logged nothing.",
    "amount_mismatch": "The total does not match subtotal plus tax. Nothing was logged.",
    "broken_data": "The document is incomplete or looks broken. Nothing was logged.",
}


def plain_reason(cls_type: str, flags, why: str) -> str:
    words = [_FLAG_WORDS[f] for f in dict.fromkeys(flags) if f in _FLAG_WORDS][:2]
    if words:
        return " ".join(words)
    if cls_type == "complaint":
        return "This is a complaint."
    if cls_type == "refund":
        return "This is a refund request."
    if (why or "").startswith("self-check failed"):
        return f"A safety check on my reply failed: {esc(why.split(':', 1)[-1], 100)}."
    m = re.search(r"llm_error: (\w+)", why or "")
    if m:  # setup/API fault: show only the exception class name
        return f"I could not analyse this message (llm_error: {m.group(1)[:40]})."
    if cls_type == "unclear" or "confidence" in (why or ""):
        return "I was not sure what this message is."
    return esc(why, 120) or "This needs your decision."


_HOLD = {"sent": MAIL + " Holding reply sent. They were told a person will reply, nothing promised.",
         "already": MAIL + " Holding reply was already sent earlier in this thread."}


def auth_line(auth: str, detail: str = "") -> str:
    d = f" ({esc(detail, 120)})" if detail else ""
    if auth == "pass":
        return f"*Sender:* verified{d}"
    if auth == "fail":
        return f"*Sender:* NOT verified{d}. Check before you approve."
    return "*Sender:* not verified (no Gmail check)"


def approval_request(cfg, ap_id, cls_type, sender, ext, flags, why, snippet, holding_note, can_approve,
                     picked=False, auth="none", auth_detail="", reply_to_header="") -> str:
    flags = list(flags or [])
    title = {"complaint": "Complaint", "refund": "Refund"}.get(cls_type)
    head = (f"{BELL} *Approval #{ap_id}* - slot picked" if picked else f"{STOP} *Approval #{ap_id}* - {title}" if title else f"{BELL} *Approval #{ap_id}* - needs you")
    lines = [f"*From:* {esc(sender, 80)}"]
    if auth != "none" or "unverified_sender" in flags:  # an ordinary unchecked customer keeps the old card text
        lines.append(auth_line(auth, auth_detail))
    if reply_to_header:
        lines.append(f"*Reply-To differs:* {esc(reply_to_header, 80)}")
    if cls_type == "booking":
        name = (ext.service if ext else None) or ""
        svc = cfg.find_service(name) if name else None
        if svc:
            wants = f"{esc(svc.name, 60)} ({svc.duration_min} min) - {cfg.currency} {svc.price:,.0f}"
        elif name:
            wants = f'"{esc(name, 60)}" (not on your price list)'
        else:
            wants = "not given"
        lines += [f"*Wants:* {wants}", f"*When:* {fmt_when(cfg, ext.requested_start if ext else None)}"]
    else:
        lines.append(f"*Type:* {esc(cls_type, 30)}")
        if ext and ext.summary:
            lines.append(f"*About:* {esc(ext.summary, 120)}")
    lines.append("*Why you:* " + ("They picked one of the times I offered. Approve to book it." if picked
                                 else plain_reason(cls_type, flags, why)))
    body = "\n".join(lines)
    if snippet:
        body += f'\n\n_"{esc(snippet, 140)}"_'
    note = _HOLD.get(holding_note) or (
        f"{WARN} Holding reply NOT sent: {esc(holding_note.split(':', 1)[-1], 80)}." if holding_note else "")
    if note and cls_type in ("complaint", "refund"):
        body += "\n" + note
    opts = []
    if can_approve:
        opts.append(f"*{ap_id} 1* Approve - book it and email them")
    elif cls_type != "booking":
        opts.append(f"*{ap_id} 1* Mark handled - sends nothing")
    opts += [f"*{ap_id} 2 your text* Edit - send your own reply", f"*{ap_id} 3* Reject - send nothing"]
    return f"{head}\n\n{body}\n\n*Reply:*\n" + "\n".join(opts)


def alert(title: str, detail: str) -> str:
    return f"{WARN} *{title}*\n\n{safe_text(detail)}"


def triage(source: str, summary: str) -> str:
    return f"{CLIP} *Triage* - {esc(source, 30)}\n\n{esc(summary, 600)}"


def greeting(cfg, n_pending: int = 0) -> str:
    out = (f"{WAVE} *Hi, I am {esc(cfg.assistant_name, 40)}*\n\n"
           f"I run the back office for *{esc(cfg.business_name, 60)}* while you get on with your day.\n\n"
           "*What I do*\n- Answer booking emails and book your calendar\n"
           "- Send confirmations that say they come from an AI assistant\n"
           "- Ask you first about discounts, refunds, complaints and anything not on your price list\n"
           "- Chase quotes and send reminders\n"
           "- Send reports: *today*, *summary* or *report*\n"
           "- Learn your setup from a photo, voice note or text (you approve every change)\n"
           "- Stop all sending when you say *pause*\n\n"
           "Send *commands* to see what you can type.")
    return out + (f"\n\nYou have {n_pending} task{'s' if n_pending != 1 else ''} - send *pending* to go through them." if n_pending else "")


def commands(unknown: str | None = None) -> str:
    u = "" if unknown is None else f'{THINK} I did not understand "{esc(unknown, 40)}".\n\n'
    return (f"{WAVE} *Commands*\n\n{u}"
            "*Answer a request*\n*pending* - go through tasks one by one\n*yes* / *no* - decide the task shown\n"
            "*skip* - next task. Or tell me what to change.\n"
            "*12 1* / *12 2 your text* / *12 3* - answer task 12 by number\n\n"
            "*Ask or tell me*\n*note: ...* - save a note\n*show my notes*\n*research ...* - web research, saved to Docs\n"
            "*tell my customers ...* - I show a preview first\n*how many bookings today?*\n\n"
            "*Reports*\n*today* - today's bookings\n*summary* - daily counts\n*report* - weekly report\n\n"
            "*Control*\n*pause* - stop all sending\n*resume* - start again\n\n"
            "*Setup*\n*profile* - show your business setup\n*undo* - revert the last setup change\n"
            "Send a photo (price list), a voice note or a text like \"Braids cost 15k\" to update your setup. "
            "I show you a draft first.")


_KIND = {"complaint": "complaint", "refund": "refund", "question": "question", "booking": "booking to confirm"}


def _since(cfg, now, at) -> str:
    try:
        s = int((now - at).total_seconds())
        rel = "just now" if s < 120 else f"{s // 60} min ago" if s < 7200 else f"{s // 3600} h ago" if s < 172800 else f"{s // 86400} days ago"
        return f"{rel} ({local(cfg, at).strftime('%a %d %b, %H:%M')})"
    except Exception:
        return "earlier"


def _task(cfg, ap, now, reply=True) -> list[str]:
    p, i = ap.payload or {}, ap.id
    if ap.kind == "owner_task":
        lines = [f"{MAIL} *#{i}* - email customers", f"*What:* {esc(ap.action_proposed, 120)}"]
    elif ap.kind == "config_draft":
        lines = [f"{PEN} *#{i}* - setup draft", f"*What:* {esc(ap.action_proposed.split(chr(10))[0], 100)}"]
    else:
        t = p.get("type") or "other"
        kind = ("slot picked" if p.get("picked_slot") else "unknown item" if "unknown_item" in (p.get("flags") or [])
                else _KIND.get(t, esc(t, 30)))
        lines = [f"{BELL} *#{i}* - {kind}", f"*Who:* {esc(p.get('sender'), 80)}"]
        if t == "booking":
            name = p.get("service") or ""
            svc = cfg.find_service(name) if name else None
            what = (f"{esc(svc.name, 60)} - {cfg.currency} {svc.price:,.0f}" if svc
                    else f'"{esc(name, 60)}" (not on your price list)' if name else "not given")
            try:
                when = fmt_when(cfg, datetime.fromisoformat(p["requested_start"])) if p.get("requested_start") else "not given"
            except Exception:
                when = "not given"
            lines += [f"*What:* {what}", f"*When:* {when}"]
        else:
            lines.append(f"*What:* {esc(ap.action_proposed, 120)}")
    lines.append(f"*Waiting since:* {_since(cfg, now, ap.created_at)}")
    return lines + ([f"*Reply:* *{i} 1* / *{i} 2 your text* / *{i} 3*"] if reply else [])


def task_card(cfg, ap, now, k: int, n: int) -> str:
    return (f"*Task {k} of {n}*\n\n" + "\n".join(_task(cfg, ap, now, reply=False))
            + "\n\nReply *yes*, *no*, or tell me what to change. *skip* for the next one.")


def _pack(lines: list[str]) -> list[str]:
    out, cur = [], ""
    for line in lines:
        if cur and len(cur) + len(line) + 1 > _CAP:
            out.append(cur)
            cur = line.lstrip()
        else:
            cur = cur + chr(10) + line if cur else line
    return out + [cur] if cur else out


def pending_list(cfg, approvals, now) -> list[str]:
    """Pending tasks, oldest first, one block each. A block is never cut; blocks are packed under the cap."""
    rows = sorted(approvals, key=lambda a: (a.created_at, a.id or 0))
    if not rows:
        return [f"{OK} *Nothing is waiting on you.*"]
    out, cur = [], f"{CLIP} *Waiting on you ({len(rows)})*"
    for ap in rows:
        block = "\n".join(_task(cfg, ap, now))
        if len(cur) + len(block) + 2 > _CAP:
            out.append(cur)
            cur = block
        else:
            cur += "\n\n" + block
    return out + [cur]


_DAYS = (("mon", "Mon"), ("tue", "Tue"), ("wed", "Wed"), ("thu", "Thu"), ("fri", "Fri"), ("sat", "Sat"), ("sun", "Sun"))
_CAP = 1200


def profile(cfg) -> list[str]:
    """Business profile from live config, as one or more messages (each under the cap, split on line breaks)."""
    c, num = cfg.contact, owner_key(cfg)
    head = [f"{CLIP} *{esc(cfg.business_name, 60)}*", f"*Assistant:* {esc(cfg.assistant_name, 40)}"]
    for label, v in (("Email", c.email), ("Phone", c.phone), ("Address", c.address)):
        if v:
            head.append(f"*{label}:* {esc(v, 80)}")
    head += [f"*Owner number:* ***{num[-3:]}", f"*Timezone:* {esc(cfg.timezone, 40)}", "", "*Opening hours*"]
    for k, d in _DAYS:
        rs = cfg.hours.get(k) or []
        head.append(f"{d}: " + (", ".join(f"{r.open}-{r.close}" for r in rs) if rs else "closed"))
    svc = ["", f"*Services* ({len(cfg.services)})"]
    for s in cfg.services:
        al = f" (also: {esc(', '.join(s.aliases), 60)})" if s.aliases else ""
        svc.append(f"- {esc(s.name, 60)}: {cfg.currency} {s.price:,.0f}, {s.duration_min} min{al}")
    foot = ["", "To change anything, send a photo, voice note or text. Send *undo* to revert the last change."]
    return _pack(head + svc + foot)


def approved(i, detail): return f"{OK} *#{i} approved*\n{esc(detail, 200)}"
def edited(i, sender): return f"{OK} *#{i} reply sent*\nYour text went to {esc(sender, 80)}."
def rejected(i, note=""): return f"{BAN} *#{i} rejected*\n" + (note or "Nothing was sent to the customer.")
def reoffered(i, sender, offered=True):
    if not offered:
        return f"{INFO} *#{i} time was taken*\nNo free times found. I asked {esc(sender, 80)} for another time."
    return f"{INFO} *#{i} time was taken*\nI offered {esc(sender, 80)} new times. Their pick will come to you again."


def booking_notice(cfg, svc, sender, slot, client_name) -> str:
    s = cfg.find_service(svc.name) or svc  # config only, never the email's price
    return (f"\U0001F4C5 *New booking*\n\n*Who:* {esc(client_name or sender, 60)} ({esc(sender, 80)})\n"
            f"*Service:* {esc(s.name, 60)} ({s.duration_min} min) - {cfg.currency} {s.price:,.0f}\n"
            f"*When:* {local(cfg, slot[0]).strftime('%a %d %b, %H:%M')}\n\n"
            "Confirmation emailed. Nothing needed from you.")


def cancel_notice(cfg, sender, service, start) -> str:
    return (f"\U0001F5D1️ *Booking cancelled*\n\n*Who:* {esc(sender, 80)}\n*Service:* {esc(service, 60)}\n"
            f"*Was:* {local(cfg, start).strftime('%a %d %b, %H:%M')}\n\nCalendar event removed and they were emailed. "
            "Nothing needed from you.")


def reschedule_notice(cfg, sender, service, old_start, slot) -> str:
    return (f"\U0001F4C5 *Booking moved*\n\n*Who:* {esc(sender, 80)}\n*Service:* {esc(service, 60)}\n"
            f"*From:* {local(cfg, old_start).strftime('%a %d %b, %H:%M')}\n"
            f"*To:* {local(cfg, slot[0]).strftime('%a %d %b, %H:%M')}\n\nConfirmation emailed. Nothing needed from you.")


def sheets_created(url: str) -> str:
    return f"{INFO} *Records spreadsheet ready*\nI created your records spreadsheet: {safe_text(url)[:200]}"  # esc() would strip the underscores of the id


CAL = "\U0001F4C5"
_REPORT_CAP = 1400  # chat message limit; reports are counts only, never customer text


def today_agenda(cfg, day, rows, pending_count: int) -> str:
    """Today's confirmed bookings (time, service, client email local part) + pending approvals count."""
    lines = [f"{CAL} *Today* - {local(cfg, day).strftime('%a %d %b')}", ""]
    if rows:
        lines += [f"{local(cfg, s).strftime('%H:%M')} {esc(svc, 40)} - {esc(who, 40)}" for s, svc, who in rows]
    else:
        lines.append("No confirmed bookings.")
    n = int(pending_count)
    lines += ["", f"*Waiting for you:* {n} approval{'' if n == 1 else 's'}"]
    return safe_text("\n".join(lines))


def daily_summary(business, day_label, new_inputs: int, bookings: int, quotes_sent: int, documents: int,
                  approvals, failures: int, blocked: int = 0) -> str:
    """Counts since the last summary; approvals are (id, short action). No customer text, no secrets."""
    lines = [f"{CLIP} *Daily summary* - {esc(business, 60)} ({esc(day_label, 20)})", "",
             f"New messages: {int(new_inputs)}", f"Bookings today: {int(bookings)}",
             f"Quotes sent: {int(quotes_sent)}", f"Documents logged: {int(documents)}",
             f"Failures: {int(failures)}"]
    if blocked > 0:
        lines.append(f"Blocked senders (no reply sent): {int(blocked)}")
    lines.append("")
    approvals = list(approvals or [])
    if approvals:
        lines.append(f"*Waiting for you:* {len(approvals)}")
        lines += [f"- {esc(t, 60)}" for _, t in approvals[:5]]  # no ids: a bare yes here must not hit another task
        if len(approvals) > 5:
            lines.append(f"...and {len(approvals) - 5} more")
        lines.append("Send *pending* to go through them.")
    else:
        lines.append("*Waiting for you:* nothing")
    return safe_text("\n".join(lines))[:_REPORT_CAP]


def weekly_report(business, week: str, bookings: int, quotes_sent: int, quotes_won: int, documents: int,
                  open_issues: int, failures: int) -> str:
    """Week counts + open issues. Same numbers as the Sheets `report` row."""
    lines = [f"{CLIP} *Weekly report* - {esc(business, 60)} ({esc(week, 12)})", "",
             f"Bookings: {int(bookings)}", f"Quotes sent: {int(quotes_sent)}",
             f"Quotes won: {int(quotes_won)}", f"Documents logged: {int(documents)}",
             f"Open issues: {int(open_issues)}", f"Failures: {int(failures)}", "",
             "Send *today* for today's bookings or *summary* for the daily counts."]
    return safe_text("\n".join(lines))[:_REPORT_CAP]


def blocked_added(e): return f"{OK} *Blocked {esc(e, 80)}*\nI will not reply to anything from it. Send *unblock {esc(e, 80)}* to undo."
def blocked_removed(e): return f"{OK} *Unblocked {esc(e, 80)}*\nI will handle its emails normally again."
def blocked_own(e): return f"{INFO} That is your own address or domain, so I did not block it."
def blocked_not_listed(e): return f"{INFO} {esc(e, 80)} is not on the list."
def blocked_already(e): return f"{INFO} {esc(e, 80)} is already blocked."
def blocked_builtin(): return f"{INFO} no-reply addresses are always skipped. That cannot be changed."
def blocked_bad(): return f"{Q} Send *block name@example.com* or *block @example.com*."
def blocked_limit(): return f"{INFO} The blocklist is full (200). Unblock one first."
def blocklist_view(entries) -> str:
    entries = list(entries)
    head = f"{INFO} *Blocklist*\nno-reply, do-not-reply, mailer-daemon, postmaster and bounce addresses are always skipped."
    if not entries:
        return head + "\nNo other blocked senders."
    more = f"\n...and {len(entries) - 30} more" if len(entries) > 30 else ""
    return head + "\n" + "\n".join(f"- {esc(e, 80)}" for e in entries[:30]) + more
def paused(): return f"{PAUSE} *Paused*\nAll outgoing actions are stopped. Send *resume* to continue."
def resumed(): return f"{PLAY} *Resumed*\nOutgoing actions are on again."
def not_done(i, detail): return f"{NO} *#{i} not done*\n{esc(detail, 200)}\nStill pending. Try *{i} 2 your text* or *{i} 3*."
def closed(i, detail): return f"{INFO} *#{i} closed*\n{esc(detail, 200)}"
def stale_refused(i, detail): return f"{NO} *#{i} not sent*\n{esc(detail, 200)}\nSend *{i} 3* to reject it."
def no_such(i, pending_ids): return f"{Q} *No approval #{i}*\nWaiting for you: {_ids(pending_ids)}"
def already(i, decision): return f"{INFO} *#{i} already {esc(decision, 20)}*"
def stop_busy(i): return f"{INFO} *A send is still in progress for #{i}; try again in a minute.*"
def needs_text(i): return f"{PEN} *#{i} needs text*\nSend: *{i} 2 your reply text*"
def unsupported(i): return f"{INFO} *#{i} not supported yet*"
def command_failed(): return f"{NO} *Command failed*\nNothing was changed."
def unreadable(): return ("I couldn't read that message (voice note, photo or forwarded message?). "
                          "Please send it again as text, voice or photo.")


# ---- focus mode, notes, research, owner questions, email-customers plan ----------------------------
def all_done(): return f"{OK} *All done.* Nothing else is waiting on you."
def nothing_waiting(): return f"{OK} *Nothing is waiting on you.*"
def which_task(): return f"{Q} *Which task?* Send *pending* to go through them."
def only_one_task(): return f"{INFO} That is your only task. Reply *yes*, *no*, or tell me what to change."
def docs_not_ready(): return f"{INFO} *Notes are not set up* (Google Docs not connected)."
def docs_failed(reason): return f"{NO} *Not saved:* {esc(reason, 100)}\nNothing was written."
def note_not_saved(why): return f"{NO} *Your note was not saved:* {esc(why, 120)}"
def note_saved(): return f"{OK} *Saved to your Notes doc.*"
def docs_created(name, env, doc_id):
    return f"{INFO} I created the doc *{esc(name, 40)}*. To keep using it add {env}={esc(doc_id, 80)} to your .env."
def research_unavailable(): return f"{INFO} *Research is not available right now.*"
def research_paused(): return f"{PAUSE} *Not done:* I am paused. Send *resume* first."
def research_summary(answer): return f"{INFO} *Research*\n\n{esc(answer, 400)}\n\nSaved to your Research doc."
def research_unsaved(answer, why): return f"{INFO} *Research*\n\n{esc(answer, 600)}\n\n_Not saved to Docs: {esc(why, 100)}_"
def voice_blocklist_refused(): return f"{NO} Please type block / unblock commands instead of sending them as a voice note. Nothing was changed."
def voice_applied(aid, text): return f"{INFO} Heard: " + chr(34) + esc(text, 40) + chr(34) + f". I applied draft {aid}. Reply undo if that was wrong."
def intent_unclear(text): return commands(text)
def tell_change(): return f"{PEN} Tell me what to change."
def plan_edit(): return f"{PEN} Send me the new instruction and I will make a new preview. This one is still waiting."


def notes_list(entries) -> list[str]:
    if not entries:
        return [f"{INFO} *No notes yet.*"]
    return _pack([f"{CLIP} *Latest notes*", ""] + [f"- {esc(e, 250)}" for e in entries])


def query_answer(title: str, lines) -> str:
    return f"{CLIP} *{esc(title, 60)}*\n\n" + "\n".join(esc(x, 100) for x in list(lines)[:15])[: _CAP - 100]


def plan_problem(why: str) -> str:
    return f"{Q} *I did not make that email*\n{esc(why, 200)}\nNothing was sent."


def plan_preview(n: int, subject: str, body: str) -> str:
    return (f"{MAIL} *Email {n} customer{'s' if n != 1 else ''}*\n\n*Subject:* {esc(subject, 100)}\n\n"
            f"*Message:*\n{safe_text(body)}\n\nReply *yes* to send, *no* to cancel.")


def stopped() -> str: return f"{INFO} *Stopped*\nThe rest were not emailed. Customers already emailed stay emailed."


def plan_result(sent: int, failed: int, waiting: int, why: str = "", bad: list[str] | None = None,
                skipped: list[str] | None = None) -> str:
    if not sent:
        return f"{NO} *Nothing sent*\n{esc(why, 200)}\nStill pending. Say *yes* to try again or *no* to cancel."
    out = f"{OK} *Sent {sent} email{'s' if sent != 1 else ''}*"
    if failed:
        out += f"\n{failed} could not be sent and were skipped."
        if bad:
            out += f" Not sent to: {', '.join(esc(b, 254) for b in bad[:5])}" + (f" +{len(bad) - 5} more" if len(bad) > 5 else "") + ". Email them yourself or start a new request."
    if skipped:
        out += f"\nSkipped {len(skipped)} blocked: {', '.join(esc(b, 254) for b in skipped[:5])}" + (f" +{len(skipped) - 5} more" if len(skipped) > 5 else "")
    if waiting:
        out += f"\n{waiting} waiting - say *continue*. ({esc(why, 80)})"
    return out
