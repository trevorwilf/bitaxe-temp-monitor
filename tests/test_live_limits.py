import copy
import threading
import time
import unittest
from unittest.mock import patch

import autotune
import config
import headless
from live_limits import LiveLimits, LimitConflict, MAX_WAIT_SECONDS, TRIP, WARNING
from safety_governor import PRESSURE_FRACTION, PROBE_FRACTION
from tests import test_safety_governor
from tests.test_config import ConfigIsolationMixin


class LiveLimitsTests(ConfigIsolationMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.worker = test_safety_governor.WorkerTests()
        self.worker.setUp()
        self.addCleanup(self.worker.doCleanups)
        self.row = self.worker.miner
        self.row.update(min_freq=1000, max_freq=1200, start_freq=1050,
                        min_volt=1175, max_volt=1300, start_volt=1250,
                        max_temp=68, max_watts=40, hard_max_watts=44, max_vr_temp=90,
                        target_hashrate=2300)
        self.host = self.row["ip"]
        self.device = self.row["device_id"]
        self.info = self.worker.info
        self.info["version"] = "v2.15.4"
        self.other = config._new_miner("Gamma", "192.0.2.11", "Other", "AA:BB:CC:DD:EE:02")
        self.worker.cfg["miners"].append(self.other)
        config.save_config(self.worker.cfg)
        self.client = headless.app.test_client()
        self.path = "/api/autotune/limits/" + self.device
        self.stop = threading.Event()

    def session(self, *, receipt=False):
        return LiveLimits(
            device_id=self.device, host=self.host, info=self.info, miner=self.row,
            config=self.worker.cfg, stop_event=self.stop, power_ceiling=40, receipt_required=receipt,
            bounds=autotune._commission_bounds(self.row),
            limits=dict(asic_c=68, vr_c=90, power_w=40, hard_power_w=44, current_a=25,
                        hard_current_a=27, error_pct=1, frequency_mhz=1200, voltage_mv=1300),
        )

    def propose(self, session, changes):
        payload = dict(revision=session.status()["revision"], changes=changes)
        return session.submit(payload)

    def test_validation_and_firmware_limits(self):
        session = self.session()
        self.assertEqual(session.status()["bounds"][TRIP]["max"], 30)
        for bad in ({}, [], {"ip": self.host}, {"mode": "commission"}, {"policy_overrides": {}},
                    {WARNING: 25.1}, {TRIP: 30.01}, {TRIP: 23}, {WARNING: False},
                    {TRIP: float("inf")}, {TRIP: float("nan")}, {TRIP: "30"}, {TRIP: 27},
                    {"max_freq": 1201.1}, {"max_volt": 1306}, {"max_freq": 1226},
                    {"max_volt": 1249}, {"max_freq": 1049}, {"max_watts": 40.1},
                    {"hard_max_watts": 44.1}, {"hard_max_watts": 39},
                    {"max_temp": 69}, {"max_vr_temp": None}, {"max_error_pct": 1.26},
                    {"target_hashrate": -1}, {"target_hashrate": 10**350}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.propose(session, bad)
        self.info["version"] = "v2.14.2"
        with self.assertRaises(ValueError):
            self.propose(self.session(), {TRIP: 28})
        with self.assertRaises(ValueError):
            self.propose(self.session(receipt=True), {"max_freq": 1210})

    def test_one_edit_per_revision_and_session(self):
        session = self.session()
        revision = session.status()["revision"]
        pending = self.propose(session, {TRIP: 29.5})
        self.assertEqual(pending["active"][TRIP], 27)
        self.assertEqual(pending["saved"][TRIP], 27)
        self.assertFalse(session.ready(time.monotonic() - 1))
        self.assertIsNone(session.commit(time.monotonic() - 1, self.info))
        with self.assertRaises(LimitConflict):
            self.propose(session, {TRIP: 28})
        with patch("live_limits.time.monotonic", return_value=time.monotonic() + MAX_WAIT_SECONDS):
            self.assertEqual(session.status()["state"], "rejected")
        for target in [session, self.session()]:
            with self.assertRaises(LimitConflict):
                target.submit(dict(revision=revision, changes={TRIP: 30}))
        self.stop.set()
        with self.assertRaises(LimitConflict):
            self.propose(session, {TRIP: 30})

    def test_reject_moved_disabled_removed_or_externally_edited_miner(self):
        for change in ({"ip": "192.0.2.17"}, {"enabled": False}, {"mode": "observe"},
                       {"mac": self.other["mac"]}, {"max_temp": 60},
                       {"policy_overrides": {TRIP: 26}}):
            session = self.session()
            self.propose(session, {TRIP: 29})
            data = copy.deepcopy(self.worker.cfg)
            data["miners"][0].update(change)
            config.save_config(data)
            with self.subTest(change=change):
                self.assertIsNone(session.commit(time.monotonic(), self.info))
                self.assertEqual(session.status()["state"], "rejected")
                self.assertEqual(session.active[TRIP], 27)

    def test_persistence_failure_old_guards_remain_active(self):
        session = self.session()
        self.propose(session, {TRIP: 30, "max_freq": 1225})
        with patch("config.save_config", side_effect=OSError("private path")):
            self.assertIsNone(session.commit(time.monotonic(), self.info))
        status = session.status()
        self.assertEqual(status["state"], "rejected")
        self.assertNotIn("private", status["message"])
        self.assertEqual(status["active"][TRIP], 27)
        self.assertEqual(status["saved"][TRIP], 27)
        self.assertEqual(config.load_config()["miners"][0]["max_freq"], 1200)

    def test_legacy_power_limit_does_not_follow_budget_down(self):
        self.row.update(max_watts=44, hard_max_watts="")
        config.save_config(self.worker.cfg)
        session = self.session()
        self.assertEqual(session.status()["saved"]["max_watts"], 44)
        self.assertEqual(session.status()["active"]["max_watts"], 40)
        self.propose(session, {"max_watts": 38})
        self.assertIsNotNone(session.commit(time.monotonic(), self.info))
        row = config.load_config()["miners"][0]
        self.assertEqual((row["max_watts"], row["hard_max_watts"]), (38, 44))

    def test_unsafe_at_poll_and_stale_readings_are_rejected(self):
        for changes, sample, delay in (
            ({"max_freq": 1100}, {"frequency": 1110}, 0),
            ({"max_volt": 1260}, {"coreVoltage": 1270}, 0),
            ({"max_watts": 32}, {"power": 32}, 0),
            ({"max_temp": 55}, {"temp": 55}, 0),
            ({"max_vr_temp": 60}, {"vrTemp": 61}, 0),
            ({WARNING: 20}, {"current": 20000}, 0),
            ({TRIP: 30}, {"current": None}, 0),
            ({TRIP: 30}, {}, 11),
        ):
            session = self.session()
            self.propose(session, changes)
            started = time.monotonic()
            with self.subTest(changes=changes), patch("live_limits.time.monotonic", return_value=started + delay):
                self.assertIsNone(session.commit(started, {**self.info, **sample}))
                self.assertEqual(session.status()["state"], "rejected")

    def test_api_admission_checks(self):
        session = self.session()
        payload = dict(revision=session.status()["revision"], changes={TRIP: 30})
        self.assertEqual(self.client.patch(self.path, json=payload).status_code, 409)
        with patch.dict(autotune._active_limit_sessions, {self.device: session}):
            for data in ([], {}, {"revision": "x"}, {**payload, "host": self.host},
                         {**payload, "changes": {TRIP: 31}}):
                self.assertEqual(self.client.patch(self.path, json=data).status_code, 400)
            self.assertEqual(self.client.patch(self.path, json=payload,
                                              headers={"Origin": "https://other.example"}).status_code, 403)
            self.assertEqual(self.client.patch("/api/autotune/limits/" + self.host, json=payload).status_code, 409)
            response = self.client.patch(self.path, json=payload)
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.json["state"], "pending")
            self.assertEqual(self.client.patch(self.path, json=payload).status_code, 409)
            self.assertNotIn(TRIP, config.load_config()["miners"][0]["policy_overrides"])
        with patch("headless.is_autotuning_active", return_value=True):
            self.assertEqual(self.client.post("/api/settings", json={TRIP: 30}).status_code, 409)

    def live(self):
        return self.client.get("/api/autotune/status").get_json()["miners"][self.host]

    def queue(self, changes):
        live = self.live()["live_limits"]
        response = self.client.patch(self.path, json=dict(revision=live["revision"], changes=changes))
        self.assertEqual(response.status_code, 202, response.json)
        return response.json

    def exercise(self, count, on_poll):
        # The fixture normally reads a static config. Reflect the real atomic writes
        # into its mocked periodic reload so the worker sees the persisted change.
        def update(remaining):
            self.worker.cfg = config.load_config(strict=True)
            on_poll(remaining)
        self.worker.run_polls(count, on_poll=update)
        self.assertNotIn(self.device, autotune._active_limit_sessions)
        self.assertEqual(self.worker.restarts, [])

    def test_patch_all_limits_while_holding_reopens_search_without_a_write(self):
        changes = dict(max_freq=1225, max_volt=1305, max_temp=65, max_vr_temp=89,
                       max_watts=39.5, hard_max_watts=43.5, max_error_pct=1.1,
                       target_hashrate=2400, regulator_current_warning_a=24.5,
                       regulator_current_hard_limit_a=30,
                       hypertune_timing_max_power_fraction=0.975,
                       hypertune_cooling_pressure_max_power_fraction=0.91)
        previous = {}
        def poll(remaining):
            optimizer = autotune._active_hypertune_controllers[self.device]
            tracker = autotune._active_recovery_trackers[self.device]
            timing = autotune._active_timing_margin_controllers[self.device]
            history = autotune._active_histories[self.device]
            registry = autotune._active_hardened_registries[self.device]
            if remaining == 4:
                optimizer.phase = autotune.TunePhase.HOLD
                timing.episode_cooldowns["1020:1200"] = dict(cooldown_until_epoch=self.worker.now + 180)
                previous.update(history=history.context, hardened=registry.context_id)
                self.assertEqual(self.queue(changes)["active"][TRIP], 27)
            if remaining <= 3:
                status = self.live()
                live = status["live_limits"]
                self.assertEqual(live["state"], "applied", (live, self.worker.messages[-4:]))
                self.assertEqual(live["active"], changes)
                self.assertEqual(live["saved"], changes)
                self.assertEqual(status["limits"]["hard_current_a"], 30)
                self.assertEqual(status["limits"]["hard_power_w"], 43.5)
                self.assertEqual(status["phase"], "baseline")
                self.assertEqual(status["current_point"], dict(frequency_mhz=800, voltage_mv=1175))
                self.assertEqual(status["telemetry"]["samples"], max(0, 2 - remaining))
                self.assertNotEqual(history.context, previous["history"])
                self.assertNotEqual(registry.context_id, previous["hardened"])
                self.assertIn("1020:1200", timing.episode_cooldowns)
                for controller in (optimizer, tracker, timing, registry):
                    self.assertEqual(controller.output_current_policy.hard_limit_a, 30)
                    self.assertEqual(controller.output_current_policy.warning_a, 24.5)
                self.assertEqual(tracker.runtime_max_frequency, 1225)
                self.assertEqual(optimizer.max_power, 39.5)
                self.assertEqual(optimizer.policy.voltage_probe_max_power_fraction, 0.975)
                self.assertEqual(timing.policy.max_power_fraction, 0.975)
                for controller in (optimizer, timing):
                    self.assertEqual(controller.policy.cooling_pressure_max_power_fraction, 0.91)
                self.assertEqual(timing.max_voltage, 1305)
                self.assertEqual(timing.max_error_pct, 1.1)
        self.exercise(15, poll)
        self.assertEqual(self.worker.writes, [(800, 1175)])
        saved = config.load_config(strict=True)
        self.assertEqual(saved[TRIP], 27)
        self.assertEqual(saved["miners"][1], self.other)
        self.assertFalse(saved["miners"][0]["policy_overrides"]["fan_telemetry_enabled"])

    def test_current_can_be_raised_and_lowered_on_the_same_running_worker(self):
        def poll(remaining):
            if remaining == 11:
                self.queue({TRIP: 30})
            if remaining == 8:
                self.assertEqual(self.live()["live_limits"]["active"][TRIP], 30)
                self.info.update(current=27500)
            if remaining == 7:
                tracker = autotune._active_recovery_trackers[self.device]
                self.assertTrue(tracker.current_assessment.pressure)
                self.assertFalse(tracker.current_assessment.hard_fault)
                self.info.update(current=18500)
            if remaining == 4:
                self.queue({TRIP: 26, WARNING: 23.75, "target_hashrate": None})
            if remaining == 1:
                live = self.live()["live_limits"]
                self.assertEqual(live["active"][TRIP], 26, live)
                self.assertEqual(live["active"][WARNING], 23.75)
                self.assertIsNone(live["active"]["target_hashrate"])
                self.info.update(current=26000)
            if remaining == 0:
                tracker = autotune._active_recovery_trackers[self.device]
                self.assertTrue(tracker.current_assessment.hard_fault)
        self.exercise(16, poll)
        self.assertEqual(config.load_config()["miners"][0]["target_hashrate"], "")

    def test_extended_limits_apply_atomically_then_revert_on_the_same_worker(self):
        self.info.update(maxPower=40)
        changes = {"max_watts": 44, WARNING: 27, TRIP: 28}
        def poll(remaining):
            if remaining == 15:
                limits = self.live()["live_limits"]
                self.assertEqual(limits["active"]["max_watts"], 40)
                self.assertEqual(limits["active"][WARNING], 25)
                self.assertEqual(limits["bounds"]["max_watts"]["max"], 44)
                self.assertEqual(limits["bounds"][WARNING]["max"], 30)
                for invalid in ({"max_watts": 44.01}, {WARNING: 27.01}, {WARNING: 30.01, TRIP: 30},
                                {WARNING: 27, TRIP: 26}):
                    result = self.client.patch(self.path, json=dict(revision=limits["revision"], changes=invalid))
                    self.assertEqual(result.status_code, 400)
                self.assertEqual(self.queue(changes)["pending"], changes)
            if remaining == 12:
                live = self.live()["live_limits"]
                self.assertEqual(live["state"], "applied", live)
                for k, value in changes.items():
                    self.assertEqual(live["active"][k], value)
                    self.assertEqual(live["saved"][k], value)
                cfg = config.load_config(strict=True)
                row = cfg["miners"][0]
                self.assertEqual(cfg[WARNING], 25)
                self.assertEqual(cfg[TRIP], 27)
                self.assertEqual(cfg["miners"][1], self.other)
                self.assertEqual(autotune._exploration_budget(self.info, 44, row), 44)
                self.assertEqual(autotune._exploration_budget(self.info, 44, self.other), 40)
                self.assertEqual(autotune._active_hypertune_controllers[self.device].max_power, 44)
                self.info.update(current=26500)
            if remaining == 10:
                tracker = autotune._active_recovery_trackers[self.device]
                self.assertFalse(tracker.current_assessment.pressure)
                self.assertEqual(tracker.output_current_policy.warning_a, 27)
                self.assertEqual(tracker.output_current_policy.hard_limit_a, 28)
                self.info.update(current=18500)
            if remaining == 6:
                self.queue({"max_watts": 40, WARNING: 25, TRIP: 27})
            if remaining == 1:
                live = self.live()["live_limits"]
                self.assertEqual(live["state"], "applied", live)
                self.assertEqual(live["active"]["max_watts"], 40)
                self.assertEqual(live["active"][WARNING], 25)
                self.assertEqual(live["active"][TRIP], 27)
                self.assertNotIn("gamma601_live_budget_w", config.load_config()["miners"][0])
        self.exercise(24, poll)
        self.assertEqual(self.worker.writes, [(800, 1175)])

    def test_power_fractions_are_local_and_can_resume_following_the_fleet(self):
        self.info.update(maxPower=40)
        self.worker.cfg.update({PROBE_FRACTION: 0.92, PRESSURE_FRACTION: 0.9})
        config.save_config(self.worker.cfg)
        changes = {PROBE_FRACTION: 0.985, PRESSURE_FRACTION: 0.96, WARNING: 28.5, TRIP: 29.5}
        def poll(remaining):
            if remaining == 19:
                self.assertEqual(self.live()["live_limits"]["power_overrides"], [])
                self.queue(changes)
            if remaining == 16:
                live = self.live()["live_limits"]
                self.assertEqual(live["state"], "applied")
                self.assertEqual(live["gamma_power_offset_w"], 5)
                for key, value in changes.items():
                    self.assertEqual(live["active"][key], value)
                    self.assertEqual(live["saved"][key], value)
                self.assertEqual(set(live["power_overrides"]), {PROBE_FRACTION, PRESSURE_FRACTION})
                self.assertEqual(live["power_defaults"], {PROBE_FRACTION: 0.92, PRESSURE_FRACTION: 0.9})
                cfg = config.load_config(strict=True)
                other = config.effective_config_for_miner(cfg, cfg["miners"][1])
                self.assertEqual((other[PROBE_FRACTION], other[WARNING], other[TRIP]), (0.92, 25, 27))
                self.assertEqual(cfg["miners"][1], self.other)
                self.queue({PROBE_FRACTION: None})
            if remaining == 13:
                live = self.live()["live_limits"]
                self.assertEqual(live["active"][PROBE_FRACTION], 0.92)
                self.assertEqual(live["power_overrides"], [PRESSURE_FRACTION])
                self.assertNotIn(PROBE_FRACTION, config.load_config()["miners"][0]["policy_overrides"])
                config.mutate_config(lambda data: data.update({PROBE_FRACTION: 0.93, PRESSURE_FRACTION: 0.94}))
            if remaining == 8:
                live = self.live()["live_limits"]
                self.assertEqual(live["active"][PROBE_FRACTION], 0.93)
                self.assertEqual(live["active"][PRESSURE_FRACTION], 0.96)
                self.assertEqual(live["power_defaults"][PRESSURE_FRACTION], 0.94)
                self.assertEqual(live["active"][TRIP], 29.5)
                self.queue({WARNING: 28.75})
            if remaining == 4:
                live = self.live()["live_limits"]
                self.assertEqual(live["active"][WARNING], 28.75)
                self.assertEqual(live["active"][TRIP], 29.5)
        self.exercise(25, poll)
        self.assertEqual(self.worker.writes, [(800, 1175)])

    def test_fraction_validation_and_stale_fleet_change_are_atomic(self):
        session = self.session()
        for key in (PROBE_FRACTION, PRESSURE_FRACTION):
            for invalid in (None, -1, 0, 0.009, 1.001, 95, "0.99", True, float("nan"), float("inf")):
                with self.subTest(key=key, value=invalid), self.assertRaises(ValueError):
                    self.propose(session, {key: invalid, TRIP: 30})
        self.propose(session, {PROBE_FRACTION: 1, PRESSURE_FRACTION: 0.01, TRIP: 30})
        config.mutate_config(lambda data: data.update({PROBE_FRACTION: 0.96}))
        self.assertIsNone(session.commit(time.monotonic(), self.info))
        self.assertEqual(session.status()["state"], "rejected")
        row = config.load_config()["miners"][0]
        self.assertNotIn(TRIP, row["policy_overrides"])
        self.assertNotIn(PRESSURE_FRACTION, row["policy_overrides"])

    def test_warning_cannot_exceed_trip_or_be_enabled_by_a_firmware_change(self):
        self.info.update(maxPower=40)
        session = self.session()
        self.assertEqual(session.status()["bounds"][WARNING]["max"], 30)
        with self.assertRaises(ValueError):
            self.propose(session, {WARNING: 28.001, TRIP: 28})
        self.propose(session, {WARNING: 29.25, TRIP: 30, PROBE_FRACTION: 0.99})
        changed = {**self.info, "version": "v2.15.3"}
        self.assertIsNone(session.commit(time.monotonic(), changed))
        self.assertNotIn(PROBE_FRACTION, config.load_config()["miners"][0]["policy_overrides"])
        self.assertEqual(session.status()["active"][WARNING], 25)
        self.info.update(changed)
        self.assertEqual(self.session().status()["bounds"][WARNING]["max"], 25)

    def test_extended_warning_and_trip_are_enforced_at_threshold(self):
        self.info.update(maxPower=40)
        self.worker.cfg["recovery_safe_start_enabled"] = False
        config.save_config(self.worker.cfg)
        def poll(remaining):
            if remaining == 19:
                self.queue({WARNING: 27, TRIP: 28, "max_watts": 44})
            if remaining == 15:
                self.info.update(current=27000)
            if remaining == 14:
                tracker = autotune._active_recovery_trackers[self.device]
                self.assertTrue(tracker.current_assessment.pressure)
                self.assertFalse(tracker.current_assessment.hard_fault)
                self.info.update(current=28000)
        self.exercise(25, poll)
        self.assertEqual(self.worker.writes, [(1050, 1250), (800, 1175)], self.worker.messages[-5:])
        self.assertEqual(len(self.worker.pauses), 1)

    def test_legacy_power_targets_cannot_opt_into_extended_limits(self):
        self.info.update(maxPower=40)
        row = dict(self.row, max_watts=44)
        self.assertEqual(autotune._exploration_budget(self.info, 44, row), 40)
        row["gamma601_live_budget_w"] = 44
        self.assertEqual(autotune._exploration_budget(self.info, 44, row), 44)
        for delta in (dict(mode="commission"), dict(max_watts=45), dict(gamma601_live_budget_w=43)):
            self.assertEqual(autotune._exploration_budget(self.info, 44, {**row, **delta}), 40)
        for delta in (dict(version="2.15.3"), dict(version="2.15.4-beta"), dict(miningPaused=None),
                      dict(maxPower=None), dict(maxPower=37), dict(maxPower=50)):
            fresh = {**self.info, **delta}
            policy = autotune.resolve_output_current_policy(fresh, {WARNING: 27, TRIP: 28})
            self.assertEqual(policy.warning_a, 25)
            self.assertLessEqual(autotune._exploration_budget(fresh, 44, row), 40)

    def test_extended_limits_require_fresh_supported_board_before_increasing_load(self):
        self.info.update(maxPower=40, current=25500, power=37)
        policy = autotune.resolve_output_current_policy(self.info, {WARNING: 27, TRIP: 28})
        limits = {"power_budget_w": 44, "hard_max_watts": 44.5}
        deny = autotune._upward_write_denial
        self.assertIsNone(deny(self.info, 1175, 805, policy, limits))
        for delta in (dict(maxPower=35), dict(maxPower=None), dict(miningPaused=None),
                      dict(version="v2.15.3"), dict(boardVersion="602"), dict(ASICModel="BM1366")):
            fresh = {**self.info, **delta}
            with self.subTest(delta=delta):
                self.assertIsNotNone(deny(fresh, 1175, 805, policy, limits))
                self.assertIsNone(deny(fresh, 1150, 525, policy, limits))
        for delta in (dict(current=27000), dict(current=28000), dict(power=44.5),
                      dict(power=43.5), dict(powerFault="IOUT overcurrent")):
            self.assertIsNotNone(deny({**self.info, **delta}, 1175, 805, policy, limits))

    def test_pending_raise_cannot_mask_the_existing_trip(self):
        self.worker.cfg["recovery_safe_start_enabled"] = False
        config.save_config(self.worker.cfg)
        def poll(remaining):
            if remaining == 14:
                self.queue({TRIP: 30})
                self.info.update(current=27000)
        self.exercise(20, poll)
        self.assertEqual(self.worker.writes, [(1050, 1250), (800, 1175)], self.worker.messages[-5:])
        self.assertEqual(len(self.worker.pauses), 1)
        self.assertNotIn(TRIP, config.load_config()["miners"][0]["policy_overrides"])

    def test_applied_new_hard_trip_still_reduces_then_pauses_at_threshold(self):
        self.worker.cfg["recovery_safe_start_enabled"] = False
        config.save_config(self.worker.cfg)
        def poll(remaining):
            if remaining == 18:
                self.queue({TRIP: 30})
            if remaining == 15:
                self.assertEqual(self.live()["limits"]["hard_current_a"], 30)
                self.info.update(current=30000)
        self.exercise(24, poll)
        self.assertEqual(self.worker.writes, [(1050, 1250), (800, 1175)], self.worker.messages[-5:])
        self.assertEqual(len(self.worker.pauses), 1)
        self.assertEqual(config.load_config()["miners"][0]["policy_overrides"][TRIP], 30)

    def test_real_qualified_hold_reopens_in_five_mhz_steps(self):
        self.worker.cfg.update(recovery_safe_start_enabled=False, hypertune_sustained_search_enabled=True,
                               hypertune_maximum_soak_enabled=False, hypertune_efficiency_enabled=False,
                               hardened_profile_auto_restart_tests_enabled=False)
        self.info.update(hashRate=2140, expectedHashrate=2142,
                         hashrateMonitor={"asics": [{"domains": [535] * 4}]})
        config.save_config(self.worker.cfg)

        def poll(remaining):
            self.info.update(sharesAccepted=401 - remaining, sharesRejected=0,
                             uptimeSeconds=4000 + 5 * (300 - remaining))
            if remaining == 295:
                self.queue({"max_freq": 1050, WARNING: 23, TRIP: 26})
            if remaining == 90:
                self.assertEqual(self.live()["phase"], "hold")
                self.assertEqual(self.worker.writes, [(1050, 1250)])
                self.queue({"max_freq": 1075, WARNING: 25, TRIP: 30})
            if remaining == 60:
                self.assertEqual(self.live()["phase"], "baseline")
                self.assertEqual(self.worker.writes, [(1050, 1250)])
        self.exercise(300, poll)
        self.assertEqual(self.worker.writes, [(1050, 1250), (1055, 1250), (1060, 1250)])

    def test_fraction_only_edit_reopens_a_durable_maximum_without_renewing_the_old_stamp(self):
        self.worker.cfg.update(recovery_safe_start_enabled=False, hypertune_sustained_search_enabled=True,
                               hypertune_maximum_soak_enabled=True, hypertune_efficiency_enabled=False,
                               hardened_profile_auto_restart_tests_enabled=False)
        self.info.update(hashRate=2140, expectedHashrate=2142, sharesAccepted=20, sharesRejected=0,
                         uptimeSeconds=4100, hashrateMonitor={"asics": [{"domains": [535] * 4}]})
        config.save_config(self.worker.cfg)
        point = autotune.OperatingPoint(1050, 1250)

        def poll(remaining):
            self.info.update(sharesAccepted=140 - remaining, uptimeSeconds=4100 + 5 * (96 - remaining))
            registry = autotune._active_hardened_registries[self.device]
            if remaining == 86:
                registry.mark_optimizer_qualified(point, "maximum", now=self.worker.now,
                                                  criteria_version=autotune.OPTIMIZER_CRITERIA_VERSION)
            if remaining == 50:
                self.assertEqual(self.live()["phase"], "maximum_soak")
                self.assertEqual(self.live()["window"]["trial_power_limit_w"], 38)
                self.queue({PROBE_FRACTION: 0.96})
            if remaining == 5:
                self.assertEqual(self.live()["phase"], "maximize")
                self.assertAlmostEqual(self.live()["window"]["trial_power_limit_w"], 38.4)
                self.assertAlmostEqual(self.live()["window"]["mean_power_w"], 26)

        self.exercise(96, poll)
        self.assertEqual(self.worker.writes, [(1050, 1250), (1055, 1250)])

    def test_user_cap_holds_then_reopens_startup_climb_from_current_clock(self):
        def poll(remaining):
            if remaining == 85:
                self.queue({"target_hashrate": 1500})
            if remaining == 40:
                self.assertEqual(self.live()["live_limits"]["active"]["target_hashrate"], 1500)
                self.assertEqual(self.worker.writes, [(800, 1175)])
                self.queue({"target_hashrate": 2300})
            if remaining == 20:
                self.assertEqual(self.worker.writes, [(800, 1175)])
        self.exercise(90, poll)
        self.assertEqual(self.worker.writes, [(800, 1175), (825, 1175)], self.worker.messages[-4:])

    def test_no_partial_window_survives_limit_edit(self):
        def poll(remaining):
            if remaining == 36:
                self.queue({TRIP: 28})
            if remaining == 0:
                self.assertEqual(self.live()["live_limits"]["state"], "applied")
        self.exercise(68, poll)
        self.assertEqual(self.worker.writes, [(800, 1175)], self.worker.messages[-4:])

    def test_no_edit_during_pressure_trial_or_bad_readback(self):
        def poll(remaining):
            if remaining == 11:
                self.queue({TRIP: 30})
                self.info.update(current=25000)
            if remaining == 10:
                self.assertEqual(self.live()["live_limits"]["state"], "rejected")
                self.info.update(current=18500)
            if remaining == 7:
                self.queue({TRIP: 29})
                autotune._active_hypertune_controllers[self.device].role = autotune.TrialRole.RETURN
            if remaining == 6:
                self.assertEqual(self.live()["live_limits"]["state"], "rejected")
                autotune._active_hypertune_controllers[self.device].role = autotune.TrialRole.CHAMPION
            if remaining == 3:
                self.queue({TRIP: 29})
                self.info.update(actualFrequency=730)
            if remaining == 0:
                self.assertEqual(self.live()["live_limits"]["state"], "rejected")
        self.exercise(15, poll)
        self.assertNotIn(TRIP, config.load_config()["miners"][0]["policy_overrides"])
