"""Local ``OwnerChannel`` placeholder for M1.

No Twilio here: messages are recorded and, when the owner's 24h window is closed, queued in
the Store exactly as the real channel must (never silently drop). M2 replaces this class.
"""
from __future__ import annotations

from datetime import timedelta

from ..contracts.config import BusinessConfig
from ..contracts.db import OwnerQueuedMessage, Store
from ..contracts.tools import Clock, MediaItem, OwnerInbound, SendResult


class LocalOwnerChannel:
    def __init__(self, store: Store, config: BusinessConfig, clock: Clock) -> None:
        self._store = store
        self._config = config
        self._clock = clock
        self.sent: list[str] = []

    def send_to_owner(self, text: str) -> SendResult:
        now = self._clock.now()
        last = self._store.last_owner_message_at()
        if last is None or now - last > timedelta(hours=24):
            self._store.queue_owner_message(
                OwnerQueuedMessage(body=text, created_at=now))  # outside the 24h window
            return SendResult(status="queued")
        self.sent.append(text)
        return SendResult(status="sent")

    def verify_signature(self, url: str, form: dict[str, str], signature: str) -> bool:
        return True  # local only; Twilio verification lands in M2

    def is_owner(self, from_number: str) -> bool:
        return from_number == self._config.trust.owner_whatsapp

    def parse_inbound(self, form: dict[str, str]) -> OwnerInbound:
        return OwnerInbound(
            from_number=form.get("From", ""),
            body=form.get("Body", ""),
            media=[MediaItem(content_type=form[k], data=b"")
                   for k in sorted(form) if k.startswith("MediaContentType")],
            received_at=self._clock.now(),
        )

    def deliver_queue(self) -> int:
        pending = self._store.pending_owner_messages()
        now = self._clock.now()
        for message in pending:
            self._store.mark_owner_message_delivered(message.id, now)
        return len(pending)
