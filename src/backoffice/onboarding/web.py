"""Web onboarding forms: stage sections in the Store kv, then submit ONE normal config draft to the owner.

No FastAPI import. Never calls store.save_config and never calls apply.approve: the only way a staged
value reaches the live config is the owner's Approve on the owner channel (rule 14). Stored values are
data (rule 3); error messages are fixed text and never contain the submitted value. The business email is
never staged: it comes from the linked Google account (kv google_account) at submit time. A staged services
section may carry "removed": [exact names]; each becomes a {"name","remove":True} change, applied only on Approve.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Literal

from pydantic import BaseModel

from backoffice.contracts.config import DRAFT_FORBIDDEN, PROTECTED_PATHS, SETUP_FIELDS, BusinessConfig, ConfigDraft, FieldChange, Service
from backoffice.contracts.pipeline import InboundItem, Toolbox
from backoffice.core.audit import audit
from backoffice.core.executor import notify_owner
from backoffice.core.owner_buttons import yes_cancel

from .apply import current_config
from .draft import build_approval, render_summary

SECTIONS = ("profile", "services", "hours", "rules")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_STAGED = "onb_staged:"
_SUBMIT = "onb_submit"
_TIME = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class SectionError(ValueError):
    """fields maps a payload path ("services.0.price") to a fixed message. Never holds the input value."""

    def __init__(self, fields: dict[str, str]):
        super().__init__("invalid section")
        self.fields = dict(fields)


class SubmitResult(BaseModel):
    ok: bool
    reason: Literal["", "no_owner", "nothing_staged", "nothing_changed", "failed"] = ""
    approval_id: int | None = None
    changes: int = 0
    delivery: Literal["", "sent", "queued"] = ""


# ---- validation ------------------------------------------------------------------------------
def _bad_chars(s: str, allow_newline: bool = False) -> bool:
    return any((ord(c) < 32 and not (allow_newline and c == "\n")) or ord(c) == 127 for c in s)


def _text(payload: dict, key: str, path: str, errors: dict, lo: int, hi: int, *, allow_newline=False,
          label: str = "this") -> str:
    v = payload.get(key)
    if not isinstance(v, str):
        errors[path] = "Enter text." if lo else "Enter text or leave it empty."
        return ""
    v = v.replace("\r\n", "\n").strip()
    if _bad_chars(v, allow_newline):
        errors[path] = "Remove special control characters."
    elif len(v) < lo:
        errors[path] = "This field is required."
    elif len(v) > hi:
        errors[path] = f"Use at most {hi} characters."
    return v


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _int(payload: dict, key: str, path: str, errors: dict, lo: int, hi: int) -> int:
    v = payload.get(key)
    try:
        if isinstance(v, float) and math.isfinite(v) and v.is_integer():
            v = int(v)
    except (OverflowError, ValueError, TypeError):
        v = None
    if not _is_int(v):
        errors[path] = "Enter a whole number."
        return lo
    if v < lo or v > hi:
        errors[path] = f"Enter a number from {lo} to {hi}."
        return lo
    return v


def _check_keys(payload: dict, allowed: set[str], errors: dict) -> None:
    for k in payload:
        if k not in allowed:
            safe = k if isinstance(k, str) and re.fullmatch(r"[A-Za-z0-9_]{1,40}", k) else "_"
            errors[safe] = "This field is not accepted."


def _profile(p: dict) -> dict:
    e: dict[str, str] = {}
    # "email" is still tolerated (old clients) but ignored: the business email comes from the Google account
    _check_keys(p, {"business_name", "business_type", "email", "phone", "address", "signature"}, e)
    name = _text(p, "business_name", "business_name", e, 1, 80)
    q = {k: p.get(k, "") for k in ("phone", "address")}  # optional: a missing key is empty
    phone = _text(q, "phone", "phone", e, 0, 40)
    address = _text(q, "address", "address", e, 0, 200)
    sig = _text(p, "signature", "signature", e, 1, 500, allow_newline=True)
    out_type = None
    if "business_type" in p and p["business_type"] is not None:
        out_type = _text(p, "business_type", "business_type", e, 0, 60)
    if e:
        raise SectionError(e)
    out = {"business_name": name, "phone": phone, "address": address, "signature": sig}
    if out_type:  # missing or empty never wipes the saved value
        out["business_type"] = out_type
    return out


def _services(p: dict) -> dict:
    e: dict[str, str] = {}
    _check_keys(p, {"services", "removed"}, e)
    rows = p.get("services")
    if not isinstance(rows, list):
        e["services"] = "Send a list of services."
        raise SectionError(e)
    if not 1 <= len(rows) <= 50:
        e["services"] = "Add 1 to 50 services."
        raise SectionError(e)
    out, seen = [], set()
    for i, row in enumerate(rows):
        base = f"services.{i}"
        if not isinstance(row, dict):
            e[base] = "Enter the service details."
            continue
        extra: dict[str, str] = {}
        _check_keys(row, {"name", "price", "duration_min", "aliases"}, extra)
        for k, msg in extra.items():
            e[f"{base}.{k}"] = msg
        name = _text(row, "name", f"{base}.name", e, 1, 80)
        key = name.lower()
        if name and f"{base}.name" not in e:
            if key in seen:
                e[f"{base}.name"] = "Use each service name once."
            seen.add(key)
        price = row.get("price")
        try:
            ok = (not isinstance(price, bool) and isinstance(price, (int, float))
                  and math.isfinite(price) and 0 <= price <= 1e9)
        except (OverflowError, ValueError, TypeError):
            ok = False
        if not ok:
            e[f"{base}.price"] = "Enter a price from 0 to 1,000,000,000."
            price = 0
        elif isinstance(price, float) and price.is_integer():
            price = int(price)
        dur = _int(row, "duration_min", f"{base}.duration_min", e, 1, 1440)
        aliases = row.get("aliases", [])
        clean_aliases: list[str] = []
        if not isinstance(aliases, list) or len(aliases) > 10:
            e[f"{base}.aliases"] = "Use at most 10 alternative names."
        else:
            for j, a in enumerate(aliases):
                if not isinstance(a, str) or not 1 <= len(a.strip()) <= 80 or _bad_chars(a.strip()):
                    e[f"{base}.aliases.{j}"] = "Enter a name of 1 to 80 characters."
                else:
                    clean_aliases.append(a.strip())
        out.append({"name": name, "price": price, "duration_min": dur, "aliases": clean_aliases})
    removed: list[str] = []
    rem_in = p.get("removed", [])
    if not isinstance(rem_in, list) or len(rem_in) > 50:
        e["services.removed"] = "Send at most 50 service names to remove."
    else:
        kept = {s["name"].lower() for s in out}
        seen_rm: set[str] = set()
        for i, r in enumerate(rem_in):
            rp = f"services.removed.{i}"
            if not isinstance(r, str) or not 1 <= len(r.strip()) <= 80 or _bad_chars(r.strip()):
                e[rp] = "Enter a name of 1 to 80 characters."
            elif r.strip().lower() in kept:
                e[rp] = "Keep it or remove it, not both."
            elif r.strip().lower() not in seen_rm:
                seen_rm.add(r.strip().lower())
                removed.append(r.strip())
    if not e:
        try:
            for s in out:
                Service.model_validate(s)
        except Exception:
            e["services"] = "Check the service details."
    if e:
        raise SectionError(e)
    return {"services": out, "removed": removed}


def _hours(p: dict) -> dict:
    e: dict[str, str] = {}
    _check_keys(p, {"hours", "appointment_minutes", "buffer_minutes"}, e)
    appt = _int(p, "appointment_minutes", "appointment_minutes", e, 1, 1440)
    buf = _int(p, "buffer_minutes", "buffer_minutes", e, 0, 240)
    hours_in = p.get("hours")
    out: dict[str, list[dict]] = {}
    if not isinstance(hours_in, dict):
        e["hours"] = "Send the opening hours."
        raise SectionError(e)
    for day, ranges in hours_in.items():
        if day not in DAYS:
            e["hours"] = "Use the weekday codes mon to sun."
            continue
        base = f"hours.{day}"
        if not isinstance(ranges, list):
            e[base] = "Send a list of time ranges."
            continue
        if len(ranges) > 3:
            e[base] = "Use at most 3 time ranges per day."
            continue
        parsed: list[tuple[str, str]] = []
        for i, r in enumerate(ranges):
            if not isinstance(r, dict):
                e[f"{base}.{i}"] = "Enter an opening and closing time."
                continue
            extra: dict[str, str] = {}
            _check_keys(r, {"open", "close"}, extra)
            for k, msg in extra.items():
                e[f"{base}.{i}.{k}"] = msg
            o, c = r.get("open"), r.get("close")
            ok_o, ok_c = isinstance(o, str) and bool(_TIME.match(o)), isinstance(c, str) and bool(_TIME.match(c))
            if not ok_o:
                e[f"{base}.{i}.open"] = "Use a time like 09:00."
            if not ok_c:
                e[f"{base}.{i}.close"] = "Use a time like 17:00."
            if ok_o and ok_c:
                if o >= c:
                    e[f"{base}.{i}.close"] = "Closing time must be after opening time."
                else:
                    parsed.append((o, c))
        parsed.sort()
        for a, b in zip(parsed, parsed[1:]):
            if b[0] < a[1]:
                e[base] = "Time ranges must not overlap."
        out[day] = [{"open": o, "close": c} for o, c in parsed]
    if e:
        raise SectionError(e)
    return {"hours": out, "appointment_minutes": appt, "buffer_minutes": buf}


def _rules(p: dict) -> dict:
    e: dict[str, str] = {}
    _check_keys(p, {"follow_ups", "reminder_hours_before"}, e)
    fu = p.get("follow_ups")
    after = mx = 0
    if not isinstance(fu, dict):
        e["follow_ups"] = "Send the follow-up settings."
    else:
        extra: dict[str, str] = {}
        _check_keys(fu, {"after_days", "max_follow_ups"}, extra)
        for k, msg in extra.items():
            e[f"follow_ups.{k}"] = msg
        after = _int(fu, "after_days", "follow_ups.after_days", e, 1, 60)
        mx = _int(fu, "max_follow_ups", "follow_ups.max_follow_ups", e, 0, 2)  # rule 7: hard cap 2
    rem = _int(p, "reminder_hours_before", "reminder_hours_before", e, 1, 168)
    if e:
        raise SectionError(e)
    return {"follow_ups": {"after_days": after, "max_follow_ups": mx}, "reminder_hours_before": rem}


_VALIDATORS = {"profile": _profile, "services": _services, "hours": _hours, "rules": _rules}


def validate_section(section: str, payload: object) -> dict:
    """Normalized section data, or SectionError with per-field fixed messages."""
    fn = _VALIDATORS.get(section) if isinstance(section, str) else None
    if fn is None:
        raise SectionError({"_": "Unknown section."})
    if not isinstance(payload, dict):
        raise SectionError({"_": "Send a JSON object."})
    return fn(payload)


# ---- staging ---------------------------------------------------------------------------------
def _web_item(tools: Toolbox, tag: str) -> InboundItem:
    now = tools.clock.now()
    return InboundItem(id=f"web-{tag}-{now.isoformat()}", source="tool_output", sender="web-session",
                       subject="onboarding form", received_at=now)


def _audit(tools: Toolbox, tag: str, decision: str, tool: str, result: str, reason: str, flags=()) -> None:
    audit(tools, _web_item(tools, tag), decision, tool, result, reason, flags)


def _count(section: str, data: dict) -> int:
    return len(data.get("services", [])) if section == "services" else 1


def stage_section(tools: Toolbox, section: str, payload: object) -> dict:
    data = validate_section(section, payload)  # raises SectionError; nothing is written then
    saved_at = tools.clock.now().isoformat()
    tools.store.kv_set(_STAGED + section, json.dumps({"v": 1, "saved_at": saved_at, "data": data}))
    _audit(tools, section, "onboarding_section_staged", "store.kv_set", f"section={section}, items={_count(section, data)}",
           "web form saved to staging; config unchanged until the owner approves")
    return {"section": section, "saved_at": saved_at, "data": data}


def _read_staged(tools: Toolbox, section: str) -> dict | None:
    try:
        raw = tools.store.kv_get(_STAGED + section)
        if not raw:
            return None
        obj = json.loads(raw)
        if isinstance(obj, dict) and isinstance(obj.get("data"), dict):
            return {"saved_at": str(obj.get("saved_at") or ""), "data": obj["data"]}
    except Exception:
        pass
    return None


def staged_sections(tools: Toolbox) -> dict[str, dict | None]:
    return {s: _read_staged(tools, s) for s in SECTIONS}


# ---- view and changes ------------------------------------------------------------------------
def config_view(tools: Toolbox) -> dict:
    cfg = current_config(tools)
    return {
        "business_name": cfg.business_name,
        "business_type": cfg.business_type,
        "contact": {"email": cfg.contact.email, "phone": cfg.contact.phone, "address": cfg.contact.address},
        "signature": cfg.signature,
        "timezone": cfg.timezone,
        "currency": cfg.currency,
        "services": [{"name": s.name, "price": s.price, "duration_min": s.duration_min, "aliases": list(s.aliases)}
                     for s in cfg.services],
        "hours": {d: [{"open": r.open, "close": r.close} for r in cfg.hours.get(d, [])] for d in DAYS},
        "appointment_minutes": cfg.appointment_minutes,
        "buffer_minutes": cfg.buffer_minutes,
        "follow_ups": {"after_days": cfg.follow_ups.after_days, "max_follow_ups": cfg.follow_ups.max_follow_ups},
        "reminder_hours_before": cfg.reminder_hours_before,
    }


def _change(path: str, value) -> FieldChange:
    return FieldChange(path=path, value=value, confidence=1.0, source="text", question=None)


def _data_of(entry) -> dict | None:
    """Accept either section -> data or section -> {"saved_at","data"} (what staged_sections returns)."""
    if not isinstance(entry, dict):
        return None
    if isinstance(entry.get("data"), dict) and "saved_at" in entry:
        return entry["data"]
    return entry


def _valid_email(v) -> str | None:
    if not isinstance(v, str):
        return None
    v = v.strip().lower()
    if not v or len(v) > 120 or v.count("@") != 1 or re.search(r"\s", v) or v.startswith("@") or v.endswith("@"):
        return None
    return v


def changes_from_sections(staged: dict[str, dict], cfg: BusinessConfig,
                          google_email: str | None = None) -> list[FieldChange]:
    """One change per differing field, service and day. Never a protected path, timezone or currency.
    contact.email comes only from google_email (the linked Google account); with none, the current email stays."""
    out: list[FieldChange] = []

    def add(path: str, value) -> None:
        if path in PROTECTED_PATHS or path in DRAFT_FORBIDDEN or path not in SETUP_FIELDS:
            return
        out.append(_change(path, value))

    d = _data_of(staged.get("profile"))
    if d:
        if d.get("business_name") != cfg.business_name:
            add("business_name", d["business_name"])
        bt = d.get("business_type")
        if isinstance(bt, str) and bt.strip() and bt.strip() != cfg.business_type:
            add("business_type", bt.strip())
        contact = {"email": _valid_email(google_email) or cfg.contact.email,
                   "phone": d.get("phone", ""), "address": d.get("address", "")}
        if contact != {"email": cfg.contact.email, "phone": cfg.contact.phone, "address": cfg.contact.address}:
            add("contact", contact)
        if d.get("signature") != cfg.signature:
            add("signature", d["signature"])
    d = _data_of(staged.get("services"))
    if d:
        for s in d.get("services", []):
            cur = cfg.find_service(s["name"])
            same = (cur is not None and cur.name.lower() == s["name"].lower()
                    and float(cur.price) == float(s["price"]) and cur.duration_min == int(s["duration_min"])
                    and list(cur.aliases) == list(s.get("aliases", [])))
            if not same:
                add("services", [{"name": s["name"], "price": s["price"], "duration_min": s["duration_min"],
                                  "aliases": list(s.get("aliases", []))}])
        kept = {str(s.get("name", "")).lower() for s in d.get("services", []) if isinstance(s, dict)}
        done_rm: set[str] = set()
        for name in d.get("removed", []) or []:
            key = str(name).strip().lower()
            if not key or key in kept or key in done_rm:
                continue
            live = next((x for x in cfg.services if x.name.lower() == key), None)  # exact name, never an alias
            if live is None:
                continue  # already gone: skipped
            done_rm.add(key)
            add("services", [{"name": live.name, "remove": True}])
    d = _data_of(staged.get("hours"))
    if d:
        for day in DAYS:
            if day not in d.get("hours", {}):
                continue
            ranges = d["hours"][day]
            now = [{"open": r.open, "close": r.close} for r in cfg.hours.get(day, [])]
            if ranges != now:
                add("hours", {day: ranges})
        for k in ("appointment_minutes", "buffer_minutes"):
            if k in d and d[k] != getattr(cfg, k):
                add(k, d[k])
    d = _data_of(staged.get("rules"))
    if d:
        fu = d.get("follow_ups")
        if isinstance(fu, dict) and fu != {"after_days": cfg.follow_ups.after_days,
                                          "max_follow_ups": cfg.follow_ups.max_follow_ups}:
            add("follow_ups", fu)
        if "reminder_hours_before" in d and d["reminder_hours_before"] != cfg.reminder_hours_before:
            add("reminder_hours_before", d["reminder_hours_before"])
    return out


# ---- submit ----------------------------------------------------------------------------------
def _hash(changes: list[FieldChange]) -> str:
    blob = json.dumps([c.model_dump(mode="json") for c in changes], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def _read_submit(tools: Toolbox) -> dict | None:
    try:
        raw = tools.store.kv_get(_SUBMIT)
        obj = json.loads(raw) if raw else None
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _raw_sections(tools: Toolbox, staged: dict) -> dict:
    """The exact staged records this submit sent: section -> raw kv string."""
    out: dict[str, str] = {}
    for k, v in staged.items():
        if v:
            try:
                out[k] = tools.store.kv_get(_STAGED + k) or ""
            except Exception:
                pass
    return {k: v for k, v in out.items() if v}  # called once, before the send


def _clear_decided(tools: Toolbox) -> None:
    """Once the last submitted draft is approved, rejected or superseded, clear exactly the sections it sent
    (and only if they are unchanged since: newer staging is kept). kv only; never touches config."""
    sub = _read_submit(tools)
    if not sub or not isinstance(sub.get("approval_id"), int):
        return
    try:
        a = tools.store.get_approval(sub["approval_id"])
    except Exception:
        return
    if a is None or a.decision == "pending":
        return
    sent = sub.get("sections")
    if not isinstance(sent, dict):
        return
    for sec, raw in sent.items():
        try:
            if sec in SECTIONS and tools.store.kv_get(_STAGED + sec) == raw:
                tools.store.kv_set(_STAGED + sec, "")
        except Exception:
            pass


def submit_staged(tools: Toolbox, sections: tuple[str, ...] | None = None) -> SubmitResult:
    """sections=None sends every staged section (wizard). A tuple sends only those (settings edit screens)."""
    try:
        return _submit(tools, sections)
    except Exception as e:
        try:
            _audit(tools, "submit", "onboarding_draft_failed", "", type(e).__name__, "submit failed; nothing sent",
                   ["broken_data"])
        except Exception:
            pass
        return SubmitResult(ok=False, reason="failed")


def _google_email(tools: Toolbox) -> str | None:
    try:
        return _valid_email(tools.store.kv_get("google_account"))
    except Exception:
        return None


def _submit(tools: Toolbox, sections: tuple[str, ...] | None = None) -> SubmitResult:
    # 1. the one predicate for "the owner channel is Telegram" (app.py _telegram() uses the same)
    if callable(getattr(tools.owner, "set_owner_id", None)) and tools.config.trust.owner_telegram_id is None:
        return SubmitResult(ok=False, reason="no_owner")
    _clear_decided(tools)  # a rejected/superseded/approved earlier submit must not be re-sent
    staged = {k: v for k, v in staged_sections(tools).items() if sections is None or k in sections}
    if not any(staged.values()):
        return SubmitResult(ok=False, reason="nothing_staged")
    sent_raw = _raw_sections(tools, staged)  # read once, before the send, so it cannot race
    cfg = current_config(tools)
    changes = changes_from_sections({k: v for k, v in staged.items() if v}, cfg, _google_email(tools))
    if not changes:
        return SubmitResult(ok=False, reason="nothing_changed")
    digest = _hash(changes)
    prev = _read_submit(tools)
    if prev and prev.get("staged_hash") == digest and isinstance(prev.get("approval_id"), int):
        existing = tools.store.get_approval(prev["approval_id"])
        if existing is not None and existing.decision == "pending":  # double click: send nothing
            return SubmitResult(ok=True, approval_id=existing.id, changes=len(changes), delivery="")
    now = tools.clock.now()
    draft = ConfigDraft(changes=changes, status="pending")
    approval = build_approval(draft, cfg, "text", f"web:{digest[:12]}", now)
    approval.payload["origin"] = "web"
    approval.payload["staged_hash"] = digest
    new_id = tools.store.add_approval(approval)  # insert first: a failed insert never kills an open draft
    draft.id = new_id
    try:
        res = notify_owner(tools, render_summary(draft, cfg, new_id), yes_cancel(new_id), origin="web")
        delivery = "queued" if getattr(res, "status", "sent") == "queued" else "sent"
    except Exception:
        try:
            tools.store.decide_approval(new_id, "rejected", now)  # never leave an unsent draft pending
        except Exception:
            pass
        raise
    try:  # supersede every OTHER pending config draft (as service.py does for merged drafts)
        for other in tools.store.list_approvals("pending"):
            if other.kind == "config_draft" and other.id != new_id:
                try:
                    tools.store.decide_approval_if_pending(other.id, "edited", now)  # CAS: never overwrite a decision
                except Exception:
                    pass
    except Exception:
        pass
    tools.store.kv_set(_SUBMIT, json.dumps({"v": 1, "approval_id": new_id, "submitted_at": now.isoformat(),
                                            "staged_hash": digest,
                                            "sections": sent_raw}))
    _audit(tools, f"submit-{new_id}", "onboarding_draft_submitted", "owner.send_to_owner",
           f"approval_id={new_id}, changes={len(changes)}, delivery={delivery}",
           "web form draft sent to the owner; config unchanged until the owner approves")
    return SubmitResult(ok=True, approval_id=new_id, changes=len(changes), delivery=delivery)


def submit_status(tools: Toolbox) -> dict:
    sub = _read_submit(tools)
    if not sub or not isinstance(sub.get("approval_id"), int):
        return {"state": "none", "approval_id": None}
    aid = sub["approval_id"]
    try:
        a = tools.store.get_approval(aid)
    except Exception:
        a = None
    if a is None:
        return {"state": "none", "approval_id": aid}
    state = {"pending": "pending", "approved": "approved", "rejected": "rejected", "edited": "superseded",
             "superseded": "superseded"}.get(
        a.decision, "pending")
    if state != "pending":
        _clear_decided(tools)  # the only write on a GET, and kv only
    return {"state": state, "approval_id": aid}
