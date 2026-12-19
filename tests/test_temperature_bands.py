"""Temperature gates for the current-monitored Gamma sustained search."""

import json
import unittest

import autotune
from capabilities import OutputCurrentPolicy
from safety_governor import CoolingMonitor
from tests.test_sustained_search import sample, tuner
from tests.test_timing_margin import controller as timing_controller


class TemperatureBandTests(unittest.TestCase):
    def setUp(self):
        self.c = tuner()
        self.c.max_temperature, self.c.max_vr_temperature = 65, 89

    def check(self, **fields):
        return self.c.preflight(sample(1000, **fields))

    def test_band_edges_and_rates_apply_to_each_sensor(self):
        for sensor, ceiling in (("asic", 65), ("vr", 89)):
            for room, band, limit, rate, trend_ok, eligible in (
                (5.001, "cool", None, 1.1, True, True),
                (5, "warm", 1, 1, True, True),
                (5, "warm", 1, 1.001, False, False),
                (2.001, "warm", 1, 0.4, True, True),
                (2, "near", 0.25, 0.25, True, False),
                (2, "near", 0.25, 0.251, False, False),
                (1, "near", 0.25, -1, True, False),
                (0, "near", 0.25, 0, True, False),
            ):
                with self.subTest(sensor=sensor, room=room, rate=rate):
                    r = self.check(**{sensor + "_temp_c": ceiling - room,
                                      sensor + "_temp_slope_c_per_min": rate})
                    limits = r["effective_limits"]
                    self.assertEqual(limits[sensor + "_temperature_band"], band)
                    self.assertEqual(limits["max_" + sensor + "_slope_c_per_min"], limit)
                    self.assertEqual(sensor + "_temperature_trend" not in r["failed_gates"], trend_ok)
                    self.assertEqual(r["eligible"], eligible, r["failed_gates"])
                    json.dumps(r, allow_nan=False)

    def test_cool_sensor_does_not_mask_other_sensor_or_a_late_peak(self):
        r = self.check(asic_temp_slope_c_per_min=3, vr_temp_c=81,
                       peak_vr_temp_c=84, vr_temp_slope_c_per_min=1.1)
        self.assertEqual(r["failed_gates"], ["vr_temperature_trend"])
        self.assertEqual(self.check(peak_asic_temp_c=63)["failed_gates"],
                         ["asic_temperature_guardband"])

    def test_projection_blocks_reaching_either_limit_even_at_one_degree_per_minute(self):
        for key, ceiling in (("asic", 65), ("vr", 89)):
            with self.subTest(key=key):
                def projected(room, horizon):
                    return self.check(**{key + "_temp_c": ceiling - room,
                                         key + "_temp_slope_c_per_min": 1,
                                         "thermal_horizon_seconds": horizon})
                self.assertTrue(projected(3.1, 180)["eligible"])
                self.assertFalse(projected(3, 180)["eligible"])
                self.assertFalse(projected(3.1, 210)["eligible"])
                self.assertTrue(projected(3.6, 210)["eligible"])

    def test_large_settled_jump_is_distinct_from_a_continued_rise(self):
        rows = [dict(ts=i * 5, temp=42, asic_temp=42,
                     vr_temp=72 if i < 18 else 82, power=32, hash_rate=2040)
                for i in range(36)]
        stats = autotune._summarize_observation(rows)
        o = autotune._build_tuning_observation(stats, 1000, 1200)
        self.assertGreater(o.vr_temp_slope_c_per_min, 4)
        self.assertEqual((o.peak_vr_temp_c, o.vr_tail_slope_c_per_min), (82, 0))
        d = o.as_dict()
        fields = {k: d[k] for k in ("vr_temp_c", "peak_vr_temp_c", "vr_temp_slope_c_per_min",
                                      "vr_tail_slope_c_per_min")}
        self.assertTrue(self.check(**fields)["eligible"])
        fields["vr_tail_slope_c_per_min"] = 3
        self.assertEqual(self.check(**fields)["failed_gates"], ["vr_temperature_trend"])

    def test_rapid_heating_protection_is_independent_of_window_trend(self):
        monitor = CoolingMonitor()
        for i in range(6):
            reason = monitor.sample(i * 5, (1000, 1275), 42 + 1.4 * i, 45, 33,
                                    max_temp=65, max_vr=89, settled=True)
        self.assertIn("rapid heating", reason)

    def test_lowering_live_limits_only_affects_that_miner(self):
        other = tuner()
        o = sample(1000, asic_temp_c=55, asic_temp_slope_c_per_min=1.2)
        self.assertTrue(self.c.preflight(o)["eligible"])
        self.c.apply_limits(dict(asic_c=60, vr_c=80, frequency_mhz=1100, voltage_mv=1300,
                                 power_w=40, error_pct=1), self.c.output_current_policy, o.point, "test")
        self.assertEqual(self.c.preflight(o)["failed_gates"], ["asic_temperature_trend"])
        self.assertTrue(other.preflight(o)["eligible"])

    def test_invalid_evidence_and_pressure_do_not_get_a_cool_exemption(self):
        for field in ("asic_temp_c", "vr_temp_c", "asic_temp_slope_c_per_min", "vr_temp_slope_c_per_min"):
            for v in (None, float("nan"), float("inf")):
                with self.subTest(field=field, v=v):
                    self.assertFalse(self.check(**{field: v})["eligible"])
        self.c.policy.fan_telemetry_enabled = True
        r = self.check(fan_speed_pct=100, vr_temp_slope_c_per_min=0.06)
        self.assertIn("vr_temperature_trend", r["failed_gates"])
        self.assertEqual(r["effective_limits"]["max_vr_slope_c_per_min"], 0.05)

    def test_sustained_search_reserves_two_degrees_even_with_smaller_configured_margin(self):
        self.c.policy.temperature_guardband_c = 0
        self.c.policy.vr_temperature_guardband_c = 1
        r = self.check(asic_temp_c=63, vr_temp_c=87)
        self.assertEqual(r["failed_gates"], ["asic_temperature_guardband", "vr_temperature_guardband"])

    def test_regression_cannot_mask_a_new_rise_or_bypass_settling_protection(self):
        t = timing_controller(output_current_policy=OutputCurrentPolicy())
        t.sustained_search = True
        o = sample(1000, min_input_voltage_mv=5200, output_current_max_a=22,
                   asic_temp_c=60, asic_temp_slope_c_per_min=1.1)
        for settling in (False, True):
            safety = t.voltage_safety(o, 1205, settling=settling, asic_slope_override=0)
            self.assertFalse(safety["eligible"])
            self.assertIn("ASIC temperature trend", safety["failed_gates"][0])

    def test_voltage_trials_keep_guardbands_and_independent_runaway_checks(self):
        t = timing_controller(output_current_policy=OutputCurrentPolicy())
        t.sustained_search = True

        def gate(*, settling=False, **fields):
            o = sample(1000, min_input_voltage_mv=5200, output_current_max_a=22, **fields)
            return t.voltage_safety(o, 1205, settling=settling)

        self.assertTrue(gate(asic_temp_slope_c_per_min=0.42, vr_temp_slope_c_per_min=0.47)["eligible"])
        self.assertTrue(gate(asic_temp_c=60, asic_temp_slope_c_per_min=1)["eligible"])
        self.assertFalse(gate(asic_temp_c=60, asic_temp_slope_c_per_min=1.1)["eligible"])
        self.assertFalse(gate(vr_temp_c=85.1, vr_temp_slope_c_per_min=0)["eligible"])
        self.assertFalse(gate(asic_temp_slope_c_per_min=0.76, settling=True)["eligible"])
        self.assertFalse(gate(vr_temp_slope_c_per_min=1.1, settling=True)["eligible"])
