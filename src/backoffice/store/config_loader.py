from __future__ import annotations

import json
import logging
import os

import yaml
from pydantic import ValidationError

from ..contracts.config import SETUP_FIELDS, BusinessConfig

log = logging.getLogger(__name__)


def load_config(path: str | None = None) -> BusinessConfig:
    path = path or os.environ.get("BUSINESS_CONFIG", "config/business.example.yaml")
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if os.environ.get("OWNER_WHATSAPP"):
        data.setdefault("trust", {})["owner_whatsapp"] = os.environ["OWNER_WHATSAPP"]
    if os.environ.get("OWNER_TELEGRAM_ID", "").strip().lstrip("-").isdigit():  # placeholders ignored
        data.setdefault("trust", {})["owner_telegram_id"] = int(os.environ["OWNER_TELEGRAM_ID"])
    try:
        return BusinessConfig.model_validate(data)
    except ValidationError as e:
        raise SystemExit(f"Invalid business config {path}:\n{e}") from e


def _env_owner_id_set() -> bool:
    return os.environ.get("OWNER_TELEGRAM_ID", "").strip().lstrip("-").isdigit()


def _with_stored_owner(store, cfg: BusinessConfig) -> BusinessConfig:
    """Env OWNER_TELEGRAM_ID wins. Otherwise the owner bound from the web page (kv tg_owner) is used."""
    if _env_owner_id_set():
        return cfg
    try:
        rec = json.loads(store.kv_get("tg_owner") or "")
        tid = rec.get("telegram_id") if isinstance(rec, dict) else None
    except Exception:
        return cfg  # bad JSON is ignored
    if not isinstance(tid, int) or isinstance(tid, bool):
        return cfg
    return cfg.model_copy(update={"trust": cfg.trust.model_copy(update={"owner_telegram_id": tid})})


def load_or_seed_config(store, path: str | None = None) -> BusinessConfig:
    """yaml + env own everything except the setup fields, which come from the stored copy (rule 14)."""
    base = load_config(path)
    stored = store.get_config()
    if stored is None:
        store.save_config(base)
        return _with_stored_owner(store, base)
    merged = base.model_dump()
    merged.update({k: getattr(stored, k) for k in SETUP_FIELDS})
    try:
        return _with_stored_owner(store, BusinessConfig.model_validate(merged))
    except ValidationError:
        log.exception("stored config invalid, falling back to yaml")
        return _with_stored_owner(store, base)
