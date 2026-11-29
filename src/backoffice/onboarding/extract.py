"""ConfigExtraction -> FieldChange list. One change per service, one per weekday, one per scalar.

Every owner-facing question here is derived in code from a structured gap or an out-of-range value.
`ServiceDraft.question`, `HoursDraft.question` and `ConfigExtraction.questions` are LLM-written text
and are deliberately ignored (rule 3/14: no model text reaches the owner).
"""
from __future__ import annotations

import re
import unicodedata

from backoffice.contracts.config import (
    CONFIDENCE_THRESHOLD, BusinessConfig, ConfigExtraction, FieldChange, HoursDraft, ServiceDraft,
)
from backoffice.core.safety import redact_secrets

_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
BUFFER_MINUTES = (0, 120)
APPOINTMENT_MINUTES = (5, 480)
SERVICE_MINUTES = 5, 480
_SCALAR_CONFIDENCE = 0.9


def clean_name(raw: str) -> str:
    """One safe, single-line service name: redacted, no control/zero-width chars, <=60 chars.

    The name is model text inside a code template, so it must never be able to forge a line in the
    owner's chat, carry a secret into the Approval row, or reach the live config (B1).
    """
    text = redact_secrets(str(raw or ""))
    first = text.splitlines()[0] if text.splitlines() else ""
    first = "".join(c for c in first if c.isprintable() and unicodedata.category(c) != "Cf")
    return " ".join(first.split())[:60].strip()


def _service_change(sd: ServiceDraft, cfg: BusinessConfig, source: str) -> FieldChange | None:
    spoken = clean_name(sd.name)
    if not spoken:
        return None  # a nameless (or line-forging) service cannot be expressed
    existing = cfg.find_service(spoken)
    name = clean_name(existing.name) if existing else spoken
    if not name:
        return None
    low, high = SERVICE_MINUTES
    value: dict = {"name": name}
    price_asked = duration_asked = False
    if sd.price is not None:
        if sd.price <= 0:
            price_asked = True
        else:
            value["price"] = float(sd.price)
    if sd.duration_min is not None:
        if low <= sd.duration_min <= high:
            value["duration_min"] = int(sd.duration_min)
        else:  # out of range is treated as missing; a merge keeps any existing duration
            duration_asked = True
    if existing is None:  # a NEW service needs name + price + duration
        price_asked = price_asked or "price" not in value
        duration_asked = duration_asked or "duration_min" not in value
    elif len(value) == 1 and not (price_asked or duration_asked):
        return None  # existing service mentioned with no new value: nothing to change
    asked = []
    if price_asked:
        asked.append(f"What is the price for '{name}'?")
    if duration_asked:
        asked.append(f"How long does '{name}' take ({low}-{high} minutes)?")
    return FieldChange(path="services", value=[value], confidence=sd.confidence, source=source,
                       question=" ".join(asked) if asked else None)


def _hours_change(hd: HoursDraft, cfg: BusinessConfig, source: str) -> FieldChange:
    day, question = hd.day, None
    if hd.closed:
        value: dict = {day: []}
    elif hd.open and hd.close and _TIME.match(hd.open) and _TIME.match(hd.close) and hd.open < hd.close:
        value = {day: [{"open": hd.open, "close": hd.close}]}
    else:
        value = {day: []}  # unresolved below, so it is never applied
        question = f"What are the opening hours for {day.upper()}? For example 09:00-18:00, or say closed."
    return FieldChange(path="hours", value=value, confidence=hd.confidence, source=source,
                       question=question)


def _scalar_change(path: str, value: int | None, low: int, high: int, label: str,
                   source: str) -> FieldChange | None:
    if value is None:
        return None
    if low <= value <= high:
        return FieldChange(path=path, value=int(value), confidence=_SCALAR_CONFIDENCE, source=source)
    return FieldChange(path=path, value=None, confidence=0.0, source=source,
                       question=f"What should the {label} be ({low}-{high} minutes)?")


def build_changes(ext: ConfigExtraction, cfg: BusinessConfig, source: str) -> list[FieldChange]:
    changes: list[FieldChange] = []
    for sd in ext.services:
        ch = _service_change(sd, cfg, source)
        if ch is not None:
            changes.append(ch)
    for hd in ext.hours:
        changes.append(_hours_change(hd, cfg, source))
    for path, value, (low, high), label in (
            ("buffer_minutes", ext.buffer_minutes, BUFFER_MINUTES, "buffer between appointments"),
            ("appointment_minutes", ext.appointment_minutes, APPOINTMENT_MINUTES,
             "default appointment length")):
        ch = _scalar_change(path, value, low, high, label, source)
        if ch is not None:
            changes.append(ch)
    return changes


def is_resolved(change: FieldChange, cfg: BusinessConfig) -> bool:
    """True when the change carries a usable value (used after a merge to clear stale questions)."""
    if change.path == "services":
        values = change.value if isinstance(change.value, list) else []
        if len(values) != 1 or not isinstance(values[0], dict):
            return False
        item = values[0]
        if not str(item.get("name") or "").strip():
            return False
        if cfg.find_service(str(item["name"])) is not None:
            return "price" in item or "duration_min" in item
        return "price" in item and "duration_min" in item
    if change.path == "hours":
        if not isinstance(change.value, dict) or len(change.value) != 1:
            return False
        day, ranges = next(iter(change.value.items()))
        if not isinstance(ranges, list):
            return False
        return not ranges or all(isinstance(r, dict) and _TIME.match(str(r.get("open", "")))
                                 and _TIME.match(str(r.get("close", ""))) for r in ranges)
    if change.path == "buffer_minutes":
        return isinstance(change.value, int) and BUFFER_MINUTES[0] <= change.value <= BUFFER_MINUTES[1]
    if change.path == "appointment_minutes":
        return isinstance(change.value, int) and APPOINTMENT_MINUTES[0] <= change.value <= APPOINTMENT_MINUTES[1]
    return change.value is not None


def confident(change: FieldChange, cfg: BusinessConfig) -> bool:
    return change.confidence >= CONFIDENCE_THRESHOLD and is_resolved(change, cfg)
