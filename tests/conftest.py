import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "src", ROOT, ROOT / "tests"):  # traces/ is imported from the repo root
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_dotenv_owner(monkeypatch):
    """google_auth runs load_dotenv() at import (collection time); keep the real owner ids out of every test.

    Both keys matter: config_loader lets the env override the yaml, so a leaked OWNER_TELEGRAM_ID makes
    load_or_seed_config() disagree with the yaml (test_store) depending on test order.
    """
    monkeypatch.delenv("OWNER_WHATSAPP", raising=False)
    monkeypatch.delenv("OWNER_TELEGRAM_ID", raising=False)


@pytest.fixture(autouse=True)
def _restore_environ():
    # app.py / telegram.py call load_dotenv(), which leaks .env values (OWNER_WHATSAPP...) into later tests
    import os
    before = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(before)
