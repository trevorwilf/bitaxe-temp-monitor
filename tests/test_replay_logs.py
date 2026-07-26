import json
import tempfile
import unittest
from pathlib import Path

from replay_logs import audit_events, load_events, replay_policy


def event(sequence, event_type, **correlation):
    return {
        "schema_version": 1,
        "event_id": f"event-{sequence}",
        "event": event_type,
        "session_id": "session-1",
        "sequence": sequence,
        "timestamp_utc": "2026-01-01T00:00:00+00:00",
        "miner_key": "miner-key",
        "mode": "commission",
        "payload": {},
        "window_id": correlation.get("window_id"),
        "trial_id": correlation.get("trial_id"),
        "request_id": correlation.get("request_id"),
    }


class ReplayAuditTests(unittest.TestCase):
    def test_policy_replay_identifies_repeated_bridge_frontier(self):
        rows = [event(1, "session_started")]
        for sequence, source, target in (
            (2, (935, 1200), (940, 1200)),
            (3, (940, 1205), (935, 1200)),
            (4, (935, 1200), (940, 1200)),
            (5, (940, 1205), (935, 1200)),
            (6, (935, 1200), (940, 1200)),
            (7, (940, 1205), (935, 1200)),
        ):
            row = event(sequence, "decision")
            row["payload"] = {
                "changed": True,
                "from": {
                    "frequency_mhz": source[0],
                    "voltage_mv": source[1],
                },
                "to": {
                    "frequency_mhz": target[0],
                    "voltage_mv": target[1],
                },
                "reason": "timing-margin rollback",
            }
            rows.append(row)

        report = replay_policy(
            rows,
            desired_min_frequency_mhz=1000,
            bridge_handoff_failures=2,
        )

        self.assertTrue(
            report["policy_invariants"]["frontier_handoff_available"]
        )
        self.assertEqual(len(report["frontier_handoffs"]), 1)
        self.assertEqual(
            report["frontier_handoffs"][0]["champion"][
                "frequency_mhz"
            ],
            935,
        )
        self.assertEqual(report["avoidable_retries_after_handoff"], 1)

    def test_complete_journal_is_valid(self):
        rows = [
            event(1, "session_started"),
            event(2, "trial_started", trial_id="trial-1"),
            event(3, "setting_requested", request_id="request-1"),
            event(4, "setting_acknowledged", request_id="request-1"),
            event(5, "setting_verified", request_id="request-1"),
            event(6, "trial_completed", trial_id="trial-1"),
            event(7, "session_stopped"),
        ]

        report = audit_events(rows)

        self.assertTrue(report["valid"])
        self.assertEqual(report["warnings"], [])
        self.assertEqual(report["trials_completed"], 1)

    def test_gaps_and_unresolved_actions_are_reported(self):
        rows = [
            event(1, "session_started"),
            event(3, "trial_started", trial_id="trial-1"),
            event(4, "setting_requested", request_id="request-1"),
        ]

        report = audit_events(rows)

        self.assertFalse(report["valid"])
        self.assertTrue(any("not contiguous" in value for value in report["errors"]))
        self.assertEqual(report["unresolved_setting_request_ids"], ["request-1"])
        self.assertEqual(report["unresolved_trial_ids"], ["trial-1"])

    def test_rotated_parts_are_loaded_in_sequence_order(self):
        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "part001.jsonl"
            second = Path(directory) / "part002.jsonl"
            first.write_text(json.dumps(event(2, "session_stopped")) + "\n", encoding="utf-8")
            second.write_text(json.dumps(event(1, "session_started")) + "\n", encoding="utf-8")

            rows = load_events([str(first), str(second)])

        self.assertEqual([row["sequence"] for row in rows], [1, 2])


if __name__ == "__main__":
    unittest.main()
