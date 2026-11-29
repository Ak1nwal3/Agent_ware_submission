from __future__ import annotations

import os

import yaml
from pydantic import ValidationError

from ..contracts.config import BusinessConfig


def load_config(path: str | None = None) -> BusinessConfig:
    path = path or os.environ.get("BUSINESS_CONFIG", "config/business.example.yaml")
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if os.environ.get("OWNER_WHATSAPP"):
        data.setdefault("trust", {})["owner_whatsapp"] = os.environ["OWNER_WHATSAPP"]
    try:
        return BusinessConfig.model_validate(data)
    except ValidationError as e:
        raise SystemExit(f"Invalid business config {path}:\n{e}") from e


def load_or_seed_config(store, path: str | None = None) -> BusinessConfig:
    """Store is the source of truth after the first start; the yaml is only the seed."""
    cfg = store.get_config()
    if cfg is not None:
        return cfg
    cfg = load_config(path)
    store.save_config(cfg)
    return cfg
