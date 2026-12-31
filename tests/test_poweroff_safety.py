"""The emergency power-off must never run unless confirmed by hand.

These tests deliberately never send the real confirmation: the command runner
is replaced by one that fails the test, so even a regression can't power off
the machine running the suite.
"""
import unittest
from pathlib import Path
from unittest import mock

import _path  # noqa: F401
import app
import manage_gpu as mg

ROOT = Path(__file__).resolve().parent.parent


def _must_not_run(*a, **k):
    raise AssertionError(f"a command was run: {a!r}")


class PoweroffNeedsConfirmation(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(mg, "_run", _must_not_run)
        p.start()
        self.addCleanup(p.stop)

    def test_refused_without_the_exact_words(self):
        for c in (None, "", "power off", "POWEROFF", "yes", True, 1, ["POWER OFF"]):
            r = mg.emergency_poweroff(c)
            self.assertFalse(r["ok"], c)

    def test_action_passes_only_the_confirm_field(self):
        r = app.ACTIONS["emergency_poweroff"]({"action": "emergency_poweroff"})
        self.assertFalse(r["ok"])


class NothingAutomaticCallsIt(unittest.TestCase):
    def test_guard_and_logger_never_power_off(self):
        for f in ("thermal_guard.py", "fieldiag.py", "scripts/thermal-logger.sh",
                  "managegpu-boot.sh", "managegpu-cpucap.sh"):
            src = (ROOT / f).read_text().lower()
            self.assertNotIn("emergency_poweroff", src, f)
            self.assertNotIn("systemctl poweroff", src, f)

    def test_only_the_page_button_sends_it(self):
        page = (ROOT / "index.html").read_text()
        self.assertEqual(page.count('action: "emergency_poweroff"'), 1)


if __name__ == "__main__":
    unittest.main()
