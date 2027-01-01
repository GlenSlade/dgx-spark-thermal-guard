"""manage_gpu: sensor reading, state file, validators, safe writes."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _path  # noqa: F401
import manage_gpu as mg


def fake_sysfs(root: Path, zones):
    """zones: list of (type, temp-file-content or None for unreadable)."""
    for i, (typ, temp) in enumerate(zones):
        z = root / f"thermal_zone{i}"
        z.mkdir()
        (z / "type").write_text(typ + "\n")
        if temp is not None:
            (z / "temp").write_text(temp)
        else:
            (z / "temp").mkdir()  # reading a directory raises OSError


class Zones(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def test_hottest(self):
        fake_sysfs(self.root, [("acpitz", "93000\n"), ("acpitz", "94500\n")])
        self.assertEqual(mg._hottest_zone_c(self.root), 94.5)

    def test_one_bad_zone_does_not_spoil_the_rest(self):
        fake_sysfs(self.root, [("acpitz", "93000"), ("acpitz", None), ("acpitz", ""),
                               ("acpitz", "garbage"), ("acpitz", "94000")])
        self.assertEqual(mg._hottest_zone_c(self.root), 94.0)

    def test_implausible_values_dropped(self):
        fake_sysfs(self.root, [("acpitz", "250000"), ("acpitz", "-40000"), ("acpitz", "71000")])
        self.assertEqual(mg._hottest_zone_c(self.root), 71.0)

    def test_prefers_acpitz(self):
        fake_sysfs(self.root, [("acpitz", "60000"), ("wifi", "99000")])
        self.assertEqual(mg._hottest_zone_c(self.root), 60.0)

    def test_falls_back_to_all_zones(self):
        fake_sysfs(self.root, [("cpu-thermal", "55000"), ("gpu-thermal", "58000")])
        self.assertEqual(mg._hottest_zone_c(self.root), 58.0)

    def test_no_valid_reading_is_none(self):
        fake_sysfs(self.root, [("acpitz", None), ("acpitz", "x")])
        self.assertIsNone(mg._hottest_zone_c(self.root))
        self.assertIsNone(mg._hottest_zone_c(self.root / "missing"))



class Fans(unittest.TestCase):
    """fan_speeds(): read-only, stable order, bad reads as None."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def fan(self, hwmon: str, device: str, value: str | None, name: str = "fan1_input"):
        h = self.root / hwmon
        h.mkdir(exist_ok=True)
        dev = self.root / "devices" / device
        dev.mkdir(parents=True, exist_ok=True)
        if not (h / "device").exists():
            (h / "device").symlink_to(dev)
        if value is None:
            (h / name).mkdir()  # reading a directory raises OSError
        else:
            (h / name).write_text(value)

    def test_ordered_by_device_not_hwmon_number(self):
        # hwmon numbers can swap between boots; the device path doesn't
        self.fan("hwmon0", "FAN1", "1860\n")
        self.fan("hwmon1", "FAN0", "1938\n")
        (self.root / "hwmon2").mkdir()  # a sensor with no fan
        self.assertEqual(mg.fan_speeds(self.root), [1938, 1860])

    def test_bad_reads_are_none_in_place(self):
        self.fan("hwmon0", "A", "garbage")
        self.fan("hwmon1", "B", None)
        self.fan("hwmon2", "C", "99999")
        self.fan("hwmon3", "D", "4200")
        self.assertEqual(mg.fan_speeds(self.root), [None, None, None, 4200])

    def test_stopped_fan_still_shows_zero(self):
        self.fan("hwmon0", "A", "0\n")
        with mock.patch.object(mg, "FAN_ZERO_PAUSE_S", 0):
            self.assertEqual(mg.fan_speeds(self.root), [0])

    def test_single_zero_is_read_again(self):
        # several readers at once: the firmware can answer 0 for a spinning fan
        self.fan("hwmon0", "A", "0\n")
        real = Path.read_text
        answers = iter(["0\n", "2540\n"])
        with mock.patch.object(Path, "read_text", lambda self, *a, **k:
                               next(answers) if self.name == "fan1_input" else real(self, *a, **k)):
            self.assertEqual(mg.fan_speeds(self.root), [2540])

    def test_two_zeros_in_a_row_are_read_again(self):
        # seen 2027-01-01: the dashboard charted a 0 the logger never saw
        self.fan("hwmon0", "A", "0\n")
        real = Path.read_text
        answers = iter(["0\n", "0\n", "2540\n"])
        with mock.patch.object(Path, "read_text", lambda self, *a, **k:
                               next(answers) if self.name == "fan1_input" else real(self, *a, **k)), \
                mock.patch.object(mg, "FAN_ZERO_PAUSE_S", 0):
            self.assertEqual(mg.fan_speeds(self.root), [2540])

    def test_no_fans(self):
        self.assertEqual(mg.fan_speeds(self.root), [])
        self.assertEqual(mg.fan_speeds(self.root / "missing"), [])

