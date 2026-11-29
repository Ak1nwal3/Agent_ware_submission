import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
<<<<<<< HEAD
for p in (ROOT / "src", ROOT, ROOT / "tests"):  # traces/ is imported from the repo root
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
=======
for path in (ROOT / "src", ROOT / "tests"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
>>>>>>> ca2eb7e (messages)
