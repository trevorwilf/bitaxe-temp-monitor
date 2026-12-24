import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from replay_recovery import _epoch, recovery_report


class RecoveryReportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "synthetic.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE minutes(minute INTEGER PRIMARY KEY, payload TEXT)")
            db.execute("CREATE TABLE events(at REAL, kind TEXT)")
            db.execute("CREATE TABLE checkpoint(id INTEGER PRIMARY KEY, payload TEXT)")
            db.execute("INSERT INTO checkpoint VALUES(1, 'keep')")
            for t in range(0, 10800, 60):
                rate = 1800 if 3600 <= t < 7200 else 2000
                row = dict(observed=60, counter_seconds=60, accepted=10, rejected=0,
                           tracked=60, hashing=60, gh=rate * 60, pool_gh=rate * 60)
                db.execute("INSERT INTO minutes VALUES (?, ?)", (t, json.dumps(row)))
            db.commit()

    def execute(self, sql):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(sql)
            db.commit()

    def report(self, start=3600):
        return recovery_report(self.path, prior_end=3600, start=start, until=10800)

    def test_time_and_work_are_measured_without_touching_checkpoint(self):
        before = self.path.read_bytes()
        result = self.report()
        self.assertEqual(result["prior_useful_ghs"], 2000)
        hours = result["first_complete_hour"]
        self.assertEqual([hours[p]["elapsed_seconds"] for p in (90, 95, 100)], [3600, 5400, 7200])
        self.assertEqual(hours[95]["covered_shortfall_gh"], 720000)
        self.assertEqual(hours[95]["unscored_seconds"], 0)
        self.assertEqual(self.path.read_bytes(), before)

    def test_no_partial_first_minute_or_pre_event_work(self):
        first = self.report(start=3611)["first_complete_hour"][90]
        self.assertEqual(first["end_epoch"], 7260)
        self.assertEqual(first["elapsed_seconds"], 3649)
        self.assertEqual(first["unscored_seconds"], 49)
        self.assertEqual(first["covered_shortfall_gh"], 708000)

    def test_missing_data_delays_a_record_but_does_not_count_as_lost_work(self):
        self.execute("DELETE FROM minutes WHERE minute=5400")
        first = self.report()["first_complete_hour"][95]
        self.assertEqual(first["end_epoch"], 9060)
        self.assertEqual(first["unscored_seconds"], 60)
        self.assertEqual(first["covered_shortfall_gh"], 708000)

    def test_a_new_reboot_prevents_stitching_together_two_attempts(self):
        self.execute("INSERT INTO events VALUES(3600.5, 'controller_start')")
        self.execute("INSERT INTO events VALUES(8970, 'unexpected_reboot')")
        result = self.report()
        self.assertEqual(result["next_event"], "unexpected_reboot")
        self.assertIsNotNone(result["first_complete_hour"][90])
        self.assertIsNone(result["first_complete_hour"][95])
        self.assertIsNone(result["first_complete_hour"][100])

    def test_missing_baseline_and_bad_timestamps_fail_closed(self):
        self.execute("DELETE FROM minutes WHERE minute=180")
        with self.assertRaises(ValueError):
            self.report()
        with self.assertRaises(ValueError):
            self.report(start=3599)
        with self.assertRaises(ValueError):
            _epoch("2026-12-22T01:41:11")
        self.assertEqual(_epoch("2026-12-22T01:41:11-07:00"), _epoch("2026-12-22T08:41:11Z"))

    def test_missing_snapshot_is_never_created(self):
        missing = self.path.with_name("absent.sqlite3")
        with self.assertRaises(sqlite3.OperationalError):
            recovery_report(missing, prior_end=3600, start=3600, until=7200)
        self.assertFalse(missing.exists())

    def test_first_minute_and_hour_are_different_measurements(self):
        goals = self.report()["milestones_ghs"]
        self.assertEqual(goals[2000]["first_useful_minute"]["elapsed_seconds"], 3660)
        self.assertEqual(goals[2000]["first_useful_hour"]["elapsed_seconds"], 7200)
        self.assertEqual(goals[2100], {})
        self.execute("DELETE FROM minutes WHERE minute=7200")
        goals = self.report()["milestones_ghs"]
        self.assertEqual(goals[2000]["first_useful_minute"]["end_epoch"], 7320)
        self.assertNotIn("first_useful_hour", goals[2000])

    def test_rejects_mixed_counters_and_rounding_cannot_create_a_milestone(self):
        self.execute("UPDATE minutes SET payload=json_set(payload, '$.pool_gh', 119999.99) WHERE minute=7200")
        self.execute("UPDATE minutes SET payload=json_set(payload, '$.rejected', 1) WHERE minute=7260")
        self.execute("UPDATE minutes SET payload=json_set(payload, '$.counter_seconds', 59.9) WHERE minute=7320")
        self.execute("UPDATE minutes SET payload=json_set(payload, '$.tracked', 20) WHERE minute=7380")
        goals = self.report()["milestones_ghs"]
        self.assertEqual(goals[2000]["first_useful_minute"]["end_epoch"], 7500)
        self.assertNotIn("first_useful_hour", goals[2000])
