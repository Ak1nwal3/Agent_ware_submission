"""Owner-facing channels. M1 uses the local placeholder; M2 adds Twilio WhatsApp."""
from .local import LocalOwnerChannel

__all__ = ["LocalOwnerChannel"]
