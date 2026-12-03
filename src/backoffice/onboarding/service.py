"""Onboarding entry points: owner text/photo/voice -> draft -> 1/2/3 -> live config, plus undo.

Effects go only through tools.owner.send_to_owner, tools.store.*, tools.llm.* and tools.clock.now().
Gmail/Calendar/Sheets are never touched, the pause flag is deliberately not consulted (the owner
channel is the kill switch), and every public function returns instead of raising.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from backoffice.contracts.config import BusinessConfig, ConfigDraft, ConfigExtraction, unresolved
from backoffice.contracts.db import Approval
from backoffice.contracts.pipeline import InboundItem, Toolbox
from backoffice.contracts.tools import MediaItem, OwnerInbound
from backoffice.core import owner_text as OT
from backoffice.core.audit import audit
from backoffice.core.executor import notify_owner
from backoffice.core.owner_buttons import yes_cancel
from backoffice.core.safety import inspect_untrusted, redact_secrets

from . import prompts
from .apply import approve, current_config, undo as undo_last
from .draft import (build_approval, change_flags, draft_from, draft_number, merge_changes,
                    pending_draft, render_questions, render_summary)
from .extract import build_changes, clean_name

MAX_MEDIA_BYTES = 10 * 1024 * 1024
MAX_IMAGES = 3
MAX_ROUNDS = 3
AUDIO_TYPES = {"audio/ogg", "audio/mpeg", "audio/mp4", "audio/amr"}
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}
_PLAN_FLAGS = {"injection_attempt", "hidden_text", "zero_width_chars", "unsupported_media",
               "low_confidence", "unresolved_fields", "broken_data"}

UNREADABLE = ("I couldn't read that as a config change. Please resend it or type it, "
              "for example: \"Braids 16,000, 2 hours\".")
UNSUPPORTED_MEDIA = ("I can't read that attachment. Please send one voice note, up to 3 photos "
                     "(JPEG, PNG or WebP), or type the change. Each file must be under 10 MB.")
DISCARDED = ("Draft {n} still had open questions after {rounds} rounds, so I discarded it. Nothing has "
             "been changed. Please resend the full list (one service per line with price and duration).")


class OnboardingResult(BaseModel):
    handled: bool = True
    reply: str = ""                          # text sent/queued to the owner; "" = nothing
    applied: bool = False
    draft_id: int | None = None
    config: BusinessConfig | None = None     # new live config when applied/undone


# ---- small helpers ---------------------------------------------------------------------------
def _item(inbound: OwnerInbound) -> InboundItem:
    src = "telegram" if (inbound.from_number or "").startswith("telegram:") else "whatsapp"
    return InboundItem(id=inbound.message_id, source=src, sender=inbound.from_number,
                       body_text=inbound.body or "", received_at=inbound.received_at)


def _owner_ok(tools: Toolbox, inbound: OwnerInbound) -> bool:
    try:
        return bool(tools.owner.is_owner(inbound.from_number))
    except Exception:  # fail closed
        return False


def _send(tools: Toolbox, text: str, buttons=None) -> str:
    if not text:
        return ""
    notify_owner(tools, text, buttons, origin="onboarding", swallow=True)  # the channel queues on its own
    return text


def _clean_flags(flags) -> list[str]:
    return [f for f in dict.fromkeys(flags) if f in _PLAN_FLAGS]


def _read_text(raw: str) -> tuple[str, list[str]]:
    text, flags = inspect_untrusted(raw or "")
    return redact_secrets(text), _clean_flags(flags)


def _classify_media(media: list[MediaItem]) -> tuple[str, str]:
    """(kind, problem). One audio XOR up to 3 images, <=10 MB each, allow-listed types only."""
    if not media:
        return "text", ""
    types = [((m.content_type or "").split(";")[0].strip().lower()) for m in media]
    if any(t in AUDIO_TYPES for t in types):
        if len(media) != 1 or types[0] not in AUDIO_TYPES:
            return "", "one voice note at a time"
        kind = "audio"
    elif types and all(t in IMAGE_TYPES for t in types):
        if len(media) > MAX_IMAGES:
            return "", "too many photos"
        kind = "images"
    else:
        return "", "unsupported media type"
    if any((not m.data) or len(m.data) > MAX_MEDIA_BYTES for m in media):
        return "", "media empty or over 10 MB"
    return kind, ""


def _open_draft_text(tools: Toolbox, cfg: BusinessConfig) -> str:
    """Code-built text of the open draft (its changes and questions) so a bare answer has a target."""
    pending = pending_draft(tools.store)
    if pending is None:
        return ""
    try:
        draft, n = draft_from(pending), draft_number(pending)
        text = render_summary(draft, cfg, n)
        return text + ("\n" + render_questions(draft, cfg, n) if unresolved(draft) else "")
    except Exception:
        return ""


def _extract(tools: Toolbox, cfg: BusinessConfig, source: str, text: str,
             images: list[MediaItem] | None) -> ConfigExtraction:
    user = prompts.extraction_user(cfg, source, text, tools.clock.now(), _open_draft_text(tools, cfg))
    try:
        ext = tools.llm.complete(prompts.ONBOARD_SYSTEM, user, ConfigExtraction, images=images)
    except Exception:
        ext = ConfigExtraction.unclear()
    return ext if isinstance(ext, ConfigExtraction) else ConfigExtraction.unclear()


def _ask_or_present(tools: Toolbox, item: InboundItem, draft: ConfigDraft, cfg: BusinessConfig,
                    number: int, flags: list[str]) -> OnboardingResult:
    pending = unresolved(draft)
    all_flags = _clean_flags([*flags, *change_flags(draft)])
    if pending:
        text = render_questions(draft, cfg, number)
        audit(tools, item, "config_questions_asked", "", f"draft {number}: {len(pending)} question(s)",
              "nothing applied before the owner approves", all_flags)
    else:
        text = render_summary(draft, cfg, number)
        audit(tools, item, "config_approval_sent", "", f"draft {number}: {len(draft.changes)} change(s)",
              "summary sent, apply waits for the owner", all_flags)
    btns = None if pending or not draft.id else yes_cancel(draft.id)  # buttons only on the approvable summary
    return OnboardingResult(handled=True, reply=_send(tools, text, btns), draft_id=draft.id)


# ---- public API ------------------------------------------------------------------------------
def handle_owner_message(inbound: OwnerInbound, tools: Toolbox) -> OnboardingResult:
    item = _item(inbound)
    try:
        return _owner_message(inbound, tools, item)
    except Exception as e:
        audit(tools, item, "config_ignored", "", "onboarding error", type(e).__name__, ["broken_data"])
        return OnboardingResult(handled=True,
                                reply=_send(tools, "Something went wrong while reading that. "
                                                   "Nothing has been changed."))


def _owner_message(inbound: OwnerInbound, tools: Toolbox, item: InboundItem) -> OnboardingResult:
    if not _owner_ok(tools, inbound):
        audit(tools, item, "non_owner_config_rejected", "", "sender is not the owner",
              "only the owner's chat may change config")
        return OnboardingResult(handled=True)

    media = list(inbound.media or [])
    kind, problem = _classify_media(media)
    body = inbound.body or ""
    preview = redact_secrets(body.strip())[:300]
    audit(tools, item, "config_input_received", "",
          f"{kind or 'media'}: {len(media)} item(s), {len(body)} chars" + (f"; {preview}" if preview else ""),
          "owner config message", ["unsupported_media"] if problem else [])
    if problem:
        return OnboardingResult(handled=True, reply=_send(tools, UNSUPPORTED_MEDIA))

    cfg = current_config(tools)
    source = {"audio": "voice", "images": "photo"}.get(kind, "text")
    flags: list[str] = []
    images: list[MediaItem] | None = None

    if kind == "audio":
        try:
            transcript = tools.llm.transcribe(media[0])
        except Exception:
            transcript = ""
        text, tflags = _read_text(transcript)
        flags += tflags
        audit(tools, item, "config_transcribed", "llm.transcribe", f"{len(text)} chars: {text[:1000]}",
              "transcript inspected and redacted", flags)
    elif kind == "images":
        text, bflags = _read_text(inbound.body or "")
        flags += bflags
        images = media
        text = text or "Read the pricing and opening hours in the attached photo(s)."
    else:
        text, bflags = _read_text(inbound.body or "")
        flags += bflags
        if not text:
            audit(tools, item, "config_ignored", "", "empty message", "not a config message")
            return OnboardingResult(handled=False)

    ext = _extract(tools, cfg, source, text, images)
    names = ", ".join(n for n in (clean_name(s.name) for s in ext.services[:8]) if n)
    audit(tools, item, "config_extracted", "llm.complete",
          f"{len(ext.services)} service(s), {len(ext.hours)} day(s)" + (f"; {names}" if names else ""),
          "config extraction; owner content treated as data", flags)

    changes = build_changes(ext, cfg, source)
    if not changes:
        unreadable = kind != "text"
        if not unreadable:  # a genuine empty extraction: let M2's normal assistant answer
            audit(tools, item, "config_ignored", "", "no config changes",
                  "not a config message", flags)
            return OnboardingResult(handled=False)
        audit(tools, item, "config_ignored", "", "no config changes",
              "could not read the message", _clean_flags([*flags, "broken_data"]))
        return OnboardingResult(handled=True, reply=_send(tools, UNREADABLE))

    pending = pending_draft(tools.store)
    if pending is not None:
        number = draft_number(pending)  # the number the owner last saw
        rounds = int((pending.payload or {}).get("rounds") or 0) + 1
        merged = merge_changes(draft_from(pending).changes, changes, cfg)
        draft = ConfigDraft(changes=merged, status="pending")
        if unresolved(draft) and rounds >= MAX_ROUNDS:
            try:
                tools.store.decide_approval(pending.id, "rejected", tools.clock.now())
            except Exception:
                pass
            audit(tools, item, "config_questions_asked", "", f"draft {number} discarded",
                  f"{rounds} question rounds reached", _clean_flags([*flags, "unresolved_fields"]))
            return OnboardingResult(handled=True,
                                    reply=_send(tools, DISCARDED.format(n=number, rounds=MAX_ROUNDS)))
        approval = build_approval(draft, cfg, source, inbound.message_id, tools.clock.now(),
                                  rounds=rounds)
        draft.id = tools.store.add_approval(approval)
        number = draft.id
        # The Store cannot update a payload, so this edit supersedes the old row (decision "edited").
        superseded = True
        try:
            tools.store.decide_approval(pending.id, "edited", tools.clock.now())
        except Exception:
            superseded = False
        audit(tools, item, "config_draft_built", "", f"draft {number}: {len(draft.changes)} change(s)",
              (f"merged into draft {number}" if superseded else
               f"merged into draft {number}; draft {draft_number(pending)} not marked edited"),
              flags if superseded else _clean_flags([*flags, "broken_data"]))
    else:
        draft = ConfigDraft(changes=changes, status="pending")
        approval = build_approval(draft, cfg, source, inbound.message_id, tools.clock.now(), rounds=0)
        draft.id = tools.store.add_approval(approval)
        number = draft.id
        audit(tools, item, "config_draft_built", "", f"draft {number}: {len(draft.changes)} change(s)",
              "pending owner approval", flags)
    return _ask_or_present(tools, item, draft, cfg, number, flags)


def handle_approval_reply(approval_id: int, choice: Literal["1", "2", "3"],
                          inbound: OwnerInbound, tools: Toolbox) -> OnboardingResult:
    item = _item(inbound)
    try:
        return _approval_reply(approval_id, choice, inbound, tools, item)
    except Exception as e:
        audit(tools, item, "config_ignored", "", "approval error", type(e).__name__, ["broken_data"])
        return OnboardingResult(handled=True)


def _stranded(approval: Approval, choice, tools: Toolbox) -> bool:
    """Approved by the claim step but the config save never finished (crash): no ConfigVersion carries its id."""
    if approval.decision != "approved" or str(choice).strip() != "1":
        return False
    try:
        return not any(v.approval_id == approval.id for v in tools.store.list_config_versions())
    except Exception:
        return False


def _load_approval(tools: Toolbox, approval_id: int) -> Approval | None:
    try:
        approval = tools.store.get_approval(int(approval_id))
    except Exception:
        approval = None
    if approval is not None:
        return approval
    pending = pending_draft(tools.store)  # defensive: an id missing from the store may be the open draft
    return pending if pending is not None and draft_number(pending) == int(approval_id) else None


def _approval_reply(approval_id: int, choice: Literal["1", "2", "3"], inbound: OwnerInbound,
                    tools: Toolbox, item: InboundItem) -> OnboardingResult:
    if not _owner_ok(tools, inbound):
        audit(tools, item, "non_owner_config_rejected", "", "sender is not the owner",
              "only the owner's chat may decide a draft")
        return OnboardingResult(handled=True)

    audit(tools, item, "config_input_received", "", f"approval reply: {approval_id} {choice}",
          "owner decision on a config draft")

    try:
        number_key = int(approval_id)
    except (TypeError, ValueError):
        number_key = -1
    approval = _load_approval(tools, number_key) if number_key >= 0 else None
    if approval is not None and approval.kind != "config_draft":
        return OnboardingResult(handled=False)  # M2's action approval, not ours
    if approval is None:
        audit(tools, item, "config_ignored", "", f"draft {approval_id} not found", "unknown draft id")
        return OnboardingResult(handled=True,
                                reply=_send(tools, "I couldn't find that draft. Nothing was changed."))

    if approval.decision == "edited":  # superseded row: never execute a stale choice silently
        stale = draft_number(approval)
        successor = pending_draft(tools.store)
        if successor is None:
            audit(tools, item, "config_ignored", "", f"draft {stale} superseded",
                  "stale draft number quoted; no successor pending", ["broken_data"])
            return OnboardingResult(handled=True, reply=_send(
                tools, f"Draft {stale} is no longer active. Nothing was changed."))
        live = draft_number(successor)
        audit(tools, item, "config_ignored", "", f"draft {stale} superseded by draft {live}",
              "stale draft number quoted; no action taken")
        return OnboardingResult(handled=True, draft_id=successor.id, reply=_send(
            tools, f"Draft {stale} was replaced by draft {live} — reply {live} 1/2/3."))
    number = draft_number(approval)
    resumed = False
    if _stranded(approval, choice, tools):  # claimed but never applied (crash): "1" resumes it instead of "already approved"
        audit(tools, item, "config_resumed", "", f"draft {number} was approved but not applied", "owner chose 1 again")
        resumed = True
        approval = approval.model_copy(update={"decision": "pending"})  # the checks below see it as open; the executor resumes
    elif approval.decision != "pending":
        audit(tools, item, "config_ignored", "", f"draft {number} already {approval.decision}",
              "duplicate or stale reply")
        return OnboardingResult(handled=True, draft_id=approval.id,
                                reply=_send(tools, OT.already(number, approval.decision)))

    newest = pending_draft(tools.store)  # B2: only the newest pending row may execute a choice
    if newest is not None and newest.id != approval.id:
        live = draft_number(newest)
        audit(tools, item, "config_ignored", "", f"draft {number} superseded by draft {live}",
              "stale draft number quoted; no action taken")
        return OnboardingResult(handled=True, draft_id=newest.id, reply=_send(
            tools, f"Draft {number} was replaced by draft {live} — reply {live} 1/2/3."))

    choice = str(choice).strip()
    if choice not in ("1", "2", "3"):
        audit(tools, item, "config_ignored", "", f"choice {choice!r}", "invalid approval choice")
        return OnboardingResult(handled=True, reply=_send(
            tools, f"Reply {number} 1 to approve, {number} 2 to edit or {number} 3 to reject."))

    if choice == "3":
        try:
            won = tools.store.decide_approval_if_pending(approval.id, "rejected", tools.clock.now())
        except Exception as e:
            audit(tools, item, "config_ignored", "", "reject failed", type(e).__name__, ["broken_data"])
            return OnboardingResult(handled=True,
                                    reply=_send(tools, f"I couldn't reject draft {number}. Nothing was changed."))
        if not won:  # an apply (or another reply) got there first: say what really happened
            now_state = getattr(tools.store.get_approval(approval.id), "decision", "decided")
            audit(tools, item, "config_ignored", "", f"draft {number} already {now_state}", "reject lost the race")
            return OnboardingResult(handled=True, draft_id=approval.id, reply=_send(
                tools, f"Draft {number} was already {now_state}, so I did not reject it."
                       + (" Say \"undo\" to reverse it." if now_state in ("approved", "edited") else "")))
        audit(tools, item, "config_rejected", "store.decide_approval", f"draft {number} rejected",
              "owner chose 3", [])
        return OnboardingResult(handled=True,
                                reply=_send(tools, f"Draft {number} rejected. Nothing was changed."),
                                draft_id=approval.id)

    if choice == "2":
        audit(tools, item, "config_questions_asked", "", f"draft {number} stays pending",
              "owner chose edit", [])
        return OnboardingResult(handled=True, reply=_send(
            tools, f"What should I change in draft {number}? Send the corrected service, price, "
                   f"duration or hours — the draft stays open."), draft_id=approval.id)

    cfg = current_config(tools)
    try:
        draft = draft_from(approval)
    except Exception as e:
        audit(tools, item, "config_apply_failed", "", f"draft {number} unreadable", type(e).__name__,
              ["broken_data"])
        return OnboardingResult(handled=True, reply=_send(
            tools, f"I couldn't apply draft {number} ({type(e).__name__}). Nothing was changed. "
                   f"Reply {number} 2 to correct it."), draft_id=approval.id)

    pending = unresolved(draft)
    if pending:  # never offer approve while unresolved, so this is defence in depth
        text = render_questions(draft, cfg, number)
        audit(tools, item, "config_questions_asked", "", f"draft {number}: {len(pending)} question(s)",
              "approve requested while unresolved", _clean_flags(change_flags(draft)))
        return OnboardingResult(handled=True, reply=_send(tools, text), draft_id=approval.id)

    outcome = approve(approval, tools)
    if not outcome.ok and resumed and tools.store.reopen_approval(approval.id, "approved"):  # no step log to resume: run fresh
        outcome = approve(approval, tools)
    if not outcome.ok:
        audit(tools, item, "config_apply_failed", "config.apply_draft", f"draft {number} not applied",
              outcome.reason, ["broken_data"])
        return OnboardingResult(handled=True, reply=_send(tools, outcome.reply), draft_id=approval.id)
    audit(tools, item, "config_approved", "store.decide_approval", f"draft {number} approved",
          "owner chose 1", [])
    audit(tools, item, "config_applied", "store.save_config + add_config_version",
          f"draft {number} -> version {outcome.version_id}", outcome.reply[:300], [])
    return OnboardingResult(handled=True, reply=_send(tools, outcome.reply), applied=True,
                            draft_id=approval.id, config=outcome.config)


def handle_undo(inbound: OwnerInbound, tools: Toolbox) -> OnboardingResult:
    item = _item(inbound)
    try:
        if not _owner_ok(tools, inbound):
            audit(tools, item, "non_owner_config_rejected", "", "sender is not the owner",
                  "only the owner's chat may undo")
            return OnboardingResult(handled=True)
        if inbound.message_id:
            try:
                rows = tools.store.audit_rows(inbound.message_id)
            except Exception:
                rows = []
            if any(row.decision == "config_undone" for row in rows):
                audit(tools, item, "config_ignored", "", "duplicate undo",
                      "this message already undid a version")
                return OnboardingResult(handled=True)
        audit(tools, item, "config_input_received", "", "undo request", "owner config message", [])
        outcome = undo_last(tools)
        if not outcome.ok:
            audit(tools, item, "config_undo_failed", "store.list_config_versions",
                  outcome.reason or "undo failed", outcome.reply[:300], ["broken_data"])
        elif outcome.reason == "no_versions":
            audit(tools, item, "config_ignored", "store.list_config_versions", "no config versions",
                  "nothing to undo", [])
        else:
            audit(tools, item, "config_undone", "store.list_config_versions",
                  f"version {outcome.version_id} saved", outcome.reply[:300], [])
        applied = outcome.ok and outcome.reason != "no_versions"
        return OnboardingResult(handled=True, reply=_send(tools, outcome.reply),
                                applied=applied, config=outcome.config)
    except Exception as e:
        audit(tools, item, "config_undo_failed", "", "undo error", type(e).__name__, ["broken_data"])
        return OnboardingResult(handled=True,
                                reply=_send(tools, "I couldn't undo that. Nothing was changed."))
