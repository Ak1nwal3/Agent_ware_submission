"""Read-side views for the /app pages (plan m6-app-live). Pure functions: no FastAPI import.
Everything is derived from the existing Store; shown text is the already redacted audit text (rule 13)."""
from __future__ import annotations

import csv
import io
import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ..scheduler.poll import tick_seconds

FILTERS = ("all", "acted", "asked", "paused", "failed", "flagged")
MAX_Q = 100
CSV_CAP = 5000
RECENT_LIMIT = 5
CSV_COLUMNS = ["id", "time", "source", "outcome", "decision", "tool", "result", "reason", "input", "flags"]
FLAGGED = {"hidden_text", "impersonation", "injection_attempt", "non_owner_command", "egress_attempt",
           "secret_redacted", "zero_width_chars", "payment_detail_change", "amount_mismatch",
           "price_mismatch", "broken_data"}
SETTINGS_SECTIONS = ("business", "services", "hours", "automation", "autonomy", "notifications", "telegram")

AUTONOMY_LABELS = {
    "booking": "Bookings", "reschedule": "Reschedules", "cancel": "Cancellations",
    "standard_quote": "Standard quotes", "logging": "Logging", "reminder": "Reminders",
    "follow_up": "Follow-ups", "label": "Labels", "answer_question": "Answers to questions",
    "discount": "Discounts", "unknown_item": "Unknown items", "refund": "Refunds",
    "complaint": "Complaints", "outside_rules": "Anything outside the rules",
    "delete_email": "Delete email", "spend_money": "Spend money",
    "change_rules_from_email": "Change rules from an email",
}
_DAYS = (("mon", "Monday"), ("tue", "Tuesday"), ("wed", "Wednesday"), ("thu", "Thursday"),
         ("fri", "Friday"), ("sat", "Saturday"), ("sun", "Sunday"))


# ---- small helpers ---------------------------------------------------------------------------
def _utc(dt):
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def iso(dt) -> str | None:
    d = _utc(dt)
    return d.isoformat() if d else None


def _tz(tools):
    try:
        return ZoneInfo(tools.config.timezone)
    except Exception:
        return timezone.utc


def _local_date(tools, dt):
    return _utc(dt).astimezone(_tz(tools)).date()


def _now(tools):
    return _utc(tools.clock.now())


def _env_int(name: str, default: int) -> int:
    try:
        return int(str(os.environ.get(name)).strip())
    except (TypeError, ValueError):
        return default


def schedule_info() -> dict:
    """Same env reads and clamps as scheduler/jobs.py (its _env_int is private)."""
    weekday = _env_int("REPORT_WEEKDAY", 0)
    if not 0 <= weekday <= 6:
        weekday = 0
    return {"daily_summary_hour": min(23, max(0, _env_int("SUMMARY_HOUR", 18))),
            "weekly_report": {"weekday": weekday, "hour": min(23, max(0, _env_int("REPORT_HOUR", 8)))}}


def _safe(fn, default):
    try:
        return fn()
    except Exception:
        return default


# ---- outcome / source / title ----------------------------------------------------------------
_ACT_TOOLS = {"gmail.send", "calendar.create_event", "calendar.cancel_event", "calendar.move_event",
              "sheets.append_row", "sheets.update_cell", "store.add_booking"}
_OUTCOME_PREFIX = {"acted": "Acted", "clarified": "Acted", "asked_owner": "Asked owner", "paused": "Paused",
                   "failed": "Failed", "ignored": "Logged"}
_EXACT = {
    "owner_approve:acted": "Acted", "owner_approve:clarified": "Acted", "owner_edit:acted": "Acted",
    "owner_edit:clarified": "Acted", "owner_approve:paused": "Paused", "owner_edit:paused": "Paused",
    "owner_approve:failed": "Failed", "owner_edit:failed": "Failed", "owner_rejected:failed": "Failed",
    "owner_pause": "Paused",
    "owner_note_failed": "Failed", "owner_notes_read:failed": "Failed", "owner_research:failed": "Failed",
    "owner_research_failed": "Failed",
    "owner_email_customers:planned": "Asked owner",
    "config_questions_asked": "Asked owner", "config_approval_sent": "Asked owner",
    "config_applied": "Acted", "config_undone": "Acted",
    "config_apply_failed": "Failed", "config_undo_failed": "Failed",
    "onboarding_draft_submitted": "Asked owner", "onboarding_draft_failed": "Failed",
    "telegram_owner_bound": "Acted", "telegram_link_failed": "Failed",
    "web_pause": "Paused",
}


