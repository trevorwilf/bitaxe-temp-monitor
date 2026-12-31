"""Offline ramp tests. Synthetic boards never reach the network."""
import json
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from hypertune import OperatingPoint
from rapid_ramp import MinuteMeter, RapidRamp, Reading, Step


def reading(at, rate=2050, point=OperatingPoint(1000, 1275)):
    return Reading(at, 3600 + int(at), point, rate, rate, int(at) // 10, 0, 0.1, (rate / 4,) * 4,
                   32, 21, 47, 50, 5300)


class MinuteTests(unittest.TestCase):
    def test_one_minute_with_work_not_a_spike(self):
        meter = MinuteMeter(0)
        for stamp in range(600, 660, 3):
            self.assertFalse(meter.add(reading(stamp), 1))
        self.assertEqual(meter.add(reading(660), 1), [2000])
        self.assertEqual(meter.minutes[2000]["elapsed_seconds"], 660)
        self.assertEqual(meter.minutes[2000]["accepted"], 6)
        self.assertFalse(meter.add(reading(663), 1))

    def test_both_rates_must_clear_the_target_before_rounding(self):
        for rate, one in ((1999.99999, 2201), (2201, 1999.99999), (2201, None)):
            meter = MinuteMeter(0)
            for stamp in range(0, 65, 4):
                self.assertFalse(meter.add(replace(reading(stamp, rate), one=one), 1))
        meter = MinuteMeter(0)
        for stamp in range(0, 63, 3):
            meter.add(reading(stamp, 2201), 1)
        self.assertEqual(list(meter.minutes), [2000, 2100, 2200])

    def test_never_join_across_a_gap_reset_reject_or_different_setting(self):
        for change in (dict(point=OperatingPoint(1005, 1275)), dict(uptime=2),
                       dict(accepted=0), dict(rejected=1), dict(at=100)):
            with self.subTest(change=change):
                meter = MinuteMeter(0)
                for stamp in range(0, 70, 5):
                    row = reading(stamp)
                    meter.add(replace(row, **change) if stamp == 30 else row, 1)
                self.assertEqual(meter.minutes, {})

    def test_no_accepted_share_or_sustained_errors_means_no_credit(self):
        for change in (dict(accepted=30), dict(error=1.01)):
            meter = MinuteMeter(0)
            for stamp in range(0, 70, 5):
                self.assertFalse(meter.add(replace(reading(stamp), **change), 1))

    def test_partial_interval_uses_only_the_last_sixty_seconds(self):
        meter = MinuteMeter(0)
        for stamp in range(0, 64, 4):
            meter.add(reading(stamp, 1990 + stamp), 1)
        self.assertAlmostEqual(meter.minutes[2000]["ghs"], 2020)
        meter = MinuteMeter(0)
        for stamp in range(0, 64, 7):
            meter.add(reading(stamp, 1990 + stamp), 1)
        self.assertAlmostEqual(meter.minutes[2000]["ghs"], 2023)


class PreparationTests(unittest.TestCase):
    limits = dict(current_a=29.5, power_w=44, asic_c=65, vr_c=89, input_mv=5000, error_pct=1)

    def begin(self, start=OperatingPoint(525, 1155), target=OperatingPoint(525, 1160)):
        history = SimpleNamespace(db=True, error=None, note=lambda *args, **kw: None)
        ramp = RapidRamp(history, 0)
        ramp.path = tuple(Step(p, 15, 11, 18, 26, 22, .2, 1071)
                          for p in (OperatingPoint(525, 1150), start, target))
        ramp.phase = "ramping"
        ramp.previous = reading(0, 1071, ramp.path[0].point)
        ramp.sent(start, 0)
        ramp.verified(start)
        return ramp

    def poll(self, ramp, at, error, **changes):
        sample = replace(reading(at, 1071, ramp.path[1].point), error=error, amps=10.5,
                         watts=17, asic=25, vr=20)
        return ramp.observe(replace(sample, **changes), nominal=1071, limits=self.limits, min_mv=1175)

    def test_measured_1155_burst_can_settle_without_discarding_the_spike(self):
        ramp = self.begin()
        for t, e in ((3.11, 1.0163), (6.17, .4329), (9.22, 1.4941), (12.30, 1.2659)):
            self.assertIsNone(self.poll(ramp, t, e))
        self.assertTrue(ramp.active)
        self.assertIn("Holding clock", ramp.reason)
        # Simulated recovery. The first clean sample alone cannot authorize a move.
        self.assertIsNone(self.poll(ramp, 15.4, .75))
        self.assertEqual(self.poll(ramp, 18.5, .75), OperatingPoint(525, 1160))
        self.assertEqual(len(ramp.samples), 6)

    def test_three_mild_warnings_can_recover_but_cannot_restart_the_timer(self):
        ramp = self.begin()
        for t in range(3, 30, 3):
            self.assertIsNone(self.poll(ramp, t, 1.1))
            self.assertTrue(ramp.active)
        self.assertIsNone(self.poll(ramp, 30, 1.1))
        self.assertEqual(ramp.phase, "fallback")
        ramp = self.begin()
        for t in range(3, 18, 3):
            self.assertIsNone(self.poll(ramp, t, 1.1 if t <= 9 else .75))
        self.assertEqual(self.poll(ramp, 18, .75), OperatingPoint(525, 1160))

    def test_no_grace_for_severe_errors_clock_moves_or_above_the_voltage_floor(self):
        for initial, target, error in ((1155, (525, 1160), 2.1), (1175, (550, 1175), 1.1),
                                       (1175, (525, 1180), 1.1), (1155, (525, 1165), 1.1)):
            with self.subTest(initial=initial, target=target, error=error):
                ramp = self.begin(OperatingPoint(525, initial), OperatingPoint(*target))
                for t in (3, 6, 9):
                    self.assertIsNone(self.poll(ramp, t, error))
                self.assertEqual(ramp.phase, "fallback")

    def test_no_grace_for_lost_work_or_load_violations(self):
        for changes in (dict(rejected=1), dict(amps=15), dict(vin=4950), dict(ghs=400),
                        dict(asic=50), dict(vr=44), dict(watts=25), dict(domains=(1, 240, 250, 270))):
            with self.subTest(changes=changes):
                ramp = self.begin()
                self.assertIsNone(self.poll(ramp, 3, 1.1, **changes))
                self.assertEqual(ramp.phase, "fallback")
        ramp = self.begin()
        for t in (3, 6, 9, 12):
            self.assertIsNone(self.poll(ramp, t, 1.1, ghs=800))
        self.assertEqual(ramp.phase, "fallback")

    def test_one_slow_reading_after_a_move_is_not_a_gap_but_a_real_gap_is(self):
        for stamps, phase in (((10.5, 13.5), "ramping"), ((12.5,), "fallback"), ((3, 11.5), "fallback")):
            with self.subTest(stamps=stamps):
                ramp = self.begin()
                for stamp in stamps:
                    self.poll(ramp, stamp, .1)
                self.assertEqual(ramp.phase, phase)
        ramp = self.begin()
        self.poll(ramp, 10.5, .1, rejected=1)
        self.assertEqual(ramp.phase, "fallback")

    def test_no_step_when_work_does_not_advance_or_average_remains_high(self):
        for errors, accepted in (([.1] * 6, 0), ([1.6] * 4 + [.9, .9], 1)):
            ramp = self.begin()
            for i, value in enumerate(errors, 1):
                self.assertIsNone(self.poll(ramp, 3 * i, value, accepted=accepted))
            self.assertTrue(ramp.active)


