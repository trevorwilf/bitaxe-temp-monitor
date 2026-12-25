import json
import os
import tempfile
import time
import unittest
from dataclasses import replace
from unittest.mock import patch

from config import get_default_config
from capabilities import OutputCurrentPolicy
from hypertune import OperatingPoint, TuningObservation
from timing_margin import TimingMarginController, TimingMarginPolicy

BASE_TIME = time.time()


def observation(
    frequency=895,
    voltage=1175,
    *,
    actual_voltage=None,
    hashrate=1350.0,
    expected=1825.0,
    error=0.0,
    domain_ratio=0.0,
    collapsed=(3,),
    fan=70.0,
    fan_rpm=7000.0,
    fan_auto=True,
    power=29.0,
    temp=53.0,
    vr_temp=65.0,
    temp_slope=0.0,
    vr_slope=0.0,
    input_mv=5190.0,
    outdoor=23.0,
):
    actual_voltage = (
        float(voltage - 8) if actual_voltage is None else float(actual_voltage)
    )
    spread = 1.0 - domain_ratio if domain_ratio is not None else None
    return TuningObservation(
        point=OperatingPoint(frequency, voltage),
        mean_hashrate_ghs=hashrate,
        median_hashrate_ghs=hashrate,
        p10_hashrate_ghs=hashrate * 0.95,
        hashrate_mad_ghs=10.0,
        actual_frequency_mhz=float(frequency),
        actual_voltage_mv=actual_voltage,
        expected_hashrate_ghs=expected,
        error_pct=error,
        power_w=power,
        joules_per_th=power * 1000.0 / hashrate,
        asic_temp_c=temp,
        vr_temp_c=vr_temp,
        asic_temp_slope_c_per_min=temp_slope,
        vr_temp_slope_c_per_min=vr_slope,
        power_slope_w_per_min=0.0,
        min_input_voltage_mv=input_mv,
        fan_speed_pct=fan,
        fan_rpm=fan_rpm,
        fan_auto=fan_auto,
        domain_spread_ratio=spread,
        domain_hashrates_ghs=(450.0, 450.0, 450.0, 0.0)
        if collapsed
        else (440.0, 430.0, 445.0, 435.0),
        domain_p10_hashrates_ghs=(430.0, 430.0, 430.0, 0.0)
        if collapsed
        else (420.0, 415.0, 425.0, 418.0),
        domain_near_zero_ratios=(0.0, 0.0, 0.0, 1.0)
        if collapsed
        else (0.0, 0.0, 0.0, 0.0),
        domain_min_max_ratio=domain_ratio,
        domain_min_median_ratio=domain_ratio,
        collapsed_domain_indexes=collapsed,
        accepted_delta=3,
        rejected_delta=0,
        valid=True,
        mining_paused=False,
        fault_active=False,
        outdoor_temperature_c=outdoor,
        weather_valid_ratio=1.0,
    )


def controller(policy=None, store_path="", device_context=None, output_current_policy=None):
    return TimingMarginController(
        policy or TimingMarginPolicy(),
        min_frequency=575,
        max_frequency=1200,
        min_voltage=1175,
        max_voltage=1340,
        frequency_step_mhz=5,
        max_temperature_c=65.0,
        max_power_w=44.0,
        max_vr_temperature_c=89.0,
        max_error_pct=1.0,
        initial_point=OperatingPoint(895, 1175),
        store_path=store_path,
        device_context=device_context,
        output_current_policy=output_current_policy,
    )


