"""Signed owner proof (exec-p4 section 3). A short-lived in-process HMAC proof stamped by the verified edge (app.py only).

The key is per process and never stored or logged, so a proof never survives a restart. `accept` is the entry gate
(consumes the nonce once per command); `check` is the stateless executor gate (MAC, expiry, owner subject, accepted).
Wall clock on purpose: demo mode compresses tools.clock, not security time (tests patch `_now`).
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from backoffice.contracts.tools import OwnerProof

PROOF_TTL = timedelta(minutes=10)  # how long an ACCEPTED proof authorises a run, measured from accept
MAX_ISSUE_AGE = timedelta(minutes=30)  # backstop: a proof older than this at accept is refused
_SKEW = timedelta(seconds=30)
WEB_SUBJECT = "web:owner"
_MAX_NONCES = 10_000
_KEY = secrets.token_bytes(32)  # per process, never stored, logged or returned
_accepted: dict[str, tuple[float, float]] = {}  # nonce -> (run expiry, keep-until) epoch seconds; kept until accept would refuse its age, so no replay
_LOCK = threading.Lock()
_var: ContextVar[OwnerProof | None] = ContextVar("owner_proof", default=None)
_entered: ContextVar[str] = ContextVar("owner_proof_entered", default="")  # nonce of the proof accepted for this run


class ProofError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _mac(channel: str, subject: str, issued_at: datetime, nonce: str) -> str:
    return hmac.new(_KEY, f"{channel}|{subject}|{issued_at.isoformat()}|{nonce}".encode(), hashlib.sha256).hexdigest()


def mint_proof(channel: str, subject: str) -> OwnerProof:
    """Call ONLY after an edge check passed (secret, signature, signed-in session). Used only by app.py."""
    at, nonce = _now(), secrets.token_hex(16)
    return OwnerProof(channel=channel, subject=subject, issued_at=at, nonce=nonce, mac=_mac(channel, subject, at, nonce))


def _verify(tools: Any, proof: Any, ignore_age: bool = False) -> str | None:
    """None when MAC, expiry and subject are valid, else the refusal code. Never raises."""
    try:
        if proof is None:
            return "owner_proof_missing"
        if not hmac.compare_digest(str(proof.mac), _mac(proof.channel, proof.subject, proof.issued_at, proof.nonce)):
            return "owner_proof_bad_mac"
        age = _now() - proof.issued_at
        if (age > MAX_ISSUE_AGE and not ignore_age) or age < -_SKEW:
            return "owner_proof_expired"
        s = proof.subject
        if proof.channel == "web":
            ok = s == WEB_SUBJECT
        else:
            ok = s.startswith("telegram:" if proof.channel == "telegram" else "whatsapp:") and bool(tools.owner.is_owner(s))
        return None if ok else "owner_proof_subject"
    except Exception:
        return "owner_proof_bad_mac"


def _expiry(proof: OwnerProof) -> tuple[float, float]:
    return (_now() + PROOF_TTL).timestamp(), (proof.issued_at + MAX_ISSUE_AGE + _SKEW).timestamp()


def accept(tools: Any, proof: OwnerProof | None) -> OwnerProof:
    """Entry gate: verify and register the nonce (first use only). Raises ProofError(code)."""
    code = _verify(tools, proof)
    if code:
        raise ProofError(code)
    now = _now().timestamp()
    with _LOCK:
        for n in [n for n, (_, keep) in _accepted.items() if keep < now]:
            del _accepted[n]
        if proof.nonce in _accepted:
            raise ProofError("owner_proof_replayed")
        _accepted[proof.nonce] = _expiry(proof)
        while len(_accepted) > _MAX_NONCES:  # oldest dropped (dicts keep insertion order)
            del _accepted[next(iter(_accepted))]
    return proof


def check_running(tools: Any, proof: OwnerProof | None) -> str | None:
    """Follow-on records (label, Sheets row) of a run whose proof was accepted at its start: MAC and subject must still
    hold, but the TTL is not measured again. Customer-facing sends use `check` and stop at expiry."""
    code = _verify(tools, proof, ignore_age=True)
    if code:
        return code
    return None if proof.nonce == _entered.get() else "owner_proof_not_accepted"


def check(tools: Any, proof: OwnerProof | None) -> str | None:
    """Executor gate: stateless re-verify plus 'was accepted at an entry'. None = valid, else the refusal code."""
    code = _verify(tools, proof, ignore_age=True)  # the TTL runs from accept (the stored expiry), not from minting
    if code:
        return code
    with _LOCK:
        exp = (_accepted.get(proof.nonce) or (None,))[0]
    if exp is not None and exp >= _now().timestamp():
        return None
    # an entry past its expiry, or one already pruned for a proof older than the TTL, was accepted once: it expired
    return "owner_proof_expired" if exp is not None or _now() - proof.issued_at > PROOF_TTL else "owner_proof_not_accepted"


@contextmanager
def scope(proof: OwnerProof | None) -> Iterator[None]:
    tok, tok2 = _var.set(proof), _entered.set(proof.nonce if proof else "")
    try:
        yield
    finally:
        _entered.reset(tok2)
        _var.reset(tok)


def current() -> OwnerProof | None:
    return _var.get()
