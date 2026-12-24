"""Shared thermal gates, with and without regulator current telemetry."""

import json
import unittest
from dataclasses import replace

import autotune
from capabilities import OutputCurrentPolicy
from safety_governor import CoolingMonitor
from tests.test_hypertune import controller, observation
from tests.test_sustained_search import sample, tuner
from tests.test_timing_margin import controller as timing_controller


class TemperatureBandTests(unittest.TestCase):
    def test_verified_manual_fan_rule_is_shared_across_hardware_and_timing(self):
        for c in (controller(confirmations=2), tuner(fan_telemetry_enabled=True), timing_controller()):
            o = sample(1000, fan_auto=False, fan_speed_pct=100, fan_rpm=9100,
                       manual_full_fan_min_rpm=9000, peak_asic_temp_c=46, peak_vr_temp_c=52)
            timing = hasattr(c.policy, "confirmation_windows")
            key = "confirmation_windows" if timing else "challenger_confirmations"
            p = c._cooling_pressure(o)
            self.assertTrue(p["manual_full_fan"])
            self.assertTrue(p["high_duty"])
            self.assertFalse(p["active"])
            self.assertEqual(p[key], getattr(c.policy, key))
            for field, value in (("fan_auto", True), ("fan_auto", None), ("fan_rpm", 0),
                                 ("manual_full_fan_min_rpm", 499), ("manual_full_fan_min_rpm", None),
                                 ("peak_asic_temp_c", 65), ("peak_vr_temp_c", 89)):
                original = getattr(o, field)
                setattr(o, field, value)
                pressure = c._cooling_pressure(o)
                self.assertTrue(pressure["active"], field)
                self.assertFalse(pressure["manual_full_fan"])
                self.assertGreater(pressure[key], p[key])
                setattr(o, field, original)
            c.policy = replace(c.policy, fan_telemetry_enabled=False)
            self.assertFalse(c._cooling_pressure(o)["manual_full_fan"])

    def test_only_uninterrupted_manual_samples_can_verify_full_speed(self):
        rows = [dict(ts=5 * i, fan_auto=False, fan_speed=100, fan_rpm=9000 + i) for i in range(36)]
        self.assertEqual(autotune._manual_full_fan_min_rpm(rows), 9000)
        for field, value in (("ts", 300), ("fan_speed", 99), ("fan_rpm", 0),
                             ("fan_auto", True), ("fan_auto", None), ("fan_rpm", None)):
            mixed = rows.copy()
            mixed[12] = {**rows[12], field: value}
            self.assertIsNone(autotune._manual_full_fan_min_rpm(mixed))

    def test_601_manual_full_fan_allows_staging_with_current_guard_intact(self):
        c = tuner(fan_telemetry_enabled=True)
        kwargs = dict(fan_auto=False, fan_speed_pct=100, fan_rpm=9100, manual_full_fan_min_rpm=9000,
                      peak_asic_temp_c=46, peak_vr_temp_c=52)
        first = c.observe(sample(1000, **kwargs), can_optimize=True)
        self.assertEqual(first.point.frequency_mhz, 1005)
        self.assertEqual(c.sweep.target.frequency_mhz, 1025)
        veto = c.observe(sample(1005, output_current_max_a=26, **kwargs), can_optimize=True)
        self.assertEqual(veto.point, c.champion)
        self.assertIsNone(c.sweep)

    def setUp(self):
        self.c = tuner()
        self.c.max_temperature, self.c.max_vr_temperature = 65, 89

    def check(self, **fields):
        return self.c.preflight(sample(1000, **fields))

    def test_band_edges_and_rates_apply_to_each_sensor(self):
        for sensor, ceiling in (("asic", 65), ("vr", 89)):
            for room, band, limit, rate, trend_ok, eligible in (
                (5.001, "cool", None, 1.1, True, True),
                (5, "warm", None, 1, True, True),
                (5, "warm", None, 1.001, True, True),
                (5, "warm", None, 1.7, False, False),
                (2.001, "warm", None, 0.4, True, True),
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
                       peak_vr_temp_c=84, vr_temp_slope_c_per_min=1.7)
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
        o = sample(1000, asic_temp_c=55, asic_temp_slope_c_per_min=1.7)
        self.assertTrue(self.c.preflight(o)["eligible"])
        self.c.apply_limits(dict(asic_c=60, vr_c=80, frequency_mhz=1100, voltage_mv=1300,
                                 power_w=40, error_pct=1), self.c.output_current_policy, o.point, "test")
        self.assertEqual(self.c.preflight(o)["failed_gates"], ["asic_temperature_trend"])
        self.assertTrue(other.preflight(o)["eligible"])

    def test_missing_or_invalid_sensor_data_cannot_qualify_a_window(self):
        for c in (self.c, controller()):
            for field in ("asic_temp_c", "vr_temp_c", "asic_temp_slope_c_per_min",
                          "vr_temp_slope_c_per_min", "thermal_horizon_seconds",
                          "peak_asic_temp_c", "peak_vr_temp_c"):
                for v in (float("nan"), float("inf"), 0 if field == "thermal_horizon_seconds"
                          else -1 if field.startswith("peak_") else None):
                    with self.subTest(field=field, v=v, sustained=c.sustained_search):
                        self.assertFalse(c.preflight(sample(1000, **{field: v}))["eligible"])

    def test_602_b_recorded_regulator_rises_at_full_fan_do_not_block_tuning(self):
        c, t = controller(), timing_controller()
        c.max_temperature, c.max_vr_temperature, c.max_power = 65, 80, 28
        t.max_vr_temperature_c, t.max_power_w = 80, 28
        for frequency, mean, rise in ((535, 22.6111, 0.07648187), (530, 22.1667, 0.125448)):
            o = sample(frequency, 1155, power_w=18, min_input_voltage_mv=5200,
                       asic_temp_c=28, vr_temp_c=mean, peak_vr_temp_c=23,
                       vr_temp_slope_c_per_min=rise, fan_auto=False, fan_speed_pct=100)
            for result in (c.preflight(o), c.preflight(o, for_voltage=True), t.voltage_safety(o, 1160)):
                self.assertTrue(result["eligible"], result["failed_gates"])
                self.assertTrue(result["cooling_pressure"]["active"])
                self.assertIsNone(result["effective_limits"]["max_vr_slope_c_per_min"])
                self.assertEqual(result["effective_limits"]["vr_guardband_c"], 10)
            o.fan_rpm = 0
            self.assertIn("fan_physical_health", c.preflight(o)["failed_gates"])
            self.assertFalse(t.voltage_safety(o, 1160)["eligible"])

    def test_near_limit_uses_each_rigs_peak_and_high_duty_rate_only_for_that_sensor(self):
        for c in (self.c, controller()):
            c.policy.fan_telemetry_enabled = True
            for key, ceiling in (("asic", c.max_temperature), ("vr", c.max_vr_temperature)):
                for duty, cap in ((70, 0.25), (100, 0.05)):
                    o = sample(1000, fan_speed_pct=duty, asic_temp_slope_c_per_min=0.3,
                               vr_temp_slope_c_per_min=0.3)
                    setattr(o, "peak_" + key + "_temp_c", ceiling - 2.001)
                    above = c.preflight(o)
                    self.assertNotIn(key + "_temperature_trend", above["failed_gates"])
                    self.assertIsNone(above["effective_limits"]["max_" + key + "_slope_c_per_min"])
                    setattr(o, "peak_" + key + "_temp_c", ceiling - 2)
                    near = c.preflight(o)
                    self.assertEqual(near["effective_limits"]["max_" + key + "_slope_c_per_min"], cap)
                    self.assertEqual(near["failed_gates"], [key + "_temperature_guardband",
                                                            key + "_temperature_trend"])

    def test_cool_full_fan_return_can_confirm_but_unsafe_return_cannot_repeat_or_promote(self):
        for bad in ({"peak_asic_temp_c": 63}, {"peak_vr_temp_c": 78},
                    {"vr_temp_c": 68, "vr_temp_slope_c_per_min": 4}, {"fan_rpm": 0}):
            for progress in (0, 1):
                with self.subTest(bad=bad, wins=progress):
                    c = controller(coarse=5, confirmations=1)
                    c.max_temperature, c.max_vr_temperature = 65, 80
                    origin = c.champion

                    def read(point, ghs, **changes):
                        o = observation(point, ghs, temp=27, vr_temp=23, fan=100,
                                        temp_slope=0.1817, vr_slope=0.142)
                        for name, value in changes.items():
                            setattr(o, name, value)
                        return c.observe(o, can_optimize=True)

                    candidate = read(origin, 2000).point
                    self.assertEqual(candidate.frequency_mhz, origin.frequency_mhz + 5)
                    if progress:
                        self.assertEqual(read(candidate, 2030).point, origin)
                        self.assertEqual(read(origin, 2000).point, candidate)
                        self.assertEqual(c.pending_wins, 1)
                    self.assertEqual(read(candidate, 2030).point, origin)
                    held = read(origin, 2000, **bad)
                    self.assertFalse(held.changed)
                    self.assertTrue(held.details["discarded"])
                    self.assertEqual(c.champion, origin)
                    self.assertEqual(c.pending_wins, 0)
                    self.assertIsNone(c.last_frequency_rejection)
                    self.assertEqual(read(origin, 2000).point, candidate)

    def test_sustained_search_reserves_two_degrees_even_with_smaller_configured_margin(self):
        self.c.policy.temperature_guardband_c = 0
        self.c.policy.vr_temperature_guardband_c = 1
        r = self.check(asic_temp_c=63, vr_temp_c=87)
        self.assertEqual(r["failed_gates"], ["asic_temperature_guardband", "vr_temperature_guardband"])

    def test_regression_cannot_mask_a_new_rise_or_bypass_settling_protection(self):
        t = timing_controller(output_current_policy=OutputCurrentPolicy())
        t.sustained_search = True
        o = sample(1000, min_input_voltage_mv=5200, output_current_max_a=22,
                   asic_temp_c=60, asic_temp_slope_c_per_min=1.7)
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
        self.assertTrue(gate(asic_temp_c=60, asic_temp_slope_c_per_min=1.1)["eligible"])
        self.assertFalse(gate(asic_temp_c=60, asic_temp_slope_c_per_min=1.7)["eligible"])
        self.assertFalse(gate(vr_temp_c=85.1, vr_temp_slope_c_per_min=0)["eligible"])
        self.assertFalse(gate(asic_temp_slope_c_per_min=0.76, settling=True)["eligible"])
        self.assertFalse(gate(vr_temp_slope_c_per_min=1.1, settling=True)["eligible"])
