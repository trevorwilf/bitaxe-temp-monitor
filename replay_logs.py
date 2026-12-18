"""Validate and summarize a structured hypertuning event journal.

This intentionally performs no miner I/O. It reconstructs request/trial/session state
from one or more rotated JSONL parts and reports gaps that would make a run difficult
to audit or replay in a future controller simulator.
"""

from __future__ import annotations

import argparse
import glob
import json
import math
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


def _point(value) -> tuple | None:
    if not isinstance(value, dict):
        return None
    try:
        return (
            int(value["frequency_mhz"]),
            int(value["voltage_mv"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def replay_policy(
    events: Iterable[dict],
    *,
    desired_min_frequency_mhz: int | None = None,
    bridge_handoff_failures: int = 2,
    settling_windows: int = 2,
    limits: dict | None = None,
) -> dict:
    """Deterministically analyze a recorded run under the frontier policy.

    This simulator performs no miner I/O.  Recorded decisions remain facts;
    the report identifies the point at which the new policy would have stopped
    a repeated bridge loop, and separates post-VCORE settling windows from
    settled qualification evidence.
    """
    rows = sorted(
        list(events),
        key=lambda item: (
            int(item.get("sequence", -1)),
            str(item.get("_source", "")),
        ),
    )
    bridge_handoff_failures = max(1, int(bridge_handoff_failures))
    settling_windows = max(0, int(settling_windows))
    recorded_limits = limits is None
    limits = dict(limits or {})
    transitions = []
    rollback_counts = Counter()
    handoffs = []
    locked_edges = set()
    voltage_probes = []
    active_probe = None
    window_count = 0
    hard_safety_violations = []
    current_pressure_windows = []
    inconclusive_current_windows = []
    diagnostic_window_count = 0
    soft_slope_only_windows = 0

    def finite(value):
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None

    def current_evidence(observation: dict) -> dict:
        warning = finite(limits.get(
            "regulator_current_warning_a", limits.get("output_current_warning_a")
        ))
        hard = finite(limits.get(
            "regulator_current_hard_limit_a", limits.get("output_current_hard_limit_a")
        ))
        required = warning is not None or hard is not None
        values = [observation.get("output_current_a")]
        values.extend(
            observation[field]
            for field in ("output_current_p95_a", "output_current_max_a")
            if observation.get(field) is not None
        )
        numbers = [finite(value) for value in values]
        usable = [value for value in numbers if value is not None and value >= 0]
        trend = observation.get("output_current_slope_a_per_min")
        return {
            "inconclusive": required and (
                len(usable) != len(numbers)
                or (trend is not None and finite(trend) is None)
            ),
            "pressure": warning is not None and any(value >= warning for value in usable),
            "hard_fault": hard is not None and any(value >= hard for value in usable),
            "sampled_max_a": max(usable) if usable else None,
        }

    def hard_violation(observation: dict) -> list:
        failed = []
        checks = (
            ("asic_temp_c", "max_asic_temperature_c", ">"),
            ("vr_temp_c", "max_vr_temperature_c", ">"),
            ("power_w", "max_power_w", ">"),
        )
        for field, limit_field, _ in checks:
            value = observation.get(field)
            boundary = limits.get(limit_field)
            try:
                if (
                    boundary is not None
                    and value is not None
                    and float(value) >= float(boundary)
                ):
                    failed.append(limit_field)
            except (TypeError, ValueError):
                pass
        try:
            input_mv = observation.get("min_input_voltage_mv")
            minimum = limits.get("min_input_voltage_mv")
            if (
                minimum is not None
                and input_mv is not None
                and float(input_mv) < float(minimum)
            ):
                failed.append("min_input_voltage_mv")
        except (TypeError, ValueError):
            pass
        if observation.get("fault_active") is True:
            failed.append("fault_active")
        if observation.get("mining_paused") is True:
            failed.append("mining_paused")
        if current_evidence(observation)["hard_fault"]:
            failed.append("output_current_hard_limit_a")
        return failed

    for row in rows:
        event_type = str(row.get("event") or "")
        payload = row.get("payload") or {}
        # Explicit replay limits are a fixed what-if policy. Otherwise replay
        # the worker-confirmed limits, never pending or rejected proposals.
        if recorded_limits and event_type == "session_started":
            bounds = payload.get("configured_bounds") or {}
            policy = payload.get("output_current_policy") or {}
            limits = {
                "max_asic_temperature_c": bounds.get("max_asic_temperature_c"),
                "max_vr_temperature_c": bounds.get("max_vr_temperature_c"),
                "max_power_w": bounds.get("hard_max_power_w", bounds.get("max_power_w")),
                "regulator_current_warning_a": policy.get("warning_a"),
                "regulator_current_hard_limit_a": policy.get("hard_limit_a"),
            }
        elif recorded_limits and event_type == "live_limits_updated":
            after = payload.get("after") or {}
            for source, name in (
                ("max_temp", "max_asic_temperature_c"), ("max_vr_temp", "max_vr_temperature_c"),
                ("hard_max_watts", "max_power_w"), ("regulator_current_warning_a", "regulator_current_warning_a"),
                ("regulator_current_hard_limit_a", "regulator_current_hard_limit_a"),
            ):
                if finite(after.get(source)) is not None:
                    limits[name] = after[source]
            active_probe = None
        elif event_type == "timing_margin_probe_requested":
            point = _point(payload.get("point"))
            if point is not None:
                active_probe = {
                    "point": point,
                    "started_sequence": row.get("sequence"),
                    "windows": 0,
                    "settling_windows": 0,
                    "qualification_windows": 0,
                    "diagnostic_windows": 0,
                    "unqualified_windows": 0,
                    "soft_slope_only_windows": 0,
                    "hard_safety_windows": 0,
                }
                voltage_probes.append(active_probe)
        elif event_type == "window_completed":
            window_count += 1
            observation = payload.get("observation") or {}
            point = _point(observation.get("point"))
            diagnostic = observation.get("window_kind", "qualification") != "qualification"
            if diagnostic:
                diagnostic_window_count += 1
            current = current_evidence(observation)
            for key, destination in (
                ("pressure", current_pressure_windows),
                ("inconclusive", inconclusive_current_windows),
            ):
                if current[key]:
                    destination.append({
                        "sequence": row.get("sequence"),
                        "point": point,
                        "sampled_max_a": current["sampled_max_a"],
                    })
            failed = hard_violation(observation)
            if failed:
                hard_safety_violations.append(
                    {
                        "sequence": row.get("sequence"),
                        "point": point,
                        "failed": failed,
                    }
                )
            if active_probe is not None and point == active_probe["point"]:
                active_probe["windows"] += 1
                if diagnostic:
                    active_probe["diagnostic_windows"] += 1
                    if failed:
                        active_probe["hard_safety_windows"] += 1
                elif (
                    active_probe["windows"] - active_probe["diagnostic_windows"]
                    <= settling_windows
                ):
                    active_probe["settling_windows"] += 1
                    if failed:
                        active_probe["hard_safety_windows"] += 1
                    else:
                        try:
                            asic_slope = float(
                                observation.get(
                                    "asic_temp_slope_c_per_min"
                                )
                            )
                        except (TypeError, ValueError):
                            asic_slope = 0.0
                        try:
                            vr_slope = float(
                                observation.get(
                                    "vr_temp_slope_c_per_min"
                                )
                            )
                        except (TypeError, ValueError):
                            vr_slope = 0.0
                        if asic_slope > 0.05 or vr_slope > 0.05:
                            active_probe["soft_slope_only_windows"] += 1
                            soft_slope_only_windows += 1
                else:
                    if failed or current["pressure"] or current["inconclusive"]:
                        active_probe["unqualified_windows"] += 1
                    else:
                        active_probe["qualification_windows"] += 1
        elif event_type == "decision" and payload.get("changed"):
            source = _point(payload.get("from"))
            target = _point(payload.get("to"))
            if source is None or target is None:
                continue
            transition = {
                "sequence": row.get("sequence"),
                "from": source,
                "to": target,
                "reason": str(payload.get("reason") or ""),
            }
            transitions.append(transition)
            if active_probe is not None and target != active_probe["point"]:
                active_probe = None
            if source[0] <= target[0]:
                continue
            edge = (target, source)
            rollback_counts[edge] += 1
            below_desired = bool(
                desired_min_frequency_mhz is None
                or target[0] < int(desired_min_frequency_mhz)
            )
            if (
                below_desired
                and rollback_counts[edge] >= bridge_handoff_failures
                and edge not in locked_edges
            ):
                locked_edges.add(edge)
                handoffs.append(
                    {
                        "sequence": row.get("sequence"),
                        "champion": {
                            "frequency_mhz": target[0],
                            "voltage_mv": target[1],
                        },
                        "blocked_candidate": {
                            "frequency_mhz": source[0],
                            "voltage_mv": source[1],
                        },
                        "failures": rollback_counts[edge],
                        "reason": (
                            "repeated bridge rollback reached the configured "
                            "reachable-frontier handoff threshold"
                        ),
                    }
                )

    avoidable_retries = 0
    for edge, count in rollback_counts.items():
        avoidable_retries += max(0, count - bridge_handoff_failures)
    return {
        "window_count": window_count,
        "diagnostic_window_count": diagnostic_window_count,
        "setting_changes": len(transitions),
        "bridge_rollback_counts": [
            {
                "champion": {
                    "frequency_mhz": edge[0][0],
                    "voltage_mv": edge[0][1],
                },
                "blocked_candidate": {
                    "frequency_mhz": edge[1][0],
                    "voltage_mv": edge[1][1],
                },
                "rollbacks": count,
            }
            for edge, count in sorted(rollback_counts.items())
        ],
        "frontier_handoffs": handoffs,
        "avoidable_retries_after_handoff": avoidable_retries,
        "voltage_probes": voltage_probes,
        "settling_windows_rescued_from_soft_slope_rejection": (
            soft_slope_only_windows
        ),
        "hard_safety_violations": hard_safety_violations,
        "output_current_pressure_windows": current_pressure_windows,
        "inconclusive_output_current_windows": inconclusive_current_windows,
        "policy_invariants": {
            "frontier_handoff_available": bool(handoffs),
            "hard_safety_preserved_during_settling": not bool(
                hard_safety_violations
            ),
            "no_device_io_performed": True,
            "output_current_evidence_conclusive": not bool(inconclusive_current_windows),
        },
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
    parser.add_argument(
        "--policy-replay",
        action="store_true",
        help="Add deterministic reachable-frontier and settling-policy analysis.",
    )
    parser.add_argument("--desired-min-frequency", type=int, default=None)
    parser.add_argument("--handoff-failures", type=int, default=2)
    parser.add_argument("--settling-windows", type=int, default=2)
    args = parser.parse_args(argv)
    paths = discover_parts(args.path)
    if not paths:
        parser.error("no event JSONL files matched")
    try:
        events = load_events(paths)
        report = audit_events(events)
        if args.policy_replay:
            report["policy_replay"] = replay_policy(
                events,
                desired_min_frequency_mhz=args.desired_min_frequency,
                bridge_handoff_failures=args.handoff_failures,
                settling_windows=args.settling_windows,
            )
    except (OSError, ValueError) as error:
        print(json.dumps({"valid": False, "errors": [str(error)]}, indent=2))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
