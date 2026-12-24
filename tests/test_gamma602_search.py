"""Offline Gamma 602 search and worker guard regressions."""
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import autotune
import config
from capabilities import capability_context, resolve_output_current_policy
from hypertune import HypertuneController, OperatingPoint, OptimizerPolicy, TunePhase, TrialRole
from tests.test_capabilities import gamma_info


def device(**kwargs):
    data = gamma_info(boardVersion="602", version="v2.15.4", frequency=530,
                      actualFrequency=530, temp=29, vrTemp=26, power=24.9,
                      errorPercentage=0.1, fanrpm=9100, fanspeed=100, autofanspeed=0)
    data.update(kwargs)
    return data


def tuner(voltage=1250, **policy):
    return HypertuneController(
        OptimizerPolicy(min_input_voltage_mv=5000, **policy),
        min_frequency=525, max_frequency=900, min_voltage=1150,
        max_voltage=1250 if voltage == 1250 else 1200, max_temperature=65,
        max_vr_temperature=80, max_power=28, max_error_pct=1,
        initial_point=OperatingPoint(530, voltage), context=capability_context(device()),
    )


def samples(f, v, count, rate=None, **changes):
    # Raw five-second polls. No regulator current or stale-share breakdown.
    rate = rate if rate is not None else f * 2.04
    return [dict({
        "ts": 5 * i, "shares_accepted": count + i // 2, "shares_rejected": 0,
        "temp": 29, "asic_temp": 29, "vr_temp": 26,
        "hash_rate": rate + [-55, -40, 40, 55][i % 4],
        "expected_hashrate": f * 2.04, "domains": [rate / 4] * 4,
        "frequency": f, "core_voltage": v - 5,
        "error_pct": 0.35 if v == 1250 else 0.1,
        "power": 23.1 if v == 1250 else 24.9, "input_voltage_mv": 5120,
        "fan_auto": False, "fan_speed": 100, "fan_rpm": 9100,
    }, **changes) for i in range(36)]


def window(c, f, v=None, *, rows=None, **changes):
    v = c.champion.voltage_mv if v is None else v
    c.test_counter = getattr(c, "test_counter", 0) + 18
    rows = rows or samples(f, v, c.test_counter, **changes)
    stats = autotune._summarize_observation(rows)
    stats["window_duration_seconds"] = 180
    o = autotune._build_tuning_observation(stats, f, v)
    autotune._gamma602_window(rows, o, c.policy)
    return o


def tick(c, f, v=None, *, cap=900, target=None, **changes):
    return c.observe(window(c, f, v, **changes), can_optimize=True,
                     runtime_max_frequency=cap, target_hashrate_cap=target)


