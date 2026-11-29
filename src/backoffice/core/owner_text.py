"""Every owner-bound WhatsApp string lives here. Pure functions. Untrusted text goes through esc();
prices come only from config (rule 2). Emoji are unicode escapes so source stays ASCII."""
from __future__ import annotations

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
    "injection_attempt": "The message tries to give me instructions. I ignored them.",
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


def approval_request(cfg, ap_id, cls_type, sender, ext, flags, why, snippet, holding_note, can_approve,
                     picked=False) -> str:
    flags = list(flags or [])
    title = {"complaint": "Complaint", "refund": "Refund"}.get(cls_type)
    head = (f"{BELL} *Approval #{ap_id}* - slot picked" if picked else f"{STOP} *Approval #{ap_id}* - {title}" if title else f"{BELL} *Approval #{ap_id}* - needs you")
    lines = [f"*From:* {esc(sender, 80)}"]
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


def help_text(pending_ids, unknown: str | None = None) -> str:
    u = "" if unknown is None else f'{THINK} I did not understand "{esc(unknown, 40)}".\n\n'
    return (f"{WAVE} *Back-office assistant*\n\n{u}"
            "*Answer a request*\n*<id> 1* Approve\n*<id> 2 your text* Edit - sends your text\n*<id> 3* Reject\n\n"
            "*Control*\n*pause* - stop all sending\n*resume* - start again\n"
            "*profile* - show your business setup\n*undo* - revert the last setup change\n\n"
            f"*Waiting for you:* {_ids(pending_ids)}")


_DAYS = (("mon", "Mon"), ("tue", "Tue"), ("wed", "Wed"), ("thu", "Thu"), ("fri", "Fri"), ("sat", "Sat"), ("sun", "Sun"))
_CAP = 1200


def profile(cfg) -> list[str]:
    """Business profile from live config, as one or more messages (each under the cap, split on line breaks)."""
    c, num = cfg.contact, cfg.trust.owner_whatsapp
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
    out, cur = [], ""
    for line in head + svc + foot:
        if cur and len(cur) + len(line) + 1 > _CAP:
            out.append(cur)
            cur = line.lstrip()
        else:
            cur = cur + chr(10) + line if cur else line
    return out + [cur] if cur else out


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


CAL = "\U0001F4C5"
_REPORT_CAP = 1400  # WhatsApp message limit; reports are counts only, never customer text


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
                  approvals, failures: int) -> str:
    """Counts since the last summary; approvals are (id, short action). No customer text, no secrets."""
    lines = [f"{CLIP} *Daily summary* - {esc(business, 60)} ({esc(day_label, 20)})", "",
             f"New messages: {int(new_inputs)}", f"Bookings today: {int(bookings)}",
             f"Quotes sent: {int(quotes_sent)}", f"Documents logged: {int(documents)}",
             f"Failures: {int(failures)}", ""]
    approvals = list(approvals or [])
    if approvals:
        lines.append(f"*Waiting for you:* {len(approvals)}")
        lines += [f"#{a} {esc(t, 60)}" for a, t in approvals[:5]]
        if len(approvals) > 5:
            lines.append(f"...and {len(approvals) - 5} more")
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


def paused(): return f"{PAUSE} *Paused*\nAll outgoing actions are stopped. Send *resume* to continue."
def resumed(): return f"{PLAY} *Resumed*\nOutgoing actions are on again."
def not_done(i, detail): return f"{NO} *#{i} not done*\n{esc(detail, 200)}\nStill pending. Try *{i} 2 your text* or *{i} 3*."
def no_such(i, pending_ids): return f"{Q} *No approval #{i}*\nWaiting for you: {_ids(pending_ids)}"
def already(i, decision): return f"{INFO} *#{i} already {esc(decision, 20)}*"
def needs_text(i): return f"{PEN} *#{i} needs text*\nSend: *{i} 2 your reply text*"
def unsupported(i): return f"{INFO} *#{i} not supported yet*"
def command_failed(): return f"{NO} *Command failed*\nNothing was changed."
