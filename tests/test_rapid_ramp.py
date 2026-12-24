"""Offline ramp tests. Synthetic boards never reach the network."""
from dataclasses import replace
import unittest

from hypertune import OperatingPoint
from rapid_ramp import MinuteMeter, Reading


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


class StartupWorkerTests(unittest.TestCase):
    def run_trace(self, fault=None):
        from unittest.mock import patch
        from tests import test_safety_governor
        from rapid_ramp import RapidRamp, Step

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
        ramps = []
        def arm(ramp, path, **kw):
            ramp.bounds = kw["bounds"]
            ramp.phase = "startup"
            ramp.path = tuple(Step(OperatingPoint(h, v), 15, 19, 27, 45, 55, .2, 2.04*h)
                              for h, v in ((800, 1175), (825, 1175), (825, 1180), (850, 1180)))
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
