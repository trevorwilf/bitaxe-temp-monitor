import csv
import json
import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from run_logging import RunLogger, pseudonymous_miner_key


class RunLoggerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_session_events_samples_and_incident_are_correlated_and_redacted(self):
        identity = "AA:BB:CC:DD:EE:FF"
        logger = RunLogger(
            self.temp_dir.name,
            identity,
            "observe",
            session_payload={
                "cooling_profile": "summer",
                "pool_password": "do-not-log-me",
                "passed": True,
                "bypassed": False,
            },
            private_values=["192.168.1.10"],
        )
        request_id = logger.new_id("setting-request")
        logger.emit(
            "setting_requested",
            {
                "frequency_mhz": 1000,
                "voltage_mv": 1200,
                "wifiPassword": "also-secret",
                "message": "192.168.1.10 -> requested",
            },
            request_id=request_id,
        )
        logger.record_sample(
            {
                "hashRate": 2200,
                "frequency": 1000,
                "stratumUser": "wallet-worker",
            },
            pending_request_id=request_id,
        )
        incident_id = logger.dump_incident("test_fault", {"request_id": request_id})
        logger.close("test_complete", {"verified": True})

        root = Path(self.temp_dir.name) / "structured"
        manifest = json.loads(next((root / "sessions").glob("*.json")).read_text(encoding="utf-8"))
        events = [
            json.loads(line)
            for path in (root / "events").glob("*.jsonl")
            for line in path.read_text(encoding="utf-8").splitlines()
        ]
        samples = [
            json.loads(line)
            for path in (root / "samples").glob("*.jsonl")
            for line in path.read_text(encoding="utf-8").splitlines()
        ]
        incident = json.loads(
            next((root / "incidents").glob(f"incident-{incident_id}.json")).read_text(
                encoding="utf-8"
            )
        )
        all_text = "\n".join(
            json.dumps(value) for value in [manifest, events, samples, incident]
        )

        self.assertEqual(manifest["session_id"], logger.session_id)
        self.assertEqual(manifest["miner_key"], pseudonymous_miner_key(identity))
        self.assertEqual(manifest["stop_reason"], "test_complete")
        self.assertTrue(any(event["event"] == "session_started" for event in events))
        self.assertTrue(any(event["event"] == "session_stopped" for event in events))
        self.assertEqual(samples[0]["pending_request_id"], request_id)
        self.assertEqual(incident["samples"][0]["session_id"], logger.session_id)
        self.assertNotIn(identity, all_text)
        self.assertNotIn("192.168.1.10", all_text)
        self.assertNotIn("do-not-log-me", all_text)
        self.assertNotIn("also-secret", all_text)
        self.assertNotIn("wallet-worker", all_text)
        self.assertIn("[redacted]", all_text)
        self.assertIn('"passed": true', all_text)
        self.assertIn('"bypassed": false', all_text)

    def test_queue_overflow_is_counted_and_never_raised(self):
        logger = RunLogger(self.temp_dir.name, "miner", "active")
        with mock.patch.object(logger._queue, "put_nowait", side_effect=queue.Full):
            result = logger.emit("will_drop", {"value": 1})

        self.assertIsNone(result)
        self.assertEqual(logger.health()["dropped"], 1)
        logger.close("test_complete")

    def test_filesystem_failure_is_advisory_and_visible_in_health(self):
        logger = RunLogger(self.temp_dir.name, "miner", "observe")
        invalid_directory = Path(self.temp_dir.name) / "not-a-directory"
        invalid_directory.write_text("file", encoding="utf-8")
        logger._directories["events"] = invalid_directory

        logger.emit("cannot_write", {"value": 1})
        logger._queue.join()

        self.assertGreaterEqual(logger.health()["failures"], 1)
        self.assertIn("Error", logger.health()["last_error"])
        logger.close("test_complete")

    def test_rotation_creates_ordered_parts(self):
        logger = RunLogger(
            self.temp_dir.name,
            "miner",
            "active",
            rotate_mb=0.001,
        )
        for index in range(8):
            logger.emit("large", {"index": index, "payload": "x" * 600})
        logger.close("test_complete")

        parts = sorted(
            (Path(self.temp_dir.name) / "structured" / "events").glob("*.jsonl")
        )
        self.assertGreaterEqual(len(parts), 2)

    def test_compatibility_csv_is_written_asynchronously_and_migrated(self):
        path = Path(self.temp_dir.name) / "legacy.csv"
        path.write_text("timestamp,hashrate\nold,2000\n", encoding="utf-8")
        logger = RunLogger(self.temp_dir.name, "miner", "observe")

        self.assertTrue(
            logger.record_csv(
                str(path),
                ["timestamp", "session_id", "hashrate"],
                {"timestamp": "new", "session_id": "session-1", "hashrate": 2100},
            )
        )
        logger.close("test_complete")

        with path.open("r", encoding="utf-8", newline="") as source:
            rows = list(csv.DictReader(source))
        self.assertEqual(rows[0]["hashrate"], "2000")
        self.assertEqual(rows[1]["session_id"], "session-1")

    def test_repeated_diagnostic_incidents_are_coalesced_and_daily_summary_written(self):
        logger = RunLogger(
            self.temp_dir.name,
            "miner",
            "active",
            incident_coalescing_enabled=True,
            incident_coalesce_seconds=3600,
            incident_repeat_snapshot_every=12,
            daily_summary_enabled=True,
            daily_summary_interval_seconds=30,
        )
        context = {
            "from": {"frequency_mhz": 940, "voltage_mv": 1205},
            "to": {"frequency_mhz": 935, "voltage_mv": 1200},
            "reason": "temperature slope 0.14 exceeded 0.05",
        }
        first = logger.dump_incident(
            "timing_margin_adjustment", context
        )
        second = logger.dump_incident(
            "timing_margin_adjustment",
            {
                **context,
                "reason": "temperature slope 0.16 exceeded 0.05",
            },
        )
        logger.emit(
            "window_completed",
            {
                "observation": {
                    "point": {
                        "frequency_mhz": 935,
                        "voltage_mv": 1200,
                    },
                    "median_hashrate_ghs": 1840,
                    "error_pct": 0.5,
                    "power_w": 31,
                    "asic_temp_c": 55,
                    "vr_temp_c": 69,
                    "outdoor_temperature_c": 25,
                }
            },
        )
        logger.close("test_complete")

        root = Path(self.temp_dir.name) / "structured"
        second_session = RunLogger(
            self.temp_dir.name,
            "miner",
            "active",
            daily_summary_enabled=True,
            daily_summary_interval_seconds=30,
        )
        second_session.emit(
            "window_completed",
            {
                "observation": {
                    "point": {
                        "frequency_mhz": 935,
                        "voltage_mv": 1200,
                    },
                    "median_hashrate_ghs": 1860,
                    "error_pct": 0.3,
                    "power_w": 30,
                    "asic_temp_c": 54,
                    "vr_temp_c": 68,
                    "outdoor_temperature_c": 24,
                }
            },
        )
        second_session.close("second_session_complete")

        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(len(list((root / "incidents").glob("*.json"))), 1)
        daily = json.loads(
            next((root / "summaries").glob("daily-*.json")).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(daily["incidents_coalesced"], 1)
        self.assertEqual(daily["points"]["935/1200"]["windows"], 2)
        self.assertEqual(
            daily["points"]["935/1200"]["hashrate_ghs_mean"], 1850
        )
        self.assertEqual(len(daily["session_ids"]), 2)
        self.assertEqual(
            logger.health()["incidents_coalesced"], 1
        )

    def test_current_statistics_preserve_unknowns_and_survive_session_restart(self):
        point = {"frequency_mhz": 950, "voltage_mv": 1225}
        for samples in (
            [{"output_current_a": None}, {"output_current_a": float("nan")}],
            [{"output_current_a": 23, "output_current_p95_a": 23.5,
              "output_current_max_a": 24, "output_current_slope_a_per_min": -0.1,
              "window_kind": "diagnostic", "window_duration_seconds": 90}],
            [{"output_current_a": 24, "output_current_p95_a": 24.2,
              "output_current_max_a": 24.5, "output_current_slope_a_per_min": 0.2,
              "window_kind": "qualification", "window_duration_seconds": 180}],
        ):
            logger = RunLogger(self.temp_dir.name, "miner", "active")
            for sample in samples:
                logger.emit("window_completed", {"observation": {
                    "point": point, "median_hashrate_ghs": 1900, **sample,
                }})
            logger.close("test_complete")
            summary_path = next((Path(self.temp_dir.name) / "structured" / "summaries").glob("daily-*.json"))
            row = json.loads(summary_path.read_text(encoding="utf-8"))["points"]["950/1225"]
            if len(samples) == 2:
                self.assertIsNone(row["output_current_a_mean"])
                self.assertIsNone(row["output_current_max_a"])
                self.assertEqual(row["output_current_samples"], 0)
        self.assertEqual(row["windows"], 4)
        self.assertEqual(row["qualification_windows"], 3)
        self.assertEqual(row["diagnostic_windows"], 1)
        self.assertEqual(row["observed_duration_seconds"], 270)
        self.assertEqual(row["output_current_a_mean"], 23.5)
        self.assertEqual(row["output_current_samples"], 2)
        self.assertEqual(row["output_current_p95_a_max"], 24.2)
        self.assertEqual(row["output_current_max_a"], 24.5)
        self.assertEqual(row["output_current_slope_a_per_min_max"], 0.2)

    def test_current_fault_incidents_always_preserve_prefault_samples(self):
        logger = RunLogger(self.temp_dir.name, "miner", "active")
        logger.record_sample({"output_current_a": 26.5, "current": 26500})
        first = logger.dump_incident("output_overcurrent", {"fault": True})
        second = logger.dump_incident("output_overcurrent", {"fault": True})
        logger.close("test_complete")
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        root = Path(self.temp_dir.name) / "structured" / "incidents"
        self.assertEqual(len(list(root.glob("*.json"))), 2)
        incident = json.loads(next(root.glob(f"incident-{first}.json")).read_text(encoding="utf-8"))
        self.assertEqual(incident["samples"][0]["telemetry"]["output_current_a"], 26.5)


if __name__ == "__main__":
    unittest.main()
