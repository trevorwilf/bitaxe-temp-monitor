"""No network, rollout commands or device I/O are used in these tests."""
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import autotune
from handoff import PowerOffPlan, UpdateHandoff, validator_id
from hypertune import OperatingPoint
from tests.test_rapid_ramp import reading
import prepare_update as gate


class CheckpointPowerTests(unittest.TestCase):
    def setUp(self):
        self.info = dict(ASICModel="BM1370", boardVersion="601", version="v2.15.4",
                         miningPaused=False, maxPower=40, fanspeed=60)
        self.policy = SimpleNamespace(fan_telemetry_enabled=True, cooling_pressure_enabled=True,
                                      cooling_pressure_fan_pct=90, max_power_fraction=.99,
                                      cooling_pressure_max_power_fraction=.99)

    def ceiling(self, budget=44, hard=44.5):
        return autotune._checkpoint_power_limit_w(
            self.info, dict(power_w=budget, hard_power_w=hard), self.policy)

    def test_extended_ceiling_needs_supported_601_and_explicit_extended_budget(self):
        self.assertAlmostEqual(self.ceiling(), 42.68)
        self.assertAlmostEqual(self.ceiling(40), 38)
        self.assertEqual(autotune._exploration_budget(self.info, 44), 40)
        for field, value in (("boardVersion", "602"), ("version", "v2.15.3"),
                             ("maxPower", 44), ("ASICModel", "other"), ("miningPaused", None),
                             ("fanspeed", None), ("fanspeed", 0), ("fanspeed", 101)):
            with self.subTest(field=field), patch.dict(self.info, {field: value}):
                self.assertAlmostEqual(self.ceiling(), 41.8)

    def test_tighter_limits_and_high_fan_keep_their_reserve(self):
        self.assertEqual(self.ceiling(hard=41), 41)
        self.policy.max_power_fraction = .90
        self.assertAlmostEqual(self.ceiling(), 39.6)
        self.policy.max_power_fraction = .99
        self.info["fanspeed"] = 100
        self.assertAlmostEqual(self.ceiling(), 41.8)
        self.policy.cooling_pressure_max_power_fraction = .85
        self.assertAlmostEqual(self.ceiling(), 37.4)


