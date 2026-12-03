"""Focus mode: the owner works through tasks one at a time and replies "yes"/"no" to the one shown.
State lives in Store.kv. A stale or non-pending focus never approves anything (rules 5, 14)."""
from __future__ import annotations

import json
from datetime import datetime

from backoffice.contracts.pipeline import Toolbox

from . import executor as X, owner_buttons as OB, owner_text as OT

TTL_MIN = 30
_FOCUS, _SIDS, _CAP_SIDS = "owner_focus", "task_sids", 40


def _key(a):
    return (a.created_at, a.id or 0)


def pending_sorted(store) -> list:
    open_ = [a for a in store.list_approvals("approved") if a.kind == "owner_task" and not a.executed_hash]  # partial batch
    return sorted(store.list_approvals("pending") + open_, key=_key)


def _load(store, k, default):
    try:
        return json.loads(store.kv_get(k) or "")
    except Exception:
        return default


def remember_sid(store, sid: str, aid: int | None) -> None:
    if not sid or aid is None:
        return
    try:
        m = _load(store, _SIDS, {})
        m.pop(sid, None)
        m[sid] = aid
        store.kv_set(_SIDS, json.dumps(dict(list(m.items())[-_CAP_SIDS:])))
    except Exception:
        pass  # a missing map only means swipe falls back to focus/ids


def sid_target(store, sid: str) -> int | None:
    return _load(store, _SIDS, {}).get(sid) if sid else None


def set_focus(tools: Toolbox, aid: int) -> None:
    try:
        tools.store.kv_set(_FOCUS, json.dumps({"approval_id": aid, "shown_at": tools.clock.now().isoformat()}))
    except Exception:
        pass


def clear(store) -> None:
    try:
        store.kv_set(_FOCUS, "")
    except Exception:
        pass


def focus_id(store) -> int | None:
    return (_load(store, _FOCUS, None) or {}).get("approval_id")


def current(tools: Toolbox):
    """The focused approval if the focus is fresh and the approval is still pending, else None."""
    f = _load(tools.store, _FOCUS, None)
    try:
        age = tools.clock.now() - datetime.fromisoformat(f["shown_at"])
        if age.total_seconds() > TTL_MIN * 60:
            return None
        ap = tools.store.get_approval(f["approval_id"])
    except Exception:
        return None
    # an owner_task claimed but not finished (partial batch) is still answerable: "continue" resends only the rest
    open_ = ap is not None and (ap.decision == "pending" or (ap.kind == "owner_task" and ap.decision == "approved"
                                                             and not ap.executed_hash))
    return ap if open_ else None


def show(tools: Toolbox, ap, text: str | None = None) -> None:
    """Send the card (or a custom text), focus it, remember the sent sid for swipe-replies."""
    if text is None:
        rows = pending_sorted(tools.store)
        k = next((i for i, a in enumerate(rows, 1) if a.id == ap.id), 1)
        text = OT.task_card(tools.config, ap, tools.clock.now(), k, max(len(rows), 1))
        buttons = OB.task(ap.id)
    else:  # custom text = plan preview
        buttons = OB.yes_cancel(ap.id)
    try:
        res = X.notify_owner(tools, text, buttons)
    except Exception:
        return  # card not delivered: a "yes" must not act on it
    set_focus(tools, ap.id)  # status is "sent" or "queued"; both are delivered eventually
    if getattr(res, "status", "") == "sent":
        remember_sid(tools.store, getattr(res, "message_id", ""), ap.id)


def next_after(tools: Toolbox, aid: int):
    """Next pending task after aid in oldest-first order, wrapping; never aid itself."""
    rows = [a for a in pending_sorted(tools.store) if a.id != aid]
    cur = tools.store.get_approval(aid)
    if cur is not None:
        later = [a for a in rows if _key(a) > _key(cur)]
        rows = later or rows
    return rows[0] if rows else None