class BoundedDomainEpisodeTests(unittest.TestCase):
    def tick(self, tuner, obs, seconds, duration=60):
        return tuner.observe(obs, active_mode=True, can_adjust=True,
                             now=BASE_TIME + seconds, window_seconds=duration)

    def healthy(self, **kwargs):
        return observation(hashrate=1800, domain_ratio=0.95, collapsed=(), **kwargs)

    def test_threshold_only_recovery_at_1225_is_reachable_from_both_origins(self):
        for origin in (1200, 1215):
            with self.subTest(origin=origin):
                tuner = controller(TimingMarginPolicy(aba_verification_enabled=True, confirmation_windows=1))
                result = self.tick(tuner, observation(voltage=origin), 0)
                seconds = 0
                attempts = []
                while result.point and result.point.voltage_mv < 1225:
                    attempts.append(result.point.voltage_mv)
                    seconds += 60
                    result = self.tick(tuner, observation(voltage=result.point.voltage_mv), seconds)
                self.assertEqual(result.point.voltage_mv, 1225)
                attempts.append(1225)
                seconds += 60
                recovered = self.healthy(voltage=1225)
                result = self.tick(tuner, recovered, seconds)
                self.assertEqual(result.action, "hold")
                self.assertEqual(tuner.active_trial["confirmations"], 0)
                self.assertEqual(tuner.requested_window_seconds(), 180)
                for count in (1, 2):
                    seconds += 180
                    result = self.tick(tuner, recovered, seconds, 180)
                    self.assertEqual(result.action, "hold" if count == 1 else "qualified")
                self.assertTrue(tuner.learned_floors["895"]["provisional"])
                self.assertFalse(tuner.learned_floors["895"]["aba_verified"])
                self.assertEqual(tuner.learned_floors["895"]["qualification_seconds"], 360)
                self.assertEqual(attempts, list(range(origin + 5, 1226, 5)))

    def test_recorded_930_1200_warming_with_headroom_allows_probe(self):
        tuner = controller()
        recorded = observation(frequency=930, voltage=1200, actual_voltage=1193.167,
                               hashrate=1429.5, expected=1897.2, error=0.0207,
                               temp=52.878, vr_temp=64.528, vr_slope=0.483844,
                               power=31.941, input_mv=5179.687)
        probe = self.tick(tuner, recorded, 0)
        self.assertEqual(probe.point, OperatingPoint(930, 1205))
        self.assertFalse(tuner.rejected_pairs)

    def defer_for_operator_limit(self, tuner):
        # Keep exercising deferred episodes under an explicit, tighter limit.
        tuner.policy = replace(tuner.policy, max_vr_temperature_slope_c_per_min=0.1)
        warm = observation(vr_slope=0.5)
        deferred = self.tick(tuner, warm, 0)
        self.assertEqual(deferred.action, "deferred")
        self.assertIsNone(deferred.point)
        self.assertFalse(tuner.rejected_pairs)
        self.assertEqual(tuner.requested_window_kind(), "diagnostic")
        return warm

    def test_explicit_operator_limit_defers_without_pair_failure(self):
        tuner = controller()
        warm = self.defer_for_operator_limit(tuner)
        resumed = self.tick(tuner, replace(warm, vr_temp_slope_c_per_min=0), 60)
        self.assertEqual(resumed.point, OperatingPoint(895, 1180))
        self.assertEqual(tuner.active_trial["started_at_epoch"], BASE_TIME)

    def test_warming_cannot_defer_forever_or_learn_a_timing_failure(self):
        tuner = controller()
        warm = self.defer_for_operator_limit(tuner)
        expired = self.tick(tuner, warm, 1200)
        self.assertEqual(expired.action, "rollback_derate")
        self.assertFalse(tuner.rejected_pairs)

    def test_partial_noise_cannot_extend_five_rungs_or_25_mv(self):
        tuner = controller()
        result = self.tick(tuner, observation(voltage=1200), 0)
        attempts = []
        for count in range(1, 6):
            attempts.append(result.point.voltage_mv)
            result = self.tick(tuner, observation(voltage=result.point.voltage_mv,
                                                  hashrate=1350 + count * 10), count * 60)
        self.assertEqual(attempts, [1205, 1210, 1215, 1220, 1225])
        self.assertEqual(result.action, "rollback_derate")
        self.assertLessEqual(result.point.voltage_mv, 1200)

    def test_absolute_deadline_wins_even_with_progress(self):
        tuner = controller()
        self.tick(tuner, observation(), 0)
        result = self.tick(tuner, self.healthy(voltage=1180), 1200, 180)
        self.assertEqual(result.action, "rollback_derate")
        self.assertFalse(tuner.learned_floors)

    def test_short_or_overlapping_windows_never_qualify(self):
        tuner = controller()
        self.tick(tuner, observation(), 0)
        healthy = self.healthy(voltage=1180)
        for seconds in (60, 120, 180, 240, 300):
            self.tick(tuner, healthy, seconds)
        self.assertFalse(tuner.learned_floors)
        self.assertEqual(tuner.active_trial["confirmations"], 0)
        overlap = self.tick(tuner, healthy, 360, 180)
        self.assertEqual(overlap.action, "inconclusive")
        self.assertFalse(tuner.learned_floors)

    def test_recovery_requires_strong_domain_yield_and_no_collapsed_samples(self):
        candidates = [self.healthy(voltage=1180, expected=2100),
                      replace(self.healthy(voltage=1180), domain_min_max_ratio=0.79),
                      replace(self.healthy(voltage=1180), domain_near_zero_ratios=(0, 0, 0, 0.01)),
                      replace(self.healthy(voltage=1180), error_pct=float("nan")),
                      replace(self.healthy(voltage=1180), domain_hashrates_ghs=(450, 450, 450))]
        for candidate in candidates:
            with self.subTest(candidate=candidate):
                tuner = controller()
                self.tick(tuner, observation(), 0)
                result = self.tick(tuner, candidate, 180, 180)
                self.assertNotEqual(result.action, "qualified")
                self.assertFalse(tuner.learned_floors)
                self.assertEqual((tuner.active_trial or {}).get("confirmations", 0), 0)

    def test_missing_nan_telemetry_is_inconclusive_not_a_failed_pair(self):
        for changes in ({"actual_voltage_mv": float("nan")}, {"power_w": None},
                        {"asic_temp_c": float("nan")}, {"min_input_voltage_mv": None}):
            with self.subTest(changes=changes):
                tuner = controller()
                self.tick(tuner, observation(), 0)
                result = self.tick(tuner, replace(observation(voltage=1180), **changes), 60)
                self.assertEqual(result.action, "inconclusive")
                self.assertIsNone(result.point)
                self.assertFalse(tuner.rejected_pairs)

    def test_fault_containment_at_every_stage_never_increases_voltage(self):
        for stage in ("candidate", "qualifying", "deferred_start", "recovery_verify", "voltage_prepare", "reapproach"):
            for kind in ("fault", "regulator_off", "overtemperature", "undervoltage"):
                with self.subTest(stage=stage, kind=kind):
                    tuner = controller()
                    self.tick(tuner, observation(), 0)
                    tuner.active_trial["stage"] = stage
                    candidate = self.healthy(voltage=1180)
                    fields = {"fault": {"fault_active": True},
                              "regulator_off": {"actual_voltage_mv": 21},
                              "overtemperature": {"asic_temp_c": 65},
                              "undervoltage": {"min_input_voltage_mv": 4700}}[kind]
                    result = self.tick(tuner, replace(candidate, **fields), 60)
                    self.assertEqual(result.action, "safety_abort")
                    self.assertIsNone(result.point)
                    self.assertIsNone(tuner.active_trial)
                    self.assertFalse(tuner.learned_floors)
                    self.assertTrue(tuner.rejected_pairs["895:1180"]["hard_fault"])

    def test_current_warning_blocks_probe_and_hard_current_cancels_episode(self):
        from capabilities import OutputCurrentPolicy
        tuner = controller()
        tuner.output_current_policy = OutputCurrentPolicy()
        base = replace(observation(), output_current_max_a=23)
        self.tick(tuner, base, 0)
        unsafe = replace(observation(voltage=1180), output_current_max_a=27)
        result = self.tick(tuner, unsafe, 60)
        self.assertEqual(result.action, "safety_abort")
        self.assertIsNone(result.point)
        tuner = controller()
        tuner.output_current_policy = OutputCurrentPolicy()
        self.assertFalse(tuner.voltage_safety(replace(base, output_current_max_a=25))["eligible"])
        missing = self.tick(tuner, replace(base, output_current_max_a=None), 0)
        self.assertEqual(missing.action, "inconclusive")

    def test_once_only_voltage_first_reapproach_requires_verified_anchor(self):
        tuner = controller()
        self.tick(tuner, self.healthy(frequency=890, voltage=1190), 0, 180)
        self.tick(tuner, self.healthy(frequency=890, voltage=1190), 180, 180)
        result = self.tick(tuner, observation(), 360)
        for seconds in (420, 480, 540, 600, 660):
            result = self.tick(tuner, observation(voltage=result.point.voltage_mv), seconds)
        self.assertEqual(result.action, "recovery_reapproach")
        self.assertEqual(result.point, OperatingPoint(890, 1190))
        self.assertEqual(tuner.active_trial["reapproach_count"], 1)
        result = self.tick(tuner, self.healthy(frequency=890, voltage=1190), 840, 180)
        self.assertEqual(result.point, OperatingPoint(890, 1195))
        result = self.tick(tuner, self.healthy(frequency=890, voltage=1195), 900)
        self.assertEqual(result.point, OperatingPoint(890, 1200))
        result = self.tick(tuner, self.healthy(frequency=890, voltage=1200), 960)
        self.assertEqual(result.point, OperatingPoint(895, 1200))
        failed = self.tick(tuner, observation(voltage=1200), 1020)
        self.assertEqual(failed.action, "rollback_derate")
        self.assertIsNone(tuner.active_trial)
        self.assertNotEqual(self.tick(tuner, observation(), 1080).action, "voltage_probe")

    def test_restart_preserves_budgets_but_requires_fresh_qualification(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            tuner = controller(store_path=path)
            self.tick(tuner, observation(), 0)
            self.tick(tuner, self.healthy(voltage=1180), 180, 180)
            with patch("timing_margin.time.time", return_value=BASE_TIME + 200):
                restored = controller(store_path=path)
            self.assertEqual(restored.active_trial["confirmations"], 0)
            self.assertEqual(restored.active_trial["deadline_epoch"], BASE_TIME + 1200)
            self.assertEqual(restored.active_trial["attempted_voltages_mv"], [1180])
            result = self.tick(restored, observation(voltage=1200), 380, 180)
            self.assertEqual(result.action, "pass")
            self.assertIsNone(restored.active_trial)
            self.assertFalse(restored.learned_floors)

    def test_deferred_episode_survives_restart_and_cooling_change_invalidates_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            context = {"fingerprint": "same-fw", "cooling_profile": "fan-a"}
            tuner = controller(store_path=path, device_context=context)
            self.defer_for_operator_limit(tuner)
            restored = controller(store_path=path, device_context=context)
            self.assertEqual(restored.active_trial["stage"], "deferred_start")
            self.assertEqual(restored.active_trial["attempted_voltages_mv"], [])
            changed = controller(store_path=path, device_context={**context, "cooling_profile": "fan-b"})
            self.assertIsNone(changed.active_trial)
            self.assertFalse(changed.learned_floors)

    def test_external_action_clears_episode_and_derate_ownership(self):
        tuner = controller()
        self.tick(tuner, observation(), 0)
        tuner.derating = {"reason": "prior"}
        tuner.note_external_action(OperatingPoint(900, 1225), "operator adjustment")
        self.assertIsNone(tuner.active_trial)
        self.assertIsNone(tuner.derating)
        self.assertEqual(tuner.requested_window_kind(60), "qualification")

    def test_voltage_readback_must_advance_at_each_rung(self):
        tuner = controller()
        self.tick(tuner, observation(), 0)
        result = self.tick(tuner, observation(voltage=1180), 60)
        self.assertEqual(result.point.voltage_mv, 1185)
        stuck = self.tick(tuner, observation(voltage=1185, actual_voltage=1172), 120)
        self.assertEqual(stuck.action, "rollback_derate")
        self.assertFalse(tuner.rejected_pairs)
        self.assertFalse(tuner.learned_floors)

    def test_retry_stage_restart_preserves_once_only_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            tuner = controller(store_path=path)
            self.tick(tuner, observation(), 0)
            tuner.active_trial.update(stage="voltage_prepare", reapproach_count=1,
                                      target=OperatingPoint(890, 1195).as_dict(),
                                      candidate_point=OperatingPoint(895, 1200).as_dict(),
                                      retry_voltage_mv=1200, prepare_prior_actual_mv=1182,
                                      attempted_voltages_mv=[1180, 1185, 1190, 1195, 1200])
            tuner._persist()
            restored = controller(store_path=path)
            self.assertEqual(restored.active_trial["reapproach_count"], 1)
            self.assertEqual(restored.active_trial["stage"], "voltage_prepare")
            self.assertEqual(restored.active_trial["deadline_epoch"], BASE_TIME + 1200)

    def test_context_retirement_keeps_history_but_no_current_authority(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            tuner = controller(store_path=path, device_context={"fingerprint": "old"})
            tuner.learned_floors["895"] = {"frequency_mhz": 895, "voltage_mv": 1200,
                                            "expires_at_epoch": BASE_TIME + 3600}
            tuner._persist()
            changed = controller(store_path=path, device_context={"fingerprint": "new"})
            self.assertFalse(changed.learned_floors)
            self.assertEqual(changed.context_history[-1]["learned_floors"]["895"]["voltage_mv"], 1200)

    def test_legacy_weak_floors_are_history_not_new_qualification(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            tuner = controller(store_path=path)
            payload = tuner._state_payload()
            payload["version"] = 5
            payload["learned_floors"] = {"895": {"frequency_mhz": 895, "voltage_mv": 1180,
                                                   "expires_at_epoch": BASE_TIME + 3600}}
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            restored = controller(store_path=path)
            self.assertFalse(restored.learned_floors)
            self.assertEqual(len(restored.context_history), 1)

    def test_sample_deadline_expires_deferred_without_qualification_window(self):
        tuner = controller()
        self.defer_for_operator_limit(tuner)
        self.assertIsNone(tuner.poll_deadline(now=BASE_TIME + 1199))
        expired = tuner.poll_deadline(now=BASE_TIME + 1200, point=OperatingPoint(895, 1175))
        self.assertEqual(expired.point, OperatingPoint(890, 1175))
        self.assertFalse(tuner.rejected_pairs)
        self.assertIsNone(tuner.active_trial)
        self.assertTrue(expired.details["budget_expired"])
        review = tuner.review_candidate(self.healthy(frequency=890), OperatingPoint(895, 1175), now=BASE_TIME + 1201)
        self.assertFalse(review["allowed"])
        self.assertEqual(review["rejection"]["failures"], 0)
        self.assertIsNone(tuner.poll_deadline(now=BASE_TIME + 1205))

    def test_gamma_605_window_accepts_real_pll_choice_but_not_a_stale_clock(self):
        tuner = controller()
        tuner.output_current_policy = OutputCurrentPolicy()
        sample = replace(observation(frequency=605, hashrate=1230, expected=1234, domain_ratio=0.94, collapsed=()),
                         actual_frequency_mhz=606.25, output_current_max_a=13, output_current_a=12)
        self.assertFalse(tuner._inconclusive_telemetry(sample))
        self.assertTrue(tuner._recovery_healthy(sample, tuner._signals(sample)))
        for value in (600, 603.75, 610):
            self.assertTrue(tuner._inconclusive_telemetry(replace(sample, actual_frequency_mhz=value)))

    def test_default_balanced_domain_probe_completes_full_aba_inside_budget(self):
        tuner = controller(TimingMarginPolicy.from_config(get_default_config()))
        elapsed = 0
        point = OperatingPoint(895, 1175)
        confirmations = []
        actions = []
        for index in range(15):
            duration, kind = tuner.requested_window_seconds(), tuner.requested_window_kind()
            if index:
                elapsed += duration
            sample = replace(
                observation(voltage=point.voltage_mv, hashrate=1750,
                            error=1.6 if point.voltage_mv == 1175 else 0.08, domain_ratio=0.94, collapsed=()),
                window_kind=kind, window_duration_seconds=duration, sample_count=duration // 5,
            )
            self.assertIsNone(tuner.poll_deadline(now=BASE_TIME + elapsed, point=point))
            decision = self.tick(tuner, sample, elapsed, duration)
            if kind == "qualification":
                self.assertGreaterEqual(duration, 180)
                confirmations.append(point.voltage_mv)
            if decision.action != "hold":
                actions.append(decision.action)
            if decision.action == "qualified":
                break
            if decision.point and decision.point != point:
                point = decision.point
                tuner.note_timing_action_applied(point)
                elapsed += 25
        self.assertEqual(actions, ["voltage_probe", "return_to_baseline", "restore_candidate", "qualified"])
        self.assertEqual(confirmations, [1175, 1180, 1180, 1175, 1180])
        self.assertLess(elapsed, 1200)
        self.assertEqual(tuner.minimum_voltage_for_frequency(895), 1180)

    def test_interrupted_probe_commits_lower_point_across_restart_without_blame(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            tuner = controller(store_path=path)
            decision = self.tick(tuner, observation(), 0)
            self.assertEqual(decision.point, OperatingPoint(895, 1180))
            reference = dict(frequency=895, coreVoltage=1180, actualFrequency=895, coreVoltageActual=1172)
            tuner.interrupt_trial("outage", decision.point, now=BASE_TIME + 100, reference=reference)
            restored = controller(store_path=path)
            self.assertEqual(restored.pending_rollback, OperatingPoint(890, 1175))
            self.assertEqual(restored.rollback_reference, reference)
            self.assertIsNone(restored.active_trial)
            self.assertFalse(restored.rejected_pairs)
            self.assertFalse(restored.learned_floors)

    def test_unpowered_reading_never_replaces_an_energized_rollback_reference(self):
        powered = dict(frequency=895, coreVoltage=1180, actualFrequency=895, coreVoltageActual=1172)
        off = dict(frequency=890, coreVoltage=1175, actualFrequency=50, coreVoltageActual=21)
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            tuner = controller(store_path=path)
            tuner.require_reduction(OperatingPoint(890, 1175), reference=powered)
            tuner.require_reduction(OperatingPoint(850, 1175), reference=off)
            restored = controller(store_path=path)
            self.assertEqual(restored.pending_rollback, OperatingPoint(850, 1175))
            self.assertEqual(restored.rollback_reference, powered)
            # A newer energized reading still replaces the older one.
            newer = dict(powered, frequency=850, actualFrequency=850)
            restored.require_reduction(OperatingPoint(845, 1175), reference=newer)
            self.assertEqual(restored.rollback_reference, newer)

    def test_only_an_unpowered_reading_is_kept_so_that_full_proof_is_still_required(self):
        off = dict(frequency=890, coreVoltage=1175, actualFrequency=50, coreVoltageActual=21)
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            controller(store_path=path).require_reduction(OperatingPoint(850, 1175), reference=off)
            self.assertEqual(controller(store_path=path).rollback_reference, off)

    def test_budget_expirations_back_off_across_restart_without_hardware_quarantine(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            tuner = controller(store_path=path)
            self.defer_for_operator_limit(tuner)
            for index, expected in enumerate((300, 1200)):
                when = BASE_TIME + 1200 + 1800 * index
                if index:
                    tuner.active_trial = dict(started_at_epoch=when - 1200,
                                              origin=OperatingPoint(895, 1175).as_dict())
                decision = tuner.poll_deadline(now=when, point=OperatingPoint(895, 1175))
                tuner.confirm_rollback(decision.point)
                tuner = controller(store_path=path)
                self.assertFalse(tuner.rejected_pairs)
                cooldown = tuner.episode_cooldowns["895:1175"]
                self.assertAlmostEqual(cooldown["cooldown_until_epoch"] - when, expected)
                self.assertEqual(cooldown["failures"], 0)

    def test_only_measured_board_cooling_can_reconsider_a_failed_pair(self):
        tuner = controller()
        rejected = dict(asic_temp_c=55, vr_temp_c=65, outdoor_temperature_c=28)
        for t, vr in ((55, 65), (65, 75), (40, 65), (55, 50)):
            self.assertFalse(tuner._environment_changed(rejected, observation(temp=t, vr_temp=vr, outdoor=-20)))
        self.assertTrue(tuner._environment_changed(rejected, observation(temp=40, vr_temp=50, outdoor=30)))

    def test_bridge_accelerates_only_outside_nearby_cooldowns_and_floors(self):
        tuner = controller()
        tuner.episode_cooldowns["895:1175"] = {
            "point": OperatingPoint(895, 1175).as_dict(), "cooldown_until_epoch": BASE_TIME + 300}
        self.assertTrue(tuner.bridge_clear(OperatingPoint(850, 1175), 25, BASE_TIME))
        self.assertFalse(tuner.bridge_clear(OperatingPoint(870, 1175), 25, BASE_TIME))
        tuner.learned_floors["875"] = dict(frequency_mhz=875, voltage_mv=1180, expires_at_epoch=BASE_TIME + 800)
        self.assertFalse(tuner.bridge_clear(OperatingPoint(850, 1175), 25, BASE_TIME))
        self.assertTrue(tuner.bridge_clear(OperatingPoint(850, 1180), 25, BASE_TIME))

    def test_deadline_rollback_survives_restart_until_verified(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            tuner = controller(store_path=path)
            self.defer_for_operator_limit(tuner)
            expired = tuner.poll_deadline(now=BASE_TIME + 1200, point=OperatingPoint(895, 1175))
            restored = controller(store_path=path)
            self.assertEqual(restored.pending_rollback, expired.point)
            restored.require_reduction(OperatingPoint(885, 1180))
            self.assertEqual(restored.pending_rollback, OperatingPoint(885, 1175))
            with self.assertRaises(ValueError):
                restored.confirm_rollback(expired.point)
            restored.confirm_rollback(OperatingPoint(885, 1175))
            self.assertIsNone(controller(store_path=path).pending_rollback)

    def test_six_regular_60_second_windows_can_verify_recovery_anchor(self):
        tuner = controller()
        for seconds in range(0, 300, 60):
            self.tick(tuner, self.healthy(frequency=890), seconds)
        self.assertIsNone(tuner.last_healthy)
        self.tick(tuner, self.healthy(frequency=890), 300)
        self.assertEqual(tuner.last_healthy["point"], OperatingPoint(890, 1175).as_dict())

    def test_current_policy_change_invalidates_prior_episode_context(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            context = {"fingerprint": "same-fw", "current_warning_a": 25, "current_hard_limit_a": 27}
            tuner = controller(store_path=path, device_context=context)
            self.tick(tuner, observation(), 0)
            changed = controller(store_path=path, device_context={**context, "current_warning_a": 24})
            self.assertIsNone(changed.active_trial)
            self.assertEqual(len(changed.context_history), 1)

    def test_restart_after_deadline_cannot_renew_voltage_ladder(self):
        for restart_offset in (1201, 90000):
            with self.subTest(restart_offset=restart_offset), tempfile.TemporaryDirectory() as directory:
                path = os.path.join(directory, "timing.json")
                tuner = controller(store_path=path)
                result = self.tick(tuner, observation(voltage=1200), 0)
                for seconds in (60, 120, 180, 240):
                    result = self.tick(tuner, observation(voltage=result.point.voltage_mv), seconds)
                self.assertEqual(result.point, OperatingPoint(895, 1225))
                with patch("timing_margin.time.time", return_value=BASE_TIME + restart_offset):
                    restored = controller(store_path=path)
                self.assertIsNotNone(restored.active_trial)
                self.assertEqual(restored.active_trial["deadline_epoch"], BASE_TIME + 1200)
                self.assertEqual(restored.active_trial["attempted_voltages_mv"], [1205, 1210, 1215, 1220, 1225])
                expired = self.tick(restored, observation(voltage=1225), restart_offset)
                self.assertEqual(expired.action, "rollback_derate")
                self.assertEqual(expired.point, OperatingPoint(890, 1200))
                self.assertTrue(expired.details["budget_expired"])
                self.assertFalse(restored.rejected_pairs)
                self.assertIsNone(restored.active_trial)
                self.assertTrue(restored._pair_rejected(OperatingPoint(895, 1225),
                                                       observation(voltage=1225),
                                                       BASE_TIME + restart_offset + 1))
                self.assertTrue(restored._pair_rejected(OperatingPoint(895, 1200),
                                                       observation(voltage=1225),
                                                       BASE_TIME + restart_offset + 1))

    def test_restart_after_deferred_deadline_preserves_lower_load_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            tuner = controller(store_path=path)
            self.defer_for_operator_limit(tuner)
            with patch("timing_margin.time.time", return_value=BASE_TIME + 1201):
                restored = controller(store_path=path)
            self.assertEqual(restored.active_trial["stage"], "deferred_start")
            expired = restored.poll_deadline(now=BASE_TIME + 1201, point=OperatingPoint(895, 1175))
            self.assertEqual(expired.point, OperatingPoint(890, 1175))
            self.assertFalse(restored.rejected_pairs)
            self.assertEqual(restored.episode_cooldowns["895:1175"]["failures"], 0)


class ExtendedDomainRecoveryTests(unittest.TestCase):
    """Replay a threshold response at real polling, settle and qualification intervals."""

    def tuner(self, path="", monitored=True, **overrides):
        config = get_default_config()
        config.update(hypertune_timing_domain_max_boost_mv=50,
                      hypertune_timing_max_episode_voltage_steps=10,
                      hypertune_timing_max_episode_seconds=1800)
        config.update(overrides)
        return controller(TimingMarginPolicy.from_config(config), store_path=path,
                          output_current_policy=OutputCurrentPolicy() if monitored else None)

    def read(self, tuner, point, elapsed, healthy=False, **changes):
        duration = tuner.requested_window_seconds()
        domains = (420., 410., 420., 410.) if healthy else (420., 0., 428., 421.)
        obs = observation(point.frequency_mhz, point.voltage_mv, hashrate=sum(domains),
                          expected=point.frequency_mhz * 2.04, temp=36, vr_temp=35, power=26,
                          error=.38 if healthy else 0, domain_ratio=.96 if healthy else 0,
                          collapsed=() if healthy else (1,))
        obs = replace(obs, output_current_a=17., output_current_max_a=17.5,
                      window_kind=tuner.requested_window_kind(), window_duration_seconds=duration,
                      domain_hashrates_ghs=domains, domain_p10_hashrates_ghs=domains,
                      domain_near_zero_ratios=tuple(float(d == 0) for d in domains),
                      sample_count=duration // 5)
        result = tuner.observe(replace(obs, **changes), active_mode=True, can_adjust=True,
                               now=BASE_TIME + elapsed, window_seconds=duration)
        if result.point:
            tuner.note_timing_action_applied(result.point)
        return result

    def climb(self, tuner, steps, origin=1180):
        p = OperatingPoint(830, origin)
        for i in range(steps):
            result = self.read(tuner, p, 90 * i)
            self.assertEqual(result.action, "voltage_probe")
            self.assertEqual(result.point, OperatingPoint(830, origin + 5 * (i + 1)))
            p = result.point
        return p

    def test_recovers_at_1225_from_live_and_stock_origins_without_shortening_qualification(self):
        for start in (1175, 1180, 1185):
            with self.subTest(start=start):
                tuner = self.tuner()
                steps = (1225 - start) // 5
                p = self.climb(tuner, steps, start)
                elapsed = steps * 90
                self.assertEqual(p.voltage_mv, 1225)
                self.assertEqual(self.read(tuner, p, elapsed, True).action, "hold")
                self.assertEqual(tuner.active_trial["confirmations"], 0)
                self.assertEqual(tuner.requested_window_seconds(), 180)
                self.assertEqual(self.read(tuner, p, elapsed + 180, True).action, "hold")
                self.assertFalse(tuner.learned_floors)
                self.assertEqual(self.read(tuner, p, elapsed + 360, True).action, "qualified")
                floor = tuner.learned_floors["830"]
                self.assertEqual(floor["voltage_mv"], 1225)
                self.assertEqual(floor["qualification_seconds"], 360)
                self.assertTrue(floor["provisional"])

    def test_early_recovery_stops_before_1225(self):
        tuner = self.tuner()
        p = self.climb(tuner, 6)
        self.assertEqual(p.voltage_mv, 1210)
        for t in (540, 720, 900):
            self.assertIsNone(self.read(tuner, p, t, True).point)
        self.assertEqual(tuner.minimum_voltage_for_frequency(830), 1210)

    def test_no_response_returns_to_original_voltage_after_ten_steps(self):
        tuner = self.tuner()
        p = self.climb(tuner, 10)
        result = self.read(tuner, p, 900)
        self.assertEqual(result.action, "rollback_derate")
        self.assertEqual(result.point, OperatingPoint(825, 1180))
        self.assertIsNone(tuner.active_trial)
        self.assertFalse(tuner.learned_floors)

    def test_extended_steps_require_opt_in_and_a_current_policy(self):
        for tuner in (self.tuner(monitored=False), self.tuner(hypertune_timing_domain_max_boost_mv=0)):
            limits = tuner.status()["domain_limits"]
            self.assertEqual(limits, dict(max_steps=5, max_boost_mv=25, max_seconds=1200))
            point = self.climb(tuner, 5)
            self.assertEqual(self.read(tuner, point, 450).action, "rollback_derate")

    def test_hardware_and_operator_limits_remain_independent(self):
        for cap, opts, steps in ((1215, {}, 7), (1340, {"hypertune_timing_domain_max_boost_mv": 34}, 6),
                                 (1340, {"hypertune_timing_max_episode_voltage_steps": 8}, 8)):
            with self.subTest(cap=cap, opts=opts):
                tuner = self.tuner(**opts)
                tuner.max_voltage = cap
                p = self.climb(tuner, steps)
                self.assertEqual(self.read(tuner, p, steps * 90).action, "rollback_derate")

    def test_rung_nine_blocked_by_safety_cooldown_or_bad_readback(self):
        cases = ({"output_current_max_a": 24.9}, {"output_current_max_a": 27},
                 {"output_current_max_a": None}, {"actual_voltage_mv": 1207},
                 {"asic_temp_c": 63}, {"vr_temp_c": 87}, {"power_w": 43},
                 {"min_input_voltage_mv": 4600}, {"fault_active": True},
                 {"mining_paused": True}, {"vr_temp_slope_c_per_min": 1.2},
                 {"domain_hashrates_ghs": None}, {})
        for changes in cases:
            with self.subTest(changes=changes):
                tuner = self.tuner()
                p = self.climb(tuner, 8)
                if not changes:
                    tuner.rejected_pairs["830:1225"] = dict(rejected_at_epoch=BASE_TIME,
                                                           cooldown_until_epoch=BASE_TIME + 3600, hard_fault=True)
                result = self.read(tuner, p, 720, **changes)
                self.assertIn(result.action, {"rollback_derate", "safety_abort", "inconclusive"})
                self.assertTrue(result.point is None or result.point.voltage_mv <= 1180)
                self.assertFalse(tuner.learned_floors)

    def test_same_episode_retries_once_and_qualifies_in_time_including_settling(self):
        for extended in (False, True):
            with self.subTest(extended=extended):
                tuner = self.tuner() if extended else controller(output_current_policy=OutputCurrentPolicy())
                anchor = OperatingPoint(825, 1180)
                for at in (-360, -180):
                    self.read(tuner, anchor, at, True)
                steps = 10 if extended else 5
                p = self.climb(tuner, steps)
                elapsed = steps * 90
                deadline = tuner.active_trial["deadline_epoch"]
                recovery = self.read(tuner, p, elapsed)
                self.assertEqual(recovery.action, "recovery_reapproach")
                self.assertEqual(recovery.point, OperatingPoint(825, p.voltage_mv))
                self.assertEqual(tuner.requested_window_seconds(), 180)
                retry = self.read(tuner, recovery.point, elapsed + 210, True)
                self.assertEqual(retry.point, p)
                self.assertEqual(tuner.active_trial["deadline_epoch"], deadline)
                self.assertEqual(self.read(tuner, p, elapsed + 300, True).action, "hold")
                self.assertEqual(self.read(tuner, p, elapsed + 480, True).action, "hold")
                self.assertEqual(self.read(tuner, p, elapsed + 660, True).action, "qualified")
                self.assertLess(BASE_TIME + elapsed + 660, deadline)

    def test_short_budget_or_unhealthy_anchor_cannot_authorize_another_climb(self):
        for budget in (1200, 1800):
            tuner = self.tuner(hypertune_timing_max_episode_seconds=budget)
            for at in (-360, -180):
                self.read(tuner, OperatingPoint(825, 1180), at, True)
            p = self.climb(tuner, 10)
            result = self.read(tuner, p, 900)
            if budget == 1800:
                self.assertEqual(result.action, "recovery_reapproach")
                result = self.read(tuner, result.point, 1110)
            self.assertEqual(result.action, "rollback_derate")
            self.assertIsNone(tuner.active_trial)

    def test_longer_budget_never_authorizes_upward_voltage_after_twenty_minutes(self):
        tuner = self.tuner()
        p = self.climb(tuner, 7)
        result = tuner.poll_deadline(now=BASE_TIME + 1200, point=p)
        self.assertEqual(result.point, OperatingPoint(825, 1180))
        self.assertTrue(result.details["budget_expired"])
        self.assertFalse(tuner.rejected_pairs)

    def test_qualification_timeout_still_absolute(self):
        tuner = self.tuner()
        p = self.climb(tuner, 10)
        self.read(tuner, p, 900, True)
        self.assertIsNone(tuner.poll_deadline(now=BASE_TIME + 1799, point=p))
        self.assertEqual(tuner.poll_deadline(now=BASE_TIME + 1800, point=p).action, "rollback_derate")

    def test_restart_retains_attempts_and_shrinking_limits_force_a_reduction(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            tuner = self.tuner(path)
            p = self.climb(tuner, 8)
            restored = self.tuner(path)
            self.assertEqual(restored.active_trial["attempted_voltages_mv"], list(range(1185, 1221, 5)))
            self.assertEqual(restored.active_trial["deadline_epoch"], BASE_TIME + 1800)
            self.assertEqual(self.read(restored, p, 720).point, OperatingPoint(830, 1225))
            tightened = self.tuner(path, hypertune_timing_domain_max_boost_mv=25)
            result = tightened.poll_deadline(now=BASE_TIME + 721, point=OperatingPoint(830, 1225))
            self.assertEqual(result.point, OperatingPoint(825, 1180))

    def test_restart_cannot_expand_a_smaller_inflight_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            old = self.tuner(path, hypertune_timing_domain_max_boost_mv=30)
            p = self.climb(old, 6)
            restored = self.tuner(path)
            self.assertEqual(self.read(restored, p, 540).action, "rollback_derate")

    def test_error_probe_retains_shorter_budget_and_original_boost(self):
        tuner = self.tuner()
        self.read(tuner, OperatingPoint(825, 1180), 0, True, error_pct=1.4)
        self.assertEqual(tuner.active_trial["kind"], "error_recovery")
        self.assertEqual(tuner.policy.max_probe_boost_mv, 25)
        self.assertEqual(tuner.active_trial["deadline_epoch"], BASE_TIME + 1200)


class TimingMarginDiagnosisTests(unittest.TestCase):
    def test_voltage_probe_settles_before_strict_multi_window_thermal_gate(self):
        policy = TimingMarginPolicy(
            max_temperature_slope_c_per_min=0.05,
            settling_windows=2,
            confirmation_windows=1,
            aba_verification_enabled=False,
        )
        tuner = controller(policy)
        probe = tuner.observe(
            observation(),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(probe.point, OperatingPoint(895, 1180))

        candidate = dict(
            voltage=1180,
            actual_voltage=1172,
            hashrate=1750.0,
            error=0.1,
            domain_ratio=0.94,
            collapsed=(),
            fan=96.0,
        )
        first = tuner.observe(
            observation(**candidate, temp=54.0, temp_slope=0.4),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 180.0,
        )
        second = tuner.observe(
            observation(**candidate, temp=54.5, temp_slope=0.3),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 360.0,
        )
        regression_warmup = tuner.observe(
            observation(**candidate, temp=54.8, temp_slope=0.2),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 540.0,
        )
        qualified = tuner.observe(
            observation(**candidate, temp=54.8, temp_slope=0.0),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 720.0,
        )

        self.assertEqual(first.action, "deferred")
        self.assertEqual(second.action, "deferred")
        self.assertEqual(regression_warmup.action, "deferred")
        self.assertEqual(qualified.action, "hold")
        qualified = tuner.observe(observation(**candidate, temp=54.8, temp_slope=0.0),
                                  active_mode=True, can_adjust=True, now=BASE_TIME + 900.0)
        self.assertEqual(qualified.action, "qualified")
        floor = tuner.status()["learned_voltage_floors"][0]
        self.assertEqual(floor["voltage_mv"], 1180)
        self.assertGreaterEqual(len(floor["thermal_history"]), 2)

    def test_settling_never_suppresses_hard_temperature_headroom_gate(self):
        tuner = controller(
            TimingMarginPolicy(
                settling_windows=2,
                confirmation_windows=1,
            )
        )
        tuner.observe(
            observation(fan=96.0),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )

        decision = tuner.observe(
            observation(
                voltage=1180,
                actual_voltage=1172,
                hashrate=1750.0,
                error=0.1,
                domain_ratio=0.94,
                collapsed=(),
                fan=96.0,
                temp=60.0,
                temp_slope=0.1,
            ),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 180.0,
        )

        self.assertEqual(decision.action, "rollback_derate")
        self.assertIn("ASIC requires 6.0C headroom", decision.reason)

    def test_timing_floor_requires_a_b_a_return_and_candidate_restore(self):
        tuner = controller(
            TimingMarginPolicy(
                settling_windows=0,
                confirmation_windows=1,
                aba_verification_enabled=True,
            )
        )
        tuner.observe(
            observation(hashrate=1750, error=2.0, domain_ratio=0.94, collapsed=()),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        repaired = observation(
            voltage=1180,
            actual_voltage=1172,
            hashrate=1750.0,
            error=0.1,
            domain_ratio=0.94,
            collapsed=(),
        )

        return_to_a = tuner.observe(
            repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 180.0,
        )
        self.assertEqual(return_to_a.action, "return_to_baseline")
        self.assertEqual(return_to_a.point, OperatingPoint(895, 1175))

        restore_b = tuner.observe(
            observation(hashrate=1750, error=2.0, domain_ratio=0.94, collapsed=()),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 360.0,
        )
        self.assertEqual(restore_b.action, "restore_candidate")
        self.assertEqual(restore_b.point, OperatingPoint(895, 1180))

        qualified = tuner.observe(
            repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 540.0,
        )
        self.assertEqual(qualified.action, "qualified")
        self.assertTrue(
            tuner.status()["learned_voltage_floors"][0]["aba_verified"]
        )

    def test_a_b_a_rejects_candidate_when_original_symptom_does_not_return(self):
        tuner = controller(
            TimingMarginPolicy(
                settling_windows=0,
                confirmation_windows=1,
                aba_verification_enabled=True,
            )
        )
        tuner.observe(
            observation(hashrate=1750, error=2.0, domain_ratio=0.94, collapsed=()),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        repaired = observation(
            voltage=1180,
            actual_voltage=1172,
            hashrate=1750.0,
            error=0.1,
            domain_ratio=0.94,
            collapsed=(),
        )
        tuner.observe(
            repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 180.0,
        )

        inconclusive = tuner.observe(
            observation(
                hashrate=1750.0,
                error=0.1,
                domain_ratio=0.94,
                collapsed=(),
            ),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 360.0,
        )

        self.assertEqual(inconclusive.action, "aba_inconclusive")
        self.assertEqual(tuner.status()["learned_voltage_floors"], [])
        self.assertIn("did not reproduce", inconclusive.reason)

    def test_rejected_pair_uses_exponential_cooldown_and_frontier_handoff(self):
        policy = TimingMarginPolicy(
            retry_cooldown_seconds=3600,
            retry_max_cooldown_seconds=86400,
            retry_backoff_multiplier=4.0,
            bridge_handoff_failures=2,
        )
        tuner = controller(policy)
        blocked = OperatingPoint(940, 1200)
        live = observation(
            frequency=935,
            voltage=1200,
            actual_voltage=1193,
            hashrate=1840,
            expected=1907,
            error=0.5,
            domain_ratio=0.95,
            collapsed=(),
        )
        tuner._reject(blocked, live, "first", BASE_TIME)
        first = dict(tuner.rejected_pairs["940:1200"])
        tuner._reject(blocked, live, "second", BASE_TIME + 10)
        second = dict(tuner.rejected_pairs["940:1200"])

        self.assertEqual(first["cooldown_seconds"], 3600)
        self.assertEqual(second["cooldown_seconds"], 14400)
        frontier = tuner.lock_bridge_frontier(
            live.point,
            blocked,
            live,
            "repeated failure",
            now=BASE_TIME + 10,
        )
        self.assertIsNotNone(frontier)
        self.assertEqual(frontier["failures"], 2)
        self.assertEqual(
            tuner.active_bridge_frontier(live)["champion"],
            live.point.as_dict(),
        )

    def test_firmware_context_change_isolates_persisted_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            original = controller(
                store_path=path,
                device_context={"fingerprint": "firmware-a"},
            )
            original.observe(
                observation(),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME,
            )
            self.assertGreater(original.status()["evidence_points"], 0)

            changed = controller(
                store_path=path,
                device_context={"fingerprint": "firmware-b"},
            )

            self.assertEqual(changed.status()["evidence_points"], 0)
            self.assertIn(
                "firmware/capability context changed",
                changed.status()["persistence_warning"],
            )

    def test_legacy_state_is_immediately_bound_to_verified_context(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            original = controller(store_path=path)
            original.observe(
                observation(),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME,
            )
            with open(path, "r", encoding="utf-8") as handle:
                legacy_payload = json.load(handle)
            legacy_payload.pop("device_context", None)
            legacy_payload["version"] = 2
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(legacy_payload, handle)

            restored = controller(
                store_path=path,
                device_context={"fingerprint": "verified-firmware"},
            )

            self.assertGreater(restored.status()["evidence_points"], 0)
            self.assertIsNone(restored.status()["persistence_warning"])
            with open(path, "r", encoding="utf-8") as handle:
                rebound = json.load(handle)
            self.assertEqual(rebound["version"], TimingMarginController.STATE_VERSION)
            self.assertEqual(
                rebound["device_context"]["fingerprint"],
                "verified-firmware",
            )

    def test_pre_settling_rejections_cannot_lock_new_policy_frontier(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            original = controller(store_path=path)
            original.observe(
                observation(),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME,
            )
            original.observe(
                observation(
                    voltage=1180,
                    actual_voltage=1172,
                    temp_slope=0.3,
                ),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME + 180.0,
            )
            with open(path, "r", encoding="utf-8") as handle:
                legacy = json.load(handle)
            legacy["version"] = 4
            for rejected in legacy["rejected_pairs"].values():
                rejected.pop("rejection_policy_version", None)
            legacy["bridge_frontier"] = {
                "champion": {
                    "frequency_mhz": 890,
                    "voltage_mv": 1175,
                },
                "blocked_candidate": {
                    "frequency_mhz": 895,
                    "voltage_mv": 1175,
                },
                "failures": 3,
            }
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(legacy, handle)

            restored = controller(store_path=path)

            self.assertEqual(restored.status()["rejected_pairs"], [])
            self.assertIsNone(restored.status()["bridge_frontier"])
            with open(path, "r", encoding="utf-8") as handle:
                migrated = json.load(handle)
            self.assertEqual(migrated["version"], TimingMarginController.STATE_VERSION)
            self.assertTrue(
                all(
                    item["failures"] == 0
                    and item["superseded_failures"] >= 1
                    for item in migrated["rejected_pairs"].values()
                )
            )

    def test_near_zero_domain_justifies_same_frequency_voltage_probe(self):
        tuner = controller()
        decision = tuner.observe(
            observation(),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertTrue(decision.handled)
        self.assertEqual(decision.action, "voltage_probe")
        self.assertEqual(decision.point, OperatingPoint(895, 1180))
        self.assertIn("frequency is held constant", decision.reason)

    def test_high_errors_with_balanced_domains_justify_voltage_probe(self):
        tuner = controller()
        decision = tuner.observe(
            observation(
                frequency=900,
                hashrate=1700.0,
                expected=1836.0,
                error=4.5,
                domain_ratio=0.92,
                collapsed=(),
            ),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(decision.point, OperatingPoint(900, 1180))
        self.assertEqual(decision.action, "voltage_probe")

    def test_voltage_is_never_added_without_independent_headroom(self):
        tuner = controller()
        decision = tuner.observe(
            observation(fan=96.0, temp=60.0),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(decision.action, "frequency_derate")
        self.assertEqual(decision.point, OperatingPoint(890, 1175))
        self.assertIn("ASIC requires 6.0C headroom", decision.reason)
        rejected_points = {
            (
                item["point"]["frequency_mhz"],
                item["point"]["voltage_mv"],
            )
            for item in tuner.status()["rejected_pairs"]
        }
        self.assertIn((895, 1175), rejected_points)

    def test_high_fan_duty_uses_small_probe_when_direct_headroom_is_healthy(self):
        policy = TimingMarginPolicy(
            voltage_step_mv=20,
            cooling_pressure_voltage_step_mv=5,
        )
        tuner = controller(policy)

        decision = tuner.observe(
            observation(fan=96.0),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )

        self.assertEqual(decision.action, "voltage_probe")
        self.assertEqual(decision.point, OperatingPoint(895, 1180))
        pressure = decision.details["voltage_safety"]["cooling_pressure"]
        self.assertTrue(pressure["active"])
        self.assertEqual(pressure["voltage_step_mv"], 5)

    def test_high_fan_duty_requires_healthy_tachometer(self):
        tuner = controller()
        decision = tuner.observe(
            observation(fan=99.0, fan_rpm=0.0),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )

        self.assertEqual(decision.action, "frequency_derate")
        self.assertIn("healthy fan tachometer", decision.reason)

    def test_cooling_pressure_power_gate_is_95_percent_of_hard_limit(self):
        tuner = controller()
        allowed = tuner.observe(
            observation(fan=96.0, power=41.7),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(allowed.action, "voltage_probe")
        self.assertEqual(
            allowed.details["voltage_safety"]["effective_limits"][
                "max_power_fraction"
            ],
            0.95,
        )

        blocked_tuner = controller()
        blocked = blocked_tuner.observe(
            observation(fan=96.0, power=41.9),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(blocked.action, "frequency_derate")
        self.assertIn("95% of limit", blocked.reason)

    def test_probe_that_loses_headroom_cools_down_origin_and_target(self):
        tuner = controller()
        probe = tuner.observe(
            observation(),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(probe.point, OperatingPoint(895, 1180))

        rollback = tuner.observe(
            observation(
                voltage=1180,
                actual_voltage=1172,
                fan=99.0,
                temp=60.0,
            ),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 200.0,
        )
        self.assertEqual(rollback.action, "rollback_derate")
        self.assertEqual(rollback.point, OperatingPoint(890, 1175))
        rejected_points = {
            (
                item["point"]["frequency_mhz"],
                item["point"]["voltage_mv"],
            )
            for item in tuner.status()["rejected_pairs"]
        }
        self.assertEqual(
            rejected_points,
            {(895, 1175), (895, 1180)},
        )

    def test_legacy_derating_state_recovers_missing_origin_cooldown(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "timing.json")
            tuner = controller(store_path=path)
            tuner.observe(
                observation(),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME - 200.0,
            )
            tuner.observe(
                observation(
                    voltage=1180,
                    actual_voltage=1172,
                    fan=99.0,
                    temp=60.0,
                ),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME,
            )
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            payload["derating"].pop("origin_point", None)
            payload["rejected_pairs"].pop("895:1175", None)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)

            restored = controller(store_path=path)
            rejected_points = {
                (
                    item["point"]["frequency_mhz"],
                    item["point"]["voltage_mv"],
                )
                for item in restored.status()["rejected_pairs"]
            }
            self.assertEqual(
                rejected_points,
                {(895, 1175), (895, 1180)},
            )
            self.assertEqual(
                restored.status()["derating"]["origin_point"],
                OperatingPoint(895, 1175).as_dict(),
            )

    def test_domain_recovery_requires_repeated_qualified_windows(self):
        tuner = controller()
        first = tuner.observe(
            observation(),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(first.point, OperatingPoint(895, 1180))

        repaired = observation(
            voltage=1180,
            actual_voltage=1172,
            hashrate=1750.0,
            error=0.1,
            domain_ratio=0.94,
            collapsed=(),
        )
        confirming = tuner.observe(
            repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 200.0,
        )
        self.assertEqual(confirming.action, "hold")
        self.assertEqual(tuner.status()["phase"], "voltage_confirm")

        qualified = tuner.observe(
            repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 400.0,
        )
        self.assertEqual(qualified.action, "qualified")
        self.assertEqual(
            tuner.minimum_voltage_for_frequency(900, BASE_TIME + 400.0),
            1180,
        )
        self.assertEqual(
            tuner.status()["learned_voltage_floors"][0]["voltage_mv"], 1180
        )

    def test_cooling_pressure_adds_a_probe_confirmation_window(self):
        tuner = controller()
        first = tuner.observe(
            observation(fan=96.0),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(first.point, OperatingPoint(895, 1180))

        repaired = observation(
            voltage=1180,
            actual_voltage=1172,
            hashrate=1750.0,
            error=0.1,
            domain_ratio=0.94,
            collapsed=(),
            fan=96.0,
        )
        first_confirmation = tuner.observe(
            repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 200.0,
        )
        second_confirmation = tuner.observe(
            repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 400.0,
        )
        qualified = tuner.observe(
            repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 600.0,
        )

        self.assertEqual(first_confirmation.action, "hold")
        self.assertEqual(second_confirmation.action, "hold")
        self.assertEqual(qualified.action, "qualified")

    def test_requested_voltage_must_change_actual_vcore_before_qualification(self):
        policy = TimingMarginPolicy(
            max_no_improvement_steps=0,
            confirmation_windows=1,
        )
        tuner = controller(policy)
        tuner.observe(
            observation(),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        apparently_repaired = observation(
            voltage=1180,
            actual_voltage=1167,
            hashrate=1750.0,
            error=0.1,
            domain_ratio=0.95,
            collapsed=(),
        )
        decision = tuner.observe(
            apparently_repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 200.0,
        )
        self.assertEqual(decision.action, "rollback_derate")
        self.assertEqual(decision.point, OperatingPoint(890, 1175))
        comparison = decision.details["comparison"]
        self.assertFalse(comparison["actual_voltage_change_verified"])

    def test_ineffective_probe_rolls_back_and_blacklists_pair(self):
        policy = TimingMarginPolicy(
            max_episode_voltage_steps=1,
            max_no_improvement_steps=0,
            confirmation_windows=1,
            retry_cooldown_seconds=3600,
        )
        tuner = controller(policy)
        tuner.observe(
            observation(),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        failed = observation(
            voltage=1180,
            actual_voltage=1172,
            hashrate=1340.0,
            error=0.0,
            domain_ratio=0.0,
            collapsed=(3,),
        )
        decision = tuner.observe(
            failed,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 200.0,
        )
        self.assertEqual(decision.action, "rollback_derate")
        self.assertEqual(decision.point, OperatingPoint(890, 1175))
        self.assertTrue(tuner.status()["rejected_pairs"])

    def test_learned_floor_and_evidence_survive_restart(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "timing.json")
            policy = TimingMarginPolicy(confirmation_windows=1)
            first = controller(policy, path)
            first.observe(
                observation(),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME,
            )
            first.observe(
                observation(
                    voltage=1180,
                    actual_voltage=1172,
                    hashrate=1750.0,
                    error=0.1,
                    domain_ratio=0.95,
                    collapsed=(),
                ),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME + 200.0,
            )
            first.observe(
                observation(voltage=1180, actual_voltage=1172, hashrate=1750.0,
                            error=0.1, domain_ratio=0.95, collapsed=()),
                active_mode=True, can_adjust=True, now=BASE_TIME + 400.0,
            )

            restored = controller(policy, path)
            self.assertEqual(
                restored.minimum_voltage_for_frequency(
                    1000, BASE_TIME + 500.0
                ),
                1180,
            )
            self.assertGreater(restored.status()["evidence_points"], 0)

    def test_in_progress_voltage_trial_survives_controller_restart(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "timing.json")
            policy = TimingMarginPolicy(confirmation_windows=1)
            first = controller(policy, path)
            probe = first.observe(
                observation(),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME,
            )
            self.assertEqual(probe.point, OperatingPoint(895, 1180))

            restored = TimingMarginController(
                policy,
                min_frequency=575,
                max_frequency=1200,
                min_voltage=1175,
                max_voltage=1340,
                frequency_step_mhz=5,
                max_temperature_c=65.0,
                max_power_w=44.0,
                max_vr_temperature_c=89.0,
                max_error_pct=1.0,
                initial_point=OperatingPoint(895, 1180),
                store_path=path,
            )
            self.assertIsNotNone(restored.status()["active_trial"])
            qualified = restored.observe(
                observation(
                    voltage=1180,
                    actual_voltage=1172,
                    hashrate=1750.0,
                    error=0.1,
                    domain_ratio=0.95,
                    collapsed=(),
                ),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME + 200.0,
            )
            self.assertEqual(qualified.action, "hold")
            qualified = restored.observe(
                observation(voltage=1180, actual_voltage=1172, hashrate=1750.0,
                            error=0.1, domain_ratio=0.95, collapsed=()),
                active_mode=True, can_adjust=True, now=BASE_TIME + 400.0,
            )
            self.assertEqual(qualified.action, "qualified")
            self.assertEqual(
                restored.minimum_voltage_for_frequency(
                    900, BASE_TIME + 200.0
                ),
                1180,
            )

    def test_candidate_guard_prepares_learned_floor_before_frequency_change(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "timing.json")
            policy = TimingMarginPolicy(confirmation_windows=1)
            tuner = controller(policy, path)
            tuner.observe(
                observation(),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME,
            )
            healthy = observation(
                voltage=1180,
                actual_voltage=1172,
                hashrate=1750.0,
                error=0.1,
                domain_ratio=0.95,
                collapsed=(),
            )
            tuner.observe(
                healthy,
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME + 200.0,
            )
            tuner.observe(healthy, active_mode=True, can_adjust=True, now=BASE_TIME + 400.0)
            lower_voltage_current = observation(
                frequency=890,
                voltage=1175,
                actual_voltage=1167,
                hashrate=1720.0,
                expected=1815.0,
                error=0.1,
                domain_ratio=0.90,
                collapsed=(),
            )
            review = tuner.review_candidate(
                lower_voltage_current,
                OperatingPoint(900, 1175),
                now=BASE_TIME + 400.0,
            )
            self.assertTrue(review["allowed"])
            self.assertTrue(review["redirected"])
            self.assertEqual(review["point"], OperatingPoint(890, 1180))

    def test_external_cooling_prepares_learned_floor_one_rung_at_a_time(self):
        tuner = controller(TimingMarginPolicy(fan_telemetry_enabled=False))
        tuner.learned_floors["900"] = {
            "frequency_mhz": 900, "voltage_mv": 1200, "expires_at_epoch": BASE_TIME + 600,
        }
        live = observation(hashrate=1800, domain_ratio=0.96, collapsed=(), fan=None, fan_rpm=None)
        review = tuner.review_candidate(live, OperatingPoint(900, 1175), now=BASE_TIME)
        self.assertTrue(review["redirected"])
        self.assertEqual(review["point"], OperatingPoint(895, 1180))

    def test_live_high_fan_point_incrementally_prepares_learned_floor(self):
        tuner = controller()
        tuner.learned_floors["885"] = {
            "frequency_mhz": 885,
            "voltage_mv": 1190,
            "qualified_at_epoch": BASE_TIME - 100.0,
            "expires_at_epoch": BASE_TIME + 3600.0,
        }
        live = observation(
            frequency=880,
            voltage=1175,
            actual_voltage=1167,
            hashrate=1770.87,
            expected=1819.0,
            error=0.35,
            domain_ratio=0.949,
            collapsed=(),
            fan=99.645,
            fan_rpm=11000.0,
            power=29.014,
            temp=57.691,
            vr_temp=69.0,
            temp_slope=-0.004757,
            vr_slope=0.0,
            outdoor=28.6,
        )

        review = tuner.review_candidate(
            live,
            OperatingPoint(885, 1175),
            now=BASE_TIME,
        )

        self.assertTrue(review["allowed"])
        self.assertTrue(review["redirected"])
        self.assertEqual(review["point"], OperatingPoint(880, 1180))
        self.assertTrue(review["safety"]["cooling_pressure"]["active"])
        self.assertTrue(review["safety"]["eligible"])

    def test_failed_pair_cooldown_prevents_the_old_frequency_oscillation(self):
        policy = TimingMarginPolicy(
            max_episode_voltage_steps=1,
            max_no_improvement_steps=0,
            confirmation_windows=1,
            retry_cooldown_seconds=3600,
        )
        tuner = controller(policy)
        first = tuner.observe(
            observation(frequency=895, voltage=1175),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(first.point, OperatingPoint(895, 1180))

        failed = tuner.observe(
            observation(
                frequency=895,
                voltage=1180,
                actual_voltage=1172,
                hashrate=1340.0,
                domain_ratio=0.0,
                collapsed=(3,),
            ),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 200.0,
        )
        self.assertEqual(failed.point, OperatingPoint(890, 1175))

        tuner.observe(
            observation(
                frequency=890,
                voltage=1175,
                hashrate=1720.0,
                expected=1815.0,
                error=0.1,
                domain_ratio=0.92,
                collapsed=(),
            ),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 400.0,
        )
        review = tuner.review_candidate(
            observation(
                frequency=890,
                voltage=1175,
                hashrate=1720.0,
                expected=1815.0,
                error=0.1,
                domain_ratio=0.92,
                collapsed=(),
            ),
            OperatingPoint(895, 1175),
            now=BASE_TIME + 500.0,
        )
        self.assertFalse(review["allowed"])
        self.assertIn("cooling down", review["reason"])


if __name__ == "__main__":
    unittest.main()
