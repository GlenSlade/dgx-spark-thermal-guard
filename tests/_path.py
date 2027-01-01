"""Put the repo root on sys.path so the tests can import its modules, and give
the tests their own empty data folder.

Every test file imports this first, before manage_gpu. Pointing MANAGEGPU_DATA
at a temporary folder means no test can touch the live state.json,
cpu-state.json, guard-config.json or settings.json, even one that forgets to
patch a file path. (One did: the field-diagnostic prep test "removed" the CPU
cap in the real cpu-state.json while the guard had it capped, leaving the
record saying uncapped and the cores still capped.)
"""
import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_DATA = tempfile.mkdtemp(prefix="managegpu-test-data-")
os.environ["MANAGEGPU_DATA"] = _DATA
atexit.register(shutil.rmtree, _DATA, ignore_errors=True)