class PowerOffTests(unittest.TestCase):
    def prepare(self, count=7):
        plan = PowerOffPlan(100)
        plan.parked = OperatingPoint(525, 1150)
        for i in range(count):
            plan.begin_poll(100 + 5*i)
            plan.verify(replace(reading(100 + 5*i, point=plan.parked), uptime=500 + 5*i, accepted=10+i))
        return plan

    def test_only_fresh_intent_and_a_brief_new_boot_qualify(self):
        plan = self.prepare()
        with patch("handoff.time.time", return_value=131):
            self.assertTrue(plan.status()["ready"])
        plan.lost_contact(135)
        plan.lost_contact(1500)
        for now, uptime, reason, expected in [
                (200, 3, "Reset due to power-on event", True),
                (200, 3, "Brownout", False), (200, 3, None, False),
                (200, 85, "Reset due to power-on event", False),
                (1936, 3, "Reset due to power-on event", False)]:
            self.assertEqual(plan.matches_boot(now, uptime, reason), expected)

    def test_no_intent_from_early_or_expired_or_incomplete_checks(self):
        for count, now in [(6, 130), (7, 145), (181, 1001)]:
            plan = self.prepare(count)
            plan.lost_contact(now)
            self.assertFalse(plan.matches_boot(now+10, 1, "Reset due to power-on event"))
        for uptime, accepted, rejected in [(535, 17, 1), (535, 0, 0), (300, 17, 0), (535, None, 0)]:
            plan = self.prepare()
            plan.begin_poll(135)
            plan.verify(replace(reading(135, point=plan.parked), uptime=uptime, accepted=accepted,
                                rejected=rejected) if accepted is not None else None)
            plan.lost_contact(140)
            self.assertIsNone(plan.offline)

    def test_dropped_poll_or_flat_counters_cannot_prepare(self):
        for skipped in (True, False):
            plan = self.prepare(1)
            for i in range(1, 8):
                now = 100 + i * 5
                plan.begin_poll(now)
                if not skipped or i != 4:
                    plan.verify(replace(reading(now, point=plan.parked), uptime=500 + 5*i,
                                        accepted=10 + i if skipped else 10))
            plan.lost_contact(140)
            self.assertIsNone(plan.offline)


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.h = UpdateHandoff()
        self.h.request(True)
        self.point = OperatingPoint(1025, 1250)
        self.candidate = dict(point=self.point.as_dict(), tier={"name": "bronze"})

    def park(self, here, allowed=lambda _: True):
        return self.h.plan(here, self.candidate, allowed=allowed, mhz=25, mv=15, now=100)

    def poll(self, now, *, proof_at=100, uptime=None, valid=True):
        self.h.begin_poll()
        self.h.check(self.point, {"at": proof_at}, now, uptime or now + 100,
                     lambda _: (self.point, "ok") if valid else (None, "unhealthy"))
        return self.h.status(now)["ready"]

    def test_parking_order_and_limits(self):
        self.assertEqual(self.park(OperatingPoint(1035, 1260)), OperatingPoint(1030, 1260))
        self.assertEqual(self.park(OperatingPoint(1025, 1260)), OperatingPoint(1025, 1255))
        self.assertIsNone(self.park(OperatingPoint(1025, 1245)))
        self.assertIsNone(self.park(OperatingPoint(1035, 1260), lambda p: p == self.point))
        self.assertIsNone(self.park(self.point))
        self.assertFalse(self.poll(101, proof_at=99))
        self.assertFalse(self.poll(105))
        self.assertTrue(self.poll(110))
        self.assertFalse(self.h.status(122)["ready"])
        self.assertFalse(self.poll(125))
        self.assertFalse(self.poll(130, uptime=1))
        self.assertFalse(self.poll(135, valid=False))
        self.assertFalse(self.poll(140))
        self.assertTrue(self.poll(145))
        self.h.begin_poll()
        self.assertFalse(self.h.status(145)["ready"])
        self.assertFalse(self.poll(150))
        self.h.request(False)
        self.assertFalse(self.poll(155))

    def test_a_loaded_setting_steps_down_and_forgets_the_old_target(self):
        self.park(self.point)
        self.assertTrue(self.poll(105) or self.poll(110))
        lighter = self.h.lighten(self.point, allowed=lambda _: True, mhz=25, floor=1000)
        self.assertEqual(lighter, OperatingPoint(1020, 1250))
        self.assertFalse(self.h.status(111)["ready"])
        self.assertIsNone(self.h.target)
        self.assertFalse(self.poll(115))
        self.assertEqual(self.h.lighten(self.point, allowed=lambda _: True, mhz=2, floor=1000),
                         OperatingPoint(1023, 1250))

    def test_a_loaded_setting_stays_put_without_a_permitted_step(self):
        self.assertIsNone(self.h.lighten(self.point, allowed=lambda _: True, mhz=5, floor=1025))
        self.assertIn("lowest clock", self.h.status(100)["reason"])
        self.assertIsNone(self.h.lighten(self.point, allowed=lambda _: False, mhz=5, floor=1000))
        self.assertIn("restricted", self.h.status(100)["reason"])
        self.h.request(False)
        self.assertIsNone(self.h.lighten(self.point, allowed=lambda _: True, mhz=5, floor=1000))

    def test_withdrawn_bronze_cannot_silently_reuse_the_old_proof(self):
        self.park(self.point)
        self.poll(105)
        self.assertTrue(self.poll(110))
        self.candidate = None
        self.park(self.point)
        self.assertFalse(self.h.status(111)["ready"])
        self.assertIsNone(self.h.target)

    def test_operator_intent_is_one_shot_and_distinct_from_stall_recovery(self):
        with patch.dict(autotune._planned_restart_deadlines, {}, clear=True):
            host = "192.0.2.18"
            autotune._register_planned_restart(host, operator=True)
            self.assertEqual(autotune._take_planned_restart(host), "operator")
            self.assertIsNone(autotune._take_planned_restart(host))
            autotune._register_planned_restart(host)
            self.assertEqual(autotune._take_planned_restart(host), "planned")
            with patch("autotune.time.monotonic", side_effect=[100, 401]):
                autotune._register_planned_restart(host, operator=True)
                self.assertIsNone(autotune._take_planned_restart(host))