class StartupWorkerTests(unittest.TestCase):
    def run_trace(self, fault=None, preparation_errors=None):
        from unittest.mock import patch
        from tests import test_safety_governor
        worker = test_safety_governor.WorkerTests()
        worker.setUp()
        self.addCleanup(worker.doCleanups)
        worker.miner.update(min_freq=1000, max_freq=1200, start_freq=1050, min_volt=1175,
                            max_volt=1300, start_volt=1250, max_temp=68, max_watts=44,
                            hard_max_watts=44.5, max_vr_temp=90, gamma601_live_budget_w=44,
                            recovery_freq=800, recovery_volt=1175)
        worker.miner["policy_overrides"].update(hypertune_sustained_search_enabled=True,
                                               regulator_current_warning_a=29.5,
                                               regulator_current_hard_limit_a=29.8)
        worker.cfg.update(recovery_startup_soak_seconds=120, recovery_safe_start_enabled=True,
                          hypertune_sustained_search_enabled=True, autotune_settle_time=30,
                          hypertune_coarse_frequency_step_mhz=25, voltage_step=5)
        worker.info.update(version="v2.15.4", maxPower=40, sharesAccepted=50,
                           sharesRejected=0, uptimeSeconds=5000, hashRate_1m=1632)
        points = ((800, 1175), (825, 1175), (825, 1180), (850, 1180))
        if preparation_errors is not None:
            worker.miner.update(recovery_volt=1165)
            worker.info.update(coreVoltage=1165, coreVoltageActual=1158)
            points = ((800, 1165), (800, 1170), (800, 1175), (825, 1175))
        ramps = []
        def arm(ramp, path, **kw):
            ramp.bounds = kw["bounds"]
            ramp.phase = "startup"
            ramp.path = tuple(Step(OperatingPoint(h, v), 15, 19, 27, 45, 55, .2, 2.04*h)
                              for h, v in points)
            ramps.append(ramp)

        start = worker.now
        def tick(_):
            info = worker.info
            rate = info["frequency"] * 2.04
            info.update(hashRate=rate, expectedHashrate=rate, uptimeSeconds=5000 + int(worker.now-start),
                        sharesAccepted=info["sharesAccepted"] + 1,
                        hashrateMonitor={"asics": [{"domains": [rate/4]*4}]})
            if info["frequency"] == 825 and fault:
                info.update(fault)
            if preparation_errors is not None:
                info["errorPercentage"] = (next(preparation_errors, .1)
                                           if info["coreVoltage"] == 1170 else .05)
        with patch.object(RapidRamp, "arm", arm):
            worker.run_polls(54, on_poll=tick)
        self.assertTrue(ramps, worker.messages[-6:])
        self.assertFalse(worker.restarts or worker.pauses)
        return worker, ramps[0]

    def test_single_writer_measures_before_advancing(self):
        worker, ramp = self.run_trace()
        self.assertEqual(ramp.phase, "completed", (ramp.status, worker.messages[-6:]))
        self.assertEqual(worker.writes, [(800, 1175), (825, 1175), (825, 1180), (850, 1180)])
        self.assertGreaterEqual(ramp.first_move - ramp.started, 120)
        self.assertEqual(ramp.meter.minutes, {})

    def test_preparation_grace_only_allows_a_verified_voltage_move(self):
        worker, ramp = self.run_trace(preparation_errors=iter([1.1] * 3 + [.75] * 3))
        self.assertEqual(ramp.phase, "completed", (ramp.status, worker.messages[-6:]))
        self.assertEqual(worker.writes, [(800, 1165), (800, 1170), (800, 1175), (825, 1175)])
        worker, ramp = self.run_trace(preparation_errors=iter([1.1] * 40))
        self.assertEqual(ramp.phase, "fallback", ramp.status)
        self.assertEqual(worker.writes, [(800, 1165), (800, 1170)])

    def test_bad_work_interrupts_even_if_settings_match(self):
        for fault in (dict(sharesRejected=1), dict(errorPercentage=2.1),
                      dict(hashrateMonitor={"asics": [{"domains": [0, 400, 400, 400]}]})):
            with self.subTest(fault=fault):
                worker, ramp = self.run_trace(fault)
                self.assertEqual(ramp.phase, "fallback", ramp.status)
                self.assertEqual(worker.writes, [(800, 1175), (825, 1175)])


