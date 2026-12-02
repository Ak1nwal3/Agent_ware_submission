"""At-most-once delivery of queued owner messages, shared by the owner channels (exec-p2)."""
from __future__ import annotations

import logging
import uuid

from ..contracts.db import OutboxEntry

log = logging.getLogger("backoffice.queue")
_RUNNER = f"ownerq-{uuid.uuid4().hex[:8]}"  # process-wide


def deliver_queued(store, clock, send) -> int:
    """`send(body) -> bool`. A running row (sent, crash before mark) is never resent: it stays unconfirmed."""
    n = 0
    try:
        pending = store.pending_owner_messages()
    except Exception as e:
        log.warning("queue read failed: %s", type(e).__name__)
        return 0
    for m in pending:
        key = f"ownerq:{m.id}"
        try:
            row = store.outbox_get(key)
            if row is not None and row.status == "running":
                continue  # unconfirmed (other runner) or in flight here: never resent
            if row is not None and row.status == "done":
                store.mark_owner_message_delivered(m.id, clock.now())  # sent earlier, only the mark was lost
                continue
            now = clock.now()
            row, claimed = store.outbox_claim(OutboxEntry(key=key, kind="owner_queue", origin="owner",
                                                          input_id=str(m.id), created_at=now, updated_at=now), _RUNNER)
            if not claimed:
                continue
            try:
                ok = send(m.body)
            except Exception as e:  # a raising send most likely did not go out: fail the row so it retries
                log.warning("queue send error: %s", type(e).__name__)
                ok = False
            row.status = "done" if ok else "failed"
            row.updated_at = clock.now()
            store.outbox_save(row)
            if not ok:
                break  # keep order: stop at first failure
            store.mark_owner_message_delivered(m.id, clock.now())
            n += 1
        except Exception as e:
            log.warning("queue delivery error: %s", type(e).__name__)
            break
    return n