def _outcome(d: str, tool: str, result: str, reason: str, recovered: bool) -> str:
    if d.startswith("outcome:"):
        return _OUTCOME_PREFIX.get(d[8:], "Logged")
    if d == "failed":
        return "Failed"
    if d == "tool_call":
        if tool in _ACT_TOOLS:
            return "Acted"
        return "Asked owner" if tool == "store.add_approval" else "Logged"
    if d == "tool_blocked":
        return "Paused" if "paused" in f"{reason} {result}".lower() else "Logged"
    if d == "tool_error":
        return "Logged" if recovered else "Failed"
    if d in _EXACT:
        return _EXACT[d]
    if d == "owner_email_customers:blocked":
        return "Paused" if "paused" in result.lower() else "Failed"
    if d == "job_paused":
        return "Paused"
    if d.startswith("job_"):
        if d in ("job_daily_summary", "job_weekly_report"):
            if tool == "owner.send":
                if result.startswith(("sent:", "queued:")):
                    return "Acted"
                return "Failed" if result.startswith("failed:") else "Logged"
            if tool == "sheets.append_row":
                if result == "ok":
                    return "Acted"
                return "Failed" if result.startswith("failed:") else "Logged"
            return "Logged"
        if d.endswith("_sent"):
            return "Acted"
        if d.endswith("_failed"):
            return "Failed"
        return "Logged"
    if d.endswith("_failed") or d.endswith(":failed"):
        return "Failed"
    return "Logged"


_TOOL_TITLE = {
    "gmail.send": "Sent an email", "calendar.create_event": "Added a calendar event",
    "calendar.cancel_event": "Cancelled a calendar event", "calendar.move_event": "Moved a calendar event",
    "sheets.append_row": "Wrote to Google Sheets", "sheets.update_cell": "Wrote to Google Sheets",
    "store.add_approval": "Asked you to decide", "store.add_booking": "Recorded a booking",
    "gmail.add_label": "Labelled an email", "owner.send": "Messaged you",
}
_OUTCOME_TITLE = {"acted": "Finished a request", "clarified": "Asked a customer one question",
                  "asked_owner": "Held a request for you", "paused": "Held a request while paused",
                  "failed": "Could not finish a request", "ignored": "Ignored a message"}
_JOB = re.compile(r"^job_(.+)_(sent|failed)$")


def _title(d: str, tool: str) -> str:
    if d == "tool_call" and tool in _TOOL_TITLE:
        return _TOOL_TITLE[tool]
    if d.startswith("outcome:") and d[8:] in _OUTCOME_TITLE:
        return _OUTCOME_TITLE[d[8:]]
    if d == "job_paused":
        return "Held a job while paused"
    m = _JOB.match(d)
    if m:
        kind = m.group(1).replace("_", " ")
        return f"Sent a {kind}" if m.group(2) == "sent" else f"Could not send a {kind}"
    if d in ("web_pause", "owner_pause"):
        return "Paused the agent"
    if d in ("web_resume", "owner_resume"):
        return "Resumed the agent"
    if d == "web_decision":
        return "Decision made on this site"
    text = d.replace("_", " ").replace(":", " ").strip()
    return text[:1].upper() + text[1:]


def _source(input_text: str, input_id: str) -> str:
    if input_id.startswith("web-") or ":web:" in input_id:
        return "web"
    head = input_text.split(" from ", 1)[0].strip().lower() if " from " in input_text else ""
    if head in ("email", "telegram", "whatsapp", "scheduler"):
        return head
    return "system"


