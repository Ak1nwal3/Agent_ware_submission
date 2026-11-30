"""M1-only owner channel: prints alerts. M2 replaces it with Twilio."""
from __future__ import annotations

import sys

from ..contracts.tools import SendResult


class ConsoleOwnerChannel:
    def __init__(self, cfg):
        self._cfg = cfg
        self._n = 0

    def send_to_owner(self, text: str, buttons=None) -> SendResult:
        line = f"[OWNER ALERT] {text}"
        enc = getattr(sys.stdout, "encoding", None) or "utf-8"
        print(line.encode(enc, errors="replace").decode(enc), flush=True)  # emoji must not crash cp1252 consoles
        self._n += 1
        return SendResult(status="sent", message_id=f"CONSOLE{self._n}")

    def verify_signature(self, url, form, signature) -> bool:
        return False

    def is_owner(self, from_number: str) -> bool:
        owner = self._cfg.trust.owner_whatsapp
        return owner is not None and from_number == owner

    def parse_inbound(self, form):
        raise NotImplementedError

    def deliver_queue(self) -> int:
        raise NotImplementedError
