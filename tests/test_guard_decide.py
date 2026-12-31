"""The guard's decision step (thermal_guard.decide), with fake readings."""
import unittest

import _path  # noqa: F401
import thermal_guard as tg

T = 90.0


def run(readings, start=0.0, step=0.5, capped_after_hot=True):
    """Feed readings at `step` s; mimic the caller setting capped_at on "hot"."""
    st = tg.new_tracker(start)
    out = []
    for i, z in enumerate(readings):
        now = start + (i + 1) * step
        acts = tg.decide(z, now, T, st)
        if "hot" in acts and capped_after_hot and st["capped_at"] is None:
            st["capped_at"] = now
        out.append(acts)
    return out, st


class Decide(unittest.TestCase):
    def test_cool_does_nothing(self):
        out, _ = run([70, 75, 80, 89.9])
        self.assertEqual(out, [[], [], [], []])

    def test_one_stray_sample_does_not_trip(self):
        out, _ = run([85, 91, 85, 85])
        self.assertNotIn("hot", sum(out, []))

    def test_two_in_a_row_trip(self):
        out, _ = run([85, 90, 90.5])
        self.assertEqual(out[1], [])
        self.assertIn("hot", out[2])

    def test_sensor_failure_fails_safe_after_grace(self):
        # 9 missing readings at 0.5 s = 4.5 s: not yet; the 10th (5.0 s) trips.
        out, st = run([None] * 10)
        self.assertEqual(sum(out[:9], []), [])
        self.assertEqual(out[9], ["sensor_fail"])
        self.assertTrue(st["sensor_error"])
        out2 = tg.decide(70, 6.0, T, st)
        self.assertEqual(out2, ["sensor_ok"])

    def test_sensor_failure_reported_once(self):
        out, _ = run([None] * 30)
        self.assertEqual(sum(out, []).count("sensor_fail"), 1)

    def test_still_hot_after_a_minute(self):
        # hot for 70 s at 0.5 s steps, never cooling
        out, _ = run([92] * 140)
        flat = sum(out, [])
        self.assertEqual(flat.count("still_hot"), 1)
        first = next(i for i, a in enumerate(out) if "still_hot" in a)
        self.assertGreaterEqual((first + 1) * 0.5, tg.STILL_HOT_S)

    def test_still_hot_when_climbing_past_delta(self):
        readings = [91, 91] + [91] * 10 + [96]  # +6 °C, 6.5 s after the cap
        out, _ = run(readings)
        self.assertIn("still_hot", out[-1])

    def test_delta_ignored_while_cap_settles(self):
        out, _ = run([91, 91, 96])  # overshoot right after the trip
        self.assertNotIn("still_hot", sum(out, []))

    def test_no_still_hot_without_a_cap(self):
        out, _ = run([92] * 200, capped_after_hot=False)
        self.assertNotIn("still_hot", sum(out, []))

    def test_cooled_after_still_hot(self):
        out, st = run([92] * 130 + [80])
        self.assertIn("cooled", out[-1])
        self.assertFalse(st["still_hot"])

    def test_dip_under_line_does_not_clear_still_hot(self):
        out, st = run([92] * 130 + [89, 92])  # one reading just under the line
        self.assertNotIn("cooled", sum(out[130:], []))
        self.assertTrue(st["still_hot"])

    def test_swinging_zone_still_counts_as_hot(self):
        # after the cap the zone swings 88-92 for 70 s: the 60 s rule still fires
        out, _ = run([92, 92] + [88, 92] * 70)
        self.assertIn("still_hot", sum(out, []))

    def test_alternating_readings_trip(self):
        # a mean of 93 °C swinging across the line every other reading must trip
        out, _ = run([89, 97] * 10)
        self.assertIn("hot", sum(out, []))

    def test_two_of_three_trips(self):
        out, _ = run([85, 91, 85, 91])
        self.assertIn("hot", out[3])

    def test_still_hot_rate_limited(self):
        out, _ = run([92] * int(400 / 0.5))  # 400 s hot
        self.assertEqual(sum(out, []).count("still_hot"), 2)  # at ~60 s and ~360 s


class NeedsCap(unittest.TestCase):
    def test_needs_cap(self):
        self.assertTrue(tg.needs_cap({"cap_enabled": False, "clock_cap_mhz": 1800}, 1800))
        self.assertTrue(tg.needs_cap({"cap_enabled": True, "clock_cap_mhz": 2200}, 1800))
        self.assertFalse(tg.needs_cap({"cap_enabled": True, "clock_cap_mhz": 1800}, 1800))
        self.assertFalse(tg.needs_cap({"cap_enabled": True, "clock_cap_mhz": 1500}, 1800))

    def test_step_down_values(self):
        self.assertEqual((tg.STEP_DOWN_MHZ, tg.STEP_DOWN_CPU_MHZ), (1200, 1200))

    def test_needs_cpu_cap(self):
        self.assertTrue(tg.needs_cpu_cap({"cap_enabled": False, "cap_mhz": 2400}, 2400))
        self.assertTrue(tg.needs_cpu_cap({"cap_enabled": True, "cap_mhz": 3000}, 2400))
        self.assertFalse(tg.needs_cpu_cap({"cap_enabled": True, "cap_mhz": 2400}, 2400))
        self.assertFalse(tg.needs_cpu_cap({"cap_enabled": True, "cap_mhz": 1800}, 2400))


if __name__ == "__main__":
    unittest.main()
