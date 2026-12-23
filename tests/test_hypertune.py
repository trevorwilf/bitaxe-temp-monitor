import json
import os
import tempfile
import unittest
from unittest.mock import patch

from capabilities import OutputCurrentPolicy
from hypertune import (
    CommissioningController,
    HypertuneController,
    OperatingPoint,
    OptimizerPolicy,
    QualifiedProfileStore,
    TrialRole,
    TunePhase,
    TuningObservation,
)


def observation(
    point,
    hashrate,
    *,
    error=0.01,
    power=35.0,
    efficiency=None,
    fan=60.0,
    actual_frequency=None,
    actual_voltage=None,
    temp_slope=0.0,
    vr_slope=0.0,
    temp=55.0,
    vr_temp=70.0,
    fan_rpm=7000.0,
    mad=1.0,
    sample_count=None,
):
    if efficiency is None:
        efficiency = power * 1000.0 / hashrate
    return TuningObservation(
        point=point,
        mean_hashrate_ghs=hashrate,
        median_hashrate_ghs=hashrate,
        p10_hashrate_ghs=hashrate - 2,
        hashrate_mad_ghs=mad,
        sample_count=sample_count,
        actual_frequency_mhz=(
            point.frequency_mhz
            if actual_frequency is None
            else actual_frequency
        ),
        actual_voltage_mv=(
            point.voltage_mv if actual_voltage is None else actual_voltage
        ),
        expected_hashrate_ghs=point.frequency_mhz * 2,
        error_pct=error,
        power_w=power,
        joules_per_th=efficiency,
        asic_temp_c=temp,
        vr_temp_c=vr_temp,
        asic_temp_slope_c_per_min=temp_slope,
        vr_temp_slope_c_per_min=vr_slope,
        min_input_voltage_mv=5000.0,
        fan_speed_pct=fan,
        fan_rpm=fan_rpm,
        domain_spread_ratio=0.05,
    )


def controller(
    *,
    coarse=10,
    minimum=5,
    confirmations=1,
    qualification=2,
    efficiency=True,
    store_path=None,
    max_voltage=1300,
    voltage_floor_by_frequency=None,
    climb_budget=0,
    output_current_policy=None,
):
    policy = OptimizerPolicy(
        min_frequency_step_mhz=minimum,
        coarse_frequency_step_mhz=coarse,
        voltage_step_mv=5,
        challenger_confirmations=confirmations,
        qualification_windows=qualification,
        noise_floor_pct=0.5,
        efficiency_enabled=efficiency,
        max_voltage_climb_mv=climb_budget,
    )
    return HypertuneController(
        policy,
        min_frequency=900,
        max_frequency=1100,
        min_voltage=1100,
        max_voltage=max_voltage,
        max_temperature=70,
        max_power=50,
        max_vr_temperature=90,
        max_error_pct=1.0,
        initial_point=OperatingPoint(1000, 1200),
        store_path=store_path,
        voltage_floor_by_frequency=voltage_floor_by_frequency,
        output_current_policy=output_current_policy,
    )


class CurrentEvidenceTests(unittest.TestCase):
    def sample(self, **values):
        sample = observation(OperatingPoint(1000, 1200), 2000)
        sample.output_current_a = 23.0
        sample.output_current_p95_a = 23.5
        sample.output_current_max_a = 24.0
        sample.output_current_slope_a_per_min = 0.02
        for key, value in values.items():
            setattr(sample, key, value)
        return sample

    def test_current_contract_is_optional_and_nonfinite_serializes_as_unknown(self):
        legacy = observation(OperatingPoint(1000, 1200), 2000).as_dict()
        self.assertIsNone(legacy["output_current_a"])
        self.assertIsNone(legacy["window_duration_seconds"])
        self.assertEqual(legacy["window_kind"], "qualification")
        sample = self.sample(output_current_a=float("nan"), output_current_max_a=float("inf"))
        sample.window_duration_seconds = 90
        sample.window_kind = "diagnostic"
        encoded = sample.as_dict()
        self.assertIsNone(encoded["output_current_a"])
        self.assertIsNone(encoded["output_current_max_a"])
        self.assertEqual(encoded["output_current_p95_a"], 23.5)
        self.assertEqual(encoded["window_duration_seconds"], 90)
        self.assertEqual(encoded["window_kind"], "diagnostic")
        json.dumps(encoded, allow_nan=False)

    def test_current_headroom_checks_mean_and_peaks_at_warning_boundary(self):
        tune = controller(output_current_policy=OutputCurrentPolicy())
        self.assertTrue(tune.preflight(self.sample())["eligible"])
        for field in ("output_current_a", "output_current_p95_a", "output_current_max_a"):
            with self.subTest(field=field):
                sample = self.sample(**{field: 25.0})
                for voltage in (False, True):
                    result = tune.preflight(sample, for_voltage=voltage)
                    self.assertIn("output_current_headroom", result["failed_gates"])
                decision = tune.observe(sample, can_optimize=True)
                self.assertFalse(decision.changed)
                self.assertEqual(tune.profiles, {})

    def test_missing_invalid_current_blocks_only_known_current_policy(self):
        tune = controller(output_current_policy=OutputCurrentPolicy())
        for value in (None, -0.5, float("nan"), float("inf"), True):
            with self.subTest(value=value):
                sample = self.sample(output_current_a=value)
                self.assertIn("output_current_available", tune.preflight(sample)["failed_gates"])
                self.assertFalse(tune.observe(sample, can_optimize=True).changed)
        self.assertTrue(controller().preflight(self.sample(output_current_a=None))["eligible"])
        invalid_peak = self.sample(output_current_max_a=float("nan"))
        self.assertIn("output_current_available", tune.preflight(invalid_peak)["failed_gates"])
        invalid_slope = self.sample(output_current_slope_a_per_min=float("inf"))
        self.assertIn("output_current_available", tune.preflight(invalid_slope)["failed_gates"])

    def test_current_pressure_prevents_upward_aba_return(self):
        tune = controller(output_current_policy=OutputCurrentPolicy())
        tune.phase = TunePhase.MAXIMIZE
        tune.role = TrialRole.CHALLENGER
        tune.challenger = OperatingPoint(990, 1200)
        sample = self.sample(output_current_max_a=27)
        sample.point = tune.challenger
        decision = tune.observe(sample, can_optimize=True)
        self.assertFalse(decision.changed)
        self.assertIn("output_current_hard_limit", tune.last_preflight["failed_gates"])

    def test_diagnostic_window_never_qualifies_profiles_or_commissioning(self):
        tune = controller(output_current_policy=OutputCurrentPolicy())
        sample = self.sample(window_kind="diagnostic", window_duration_seconds=90)
        self.assertFalse(tune.observe(sample, can_optimize=True).changed)
        self.assertFalse(tune.observe_only(sample).changed)
        self.assertFalse(tune.resume_hardened_maximum(sample, reason="test").changed)
        self.assertEqual(tune.profiles, {})
        self.assertIn("qualification_window", tune.preflight(sample)["failed_gates"])
        commission = CommissioningController(tune, sample.point, minimum_frequency=900)
        self.assertFalse(commission.observe(sample, can_optimize=True).changed)
        self.assertEqual(commission.baseline_windows, 0)

    def test_commissioning_and_hardened_resume_require_current_headroom(self):
        tune = controller(output_current_policy=OutputCurrentPolicy())
        sample = self.sample(output_current_max_a=25)
        commission = CommissioningController(tune, sample.point, minimum_frequency=1000,
                                             maximum_frequency=1100, baseline_windows=1)
        self.assertFalse(commission.observe(sample, can_optimize=True).changed)
        self.assertEqual(commission.baseline_windows, 0)
        self.assertFalse(tune.resume_hardened_maximum(sample, reason="test").changed)
        self.assertIsNone(tune.maximum_champion)