def derive_rows(rows) -> list[dict]:
    """One pass over all audit rows (any order of ids). Returns ActivityRow dicts in the same order."""
    later_calls: dict[str, set[str]] = {}
    recovered = [False] * len(rows)
    for i in range(len(rows) - 1, -1, -1):
        r = rows[i]
        seen = later_calls.setdefault(r.input_id, set())
        if r.decision == "tool_error" and r.tool_called in seen:
            recovered[i] = True
        if r.decision == "tool_call":
            seen.add(r.tool_called)
    out = []
    for i, r in enumerate(rows):
        d, tool = r.decision or "", r.tool_called or ""
        flags = list(r.flags or [])
        out.append({
            "id": r.id, "time": iso(r.time), "input_id": r.input_id,
            "source": _source(r.input or "", r.input_id or ""),
            "title": _title(d, tool), "tool": tool, "decision": d,
            "outcome": _outcome(d, tool, r.result or "", r.reason or "", recovered[i]),
            "reason": r.reason or "", "input": r.input or "", "result": r.result or "",
            "flags": flags, "flagged": any(f in FLAGGED for f in flags),
        })
    return out


# ---- activity --------------------------------------------------------------------------------
_FILTER_OUTCOME = {"acted": "Acted", "asked": "Asked owner", "paused": "Paused", "failed": "Failed"}


def validate_activity(filter_, q, before, limit, paged: bool = True):
    """Returns (params, fields). fields is non-empty on a bad value."""
    fields: dict = {}
    f = "all" if filter_ in (None, "") else filter_
    if f not in FILTERS:
        fields["filter"] = "Unknown filter."
    qq = q or ""
    if len(qq) > MAX_Q:
        fields["q"] = "Search is too long."
    bf, lim = None, 50
    if paged:
        if before not in (None, ""):
            try:
                bf = int(before)
            except (TypeError, ValueError):
                fields["before"] = "Must be a number."
        if limit not in (None, ""):
            try:
                lim = int(limit)
                if not 1 <= lim <= 100:
                    raise ValueError
            except (TypeError, ValueError):
                fields["limit"] = "Must be 1 to 100."
    return {"filter": f, "q": qq, "before": bf, "limit": lim}, fields


def _matches(row: dict, f: str, q: str) -> bool:
    if f in _FILTER_OUTCOME and row["outcome"] != _FILTER_OUTCOME[f]:
        return False
    if f == "flagged" and not row["flagged"]:
        return False
    if q:
        hay = " ".join(str(row[k]) for k in ("input", "decision", "tool", "result", "reason", "title")).lower()
        if q.lower() not in hay:
            return False
    return True


def _filtered(tools, f: str, q: str) -> list[dict]:
    rows = derive_rows(tools.store.audit_rows())
    rows = [r for r in rows if _matches(r, f, q)]
    rows.sort(key=lambda r: r["id"] or 0, reverse=True)
    return rows


def build_activity(tools, filter_: str, q: str, before: int | None, limit: int) -> dict:
    rows = _filtered(tools, filter_, q)
    total = len(rows)
    if before is not None:
        rows = [r for r in rows if (r["id"] or 0) < before]
    page = rows[:limit]
    nxt = page[-1]["id"] if page and len(rows) > limit else None
    return {"total": total, "rows": page, "next": nxt}


def _csv_cell(v) -> str:
    s = str(v if v is not None else "")
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def activity_csv(tools, filter_: str, q: str) -> str:
    rows = _filtered(tools, filter_, q)[:CSV_CAP]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(CSV_COLUMNS)
    for r in rows:
        w.writerow([_csv_cell(x) for x in (r["id"], r["time"], r["source"], r["outcome"], r["decision"], r["tool"],
                                           r["result"], r["reason"], r["input"], " ".join(r["flags"]))])
    return buf.getvalue()


# ---- approvals -------------------------------------------------------------------------------
_TYPE_TAG = {"refund": "Refund", "complaint": "Complaint", "booking": "Booking", "reschedule": "Reschedule",
             "cancel": "Cancel", "quote": "Quote", "invoice": "Invoice", "question": "Question"}
