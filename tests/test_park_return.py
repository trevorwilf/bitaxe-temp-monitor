"""An update parks the miner lower. It must not have to earn its old setting again."""
import os
import tempfile
import unittest

import autotune
from hypertune import OperatingPoint
from performance import PARK_MEMORY, OperatingHistory
from tests import test_safety_governor as governor

NOW = 1784232000
LEFT, PARKED = OperatingPoint(1100, 1325), OperatingPoint(1090, 1315)


class LookupTests(unittest.TestCase):
    """Replays the parking of December 26 at 14:43."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.log = OperatingHistory(os.path.join(directory.name, "example.sqlite3"), {"device": "Gamma"}, NOW)
        self.addCleanup(self.log.close)
        self.at = NOW

    def move(self, f, v, purpose="maintenance_park"):
        self.at += 210
        self.log.decision(self.at, OperatingPoint(f, v), dispatched=True, source=purpose, purpose=purpose)
        self.log.note(self.at + 7, "readback", OperatingPoint(f, v), source=purpose)

    def park(self):
        self.move(1100, 1325, "champion")
        for f, v in ((1095, 1325), (1090, 1325), (1090, 1320), (1090, 1315)):
            self.move(f, v)

    def look(self, current=PARKED, later=300, uptime=180000):
        return self.log.parked_from(self.at + later, current, uptime)

    def test_an_update_and_a_trial_keep_the_setting(self):
        self.park()
        for kind in ("controller_stop", "controller_start", "reattached", "outage", "reconnected"):
            self.log.event(self.at + 60, kind)
        self.move(1095, 1315, "max_frequency")
        self.move(1090, 1315, "max_frequency")
        self.assertEqual(self.look(), LEFT)

    def test_a_second_update_on_the_way_back_keeps_the_first_setting(self):
        self.park()
        self.move(1090, 1320, "champion")
        self.move(1090, 1315)
        self.assertEqual(self.look(), LEFT)

    def test_anything_protective_since_then_ends_it(self):
        for kind in ("derate", "current_warning", "rollback_pending", "share_counter_reset", "cooling_warning",
                     "unexpected_reboot", "limits_updated", "recovery"):
            with self.subTest(kind):
                self.setUp()
                self.park()
                self.log.event(self.at + 60, kind)
                self.assertIsNone(self.look())

    def test_reboot_age_and_missing_history_end_it(self):
        self.park()
        self.assertIsNone(self.look(uptime=600))
        self.assertIsNone(self.look(uptime=None))
        self.assertIsNone(self.look(later=PARK_MEMORY + 1))

    def test_nothing_to_regain_without_a_faster_clock(self):
        self.move(1100, 1330, "champion")
        self.move(1100, 1325)
        self.assertIsNone(self.look(LEFT))
        self.assertIsNone(self.look(OperatingPoint(1095, 1335)))

    def test_a_clock_reached_again_is_not_chased_twice(self):
        self.park()
        self.move(1100, 1320, "max_frequency")
        self.move(1090, 1315, "champion")
        self.assertIsNone(self.look())


class WorkerReturnTests(unittest.TestCase):
    """The real worker parks because of its load. The update is then called off."""

    setUp = governor.WorkerTests.setUp
    run_polls = governor.WorkerTests.run_polls
    _run_comparisons = governor.WorkerTests._run_comparisons

    def run_update(self, *, count, cooler=True):
        released = []

        def observe():
            f = self.info["frequency"]
            watts, amps = 34, 24.7 - (1050 - f) * .03
            if released:  # Budget 40 W. The planned step adds its own margin.
                watts, amps = (30, 22) if cooler else (39.5, 23)
            self.info.update(power=watts, current=amps * 1000)
            for key, controller in tuple(autotune._active_hypertune_controllers.items()):
                if not autotune._active_device_metadata[key].get("telemetry") or released:
                    continue
                if not controller.handoff.requested:
                    autotune.request_maintenance(key, True, prepare_update=True)
                elif controller.handoff.status()["ready"]:
                    released.append(f)
                    autotune.request_maintenance(key, False)

        self._run_comparisons(count, on_poll=observe, reject_final=False)
        self.assertEqual(released, [1040], self.messages[-6:])

    def test_returns_in_single_steps_before_any_new_comparison(self):
        self.run_update(count=520)
        self.assertEqual(self.writes[:5], [(1050, 1250), (1045, 1250), (1040, 1250), (1045, 1250), (1050, 1250)],
                         self.messages[-8:])
        self.assertTrue(any("Returning toward the tested 1050MHz/1250mV" in m for m in self.messages))
        self.assertFalse(self.restarts or self.pauses)

    def test_a_load_that_does_not_fit_stays_down(self):
        self.run_update(count=520, cooler=False)
        self.assertEqual(self.writes, [(1050, 1250), (1045, 1250), (1040, 1250)], self.messages[-6:])


if __name__ == "__main__":
    unittest.main()
