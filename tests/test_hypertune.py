import json
import os
import tempfile
import unittest
from unittest.mock import patch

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
):
    if efficiency is None:
        efficiency = power * 1000.0 / hashrate
    return TuningObservation(
        point=point,
        mean_hashrate_ghs=hashrate,
        median_hashrate_ghs=hashrate,
        p10_hashrate_ghs=hashrate - 2,
        hashrate_mad_ghs=1.0,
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
):
    policy = OptimizerPolicy(
        min_frequency_step_mhz=minimum,
        coarse_frequency_step_mhz=coarse,
        voltage_step_mv=5,
        challenger_confirmations=confirmations,
        qualification_windows=qualification,
        noise_floor_pct=0.5,
        efficiency_enabled=efficiency,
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
    )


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
                observation(bracketed.point, 2000, error=0.0),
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
                observation(decision.point, 2000, error=error, fan=fan),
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
        self.assertIn("diagnosed voltage probe", decision.reason)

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

    def test_temperature_slope_pauses_exploration(self):
        tune = controller()
        champion = OperatingPoint(1000, 1200)
        decision = tune.observe(
            observation(champion, 2000, temp_slope=0.5),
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
