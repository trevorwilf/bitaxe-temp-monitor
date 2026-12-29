import tempfile
import threading
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest.mock import patch

import autotune
import config
from capabilities import OutputCurrentPolicy
from hypertune import OperatingPoint, TunePhase, TrialRole
from recovery import CrashSignal, RecoveryTracker
from safety_governor import LoadGuard, RollbackRetry, measured_step
from tests.test_hypertune import controller, observation


def window(**changes):
    sample = observation(OperatingPoint(1000, 1200), 2020, sample_count=36)
    sample.window_duration_seconds = 180
    sample.output_current_a = 20
    sample.output_current_max_a = 21
    sample.output_current_slope_a_per_min = 0.1
    sample.domain_min_max_ratio = 0.95
    for key, value in changes.items():
        setattr(sample, key, value)
    return sample


class LoadTests(unittest.TestCase):
    def fine_window(self, f, v=1200, **overrides):
        values = dict(point=OperatingPoint(f, v), actual_frequency_mhz=f, actual_voltage_mv=v,
                      expected_hashrate_ghs=2*f, mean_hashrate_ghs=2*f,
                      median_hashrate_ghs=2*f, p10_hashrate_ghs=2*f-2,
                      output_current_a=24, output_current_max_a=24.1)
        return window(**{**values, **overrides})

    def test_efficiency_search_exhausts_voltage_at_learned_floor(self):
        tune = controller()
        tune.phase = TunePhase.EFFICIENCY
        tune.learned_voltage_floors = ((980, 1200), (1010, 1220))
        result = tune._next_efficiency_trial(self.fine_window(1000))
        self.assertTrue(tune.efficiency_voltage_exhausted)
        self.assertEqual(tune._efficiency_floor(1000), 1200)
        if result.changed:
            self.assertGreaterEqual(result.point.voltage_mv, 1200)

    def test_fine_probe_crosses_fixed_floor_only_after_three_consistent_pairs(self):
        tune = controller(coarse=25, output_current_policy=OutputCurrentPolicy())
        for i, f in enumerate((1000, 1005, 1000, 1005, 1000, 1005, 1000)):
            result = tune.observe(self.fine_window(f), can_optimize=True)
            if i < 6:
                self.assertEqual(tune.champion.frequency_mhz, 1000)
        self.assertEqual(tune.champion.frequency_mhz, 1005)
        self.assertTrue(result.details["promoted"])
        self.assertEqual(tune.last_comparison["paired_deltas_ghs"], [10]*3)
        self.assertEqual(tune.paired_deltas, [])

    def test_fine_probe_rejects_noise_tail_loss_and_wrong_sensor_direction(self):
        for overrides in ({"median_hashrate_ghs": 2003}, {"p10_hashrate_ghs": 1997},
                          {"actual_frequency_mhz": 999}, {"sample_count": 5},
                          {"error_pct": 0.8}, {"hashrate_mad_ghs": 60},
                          {"rejected_delta": 2}, {"collapsed_domain_indexes": (0,)}):
            with self.subTest(**overrides):
                tune = controller(coarse=25, output_current_policy=OutputCurrentPolicy())
                for f in (1000, 1005, 1000):
                    o = self.fine_window(f, **(overrides if f == 1005 else {}))
                    tune.observe(o, can_optimize=True)
                self.assertFalse(tune.paired_deltas)
                self.assertEqual(tune.last_comparison["outcome"], "reject")

    def test_inconsistent_pair_sequence_is_discarded(self):
        tune = controller(coarse=25, output_current_policy=OutputCurrentPolicy())
        for f, gain in ((1000, 0), (1005, 6), (1000, 0), (1005, 12), (1000, 0),
                        (1005, 6), (1000, 0)):
            tune.observe(self.fine_window(f, median_hashrate_ghs=2000 + gain), can_optimize=True)
        self.assertEqual(tune.last_comparison["outcome"], "reject")
        self.assertEqual(tune.champion.frequency_mhz, 1000)

    def test_verified_electrical_saving_buys_one_reversible_probe(self):
        for gain, peak in ((0, 24.1), (10, 24.1), (10, 24.65)):
            tune = controller(coarse=25, output_current_policy=OutputCurrentPolicy())
            tune.phase = TunePhase.EFFICIENCY_CONFIRM
            tune.maximum_champion = tune.champion
            tune.champion = OperatingPoint(1000, 1195)
            tune.hashrate_floor_ghs = 1990
            for _ in range(3):
                tune._profile(tune.maximum_champion).add(
                    self.fine_window(1000, output_current_max_a=24.7, power_w=36))
            for _ in range(3):
                result = tune.observe(self.fine_window(1000, 1195, output_current_max_a=peak),
                                      can_optimize=True)
            if peak > 24.5:
                self.assertFalse(result.changed)
                continue
            self.assertEqual(result.point, OperatingPoint(1005, 1195))
            for _ in range(3 if gain else 1):
                result = tune.observe(self.fine_window(1005, 1195, median_hashrate_ghs=2000 + gain),
                                      can_optimize=True)
                self.assertEqual(result.point, OperatingPoint(1000, 1195))
                tune.observe(self.fine_window(1000, 1195), can_optimize=True)
            if gain:
                self.assertEqual(tune.phase, TunePhase.MAX_CONFIRM)
                self.assertEqual(tune.champion, OperatingPoint(1005, 1195))
            else:
                self.assertEqual(tune.phase, TunePhase.HOLD)
                self.assertFalse(tune.observe(self.fine_window(1000, 1195), can_optimize=True).changed)

    def test_coarse_probe_requires_positive_evidence(self):
        def step(**changes):
            return measured_step(window(**changes), fine=5, coarse=50,
                                 current_policy=OutputCurrentPolicy(), max_temp=70,
                                 max_vr_temp=90, max_power=50, max_error_pct=1)
        self.assertEqual(step(), 25)
        self.assertEqual(step(output_current_max_a=23), 10)
        for key, value in dict(output_current_max_a=24, output_current_slope_a_per_min=3,
                               domain_min_max_ratio=None, collapsed_domain_indexes=(0,),
                               vr_temp_c=81, asic_temp_c=65, window_kind="diagnostic",
                               error_pct=0.7, actual_frequency_mhz=980, actual_voltage_mv=1100,
                               sample_count=10, power_w=45, vr_temp_slope_c_per_min=0.4,
                               window_duration_seconds=60, expected_hashrate_ghs=2300).items():
            with self.subTest(key=key):
                self.assertEqual(step(**{key: value}), 5)

    def test_pressure_needs_consecutive_samples_and_a_cooldown(self):
        policy, guard = OutputCurrentPolicy(), LoadGuard()
        def sample(now, amps=25.1, temp=50, vr=60):
            return guard.sample(now, current=policy.assess_amps(amps), temp=temp, vr_temp=vr,
                                max_temp=68, max_vr_temp=90)
        for now in (0, 5, 25, 30):
            self.assertIsNone(sample(now))
        self.assertIsNone(sample(35, 23))
        for now in (40, 45):
            self.assertIsNone(sample(now))
        self.assertIn("current", sample(50))
        for now in (100, 200):
            guard.qualify(now, window(), eligible=True, current_policy=policy)
            self.assertTrue(guard.reason)
        guard.qualify(350, window(output_current_max_a=24.9), eligible=True, current_policy=policy)
        guard.qualify(530, window(), eligible=True, current_policy=policy)
        self.assertTrue(guard.reason)
        guard.qualify(710, window(), eligible=True, current_policy=policy)
        self.assertFalse(guard.reason)
        for now in (715, 720, 725):
            reason = sample(now, 20, vr=89)
        self.assertIn("regulator", reason)

    def test_only_sustained_board_cooling_reopens_a_fine_probe(self):
        tune = controller(coarse=25, output_current_policy=OutputCurrentPolicy())
        tune.phase = TunePhase.HOLD
        tune.maximum_champion = tune.champion
        def tick(**changes):
            return tune.observe(window(**changes), can_optimize=True)
        self.assertFalse(tick().changed)
        for _ in range(4):
            self.assertFalse(tick(outdoor_temperature_c=-15).changed)
        cold = dict(asic_temp_c=48, vr_temp_c=62)
        self.assertFalse(tick(**cold).changed)
        self.assertFalse(tick(**cold, output_current_max_a=25).changed)
        self.assertFalse(tick(**cold).changed)
        self.assertFalse(tick(**cold).changed)
        result = tick(**cold)
        self.assertEqual(result.point, OperatingPoint(1005, 1200))
        self.assertEqual(result.role, TrialRole.CHALLENGER)

    def test_warm_or_current_limited_frontier_uses_fine_step(self):
        for peak, expected in ((21, 1025), (24, 1005)):
            tune = controller(coarse=25, output_current_policy=OutputCurrentPolicy())
            result = tune.observe(window(output_current_max_a=peak), can_optimize=True)
            self.assertEqual(result.point, OperatingPoint(expected, 1200))

    def test_retry_delay_and_readback_grace(self):
        retry = RollbackRetry()
        for delay in (5, 10, 20, 40, 60, 60):
            retry.scheduled(100, False, 30)
            self.assertEqual(retry.next_attempt, 100 + delay)
        retry = RollbackRetry()
        retry.scheduled(100, True, 30)
        self.assertEqual(retry.next_attempt, 130)


