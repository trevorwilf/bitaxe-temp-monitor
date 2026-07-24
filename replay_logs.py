"""Validate and summarize a structured hypertuning event journal.

This intentionally performs no miner I/O. It reconstructs request/trial/session state
from one or more rotated JSONL parts and reports gaps that would make a run difficult
to audit or replay in a future controller simulator.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
from collections import Counter
from pathlib import Path
from typing import Iterable, List


TERMINAL_SETTING_EVENTS = {
    "setting_failed",
    "setting_verified",
    "setting_verification_mismatch",
    "setting_verification_superseded",
}


def load_events(paths: Iterable[str]) -> List[dict]:
    events = []
    for raw_path in paths:
        path = Path(raw_path)
        with path.open("r", encoding="utf-8") as source:
            for line_number, line in enumerate(source, start=1):
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError as error:
                    raise ValueError(f"{path}:{line_number}: invalid JSON: {error}") from error
                if not isinstance(event, dict):
                    raise ValueError(f"{path}:{line_number}: event must be a JSON object")
                event["_source"] = f"{path}:{line_number}"
                events.append(event)
    return sorted(events, key=lambda item: (item.get("sequence", -1), item["_source"]))


def audit_events(events: Iterable[dict]) -> dict:
    rows = list(events)
    errors = []
    warnings = []
    event_ids = set()
    sessions = {row.get("session_id") for row in rows if row.get("session_id")}
    sequences = []
    requested_settings = {}
    terminal_settings = set()
    trials_started = set()
    trials_completed = set()
    phases = []

    for row in rows:
        source = row.get("_source", "event")
        for required in (
            "schema_version",
            "event_id",
            "event",
            "session_id",
            "sequence",
            "timestamp_utc",
            "miner_key",
            "mode",
            "payload",
        ):
            if required not in row:
                errors.append(f"{source}: missing {required}")
        event_id = row.get("event_id")
        if event_id in event_ids:
            errors.append(f"{source}: duplicate event_id {event_id}")
        elif event_id:
            event_ids.add(event_id)
        sequence = row.get("sequence")
        if isinstance(sequence, int):
            sequences.append(sequence)

        event_type = row.get("event")
        request_id = row.get("request_id")
        trial_id = row.get("trial_id")
        if event_type == "setting_requested" and request_id:
            requested_settings[request_id] = source
        if event_type in TERMINAL_SETTING_EVENTS and request_id:
            terminal_settings.add(request_id)
        if event_type == "trial_started" and trial_id:
            trials_started.add(trial_id)
        if event_type == "trial_completed" and trial_id:
            trials_completed.add(trial_id)
        if event_type == "phase_changed":
            payload = row.get("payload") or {}
            phases.append({"sequence": sequence, "from": payload.get("from"), "to": payload.get("to")})

    if len(sessions) > 1:
        errors.append(f"journal mixes {len(sessions)} session IDs")
    if sequences:
        expected = list(range(min(sequences), max(sequences) + 1))
        if sequences != expected:
            missing = sorted(set(expected) - set(sequences))
            duplicate_count = len(sequences) - len(set(sequences))
            errors.append(
                f"event sequence is not contiguous (missing={missing[:20]}, duplicates={duplicate_count})"
            )
    unresolved_settings = sorted(set(requested_settings) - terminal_settings)
    if unresolved_settings:
        warnings.append(
            f"{len(unresolved_settings)} setting request(s) lack failed/verified/mismatch completion"
        )
    unresolved_trials = sorted(trials_started - trials_completed)
    if unresolved_trials:
        warnings.append(
            f"{len(unresolved_trials)} trial(s) started without a completion event"
        )
    if rows and rows[0].get("event") != "session_started":
        warnings.append("first available event is not session_started")
    if rows and rows[-1].get("event") != "session_stopped":
        warnings.append("last available event is not session_stopped")

    counts = Counter(row.get("event", "unknown") for row in rows)
    return {
        "valid": not errors,
        "session_id": next(iter(sessions), None),
        "event_count": len(rows),
        "sequence_start": min(sequences) if sequences else None,
        "sequence_end": max(sequences) if sequences else None,
        "event_counts": dict(sorted(counts.items())),
        "setting_requests": len(requested_settings),
        "unresolved_setting_request_ids": unresolved_settings,
        "trials_started": len(trials_started),
        "trials_completed": len(trials_completed),
        "unresolved_trial_ids": unresolved_trials,
        "phase_transitions": phases,
        "errors": errors,
        "warnings": warnings,
    }


def discover_parts(value: str) -> List[str]:
    path = Path(value)
    if path.is_dir():
        return sorted(str(item) for item in path.glob("hypertune-events-*.jsonl"))
    matches = sorted(glob.glob(value))
    return matches or ([value] if os.path.isfile(value) else [])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate and summarize rotated hypertuning JSONL events."
    )
    parser.add_argument(
        "path",
        help="Event directory, JSONL file, or quoted wildcard for one session's parts.",
    )
    args = parser.parse_args(argv)
    paths = discover_parts(args.path)
    if not paths:
        parser.error("no event JSONL files matched")
    try:
        report = audit_events(load_events(paths))
    except (OSError, ValueError) as error:
        print(json.dumps({"valid": False, "errors": [str(error)]}, indent=2))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