class Gamma602Tests(unittest.TestCase):
    def test_commissioned_floor_only_keeps_the_exact_lower_602_setting(self):
        info = device(frequency=525, actualFrequency=525, coreVoltage=1250, coreVoltageActual=1246)
        anchor = OperatingPoint(530, 1250)
        choose = autotune._commissioned_602_floor
        self.assertEqual(choose(info, anchor, 525, 525), OperatingPoint(525, 1250))
        for change in (dict(frequency=530), dict(coreVoltage=1245), dict(frequency=520),
                       dict(boardVersion="601"), dict(ASICModel="BM1366"), dict(version="v3.0.0")):
            with self.subTest(change=change):
                self.assertIsNone(choose(dict(info, **change), anchor, 525, 525))
        self.assertIsNone(choose(info, None, 525, 525))
        self.assertIsNone(choose(info, anchor, 525, 520))
        self.assertIsNone(choose(info, OperatingPoint(535, 1250), 525, 525))

    def test_commissioned_worker_starts_without_raising_clock_after_a_hold(self):
        with tempfile.TemporaryDirectory() as directory:
            miner = config._new_miner("Gamma", "192.0.2.6", "Test 602", "02:00:00:00:00:06")
            miner.update(mode="active", enabled=True, min_freq=525, max_freq=900,
                         start_freq=530, min_volt=1150, max_volt=1250, start_volt=1250,
                         recovery_freq=525, recovery_volt=1150, max_temp=65,
                         max_vr_temp=80, max_error_pct=1, max_watts=28, hard_max_watts=30)
            cfg = config.get_default_config()
            cfg.update(miners=[miner], logs_dir=directory, frequency_step=5,
                       hypertune_require_commission_for_active=True, recovery_safe_start_enabled=True,
                       recovery_startup_soak_seconds=120, hypertune_structured_logging_enabled=False,
                       weather_tracking_enabled=False, enforce_safe_pairing=False)
            info = device(macAddr=miner["mac"], frequency=525, actualFrequency=525,
                          coreVoltage=1250, coreVoltageActual=1246, sharesAccepted=10,
                          sharesRejected=0, uptimeSeconds=12000, errorPercentage=.8,
                          hashrateMonitor={"asics": [{"domains": [270] * 4}]})
            stop = threading.Event()
            stop.wait = lambda seconds: stop.set()
            anchor = OperatingPoint(530, 1250)
            with (patch.multiple(autotune, load_config=lambda: cfg, configure_weather=lambda *_: None,
                                 get_weather_snapshot=lambda *_: {}, get_system_info=lambda *_: info.copy(),
                                 get_asic_info=lambda *_: dict(defaultFrequency=525, defaultVoltage=1150),
                                 _load_commission_receipt=lambda path: ({}, None),
                                 _validate_commission_receipt=lambda *a, **kw: (anchor, []),
                                 send_alert=lambda *_: None),
                  patch("autotune.apply_system_settings", return_value=(True, "ok")) as write,
                  patch("autotune.requests.sessions.Session.request", side_effect=AssertionError("network"))):
                autotune.monitor_and_adjust(
                    miner["ip"], "Gamma", 5, lambda *_: None,
                    525, 900, 1150, 1250, 65, 28, 530, 1250, 80, miner["mac"], miner["nickname"], stop)
            self.assertEqual(write.call_count, 1)
            self.assertEqual(write.call_args.args[1:3], (1250, 525))
            self.assertEqual(write.call_args.kwargs["expected_before"], OperatingPoint(525, 1250))
            self.assertTrue(write.call_args.kwargs["reduction_only"])

    def test_scope_and_qualification_version(self):
        c = tuner()
        self.assertIsNone(resolve_output_current_policy(device()))
        self.assertFalse(c.sustained_search)
        self.assertTrue(c.gamma602_search)
        self.assertAlmostEqual(c.gamma602_trial_watts, 26.6)
        for changes in (dict(boardVersion="601"), dict(boardVersion="603"),
                        dict(ASICModel="BM1368"), dict(version="v3.0.1")):
            c.context = capability_context(device(**changes))
            self.assertFalse(c.gamma602_search)
        self.assertFalse(tuner(min_frequency_step_mhz=10).gamma602_search)
        old = {"criteria_version": autotune._optimizer_criteria({})}
        new = {"criteria_version": autotune._optimizer_criteria({}, gamma602=True)}
        self.assertTrue(autotune._hardened_maximum_resumable(old))
        self.assertFalse(autotune._hardened_maximum_resumable(old, gamma602=True))
        self.assertTrue(autotune._hardened_maximum_resumable(new, gamma602=True))
        self.assertFalse(autotune._hardened_maximum_resumable(new, {
            "hypertune_cooling_pressure_max_power_fraction": 0.9}, gamma602=True))

    def test_both_boards_gain_above_noise_only_after_final_guarded_ascent(self):
        for v in (1250, 1150):
            c = tuner(v, maximum_soak_enabled=v == 1250)
            for attempt in range(3):
                for f in range(530, 556, 5):
                    self.assertEqual(c.champion, OperatingPoint(530, v))
                    decision = tick(c, f)
                    if f < 555:
                        self.assertEqual(decision.point, OperatingPoint(f + 5, v), decision.reason)
                        self.assertEqual(c.sweep.target, OperatingPoint(555, v))
                        self.assertEqual(c.sweep.promoting, attempt == 2)
                    elif attempt < 2:
                        self.assertEqual(decision.point, OperatingPoint(530, v))
            self.assertTrue(decision.details["promoted"])
            self.assertGreater(c.last_comparison["noise_requirement_ghs"], 10.2)
            self.assertFalse(decision.changed)
            self.assertEqual(c.champion, OperatingPoint(555, v))
            self.assertEqual(tick(c, 555).point, OperatingPoint(560, v))
            self.assertEqual(c.sweep.target.frequency_mhz, 580)

    def test_fixed_fan_changes_search_only_when_fully_verified(self):
        for changes, span, wins in (({}, 25, 2), ({"fan_auto": True}, 5, 3),
                                    ({"fan_auto": None}, 5, 3), ({"fan_speed": 98}, 5, 3)):
            c = tuner()
            o = window(c, 530, **changes)
            p = c.preflight(o)
            self.assertEqual(p["effective_limits"]["asic_guardband_c"], 6)
            self.assertEqual(p["effective_limits"]["vr_guardband_c"], 10)
            self.assertEqual(p["cooling_pressure"]["challenger_confirmations"], wins)
            c.observe(o, can_optimize=True)
            self.assertEqual(c.sweep.target.frequency_mhz, 530 + span)
        c = tuner()
        rows = samples(530, 1250, 10)
        rows[2]["fan_auto"] = True
        self.assertIsNone(window(c, 530, rows=rows).manual_full_fan_min_rpm)
        self.assertFalse(tick(c, 530, asic_temp=59).changed)

    def test_caps_floors_and_peak_projection_shorten_the_route(self):
        for options, expected in (({"cap": 550}, 550), ({"target": 1102}, 540),
                                  ({"power": 25.5}, 540)):
            c = tuner()
            self.assertEqual(tick(c, 530, **options).point.frequency_mhz, 535)
            self.assertEqual(c.sweep.target.frequency_mhz, expected)
        c = tuner(1150)
        c.learned_voltage_floors = ((545, 1155),)
        tick(c, 530)
        self.assertEqual(c.sweep.target.frequency_mhz, 540)
        for options in ({"cap": 530}, {"power": 26.0}, {"power": 26.6}):
            c = tuner(maximum_soak_enabled=True)
            self.assertFalse(tick(c, 530, **options).changed)
            self.assertNotIn(c.phase, (TunePhase.MAX_CONFIRM, TunePhase.MAXIMUM_SOAK))

    def test_noisy_repeat_after_a_win_does_not_qualify_or_increase_voltage(self):
        # Reproduce A's +21.61 then -3.16 GH/s near the starting point.
        for soak in (True, False):
            c = tuner(1250 if soak else 1150, maximum_soak_enabled=soak)
            tick(c, 530, cap=535)
            tick(c, 535, cap=535, rate=530 * 2.04 + 21.61)
            tick(c, 530, cap=535)
            self.assertEqual(c.pending_wins, 1)
            tick(c, 535, cap=535, rate=530 * 2.04 - 3.16)
            retry = tick(c, 530, cap=535)
            self.assertFalse(retry.changed)
            self.assertTrue(c.comparison_retry)
            self.assertEqual(c.pending_wins, 0)
            self.assertEqual(tick(c, 530, cap=535).point.frequency_mhz, 535)
            tick(c, 535, cap=535, rate=530 * 2.04 + 2)
            tick(c, 530, cap=535)
            self.assertEqual(c.phase, TunePhase.HOLD)
            self.assertIsNone(c.maximum_champion)
            for _ in range(c.recheck_required - 1):
                self.assertFalse(tick(c, 530).changed)
            self.assertEqual(tick(c, 530).point.frequency_mhz, 535)
            self.assertEqual(c.sweep.target.frequency_mhz, 555)

    def test_intermediate_and_promotion_veto_return_to_tested_point(self):
        for failure in ({"power": 26}, {"power": 27}, {"frequency": 530}, {"error_pct": 0.6},
                        {"input_voltage_mv": 4999}, {"domains": [268] * 3}, {"fan_rpm": 0},
                        {"vr_temp": 70}, {"cap": 535}, {"rate": 1000}, {"shares_rejected": 1},
                        {"shares_accepted": 0}, {"target": 1060}):
            with self.subTest(failure=failure):
                c = tuner()
                tick(c, 530)
                d = tick(c, 535, **failure)
                self.assertEqual(d.point, OperatingPoint(530, 1250))
                self.assertIsNone(c.sweep)
                self.assertIsNone(c.maximum_champion)
                self.assertEqual(c.phase, TunePhase.HOLD)
        c = tuner()
        for f in [530, 535, 540, 530, 535, 540, 530, 535]:
            tick(c, f, cap=540)
        self.assertTrue(c.sweep.promoting)
        self.assertEqual(tick(c, 540, cap=540, shares_rejected=1).point, c.champion)
        self.assertEqual(c.champion.frequency_mhz, 530)
        self.assertEqual(c.pending_wins, 0)

    def test_gaps_and_missing_samples_cannot_supply_evidence(self):
        for field, value in (("input_voltage_mv", None), ("frequency", None), ("shares_accepted", 0),
                             ("ts", 300), ("fan_rpm", 200), ("core_voltage", 900),
                             ("power", 0), ("error_pct", None), ("domains", None)):
            c = tuner()
            rows = samples(530, 1250, 100)
            rows[17][field] = value
            self.assertFalse(tick(c, 530, rows=rows).changed, field)
        c = tuner()
        tick(c, 530)
        tick(c, 535)
        self.assertEqual(c.interrupt_search("gap", queue_retest=True), OperatingPoint(530, 1250))
        self.assertEqual(tick(c, 540).point, c.champion)
        self.assertIsNone(c.sweep)
        self.assertEqual(c.role, TrialRole.CHAMPION)

    def test_configuration_limit_can_still_qualify_a_maximum(self):
        c = tuner(maximum_soak_enabled=True)
        c.configured_max_frequency = 530
        tick(c, 530)
        self.assertEqual(c.phase, TunePhase.MAX_CONFIRM)
        for _ in range(c.policy.qualification_windows):
            tick(c, 530)
        self.assertEqual(c.phase, TunePhase.MAXIMUM_SOAK)
        self.assertTrue(c.status()["maximum_soak"]["require_restart_qualification"])

    def test_return_power_shrinks_the_next_comparison_without_carrying_wins(self):
        c = tuner(1150)
        for f in range(530, 556, 5):
            tick(c, f, power=24.9 * f / 530)
        self.assertFalse(tick(c, 530, power=25).changed)
        self.assertEqual(c.phase, TunePhase.HOLD)
        self.assertEqual(c.search_step_mhz, 20)
        self.assertEqual(c.pending_wins, 0)
        self.assertFalse(c.clock_pairs)
        for _ in range(c.recheck_required):
            tick(c, 530, power=24.9)
        self.assertEqual(c.sweep.target, OperatingPoint(550, 1150))
        for attempt in range(3):
            for f in range(535, 551, 5):
                result = tick(c, f, power=24.9 * f / 530)
            if attempt < 2:
                self.assertEqual(result.point, OperatingPoint(530, 1150))
                tick(c, 530, power=25)
        self.assertTrue(result.details["promoted"])
        self.assertEqual(c.champion, OperatingPoint(550, 1150))
        self.assertEqual(c.search_step_mhz, 25)

    def test_power_limited_small_gains_require_two_sets_then_normal_final_ascent(self):
        for voltage, soak in ((1150, False), (1250, True)):
            c = tuner(voltage, maximum_soak_enabled=soak)
            tick(c, 530, power=25.8)
            for i in range(10):
                self.assertEqual(c.sweep.target, OperatingPoint(535, voltage))
                self.assertFalse(c.sweep.promoting)
                tick(c, 535, power=25.8 * 535 / 530)
                tick(c, 530, power=25.8)
                self.assertEqual(c.champion.frequency_mhz, 530)
                self.assertEqual(c.pending_wins, (i + 1) // 5)
                self.assertEqual(len(c.clock_pairs), (i + 1) % 5)
            self.assertTrue(c.sweep.promoting)
            self.assertGreater(c.last_comparison["noise_requirement_ghs"], 10.2)
            self.assertLess(c.last_comparison["paired_threshold_ghs"], 10.2)
            self.assertTrue(tick(c, 535, power=25.8 * 535 / 530).details["promoted"])
            self.assertEqual(c.champion, OperatingPoint(535, voltage))

    def test_moderate_errors_on_recheck_can_only_request_voltage(self):
        c = tuner(1150)
        tick(c, 530)
        tick(c, 535, shares_rejected=1)
        self.assertEqual(c.phase, TunePhase.HOLD)
        for _ in range(c.recheck_required - 1):
            self.assertFalse(tick(c, 530, error_pct=0.6).changed)
        self.assertEqual(tick(c, 530, error_pct=0.6).point, OperatingPoint(530, 1155))
        self.assertEqual(c.challenger_kind, "max_voltage")
        self.assertEqual(tick(c, 530, 1155, error_pct=0.2).point, OperatingPoint(530, 1150))

    def test_blocked_voltage_recheck_cannot_become_a_clock_probe(self):
        for voltage, changes in ((1250, {}), (1150, {"power": 25.8}),
                                 (1150, {"input_voltage_mv": 4999}), (1150, {"cap": 530}),
                                 (1150, {"error_pct": 1.1}), (1150, {"shares_accepted": 0})):
            c = tuner(voltage)
            c.phase = TunePhase.HOLD
            for _ in range(c.recheck_required + 1):
                self.assertFalse(tick(c, 530, **{"error_pct": 0.6, **changes}).changed)
            self.assertEqual(c.recheck_windows, 0)
            self.assertEqual(c.phase, TunePhase.HOLD)

    def test_return_cannot_credit_a_previous_longer_comparison(self):
        c = tuner(1150)
        for f in list(range(530, 556, 5)) * 2:
            tick(c, f, power=24.9 * f / 530)
        self.assertEqual(c.pending_wins, 1)
        tick(c, 530, power=25.0)
        self.assertEqual(c.pending_wins, 0)
        self.assertEqual(c.search_step_mhz, 20)
        self.assertFalse(c.sweep)
        for power in (24.9, 25.5, 24.9, 24.9, 24.9, 24.9):
            tick(c, 530, power=power)
        self.assertEqual(c.sweep.target.frequency_mhz, 540)
        self.assertEqual(c.pending_wins, 0)

    def test_mixed_errors_need_repeated_warning_and_never_stack_ineffective_voltage(self):
        c = tuner(1150)
        c.phase = TunePhase.HOLD
        for i in range(6):
            d = tick(c, 530, error_pct=0.55 if i % 2 else 0.49)
        self.assertEqual(d.point, OperatingPoint(530, 1155))
        self.assertEqual(tick(c, 530, 1155, error_pct=0.55).point, OperatingPoint(530, 1150))
        self.assertFalse(tick(c, 530, error_pct=0.55).changed)
        self.assertEqual(c.phase, TunePhase.HOLD)
        self.assertEqual(c.champion, OperatingPoint(530, 1150))
        self.assertFalse(c.pending_wins)
        self.assertIsNone(c.voltage_bridge_origin)
        for i in range(1, c.recheck_required):
            self.assertFalse(tick(c, 530, error_pct=0.49).changed)
        self.assertEqual(tick(c, 530, error_pct=0.49).point, OperatingPoint(535, 1150))

    def test_isolated_warning_and_counter_reset_cannot_authorize_voltage(self):
        c = tuner(1150)
        c.phase = TunePhase.HOLD
        for _ in range(5):
            tick(c, 530)
        self.assertFalse(tick(c, 530, error_pct=0.6).changed)
        self.assertFalse(tick(c, 530, rows=samples(530, 1150, 1, error_pct=0.6)).changed)
        self.assertEqual(c.recheck_windows, 0)
        self.assertFalse(c._hold_warnings)

    def test_small_gain_set_rejects_spikes_drift_and_lower_tail_loss(self):
        for mode in ("spike", "drift", "tail", "mean"):
            with self.subTest(mode=mode):
                c = tuner(1150)
                tick(c, 530, cap=535)
                for i in range(5):
                    gain = (40 if i == 3 else 6) if mode == "spike" else 10.2
                    o = window(c, 535, rate=530 * 2.04 + gain)
                    if mode == "tail":
                        o.p10_hashrate_ghs = 530 * 2.04 - 56
                    if mode == "mean":
                        o.mean_hashrate_ghs = 530 * 2.04
                    if mode == "drift":
                        o.hashrate_mad_ghs = 100
                    c.observe(o, can_optimize=True, runtime_max_frequency=535)
                    d = tick(c, 530, cap=535)
                    if not d.changed:
                        break
                self.assertFalse(c.pending_wins)
                self.assertFalse(c.clock_pairs)
                self.assertTrue(c.comparison_retry)
                self.assertIsNone(c.maximum_champion)
                self.assertEqual(c.champion, OperatingPoint(530, 1150))

    def test_partial_group_and_previous_win_discarded_on_interruption(self):
        for failure in ("gap", "reject", "cap", "power", "reset"):
            with self.subTest(failure=failure):
                c = tuner()
                for f in [530] + [535, 530] * 7:
                    tick(c, f, cap=535)
                self.assertEqual(c.pending_wins, 1)
                self.assertEqual(len(c.clock_pairs), 2)
                if failure == "gap":
                    c.interrupt_search("gap")
                elif failure == "reset":
                    tick(c, 535, rows=samples(535, 1250, 0))
                else:
                    tick(c, 535, **{"reject": {"shares_rejected": 1},
                                    "cap": {"cap": 530}, "power": {"power": 27}}[failure])
                self.assertFalse(c.pending_wins)
                self.assertFalse(c.clock_pairs)
                self.assertIsNone(c.sweep)
                self.assertEqual(c.champion, OperatingPoint(530, 1250))

    def test_existing_maximum_and_final_verification_boundaries(self):
        # The separate maximum and final-verification changes are out of scope.
        c = tuner(maximum_soak_enabled=True)
        tick(c, 530, power=25.8)
        tick(c, 535, rate=530 * 2.04 - 16, power=25.85)
        tick(c, 530, power=25.8)
        self.assertEqual(c.phase, TunePhase.MAX_CONFIRM)
        for _ in range(c.policy.qualification_windows):
            tick(c, 530)
        self.assertEqual(c.phase, TunePhase.MAXIMUM_SOAK)
        for final_rate, accepted in ((1078, True), (1075, False)):
            c = tuner(1150)
            for f in list(range(530, 556, 5)) * 2 + list(range(530, 555, 5)):
                tick(c, f)
            self.assertTrue(c.sweep.promoting)
            tick(c, 555, rate=final_rate)
            self.assertEqual(c.champion.frequency_mhz, 555 if accepted else 530)

    def test_worker_uses_real_prewrite_and_readback_with_synthetic_device(self):
        with tempfile.TemporaryDirectory() as directory:
            miner = config._new_miner("Gamma", "192.0.2.1", "Test 602", "AA:BB:CC:DD:EE:02")
            miner.update(mode="active", enabled=True, min_freq=525, max_freq=900, start_freq=530,
                         min_volt=1150, max_volt=1200, start_volt=1150, max_temp=65,
                         max_vr_temp=80, max_error_pct=1, max_watts=28, hard_max_watts=30)
            cfg = config.get_default_config()
            cfg.update(miners=[miner], logs_dir=directory, frequency_step=5, refresh_interval=180,
                       hypertune_require_commission_for_active=False, recovery_safe_start_enabled=False,
                       hypertune_structured_logging_enabled=False, autotune_settle_time=5,
                       recovery_startup_soak_seconds=0, enforce_safe_pairing=False,
                       weather_tracking_enabled=False, flatline_detection_enabled=False,
                       hardened_profile_auto_restart_tests_enabled=False)
            info = device(macAddr=miner["mac"], sharesAccepted=10, sharesRejected=0,
                          uptimeSeconds=12000, hashrateMonitor={"asics": [{"domains": [270] * 4}]})
            stop = threading.Event()
            writes, messages = [], []
            start = now = 1800000000

            def wait(seconds):
                nonlocal now
                now += max(1, seconds)
                f = info["frequency"]
                info.update(hashRate=2.04 * f, expectedHashrate=2.04 * f,
                            hashrateMonitor={"asics": [{"domains": [0.51 * f] * 4}]},
                            sharesAccepted=info["sharesAccepted"] + 1, uptimeSeconds=12000 + now - start)
                if now - start > 4600 or len(writes) >= 19:
                    stop.set()

            def write(url, json, **kwargs):
                f, v = json["frequency"], json["coreVoltage"]
                writes.append((f, v))
                info.update(json, actualFrequency=f, coreVoltageActual=v - 5)
                return SimpleNamespace(is_redirect=False, raise_for_status=lambda: None)

            stop.wait = wait
            with (patch.multiple(autotune, load_config=lambda: cfg, configure_weather=lambda *_: None,
                                 get_weather_snapshot=lambda *_: {}, get_system_info=lambda *_: info.copy(),
                                 get_asic_info=lambda *_: dict(defaultFrequency=525, defaultVoltage=1150),
                                 send_alert=lambda *_: None),
                  patch("autotune.time.time", side_effect=lambda: now),
                  patch("autotune.time.monotonic", side_effect=lambda: now),
                  patch("autotune.requests.patch", side_effect=write),
                  patch("autotune.requests.sessions.Session.request", side_effect=AssertionError("network"))):
                autotune.monitor_and_adjust(
                    miner["ip"], "Gamma", 5, lambda message, *_: messages.append(message),
                    525, 900, 1150, 1200, 65, 28, 530, 1150, 80, miner["mac"], miner["nickname"], stop)
            self.assertFalse([m for m in messages if "UNCAUGHT" in m], messages[-5:])
            expected = list(range(530, 556, 5)) * 3 + [560]
            self.assertEqual(writes, [(f, 1150) for f in expected], messages[-5:])

    def test_shorter_trial_uses_fresh_evidence_after_late_veto(self):
        c = tuner()
        for f in range(530, 555, 5):
            tick(c, f)
        tick(c, 555, error_pct=0.6)
        self.assertEqual(c.phase, TunePhase.HOLD)
        for _ in range(c.recheck_required):
            tick(c, 530)
        self.assertEqual(c.sweep.target.frequency_mhz, 550)
        self.assertEqual(c.pending_wins, 0)
        self.assertEqual(c.challenger.frequency_mhz, 535)

    def test_voltage_preparation_is_separate_and_rolls_back_with_a_failed_sweep(self):
        c = tuner(1150)
        c.learned_voltage_floors = ((535, 1155),)
        for voltage in (1150, 1155, 1150, 1155, 1150):
            d = tick(c, 530, voltage)
            self.assertEqual(d.point, OperatingPoint(530, 1155 if voltage == 1150 else 1150))
        self.assertEqual(c.voltage_bridge_origin, OperatingPoint(530, 1150))
        self.assertEqual(tick(c, 530, 1155).point, OperatingPoint(535, 1155))
        self.assertEqual(tick(c, 535, 1155).point, OperatingPoint(540, 1155))
        rollback = tick(c, 540, 1155, power=26.4)
        self.assertEqual(rollback.point, OperatingPoint(530, 1150))
        self.assertEqual(c.champion, rollback.point)
        self.assertIsNone(c.voltage_bridge_origin)
        self.assertIsNone(c.maximum_champion)

    def test_bad_return_and_interrupted_measurement_never_count_as_qualification(self):
        for failure in ({"shares_rejected": 1}, {"power": 26.5}, {"error_pct": 0.7}):
            c = tuner(maximum_soak_enabled=True)
            tick(c, 530, cap=550)
            for f in range(535, 551, 5):
                tick(c, f, cap=550)
            tick(c, 530, cap=550, **failure)
            self.assertEqual(c.phase, TunePhase.HOLD)
            self.assertEqual(c.pending_wins, 0)
            self.assertIsNone(c.maximum_champion)
        c = tuner()
        tick(c, 530)
        self.assertFalse(c.observe(window(c, 535), can_optimize=False).changed)
        self.assertIsNone(c.sweep)
        self.assertEqual(tick(c, 535).point, OperatingPoint(530, 1250))

    def test_prewrite_rechecks_fresh_power_readback_and_one_axis_before_patch(self):
        limits = dict(gamma602_trial=True, power_budget_w=26.6, window_peak_w=25,
                      power_slope=0.05, minimum_fan_rpm=500, min_input_voltage_mv=5000,
                      error_limit=1, max_temp=59, max_vr_temp=70, hard_max_watts=28)
        deny = autotune._gamma602_trial_denial
        self.assertIsNone(deny(device(), 1150, 535, limits))
        self.assertIsNone(deny(device(), 1155, 530, limits))
        self.assertIsNone(deny(device(power=29), 1150, 505, limits))
        for v, f in ((1150, 540), (1160, 530), (1155, 535)):
            self.assertTrue(deny(device(), v, f, limits))
        for changes in (dict(power=26), dict(voltage=4999), dict(actualFrequency=520),
                        dict(fanrpm=0), dict(errorPercentage=1.1), dict(power=None),
                        dict(poolConnected=False), dict(temp=59), dict(vrTemp=70)):
            with patch.object(autotune, "get_system_info", return_value=device(**changes)), \
                    patch.object(autotune.requests, "patch") as http:
                ok, _ = autotune.apply_system_settings("192.0.2.1", 1150, 535, safety_limits=limits)
                self.assertFalse(ok)
                http.assert_not_called()