class TraceTests(unittest.TestCase):
    def setUp(self):
        from rapid_ramp import MeasuredPath
        self.parse = MeasuredPath.parse
        self.bounds = dict(safe=OperatingPoint(950, 1275), boundary=1000, min_mv=1175,
                           coarse=25, fine=5, mv=5)
        self.limits = dict(frequency_mhz=1200, voltage_mv=1340, current_a=29.5, power_w=44,
                           asic_c=65, vr_c=89, input_mv=5000, error_pct=1)
        self.rows = []
        for h, count in ((950, 6), (975, 5), (1000, 23), (1005, 22)):
            for _ in range(count):
                i = len(self.rows)
                self.rows.append(dict(f=h, v=1275, at=30000 + i * 3, up=5000 + i * 3,
                                      clock=h, mv=1268, domains=[h * .51] * 4,
                                      ghs=h * 2.04, one=h * 2.04, accepted=800 + i, rejected=3,
                                      w=33, a=22, asic=45, vr=48, vin=5300, error=.2))

    def test_trace_preserves_one_boot_and_one_axis(self):
        plan = self.parse(self.rows, **self.bounds, limits=self.limits)
        self.assertEqual([s.point.frequency_mhz for s in plan.steps], [950, 975, 1000, 1005])
        self.assertEqual(list(plan.minutes), [2000])
        for edit in (dict(up=10), dict(at=0), dict(mv=1000), dict(f=980, clock=980),
                     dict(v=1280, mv=1273), dict(accepted=1), dict(rejected=4),
                     dict(w=44), dict(a=29.5), dict(asic=65), dict(vr=89), dict(vin=4999),
                     dict(domains=[0, 1, 2, 3]), dict(ghs=float("nan"))):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                rows = self.rows.copy()
                rows[6] = {**rows[6], **edit}
                self.parse(rows, **self.bounds, limits=self.limits)

    def test_setup_boot_history_and_later_incidents_limit_route(self):
        import json
        import tempfile
        from pathlib import Path
        from performance import OperatingHistory
        from rapid_ramp import RapidRamp
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "trace.json")
            now = self.rows[-1]["at"] + 10
            info = dict(uptimeSeconds=self.rows[-1]["up"] + 10, sharesAccepted=900, sharesRejected=3)
            history = OperatingHistory(str(Path(folder, "test.db")), {}, now)
            try:
                def arm(board=info):
                    ramp = RapidRamp(history, now)
                    ramp.arm(path, now=now, info=board, profiles=lambda: profiles,
                             bounds=self.bounds, limits=self.limits)
                    return ramp
                profile = dict(point=OperatingPoint(1000, 1275).as_dict(), tier=dict(name="bronze", best_seconds=1800),
                               restart_tests=dict(pending=None), recovery_tests=dict(pending=None))
                profiles = dict(enabled=True, profiles=[profile])
                self.assertEqual(arm().phase, "idle")
                path.write_text('{"version":1,"context":"other"}')
                self.assertFalse(arm().active)
                path.write_text(json.dumps(dict(version=1, context=history.context, readings=self.rows)))
                self.assertFalse(arm().active)
                for i, f in enumerate((975, 1000, 1000, 1000, 1005)):
                    history.db.execute("INSERT INTO windows(at,context,freq,volt,peak,watts,ghs) VALUES(?,?,?,?,?,?,?)",
                                       (now - 800 - i, history.context, f, 1275, 22, 33, 2.04*f))
                self.assertTrue(arm().active)
                self.assertEqual(arm().path[-1].point.frequency_mhz, 1000)
                self.assertFalse(arm({**info, "uptimeSeconds": 10}).active)
                profile["restart_tests"]["pending"] = {"test_id": "test"}
                self.assertFalse(arm().active)
                profile["restart_tests"]["pending"] = None
                history.event(now, "unexpected_reboot")
                self.assertFalse(arm().active)
            finally:
                history.close()


