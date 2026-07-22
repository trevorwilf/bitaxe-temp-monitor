import json
import os
import tempfile
import unittest
from unittest.mock import patch

from hypertune import (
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
        asic_temp_c=55.0,
        vr_temp_c=70.0,
        asic_temp_slope_c_per_min=temp_slope,
        vr_temp_slope_c_per_min=vr_slope,
        min_input_voltage_mv=5000.0,
        fan_speed_pct=fan,
        fan_rpm=7000.0,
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

    def test_voltage_probe_requires_diagnosis_and_cooling_reserve(self):
        tune = controller(coarse=5, qualification=1)
        champion = OperatingPoint(1000, 1200)

        decision = self._bracket_frequency(tune, champion, error=0.1, fan=60)
        self.assertEqual(decision.point, OperatingPoint(1000, 1205))
        self.assertIn("diagnosed voltage probe", decision.reason)

        saturated = controller(coarse=5, qualification=1, efficiency=False)
        decision = self._bracket_frequency(
            saturated, champion, error=0.1, fan=100
        )
        self.assertIsNone(decision.point)
        self.assertEqual(saturated.phase, TunePhase.MAX_CONFIRM)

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
        self.assertIn("still rising", decision.reason)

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


if __name__ == "__main__":
    unittest.main()
