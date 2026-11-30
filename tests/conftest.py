import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "src", ROOT, ROOT / "tests"):  # traces/ is imported from the repo root
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_dotenv_owner(monkeypatch):
    """google_auth runs load_dotenv() at import (collection time); keep the real owner number out of every test."""
    monkeypatch.delenv("OWNER_WHATSAPP", raising=False)