class ProvenReturnTests(unittest.TestCase):
    """Return through settings this board has already qualified many times."""
    now = 1_800_000_000

    def setUp(self):
        import tempfile
        from pathlib import Path
        from performance import OperatingHistory
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.history = OperatingHistory(str(Path(folder.name, "test.db")), {}, self.now)
        self.addCleanup(self.history.close)
        self.bounds = dict(safe=OperatingPoint(950, 1165), boundary=1000, min_mv=1175, coarse=25, fine=5, mv=5)
        self.limits = dict(frequency_mhz=1200, voltage_mv=1340, current_a=29.5, power_w=44,
                           asic_c=65, vr_c=89, input_mv=5000, error_pct=1)
        self.count = 0
        for f, v in ((950, 1170), (950, 1175), (975, 1175), (1000, 1175), (1000, 1180), (1005, 1175),
                     (1005, 1180), (1010, 1180)):
            self.windows(f, v)
        self.profiles = dict(enabled=True, profiles=[self.profile(1000, 1175), self.profile(1010, 1180)])

    def windows(self, f, v, count=4, age=3600, **changes):
        row = dict(asic=45, vr=50, watts=35, amps=22, peak=23, ghs=f * 2.04, context=self.history.context)
        row.update(changes)
        for _ in range(count):
            self.count += 1
            self.history.db.execute(
                "INSERT INTO windows(at,context,freq,volt,asic,vr,watts,amps,peak,ghs) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (self.now - age - self.count, row["context"], f, v, row["asic"], row["vr"], row["watts"],
                 row["amps"], row["peak"], row["ghs"]))

    @staticmethod
    def profile(f, v, tier="bronze", error=.1, seconds=1800):
        return dict(point=dict(frequency_mhz=f, voltage_mv=v), tier=dict(name=tier, best_seconds=seconds),
                    performance=dict(error_pct_p50=error), restart_tests=dict(pending=None),
                    recovery_tests=dict(pending=None))

    def plan(self, start=None, allowed=lambda a, b: True, **info):
        ramp = RapidRamp(self.history, self.now)
        ramp.arm_proven(start or self.bounds["safe"], now=self.now, info=dict(uptimeSeconds=9000, **info),
                        profiles=self.profiles, bounds=self.bounds, limits=self.limits, allowed=allowed)
        return ramp, [(s.point.frequency_mhz, s.point.voltage_mv) for s in ramp.path]

    def test_best_bronze_target_is_reached_one_axis_and_one_bounded_step_at_a_time(self):
        ramp, route = self.plan()
        self.assertTrue(ramp.active, ramp.reason)
        self.assertEqual((route[0], route[-1]), ((950, 1165), (1010, 1180)))
        for (f, v), (g, w) in zip(route, route[1:]):
            self.assertTrue((g == f and w == v + 5) or (w == v and 0 < g - f <= (25 if f < 1000 else 5)))
            self.assertTrue(v >= 1175 or g == 950)
        self.assertEqual(self.plan(start=OperatingPoint(975, 1175))[1][0], (975, 1175))

    def test_only_recent_healthy_bronze_evidence_can_be_a_target(self):
        for change in (dict(tier=dict(name="unrated", best_seconds=9999)), dict(tier=dict(name="bronze", best_seconds=1799)),
                       dict(restart_tests=dict(pending=1)), dict(recovery_tests=dict(pending=1))):
            with self.subTest(change=change):
                self.profiles["profiles"] = [{**self.profile(1010, 1180), **change}]
                self.assertEqual(self.plan()[0].reason, "no recent qualified baseline")
        self.profiles["profiles"] = [self.profile(1010, 1180)]
        self.history.db.execute("UPDATE windows SET at=at-8*86400 WHERE freq=1010")
        self.assertEqual(self.plan()[0].reason, "no recent qualified baseline")

    def test_an_optimizer_qualified_target_needs_twelve_windows_and_no_failures(self):
        pair = dict(self.profile(1010, 1180, "unrated", seconds=720), level="optimizer_qualified")
        self.profiles["profiles"] = [self.profile(1000, 1175), pair]
        self.assertEqual(self.plan()[1][-1], (1000, 1175))
        self.windows(1010, 1180, 8)
        self.assertEqual(self.plan()[1][-1], (1010, 1180))
        for change in (dict(level="candidate"), dict(failures=dict(count=1)), dict(restart_tests=dict(pending=1))):
            with self.subTest(change=change):
                self.profiles["profiles"][1] = {**pair, **change}
                self.assertEqual(self.plan()[1][-1], (1000, 1175))

    def test_high_load_other_setups_and_disabled_history_are_excluded(self):
        for column, value in (("peak", 28), ("watts", 42), ("asic", 60), ("vr", 80), ("ghs", 1800), ("context", "other")):
            with self.subTest(column=column):
                old = self.history.db.execute(f"SELECT {column} FROM windows WHERE freq=1010").fetchone()[0]
                self.history.db.execute(f"UPDATE windows SET {column}=? WHERE freq=1010", (value,))
                self.assertEqual(self.plan()[1][-1], (1000, 1175))
                self.history.db.execute(f"UPDATE windows SET {column}=? WHERE freq=1010", (old,))
        self.profiles["enabled"] = False
        self.assertFalse(self.plan()[0].active)

    def test_an_old_hot_reading_does_not_bar_a_setting_but_the_latest_ones_do(self):
        # Dec 25: one 27.75 A evening window hid 1100/1325 from the 05:00 return at 27.2 A.
        for column, field, value in (("peak", "peak_a", 27.8), ("watts", "peak_w", 41.9)):
            with self.subTest(column=column):
                old = self.history.db.execute(f"SELECT {column} FROM windows WHERE freq=1010").fetchone()[0]
                order = "SELECT at FROM windows WHERE freq=1010 ORDER BY at {} LIMIT 1"
                change = f"UPDATE windows SET {column}=? WHERE freq=1010 AND at=({order})"
                self.history.db.execute(change.format("ASC"), (value,))
                ramp, route = self.plan()
                self.assertEqual(route[-1], (1010, 1180))
                # The highest reading still bounds the step.
                self.assertEqual(getattr(ramp.path[-1], field), value)
                for bad in (value, None):
                    self.history.db.execute(change.format("DESC"), (bad,))
                    self.assertEqual(self.plan()[1][-1], (1000, 1175))
                self.history.db.execute(f"UPDATE windows SET {column}=? WHERE freq=1010", (old,))

    def room(self, air, watts=40, age=600, count=10, point="1000/1185", seconds=60, **changes):
        """Recorded minutes at another setting. They show how warm the room is now."""
        row = {"asic_c": (air + .87 * watts) * 60, "asic_c_seconds": 60, "watts": watts * 60, "watts_seconds": 60,
               f"point_{point}": seconds, **changes}
        for i in range(count):
            self.history.db.execute("INSERT INTO minutes VALUES(?,?)", (self.now - age - 60 * i, json.dumps(row)))

    def test_old_loads_are_corrected_for_the_room(self):
        # Dec 26: an update parked at 1090/1315 in a warm afternoon, 27.81 A and 41.3 W.
        # That hid it from the next 05:00 return, when the room is cooler.
        warm = dict(watts=41.3, peak=27.81, asic=16.7 + .87 * 41.3)
        self.windows(1010, 1180, 3, age=3000, **warm)
        self.assertEqual(self.plan()[1][-1], (1000, 1175))
        self.room(14.7)
        ramp, route = self.plan()
        self.assertEqual(route[-1], (1010, 1180))
        # The highest reading still bounds the live load at that step.
        self.assertEqual((ramp.path[-1].peak_a, ramp.path[-1].peak_w), (27.81, 41.3))

    def test_a_warmer_room_removes_a_setting_that_fitted_before(self):
        self.windows(1010, 1180, 3, age=3000, watts=40.9, peak=27, asic=14 + .87 * 40.9)
        self.assertEqual(self.plan()[1][-1], (1010, 1180))
        self.room(16.5)
        self.assertEqual(self.plan()[1][-1], (1000, 1175))

    def test_the_room_needs_ten_recent_steady_minutes_in_the_tuning_range(self):
        self.windows(1010, 1180, 3, age=11000, watts=41.3, peak=27.81, asic=16.7 + .87 * 41.3)
        self.history.db.execute("DELETE FROM windows WHERE at>?", (self.now - 10900,))
        for f, v in ((950, 1170), (950, 1175), (975, 1175), (1000, 1175), (1000, 1180), (1005, 1175), (1005, 1180)):
            self.windows(f, v, age=12000)
        for note, seen in (("nine minutes", dict(count=9)), ("old", dict(age=10801)),
                           ("still climbing", dict(point="975/1175")), ("changing", dict(seconds=40)),
                           ("sensor gap", dict(watts_seconds=40)), ("no sensor", dict(asic_c_seconds=0, asic_c=0))):
            with self.subTest(note):
                self.room(14, **seen)
                self.assertEqual(self.plan()[1][-1], (1000, 1175))
                self.history.db.execute("DELETE FROM minutes")
        self.room(14)
        self.assertEqual(self.plan()[1][-1], (1010, 1180))

    def test_the_room_is_known_after_a_long_hold_near_the_current_warning(self):
        # Dec 26: 1110/1325 held at 29.06 A from 19:13. Windows above 28.91 A are
        # not saved, so nothing recent showed that the room had cooled.
        self.windows(1010, 1180, 3, age=11000, watts=41.3, peak=27.81, asic=16.7 + .87 * 41.3)
        self.history.db.execute("DELETE FROM windows WHERE at>?", (self.now - 10900,))
        for f, v in ((950, 1170), (950, 1175), (975, 1175), (1000, 1175), (1000, 1180), (1005, 1175), (1005, 1180)):
            self.windows(f, v, age=12000)
        self.assertEqual(self.plan()[1][-1], (1000, 1175))
        # The climb after the outage adds slower, cooler minutes. They don't count.
        self.room(9, watts=20, age=60, count=4, point="525/1150")
        self.room(14.7, watts=43.3, age=400, count=60, point="1110/1325")
        self.assertEqual(self.plan()[1][-1], (1010, 1180))

    def test_the_correction_is_bounded(self):
        self.windows(1010, 1180, 3, age=3000, watts=41.9, peak=30.5, asic=30 + .87 * 41.9)
        self.room(5)  # 25 C cooler counts as 7 C: 30.5 A still leaves 27.84 A.
        self.assertEqual(self.plan()[1][-1], (1000, 1175))

    def test_protective_events_block_but_a_pool_loss_derate_does_not(self):
        self.history.event(self.now - 600, "derate", self.bounds["safe"])
        self.assertEqual(self.plan()[0].reason, "recent protective event")
        self.history.event(self.now - 590, "pool_reconnected")
        self.assertTrue(self.plan()[0].active)
        for kind in ("current_trip", "emergency_pause", "unexpected_reboot", "current_warning", "cooling_warning",
                     "recovery"):
            with self.subTest(kind=kind):
                self.history.event(self.now - 60, kind)
                self.assertFalse(self.plan()[0].active)
                self.history.db.execute("DELETE FROM events WHERE kind=?", (kind,))
        ramp = RapidRamp(self.history, self.now)
        ramp.arm_proven(self.bounds["safe"], now=self.now, info=dict(uptimeSeconds=599), profiles=self.profiles,
                        bounds=self.bounds, limits=self.limits, allowed=lambda a, b: True)
        self.assertEqual(ramp.reason, "miner restarted recently")

    def test_three_full_windows_near_the_same_clock_answer_an_ordinary_load_cut(self):
        blocked = "unanswered load cut"
        cut = OperatingPoint(1000, 1180)
        # Current at the warning level: the setting before the cut, then the lower clock.
        self.history.event(self.now - 2000, "current_warning", OperatingPoint(1025, 1180))
        self.history.event(self.now - 2000, "derate", cut)
        self.assertEqual(self.plan()[0].reason, blocked)
        self.windows(1000, 1175, 2, age=100)
        self.windows(950, 1175, 3, age=100)
        self.windows(1000, 1175, 1, age=100, asic=60)
        self.windows(1000, 1175, 1, age=100, context="other")
        self.windows(1000, 1175, 5, age=3000)
        self.assertEqual(self.plan()[0].reason, blocked)
        self.windows(1000, 1175, 1, age=100)
        self.assertTrue(self.plan()[0].active, self.plan()[0].reason)
        # A second cut needs its own evidence.
        self.history.event(self.now - 50, "derate", cut)
        self.assertEqual(self.plan()[0].reason, blocked)

    def test_a_drop_below_the_tuning_range_or_a_trip_still_blocks_for_a_day(self):
        for kind, point in (("derate", self.bounds["safe"]), ("derate", OperatingPoint(995, 1175)), ("derate", None),
                            ("current_trip", OperatingPoint(1000, 1175)), ("recovery", OperatingPoint(1000, 1175))):
            with self.subTest(kind=kind, point=point):
                self.history.event(self.now - 2000, kind, point)
                self.windows(1000, 1180, 6, age=100)
                self.assertEqual(self.plan()[0].reason, "recent protective event")
                self.history.db.execute("DELETE FROM events WHERE kind=?", (kind,))
                self.history.db.execute("DELETE FROM windows WHERE at>?", (self.now - 1000,))
        self.assertTrue(self.plan()[0].active)

    def test_three_full_windows_at_a_similar_load_answer_a_cooling_warning(self):
        blocked = "unanswered cooling warning"
        self.history.event(self.now - 2000, "cooling_warning", OperatingPoint(1000, 1175))
        self.assertEqual(self.plan()[0].reason, blocked)
        self.windows(975, 1175, 5, age=100)
        self.windows(1000, 1160, 5, age=100)
        self.windows(990, 1165, 2, age=100)
        self.assertEqual(self.plan()[0].reason, blocked)
        self.windows(1005, 1180, 1, age=100, asic=60)
        self.windows(1005, 1180, 1, age=100, vr=80)
        self.windows(1005, 1180, 1, age=100, context="other")
        self.assertEqual(self.plan()[0].reason, blocked)
        self.windows(1000, 1180, 1, age=100)
        self.assertTrue(self.plan()[0].active, self.plan()[0].reason)
        # Rapid heating also derates. No number of windows shortens that day.
        self.history.event(self.now - 1990, "derate", self.bounds["safe"])
        self.assertEqual(self.plan()[0].reason, "recent protective event")

    def test_a_failed_step_is_avoided_until_it_has_fresh_windows_or_a_day_passes(self):
        self.history.note(self.now - 3000, "ramp_failed", OperatingPoint(1005, 1180))
        self.assertEqual(self.plan()[1][-1], (1000, 1175))
        self.windows(1005, 1180, 3, age=100)
        self.assertEqual(self.plan()[1][-1], (1010, 1180))
        self.history.note(self.now - 50, "ramp_failed", OperatingPoint(950, 1170))
        self.assertFalse(self.plan()[0].active)
        self.history.db.execute("UPDATE tuning_notes SET at=at-86400")
        self.assertTrue(self.plan()[0].active)

    def test_one_fresh_window_answers_a_chance_failure_but_not_a_load_or_unknown_one(self):
        import rapid_ramp
        for reason, windows, usable in ((rapid_ramp.CHANCE_FAILURES[1], 0, False), (rapid_ramp.CHANCE_FAILURES[1], 1, True),
                                        ("Outside the measured work or load range", 1, False),
                                        ("Outside the measured work or load range", 3, True)):
            with self.subTest(reason=reason, windows=windows):
                self.setUp()
                self.history.note(self.now - 3000, "ramp_failed", OperatingPoint(950, 1170), reason=reason)
                if windows:
                    self.windows(950, 1170, windows, age=100)
                self.assertEqual(self.plan()[0].active, usable)
        # An older load failure still counts when a chance failure follows it.
        self.setUp()
        self.history.note(self.now - 3000, "ramp_failed", OperatingPoint(950, 1170), reason="Outside the measured work or load range")
        self.history.note(self.now - 2000, "ramp_failed", OperatingPoint(950, 1170), reason=rapid_ramp.CHANCE_FAILURES[0])
        self.windows(950, 1170, 1, age=100)
        self.assertFalse(self.plan()[0].active)

    def test_learned_minimums_block_a_move_and_low_error_settings_are_preferred(self):
        _, route = self.plan(allowed=lambda a, b: not (b.frequency_mhz == 1005 and b.voltage_mv < 1180))
        self.assertNotIn((1005, 1175), route)
        self.assertEqual(route[-1], (1010, 1180))
        self.assertFalse(self.plan(allowed=lambda a, b: False)[0].active)
        self.profiles["profiles"].append(self.profile(1000, 1180, "unrated", error=.6))
        self.assertNotIn((1000, 1180), self.plan()[1])
        self.profiles["profiles"][-1] = self.profile(1005, 1175, "unrated", error=.6)
        self.assertNotIn((1005, 1175), self.plan()[1])

    def test_a_voltage_step_between_two_proven_voltages_needs_no_window_of_its_own(self):
        self.profiles["profiles"] = [self.profile(1010, 1185)]
        self.windows(1010, 1185, peak=24)
        self.windows(1010, 1175)
        self.history.db.execute("DELETE FROM windows WHERE volt=1180")
        ramp, route = self.plan()
        self.assertEqual(route[-3:], [(1010, 1175), (1010, 1180), (1010, 1185)])
        self.assertEqual(ramp.path[-2].peak_a, 24)
        self.history.note(self.now - 60, "ramp_failed", OperatingPoint(1010, 1180))
        self.assertFalse(self.plan()[0].active)
        self.history.db.execute("DELETE FROM tuning_notes")
        self.history.db.execute("DELETE FROM windows WHERE freq=1010 AND volt=1175")
        self.assertFalse(self.plan()[0].active)

    def test_an_unmeasured_voltage_step_needs_a_higher_proven_clock_at_that_voltage(self):
        # The ordinary climb raises voltage at 950 and first measures at 975.
        self.history.db.execute("DELETE FROM windows WHERE freq IN (975, 1000)")
        for f, v in ((975, 1180), (1000, 1180)):
            self.windows(f, v)
        ramp, route = self.plan()
        self.assertIn((950, 1180), route)
        step = next(s for s in ramp.path if s.point == OperatingPoint(950, 1180))
        self.assertEqual((step.peak_a, step.ghs), (23, 975 * 2.04))
        self.history.db.execute("DELETE FROM windows WHERE freq=975")
        self.history.db.execute("DELETE FROM windows WHERE freq=1000")
        self.assertFalse(self.plan()[0].active)