class FrontierSearchTests(unittest.TestCase):
    def test_reachable_frontier_below_desired_minimum_enters_hardened_soak(self):
        policy = OptimizerPolicy(
            min_frequency_step_mhz=5,
            coarse_frequency_step_mhz=25,
            voltage_step_mv=5,
            challenger_confirmations=1,
            qualification_windows=1,
            efficiency_enabled=True,
            maximum_soak_enabled=True,
            maximum_soak_require_restart_qualification=True,
        )
        tune = HypertuneController(
            policy,
            min_frequency=1000,
            max_frequency=1200,
            min_voltage=1175,
            max_voltage=1340,
            max_temperature=65,
            max_power=44,
            max_vr_temperature=89,
            max_error_pct=1.0,
            initial_point=OperatingPoint(935, 1200),
        )
        live = observation(
            OperatingPoint(935, 1200),
            1840,
            error=0.5,
            power=31,
            temp=55,
            vr_temp=69,
        )

        adopted = tune.adopt_reachable_frontier(
            live,
            blocked_candidate=OperatingPoint(940, 1200),
            reason="two bounded failures",
            failure_count=2,
        )

        self.assertEqual(tune.phase, TunePhase.MAX_CONFIRM)
        self.assertIn("below the desired search range", adopted.reason)
        qualified = tune.observe(live, can_optimize=True)
        self.assertEqual(tune.phase, TunePhase.MAXIMUM_SOAK)
        self.assertEqual(tune.maximum_champion, OperatingPoint(935, 1200))
        self.assertIn("parking", qualified.reason)

        released = tune.release_maximum_soak(
            "restart-qualified hardened profile"
        )
        self.assertEqual(tune.phase, TunePhase.EFFICIENCY)
        self.assertIn("non-inferiority floor", released.reason)

    def test_durable_maximum_resumes_hardening_after_controller_restart(self):
        policy = OptimizerPolicy(
            qualification_windows=2,
            efficiency_enabled=True,
            maximum_soak_enabled=True,
            maximum_soak_require_restart_qualification=True,
        )
        point = OperatingPoint(940, 1205)
        tune = HypertuneController(
            policy,
            min_frequency=900,
            max_frequency=1200,
            min_voltage=1175,
            max_voltage=1340,
            max_temperature=65,
            max_power=44,
            max_vr_temperature=89,
            max_error_pct=1.0,
            initial_point=point,
        )
        live = observation(point, 1900, power=32, temp=54, vr_temp=68)

        resumed = tune.resume_hardened_maximum(
            live,
            reason="current durable maximum qualification",
        )

        self.assertEqual(tune.phase, TunePhase.MAXIMUM_SOAK)
        self.assertEqual(tune.maximum_champion, point)
        self.assertEqual(tune.champion, point)
        self.assertGreater(tune.hashrate_floor_ghs, 0)
        self.assertIn("controller restart", resumed.reason)

    def test_cooling_pressure_power_gate_uses_ninety_five_percent(self):
        tune = controller()
        point = OperatingPoint(1000, 1200)

        below_boundary = tune.preflight(
            observation(point, 2000, fan=96.0, power=47.4)
        )
        above_boundary = tune.preflight(
            observation(point, 2000, fan=96.0, power=47.6)
        )

        self.assertTrue(below_boundary["eligible"])
        self.assertEqual(
            below_boundary["effective_limits"]["max_power_fraction"],
            0.95,
        )
        self.assertFalse(above_boundary["eligible"])
        self.assertIn("power_guardband", above_boundary["failed_gates"])

    def test_cooling_pressure_clamps_frequency_step_and_adds_confirmation(self):
        tune = controller(coarse=20, confirmations=1)
        champion = OperatingPoint(1000, 1200)
        challenger = OperatingPoint(1005, 1200)

        first = tune.observe(
            observation(champion, 2000, fan=96.0),
            can_optimize=True,
        )
        self.assertEqual(first.point, challenger)
        self.assertEqual(
            first.details["cooling_pressure"]["frequency_step_mhz"],
            5,
        )

        tune.observe(
            observation(challenger, 2025, fan=96.0),
            can_optimize=True,
        )
        repeat = tune.observe(
            observation(champion, 2000, fan=96.0),
            can_optimize=True,
        )
        self.assertEqual(repeat.point, challenger)
        self.assertEqual(tune.champion, champion)
        self.assertEqual(tune.pending_required_wins, 2)

        tune.observe(
            observation(challenger, 2026, fan=96.0),
            can_optimize=True,
        )
        promoted = tune.observe(
            observation(champion, 2001, fan=96.0),
            can_optimize=True,
        )
        self.assertEqual(promoted.point, challenger)
        self.assertEqual(tune.champion, challenger)

    def test_positive_frequency_challenger_is_promoted_after_aba(self):
        tune = controller(coarse=10)
        champion = OperatingPoint(1000, 1200)

        decision = tune.observe(
            observation(champion, 2000), can_optimize=True
        )
        challenger = OperatingPoint(1010, 1200)
        self.assertEqual(decision.point, challenger)
        self.assertEqual(decision.role, TrialRole.CHALLENGER)

        decision = tune.observe(
            observation(challenger, 2030), can_optimize=True
        )
        self.assertEqual(decision.point, champion)
        self.assertEqual(decision.role, TrialRole.RETURN)

        decision = tune.observe(
            observation(champion, 2001), can_optimize=True
        )
        self.assertEqual(decision.point, challenger)
        self.assertEqual(tune.champion, challenger)
        self.assertIn("promoted", decision.reason)

    def test_challenger_must_win_repeated_independent_trials(self):
        tune = controller(coarse=5, confirmations=2)
        champion = OperatingPoint(1000, 1200)
        challenger = OperatingPoint(1005, 1200)

        tune.observe(observation(champion, 2000), can_optimize=True)
        tune.observe(observation(challenger, 2025), can_optimize=True)
        repeat = tune.observe(observation(champion, 2000), can_optimize=True)

        self.assertEqual(repeat.point, challenger)
        self.assertEqual(tune.champion, champion)
        self.assertEqual(tune.pending_wins, 1)

        tune.observe(observation(challenger, 2026), can_optimize=True)
        promoted = tune.observe(observation(champion, 2001), can_optimize=True)
        self.assertEqual(promoted.point, challenger)
        self.assertEqual(tune.champion, challenger)

    def test_negative_marginal_gain_shrinks_step_and_then_tests_lower_neighbor(self):
        tune = controller(coarse=20, minimum=5)
        champion = OperatingPoint(1000, 1200)

        first = tune.observe(observation(champion, 2000), can_optimize=True)
        self.assertEqual(first.point, OperatingPoint(1020, 1200))

        tune.observe(observation(first.point, 1980), can_optimize=True)
        second = tune.observe(observation(champion, 2000), can_optimize=True)
        self.assertEqual(second.point, OperatingPoint(1010, 1200))

        tune.observe(observation(second.point, 1990), can_optimize=True)
        third = tune.observe(observation(champion, 2000), can_optimize=True)
        self.assertEqual(third.point, OperatingPoint(1005, 1200))

        tune.observe(observation(third.point, 1995), can_optimize=True)
        lower = tune.observe(observation(champion, 2000), can_optimize=True)
        self.assertEqual(lower.point, OperatingPoint(995, 1200))

    def test_lower_frequency_can_become_the_throughput_champion(self):
        tune = controller(coarse=5, minimum=5)
        champion = OperatingPoint(1000, 1200)
        upper = tune.observe(observation(champion, 2000), can_optimize=True).point
        tune.observe(observation(upper, 1980), can_optimize=True)
        lower = tune.observe(observation(champion, 2000), can_optimize=True).point
        self.assertEqual(lower, OperatingPoint(995, 1200))

        tune.observe(observation(lower, 2025), can_optimize=True)
        promoted = tune.observe(observation(champion, 2000), can_optimize=True)

        self.assertEqual(promoted.point, lower)
        self.assertEqual(tune.champion, lower)

    def test_actual_pll_duplicate_is_rejected_even_if_hash_is_lucky(self):
        tune = controller(coarse=5)
        champion = OperatingPoint(1000, 1200)
        challenger = tune.observe(
            observation(champion, 2000), can_optimize=True
        ).point
        tune.observe(
            observation(
                challenger,
                2050,
                actual_frequency=1000,
            ),
            can_optimize=True,
        )
        decision = tune.observe(
            observation(champion, 2000, actual_frequency=1000),
            can_optimize=True,
        )

        self.assertNotEqual(tune.champion, challenger)
        self.assertIn("actual operating point", decision.reason)

    def test_unsafe_challenger_returns_directly_to_champion_and_is_rejected(self):
        tune = controller(coarse=5)
        champion = OperatingPoint(1000, 1200)
        challenger = tune.observe(
            observation(champion, 2000), can_optimize=True
        ).point

        rollback = tune.observe(
            observation(challenger, 2020, error=2.0), can_optimize=True
        )
        self.assertEqual(rollback.point, champion)
        self.assertEqual(rollback.role, TrialRole.RETURN)

        decision = tune.observe(
            observation(champion, 2000), can_optimize=True
        )
        self.assertEqual(tune.champion, champion)
        self.assertIn("error", decision.reason)

    def test_target_is_a_cap_but_frontier_can_finish_below_it(self):
        tune = controller(coarse=5, qualification=1, efficiency=False)
        champion = OperatingPoint(1000, 1200)
        upper = tune.observe(
            observation(champion, 2000),
            can_optimize=True,
            target_hashrate_cap=2400,
        ).point
        tune.observe(observation(upper, 1980), can_optimize=True)
        lower = tune.observe(
            observation(champion, 2000),
            can_optimize=True,
            target_hashrate_cap=2400,
        ).point
        tune.observe(observation(lower, 1985), can_optimize=True)
        bracketed = tune.observe(
            observation(champion, 2000, error=0.0),
            can_optimize=True,
            target_hashrate_cap=2400,
        )
        if bracketed.point is not None:
            tune.observe(
                observation(bracketed.point, 1900, error=0.0),
                can_optimize=True,
                target_hashrate_cap=2400,
            )
            bracketed = tune.observe(
                observation(champion, 2000, error=0.0),
                can_optimize=True,
                target_hashrate_cap=2400,
            )

        self.assertEqual(tune.phase, TunePhase.MAX_CONFIRM)
        self.assertIsNone(bracketed.point)
        confirmed = tune.observe(
            observation(champion, 2000),
            can_optimize=True,
            target_hashrate_cap=2400,
        )
        self.assertEqual(tune.phase, TunePhase.HOLD)
        self.assertIn("qualified", confirmed.reason)

    def test_safe_tier_voltage_floor_is_applied_to_frequency_probe(self):
        tune = controller(
            coarse=5,
            voltage_floor_by_frequency=[(1005, 1210)],
        )
        champion = OperatingPoint(1000, 1200)

        decision = tune.observe(observation(champion, 2000), can_optimize=True)

        self.assertEqual(decision.point, OperatingPoint(1005, 1210))

    def test_frequency_probe_never_exceeds_configured_voltage_ceiling(self):
        tune = controller(
            coarse=5,
            max_voltage=1205,
            voltage_floor_by_frequency=[(1005, 1210)],
            efficiency=False,
        )
        champion = OperatingPoint(1000, 1200)

        decision = tune.observe(
            observation(champion, 2000, error=0.0), can_optimize=True
        )

        self.assertNotEqual(decision.point, OperatingPoint(1005, 1210))
        self.assertLessEqual(
            decision.point.voltage_mv if decision.point else 1205,
            1205,
        )


