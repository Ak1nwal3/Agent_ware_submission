"""Approve a config draft and undo the last version. Never raises; a failed apply changes nothing."""
from __future__ import annotations

from typing import NamedTuple

from backoffice.contracts.actions import Action, ConfigChangeArgs
from backoffice.contracts.config import SETUP_FIELDS, BusinessConfig, apply_draft  # noqa: F401  (seam used by the executor)
from backoffice.contracts.db import Approval
from backoffice.contracts.pipeline import Toolbox

from backoffice.core.executor import execute

from .draft import describe, draft_from, draft_number  # noqa: F401  (draft_from: executor seam)


__all__ = ["SETUP_FIELDS", "ApplyOutcome", "current_config", "approve", "undo"]  # SETUP_FIELDS lives in contracts.config


class ApplyOutcome(NamedTuple):
    ok: bool
    reply: str
    config: BusinessConfig | None = None
    reason: str = ""
    version_id: int = 0


def current_config(tools: Toolbox) -> BusinessConfig:
    """Setup fields come from the Store; every protected field always comes from the live tools.config."""
    try:
        stored = tools.store.get_config()
    except Exception:
        stored = None
    if stored is None:
        return tools.config
    return tools.config.model_copy(update={f: getattr(stored, f) for f in SETUP_FIELDS})


def _changed(draft, cfg: BusinessConfig, limit: int = 3) -> str:
    parts = [describe(c, cfg) for c in draft.changes]
    shown = parts[:limit]
    if len(parts) > limit:
        shown.append(f"and {len(parts) - limit} more")
    return "; ".join(shown)


def _mark_leftover_drafts_edited(tools: Toolbox, keep_id: int | None, now) -> None:
    """NIT 9: a leftover forced-pending draft must never resurface as the newest pending row."""
    try:
        rows = tools.store.list_approvals("pending")
    except Exception:
        return
    for other in rows:
        if other.kind != "config_draft" or other.id == keep_id:
            continue
        try:
            tools.store.decide_approval(other.id, "edited", now)
        except Exception:
            pass


def _run(tools: Toolbox, args: ConfigChangeArgs):
    """cfg, approval and the undone version are re-read from the Store by the executor (exec-p2)."""
    iid = f"approval:{args.draft_id}" if args.op == "apply" else f"undo:{args.version_id}"
    return execute(Action(kind="config_change", origin="onboarding", provenance="owner:confirmed-draft",
                          input_id=iid, args=args), tools)


def _fail(o) -> str:
    return type(o.result.get("exc")).__name__ if o.result.get("exc") else (o.reasons[0] if o.reasons else "failed")


def approve(approval: Approval, tools: Toolbox) -> ApplyOutcome:
    """Apply an owner-approved draft: save_config -> ConfigVersion -> decide_approval, all or nothing (executor)."""
    number = draft_number(approval)
    cfg = current_config(tools)
    now = tools.clock.now()
    o = _run(tools, ConfigChangeArgs(op="apply", draft_id=approval.id))
    if o.status != "done":
        reason = _fail(o)
        return ApplyOutcome(False, f"I couldn't apply draft {number} ({reason}). Nothing was changed. "
                                   f"Reply {number} 2 to correct it.", None, reason)
    draft, new, version_id = o.result["draft"], o.result["config"], o.result["version_id"]
    _mark_leftover_drafts_edited(tools, approval.id, now)  # best-effort, never fails the apply
    reply = (f"Done (draft {number}). Live now: {_changed(draft, new)}. "
             f"Saved version {version_id} — reply \"undo\" to reverse.")
    return ApplyOutcome(True, reply, new, "", version_id)


def undo(tools: Toolbox) -> ApplyOutcome:
    """Restore list_config_versions()[-1].before as a whole validated config and record the restore."""
    cfg = current_config(tools)
    try:
        versions = tools.store.list_config_versions()
    except Exception as e:
        return ApplyOutcome(False, f"I couldn't undo that ({type(e).__name__}). Nothing was changed.",
                            None, type(e).__name__)
    if not versions:
        return ApplyOutcome(True, "There is nothing to undo.", cfg, "no_versions")
    last = versions[-1]
    o = _run(tools, ConfigChangeArgs(op="undo", version_id=last.id))
    if o.status != "done":
        return ApplyOutcome(False, f"I couldn't undo that ({_fail(o)}). Nothing was changed.", None, _fail(o))
    return ApplyOutcome(True, f"Undone: version {last.id} rolled back. Saved as version {o.result['version_id']}.",
                        o.result["config"], "", o.result["version_id"])