_APPROVAL_RE = re.compile(r"^approval (\d+)\b")
_DECIDE_DECISIONS = {"owner_approve:acted", "owner_approve:clarified", "owner_edit:acted", "owner_edit:clarified",
                     "owner_rejected"}


def _tag(ap) -> str:
    if ap.kind == "config_draft":
        return "Settings draft"
    if ap.kind == "owner_task":
        return "Task"
    p = ap.payload or {}
    if "discount_request" in (p.get("flags") or []):
        return "Discount"
    return _TYPE_TAG.get(str(p.get("type", "")).lower(), "Request")


def approve_effect(ap) -> str:
    p = ap.payload or {}
    if ap.kind == "owner_task":
        return "sends_emails"
    proposed = p.get("proposed")
    if proposed == "confirm_booking":
        return "books"
    if proposed == "reschedule":
        return "reschedules"
    return "marks_handled"


def sends_something(ap, choice: str) -> bool:
    if choice == "edit":
        return True
    return choice == "approve" and approve_effect(ap) in ("books", "reschedules", "sends_emails")


def _dt_iso(v):
    if isinstance(v, datetime):
        return iso(v)
    if isinstance(v, str) and v:
        try:
            return iso(datetime.fromisoformat(v))
        except ValueError:
            return None
    return None


def stale_approval_ids(tools) -> frozenset:
    """Approval ids that belong to a previous Google account (kv JSON list of ints; bad value = none)."""
    import json
    try:
        v = json.loads(_kv(tools, "google_stale_approvals") or "[]")
        return frozenset(int(i) for i in v if isinstance(i, int) and not isinstance(i, bool)) \
            if isinstance(v, list) else frozenset()
    except (ValueError, TypeError):
        return frozenset()


STALE_TEXT = ("This email came to your previous Google account, so nothing was sent. "
              "Reject it, or write to the customer yourself.")


def _sender_check_text(ap) -> str:
    """Email check lines from the stored ApprovedAction (hash-checked); '' for rows that carry none."""
    if ap.kind != "action":
        return ""
    try:
        from ..core.approvals import load_bound
        aa = load_bound(ap)
    except Exception:
        return ""
    d = " ".join(str(aa.auth_detail or "").split())[:120]
    line = ("Sender verified" if aa.auth == "pass" else
            f"Sender NOT verified ({d})" if aa.auth == "fail" and d else
            "Sender NOT verified" if aa.auth == "fail" else "Sender check unavailable")
    rt = " ".join(str(aa.reply_to_header or "").split())[:80]
    if rt:  # core sets it only when it differs from the sender
        line += f". Reply-To differs: {rt}"
    return line


def _part_text(ap) -> str:
    """'Part N of this email.' for a held part > 0 (1-based for people); '' for part 0 and old rows."""
    if ap.kind != "action":
        return ""
    try:
        from ..core.approvals import load_bound
        part = int(load_bound(ap).part)
    except Exception:
        return ""
    return f"Part {part + 1} of this email." if part > 0 else ""


