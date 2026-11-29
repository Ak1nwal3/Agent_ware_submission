"""M3 onboarding: set up services/prices/hours by owner text, photo or voice note.

Public API (docs/plans/m3-setup-by-owner.md): handle_owner_message, handle_approval_reply,
handle_undo, pending_draft, OnboardingResult.
"""
from .draft import change_key, merge_changes, pending_draft, render_questions, render_summary
from .extract import build_changes
from .service import OnboardingResult, handle_approval_reply, handle_owner_message, handle_undo

__all__ = [
    "OnboardingResult", "handle_owner_message", "handle_approval_reply", "handle_undo",
    "pending_draft", "build_changes", "merge_changes", "change_key", "render_summary",
    "render_questions",
]
