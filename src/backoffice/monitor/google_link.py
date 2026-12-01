"""What happens when the Google link changes (plan m6-google-link section 4).

`on_connected(tools, kind)` runs in the consent thread after a Google sign-in worked and BEFORE the
page sees "connected". It rebuilds the Google clients in place, caches the account address in kv, and
on an account CHANGE resets everything that belongs to the old mailbox. It never raises. No token,
token path, spreadsheet id or exception text is ever stored, audited or returned (rule 13).
"""
from __future__ import annotations

import json
import logging
import os

log = logging.getLogger("google_link")

_MESSAGES = {
    "env_sheets_id": "Your settings file (.env) still names the old spreadsheet (SHEETS_ID). "
                     "Remove that line and restart so a new sheet can be made.",
    "env_notes_doc_id": "Your settings file (.env) still names the old notes document (NOTES_DOC_ID). "
                        "Remove that line and restart.",
    "env_research_doc_id": "Your settings file (.env) still names the old research document (RESEARCH_DOC_ID). "
                           "Remove that line and restart.",
    "env_calendar_id": "Your settings file (.env) names a calendar (GOOGLE_CALENDAR_ID) from the old account. "
                       "Change it, or remove it to use the new account's main calendar.",
    "lookalike_domains": "Impersonation checks still use your old email domain. "
                         "Ask the agent on Telegram to add the new one.",
    "sheets_refs_not_cleared": "Old spreadsheet row links could not be cleared. "
                               "Quote and client rows may be written to the wrong place.",
    "new_records": "A new records sheet and notes document will be made the first time they are needed.",
}
_KV_IDS = ("sheets_id", "sheets_url", "sheets_told", "notes_doc_id", "research_doc_id")
_OPEN = ("open", "waiting_client", "waiting_owner")


def _kv(store, key: str) -> str:
    try:
        return store.kv_get(key) or ""
    except Exception:
        return ""


def _set(store, key: str, value: str) -> None:
    try:
        store.kv_set(key, value)
    except Exception:
        log.warning("google link: could not write %s", key)


def _audit(tools, decision: str, tool: str, result: str, reason: str, subject: str) -> None:
    try:
        from ..contracts.pipeline import InboundItem
        from ..core.audit import audit
        now = tools.clock.now()
        audit(tools, InboundItem(id=f"google-{decision}-{now.isoformat()}", source="tool_output",
                                 sender="google-link", subject=subject, received_at=now), decision, tool, result, reason)
    except Exception:
        pass  # an audit failure must not break the connect


def _warn(code: str, message: str | None = None) -> dict:
    return {"code": code, "message": message or _MESSAGES.get(code, "")}


def is_change(kind: str, old: str, new: str) -> bool:
    """Plan 4.4. An unreadable address after a "change" flow counts as a change (cleanup is safe)."""
    if kind == "change":
        return new != old or new == ""
    return old != "" and new != "" and new != old