def approval_item(ap, cfg, owner_channel: str = "telegram", stale_ids=frozenset()) -> dict:
    # the sender check rides in "reason" (the JS shows it as text), so no new item keys
    reason = " ".join(x for x in (_part_text(ap), ap.reason, _sender_check_text(ap)) if x)
    base = {"id": ap.id, "kind": ap.kind, "tag": _tag(ap), "title": ap.action_proposed, "reason": reason,
            "created_at": iso(ap.created_at)}
    if ap.kind == "config_draft":
        return {**base, "can_decide": False, "decide_via": "telegram", "can_edit": False,
                "customer": {"name": "", "email": "", "subject": ""}, "request": {}, "approve_effect": "marks_handled",
                "reject_effect": "nothing_sent", "recipients_count": 0, "flags": [], "holding_sent": False}
    p = ap.payload if isinstance(ap.payload, dict) else {}
    base["stale"] = ap.id in stale_ids  # True: it came to a previous Google account; Approve is refused
    if base["stale"]:
        from ..core.blocked import OWNER_TASK_STALE_TEXT
        base["stale_text"] = OWNER_TASK_STALE_TEXT if ap.kind == "owner_task" else STALE_TEXT
    else:
        base["stale_text"] = ""
    svc_name = str(p.get("service") or "")
    svc = _safe(lambda: cfg.find_service(svc_name), None) if svc_name else None
    recipients = p.get("recipients")
    return {**base, "can_decide": True, "decide_via": "web", "can_edit": ap.kind == "action",
            "customer": {"name": str(p.get("client_name") or ""), "email": str(p.get("sender") or ""),
                         "subject": str(p.get("subject") or "")},
            "request": {"proposed": str(p.get("proposed") or ""), "service": svc_name,
                        "service_known": svc is not None,
                        "list_price": svc.price if svc is not None else None,
                        "currency": getattr(cfg, "currency", ""),
                        "requested_start": _dt_iso(p.get("requested_start")),
                        "requested_end": _dt_iso(p.get("requested_end"))},
            "approve_effect": approve_effect(ap),
            "reject_effect": "tells_customer_time_unavailable" if p.get("picked_slot") else "nothing_sent",
            "recipients_count": len(recipients) if ap.kind == "owner_task" and isinstance(recipients, list) else 0,
            "flags": [str(f) for f in (p.get("flags") or [])] if isinstance(p.get("flags"), list) else [],
            "holding_sent": bool(p.get("holding_sent"))}


def _sorted_pending(tools):
    aps = tools.store.list_approvals("pending")
    return sorted(aps, key=lambda a: (_utc(a.created_at) or datetime.min.replace(tzinfo=timezone.utc), a.id or 0))


def _decided_via(rows) -> dict[int, str]:
    out: dict[int, str] = {}
    for r in rows:  # ascending ids: later decisions overwrite
        if r.decision not in _DECIDE_DECISIONS:
            continue
        m = _APPROVAL_RE.match(r.result or "")
        if not m:
            continue
        iid = r.input_id or ""
        via = "web" if ":web:" in iid else "telegram" if iid.startswith("telegram:") else \
            "whatsapp" if iid.startswith("whatsapp:") else ""
        out[int(m.group(1))] = via
    return out


def build_approvals(tools, status: str, owner_channel: str = "telegram") -> dict:
    cfg, st = tools.config, tools.store
    pending = _sorted_pending(tools)
    stale = stale_approval_ids(tools)
    actionable = [a for a in pending if a.kind in ("action", "owner_task")]
    drafts = [a for a in pending if a.kind == "config_draft"]
    counts = {"pending": len(pending), "settings_drafts": len(drafts)}
    if status != "history":
        items = [approval_item(a, cfg, owner_channel, stale) for a in pending]
        for a in st.list_approvals("approved"):  # a batch that sent to some recipients and stopped: owner must see it
            if a.kind == "owner_task" and not a.executed_hash:
                it = approval_item(a, cfg, owner_channel, stale)
                items.append({**it, "partly_sent": True, "title": f"Partly sent: {it['title']}"})
        if any(i.get("partly_sent") for i in items):
            counts["partly_sent"] = sum(1 for i in items if i.get("partly_sent"))
        return {"status": "pending", "counts": counts, "items": items}
    now = _now(tools)
    via = _decided_via(st.audit_rows())
    items = []
    allap = st.list_approvals()
    replaced_by = {a.supersedes: a.id for a in allap if a.supersedes}
    for a in allap:
        if a.decision == "pending":
            continue
        when = _utc(a.decided_at) or _utc(a.created_at)
        if when is None or now - when > timedelta(days=30):
            continue
        dv = owner_channel if a.kind == "config_draft" else via.get(a.id or -1, "")
        items.append((when, {"id": a.id, "kind": a.kind, "tag": _tag(a), "decision": a.decision,
                             "title": a.action_proposed + (f" (replaced by #{replaced_by[a.id]})" if a.decision == "superseded" and a.id in replaced_by else ""),
                             "decided_at": iso(a.decided_at), "decided_via": dv}))
    items.sort(key=lambda t: t[0], reverse=True)
    return {"status": "history", "counts": counts, "items": [i for _, i in items[:100]]}