class BootRollbackTests(unittest.TestCase):
    def setUp(self):
        self.proof = autotune._BootRollbackProof()
        self.target = OperatingPoint(525, 1150)
        self.ref = dict(frequency=1135, coreVoltage=1335, actualFrequency=50, coreVoltageActual=1328)
        self.info = dict(ASICModel="BM1370", boardVersion="601", version="v2.15.4",
                         maxPower=40, frequency=525, actualFrequency=525,
                         coreVoltage=1150, coreVoltageActual=1142, hashRate=1060,
                         expectedHashrate=1071, temp=28, vrTemp=24, current=10300,
                         power=16.7, voltage=5300, miningPaused=False, errorPercentage=0.05,
                         hashrateMonitor={"asics": [{"domains": [260, 265, 270, 265]}]})
        self.args = dict(safe_pair=(525, 1150), current_policy=OutputCurrentPolicy(),
                         policy=autotune.RecoveryPolicy(fan_telemetry_enabled=False),
                         expected_ghs=1071, poll_seconds=5,
                         limits=dict(max_temp=65, max_vr_temp=89, hard_max_watts=44,
                                     min_input_voltage_mv=5000))

    def poll(self, seconds, **changes):
        info = dict(self.info, sharesAccepted=seconds // 5, sharesRejected=0, uptimeSeconds=300 + seconds)
        info.update(changes)
        return self.proof.observe(info, self.ref, self.target, now=seconds, **self.args)

    def test_boot_clock_requires_a_full_safe_verification_with_progress(self):
        self.assertFalse(autotune._setting_matches(self.info, 525, 1150, measured=True, previous=self.ref))
        for seconds in range(0, 120, 5):
            self.assertIs(self.poll(seconds), False)
        self.assertIs(self.poll(120), True)
        self.assertEqual(self.ref["actualFrequency"], 50)
        self.assertFalse(autotune._setting_matches(self.info, 525, 1150, measured=True, previous=self.ref))

    def test_never_accept_wrong_clock_on_target_registers_or_wrong_voltage(self):
        for change in (dict(actualFrequency=1135), dict(actualFrequency=530),
                       dict(actualFrequency=50), dict(coreVoltageActual=1328),
                       dict(frequency=1135), dict(coreVoltage=1335), dict(current=None),
                       dict(ASICModel="other"), dict(boardVersion="602"), dict(version="v2.15.3"),
                       dict(overheat_mode=True), dict(hardwareFault=True), dict(power=44),
                       dict(temp=-1), dict(temp=65), dict(vrTemp=89), dict(voltage=4999),
                       dict(miningPaused=True), dict(hashRate=4), dict(current=29600),
                       dict(sharesAccepted=None), dict(sharesRejected=None),
                       dict(hashrateMonitor={"asics": [{"domains": [0, 265, 270, 265]}]})):
            with self.subTest(change=change):
                self.assertIsNone(self.poll(0, **change))

    def test_clock_already_winding_down_requires_the_same_full_verification(self):
        # AxeOS lowers the clock for about 17 s before it cuts VCORE. A reference
        # taken in those seconds can never show a fall to 525 MHz.
        for clock in (140, 262.5, 525, 568.75, 700):
            with self.subTest(clock=clock):
                self.proof.reset()
                self.ref.update(actualFrequency=clock)
                self.assertFalse(autotune._setting_matches(self.info, 525, 1150, measured=True, previous=self.ref))
                for change in (dict(actualFrequency=clock + 9), dict(coreVoltageActual=1328), dict(hashRate=4),
                               dict(hardwareFault=True), dict(current=None), dict(voltage=4999)):
                    self.assertIsNone(self.poll(0, **change))
                for seconds in range(0, 120, 5):
                    self.assertIs(self.poll(seconds), False)
                self.assertIs(self.poll(120), True)

    def test_only_a_boot_or_drifting_reference_at_the_exact_safe_point(self):
        for key, value in (("actualFrequency", 49), ("actualFrequency", 1131), ("actualFrequency", None),
                           ("actualFrequency", 1135), ("frequency", 525),
                           ("coreVoltage", 1145), ("coreVoltageActual", 1142)):
            with self.subTest(key=key, value=value), patch.dict(self.ref, {key: value}):
                self.assertIsNone(self.poll(0))
        self.args["safe_pair"] = (520, 1150)
        self.assertIsNone(self.poll(0))

    def test_gaps_reset_stale_counter_reject_and_fault_need_a_fresh_run(self):
        for change in (dict(sharesAccepted=1), dict(sharesRejected=1),
                       dict(uptimeSeconds=2), dict(uptimeSeconds=415),
                       dict(actualFrequency=1135), dict(hashRate=0), dict(temp=-1)):
            with self.subTest(change=change):
                self.proof.reset()
                for seconds in range(0, 120, 5):
                    self.poll(seconds)
                self.assertFalse(self.poll(120, **change))
                self.assertFalse(self.poll(125))
        self.proof.reset()
        for seconds in range(0, 140, 5):
            self.assertFalse(self.poll(seconds, sharesAccepted=0))
        self.assertFalse(self.poll(150))

    def test_unpowered_reference_requires_the_same_full_verification(self):
        # AxeOS cut VCORE after the pool was lost. The clock may read anything.
        for f, clock, mv in ((1045, 50, 21), (525, 1018.75, 19), (1045, 387.5, 19), (1045, 1045, 100)):
            with self.subTest(f=f, clock=clock, mv=mv):
                self.proof.reset()
                self.ref.update(frequency=f, actualFrequency=clock, coreVoltage=1290, coreVoltageActual=mv)
                self.assertFalse(autotune._setting_matches(self.info, 525, 1150, measured=True, previous=self.ref))
                for seconds in range(0, 120, 5):
                    self.assertIs(self.poll(seconds), False)
                self.assertIs(self.poll(120), True)

    def test_unpowered_reference_keeps_every_health_and_setting_check(self):
        self.ref.update(frequency=1045, actualFrequency=1018.75, coreVoltage=1290, coreVoltageActual=19)
        for change in (dict(actualFrequency=1045), dict(actualFrequency=50), dict(coreVoltageActual=19),
                       dict(coreVoltageActual=1284), dict(frequency=1045), dict(coreVoltage=1290),
                       dict(current=None), dict(current=29600), dict(boardVersion="602"),
                       dict(overheat_mode=True), dict(hardwareFault=True), dict(miningPaused=True),
                       dict(power=44), dict(temp=-1), dict(temp=65), dict(vrTemp=89), dict(voltage=4999),
                       dict(hashRate=4), dict(sharesAccepted=None)):
            with self.subTest(change=change):
                self.assertIsNone(self.poll(0, **change))
        for change in (dict(coreVoltageActual=101), dict(frequency=520), dict(coreVoltage=1145)):
            with self.subTest(reference=change), patch.dict(self.ref, change):
                self.assertIsNone(self.poll(0))
        self.args["safe_pair"] = (520, 1150)
        self.assertIsNone(self.poll(0))

    def test_respect_a_longer_verification_period(self):
        self.args["policy"] = autotune.RecoveryPolicy(fan_telemetry_enabled=False, verify_seconds=180)
        for seconds in range(0, 180, 5):
            self.assertIs(self.poll(seconds), False)
        self.assertIs(self.poll(180), True)


class WorkerTests(unittest.TestCase):
    """Run the real worker with a synthetic clock, no host or hardware writes."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.miner = config._new_miner("Gamma", "192.0.2.10", "Test", "AA:BB:CC:DD:EE:01")
        self.miner.update(mode="active", enabled=True, max_error_pct=1,
                          policy_overrides={"fan_telemetry_enabled": False,
                                            "hypertune_bridge_frequency_step_mhz": 25})
        self.cfg = config.get_default_config()
        self.cfg.update(miners=[self.miner], logs_dir=directory.name, frequency_step=5,
                        hypertune_require_commission_for_active=False,
                        recovery_startup_soak_seconds=0, hypertune_structured_logging_enabled=False,
                        refresh_interval=180, autotune_settle_time=0, enforce_safe_pairing=False,
                        weather_tracking_enabled=False, flatline_detection_enabled=False)
        self.now = 1800000000
        self.info = dict(ASICModel="BM1370", boardVersion="601", version="v2.15.3",
                         macAddr=self.miner["mac"], frequency=800, actualFrequency=800,
                         coreVoltage=1175, coreVoltageActual=1168, hashRate=1620,
                         expectedHashrate=1632, temp=45, vrTemp=55, current=18500,
                         power=26, voltage=5200, miningPaused=False, errorPercentage=0.05,
                         hashrateMonitor={"asics": [{"domains": [400, 405, 410, 405]}]})
        self.writes = []
        self.messages = []
        self.restarts = []
        self.pauses = []
        self.ignore_pause = False
        self.read = lambda: self.info.copy()

    def run_polls(self, count, write=None, on_poll=None):
        stop = threading.Event()
        def wait(seconds):
            nonlocal count
            self.now += seconds
            count -= 1
            if on_poll:
                on_poll(count)
            if count <= 0:
                stop.set()
        def apply(ip, voltage, frequency, **kwargs):
            self.writes.append((frequency, voltage))
            if write:
                return write(frequency, voltage)
            self.info.update(frequency=frequency, coreVoltage=voltage, actualFrequency=frequency,
                             coreVoltageActual=voltage - 7)
            return True, "ack"
        def pause(url, **kwargs):
            self.assertEqual(url, "http://192.0.2.10/api/system/pause")
            self.assertFalse(kwargs["allow_redirects"])
            self.pauses.append(self.now)
            if not self.ignore_pause:
                self.info.update(miningPaused=True, coreVoltageActual=0, actualFrequency=50,
                                 hashRate=0, expectedHashrate=0, current=0, power=5)
            return SimpleNamespace(is_redirect=False, raise_for_status=lambda: None)
        stop.wait = wait
        with (patch.multiple(autotune, load_config=lambda: self.cfg, configure_weather=lambda *_: None,
                             get_weather_snapshot=lambda *_: {}, get_system_info=lambda *_: self.read(),
                             get_asic_info=lambda *_: dict(defaultFrequency=800, defaultVoltage=1175),
                             restart_bitaxe=lambda ip, **kw: self.restarts.append(self.now) or "reboot",
                             _capture_regulator_fault_evidence=lambda *_: {},
                             apply_system_settings=apply, send_alert=lambda *_: None),
              patch("autotune.time.time", side_effect=lambda: self.now),
              patch("autotune.time.monotonic", side_effect=lambda: self.now),
              patch("autotune.requests.post", side_effect=pause),
              patch("autotune.requests.sessions.Session.request", side_effect=AssertionError("network"))):
            autotune.monitor_and_adjust(
                self.miner["ip"], "Gamma", 5, lambda msg, *_: self.messages.append(msg),
                1000, 1200, 1175, 1300, 68, 44, 1050, 1250, 90,
                self.miner["mac"], "Test", stop)
        self.assertTrue(stop.is_set(), self.messages[-6:])
        self.assertFalse([m for m in self.messages if "UNCAUGHT" in m], self.messages[-6:])

    def _run_comparisons(self, count, *, on_poll=None, write=None, reject_final=True):
        self.miner.update(min_freq=1000, max_freq=1200, start_freq=1050, min_volt=1175, max_volt=1300,
                          start_volt=1250, max_temp=68, max_watts=40, hard_max_watts=44,
                          max_vr_temp=90, target_hashrate=2400)
        self.cfg.update(recovery_safe_start_enabled=False, hypertune_sustained_search_enabled=True,
                        hypertune_maximum_soak_enabled=False, hypertune_efficiency_enabled=False,
                        hardened_profile_auto_restart_tests_enabled=False)
        self.info.update(hashRate=2142, expectedHashrate=2142, sharesRejected=0, sharesAccepted=20,
                         hashrateMonitor={"asics": [{"domains": [535.5] * 4}]})
        verification = None

        def poll(remaining):
            nonlocal verification
            f = self.info["frequency"]
            # Inject one rejected share halfway through the final ascent.
            failing = reject_final and f == 1075 and self.writes.count((1075, 1250)) == 3
            if failing:
                if verification is None:
                    verification = self.now
                if self.now - verification >= 90:
                    self.info["sharesRejected"] = 1
            self.info.update(hashRate=2.04 * f, expectedHashrate=2.04 * f,
                             sharesAccepted=1600 - remaining, uptimeSeconds=12000 - 5 * remaining,
                             errorPercentage=0.5247 if failing else 0.12,
                             hashrateMonitor={"asics": [{"domains": [0.51 * f] * 4}]})

            if on_poll:
                on_poll()

        self.run_polls(count, write=write, on_poll=poll)

    def test_worker_finishes_probation_only_after_three_clean_windows(self):
        original = RecoveryTracker.note_qualified_window
        for reject in (False, True):
            with self.subTest(reject=reject):
                if reject:
                    self.setUp()
                self.info["sharesRejectedReasons"] = []
                windows = []

                def observe(tracker, f, v, **kwargs):
                    # Replay a previous trip after the fixture's normal startup.
                    if not tracker.failed_profiles:
                        tracker.record_crash(CrashSignal("power_fault", "trip"), 1105, 1300, {},
                                             now=self.now - 7200)
                        tracker.refresh(self.now)
                    changed = original(tracker, f, v, **kwargs)
                    if f == 1055:
                        windows.append((tracker.failed_profiles[0]["healthy_windows"],
                                        tracker.runtime_max_frequency))
                    return changed

                def poll():
                    if reject and len(windows) == 2:
                        # At the boundary the next window's own reject delta is
                        # zero. Only the preceding window's totals expose it.
                        self.info["sharesRejected"] = 1
                        self.info["sharesRejectedReasons"] = [{"message": "Stale", "count": 1}]

                with patch.object(RecoveryTracker, "note_qualified_window", observe):
                    self._run_comparisons(200, on_poll=poll, reject_final=False)
                self.assertEqual(windows[:3], [(1, 1055), (2, 1055), (0, 1055 if reject else 1060)])
                self.assertEqual(self.writes[:3], [(1050, 1250), (1055, 1250), (1050, 1250)])
                self.assertFalse(self.restarts or self.pauses)

    def test_worker_requalifies_last_clean_clock_after_failed_final_verification(self):
        self._run_comparisons(1510)
        long = list(range(1050, 1076, 5))
        short = list(range(1050, 1071, 5))
        expected = long * 3 + short * 3 + [1075, 1080]
        self.assertEqual(self.writes[:len(expected)], [(f, 1250) for f in expected])
        self.assertTrue(any("Retesting the last clean step at 1070 MHz" in m for m in self.messages))
        self.assertFalse(self.restarts or self.pauses)

    def test_failed_return_is_retried_and_verified_before_new_search(self):
        refused = []

        def write(f, v):
            if f == 1050 and self.writes.count((1075, 1250)) == 3 and not refused:
                refused.append(self.now)
                return False, "HTTP 500"
            self.info.update(frequency=f, coreVoltage=v, actualFrequency=f, coreVoltageActual=v - 7)
            return True, "ack"

        self._run_comparisons(760, write=write)
        self.assertEqual(len(refused), 1)
        self.assertEqual(self.writes[18:21], [(1050, 1250), (1050, 1250), (1055, 1250)])
        self.assertTrue(any("Rollback verified at 1050MHz" in m for m in self.messages))
        self.assertFalse(any("Retesting the last clean step" in m for m in self.messages))
        self.assertFalse(self.restarts or self.pauses)

    def test_failed_intermediate_write_rolls_back_to_champion(self):
        def write(f, v):
            if f == 1065:
                return False, "request refused"
            self.info.update(frequency=f, coreVoltage=v, actualFrequency=f, coreVoltageActual=v - 7)
            return True, "ack"

        self._run_comparisons(170, write=write)
        self.assertEqual(self.writes[:5], [(f, 1250) for f in (1050, 1055, 1060, 1065, 1050)])
        self.assertNotIn((1070, 1250), self.writes)
        self.assertTrue(any("Rollback verified at 1050MHz" in m for m in self.messages))

    def test_inherited_power_change_during_final_ascent_returns_before_restarting(self):
        def change():
            if self.writes.count((1075, 1250)) == 3:
                self.cfg["hypertune_timing_max_power_fraction"] = 0.90

        self._run_comparisons(710, on_poll=change, reject_final=False)
        self.assertEqual(self.writes[17:20], [(1075, 1250), (1050, 1250), (1055, 1250)])
        self.assertNotIn((1080, 1250), self.writes)
        self.assertTrue(any("Rollback verified at 1050MHz" in m for m in self.messages))

    def test_miner_override_masks_fleet_power_change_during_final_ascent(self):
        key = "hypertune_timing_max_power_fraction"
        self.miner["policy_overrides"][key] = 0.95

        def change():
            if self.writes.count((1075, 1250)) == 3:
                self.cfg[key] = 0.50

        self._run_comparisons(730, on_poll=change, reject_final=False)
        self.assertEqual(self.writes[17:19], [(1075, 1250), (1080, 1250)])
        self.assertFalse(any("Rollback verified" in m for m in self.messages))

    def test_lost_current_at_baseline_cancels_pending_retest(self):
        missing = []

        def drop():
            if len(self.writes) == 19 and not missing:
                missing.append(self.now)
                self.info.pop("current")
            else:
                self.info["current"] = 18500

        self._run_comparisons(755, on_poll=drop)
        self.assertTrue(missing)
        self.assertFalse(any("Retesting the last clean step" in m for m in self.messages))
        self.assertEqual(self.writes[18:20], [(1050, 1250), (1055, 1250)])

    def test_incomplete_asic_data_aborts_instead_of_preserving_a_partial_ascent(self):
        def drop():
            if len(self.writes) == 3:
                self.info.pop("errorPercentage")

        self._run_comparisons(176, on_poll=drop)
        self.assertEqual(self.writes[:5], [(f, 1250) for f in (1050, 1055, 1060, 1050, 1055)])
        self.assertTrue(any("Incomplete trial telemetry" in m for m in self.messages))

    def test_pool_disconnect_during_shorter_verification_discards_earlier_wins(self):
        interruptions = []

        def drop():
            # After the first shorter A-B-A, interrupt the second ascent.
            self.info["stratumConnected"] = True
            if len(self.writes) == 26 and not interruptions:
                self.info["stratumConnected"] = False
                interruptions.append(self.now)

        self._run_comparisons(1110, on_poll=drop)
        self.assertTrue(interruptions)
        self.assertEqual(self.writes[23:29], [(f, 1250) for f in (1050, 1055, 1060, 1050, 1055, 1060)])
        self.assertTrue(any("Rollback verified at 1050MHz" in m for m in self.messages))
        self.assertEqual(self.writes[27:32], [(f, 1250) for f in (1055, 1060, 1065, 1070, 1050)])
        self.assertTrue(any("Restarting interrupted comparison" in m and "1070 MHz" in m
                            for m in self.messages))

    def test_reconnect_checks_baseline_instead_of_adopting_intermediate_clock(self):
        outages = []

        def disconnect():
            self.read = lambda: self.info.copy()
            if len(self.writes) == 3 and len(outages) < 5:
                outages.append(self.now)
                self.read = lambda: None

        self._run_comparisons(158, on_poll=disconnect)
        self.assertEqual(len(outages), 5)
        self.assertEqual(self.writes[:4], [(f, 1250) for f in (1050, 1055, 1060, 1050)])
        self.assertTrue(any("Rollback verified at 1050MHz" in m for m in self.messages))

    def test_online_poll_gap_cancels_partial_ascent_and_requires_measured_return(self):
        delayed = []
        def pause():
            if len(self.writes) == 3 and not delayed:
                delayed.append(self.now)
                self.now += 15
        self._run_comparisons(180, on_poll=pause)
        self.assertEqual(len(delayed), 1)
        self.assertEqual(self.writes[:5], [(f, 1250) for f in (1050, 1055, 1060, 1050, 1055)])
        self.assertTrue(any("Polling gap during comparison" in m for m in self.messages))
        self.assertTrue(any("Rollback verified at 1050MHz" in m for m in self.messages))

    def _stall(self, count, *, seconds=14, at=((3, 10),), after=lambda: None, write=None):
        """Freeze the controller at (step, poll) while the miner works on."""
        self.info["sharesRejectedReasons"] = []
        polls, lost = Counter(), []

        def pause():
            step = len(self.writes)
            polls[step] += 1
            if (step, polls[step]) in at:
                lost.append(self.now)
                self.now += seconds - 5
            self.info["uptimeSeconds"] += len(lost) * (seconds - 5)
            if lost:
                after()

        self._run_comparisons(count, on_poll=pause, write=write)
        self.assertEqual(len(lost), len(at))
        return lost

    def test_stalled_controller_keeps_the_comparison_and_restarts_only_its_window(self):
        sent = []

        def write(f, v):
            sent.append(self.now)
            self.info.update(frequency=f, coreVoltage=v, actualFrequency=f, coreVoltageActual=v - 7)
            return True, "ack"

        # One stall is allowed in each window, so a second step may stall too.
        lost = self._stall(330, at=((3, 10), (5, 20)), write=write)
        self.assertEqual(self.writes[:7], [(f, 1250) for f in (1050, 1055, 1060, 1065, 1070, 1075, 1050)])
        self.assertEqual(sum("Controller paused for 14s" in m for m in self.messages), 2)
        self.assertFalse(any("Rollback" in m or "Polling gap" in m for m in self.messages))
        # The partial windows earn nothing. Each next step waits for a full new one.
        self.assertGreaterEqual(sent[3] - lost[0], 180)
        self.assertGreaterEqual(sent[5] - lost[1], 180)

    def test_stall_ends_the_comparison_without_proof_that_the_miner_ran_on(self):
        def reject():
            self.info.update(sharesRejected=1, sharesRejectedReasons=[{"message": "Stale", "count": 1}])

        cases = dict(
            reboot=dict(after=lambda: self.info.update(uptimeSeconds=20), back=(800, 1175)),
            rejected=dict(after=reject),
            reset=dict(after=lambda: self.info.update(sharesAccepted=3)),
            changed=dict(after=lambda: self.info.update(frequency=1055, actualFrequency=1055)),
            unknown=dict(after=lambda: self.info.pop("sharesRejectedReasons", None)),
            long=dict(seconds=36),
            repeated=dict(at=((3, 10), (3, 20)), kept=1))
        for name, case in cases.items():
            with self.subTest(name):
                self.setUp()
                back, kept = case.pop("back", (1050, 1250)), case.pop("kept", 0)
                self._stall(180, **case)
                self.assertEqual(self.writes[:4], [(1050, 1250), (1055, 1250), (1060, 1250), back])
                self.assertTrue(any("Polling gap during comparison" in m for m in self.messages))
                self.assertEqual(sum("Controller paused" in m for m in self.messages), kept)

    def _held_up(self, seconds, step=3, poll=10):
        """Hold one step of the loop, as a busy disk pool does with every write."""
        record, polls, held = autotune.OperatingHistory.record, Counter(), []

        def slow(history, *args, **kwargs):
            polls[len(self.writes)] += 1
            if len(self.writes) == step and polls[step] == poll:
                held.append(seconds)
                self.now += seconds
            return record(history, *args, **kwargs)

        def run_on():  # The miner works through the pause.
            self.info["uptimeSeconds"] += sum(held)

        self.info["sharesRejectedReasons"] = []
        with patch.object(autotune.OperatingHistory, "record", slow):
            self._run_comparisons(330, on_poll=run_on)
        self.assertEqual(len(held), 1)

    def test_a_disk_pause_counts_toward_the_wait_for_the_next_reading(self):
        # On December 28 every write to the storage pool stalled for 8 s. With the full
        # 5 s wait on top the next reading came after 13 s, and 12 s is a polling gap.
        self._held_up(8)
        self.assertEqual(self.writes[:7], [(f, 1250) for f in (1050, 1055, 1060, 1065, 1070, 1075, 1050)])
        self.assertFalse(any("paused" in m or "Polling gap" in m for m in self.messages))

    def test_a_longer_pause_is_still_noticed(self):
        self._held_up(14)
        self.assertTrue(any("Controller paused for 14s" in m for m in self.messages))

    def test_an_unreachable_miner_is_still_asked_at_the_usual_pace(self):
        waits = []

        def slow_failure():
            if len(self.writes) == 3 and len(waits) < 5:
                self.read = lambda: self.__setattr__("now", self.now + 4)
                waits.append(self.now)
            else:
                self.read = lambda: self.info.copy()

        self._run_comparisons(158, on_poll=slow_failure)
        self.assertEqual({round(b - a, 1) for a, b in zip(waits, waits[1:])}, {9.0})

    def test_lost_acknowledgement_and_stuck_rollback_never_authorize_higher_clock(self):
        def write(f, v):
            if len(self.writes) <= 4:
                self.info.update(frequency=f, coreVoltage=v, actualFrequency=f, coreVoltageActual=v - 7)
            if len(self.writes) >= 4:
                return False, "lost acknowledgement or refused reduction"
            return True, "ack"

        self._run_comparisons(210, write=write)
        self.assertEqual(self.info["frequency"], 1065)
        self.assertGreater(len(self.writes), 5)
        self.assertEqual(set(self.writes[4:]), {(1050, 1250)})
        self.assertFalse(any("Rollback verified" in m for m in self.messages))

    def _pending_boot_rollback(self, *, stuck, live=None, reference=None):
        self.miner.update(recovery_freq=525, recovery_volt=1150)
        self.info.update(maxPower=40, version="v2.15.4", sharesAccepted=0, sharesRejected=0,
                         uptimeSeconds=60, frequency=525, coreVoltage=1150, actualFrequency=525,
                         coreVoltageActual=1142, hashRate=1060, expectedHashrate=1071, current=10300,
                         power=16.7, hashrateMonitor={"asics": [{"domains": [260, 265, 270, 265]}]})
        if stuck:
            self.info.update(live or dict(actualFrequency=1135, hashRate=4.295))
        original = autotune.TimingMarginController
        instances = []

        def seeded(*args, **kwargs):
            timer = original(*args, **kwargs)
            timer.require_reduction(
                OperatingPoint(525, 1150),
                reference=reference or dict(frequency=1135, coreVoltage=1335, actualFrequency=50,
                                            coreVoltageActual=1328))
            timer = original(*args, **kwargs)  # Load the persisted state across a controller change.
            instances.append(timer)
            return timer

        def tick(remaining):
            self.info["uptimeSeconds"] += 5
            if not stuck:
                self.info["sharesAccepted"] += 1

        with patch.object(autotune, "TimingMarginController", side_effect=seeded):
            self.run_polls(48 if stuck else 26, write=lambda *_: (True, "ack"), on_poll=tick)
        self.assertFalse(self.restarts)
        self.assertFalse(self.pauses)
        return instances[0].pending_rollback

    def test_inherited_boot_clock_requires_fresh_work_before_confirming_rollback(self):
        pending = self._pending_boot_rollback(stuck=False)
        self.assertEqual(self.writes, [], self.messages[-6:])
        self.assertIsNone(pending, self.messages[-6:])
        self.assertTrue(any("Rollback verified at 525MHz" in line for line in self.messages))

    def test_firmware_ack_with_stuck_clock_cannot_release_boot_rollback(self):
        self.assertEqual(self._pending_boot_rollback(stuck=True), OperatingPoint(525, 1150))
        self.assertGreater(len(self.writes), 1)
        self.assertEqual(set(self.writes), {(525, 1150)})
        self.assertFalse(any("Rollback verified" in line for line in self.messages))

    def test_inherited_unpowered_reference_is_requalified_without_a_write(self):
        reference = dict(frequency=1045, coreVoltage=1290, actualFrequency=50, coreVoltageActual=21)
        self.assertIsNone(self._pending_boot_rollback(stuck=False, reference=reference), self.messages[-6:])
        self.assertEqual(self.writes, [], self.messages[-6:])
        self.assertTrue(any("Rollback verified at 525MHz" in line for line in self.messages))

    def test_inherited_drifting_clock_is_requalified_without_a_write(self):
        reference = dict(frequency=1040, coreVoltage=1205, actualFrequency=140, coreVoltageActual=1198)
        self.assertIsNone(self._pending_boot_rollback(stuck=False, reference=reference), self.messages[-6:])
        self.assertEqual(self.writes, [], self.messages[-6:])
        self.assertTrue(any("Rollback verified at 525MHz" in line for line in self.messages))

    def test_drifting_reference_never_releases_a_clock_or_core_that_did_not_follow(self):
        reference = dict(frequency=1040, coreVoltage=1205, actualFrequency=140, coreVoltageActual=1198)
        for live in (dict(actualFrequency=1040, hashRate=2100), dict(coreVoltageActual=1198)):
            with self.subTest(live=live):
                self.setUp()
                pending = self._pending_boot_rollback(stuck=True, reference=reference, live=live)
                self.assertEqual(pending, OperatingPoint(525, 1150))
                self.assertFalse(any("Rollback verified" in line for line in self.messages))

    def test_unpowered_reference_never_releases_a_core_still_at_the_old_voltage(self):
        reference = dict(frequency=1045, coreVoltage=1290, actualFrequency=50, coreVoltageActual=21)
        pending = self._pending_boot_rollback(stuck=True, reference=reference, live=dict(coreVoltageActual=1284))
        self.assertEqual(pending, OperatingPoint(525, 1150))
        self.assertEqual(set(self.writes), {(525, 1150)})
        self.assertFalse(any("Rollback verified" in line for line in self.messages))

    def test_pool_loss_power_down_returns_to_tuning_from_the_safe_pair(self):
        """Replay the readings from the 601 on Dec 25, 2026 after its 05:00 outage."""
        self.miner.update(recovery_freq=525, recovery_volt=1150)
        self.cfg["voltage_step"] = 5
        down = [None] * 26 + [dict(actualFrequency=f) for f in (975, 568.75, 262.5, 50)] + [None] * 2
        off = dict(hashRate=0, temp=-1, vrTemp=16, power=5, current=-321.3, errorPercentage=64.3)
        down += [dict(off, actualFrequency=f, coreVoltageActual=mv, expectedHashrate=e)
                 for f, mv, e in ((50, 21, 0), (387.5, 19, 2131.8), (700, 19, 2131.8), (1018.75, 19, 2131.8))]
        healthy = dict(temp=45, vrTemp=55, power=26, current=18500)
        started = []

        def write(f, v):
            self.info.update(frequency=f, coreVoltage=v)
            if not started or not down:
                self.info.update(actualFrequency=f, coreVoltageActual=v - 7)
            return True, "ack"

        def outage():
            self.read = lambda: self.info.copy()
            if len(self.writes) == 3 and not started:
                started.append(len(self.writes))
            if started and down:
                reading = down.pop(0)
                if reading is None:
                    self.read = lambda: None
                else:
                    self.info.update(reading)
            elif started:
                self.info.update(healthy, actualFrequency=self.info["frequency"],
                                 coreVoltageActual=self.info["coreVoltage"] - 7)

        self._run_comparisons(420, write=write, on_poll=outage)
        self.assertFalse(down)
        self.assertFalse(self.restarts)
        self.assertIn((525, 1150), self.writes)
        self.assertTrue(any("Rollback verified at 525MHz" in m for m in self.messages), self.messages[-6:])
        after = self.writes[self.writes.index((525, 1150)):]
        climb = [w for w in after if w != (525, 1150)]
        self.assertTrue(climb, self.messages[-6:])
        # Leave the safe pair one bounded move at a time.
        self.assertTrue(climb[0][0] - 525 <= 25 and climb[0][1] - 1150 <= 5, climb[:3])
        self.assertLess(after.count((525, 1150)), 6, after)

    def test_inherited_power_change_interrupts_an_active_timing_trial(self):
        def inject_trial(timer, **kwargs):
            if self.now == 1800000000:
                timer.active_trial = dict(origin=OperatingPoint(1050, 1245).as_dict(),
                                          target=OperatingPoint(1050, 1250).as_dict())

        def change():
            self.cfg["hypertune_timing_max_power_fraction"] = 0.92

        with patch.object(autotune.TimingMarginController, "poll_deadline", inject_trial):
            self._run_comparisons(15, on_poll=change)
        self.assertEqual(self.writes, [(1050, 1250), (1045, 1245)])
        self.assertTrue(any("Rollback verified at 1045MHz" in m for m in self.messages))

    def test_bridge_uses_full_windows_and_respects_configured_cap(self):
        self.run_polls(36)
        self.assertEqual(self.writes, [(800, 1175), (825, 1175)], self.messages[-6:])

    def thermal_window(self, *, asic=30, vr=24, rise=0, tick=None, extra=None):
        self.info.update(temp=asic, vrTemp=vr)
        def trend(remaining):
            i = 36 - remaining
            self.info.update(temp=asic + i * rise / 12,
                             vrTemp=vr + int(tick is not None and i >= tick))
            if extra:
                extra(i)
        self.run_polls(36, on_poll=trend)
        return self.writes[1:]

    def test_sustained_search_uses_bands_on_the_initial_ramp(self):
        self.miner["policy_overrides"]["hypertune_sustained_search_enabled"] = True
        self.assertEqual(self.thermal_window(asic=46, vr=55, rise=0.42, tick=18),
                         [(825, 1175)], self.messages[-6:])

    def test_sustained_search_cannot_accelerate_through_a_fresh_hot_peak(self):
        self.miner["policy_overrides"]["hypertune_sustained_search_enabled"] = True
        def peak(i):
            if i == 18:
                self.info["temp"] = 66
        self.assertEqual(self.thermal_window(asic=64, vr=55, extra=peak), [])

    def test_cool_gentle_asic_rise_uses_full_step(self):
        self.assertEqual(self.thermal_window(rise=0.204), [(825, 1175)], self.messages[-5:])

    def test_one_settled_integer_regulator_tick_only_enables_clock(self):
        self.assertEqual(self.thermal_window(rise=0.08, tick=19), [(825, 1175)], self.messages[-5:])
        self.assertTrue(any("regulator temperature step settled" in m for m in self.messages))

    def test_manual_full_fan_allows_a_fine_step_with_cool_rising_sensors(self):
        self.miner["policy_overrides"]["fan_telemetry_enabled"] = True
        self.info.update(fanspeed=100, fanrpm=6000, autofanspeed=0)
        self.assertEqual(self.thermal_window(tick=18, rise=0.125), [(805, 1175)])

    def test_manual_full_fan_still_needs_tachometer_and_headroom(self):
        self.miner["policy_overrides"]["fan_telemetry_enabled"] = True
        self.info.update(fanspeed=100, fanrpm=100, autofanspeed=0)
        self.assertEqual(self.thermal_window(tick=18, rise=0.125), [])

    def test_manual_full_fan_still_needs_regulator_reserve(self):
        self.miner["policy_overrides"]["fan_telemetry_enabled"] = True
        self.info.update(fanspeed=100, fanrpm=6000, autofanspeed=0)
        self.assertEqual(self.thermal_window(vr=80, tick=18), [])

    def test_recent_tick_allows_only_a_fine_step(self):
        self.assertEqual(self.thermal_window(tick=26), [(805, 1175)])

    def test_ongoing_regulator_warming_allows_a_fine_step_when_cool(self):
        def another_tick(i):
            if i >= 22:
                self.info["vrTemp"] += 1
        self.assertEqual(self.thermal_window(tick=11, extra=another_tick), [(805, 1175)])

    def test_cool_bridge_allows_continuous_warming(self):
        self.assertEqual(self.thermal_window(rise=0.40), [(805, 1175)])

    def test_cool_bridge_allows_simultaneous_warming(self):
        self.assertEqual(self.thermal_window(rise=0.2, tick=18), [(805, 1175)])

    def test_cool_bridge_respects_stricter_user_trend(self):
        self.cfg["hypertune_max_vr_temperature_slope_c_per_min"] = 0.1
        self.assertEqual(self.thermal_window(tick=18), [])

    def test_cool_bridge_respects_small_step_limit(self):
        self.miner["policy_overrides"]["hypertune_bridge_frequency_step_mhz"] = 5
        self.assertEqual(self.thermal_window(tick=18), [(805, 1175)])

    def test_cool_bridge_preserves_warm_threshold(self):
        self.assertEqual(self.thermal_window(asic=46, rise=0.2), [(805, 1175)])

    def test_cool_bridge_preserves_regulator_reserve_for_fast_steps(self):
        self.assertEqual(self.thermal_window(vr=55, tick=18), [(805, 1175)])

    def test_cool_bridge_respects_fast_step_current_reserve(self):
        self.info.update(current=19600)
        self.assertEqual(self.thermal_window(tick=18), [(805, 1175)])

    def test_cool_bridge_does_not_waive_current_forecast(self):
        self.info.update(current=24600)
        self.assertEqual(self.thermal_window(tick=18), [])

    def test_cool_bridge_respects_fast_step_error_limit(self):
        self.info.update(errorPercentage=0.6)
        self.assertEqual(self.thermal_window(tick=18), [(805, 1175)])

    def test_cool_bridge_does_not_waive_errors(self):
        self.info.update(errorPercentage=1.1)
        self.assertFalse(any(f > 800 for f, v in self.thermal_window(tick=18)))

    def test_cool_bridge_uses_the_whole_power_window(self):
        def spike(i):
            self.info["power"] = 31 if i == 8 else 26
        self.assertEqual(self.thermal_window(tick=18, extra=spike), [(805, 1175)])

    def test_cool_bridge_does_not_accelerate_on_a_warming_tail(self):
        def heat(i):
            if i > 30:
                self.info["temp"] += (i - 30) * 0.10
        self.assertEqual(self.thermal_window(tick=18, extra=heat), [(805, 1175)])

    def test_repeated_settled_regulator_ticks_need_no_preflight_exception(self):
        self.info.update(temp=30, vrTemp=24)
        def two_ticks(remaining):
            i = 72 - remaining
            self.info.update(vrTemp=24 + int(i >= 18) + int(i >= 54))
        self.run_polls(72, on_poll=two_ticks)
        self.assertEqual(self.writes, [(800, 1175), (825, 1175), (850, 1175)], self.messages[-6:])

    def test_plateau_cannot_be_converted_to_an_upward_voltage_write(self):
        redirect = dict(allowed=True, redirected=True, point=OperatingPoint(800, 1180),
                        reason="measured voltage floor")
        with patch.object(autotune.TimingMarginController, "review_candidate", return_value=redirect) as review:
            self.assertEqual(self.thermal_window(tick=18), [])
            review.assert_called_once()
        self.assertTrue(any("fully qualified voltage" in m for m in self.messages))

    def test_cool_bridge_does_not_override_other_gates(self):
        self.info.update(voltage=4800)
        self.cfg["recovery_min_input_voltage_mv"] = 5000
        self.assertFalse(any(f > 800 or v > 1175 for f, v in self.thermal_window(tick=18)))

    def test_cool_bridge_respects_active_cooling_warning(self):
        def warning(monitor, *_, **__):
            monitor.warning = "Check airflow"
        with patch.object(autotune.CoolingMonitor, "compare", warning):
            self.assertEqual(self.thermal_window(tick=18), [(805, 1175)])

    def test_synthetic_ramp_reaches_floor_without_voltage_increases(self):
        def track(frequency, voltage):
            self.info.update(frequency=frequency, actualFrequency=frequency,
                             expectedHashrate=2.04 * frequency, hashRate=2.03 * frequency,
                             current=frequency * 21, power=frequency * 0.032,
                             hashrateMonitor={"asics": [{"domains": [frequency * 0.5075] * 4}]})
            return True, "ack"
        self.run_polls(36 * 8, write=track)
        self.assertEqual(self.writes, [(f, 1175) for f in range(800, 1001, 25)], self.messages[-6:])

    def test_sustained_warning_retreats(self):
        self.cfg["recovery_safe_start_enabled"] = False
        self.info.update(current=25200)
        self.run_polls(4)
        self.assertEqual(self.writes, [(1050, 1250), (1025, 1250)], self.messages[-6:])

    def test_last_sample_spike_does_not_reset_to_startup_or_advance(self):
        self.cfg["recovery_safe_start_enabled"] = False
        self.info.update(hashRate=2100, expectedHashrate=2142)
        def spike(remaining):
            if remaining == 1:
                self.info.update(current=25200)
        self.run_polls(36, on_poll=spike)
        self.assertEqual(self.writes, [(1050, 1250)], self.messages[-6:])

    def test_load_recovery_retreats_on_collapsed_domain_without_more_voltage(self):
        self.cfg["recovery_safe_start_enabled"] = False
        self.info.update(current=25200, expectedHashrate=2140, hashRate=2100)
        def collapse(remaining):
            if remaining == 82:
                self.info.update(current=22800, expectedHashrate=2091, hashRate=1550,
                                 hashrateMonitor={"asics": [{"domains": [520, 515, 515, 0]}]})
        self.run_polls(85, on_poll=collapse)
        self.assertEqual(self.writes[:2], [(1050, 1250), (1025, 1250)])
        self.assertGreaterEqual(len(self.writes), 3, self.messages[-6:])
        self.assertTrue(all(f < 1025 and v <= 1250 for f, v in self.writes[2:]))
        self.assertTrue(any("domain collapse" in m for m in self.messages))

    def seed_checkpoint(self):
        self.cfg["recovery_safe_start_enabled"] = False
        self.info.update(frequency=1050, actualFrequency=1050, coreVoltage=1250,
                         coreVoltageActual=1242, current=22750, hashRate=2130, expectedHashrate=2142,
                         uptimeSeconds=2000, hashrateMonitor={"asics": [{"domains": [530]*4}]})
        def tick(remaining):
            self.info["uptimeSeconds"] += 5
        with patch.object(autotune.HypertuneController, "observe",
                          lambda tuner, *args, **kw: tuner._hold("qualified test hold")):
            self.run_polls(109, on_poll=tick)
        self.assertEqual(self.writes, [(1050, 1250)], self.messages[-6:])
        self.writes.clear()
        self.cfg["recovery_safe_start_enabled"] = True

    def test_operator_reboot_can_use_silver_only_after_restart_and_destination_soaks(self):
        self._run_operator_climb(outage=True)

    def test_operator_reboot_between_two_successful_polls_still_needs_verification(self):
        self._run_operator_climb(outage=False)

    def _run_operator_climb(self, *, outage):
        from tests.test_recovery_planner import qualify
        start = self.now
        snapshots = []
        self.cfg.update(hardened_profile_post_restart_soak_seconds=180,
                        hardened_profile_recovery_soak_seconds=360,
                        hardened_profile_require_weather_match=False)
        if outage:
            self.read = lambda: None if start + 30 <= self.now < start + 40 else self.info.copy()
        target = OperatingPoint(1055, 1250)

        def poll():
            if self.now == start + 25:
                registry = next(iter(autotune._active_hardened_registries.values()))
                qualify(registry, target, 2100, restart=False)
                profile = registry._profile(target)
                profile["evidence"].update(since_failure_longest_streak_seconds=7200,
                    consecutive_eligible_windows=3, last_eligible_at_epoch=start - 100)
                profile["restart_tests"]["history"] = [dict(outcome="passed",
                    completed_at_epoch=start - 120, test_id="silver", point=target.as_dict())]
                autotune._register_planned_restart(self.miner["ip"], operator=True)
            if self.now >= start + 40:
                self.info["uptimeSeconds"] = self.now - start - 29
            for meta in autotune._active_device_metadata.values():
                stage = meta.get("clean_restart", {})
                if stage.get("tier") and (not snapshots or stage != snapshots[-1][1]):
                    snapshots.append((self.now - start, stage))

        self._run_comparisons(145, on_poll=poll, reject_final=False)
        self.assertEqual([s["action"] for _, s in snapshots], ["climbing", "verifying", "completed"])
        self.assertGreaterEqual(snapshots[0][0], 40 + 180)
        self.assertEqual(snapshots[-1][1]["healthy_seconds"], 360)
        self.assertEqual(self.writes, [(1050, 1250), (1055, 1250)])
        self.assertFalse(self.restarts)

    def _prepare_controller(self, count, *, disrupt=False):
        from prepare_update import checked
        results = []

        def observe():
            for key, controller in tuple(autotune._active_hypertune_controllers.items()):
                if not autotune._active_device_metadata[key].get("telemetry"):
                    continue
                if not controller.handoff.requested:
                    autotune.request_maintenance(key, True, prepare_update=True)
                h = controller.handoff.status()
                if h["ready"] or results:
                    state = next(iter(autotune.get_hypertune_status().values()))
                    results.append((checked(state, self.now, h["validator"]), h))
                    if disrupt:
                        self.info["errorPercentage"] = .73

        self._run_comparisons(count, on_poll=observe, reject_final=False)
        self.assertTrue(results)
        self.assertTrue(results[0][0])
        self.assertFalse(self.restarts)
        return results

    def test_bronze_parking_and_actual_replacement_worker_keep_the_same_boot(self):
        from prepare_update import reattached
        candidate = {"point": OperatingPoint(1045, 1250).as_dict(), "tier": {"name": "bronze"}}
        with patch.object(autotune.HardenedProfileRegistry, "tier_target", return_value=candidate):
            ready, before = self._prepare_controller(180)[-1]
        self.assertTrue(ready)
        self.assertEqual(before["tier"], "bronze")
        self.assertEqual(self.writes, [(1050, 1250), (1045, 1250)])
        self.now += 20
        self.info["uptimeSeconds"] += 20
        confirmations = []

        def verify(_):
            for state in autotune.get_hypertune_status().values():
                if state.get("telemetry"):
                    confirmations.append(reattached(state, before, self.now))

        self.run_polls(3, on_poll=verify)
        self.assertTrue(confirmations and all(confirmations))
        self.assertEqual(self.writes, [(1050, 1250), (1045, 1250)])
        self.assertFalse(self.restarts)

    def _prepare_loaded(self, *, watts_at=lambda f: 34, amps_at=lambda f: 23, errors_at=None, count=260):
        """Hold 1050 MHz too close to its limits to reconnect, then ask for an update."""
        ready = []

        def observe():
            f = self.info["frequency"]
            self.info.update(power=watts_at(f), current=amps_at(f) * 1000)
            if errors_at:
                self.info["errorPercentage"] = errors_at(f)
            for key, controller in tuple(autotune._active_hypertune_controllers.items()):
                if not autotune._active_device_metadata[key].get("telemetry"):
                    continue
                if not controller.handoff.requested:
                    autotune.request_maintenance(key, True, prepare_update=True)
                h = controller.handoff.status()
                if h["ready"]:
                    ready.append((h["point"], self.info["frequency"]))

        self._run_comparisons(count, on_poll=observe, reject_final=False)
        return ready

    def test_update_preparation_steps_down_when_current_is_too_high_to_reconnect(self):
        # Warning 25 A: a reconnect needs less than 24.5 A.
        ready = self._prepare_loaded(watts_at=lambda f: 34, amps_at=lambda f: 24.7 - (1050 - f) * .03)
        self.assertEqual(self.writes, [(1050, 1250), (1045, 1250), (1040, 1250)], self.messages[-6:])
        self.assertTrue(any("load is low enough to reconnect" in m for m in self.messages))
        self.assertEqual(ready[0], ({"frequency_mhz": 1040, "voltage_mv": 1250}, 1040))
        self.assertFalse(self.restarts or self.pauses)

    def test_update_preparation_steps_down_when_power_is_too_high_to_reconnect(self):
        # Budget 40 W: a reconnect needs less than 38 W.
        ready = self._prepare_loaded(watts_at=lambda f: 38.1 - (1050 - f) * .05, amps_at=lambda f: 23)
        self.assertEqual(self.writes, [(1050, 1250), (1045, 1250)], self.messages[-6:])
        self.assertEqual(ready[0][1], 1045)

    def test_update_preparation_steps_down_when_errors_are_too_high_to_reconnect(self):
        # Limit 1%: a saved checkpoint needs 0.5% or less. On December 27 the Gamma 601
        # held 0.8% at a light enough load, and the update waited 40 minutes for nothing.
        ready = self._prepare_loaded(errors_at=lambda f: .8 if f >= 1050 else .3)
        self.assertEqual(self.writes, [(1050, 1250), (1045, 1250)], self.messages[-6:])
        self.assertTrue(any("errors are low enough to reconnect" in m for m in self.messages))
        self.assertEqual(ready[0][1], 1045)
        self.assertFalse(self.restarts or self.pauses)

    def test_a_plain_maintenance_hold_keeps_a_loaded_setting(self):

        def observe():
            self.info.update(power=34, current=24700)
            for key, controller in tuple(autotune._active_hypertune_controllers.items()):
                if autotune._active_device_metadata[key].get("telemetry") and not controller.maintenance:
                    autotune.request_maintenance(key, True)

        self._run_comparisons(200, on_poll=observe, reject_final=False)
        self.assertEqual(self.writes, [(1050, 1250)], self.messages[-6:])

    def test_ordinary_checkpoint_handoff_is_revoked_on_high_errors(self):
        results = self._prepare_controller(120, disrupt=True)
        self.assertEqual(results[0][1]["tier"], "checkpoint")
        self.assertFalse(results[-1][0])
        self.assertIn("error", results[-1][1]["reason"].lower())
        self.assertEqual(self.writes, [(1050, 1250)])

    def test_live_checkpoint_skips_write_but_keeps_healthy_soak(self):
        self.seed_checkpoint()
        self.cfg["recovery_startup_soak_seconds"] = 360
        self.run_polls(37)
        self.assertEqual(self.writes, [], self.messages[-8:])
        self.assertTrue(any("Verified live checkpoint" in m for m in self.messages))

    def seed_extended_checkpoint(self):
        self.miner.update(max_watts=44, gamma601_live_budget_w=44, hard_max_watts=44.5)
        self.miner["policy_overrides"].update(
            hypertune_timing_max_power_fraction=.99,
            regulator_current_warning_a=29.5, regulator_current_hard_limit_a=29.8)
        self.info.update(version="v2.15.4", maxPower=40, power=42.35)
        self.seed_checkpoint()
        self.cfg["recovery_startup_soak_seconds"] = 360
        self.info.update(current=28125)

    def test_extended_checkpoint_reattaches_without_writing_or_restarting(self):
        self.seed_extended_checkpoint()
        self.run_polls(4)
        self.assertFalse(self.writes or self.restarts or self.pauses, self.messages[-8:])
        self.assertTrue(any("Verified live checkpoint" in m for m in self.messages))
        self.assertFalse(any("startup health soak verified" in m for m in self.messages))

    def test_extended_checkpoint_rejects_exact_ceiling(self):
        self.seed_extended_checkpoint()
        self.info["power"] = 42.68
        self.run_polls(3)
        self.assertEqual(self.writes, [(800, 1175)], self.messages[-8:])
        self.assertTrue(any("must be below 42.68 W" in m for m in self.messages))

    def test_extended_checkpoint_still_needs_current_margin(self):
        self.seed_extended_checkpoint()
        self.info["current"] = 28910
        self.run_polls(3)
        self.assertEqual(self.writes, [(800, 1175)], self.messages[-8:])
        self.assertTrue(any("Checkpoint rejected" in m for m in self.messages))

    def test_extended_checkpoint_never_applies_to_a_new_miner_boot(self):
        self.seed_extended_checkpoint()
        self.info["uptimeSeconds"] = 15
        self.run_polls(3)
        self.assertEqual(self.writes, [(800, 1175)], self.messages[-8:])
        self.assertTrue(any("miner boot changed" in m for m in self.messages))

    def test_operator_restart_after_extended_handoff_needs_full_silver_soak(self):
        from profile_tiers import tier_status

        self.seed_extended_checkpoint()
        self.cfg.update(hardened_profile_auto_restart_tests_enabled=False,
                        hardened_profile_post_restart_soak_seconds=900)
        point = OperatingPoint(1050, 1250)
        restart_at = None
        levels = {}

        def tick(_):
            nonlocal restart_at
            self.info["uptimeSeconds"] += 5
            for key, registry in tuple(autotune._active_hardened_registries.items()):
                if key not in autotune._active_hypertune_controllers:
                    continue
                if not levels:
                    autotune.request_maintenance(key, True)
                    registry.mark_optimizer_qualified(
                        point, "maximum", summary={"robust_hashrate_ghs": 2130},
                        environment_bucket="test", session_id="test", criteria_version="test",
                        now=self.now)
                tier = tier_status(registry._profile(point), registry.policy, self.now)
                levels.setdefault(tier["name"], self.now)
                if restart_at is None and tier["streak_seconds"] >= 7200:
                    self.assertEqual(tier["name"], "bronze")
                    self.assertEqual(tier["verified_restarts"], 0)
                    restart_at = self.now
                    autotune._register_planned_restart(self.miner["ip"], operator=True)
                    self.info["uptimeSeconds"] = 1

        self.run_polls(1870, on_poll=tick)
        self.assertIsNotNone(restart_at, self.messages[-6:])
        self.assertIn("silver", levels, self.messages[-6:])
        self.assertGreaterEqual(levels["silver"] - restart_at, 900)
        self.assertFalse(self.writes or self.restarts or self.pauses)

    def test_live_checkpoint_honors_tighter_trial_limit(self):
        self.miner["policy_overrides"]["hypertune_timing_max_power_fraction"] = 0.75
        self.seed_checkpoint()
        self.info["power"] = 34
        self.run_polls(3)
        self.assertEqual(self.writes, [(800, 1175)])
        self.assertTrue(any("Checkpoint rejected" in m for m in self.messages))

    def test_marginal_checkpoint_rate_gets_one_verified_poll_and_full_soak(self):
        self.seed_checkpoint()
        self.cfg["recovery_startup_soak_seconds"] = 360
        self.info.update(hashRate=1900)
        def fresh(remaining):
            self.info.update(hashRate=2130, uptimeSeconds=self.info["uptimeSeconds"] + 5)
        self.run_polls(37, on_poll=fresh)
        self.assertEqual(self.writes, [], self.messages[-8:])
        self.assertEqual(sum("Checking one fresh poll" in msg for msg in self.messages), 1)
        self.assertTrue(any("Verified live checkpoint" in msg for msg in self.messages))
        self.assertFalse(any("startup health soak verified" in msg for msg in self.messages))
        self.assertFalse(self.restarts)

    def test_repeated_low_checkpoint_readings_revert_to_safe_start(self):
        for reading, reason in ((dict(hashRate=1900), "live hashrate below checkpoint minimum"),
                                (dict(errorPercentage=0.6), "outside the checkpoint limit")):
            with self.subTest(**reading):
                self.setUp()
                self.seed_checkpoint()
                self.info.update(reading)
                def fresh(remaining):
                    self.info["uptimeSeconds"] += 5
                self.run_polls(6, on_poll=fresh)
                self.assertEqual(self.writes, [(800, 1175)])
                self.assertEqual(sum("Checking one fresh poll" in msg for msg in self.messages), 3)
                self.assertTrue(any("Checkpoint rejected" in msg and reason in msg for msg in self.messages))

    def test_scattered_error_and_power_readings_reconnect_on_a_clean_poll(self):
        readings = [dict(errorPercentage=0.6, power=42.3), dict(errorPercentage=0.3, power=42.9),
                    dict(errorPercentage=0.7, power=42.7), dict(errorPercentage=0.4, power=42.5)]
        self.seed_extended_checkpoint()
        self.info.update(readings.pop(0))

        def fresh(remaining):
            self.info["uptimeSeconds"] += 5
            if readings:
                self.info.update(readings.pop(0))

        self.run_polls(6, on_poll=fresh)
        self.assertEqual(self.writes, [], self.messages[-8:])
        self.assertEqual(sum("Checking one fresh poll" in msg for msg in self.messages), 3)
        self.assertTrue(any("Verified live checkpoint" in msg for msg in self.messages))

    def test_reading_well_outside_a_limit_is_refused_at_once(self):
        for reading in (dict(errorPercentage=1.1), dict(errorPercentage=None), dict(power=43.1),
                        dict(errorPercentage=0.6, vrTemp=84), dict(errorPercentage=0.6, current=28910)):
            with self.subTest(**reading):
                self.setUp()
                self.seed_extended_checkpoint()
                self.info.update(reading)
                self.run_polls(3)
                self.assertEqual(self.writes, [(800, 1175)], self.messages[-8:])
                self.assertFalse(any("Checking one fresh poll" in msg for msg in self.messages))

    def test_checkpoint_retry_rechecks_health_even_if_work_recovers(self):
        self.seed_checkpoint()
        self.info.update(hashRate=1900)
        def fresh(remaining):
            if remaining == 3:
                self.info.update(hashRate=2130, errorPercentage=1.1, uptimeSeconds=self.info["uptimeSeconds"] + 5)
        self.run_polls(4, on_poll=fresh)
        self.assertEqual(self.writes, [(800, 1175)])
        self.assertTrue(any("outside the checkpoint limit" in msg for msg in self.messages))

    def test_checkpoint_retry_rejects_a_reset(self):
        self.seed_checkpoint()
        self.info.update(hashRate=1900)
        def fresh(remaining):
            self.info.update(hashRate=2130, uptimeSeconds=1)
        self.run_polls(4, on_poll=fresh)
        self.assertEqual(self.writes, [(800, 1175)])
        self.assertTrue(any("lacked fresh telemetry" in msg for msg in self.messages))

    def test_marginal_hash_and_hot_regulator_do_not_get_a_retry(self):
        self.seed_checkpoint()
        self.info.update(hashRate=1900, vrTemp=68)
        self.run_polls(3)
        self.assertEqual(self.writes, [(800, 1175)])
        self.assertFalse(any("Checking one fresh poll" in msg for msg in self.messages))

    def test_substantial_hash_loss_never_gets_a_checkpoint_retry(self):
        self.seed_checkpoint()
        self.info.update(hashRate=1700)
        self.run_polls(3)
        self.assertEqual(self.writes, [(800, 1175)])
        self.assertFalse(any("Checking one fresh poll" in msg for msg in self.messages))

    def test_live_checkpoint_rejected_on_device_reset(self):
        self.seed_checkpoint()
        self.info.update(uptimeSeconds=100)
        self.run_polls(3)
        self.assertEqual(self.writes, [(800, 1175)])
        self.assertTrue(any("Checkpoint rejected" in m for m in self.messages))

    def test_live_checkpoint_rejected_on_hotter_regulator(self):
        self.seed_checkpoint()
        self.info.update(vrTemp=68)
        self.run_polls(3)
        self.assertEqual(self.writes, [(800, 1175)])

    def test_external_fan_loss_at_fixed_load_derates_early(self):
        self.cfg["recovery_safe_start_enabled"] = False
        self.info.update(hashRate=2130, expectedHashrate=2142)
        def warm(remaining):
            if remaining < 9:
                self.info.update(temp=self.info["temp"] + 1.5, vrTemp=self.info["vrTemp"] + 2)
        self.run_polls(34, on_poll=warm)
        self.assertEqual(self.writes, [(1050, 1250), (800, 1175)], self.messages[-8:])
        self.assertTrue(any("rapid heating" in m for m in self.messages))

    def test_persistent_overcurrent_reduces_without_automatic_reboot(self):
        self.cfg["recovery_safe_start_enabled"] = False
        def trip(remaining):
            if not self.info["miningPaused"]:
                self.info.update(current=27400)
        self.run_polls(15, on_poll=trip)
        self.assertEqual(self.writes, [(1050, 1250), (800, 1175)], self.messages[-8:])
        self.assertEqual(self.restarts, [])
        self.assertEqual(len(self.pauses), 1)
        self.assertTrue(any("Emergency pause verified" in m for m in self.messages))
        self.assertEqual(sum("CRASH RECOVERY" in m for m in self.messages), 1)

    def test_hot_recovery_load_requests_and_confirms_pause_without_resuming(self):
        self.cfg["recovery_safe_start_enabled"] = False
        self.info.update(version="v2.15.4")
        def fail(remaining):
            self.info.update(vrTemp=94 if remaining > 10 else 48)
        self.run_polls(23, on_poll=fail)
        self.assertEqual(self.writes, [(1050, 1250), (800, 1175)])
        self.assertEqual(len(self.pauses), 1)
        self.assertTrue(self.info["miningPaused"])
        self.assertTrue(any("Emergency pause verified" in m for m in self.messages))
        self.assertEqual(self.restarts, [])

    def test_emergency_ignores_one_spike(self):
        self.cfg["recovery_safe_start_enabled"] = False
        def spike(remaining):
            self.info.update(temp=69 if remaining == 12 else 50)
        self.run_polls(15, on_poll=spike)
        self.assertEqual(self.writes, [(1050, 1250), (800, 1175)])
        self.assertFalse(self.pauses)

    def test_ignored_emergency_pause_retries_with_backoff_without_reboot(self):
        self.cfg["recovery_safe_start_enabled"] = False
        self.ignore_pause = True
        self.run_polls(20, on_poll=lambda _: self.info.update(temp=70))
        self.assertEqual(self.writes, [(1050, 1250), (800, 1175)])
        self.assertEqual([b-a for a, b in zip(self.pauses, self.pauses[1:])], [10, 20, 40])
        self.assertFalse(any("Emergency pause verified" in m for m in self.messages))
        self.assertFalse(self.restarts)

    def test_missing_current_must_persist_and_cannot_authorize_an_increase(self):
        self.cfg["recovery_safe_start_enabled"] = False
        def blind(remaining):
            self.info.update(current=None if remaining in {17, 16, 9, 8, 7} else 18500)
            if remaining == 9:
                self.assertEqual(self.writes, [(1050, 1250)])
        self.run_polls(20, on_poll=blind)
        self.assertEqual(self.writes, [(1050, 1250), (800, 1175)])
        self.assertFalse(self.pauses)

    def test_firmware_pool_power_down_does_not_prompt_reboot_or_derating(self):
        self.cfg["recovery_safe_start_enabled"] = False
        def idle(remaining):
            self.info.update(poolConnectionInfo="IPv4 (TLS)", actualFrequency=50, expectedHashrate=0,
                             coreVoltageActual=0, hashRate=0, power=5, current=0)
        self.run_polls(80, on_poll=idle)
        self.assertFalse(self.restarts)
        self.assertFalse(self.pauses)
        self.assertEqual(self.writes, [(1050, 1250)])
        self.assertFalse(any("CRASH RECOVERY" in m for m in self.messages))

    def test_unacknowledged_fault_reduction_does_not_reboot_at_high_load(self):
        self.cfg["recovery_safe_start_enabled"] = False
        self.info.update(frequency=1050, actualFrequency=1050, coreVoltage=1250, coreVoltageActual=1242)
        def trip(remaining):
            self.info.update(power_fault="Power Fault Detected.")
        self.run_polls(20, write=lambda *_: (True, "ignored"), on_poll=trip)
        self.assertEqual(self.restarts, [])
        self.assertGreaterEqual(self.writes.count((800, 1175)), 2, self.messages[-8:])
        self.assertTrue(all(f == 800 and v == 1175 for f, v in self.writes[1:]))

    def test_api_outage_in_voltage_trial_discards_evidence_and_derates_on_reconnect(self):
        self.cfg["recovery_safe_start_enabled"] = False
        self.info.update(frequency=1050, actualFrequency=1050, coreVoltage=1250, coreVoltageActual=1242,
                         hashRate=2130, expectedHashrate=2142)
        def inject_trial(timer, **kwargs):
            if self.now == 1800000000:
                timer.active_trial = dict(origin=OperatingPoint(1050, 1245).as_dict(),
                                          target=OperatingPoint(1050, 1250).as_dict())
        self.read = lambda: None if 1800000005 <= self.now <= 1800000020 else self.info.copy()
        with patch.object(autotune.TimingMarginController, "poll_deadline", inject_trial):
            self.run_polls(15)
        self.assertEqual(self.writes, [(1050, 1250), (1045, 1245)], self.messages[-8:])
        self.assertTrue(any("Rollback verified" in m for m in self.messages))

    def test_pool_disconnect_blocks_probes_but_not_derates(self):
        self.cfg["recovery_safe_start_enabled"] = False
        self.info.update(hashRate=2130, expectedHashrate=2142, stratumConnected=False)
        def hot(remaining):
            if remaining == 1:
                self.info.update(vrTemp=91)
        self.run_polls(75, on_poll=hot)
        self.assertEqual(len(self.writes), 2, self.messages[-8:])
        self.assertLess(self.writes[-1][0], 1050)

    def test_unmoved_fine_clock_is_rolled_back_without_yielding_worker(self):
        self.miner["policy_overrides"]["hypertune_bridge_frequency_step_mhz"] = 5
        def register_only(f, v):
            self.info.update(frequency=f, coreVoltage=v)
            return True, "ack"
        self.run_polls(68, write=register_only)
        self.assertEqual(self.writes, [(800, 1175), (805, 1175), (800, 1175)], self.messages[-6:])
        self.assertTrue(any("Setting unverified" in m for m in self.messages))
        self.assertTrue(any("Rollback verified" in m for m in self.messages))

    def test_unmoved_vcore_does_not_verify_protection_even_after_restart(self):
        self.cfg["recovery_safe_start_enabled"] = False
        self.info.update(frequency=1050, actualFrequency=1050, coreVoltage=1250, coreVoltageActual=1242)
        def expire_once(timer, **kwargs):
            if not timer.pending_rollback:
                timer.require_reduction(OperatingPoint(1050, 1245))
        def register_only(f, v):
            self.info.update(coreVoltage=v)
            return True, "ack"
        with patch.object(autotune.TimingMarginController, "poll_deadline", expire_once):
            self.run_polls(4, write=register_only)
        self.assertEqual(self.writes[-1], (1050, 1245))
        self.writes.clear()
        self.run_polls(4, write=register_only)
        self.assertNotIn((1050, 1250), self.writes)
        self.assertFalse(any("Rollback verified" in m for m in self.messages))
        self.info.update(coreVoltageActual=1237)
        self.run_polls(4, write=register_only)
        self.assertTrue(any("Rollback verified" in m for m in self.messages))

    def test_ignored_protective_write_retries_even_after_verification_timeout(self):
        self.cfg["recovery_safe_start_enabled"] = False
        self.info.update(current=25200, frequency=1050, coreVoltage=1250,
                         actualFrequency=1050, coreVoltageActual=1242)
        self.run_polls(11, write=lambda *_: (True, "ack without change"))
        self.assertEqual(self.writes, [(1050, 1250), (1025, 1250), (1025, 1250)], self.messages[-6:])

    def test_fast_bridge_disabled_by_instability_and_small_operator_cap(self):
        self.info.update(errorPercentage=0.65)
        self.run_polls(36)
        self.assertEqual(self.writes[-1], (805, 1175), self.messages[-6:])
        self.miner["policy_overrides"]["hypertune_bridge_frequency_step_mhz"] = 5
        self.info.update(errorPercentage=0.05)
        self.run_polls(36)
        self.assertEqual(self.writes[-1], (805, 1175), self.messages[-6:])

    def test_deadline_survives_failure_restart_and_lost_ack(self):
        self.cfg["recovery_safe_start_enabled"] = False
        self.info.update(frequency=1050, actualFrequency=1050, coreVoltage=1250, coreVoltageActual=1242)
        def expire_once(timer, **kwargs):
            if not timer.pending_rollback:
                timer.require_reduction(OperatingPoint(1045, 1225))
        with patch.object(autotune.TimingMarginController, "poll_deadline", expire_once):
            self.run_polls(3, write=lambda f, v: (f == 1050, "simulated timeout"))
        self.assertEqual(self.writes, [(1050, 1250), (1045, 1225), (1045, 1225)], self.messages[-6:])
        self.writes.clear()
        def lost_ack(f, v):
            self.info.update(frequency=f, actualFrequency=f, coreVoltage=v, coreVoltageActual=v - 7)
            return False, "ack lost"
        self.run_polls(4, write=lost_ack)
        self.assertEqual(self.writes, [(1045, 1225)], self.messages[-6:])
        self.assertTrue(any("Rollback verified" in m for m in self.messages))