def _cleanup(tools, new: str) -> tuple[list[dict], dict]:
    """Reset mailbox-bound state. Each step is isolated; returns (warnings, counts)."""
    store = tools.store
    warnings: list[dict] = []
    counts = {"threads": 0, "approvals": 0, "refs": 0}

    def step(name: str, fn) -> None:
        try:
            fn()
        except Exception:
            log.warning("google link: cleanup step %s failed", name)
            warnings.append(_warn(f"cleanup_incomplete:{name}", "Part of the clean-up did not finish. "
                                  "Check the Activity page."))

    step("ids", lambda: [_set(store, k, "") for k in _KV_IDS])
    for code, var in (("env_sheets_id", "SHEETS_ID"), ("env_notes_doc_id", "NOTES_DOC_ID"),
                      ("env_research_doc_id", "RESEARCH_DOC_ID")):
        if os.environ.get(var, "").strip():
            warnings.append(_warn(code))
    if os.environ.get("GOOGLE_CALENDAR_ID", "").strip() not in ("", "primary"):
        warnings.append(_warn("env_calendar_id"))

    def refs() -> None:
        fn = getattr(store, "clear_sheets_refs", None)
        if fn is None:
            warnings.append(_warn("sheets_refs_not_cleared"))
            return
        counts["refs"] = int(fn() or 0)
    step("sheets_refs", refs)

    def cal() -> None:
        from datetime import timezone

        def utc(d):
            return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)
        now = utc(tools.clock.now())
        n = sum(1 for b in store.list_bookings(status="confirmed") if b.calendar_event_id and utc(b.start) >= now)
        if n:
            warnings.append(_warn("old_calendar_events",
                                  f"{n} upcoming bookings are on the old calendar. "
                                  "Moving or cancelling them from here will not work."))
    step("calendar", cal)

    def threads() -> None:
        for t in store.list_threads():
            if t.status in _OPEN:
                t.status = "stopped"
                store.upsert_thread(t)
                counts["threads"] += 1
    step("threads", threads)

    def approvals() -> None:
        try:
            have = json.loads(_kv(store, "google_stale_approvals") or "[]")
            have = [int(i) for i in have if isinstance(i, int)] if isinstance(have, list) else []
        except (ValueError, TypeError):
            have = []
        ids = set(have)
        for a in store.list_approvals("pending"):
            if a.kind != "config_draft" and a.id is not None:
                ids.add(int(a.id))
                counts["approvals"] += 1
        store.kv_set("google_stale_approvals", json.dumps(sorted(ids)))
    step("approvals", approvals)

    step("poll_skip", lambda: store.kv_set("poll_skip", ""))

    try:  # rule 14: the config is only READ here
        domains = [d.lower() for d in (tools.config.trust.owner_email_domains or [])]
        dom = new.rsplit("@", 1)[1].lower() if "@" in new else ""
        if domains and (not dom or dom not in domains):
            warnings.append(_warn("lookalike_domains"))
    except Exception:
        pass
    warnings.append(_warn("new_records"))
    return warnings, counts


def on_connected(tools, kind: str) -> None:
    """Never raises. kind is "connect" | "reconnect" | "change"."""
    try:
        _on_connected(tools, kind)
    except Exception as e:
        log.warning("google link: on_connected failed: %s", type(e).__name__)
        if tools is not None:
            _set(tools.store, "google_restart_needed", "1")


def _on_connected(tools, kind: str) -> None:
    if tools is None:
        return
    store = tools.store
    from ..tools import factory
    info = factory.rebuild_google(tools)
    _set(store, "google_restart_needed", "1" if info.get("failed") else "")
    new = str(info.get("account") or "").strip().lower()
    old = _kv(store, "google_account_last")
    _set(store, "google_account", new)
    changed = is_change(kind, old, new)
    if new:
        _set(store, "google_account_last", new)
    _audit(tools, "google_connected", "google.connect", f"kind={kind}, address={new or 'unknown'}",
           "Google sign-in finished", "Google connected")
    if not changed:
        return
    warnings, counts = _cleanup(tools, new)
    _audit(tools, "google_account_changed", "google.connect", f"from={old or 'unknown'}, to={new or 'unknown'}",
           f"{counts['threads']} threads stopped, {counts['approvals']} approvals held, "
           f"{counts['refs']} row refs cleared", "Google account changed")
    _set(store, "google_change_notice", json.dumps(
        {"from": old, "to": new, "at": tools.clock.now().isoformat(), "warnings": warnings}))


def remember_current_account(tools) -> None:
    """Before a change: if no previous address is cached, take the cached one or best-effort read it,
    so a change can be detected afterwards. Never raises, never blocks the route."""
    try:
        store = tools.store
        if _kv(store, "google_account_last"):
            return
        cached = _kv(store, "google_account")
        if cached:
            _set(store, "google_account_last", cached)
            return
        from ..tools import google_auth
        if not google_auth.is_connected():
            return
        gm = tools.gmail
        read = getattr(gm, "account_address", None) or getattr(getattr(gm, "_i", None), "account_address", None)
        addr = str(read() or "").strip().lower() if read else ""
        if addr:
            _set(store, "google_account_last", addr)
    except Exception:
        pass