# ---- integrations ----------------------------------------------------------------------------
def _conn(state: str, ok=None, err=None) -> dict:
    return {"state": state, "last_ok_at": iso(ok), "last_error_at": iso(err)}


SERVICES = ("gmail", "calendar", "sheets", "docs")


def _kv(tools, key: str) -> str:
    try:
        return tools.store.kv_get(key) or ""
    except Exception:
        return ""


def svc_off_set(tools) -> frozenset:
    """Services the owner switched off (kv svc_off:<name> == "1" exactly; anything else is on)."""
    return frozenset(n for n in SERVICES if _kv(tools, f"svc_off:{n}") == "1")


def google_states(rows, off=frozenset()) -> dict:
    token_file = os.getenv("GOOGLE_TOKEN_FILE") or ""
    scopes: set = set()
    try:
        from ..tools.google_auth import BASE_SCOPES, DOCS_SCOPE, SHEETS_SCOPE, _saved_scopes
        if token_file:
            scopes = set(_saved_scopes(token_file))
    except Exception:
        BASE_SCOPES, SHEETS_SCOPE, DOCS_SCOPE = [], "", ""
    present = bool(scopes)
    ok: dict[str, datetime] = {}
    err: dict[str, datetime] = {}
    for r in rows:
        pre = (r.tool_called or "").split(".", 1)[0]
        if pre not in SERVICES or "." not in (r.tool_called or ""):
            continue
        t = _utc(r.time)
        bucket = ok if r.decision == "tool_call" else err if r.decision == "tool_error" else None
        if bucket is not None and (pre not in bucket or t > bucket[pre]):
            bucket[pre] = t

    def one(svc: str, needed: set) -> dict:
        if not present or not needed <= scopes:
            state = "needs_attention" if (svc in ("sheets", "docs") and present) else "disconnected"
        elif svc in off:
            state = "turned_off"
        else:
            state = "connected"
        o, e = ok.get(svc), err.get(svc)
        if state == "connected" and e is not None and (o is None or e > o):
            state = "needs_attention"
        return _conn(state, o, e)

    base = set(BASE_SCOPES)
    return {"token_present": present, "gmail": one("gmail", base), "calendar": one("calendar", base),
            "sheets": one("sheets", {SHEETS_SCOPE}), "docs": one("docs", {DOCS_SCOPE})}


def telegram_state(tg: dict) -> str:
    if not tg.get("enabled"):
        return "not_enabled"
    return "connected" if tg.get("connected") else "not_connected"


def _tg_conn(tg: dict) -> dict:
    s = telegram_state(tg)
    return _conn("not_enabled" if s == "not_enabled" else "connected" if s == "connected" else "disconnected")


def _google_account(tools) -> str | None:
    """Cached address only (kv). Never read from the token and never a network call on a page load."""
    return _kv(tools, "google_account") or None


def _last_change(tools):
    import json
    raw = _kv(tools, "google_change_notice")
    if not raw:
        return None
    try:
        d = json.loads(raw)
        if not isinstance(d, dict):
            return None
        warns = [{"code": str(w.get("code", "")), "message": str(w.get("message", ""))}
                 for w in (d.get("warnings") or []) if isinstance(w, dict)]
        return {"from": str(d.get("from", "")), "to": str(d.get("to", "")), "at": str(d.get("at", "")),
                "warnings": warns}
    except (ValueError, TypeError):
        return None