class GateTests(unittest.TestCase):
    def setUp(self):
        point = OperatingPoint(1090, 1315).as_dict()
        self.state = dict(device_id="one", current_point=point, mode="active",
            maintenance_requested=True, performance={"checkpoint_ready": True},
            handoff=dict(worker="first", point=point, requested=True, ready=True, uptime=5000,
                         checked_at=100, valid_until=112, validator=validator_id()),
            telemetry=dict(at=100, uptime_seconds=5000, checkpoint_supported=True))
        self.client = Mock()
        self.launch = Mock()
        self.clock = patch("prepare_update.time.time", return_value=105)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def reply(self, *states):
        payload = {"workers": {s["device_id"]: "running" for s in states},
                   "miners": {str(i): deepcopy(s) for i, s in enumerate(states)}}
        return Mock(status_code=200, json=lambda: payload)

    def run_gate(self, *reads, devices=("one",), launch=True, wait=0):
        self.client.request.side_effect = list(reads)
        return gate.prepare("http://example.invalid/", devices, session=self.client,
                            rollout=self.launch if launch else None, wait_seconds=wait, sleep=lambda _: None)

    def replacement(self):
        after = deepcopy(self.state)
        after["startup"] = {"source": "verified_checkpoint", "reattached": True}
        after["telemetry"].update(at=105, uptime_seconds=5005)
        after["handoff"].update(worker="second", requested=False)
        return after

    def test_only_deploy_after_all_workers_pass_then_verify_new_process(self):
        two = deepcopy(self.state)
        two["device_id"] = "two"
        second = self.replacement()
        second["device_id"] = "two"
        online = self.reply(self.state, two)
        result = self.run_gate(online, self.reply(), self.reply(), online,
                               gate.requests.ConnectionError(), self.reply(self.replacement(), second),
                               devices=("one", "two"))
        self.launch.assert_called_once_with()
        self.assertIn("Replacement verified", result)
        self.assertEqual([r.args[0] for r in self.client.request.call_args_list],
                         ["GET", "PATCH", "PATCH", "GET", "GET", "GET"])
        self.assertEqual(self.client.request.call_args_list[1].kwargs["json"],
                         {"enabled": True, "prepare_update": True})

    def test_never_deploy_on_bad_readback_stale_health_cancelled_or_changed_worker(self):
        for key, values in [
            ("handoff", dict(worker="different")), ("handoff", dict(validator="changed")),
            ("handoff", dict(requested=False)), ("handoff", dict(valid_until=103)),
            ("handoff", dict(point=None)), ("handoff", dict(ready=False)),
            ("telemetry", dict(at=90)), ("telemetry", dict(recovery=True)),
            ("telemetry", dict(uptime_seconds=40)), ("performance", dict(checkpoint_ready=False)),
            (None, dict(pending_readback=True)), (None, dict(maintenance_requested=False))]:
            with self.subTest(values=values):
                bad = deepcopy(self.state)
                (bad[key] if key else bad).update(values)
                with self.assertRaises(gate.Blocked):
                    self.run_gate(self.reply(self.state), self.reply(), self.reply(bad))
                self.launch.assert_not_called()

    def test_one_dropped_request_does_not_end_the_wait_but_the_deadline_does(self):
        ok, drop = self.reply(self.state), gate.requests.ConnectionError()
        result = self.run_gate(ok, self.reply(), drop, ok, self.reply(self.replacement()), wait=60)
        self.launch.assert_called_once_with()
        self.assertIn("Replacement verified", result)
        self.launch.reset_mock()
        with self.assertRaises(gate.requests.ConnectionError):
            self.run_gate(ok, self.reply(), drop, ok)
        self.launch.assert_not_called()

    def test_preparation_only_never_launches_and_unsupported_fleet_never_patches(self):
        ok = self.reply(self.state)
        self.assertIn("Ready now", self.run_gate(ok, self.reply(), ok, launch=False))
        self.client.reset_mock()
        self.state["telemetry"]["checkpoint_supported"] = False
        with self.assertRaises(gate.Blocked):
            self.run_gate(self.reply(self.state))
        self.assertEqual(self.client.request.call_count, 1)
        self.launch.assert_not_called()

    def test_incompatible_checker_refused_before_a_hold_or_parking_request(self):
        self.state["handoff"]["validator"] = "prior"
        with self.assertRaisesRegex(gate.Blocked, "checks differ"):
            self.run_gate(self.reply(self.state))
        self.assertEqual(self.client.request.call_count, 1)
        self.launch.assert_not_called()

    def test_no_false_success_after_an_actual_reboot_or_safe_start(self):
        for key, change in [("startup", dict(source="startup")),
                            ("telemetry", dict(uptime_seconds=20)),
                            ("current_point", dict(frequency_mhz=525))]:
            with self.subTest(key=key):
                after = self.replacement()
                after[key].update(change)
                with self.assertRaises(gate.Blocked):
                    self.run_gate(self.reply(self.state), self.reply(), self.reply(self.state), self.reply(after))
                self.launch.assert_called_once_with()
                self.launch.reset_mock()
