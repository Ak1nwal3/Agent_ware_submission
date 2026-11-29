"""Approve a config draft and undo the last version. Never raises; a failed apply changes nothing."""
from __future__ import annotations

from typing import NamedTuple

from backoffice.contracts.config import BusinessConfig, ConfigVersion, apply_draft
from backoffice.contracts.db import Approval
from backoffice.contracts.pipeline import Toolbox

from .draft import describe, draft_from, draft_number


# The only BusinessConfig fields a draft or an undo may touch; everything else comes from yaml/env.
SETUP_FIELDS = ("services", "hours", "buffer_minutes", "appointment_minutes", "follow_ups")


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


def approve(approval: Approval, tools: Toolbox) -> ApplyOutcome:
    """Apply an owner-approved draft: save_config -> ConfigVersion -> decide_approval, all or nothing."""
    number = draft_number(approval)
    cfg = current_config(tools)
    now = tools.clock.now()
    try:
        draft = draft_from(approval)
        draft.status = "approved"
        new = apply_draft(cfg, draft)
        tools.store.save_config(new)
        version_id = tools.store.add_config_version(ConfigVersion(
            created_at=now, before=cfg.model_dump(mode="json"), after=new.model_dump(mode="json"),
            approval_id=approval.id, source=f"draft:{approval.id}"))
        tools.store.decide_approval(approval.id, "approved", now)
    except Exception as e:  # never a partial apply: restore the old config if anything after the save failed
        try:
            tools.store.save_config(cfg)
        except Exception:
            pass
        reason = type(e).__name__
        return ApplyOutcome(False, f"I couldn't apply draft {number} ({reason}). Nothing was changed. "
                                   f"Reply {number} 2 to correct it.", None, reason)
    _mark_leftover_drafts_edited(tools, approval.id, now)  # best-effort, never fails the apply
    reply = (f"Done (draft {number}). Live now: {_changed(draft, new)}. "
             f"Saved version {version_id} — reply \"undo\" to reverse.")
    return ApplyOutcome(True, reply, new, "", version_id)


def undo(tools: Toolbox) -> ApplyOutcome:
    """Restore list_config_versions()[-1].before as a whole validated config and record the restore."""
    cfg = current_config(tools)
    now = tools.clock.now()
    try:
        versions = tools.store.list_config_versions()
    except Exception as e:
        return ApplyOutcome(False, f"I couldn't undo that ({type(e).__name__}). Nothing was changed.",
                            None, type(e).__name__)
    if not versions:
        return ApplyOutcome(True, "There is nothing to undo.", cfg, "no_versions")
    last = versions[-1]
    try:
        data = cfg.model_dump(mode="json")  # protected fields stay as they are now (rule 14)
        data.update({f: last.before[f] for f in SETUP_FIELDS if f in last.before})
        restored = BusinessConfig.model_validate(data)
        tools.store.save_config(restored)
        version_id = tools.store.add_config_version(ConfigVersion(
            created_at=now, before=cfg.model_dump(mode="json"), after=restored.model_dump(mode="json"),
            source=f"undo:{last.id if last.id is not None else 0}"))
    except Exception as e:
        try:
            tools.store.save_config(cfg)
        except Exception:
            pass
        return ApplyOutcome(False, f"I couldn't undo that ({type(e).__name__}). Nothing was changed.",
                            None, type(e).__name__)
    return ApplyOutcome(True, f"Undone: version {last.id} rolled back. Saved as version {version_id}.",
                        restored, "", version_id)