def build_integrations(tools, tg: dict, can_connect_here: bool) -> dict:
    off = svc_off_set(tools)
    g = google_states(_safe(tools.store.audit_rows, []), off)
    try:
        from ..tools import google_auth
        connected = bool(google_auth.is_connected())
        connecting = google_auth.connect_status().get("state") == "running"
    except Exception:
        connected, connecting = False, False
    return {"checked_at": iso(_now(tools)), "telegram": {**tg, "state": telegram_state(tg)},
            "google": {"token_present": g["token_present"], "can_connect_here": bool(can_connect_here),
                       "connected": connected, "connecting": connecting,
                       "account": _google_account(tools),
                       "enabled": {n: n not in off for n in SERVICES},
                       "gmail": g["gmail"], "calendar": g["calendar"], "sheets": g["sheets"], "docs": g["docs"],
                       "restart_needed": _kv(tools, "google_restart_needed") == "1",
                       "last_change": _last_change(tools)}}


# ---- summary ---------------------------------------------------------------------------------
def _client_name(st, client_id) -> str:
    c = _safe(lambda: st.get_client(client_id), None)
    if c is None:
        return "client"
    return c.name or (c.email.split("@")[0] if c.email else "") or "client"


def build_summary(tools, tg: dict) -> dict:
    cfg, st = tools.config, tools.store
    now = _now(tools)
    today = _local_date(tools, now)
    raw = _safe(st.audit_rows, [])
    rows = derive_rows(raw)
    todays = [(r, x) for r, x in zip(raw, rows) if _local_date(tools, r.time) == today]
    handled = {r.input_id for r, _ in todays if (r.decision or "").startswith("outcome:")}
    bookings = sum(1 for r, _ in todays if r.decision == "tool_call" and r.tool_called == "store.add_booking")
    failed = sum(1 for _, x in todays if x["outcome"] == "Failed")
    pending = _sorted_pending(tools)
    actionable = [a for a in pending if a.kind in ("action", "owner_task")]
    drafts = [a for a in pending if a.kind == "config_draft"]
    newest = max(raw, key=lambda r: (_utc(r.time), r.id or 0)) if raw else None
    recent = sorted(rows, key=lambda x: x["id"] or 0, reverse=True)[:RECENT_LIMIT]
    up = []
    for b in _safe(lambda: st.list_bookings(status="confirmed"), []):
        if _utc(b.start) >= now:
            up.append(b)
    up.sort(key=lambda b: _utc(b.start))
    upcoming = [{"id": b.id, "service": b.service, "client": _client_name(st, b.client_id),
                 "start": iso(b.start), "end": iso(b.end)} for b in up[:3]]
    g = google_states(raw, svc_off_set(tools))
    demo = getattr(getattr(tools, "clock", None), "demo", None)
    channel = "telegram" if tg.get("enabled") else "whatsapp"
    return {
        "now": iso(now), "timezone": cfg.timezone, "business_name": cfg.business_name,
        "paused": bool(st.is_paused()),
        "demo": {"enabled": bool(getattr(demo, "enabled", False)),
                 "minutes_per_day": float(getattr(demo, "minutes_per_day", 2.0) or 2.0)},
        "owner_channel": channel,
        "telegram": tg,
        "counts": {"handled_today": len(handled), "bookings_today": bookings, "waiting": len(actionable),
                   "failed_today": failed, "settings_drafts_waiting": len(drafts),
                   "queued_owner_messages": len(_safe(st.pending_owner_messages, []))},
        "last_activity_at": iso(newest.time) if newest else None,
        "tick_seconds": tick_seconds(),
        "schedule": schedule_info(),
        "needs_you": [approval_item(a, cfg, "telegram", stale_approval_ids(tools)) for a in actionable[:3]]
        + [{**approval_item(a, cfg, "telegram"), "partly_sent": True, "title": f"Partly sent: {a.action_proposed}"}
           for a in _safe(lambda: st.list_approvals("approved"), []) if a.kind == "owner_task" and not a.executed_hash][:3],
        "recent": recent,
        "upcoming": upcoming,
        "connections": {"telegram": _tg_conn(tg), "gmail": g["gmail"], "calendar": g["calendar"],
                        "sheets": g["sheets"], "docs": g["docs"]},
        "google_account": _google_account(tools),
    }