class VoltageAndEfficiencyTests(unittest.TestCase):
    def test_domain_and_error_instability_are_evidence_not_voltage_safety_gates(self):
        tune = controller(coarse=5, qualification=1)
        point = OperatingPoint(1000, 1200)
        unstable = observation(point, 1500, error=4.0)
        unstable.domain_spread_ratio = 1.0
        unstable.domain_min_max_ratio = 0.0
        unstable.collapsed_domain_indexes = (3,)

        ordinary = tune.preflight(unstable)
        voltage_diagnostic = tune.preflight(unstable, for_voltage=True)

        self.assertFalse(ordinary["eligible"])
        self.assertIn("error_limit", ordinary["failed_gates"])
        self.assertIn("domain_balance", ordinary["failed_gates"])
        self.assertTrue(voltage_diagnostic["eligible"])

    def _bracket_frequency(
        self,
        tune,
        champion,
        *,
        error=0.1,
        fan=60,
        complete_voltage_probe=False,
        voltage_probe_hashrate=1900,
    ):
        upper = tune.observe(
            observation(champion, 2000, error=error, fan=fan),
            can_optimize=True,
        ).point
        tune.observe(
            observation(upper, 1980, error=0.3, fan=fan),
            can_optimize=True,
        )
        lower = tune.observe(
            observation(champion, 2000, error=error, fan=fan),
            can_optimize=True,
        ).point
        tune.observe(
            observation(lower, 1985, error=error, fan=fan),
            can_optimize=True,
        )
        decision = tune.observe(
            observation(champion, 2000, error=error, fan=fan),
            can_optimize=True,
        )
        if complete_voltage_probe and decision.point is not None:
            tune.observe(
                observation(
                    decision.point, voltage_probe_hashrate, error=error, fan=fan
                ),
                can_optimize=True,
            )
            decision = tune.observe(
                observation(champion, 2000, error=error, fan=fan),
                can_optimize=True,
            )
        return decision

    def test_voltage_probe_requires_diagnosis_and_direct_cooling_headroom(self):
        tune = controller(coarse=5, qualification=1)
        champion = OperatingPoint(1000, 1200)

        decision = self._bracket_frequency(tune, champion, error=0.1, fan=60)
        self.assertEqual(decision.point, OperatingPoint(1000, 1205))
        self.assertIn("support a voltage probe", decision.reason)

        saturated = controller(coarse=5, qualification=1, efficiency=False)
        decision = self._bracket_frequency(
            saturated, champion, error=0.1, fan=100
        )
        self.assertEqual(decision.point, OperatingPoint(1000, 1205))
        self.assertTrue(
            decision.details["cooling_pressure"]["active"]
        )

        rising = controller(coarse=5, qualification=1, efficiency=False)
        first = rising.observe(
            observation(champion, 2000, error=0.1, fan=100),
            can_optimize=True,
        )
        self.assertEqual(first.point, OperatingPoint(1005, 1200))
        rollback = rising.observe(
            observation(
                first.point,
                1980,
                error=0.3,
                fan=100,
                temp_slope=0.10,
            ),
            can_optimize=True,
        )
        self.assertEqual(rollback.point, champion)

        fan_unknown = controller(coarse=5, qualification=1, efficiency=False)
        decision = self._bracket_frequency(
            fan_unknown,
            champion,
            error=0.1,
            fan=None,
        )
        self.assertIsNone(decision.point)
        self.assertEqual(fan_unknown.phase, TunePhase.MAX_CONFIRM)

    def test_hash_equivalent_voltage_step_bridges_and_keeps_climbing(self):
        tune = controller(coarse=5, qualification=1, efficiency=False)
        origin = OperatingPoint(1000, 1200)

        probe = self._bracket_frequency(tune, origin, error=0.1)
        self.assertEqual(probe.point, OperatingPoint(1000, 1205))

        # Hash-equivalent voltage step: kept as a bridge, not rejected.
        tune.observe(observation(probe.point, 2000, error=0.0), can_optimize=True)
        bridged = tune.observe(observation(origin, 2000, error=0.0), can_optimize=True)
        self.assertEqual(bridged.point, OperatingPoint(1000, 1205))
        self.assertIn("hash-equivalent", bridged.reason)
        self.assertEqual(tune.champion, OperatingPoint(1000, 1205))
        self.assertTrue(tune.status()["voltage_climb"]["active"])
        self.assertEqual(tune.status()["voltage_climb"]["origin"], origin.as_dict())

        # The bridge re-probes the coarse frequency step at the new voltage
        # and skips the pointless lower neighbour.
        upper = tune.observe(observation(tune.champion, 2000, error=0.0), can_optimize=True)
        self.assertEqual(upper.point, OperatingPoint(1005, 1205))
        tune.observe(observation(upper.point, 2000, error=0.0), can_optimize=True)

        # No frequency gain yet: climb another voltage step with no timing
        # diagnosis required (error is 0.0 here) and no step halving.
        climb = tune.observe(observation(tune.champion, 2000, error=0.0), can_optimize=True)
        self.assertEqual(climb.point, OperatingPoint(1000, 1210))
        self.assertIn("voltage climb", climb.reason)
        tune.observe(observation(climb.point, 2000, error=0.0), can_optimize=True)
        tune.observe(observation(tune.champion, 2000, error=0.0), can_optimize=True)
        self.assertEqual(tune.champion, OperatingPoint(1000, 1210))
        self.assertEqual(tune.status()["voltage_climb"]["climbed_mv"], 10)

        # The extra voltage finally unlocks the frequency step: promoted, and
        # the climb is over with no rollback.
        upper = tune.observe(observation(tune.champion, 2000, error=0.0), can_optimize=True)
        self.assertEqual(upper.point, OperatingPoint(1005, 1210))
        tune.observe(observation(upper.point, 2100, error=0.0), can_optimize=True)
        promoted = tune.observe(observation(tune.champion, 2000, error=0.0), can_optimize=True)
        self.assertEqual(promoted.point, OperatingPoint(1005, 1210))
        self.assertEqual(tune.champion, OperatingPoint(1005, 1210))
        self.assertFalse(tune.status()["voltage_climb"]["active"])
        self.assertEqual(tune.phase, TunePhase.MAXIMIZE)

    def test_voltage_climb_rolls_back_to_origin_at_budget_without_gain(self):
        tune = controller(coarse=5, qualification=1, efficiency=False, climb_budget=10)
        origin = OperatingPoint(1000, 1200)
        probe = self._bracket_frequency(tune, origin, error=0.1)
        self.assertEqual(probe.point, OperatingPoint(1000, 1205))

        for voltage in (1205, 1210):
            tune.observe(observation(OperatingPoint(1000, voltage), 2000), can_optimize=True)
            tune.observe(observation(tune.champion, 2000), can_optimize=True)
            self.assertEqual(tune.champion, OperatingPoint(1000, voltage))
            upper = tune.observe(observation(tune.champion, 2000), can_optimize=True)
            self.assertEqual(upper.point, OperatingPoint(1005, voltage))
            tune.observe(observation(upper.point, 2000), can_optimize=True)
            decision = tune.observe(observation(tune.champion, 2000), can_optimize=True)

        self.assertEqual(decision.point, origin)
        self.assertIn("rolling back the +10 mV voltage climb", decision.reason)
        self.assertIn("ceiling reached", decision.reason)
        self.assertEqual(tune.champion, origin)
        self.assertEqual(tune.phase, TunePhase.MAX_CONFIRM)
        self.assertFalse(tune.status()["voltage_climb"]["active"])

    def test_voltage_climb_stops_when_frequency_step_hits_a_safety_gate(self):
        tune = controller(coarse=5, qualification=1, efficiency=False)
        origin = OperatingPoint(1000, 1200)
        probe = self._bracket_frequency(tune, origin, error=0.1)
        tune.observe(observation(probe.point, 2000), can_optimize=True)
        tune.observe(observation(origin, 2000), can_optimize=True)
        self.assertEqual(tune.champion, OperatingPoint(1000, 1205))

        upper = tune.observe(observation(tune.champion, 2000), can_optimize=True)
        self.assertEqual(upper.point, OperatingPoint(1005, 1205))
        # The higher frequency runs the VR into its guardband: more voltage
        # cannot help, so the climb ends and rolls back instead of continuing.
        tune.observe(observation(upper.point, 2050, vr_temp=89.5), can_optimize=True)
        decision = tune.observe(observation(tune.champion, 2000), can_optimize=True)

        self.assertEqual(decision.point, origin)
        self.assertIn("rolling back", decision.reason)
        self.assertEqual(tune.champion, origin)
        self.assertEqual(tune.phase, TunePhase.MAX_CONFIRM)

    def test_voltage_climb_ends_when_a_step_loses_hashrate(self):
        tune = controller(coarse=5, qualification=1, efficiency=False)
        origin = OperatingPoint(1000, 1200)
        probe = self._bracket_frequency(tune, origin, error=0.1)
        tune.observe(observation(probe.point, 2000), can_optimize=True)
        tune.observe(observation(origin, 2000), can_optimize=True)
        upper = tune.observe(observation(tune.champion, 2000), can_optimize=True)
        tune.observe(observation(upper.point, 2000), can_optimize=True)
        climb = tune.observe(observation(tune.champion, 2000), can_optimize=True)
        self.assertEqual(climb.point, OperatingPoint(1000, 1210))

        tune.observe(observation(climb.point, 1900), can_optimize=True)
        decision = tune.observe(observation(tune.champion, 2000), can_optimize=True)

        self.assertEqual(decision.point, origin)
        self.assertIn("rolling back the +5 mV voltage climb", decision.reason)
        self.assertEqual(tune.phase, TunePhase.MAX_CONFIRM)

    def test_voltage_climb_budget_is_read_from_config(self):
        self.assertEqual(OptimizerPolicy.from_config({}).max_voltage_climb_mv, 0)
        self.assertEqual(
            OptimizerPolicy.from_config(
                {"hypertune_max_voltage_climb_mv": 30}
            ).max_voltage_climb_mv,
            30,
        )
        self.assertEqual(
            OptimizerPolicy.from_config(
                {"hypertune_max_voltage_climb_mv": -5}
            ).max_voltage_climb_mv,
            0,
        )

    def test_flat_upward_frontier_justifies_voltage_probe_without_error_evidence(self):
        tune = controller(coarse=5, qualification=1, efficiency=False)
        champion = OperatingPoint(1000, 1200)
        upper = tune.observe(observation(champion, 2000, error=0.0), can_optimize=True).point
        self.assertEqual(upper, OperatingPoint(1005, 1200))
        # The higher clock hashes no faster and shows no error: the frontier is
        # voltage-limited, which is reason enough to probe voltage.
        tune.observe(observation(upper, 2000, error=0.0), can_optimize=True)
        lower = tune.observe(observation(champion, 2000, error=0.0), can_optimize=True).point
        self.assertEqual(lower, OperatingPoint(995, 1200))
        tune.observe(observation(lower, 1990, error=0.0), can_optimize=True)
        decision = tune.observe(observation(champion, 2000, error=0.0), can_optimize=True)

        self.assertEqual(decision.point, OperatingPoint(1000, 1205))
        self.assertIn("produced no reproducible gain", decision.reason)

    def test_gate_rejected_upward_step_does_not_justify_voltage_probe(self):
        tune = controller(coarse=5, qualification=1, efficiency=False)
        champion = OperatingPoint(1000, 1200)
        upper = tune.observe(observation(champion, 2000, error=0.0), can_optimize=True).point
        # Rejected by the VR guardband, not by hashrate: more voltage cannot help.
        tune.observe(observation(upper, 2040, error=0.0, vr_temp=89.5), can_optimize=True)
        lower = tune.observe(observation(champion, 2000, error=0.0), can_optimize=True).point
        self.assertEqual(lower, OperatingPoint(995, 1200))
        tune.observe(observation(lower, 1990, error=0.0), can_optimize=True)
        decision = tune.observe(observation(champion, 2000, error=0.0), can_optimize=True)

        self.assertIsNone(decision.point)
        self.assertEqual(tune.phase, TunePhase.MAX_CONFIRM)
        self.assertIn("not justified", tune.last_reason)

    def test_coarse_step_evidence_survives_finer_rejections(self):
        tune = controller(coarse=10, minimum=5, qualification=1, efficiency=False)
        champion = OperatingPoint(1000, 1200)
        coarse = tune.observe(observation(champion, 2000), can_optimize=True).point
        self.assertEqual(coarse, OperatingPoint(1010, 1200))
        tune.observe(observation(coarse, 1995, error=0.3), can_optimize=True)
        fine = tune.observe(observation(champion, 2000), can_optimize=True).point
        self.assertEqual(fine, OperatingPoint(1005, 1200))
        tune.observe(observation(fine, 2000, error=0.0), can_optimize=True)
        tune.observe(observation(champion, 2000), can_optimize=True)

        self.assertEqual(tune.last_frequency_rejection.point, coarse)

    def test_comparison_noise_reflects_window_medians_not_raw_samples(self):
        # Raw samples inside a window scatter ~50 GH/s (MAD), but window medians
        # of 36 samples move far less.  A +40 GH/s step must be able to win.
        tune = controller(coarse=5, qualification=1, efficiency=False)
        champion = OperatingPoint(1000, 1200)
        kwargs = {"mad": 50.0, "sample_count": 36}
        upper = tune.observe(observation(champion, 2000, **kwargs), can_optimize=True).point
        tune.observe(observation(upper, 2040, **kwargs), can_optimize=True)
        promoted = tune.observe(observation(champion, 2000, **kwargs), can_optimize=True)

        self.assertEqual(promoted.point, upper)
        self.assertEqual(tune.champion, upper)
        noise = tune.last_comparison["noise_requirement_ghs"]
        self.assertLess(noise, 20.0)
        self.assertGreaterEqual(noise, 15.0)

        # Two bracketing champion windows that disagree raise the requirement
        # to at least their disagreement.
        tune = controller(coarse=5, qualification=1, efficiency=False)
        upper = tune.observe(observation(champion, 2000, **kwargs), can_optimize=True).point
        tune.observe(observation(upper, 2040, **kwargs), can_optimize=True)
        rejected = tune.observe(observation(champion, 2060, **kwargs), can_optimize=True)
        self.assertNotEqual(rejected.point, upper)
        self.assertNotEqual(tune.champion, upper)
        self.assertGreaterEqual(tune.last_comparison["noise_requirement_ghs"], 60.0)

    def test_lower_neighbor_does_not_erase_upward_timing_evidence(self):
        tune = controller(coarse=5, qualification=1)
        champion = OperatingPoint(1000, 1200)
        upper = tune.observe(
            observation(champion, 2000, error=0.0), can_optimize=True
        ).point
        tune.observe(observation(upper, 1990, error=0.2), can_optimize=True)
        lower = tune.observe(
            observation(champion, 2000, error=0.0), can_optimize=True
        ).point
        tune.observe(observation(lower, 1990, error=0.0), can_optimize=True)
        decision = tune.observe(
            observation(champion, 2000, error=0.0), can_optimize=True
        )

        self.assertEqual(tune.last_frequency_rejection.point, upper)
        self.assertEqual(decision.point, OperatingPoint(1000, 1205))

    def test_efficiency_descent_accepts_lower_voltage_only_above_hash_floor(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = os.path.join(temp_dir, "profiles.json")
            tune = controller(
                coarse=5,
                qualification=1,
                efficiency=True,
                store_path=state_path,
            )
            champion = OperatingPoint(1000, 1200)
            self._bracket_frequency(
                tune,
                champion,
                error=0.0,
                fan=60,
                complete_voltage_probe=True,
            )
            transition = tune.observe(
                observation(champion, 2000, error=0.0),
                can_optimize=True,
            )
            self.assertEqual(tune.phase, TunePhase.EFFICIENCY)
            self.assertIn("efficiency descent", transition.reason)

            lower_voltage = tune.observe(
                observation(champion, 2000, power=36), can_optimize=True
            ).point
            self.assertEqual(lower_voltage, OperatingPoint(1000, 1195))
            tune.observe(
                observation(lower_voltage, 1998, power=34), can_optimize=True
            )
            promoted = tune.observe(
                observation(champion, 2001, power=36), can_optimize=True
            )

            self.assertEqual(promoted.point, lower_voltage)
            self.assertEqual(tune.champion, lower_voltage)
            with open(state_path, "r", encoding="utf-8") as file:
                stored = json.load(file)
            bucket = stored["buckets"]["unclassified"]
            self.assertIn("maximum", bucket)

    def test_efficiency_descent_rejects_real_hashrate_regression(self):
        tune = controller(coarse=5, qualification=1, efficiency=True)
        champion = OperatingPoint(1000, 1200)
        self._bracket_frequency(
            tune,
            champion,
            error=0.0,
            fan=60,
            complete_voltage_probe=True,
        )
        tune.observe(observation(champion, 2000), can_optimize=True)
        lower_voltage = tune.observe(
            observation(champion, 2000, power=36), can_optimize=True
        ).point
        tune.observe(
            observation(lower_voltage, 1900, power=32), can_optimize=True
        )
        next_decision = tune.observe(
            observation(champion, 2000, power=36), can_optimize=True
        )

        self.assertEqual(tune.champion, champion)
        self.assertEqual(next_decision.point, OperatingPoint(995, 1200))
        self.assertIn("hash", next_decision.reason)

    def test_projected_temperature_crossing_pauses_exploration(self):
        tune = controller()
        champion = OperatingPoint(1000, 1200)
        decision = tune.observe(
            observation(champion, 2000, temp=67, temp_slope=1),
            can_optimize=True,
        )
        self.assertIsNone(decision.point)
        self.assertIn("temperature trend", decision.reason)

    def test_missing_critical_telemetry_fails_closed(self):
        tune = controller()
        champion = OperatingPoint(1000, 1200)
        sample = observation(champion, 2000)
        sample.min_input_voltage_mv = None

        decision = tune.observe(sample, can_optimize=True)

        self.assertIsNone(decision.point)
        self.assertIn("input-voltage telemetry", decision.reason)


class PersistenceTests(unittest.TestCase):
    def test_profile_write_failure_is_advisory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = os.path.join(temp_dir, "profiles.json")
            store = QualifiedProfileStore(state_path)
            with patch("hypertune.os.replace", side_effect=OSError("disk full")):
                saved = store.promote(
                    "baseline-54C",
                    "maximum",
                    {"frequency_mhz": 1000, "voltage_mv": 1200},
                )

            self.assertFalse(saved)
            self.assertIn("disk full", store.last_error)


class CommissioningTests(unittest.TestCase):
    def test_commissioning_is_bounded_lower_only_and_returns_to_origin(self):
        gates = controller()
        origin = OperatingPoint(1000, 1200)
        commission = CommissioningController(
            gates,
            origin,
            minimum_frequency=900,
            frequency_step_mhz=5,
            baseline_windows=2,
            confirmations=2,
        )

        decisions = [
            commission.observe(observation(origin, 2000), can_optimize=True),
            commission.observe(observation(origin, 2001), can_optimize=True),
        ]
        lower = OperatingPoint(995, 1200)
        self.assertEqual(decisions[-1].point, lower)

        decisions.append(
            commission.observe(observation(lower, 1990), can_optimize=True)
        )
        self.assertEqual(decisions[-1].point, origin)
        decisions.append(
            commission.observe(observation(origin, 2000), can_optimize=True)
        )
        self.assertEqual(decisions[-1].point, lower)
        self.assertTrue(decisions[-1].details["comparison"]["passed"])

        decisions.append(
            commission.observe(observation(lower, 1989), can_optimize=True)
        )
        self.assertEqual(decisions[-1].point, origin)
        decisions.append(
            commission.observe(observation(origin, 2000), can_optimize=True)
        )

        self.assertEqual(commission.phase, TunePhase.COMMISSION_COMPLETE)
        self.assertIsNone(decisions[-1].point)
        requested = [decision.point for decision in decisions if decision.point]
        self.assertTrue(requested)
        self.assertTrue(all(point.frequency_mhz <= origin.frequency_mhz for point in requested))
        self.assertTrue(all(point.voltage_mv == origin.voltage_mv for point in requested))

    def test_commissioning_preflight_reports_all_failed_gates_without_writing(self):
        gates = controller()
        origin = OperatingPoint(1000, 1200)
        commission = CommissioningController(
            gates,
            origin,
            minimum_frequency=900,
            baseline_windows=1,
            confirmations=1,
        )
        bad = observation(
            origin, 0, power=55, efficiency=100, fan=100, temp_slope=1.0
        )
        bad.valid = False
        bad.asic_temp_c = None
        bad.min_input_voltage_mv = None

        decision = commission.observe(bad, can_optimize=True)

        self.assertIsNone(decision.point)
        self.assertGreaterEqual(len(commission.last_preflight["failed_gates"]), 5)
        self.assertEqual(commission.phase, TunePhase.COMMISSION_PREFLIGHT)

    def test_safety_action_ends_commissioning_at_the_new_safe_point(self):
        gates = controller()
        origin = OperatingPoint(1000, 1200)
        safe = OperatingPoint(900, 1150)
        commission = CommissioningController(
            gates,
            origin,
            minimum_frequency=900,
            baseline_windows=1,
            confirmations=1,
        )

        commission.note_external_action("safety governor", safe)
        decision = commission.observe(observation(safe, 1800), can_optimize=True)

        self.assertEqual(commission.phase, TunePhase.COMMISSION_FAILED)
        self.assertIsNone(decision.point)
        self.assertEqual(commission.original_point, safe)

    def test_floor_commission_uses_reversible_upward_trials_and_anchors(self):
        gates = controller()
        floor = OperatingPoint(525, 1150)
        upper = OperatingPoint(530, 1150)
        commission = CommissioningController(
            gates,
            floor,
            minimum_frequency=525,
            maximum_frequency=575,
            frequency_step_mhz=5,
            baseline_windows=1,
            confirmations=2,
        )

        first = commission.observe(observation(floor, 1070), can_optimize=True)
        self.assertEqual(first.point, upper)
        self.assertEqual(commission.direction, "up")

        self.assertEqual(
            commission.observe(observation(upper, 1080), can_optimize=True).point,
            floor,
        )
        self.assertEqual(
            commission.observe(observation(floor, 1071), can_optimize=True).point,
            upper,
        )
        self.assertEqual(
            commission.observe(observation(upper, 1081), can_optimize=True).point,
            floor,
        )
        establish = commission.observe(
            observation(floor, 1072), can_optimize=True
        )
        self.assertEqual(establish.point, upper)
        self.assertEqual(commission.phase, TunePhase.COMMISSION_ANCHOR)

        complete = commission.observe(
            observation(upper, 1082), can_optimize=True
        )
        self.assertIsNone(complete.point)
        self.assertEqual(commission.phase, TunePhase.COMMISSION_COMPLETE)
        self.assertEqual(commission.outcome, "passed")
        self.assertEqual(commission.anchor_point, upper)
        self.assertEqual(commission.original_point, upper)
        self.assertEqual(commission.completed_trials, 2)
        self.assertEqual(commission.successful_trials, 2)

    def test_floor_without_runtime_headroom_is_inconclusive_not_complete(self):
        gates = controller()
        floor = OperatingPoint(525, 1150)
        commission = CommissioningController(
            gates,
            floor,
            minimum_frequency=525,
            maximum_frequency=525,
            baseline_windows=1,
            confirmations=2,
        )

        decision = commission.observe(
            observation(floor, 1070), can_optimize=True
        )

        self.assertIsNone(decision.point)
        self.assertEqual(commission.phase, TunePhase.COMMISSION_INCONCLUSIVE)
        self.assertEqual(commission.outcome, "inconclusive")
        self.assertEqual(commission.completed_trials, 0)
        self.assertNotEqual(commission.phase, TunePhase.COMMISSION_COMPLETE)

    def test_floor_upward_trial_requires_actual_frequency_transition(self):
        gates = controller()
        floor = OperatingPoint(525, 1150)
        upper = OperatingPoint(530, 1150)
        commission = CommissioningController(
            gates,
            floor,
            minimum_frequency=525,
            maximum_frequency=575,
            baseline_windows=1,
            confirmations=1,
        )
        commission.observe(observation(floor, 1070), can_optimize=True)
        commission.observe(
            observation(upper, 1080, actual_frequency=525),
            can_optimize=True,
        )
        decision = commission.observe(
            observation(floor, 1071), can_optimize=True
        )

        self.assertIsNone(decision.point)
        self.assertEqual(commission.phase, TunePhase.COMMISSION_FAILED)
        self.assertEqual(commission.outcome, "failed")
        self.assertFalse(commission.last_comparison["actual_transitioned"])


if __name__ == "__main__":
    unittest.main()
