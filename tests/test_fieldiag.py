"""fieldiag: Prepare keeps the original record; the log parser follows the header."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _path  # noqa: F401
import fieldiag as fd
import manage_gpu as mg

OK = {"ok": True, "detail": "ok"}


class FakeBox:
    """Just enough system state for prep()/undo()."""

    def __init__(self):
        self.active = {fd.GUARD_UNIT: True, fd.OLLAMA_UNIT: True, mg.LOGGER_UNIT: True}
        self.masked = {u: True for u in mg.GUARD_UNITS}
        self.runtime_masked = False
        self.cap = {"cap_enabled": True, "clock_cap_mhz": 2200, "set_by": "user", "set_at": None}
        self.calls = []

    def systemctl(self, verb, unit, *extra):
        self.calls.append((verb, unit, *extra))
        if verb == "stop":
            self.active[unit] = False
        elif verb == "start":
            self.active[unit] = True
        elif verb == "mask" and "--runtime" in extra:
            self.runtime_masked = True
        elif verb == "unmask" and "--runtime" in extra:
            self.runtime_masked = False
        return OK

    def set_mask(self, unit, on):
        self.masked[unit] = on
        return OK

    def uncap(self, by="user"):
        self.cap["cap_enabled"] = False
        return OK

    def capto(self, mhz, by="user"):
        self.cap.update(cap_enabled=True, clock_cap_mhz=mhz)
        return OK

    def patches(self):
        return [
            mock.patch.object(fd, "_systemctl", self.systemctl),
            mock.patch.object(fd, "_unit_active", lambda u: self.active.get(u, False)),
            mock.patch.object(fd, "_runtime_masked", lambda u: self.runtime_masked),
            mock.patch.object(mg, "_unit_masked", lambda u: self.masked[u]),
            mock.patch.object(mg, "set_mask", self.set_mask),
            mock.patch.object(mg, "load_state", lambda: dict(self.cap)),
            mock.patch.object(mg, "remove_clock_cap", self.uncap),
            mock.patch.object(mg, "set_clock_cap", self.capto),
            mock.patch.object(mg, "logger_start", lambda mode=None: OK),
            mock.patch.object(mg, "_logger_status", lambda: {"active": True, "mode": "full"}),
            mock.patch.object(mg, "load_settings", lambda: {"logger_mode": "full", "log_dir": "/x"}),
            mock.patch.object(mg, "save_settings", lambda **k: OK),
            mock.patch.object(mg, "_run", lambda *a, **k: mock.Mock(returncode=0, stdout="", stderr="")),
        ]


class Prepare(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.box = FakeBox()
        self.ps = [mock.patch.object(fd, "PREP_FILE", Path(self.td.name) / "diag-prep.json"),
                   *self.box.patches()]
        for p in self.ps:
            p.start()

    def tearDown(self):
        for p in reversed(self.ps):
            p.stop()
        self.td.cleanup()

    def test_prepare_holds_guard_and_records(self):
        self.assertTrue(fd.prep()["ok"])
        rec = json.loads(fd.PREP_FILE.read_text())
        self.assertEqual(rec["cap"], {"enabled": True, "mhz": 2200})
        self.assertEqual(set(rec["masked"]), set(mg.GUARD_UNITS))
        self.assertIn(fd.GUARD_UNIT, rec["stopped"])
        self.assertTrue(self.box.runtime_masked)
        self.assertIn(("mask", fd.GUARD_UNIT, "--runtime"), self.box.calls)

    def test_second_prepare_keeps_the_original_record(self):
        fd.prep()
        first = json.loads(fd.PREP_FILE.read_text())
        # aborted run + power cycle: the guard is back, runtime mask gone
        self.box.active[fd.GUARD_UNIT] = True
        self.box.runtime_masked = False
        fd.prep()
        again = json.loads(fd.PREP_FILE.read_text())
        self.assertEqual(again["cap"], first["cap"])          # still the 2200 MHz cap
        self.assertEqual(again["masked"], first["masked"])    # still the masks
        self.assertEqual(again["time"], first["time"])
        self.assertIn("reprepared", again)
        self.assertEqual(again["stopped"].count(fd.GUARD_UNIT), 1)

    def test_undo_restores_everything(self):
        fd.prep()
        self.assertTrue(fd.undo()["ok"])
        self.assertTrue(all(self.box.masked.values()))
        self.assertEqual(self.box.cap["clock_cap_mhz"], 2200)
        self.assertTrue(self.box.cap["cap_enabled"])
        self.assertFalse(self.box.runtime_masked)
        self.assertTrue(self.box.active[fd.GUARD_UNIT])
        self.assertFalse(fd.PREP_FILE.exists())


class Zones(unittest.TestCase):
    def test_header_mode(self):
        full = "2026-12-31T10:00:00+00:00 NA 70,71,72,73"
        self.assertEqual(fd._zones(full, "full"), [70, 71, 72, 73])
        nogpu = "2026-12-31T10:00:00+00:00 70,71,72,73 40,"
        self.assertEqual(fd._zones(nogpu, "no-gpu"), [70, 71, 72, 73])
        self.assertEqual(fd._zones("2026-12-31T10:00:00+00:00 50,30.5,2463,99 80,81", "full"), [80, 81])

    def test_na_values_skipped(self):
        self.assertEqual(fd._zones("t 40,30,2000,9 80,NA,82", "full"), [80, 82])

    def test_mixed_file_line_judged_on_its_own(self):
        # a full-mode line in a file whose header says no-gpu: never read the clock as a zone
        line = "2026-12-31T15:04:45+00:00 58,60.41,2496,96 62,50,56,50,52,62,53,"
        self.assertEqual(fd._zones(line, "no-gpu"), [62, 50, 56, 50, 52, 62, 53])

    def test_gpu_field_with_na_power(self):
        self.assertEqual(fd._zones("t 58,[N/A],2496,96 62,50,", None), [62, 50])

    def test_trailing_fan_field_ignored(self):
        # the logger appends fan=<rpm>,<rpm>; it must never be read as zones
        self.assertEqual(fd._zones("t 44,11.7,2418,1 47,44,45, fan=1941,1871", "full"), [47, 44, 45])
        self.assertEqual(fd._zones("t NA 47,44, fan=1941,1871", "full"), [47, 44])
        self.assertEqual(fd._zones("t 47,44,45, 41,44, fan=1942,1863", "no-gpu"), [47, 44, 45])

    def test_out_of_range_values_dropped(self):
        self.assertEqual(fd._zones("t 70,200,-40,71,72 45,", "no-gpu"), [70, 71, 72])

    def test_log_mode_from_header(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "thermal-x.log"
            p.write_text("# host thermal log\n# mode: no-gpu (sysfs only)\n# columns: ...\nt 1,2\n")
            self.assertEqual(fd._log_mode(p), "no-gpu")
            p.write_text("# host\n# mode: full (nvidia-smi + sysfs)\nt NA 1,2\n")
            self.assertEqual(fd._log_mode(p), "full")


if __name__ == "__main__":
    unittest.main()