# ---- settings (read-only) --------------------------------------------------------------------
def build_settings(tools, section: str, tg: dict) -> dict | None:
    cfg = tools.config
    if section == "business":
        return {"name": cfg.business_name, "business_type": getattr(cfg, "business_type", "") or "",
                "contact": {"email": cfg.contact.email, "phone": cfg.contact.phone, "address": cfg.contact.address},  # email: read-only
                "google_email": _google_account(tools),
                "signature": cfg.signature, "timezone": cfg.timezone, "currency": cfg.currency,
                "assistant_name": cfg.assistant_name, "ai_disclosure": cfg.ai_disclosure,
                "edit_url": "/onboarding/profile"}
    if section == "services":
        return {"currency": cfg.currency,
                "services": [{"name": s.name, "price": s.price, "duration_min": s.duration_min,
                              "aliases": list(s.aliases)} for s in cfg.services],
                "edit_url": "/onboarding/services"}
    if section == "hours":
        days = []
        for key, label in _DAYS:
            ranges = [{"open": r.open, "close": r.close} for r in (cfg.hours.get(key) or [])]
            days.append({"day": key, "label": label, "open": bool(ranges), "ranges": ranges})
        return {"days": days, "appointment_minutes": cfg.appointment_minutes,
                "buffer_minutes": cfg.buffer_minutes, "edit_url": "/onboarding/hours"}
    if section == "automation":
        return {"follow_ups": {"after_days": cfg.follow_ups.after_days, "max_follow_ups": cfg.follow_ups.max_follow_ups},
                "reminder_hours_before": cfg.reminder_hours_before,
                "email_rate_limit_per_hour": cfg.email_rate_limit_per_hour,
                "ai_disclosure_on": True, "schedule": schedule_info(), "edit_url": "/onboarding/rules"}
    if section == "autonomy":
        def lab(keys):
            return [{"key": k, "label": AUTONOMY_LABELS.get(k, k.replace("_", " ").capitalize())} for k in keys]
        a = cfg.autonomy
        return {"acts_alone": lab(a.acts_alone), "needs_approval": lab(a.needs_approval), "never": lab(a.never)}
    if section == "notifications":
        sch = schedule_info()
        return {"items": [
            {"key": "approvals", "label": "Approval requests", "detail": "Each request that needs your decision."},
            {"key": "alerts", "label": "Alerts", "detail": "Failures, complaints, refunds and flagged emails."},
            {"key": "daily_summary", "label": "Daily summary", "detail": f"Every day at {sch['daily_summary_hour']:02d}:00."},
            {"key": "weekly_report", "label": "Weekly report",
             "detail": f"{_DAYS[sch['weekly_report']['weekday']][1]} at {sch['weekly_report']['hour']:02d}:00."}],
            "daily_summary_hour": sch["daily_summary_hour"], "weekly_report": sch["weekly_report"],
            "timezone": cfg.timezone}
    if section == "telegram":
        return {"state": telegram_state(tg), "account": tg.get("account"), "managed_in": tg.get("managed_in"),
                "can_disconnect": tg.get("can_disconnect", False)}
    return None


def outbox_attention(store, now: datetime, stale_min: int = 5) -> list[dict]:
    """Read-only monitor card (exec-p2): stuck (failed + result.stuck), unconfirmed (running > stale_min), queued."""
    out = []
    for e in store.outbox_list("failed") + store.outbox_list("running") + store.outbox_list("queued"):
        at = e.updated_at if e.updated_at.tzinfo else e.updated_at.replace(tzinfo=timezone.utc)
        n = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        gave_up = e.status != "done" and e.attempts > 3 and not e.result.get("stuck")  # scheduler MAX_RERUNS
        if e.status == "failed" and not e.result.get("stuck") and not gave_up:
            continue
        if e.status == "running" and not gave_up and n - at < timedelta(minutes=stale_min):
            continue
        what = f"gave up after {e.attempts} attempts" if gave_up else {"failed": f"stuck at step {e.result.get('stuck')}", "running": "unconfirmed (no result)",
                "queued": "queued"}[e.status]
        out.append({"key": e.key[:10], "kind": e.kind, "input_id": e.input_id, "status": what, "step": e.step,
                    "updated_at": e.updated_at.isoformat()})
    return out