class ReturnWorkerTests(unittest.TestCase):
    """Run the real worker with seeded history. No host or hardware writes."""
    chain = [(800, 1175), (825, 1175), (850, 1175), (875, 1175), (900, 1175), (925, 1175), (950, 1175), (975, 1175),
             (1000, 1175), (1005, 1175), (1010, 1175)]

    def run_worker(self, polls, on_poll=None, tier="bronze", seed=True, failed=None, live=None,
                   recovery=(800, 1175), expected_restarts=0):
        from unittest.mock import patch
        import autotune
        from tests import test_safety_governor
        worker = test_safety_governor.WorkerTests()
        worker.setUp()
        self.addCleanup(worker.doCleanups)
        worker.miner.update(min_freq=1000, max_freq=1200, start_freq=1010, min_volt=1175, max_volt=1300, start_volt=1175,
                            max_temp=68, max_watts=44, hard_max_watts=44.5, max_vr_temp=90, gamma601_live_budget_w=44,
                            recovery_freq=recovery[0], recovery_volt=recovery[1])
        worker.miner["policy_overrides"].update(hypertune_sustained_search_enabled=True, regulator_current_warning_a=29.5,
                                               regulator_current_hard_limit_a=29.8)
        worker.cfg.update(recovery_startup_soak_seconds=120, recovery_safe_start_enabled=True, autotune_settle_time=30,
                          hypertune_sustained_search_enabled=True, hypertune_coarse_frequency_step_mhz=25, voltage_step=5)
        worker.info.update(version="v2.15.4", maxPower=40, sharesAccepted=50, sharesRejected=0, uptimeSeconds=5000)
        chain, first, ramps = self.chain, worker.now, []
        if live:  # Already running here, with a fresh checkpoint from the previous controller.
            worker.info.update(frequency=live[0], coreVoltage=live[1], actualFrequency=live[0], coreVoltageActual=live[1] - 7,
                               hashRate=live[0] * 2.04, expectedHashrate=live[0] * 2.04,
                               hashrateMonitor={"asics": [{"domains": [live[0] * .51] * 4}]})

        class Seeded(autotune.OperatingHistory):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                for n, (f, v) in enumerate(chain * 4 if seed else ()):
                    self.db.execute("INSERT INTO windows(at,context,freq,volt,asic,vr,watts,amps,peak,ghs) "
                                    "VALUES(?,?,?,?,45,55,26,18,19,?)", (first - 7200 - n, self.context, f, v, f * 2.04))
                if failed:
                    self.note(first - 3600, "ramp_failed", failed, reason="Impaired hashrate, domains or error rate")
                if live:
                    self.checkpoint = dict(context=self.context, at=first - 60, uptime=4940, freq=live[0], volt=live[1],
                                           asic=45, vr=55, weather=None, streak=3)

        status = autotune.HardenedProfileRegistry.status

        def tiers(registry, *args, **kwargs):
            result = status(registry, *args, **kwargs)
            name = tier(worker.now) if callable(tier) else tier
            return dict(result, profiles=[ProvenReturnTests.profile(1010, 1175, name)])

        arm = RapidRamp.arm_proven

        def spy(ramp, *args, **kwargs):
            ramps.append(ramp)
            return arm(ramp, *args, **kwargs)

        def tick(_):
            info, rate = worker.info, worker.info["frequency"] * 2.04
            info.update(hashRate=rate, hashRate_1m=rate, expectedHashrate=rate, uptimeSeconds=5000 + int(worker.now - first),
                        sharesAccepted=info["sharesAccepted"] + 1, hashrateMonitor={"asics": [{"domains": [rate / 4] * 4}]})
            if on_poll:
                on_poll(worker)

        with (patch.object(autotune, "OperatingHistory", Seeded), patch.object(RapidRamp, "arm_proven", spy),
              patch.object(autotune.HardenedProfileRegistry, "status", tiers)):
            worker.run_polls(polls, on_poll=tick)
        self.assertEqual(len(worker.restarts), expected_restarts, worker.messages[-6:])
        self.assertFalse(worker.pauses, worker.messages[-6:])
        return worker, ramps

    def power_cycle(self, reason="Reset due to power-on event", polls=560, seed=True, expected_restarts=0,
                    boot_changes=None):
        import autotune
        self.chain = ([(525, v) for v in range(1150, 1175, 5)]
                      + [(f, 1175) for f in range(525, 800, 25)] + self.chain)
        trace = {}

        def cycle(w):
            key, controller = next(iter(autotune._active_hypertune_controllers.items()))
            if not trace:
                if not autotune._active_device_metadata[key]["telemetry"].get("power_off_supported"):
                    return
                autotune.request_maintenance(key, True, prepare_power_off=True)
                trace["requested"] = w.now
            if "cut" not in trace:
                trace["state"] = controller.power_off.status()
                if trace["state"]["ready"]:
                    self.assertEqual(w.writes, [(525, 1150)])
                    trace["cut"] = w.now
                    w.read = lambda: "offline"
            elif w.now >= trace["cut"] + 60:
                w.read = lambda: w.info.copy()
                trace.setdefault("boot", w.now)
                w.info.update(uptimeSeconds=w.now - trace["boot"] + 3, resetReason=reason)
                if boot_changes:
                    w.info.update(boot_changes)
                if len(w.writes) > 1:
                    trace.setdefault("rise", w.now)
                if (1010, 1175) in w.writes:
                    trace.setdefault("returned", w.now)

        worker, ramps = self.run_worker(polls, on_poll=cycle, live=(1010, 1175), recovery=(525, 1150),
                                        seed=seed, expected_restarts=expected_restarts)
        self.assertIn("boot", trace, (trace, worker.messages[-5:]))
        self.assertGreaterEqual(trace["cut"] - trace["requested"], 60)
        return worker, ramps, trace

    def test_planned_physical_boot_requalifies_before_using_proven_steps(self):
        w, ramps, trace = self.power_cycle()
        self.assertTrue(any("Planned power-on" in m for m in w.messages), w.messages[-5:])
        self.assertGreaterEqual(trace["rise"] - trace["boot"], 120)
        self.assertTrue(any(r.phase == "completed" for r in ramps), ([r.status for r in ramps], w.messages[-4:]))
        self.assertEqual(w.writes[:len(self.chain)], self.chain)
        self.assertLess(trace["returned"] - trace["boot"], 2400)

    def test_planned_boot_without_route_uses_ordinary_climb(self):
        w, ramps, trace = self.power_cycle(polls=320, seed=False)
        self.assertGreaterEqual(trace["rise"] - trace["boot"], 120)
        self.assertNotIn("returned", trace)
        self.assertFalse(any(r.active or r.path for r in ramps))
        self.assertEqual(w.writes, self.chain[:len(w.writes)])

    def test_other_reset_during_planned_outage_still_triggers_recovery(self):
        w, _, _ = self.power_cycle(reason="Software reset via esp_restart", polls=90, expected_restarts=1)
        self.assertTrue(any("unexpected_reset" in m for m in w.messages))
        self.assertFalse(any("Planned power-on" in m for m in w.messages))
        self.assertEqual(set(w.writes), {(525, 1150)})

    def test_power_boot_needs_new_accepted_work_before_first_rise(self):
        w, _, trace = self.power_cycle(polls=120, boot_changes=dict(sharesAccepted=1))
        self.assertNotIn("rise", trace)
        self.assertEqual(w.writes, [(525, 1150)])

    def test_high_readback_is_not_a_planned_low_boot(self):
        w, _, _ = self.power_cycle(polls=70, expected_restarts=1, boot_changes=dict(actualFrequency=1000))
        self.assertTrue(any("unexpected_reset" in m for m in w.messages))
        self.assertFalse(any("Planned power-on" in m for m in w.messages))

    def test_controller_restart_returns_through_the_proven_chain_in_minutes(self):
        worker, ramps = self.run_worker(130)
        self.assertEqual(len(ramps), 1)
        self.assertEqual(ramps[0].phase, "completed", (ramps[0].status, worker.messages[-6:]))
        self.assertEqual(worker.writes[:11], self.chain)
        self.assertLess(worker.now - 1800000000, 700)
        plain, none = self.run_worker(130, seed=False)
        self.assertFalse(none[0].active)
        self.assertLess(max(f for f, _ in plain.writes or [(800, 0)]), 900)

    def test_a_controller_switch_without_a_drop_still_returns_to_a_better_proven_setting(self):
        worker, ramps = self.run_worker(80, live=(1000, 1175))
        self.assertTrue(any("Verified live checkpoint" in str(m) for m in worker.messages), worker.messages[-6:])
        self.assertEqual([r.phase for r in ramps], ["completed"], ([r.status for r in ramps], worker.messages[-6:]))
        self.assertEqual(worker.writes[:2], [(1005, 1175), (1010, 1175)])
        # Nothing better is proven above the best target. Never plan a way down.
        best, none = self.run_worker(80, live=(1010, 1175))
        self.assertFalse(any(r.active or r.path for r in none))
        self.assertGreaterEqual(min(f for f, _ in best.writes or [(1010, 0)]), 1010)

    def test_a_return_waits_while_the_load_is_already_above_its_stops(self):
        # Dec 26, 12:53: a return armed at 42.5 W, above its 41.8 W stop, and counted as a failed step.
        planned = []

        def cool(worker):
            warm = worker.now - 1800000000 < 300
            worker.info["power"] = 42.2 if warm else 26
            planned.append((warm, len(ramps_seen)))

        ramps_seen, arm = [], RapidRamp.arm_proven
        with patch.object(RapidRamp, "arm_proven", lambda r, *a, **k: ramps_seen.append(r) or arm(r, *a, **k)):
            worker, ramps = self.run_worker(120, on_poll=cool, live=(1000, 1175))
        self.assertTrue(any("Verified live checkpoint" in str(m) for m in worker.messages), worker.messages[-6:])
        self.assertEqual({n for warm, n in planned if warm}, {0})
        self.assertEqual([r.phase for r in ramps], ["completed"], [r.status for r in ramps])

    def test_a_search_that_settles_below_a_proven_setting_looks_for_it_every_two_hours(self):
        from unittest.mock import patch
        import autotune
        made = []

        class Spy(autotune.HypertuneController):
            def __init__(controller, *args, **kwargs):
                super().__init__(*args, **kwargs)
                made.append(controller)

        def settle(worker):
            # Hold the search at its first setting, as noisy comparisons did on December 25.
            if made and worker.now > 1800000000 + 160 and not worker.writes:
                made[0].phase = autotune.TunePhase.MAX_CONFIRM
        with patch.object(autotune, "HypertuneController", Spy):
            worker, ramps = self.run_worker(140, on_poll=settle, live=(1000, 1175), tier=lambda now: (
                "unrated" if now < 1800000000 + 150 else "bronze"))
        self.assertEqual([r.phase for r in ramps], ["unavailable", "completed"],
                         ([(r.phase, r.reason) for r in ramps], worker.writes, worker.messages[-6:]))
        self.assertEqual(worker.writes[:2], [(1005, 1175), (1010, 1175)])

    def test_without_a_tier_the_ordinary_climb_keeps_control(self):
        worker, ramps = self.run_worker(130, tier="unrated")
        self.assertEqual(ramps[0].phase, "unavailable")
        self.assertLess(max(f for f, _ in worker.writes or [(800, 0)]), 900)

    def test_a_problem_on_the_way_stops_the_return_without_another_increase(self):
        def fault(worker):
            if worker.info["frequency"] == 900:
                worker.info.update(sharesRejected=1)
        worker, ramps = self.run_worker(80, on_poll=fault)
        self.assertEqual(ramps[0].phase, "fallback", ramps[0].status)
        self.assertEqual(max(f for f, _ in worker.writes), 900)

    def test_after_a_failed_step_the_ordinary_climb_must_pass_it_before_the_return_resumes(self):
        bad = []

        def errors(worker):
            failing = worker.info["frequency"] == 850 and len(bad) < 4
            if failing:
                bad.append(worker.now)
            worker.info["errorPercentage"] = 1.4 if failing else .05
        worker, ramps = self.run_worker(260, on_poll=errors)
        self.assertEqual([r.phase for r in ramps], ["fallback", "completed"],
                         ([r.status for r in ramps], worker.writes, worker.messages[-6:]))
        self.assertEqual(ramps[0].path[ramps[0].index].point, OperatingPoint(850, 1175))
        self.assertGreater(ramps[1].path[0].point.frequency_mhz, 850)
        self.assertGreater(ramps[1].started - bad[-1], 150)
        self.assertTrue(all(b[0] - a[0] <= 25 for a, b in zip(worker.writes, worker.writes[1:])))

    def test_a_blocked_first_step_delays_the_return_until_the_ordinary_climb_passes_it(self):
        worker, ramps = self.run_worker(330, failed=OperatingPoint(825, 1175))
        self.assertEqual([r.phase for r in ramps], ["unavailable", "completed"],
                         ([(r.phase, r.reason) for r in ramps], worker.writes, worker.messages[-6:]))
        self.assertGreaterEqual(ramps[1].path[0].point.frequency_mhz, 825)
        self.assertEqual(sum("Ordinary climb after interruption" in str(m) for m in worker.messages), 1)

    def test_one_slow_reading_after_every_move_does_not_end_the_return(self):
        seen = []

        def slow(worker):
            if len(worker.writes) > len(seen) and worker.info["frequency"] == worker.writes[-1][0]:
                seen.append(worker.now)
                worker.now += 7
                worker.info["uptimeSeconds"] += 7
        worker, ramps = self.run_worker(130, on_poll=slow)
        self.assertGreaterEqual(len(seen), 10)
        self.assertEqual([r.phase for r in ramps], ["completed"], (ramps[0].status, worker.messages[-6:]))

    def test_the_return_waits_for_a_cooling_warning_to_clear(self):
        from unittest.mock import patch
        import autotune
        cleared = []

        class Warm(autotune.CoolingMonitor):
            def __init__(monitor):
                super().__init__()
                monitor.warning = "Warmer at comparable load."

            def compare(monitor, observation, baseline, **_):
                cleared.append(observation.point)
                monitor.warning = ""
        with patch.object(autotune, "CoolingMonitor", Warm):
            worker, ramps = self.run_worker(260)
        self.assertTrue(cleared)
        self.assertEqual([(r.phase, r.reason) for r in ramps],
                         [("completed", "Measured path complete. Collecting a fresh baseline")], worker.messages[-6:])

    def test_a_load_problem_ends_the_return_for_good(self):
        hot = []

        def load(worker):
            over = worker.info["frequency"] == 850 and len(hot) < 3
            if over:
                hot.append(worker.now)
            worker.info["current"] = 21000 if over else 18500
        worker, ramps = self.run_worker(260, on_poll=load)
        self.assertEqual([(r.phase, r.reason) for r in ramps],
                         [("fallback", "Outside the measured work or load range")], worker.messages[-6:])
        self.assertGreater(max(f for f, _ in worker.writes), 850)

    def test_only_chance_failures_and_network_gaps_can_be_retried(self):
        import rapid_ramp
        for reason, step, again in ((rapid_ramp.CHANCE_FAILURES[0], OperatingPoint(1, 1), False),
                                    ("Fault recovery took priority", None, False), ("Miner rebooted", None, False),
                                    ("External settings change", None, False), ("Pool lost", None, True)):
            with self.subTest(reason=reason):
                ramp = RapidRamp(None, 0)
                ramp.proven, ramp.phase = True, "ramping"
                ramp.path = (Step(OperatingPoint(1, 1), 15, 1, 1, 1, 1, 0, 1),)
                ramp.stop(reason)
                self.assertEqual((ramp.failed_step, ramp.interrupted), (step, again))

    def test_a_dropped_connection_pauses_the_return_and_it_resumes_from_the_same_clock(self):
        gap = []

        def drop(worker):
            worker.read = lambda: worker.info.copy()
            if worker.info["frequency"] == 900 and len(gap) < 2:
                gap.append(worker.now)
                worker.read = lambda: None
        worker, ramps = self.run_worker(170, on_poll=drop)
        self.assertEqual([r.phase for r in ramps], ["cancelled", "completed"],
                         ([r.status for r in ramps], worker.writes, worker.messages[-6:]))
        self.assertEqual(ramps[1].path[0].point, OperatingPoint(900, 1175))
        self.assertGreaterEqual(ramps[1].started - gap[-1], 180)
        self.assertEqual(worker.writes[:11], self.chain)

    def test_a_burst_of_gaps_waits_for_steady_contact_and_uses_one_retry(self):
        gaps = []

        def burst(worker):
            worker.read = lambda: worker.info.copy()
            if worker.info["frequency"] >= 850 and len(gaps) < 10 and (not gaps or worker.now - gaps[-1] >= 100):
                gaps.append(worker.now)
                worker.read = lambda: None
        worker, ramps = self.run_worker(430, on_poll=burst)
        self.assertEqual(len(gaps), 10)
        self.assertEqual([r.phase for r in ramps], ["cancelled", "completed"],
                         ([r.status for r in ramps], worker.writes, worker.messages[-6:]))
        self.assertGreaterEqual(ramps[1].started - gaps[-1], 180)

    def test_pool_loss_in_a_running_worker_leads_to_one_return(self):
        cut, off = [], dict(hashRate=0, temp=-1, vrTemp=16, power=5, current=-300, actualFrequency=50,
                            coreVoltageActual=21, expectedHashrate=0)

        def outage(worker):
            info = worker.info
            if info["frequency"] >= 1010 and worker.now > 1800001200 and len(cut) < 6:
                cut.append(worker.now)
                info.update(off)
            elif cut and info["temp"] == -1:
                info.update(temp=45, vrTemp=55, power=26, current=18500, actualFrequency=info["frequency"],
                            coreVoltageActual=info["coreVoltage"] - 7)
            elif cut and len(cut) < 6:
                cut.append(worker.now)
                info.update(off)
        worker, ramps = self.run_worker(620, on_poll=outage)
        self.assertEqual([r.phase for r in ramps], ["completed", "completed"],
                         ([r.status for r in ramps], worker.writes[-14:], worker.messages[-6:]))
        again = worker.writes[len(worker.writes) - worker.writes[::-1].index((800, 1175)):]
        self.assertEqual(again[:10], self.chain[1:])