class State(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.p = Path(self.td.name) / "state.json"
        self.patch = mock.patch.object(mg, "STATE_FILE", self.p)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.td.cleanup()

    def load(self, text):
        self.p.write_text(text)
        return mg.load_state()

    def test_missing_file_defaults(self):
        s = mg.load_state()
        self.assertEqual((s["cap_enabled"], s["clock_cap_mhz"], s["set_by"]), (False, mg.CARD_GPU_MHZ, "user"))
        self.assertEqual(mg.CARD_GPU_MHZ, 2200)

    def test_malformed_values_fall_back(self):
        for text in ("null", "[]", '"x"', "{", '{"clock_cap_mhz": "2200MHz", "cap_enabled": "yes"}',
                     '{"clock_cap_mhz": true}', '{"clock_cap_mhz": 99999}', '{"set_by": 3}'):
            s = self.load(text)
            self.assertIsInstance(s["clock_cap_mhz"], int, text)
            self.assertIn(s["cap_enabled"], (True, False), text)
            self.assertIn(s["set_by"], ("guard", "user"), text)

    def test_good_values_kept(self):
        s = self.load('{"clock_cap_mhz": 2200, "cap_enabled": true, "set_by": "guard"}')
        self.assertEqual((s["cap_enabled"], s["clock_cap_mhz"], s["set_by"]), (True, 2200, "guard"))

    def test_cap_records_who_and_reports_save_failure(self):
        ok = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(mg, "_run", return_value=ok):
            r = mg.set_clock_cap(2000, by="guard")
            self.assertTrue(r["ok"] and r["hw_ok"])
            self.assertEqual(json.loads(self.p.read_text())["set_by"], "guard")
            with mock.patch.object(mg, "save_state", side_effect=PermissionError("denied")):
                r = mg.remove_clock_cap()
            self.assertFalse(r["ok"])
            self.assertTrue(r["hw_ok"])
            self.assertIn("not updated", r["detail"])


class ClockOverCap(unittest.TestCase):
    """The "running above the cap" alert waits out the reported clock's lag after a new cap."""

    def state(self, set_at):
        return {"cap_enabled": True, "clock_cap_mhz": 1800, "set_by": "guard", "set_at": set_at}

    def test_no_alert_just_after_the_cap(self):
        from datetime import datetime, timedelta
        now = datetime(2027, 1, 1, 17, 7, 24)
        just = (now - timedelta(seconds=8)).isoformat(timespec="seconds")
        self.assertIsNone(mg.clock_over_cap_alert(self.state(just), 2457, now, uptime_s=9999))

    def test_alert_once_the_lag_has_passed(self):
        from datetime import datetime, timedelta
        now = datetime(2027, 1, 1, 17, 8, 30)
        old = (now - timedelta(seconds=60)).isoformat(timespec="seconds")
        a = mg.clock_over_cap_alert(self.state(old), 2457, now, uptime_s=9999)
        self.assertEqual(a["level"], "bad")
        self.assertIn("2457 MHz", a["text"])

    def test_no_alert_just_after_boot(self):
        from datetime import datetime
        self.assertIsNone(mg.clock_over_cap_alert(self.state("2026-12-31T09:00:00"), 2457,
                                                  datetime(2027, 1, 1, 9, 0), uptime_s=40))

    def test_within_cap_or_uncapped_never_alerts(self):
        self.assertIsNone(mg.clock_over_cap_alert(self.state(None), 1794, uptime_s=9999))
        self.assertIsNone(mg.clock_over_cap_alert({**self.state(None), "cap_enabled": False}, 2457,
                                                  uptime_s=9999))

    def test_missing_or_bad_set_at_still_alerts(self):
        for at in (None, "not a date"):
            self.assertIsNotNone(mg.clock_over_cap_alert(self.state(at), 2457, uptime_s=9999))


class SafeWrite(unittest.TestCase):
    def test_replaces_a_symlink_instead_of_following_it(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            victim = d / "victim.txt"
            victim.write_text("precious\n")
            link = d / "guard.json"
            link.symlink_to(victim)
            mg._write_json(link, {"a": 1})
            self.assertEqual(victim.read_text(), "precious\n")
            self.assertFalse(link.is_symlink())
            self.assertEqual(json.loads(link.read_text()), {"a": 1})
            self.assertEqual(oct(link.stat().st_mode & 0o777), "0o644")
            self.assertEqual([p.name for p in d.iterdir() if p.name.endswith(".tmp")], [])


class Validators(unittest.TestCase):
    def test_guard_config(self):
        with mock.patch.object(mg, "cpu_cap_range", lambda *a: (1400, 3900)):
            self.assertEqual(mg.validate_guard_config("90", 1800), (90.0, 1800, mg.DEFAULT_CPU_MHZ))
            self.assertEqual(mg.validate_guard_config(90, 1800, 3000), (90.0, 1800, 3000))
            for t, m, c in ((49, 1800, 2400), (96, 1800, 2400), (90, 399, 2400), (90, 3004, 2400),
                            ("x", 1800, 2400), (None, None, None), (90, 1800, 1300), (90, 1800, 4000),
                            (90, 1800, float("inf"))):
                self.assertIsInstance(mg.validate_guard_config(t, m, c), str, (t, m, c))

    def test_old_config_without_cpu_gets_default(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "guard-config.json"
            cfg.write_text('{"threshold_c": 90, "cap_mhz": 1800}')
            with mock.patch.object(mg, "GUARD_CONFIG", cfg), \
                 mock.patch.object(mg, "cpu_cap_range", lambda *a: (1400, 3900)):
                self.assertEqual(mg.load_guard_config()["cpu_cap_mhz"], mg.DEFAULT_CPU_MHZ)

    def test_weak_settings_warned(self):
        self.assertIsNone(mg.guard_settings_warning(90, 1800))
        self.assertIn("margin", mg.guard_settings_warning(95, 1800))
        self.assertIn("barely", mg.guard_settings_warning(90, 3003))
        self.assertIn("fast cores", mg.guard_settings_warning(90, 1800, 3800))
        self.assertIsNone(mg.guard_settings_warning(None, None))

    def test_query_gpu_na_nulls_only_its_field(self):
        cp = mock.Mock(returncode=0, stdout="45, [N/A], 3, 2463\n", stderr="")
        with mock.patch.object(mg, "_run", return_value=cp):
            g = mg._query_gpu()
        self.assertEqual(g, {"gpu_temp_c": 45, "power_w": None, "util_pct": 3, "clock_sm_mhz": 2463})

    def test_sudo_prefix(self):
        with mock.patch.object(os, "geteuid", return_value=0):
            self.assertEqual(mg._sudo(["nvidia-smi", "-rgc"]), ["nvidia-smi", "-rgc"])
        with mock.patch.object(os, "geteuid", return_value=1000):
            self.assertEqual(mg._sudo(["nvidia-smi", "-rgc"]), ["sudo", "-n", "nvidia-smi", "-rgc"])



class RootSafeFiles(unittest.TestCase):
    """Root reads and writes files in a folder the user controls."""

    def test_write_never_touches_a_swapped_in_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            victim = d / "victim"
            victim.write_text("keep")
            os.chmod(victim, 0o600)
            real_mkstemp = tempfile.mkstemp

            def racing_mkstemp(*a, **k):  # the attacker wins the race right after mkstemp
                fd, tmp = real_mkstemp(*a, **k)
                os.unlink(tmp)
                os.symlink(victim, tmp)
                return fd, tmp

            with mock.patch.object(mg.tempfile, "mkstemp", racing_mkstemp):
                try:
                    mg._write_json(d / "out.json", {"a": 1})
                except OSError:
                    pass
            self.assertEqual(victim.stat().st_mode & 0o777, 0o600)
            self.assertEqual(victim.read_text(), "keep")

    def test_read_refuses_fifo_symlink_huge_and_deep(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            fifo = d / "fifo.json"
            os.mkfifo(fifo)
            self.assertIsNone(mg._read_json(fifo))  # returns at once, doesn't block
            real = d / "real.json"
            real.write_text('{"ok": 1}')
            link = d / "link.json"
            link.symlink_to(real)
            self.assertEqual(mg._read_json(real), {"ok": 1})
            self.assertIsNone(mg._read_json(link))
            big = d / "big.json"
            big.write_text('"' + "x" * (mg.MAX_JSON_BYTES + 10) + '"')
            self.assertIsNone(mg._read_json(big))
            deep = d / "deep.json"
            deep.write_text("[" * 50000 + "]" * 50000)
            self.assertIsNone(mg._read_json(deep))

    def test_run_abandons_a_child_that_will_not_die(self):
        # a stand-in for nvidia-smi stuck in the driver: it ignores the kill
        with mock.patch.object(mg.subprocess.Popen, "kill", lambda self: None):
            import time
            t0 = time.monotonic()
            cp = mg._run(["sleep", "4"], timeout=0.5)  # ends by itself soon after
            self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual(cp.returncode, 124)
        self.assertIn("abandoned", cp.stderr)

    def test_infinite_gpu_reading_is_none(self):
        with mock.patch.object(mg, "_run", lambda *a, **k: mg.subprocess.CompletedProcess(a, 0, "inf, 12.5, 3, 2400", "")):
            self.assertIsNone(mg._query_gpu()["gpu_temp_c"])


def fake_cpufreq(root: Path, cores):
    """cores: list of (cpu, min_khz, max_khz, limit_khz, avg_khz or None for idle)."""
    for cpu, lo, hi, lim, avg in cores:
        p = root / f"policy{cpu}"
        p.mkdir()
        for name, v in (("cpuinfo_min_freq", lo), ("cpuinfo_max_freq", hi),
                        ("scaling_max_freq", lim), ("related_cpus", cpu)):
            (p / name).write_text(f"{v}\n")
        if avg is not None:
            (p / "cpuinfo_avg_freq").write_text(f"{avg}\n")


GB10 = [(c, 1378000, 3900000, 3900000, 3800000) for c in (5, 6, 7, 8, 9, 15, 16, 17, 18, 19)] + \
       [(c, 338000, 2808000, 2808000, None) for c in (0, 1, 2, 3, 4, 10, 11, 12, 13, 14)]


class CpuCap(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual((mg.DEFAULT_MHZ, mg.DEFAULT_CPU_MHZ), (1800, 2000))  # the guard's
        self.assertEqual((mg.CARD_GPU_MHZ, mg.CARD_CPU_MHZ), (2200, 2400))  # the cards'
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(mg, "CPU_STATE_FILE", Path(td) / "cpu-state.json"):
            self.assertEqual(mg.load_cpu_state()["cap_mhz"], 2400)

    def test_cpu_list(self):
        self.assertEqual(mg._cpu_list([15, 5, 6, 7, 8, 9, 16, 19]), "5-9,15-16,19")

    def test_clusters_and_range(self):
        with tempfile.TemporaryDirectory() as td:
            fake_cpufreq(Path(td), GB10)
            with mock.patch.object(mg, "CPUFREQ", Path(td)):
                cl = mg.cpu_clusters()
                self.assertEqual([c["cpus"] for c in cl], ["5-9,15-19", "0-4,10-14"])
                self.assertEqual(cl[0]["avg_mhz"], 3800)
                self.assertIsNone(cl[1]["avg_mhz"])  # all idle
                self.assertEqual(mg.cpu_cap_range(cl), (1000, 3900))  # 1200 is allowed: X925s sit at 1378

    def test_out_of_range_refused_without_running(self):
        with tempfile.TemporaryDirectory() as td:
            fake_cpufreq(Path(td), GB10)
            with mock.patch.object(mg, "CPUFREQ", Path(td)), \
                 mock.patch.object(mg, "_run", lambda *a, **k: self.fail("ran a command")):
                self.assertFalse(mg.set_cpu_cap(900)["ok"])
                self.assertFalse(mg.set_cpu_cap(4200)["ok"])

    def test_mismatch_when_cap_not_in_force(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "sys").mkdir()
            fake_cpufreq(d / "sys", GB10)
            state = {"cap_enabled": True, "cap_mhz": 3000, "set_at": None}
            with mock.patch.object(mg, "CPUFREQ", d / "sys"), \
                 mock.patch.object(mg, "load_cpu_state", lambda: state):
                # after a reboot without the boot service: fast cores back at 3900
                self.assertEqual(len(mg.cpu_status()["mismatch"]), 1)
                for c in (5, 6, 7, 8, 9, 15, 16, 17, 18, 19):
                    (d / "sys" / f"policy{c}" / "scaling_max_freq").write_text("3000000\n")
                self.assertEqual(mg.cpu_status()["mismatch"], [])  # efficiency cores: 2808 < 3000, untouched

if __name__ == "__main__":
    unittest.main()
