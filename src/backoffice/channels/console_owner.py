"""M1-only owner channel: prints alerts. M2 replaces it with Twilio."""
from __future__ import annotations

from ..contracts.tools import SendResult


class ConsoleOwnerChannel:
    def __init__(self, cfg):
        self._cfg = cfg

    def send_to_owner(self, text: str) -> SendResult:
        print(f"[OWNER ALERT] {text}", flush=True)
        return SendResult(status="sent")

    def verify_signature(self, url, form, signature) -> bool:
        return False

    def is_owner(self, from_number: str) -> bool:
        return from_number == self._cfg.trust.owner_whatsapp

    def parse_inbound(self, form):
        raise NotImplementedError

    def deliver_queue(self) -> int:
        raise NotImplementedError
