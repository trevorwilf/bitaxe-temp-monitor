"""Operator observations replayed with synthetic clocks and local SQLite."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import autotune
import config
import headless
from hypertune import CommissioningController, OperatingPoint, ShareCounters
from performance import OperatingHistory, history_report
from tests.test_hypertune import controller, observation
from tests.test_stale_retry import fresh
from tests.test_sustained_search import tuner
from tests.test_timing_margin import BASE_TIME, controller as timing, observation as signal
from tuning_report import matched_hours, summarize


class NextRoundTests(unittest.TestCase):
    def test_power_off_is_scoped_explicit_exclusive_and_cancellable(self):
        c = controller()
        data = dict(at=BASE_TIME, power_off_supported=True, checkpoint_supported=True)
        path = "/api/autotune/maintenance/test"
        request = dict(enabled=True, prepare_power_off=True)
        with (patch.dict(autotune._active_hypertune_controllers, {"test": c}),
              patch.dict(autotune._active_device_metadata, {"test": dict(mode="active", telemetry=data)}),
              patch("autotune.time.time", return_value=BASE_TIME)):
            client = headless.app.test_client()
            for change in (dict(prepare_update=True), dict(enabled=False), dict(prepare_power_off=1)):
                self.assertEqual(client.patch(path, json={**request, **change}).status_code, 400)
            data["at"] -= 20
            self.assertEqual(client.patch(path, json=request).status_code, 400)
            data.update(at=BASE_TIME, power_off_supported=False)
            self.assertEqual(client.patch(path, json=request).status_code, 400)
            self.assertIsNone(c.power_off)
            data["power_off_supported"] = True
            self.assertEqual(client.patch(path, json=request).status_code, 202)
            self.assertFalse(c.status()["power_off"]["ready"])
            self.assertTrue(c.maintenance)
            self.assertEqual(client.patch(path, json=dict(enabled=True, prepare_update=True)).status_code, 400)
            self.assertEqual(client.patch(path, json=dict(enabled=False)).status_code, 202)
            self.assertIsNone(c.power_off)
            self.assertFalse(c.maintenance)

    def test_recovery_settings_are_independent_and_validated(self):
        choices = {"hypertune_recovery_resume_tuning": False, "hypertune_supply_revision": 2}
        defaults = config.get_default_config()
        current = config.effective_config_for_miner(defaults, {"policy_overrides": choices})
        self.assertEqual({k: current[k] for k in choices}, choices)
        self.assertTrue(defaults["hypertune_recovery_resume_tuning"])
        self.assertEqual(defaults["hypertune_supply_revision"], 1)
        with self.assertRaises(ValueError):
            config.validate_device_policy_overrides({"hypertune_supply_revision": 0})

    def test_maintenance_api_is_worker_scoped_and_validates_input(self):
        c = controller()
        path = "/api/autotune/maintenance/test"
        with patch.dict(autotune._active_hypertune_controllers, {"test": c}), \
                patch.dict(autotune._active_device_metadata, {"test": {"mode": "active"}}):
            client = headless.app.test_client()
            self.assertEqual(client.patch(path, json={"enabled": "false"}).status_code, 400)
            for body in ({"enabled": True, "prepare_update": True},
                         {"enabled": False, "prepare_update": True},
                         {"enabled": True, "prepare_update": "false"}):
                self.assertEqual(client.patch(path, json=body).status_code, 400)
            self.assertEqual(client.patch(path, headers={"Sec-Fetch-Site": "cross-site"},
                                          json={"enabled": True}).status_code, 403)
            self.assertFalse(c.maintenance)
            self.assertEqual(client.patch(path, json={"enabled": True}).status_code, 202)
            self.assertTrue(c.maintenance)
            autotune._active_device_metadata["test"]["telemetry"] = {"checkpoint_supported": True}
            result = client.patch(path, json={"enabled": True, "prepare_update": True})
            self.assertEqual(result.status_code, 202)
            self.assertTrue(result.get_json()["handoff"]["requested"])
            self.assertFalse(result.get_json()["handoff"]["ready"])
            self.assertEqual(client.patch(path, json={"enabled": False}).status_code, 202)
            self.assertFalse(c.handoff.requested)
            self.assertFalse(c.maintenance)

    def test_eight_seconds_does_not_buy_a_voltage_step_or_a_hardware_failure(self):
        t = timing()
        def tick(seconds, **kw):
            return t.observe(signal(domain_ratio=.96, collapsed=(), **kw), active_mode=True,
                             can_adjust=True, now=BASE_TIME + seconds, window_seconds=180)
        self.assertEqual(tick(0, error=1.5, hashrate=2251.24, expected=2251).action, "voltage_probe")
        result = tick(1192, voltage=1180, error=.2, hashrate=2237.76, expected=2251)
        self.assertEqual(result.action, "rollback_derate")
        self.assertEqual(result.details["step_budget"]["remaining_seconds"], 8)
        self.assertIn("median hashrate", result.reason)
        self.assertLess(result.details["comparison"]["median_delta_ghs"], 0)
        self.assertFalse(t.rejected_pairs)
        self.assertEqual(t.pending_rollback, result.point)

    def test_deadline_reserves_readback_and_never_uses_the_exact_deadline(self):
        t = timing()
        trial = dict(started_at_epoch=100, deadline_epoch=700)
        for domain in (False, True):
            secs = t._step_budget(trial, 100, domain=domain)["required_seconds"]
            self.assertGreaterEqual(secs, 20 + t.policy.readback_seconds + t.policy.write_settle_seconds + 60)
            self.assertFalse(t._step_budget(trial, 700 - secs, domain=domain)["fits"])
            self.assertTrue(t._step_budget(trial, 699 - secs, domain=domain)["fits"])

    def test_error_hold_invalidates_old_baseline(self):
        c = controller()
        comm = CommissioningController(c, c.champion, minimum_frequency=900,
                                       frequency_step_mhz=5, baseline_windows=2, confirmations=2)
        o = observation(c.champion, 2000)
        comm.observe(o, can_optimize=True)
        self.assertEqual(comm.baseline_windows, 1)
        comm.pause_for_errors(.876, .5)
        self.assertEqual(comm.baseline_windows, 0)
        self.assertFalse(comm.last_preflight["eligible"])
        self.assertEqual(comm.last_preflight["target_error_pct"], .5)
        self.assertFalse(comm.observe(o, can_optimize=True).changed)

    def test_stale_shorter_baseline_gets_only_one_clean_replacement(self):
        for failed in (True, False):
            c = tuner()
            for f in (1000, 1005, 1010):
                fresh(c, f)
            fresh(c, 1015, rejected_delta=1, error_pct=.7)
            self.assertIsNotNone(c.pending_retest)
            self.assertFalse(fresh(c, 1000, stale=True).changed)
            self.assertTrue(c._waiting_reference)
            d = fresh(c, 1000, stale=failed)
            self.assertEqual(d.changed, not failed)
            self.assertFalse(c.pending_wins)
            self.assertIsNone(c.pending_retest)
            self.assertFalse(c._waiting_reference)

    def test_network_interruption_only_retains_target_and_rechecks_cap(self):
        for cap in (1005, 1100):
            c = tuner()
            for f in (1000, 1005, 1010):
                fresh(c, f)
            fresh(c, 1015, rejected_delta=1)
            c.interrupt_search("gap", queue_retest=True)
            self.assertIsNotNone(c.interrupted_target)
            fresh(c, 1000, cap=cap)
            self.assertFalse(c.pending_wins)
            self.assertIsNone(c.interrupted_target)
            self.assertEqual(c.shorter_target is not None, cap == 1100)

    def test_replacement_drops_hidden_rejects_changed_caps_and_unverified_settings(self):
        for change in [dict(share_counts=ShareCounters(168, 2, 1)), dict(share_counts=None),
                       dict(actual_frequency_mhz=905), dict(actual_voltage_mv=1000),
                       dict(cap=1005), dict(peak_power_w=41), dict(error_pct=.6)]:
            with self.subTest(change=change):
                c = tuner()
                for f in (1000, 1005, 1010):
                    fresh(c, f)
                fresh(c, 1015, rejected_delta=1, error_pct=.7)
                fresh(c, 1000, stale=True)
                self.assertTrue(c._waiting_reference)
                self.assertFalse(fresh(c, 1000, **change).changed)
                self.assertFalse(c._waiting_reference)
                self.assertFalse(c.pending_wins)

    def test_lower_observation_cannot_certify_or_refresh_a_stricter_floor(self):
        t = timing()
        o = signal(voltage=1180, error=.2, domain_ratio=.96, collapsed=())
        key = str(o.point.frequency_mhz)
        old = dict(frequency_mhz=o.point.frequency_mhz, voltage_mv=1200, provisional=True,
                   qualified_at_epoch=BASE_TIME - 3600, expires_at_epoch=BASE_TIME + 7200,
                   trial_id="old", source="domain_recovery", aba_verified=False)
        t.learned_floors[key] = old.copy()
        t._qualify_trial(dict(trial_id="new", aba_verified=True, kind="voltage_probe"), o, {}, BASE_TIME)
        with patch("timing_margin.time.time", return_value=BASE_TIME):
            f = t.status()["learned_voltage_floors"][0]
            self.assertEqual(t.learned_floors[key], old)
            self.assertEqual((f["age_seconds"], f["remaining_seconds"], f["verified"]), (3600, 7200, False))
            self.assertFalse(t.resume_allowed(o.point, BASE_TIME))

    def test_low_anchor_noise_rechecked_once_without_crediting_an_old_win(self):
        c = controller(coarse=5, confirmations=2)
        c.min_frequency = 995
        c.policy.maximum_soak_enabled = True
        def read(f, rate):
            o = observation(OperatingPoint(f, 1200), rate)
            o.accepted_delta, o.rejected_delta = 25, 0
            return c.observe(o, can_optimize=True)
        read(1000, 2000)
        read(1005, 2002)
        self.assertFalse(read(1000, 2000).changed)
        self.assertIsNone(c.reference_before)
        self.assertEqual(read(1000, 2000).point.frequency_mhz, 1005)
        self.assertEqual(c.pending_wins, 0)
        read(1005, 2002)
        self.assertNotEqual(read(1000, 2000).point, OperatingPoint(1005, 1200))
        self.assertEqual(sum(k == "soak_recheck" for k, _, _ in c.audit), 1)

    def test_maintenance_is_local_and_waits_for_return(self):
        c, other = controller(), controller()
        before = observation(c.champion, 2000)
        candidate = c.observe(before, can_optimize=True).point
        with patch.dict(autotune._active_hypertune_controllers, {"one": c, "two": other}), \
                patch.dict(autotune._active_device_metadata, {"one": {"mode": "active"}}):
            autotune.request_maintenance("one", True)
            self.assertFalse(other.maintenance)
            self.assertEqual(c.observe(observation(candidate, 2050), can_optimize=True).point, c.champion)
            self.assertFalse(c.observe(before, can_optimize=True).changed)
            self.assertFalse(c.observe(before, can_optimize=True).changed)
            autotune.request_maintenance("one", False)
            self.assertTrue(c.observe(before, can_optimize=True).changed)

    def test_hour_records_matching_os_reading_transitions_and_skips(self):
        with tempfile.TemporaryDirectory() as directory:
            log = OperatingHistory(str(Path(directory) / "test.sqlite3"), {}, 0)
            try:
                p = OperatingPoint(1010, 1200)
                log.note(10, "deferred", p, reason="timing")
                log.note(20, "comparison", p, outcome="win")
                log.decision(30, p, dispatched=False, source="active", purpose="max_frequency")
                for i in range(0, 3601, 5):
                    log.record(i, dict(hashRate=2271, hashRate_1h=2272, power=35, temp=45, vrTemp=55,
                               sharesAccepted=i, sharesRejected=0, errorPercentage=.7 if i < 10 else .2,
                               actualFrequency=1010, coreVoltage=1200), 21, changing=i < 10)
                report = history_report(log.path, 3600, "1h", log.live)
                h = report["hours"]["first_display_227"]
                self.assertEqual((h["axeos_at"], h["axeos_ghs"]), (3600, 2272))
                self.assertEqual(h["phases"]["transition"]["accepted"], 10)
                self.assertEqual(h["phases"]["settled"]["error_pct"], .2)
                self.assertEqual(h["point_seconds"]["1010/1200"], 3590)
                self.assertEqual(report["hours"]["decisions"][0]["purpose"], "max_frequency")
                self.assertEqual(report["observations"]["deferred"]["1010/1200"]["later_wins"], 1)
            finally:
                log.close()

    def test_matched_hours_do_not_reuse_evidence(self):
        old = dict(controller="earlier", start=0, end=3600, asic_c=42, vr_c=50, useful_ghs=2000, complete=True)
        new = dict(old, controller="current", start=3600, end=7200, useful_ghs=2100)
        result = matched_hours([old, dict(new, asic_c=50), new, dict(new, start=7200, end=10800)])
        self.assertEqual((result["pairs"], result["median_delta_ghs"]), (1, 100))
        before = dict(old, controller="current", generation="earlier")
        self.assertEqual(matched_hours([before, dict(new, generation="current")])["pairs"], 1)
        self.assertEqual(matched_hours([before, dict(new, generation="mixed")])["pairs"], 0)

    def test_preserved_wins_need_a_clean_replacement_and_failed_checks_are_separate(self):
        base = dict(frequency_mhz=535, voltage_mv=1155, scope="comparison")
        notes = [dict(base, kind="stale_replaced", wins=2), dict(base, kind="replacement_failed", rejects=1),
                 dict(base, kind="stale_replaced", wins=1), dict(base, kind="replacement_clean"),
                 dict(base, kind="comparison", outcome="reject", error_pct=.2, failed_metric="lower_tail"),
                 dict(base, kind="comparison", outcome="reject", error_pct=.4, gates=["temperature_trend"])]
        out = summarize(notes, [])
        self.assertEqual(out["stale"]["comparison"]["wins_preserved"], 1)
        self.assertEqual(out["failed_checks"], dict(lower_tail=1, temperature_trend=1))
        self.assertEqual(out["error_variation"]["535/1155"]["stdev_pct"], .1414)

    def test_unobserved_work_is_distinct_from_deferral_and_connection_failure(self):
        base = dict(frequency_mhz=1075, voltage_mv=1300)
        events = [dict(at=5, kind="outage"), dict(at=35, kind="reconnected"),
                  dict(at=60, kind="rollback_verified")]
        notes = [dict(base, kind="poll_gap", seconds=20, both_online=False),
                 dict(base, kind="poll_gap", seconds=14, both_online=True),
                 dict(base, kind="deferred", reason="two matched timing failures", window_seconds=180),
                 dict(base, kind="comparison", outcome="win"),
                 dict(base, kind="stale_replaced", scope="comparison", wins=2),
                 dict(base, kind="interrupted", wins=2, cause="telemetry")]
        report = summarize(notes, events)
        self.assertEqual((report["paired_outage_seconds"], report["online_gap_seconds"]), (30, 14))
        self.assertEqual(report["counts"]["rollback_verified"], 1)
        self.assertEqual(report["counts"]["discarded_wins"], 2)
        self.assertEqual(report["stale"]["comparison"]["interruption"], 1)
        self.assertEqual(report["deferred"]["1075/1300"], dict(visits=1, later_wins=1,
                                                          reason="two matched timing failures", deferred_window_seconds=180))
