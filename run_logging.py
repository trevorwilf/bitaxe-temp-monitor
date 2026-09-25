"""Advisory, privacy-limited structured logging for tuner runs.

Logging must never become part of the miner control path.  ``RunLogger`` therefore
accepts records into a bounded in-memory queue, writes them on a daemon thread, and
turns every filesystem failure into health telemetry instead of an exception.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import queue
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections import Counter, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional


SCHEMA_VERSION = 1
_REDACTED = "[redacted]"
_SENSITIVE_KEY_TOKENS = {
    "credential",
    "credentials",
    "pass",
    "passwd",
    "passphrase",
    "password",
    "pool",
    "secret",
    "ssid",
    "stratum",
    "token",
    "user",
    "username",
    "wallet",
    "wifi",
}


def _is_sensitive_key(key: str) -> bool:
    """Match credential-bearing key tokens without redacting words like ``passed``."""
    # Split snake/kebab/space-delimited and camelCase API field names.  Exact
    # tokens preserve privacy for ``pool_password`` and ``wifiPassword`` while
    # leaving control evidence such as ``passed`` and ``bypassed`` intact.
    expanded = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(key or ""))
    tokens = {
        token.lower()
        for token in re.split(r"[^A-Za-z0-9]+", expanded)
        if token
    }
    return bool(tokens & _SENSITIVE_KEY_TOKENS)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def pseudonymous_miner_key(identity: str) -> str:
    """Return a stable, non-reversible short key suitable for local log joins."""
    return hashlib.sha256(str(identity or "unknown-miner").encode("utf-8")).hexdigest()[:16]


def _json_safe(value: Any, key: str = "") -> Any:
    if key and _is_sensitive_key(key):
        return _REDACTED
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {
            str(item_key): _json_safe(item_value, str(item_key))
            for item_key, item_value in value.items()
        }
    if isinstance(value, (list, tuple, set, deque)):
        return [_json_safe(item) for item in value]
    if hasattr(value, "as_dict") and callable(value.as_dict):
        return _json_safe(value.as_dict())
    return str(value)


def _replace_private_values(value: Any, private_values: tuple) -> Any:
    if isinstance(value, str):
        result = value
        for private_value in private_values:
            result = result.replace(private_value, "<miner>")
        return result
    if isinstance(value, dict):
        return {
            item_key: _replace_private_values(item_value, private_values)
            for item_key, item_value in value.items()
        }
    if isinstance(value, (list, tuple, set, deque)):
        return [_replace_private_values(item, private_values) for item in value]
    return value


def _git_revision(base_dir: str) -> Optional[str]:
    """Read a local Git revision without invoking another process."""
    try:
        git_dir = Path(base_dir) / ".git"
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref: "):
            ref = head[5:]
            ref_path = git_dir / ref
            if ref_path.exists():
                return ref_path.read_text(encoding="utf-8").strip()[:40]
            packed = git_dir / "packed-refs"
            if packed.exists():
                for line in packed.read_text(encoding="utf-8").splitlines():
                    if line and not line.startswith("#") and line.endswith(f" {ref}"):
                        return line.split(" ", 1)[0][:40]
        if re.fullmatch(r"[0-9a-fA-F]{7,40}", head):
            return head[:40]
    except (OSError, UnicodeError):
        pass
    return None


class RunLogger:
    """Non-blocking structured logger for one miner/controller session."""

    def __init__(
        self,
        logs_dir: str,
        miner_identity: str,
        mode: str,
        *,
        queue_size: int = 5000,
        rotate_mb: float = 25.0,
        retention_days: int = 30,
        incident_buffer_seconds: int = 1200,
        sample_interval_seconds: float = 5.0,
        capture_samples: bool = False,
        incident_coalescing_enabled: bool = True,
        incident_coalesce_seconds: int = 3600,
        incident_repeat_snapshot_every: int = 12,
        daily_summary_enabled: bool = True,
        daily_summary_interval_seconds: int = 300,
        base_dir: Optional[str] = None,
        session_payload: Optional[dict] = None,
        private_values: Optional[list] = None,
    ):
        self.mode = str(mode or "observe").lower()
        self.session_id = (
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            + "-"
            + uuid.uuid4().hex[:10]
        )
        self.miner_key = pseudonymous_miner_key(miner_identity)
        self._private_values = tuple(
            sorted(
                {
                    str(value)
                    for value in [miner_identity, *(private_values or [])]
                    if value not in (None, "")
                },
                key=len,
                reverse=True,
            )
        )
        self._start_utc = utc_now()
        self._start_monotonic = time.monotonic()
        self._sequence = 0
        self._sequence_lock = threading.Lock()
        self._queue: queue.Queue = queue.Queue(maxsize=max(10, int(queue_size)))
        self._stop_sentinel = object()
        self._closed = False
        self._enabled = True
        self._capture_samples = bool(capture_samples or self.mode in {"observe", "commission"})
        self._incident_coalescing_enabled = bool(incident_coalescing_enabled)
        self._incident_coalesce_seconds = max(
            0, int(incident_coalesce_seconds)
        )
        self._incident_repeat_snapshot_every = max(
            1, int(incident_repeat_snapshot_every)
        )
        self._incident_signatures: Dict[str, dict] = {}
        self._daily_summary_enabled = bool(daily_summary_enabled)
        self._daily_summary_interval_seconds = max(
            30, int(daily_summary_interval_seconds)
        )
        self._daily_summary_lock = threading.Lock()
        self._daily_summaries: Dict[str, dict] = {}
        self._last_daily_summary_enqueue = 0.0
        self._rotate_bytes = max(1024, int(float(rotate_mb) * 1024 * 1024))
        self._retention_days = max(1, int(retention_days))
        ring_size = max(
            12,
            int(max(60, int(incident_buffer_seconds)) / max(0.25, float(sample_interval_seconds))) + 2,
        )
        self._incident_ring = deque(maxlen=ring_size)
        self._parts: Dict[str, int] = {"events": 1, "samples": 1}
        self._counts = {
            "enqueued": 0,
            "written": 0,
            "dropped": 0,
            "failures": 0,
            "incidents": 0,
            "incidents_coalesced": 0,
        }
        self._health_lock = threading.Lock()
        self._last_error: Optional[str] = None
        self._last_success_utc: Optional[str] = None

        root = Path(logs_dir) / "structured"
        self._directories = {
            "root": root,
            "sessions": root / "sessions",
            "events": root / "events",
            "samples": root / "samples",
            "incidents": root / "incidents",
            "summaries": root / "summaries",
        }
        self._manifest_path = self._directories["sessions"] / f"session-{self.session_id}.json"
        stem = f"{self.miner_key}-{self.session_id}"
        self._stream_stems = {
            "events": f"hypertune-events-{stem}",
            "samples": f"telemetry-samples-{stem}",
        }
        safe_session_payload = self._sanitize(session_payload or {})
        self._manifest = {
            "schema_version": SCHEMA_VERSION,
            "session_id": self.session_id,
            "miner_key": self.miner_key,
            "mode": self.mode,
            "started_at_utc": self._start_utc,
            "ended_at_utc": None,
            "stop_reason": None,
            "git_revision": _git_revision(base_dir or os.getcwd()),
            "session_fingerprint": hashlib.sha256(
                json.dumps(
                    safe_session_payload,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest(),
            "session": safe_session_payload,
            "logger_health": {},
        }

        try:
            for directory in self._directories.values():
                directory.mkdir(parents=True, exist_ok=True)
            self._prune_old_files()
            self._write_manifest()
        except Exception as error:  # advisory boundary: intentionally broad
            self._note_failure(error)

        self._worker = threading.Thread(
            target=self._writer_loop,
            name=f"run-logger-{self.miner_key}",
            daemon=True,
        )
        self._worker.start()
        self.emit("session_started", self._manifest["session"])

    def new_id(self, prefix: str) -> str:
        return f"{prefix}-{uuid.uuid4().hex[:12]}"

    def emit(
        self,
        event_type: str,
        payload: Optional[dict] = None,
        *,
        window_id: Optional[str] = None,
        trial_id: Optional[str] = None,
        request_id: Optional[str] = None,
        critical: bool = False,
    ) -> Optional[str]:
        event_id = self.new_id("event")
        with self._sequence_lock:
            self._sequence += 1
            sequence = self._sequence
        event = {
            "schema_version": SCHEMA_VERSION,
            "event_id": event_id,
            "event": str(event_type),
            "session_id": self.session_id,
            "sequence": sequence,
            "timestamp_utc": utc_now(),
            "elapsed_monotonic_seconds": round(time.monotonic() - self._start_monotonic, 6),
            "miner_key": self.miner_key,
            "mode": self.mode,
            "window_id": window_id,
            "trial_id": trial_id,
            "request_id": request_id,
            "payload": self._sanitize(payload or {}),
        }
        enqueued = self._enqueue(("events", event), critical=critical)
        if enqueued:
            self._record_daily_event(event)
            self._maybe_queue_daily_summary()
        return event_id if enqueued else None

    def record_sample(self, telemetry: dict, *, pending_request_id: Optional[str] = None) -> None:
        sample = {
            "schema_version": SCHEMA_VERSION,
            "session_id": self.session_id,
            "timestamp_utc": utc_now(),
            "elapsed_monotonic_seconds": round(time.monotonic() - self._start_monotonic, 6),
            "miner_key": self.miner_key,
            "mode": self.mode,
            "pending_request_id": pending_request_id,
            "telemetry": self._sanitize(telemetry),
        }
        self._incident_ring.append(sample)
        if self._capture_samples:
            self._enqueue(("samples", sample))

    def record_csv(self, path: str, fieldnames: list, row: dict) -> bool:
        """Queue a compatibility CSV row on the same advisory writer thread."""
        return self._enqueue(
            (
                "csv",
                {
                    "path": str(path),
                    "fieldnames": list(fieldnames),
                    "row": dict(row),
                },
            )
        )

    @staticmethod
    def _normalized_incident_reason(value: Any) -> str:
        text = str(value or "").lower()
        text = re.sub(r"\b\d+(?:\.\d+)?\b", "#", text)
        return re.sub(r"\s+", " ", text).strip()[:500]

    def _incident_signature(self, kind: str, context: dict) -> str:
        compact = {
            "kind": str(kind),
            "from": context.get("from"),
            "to": context.get("to"),
            "reason": self._normalized_incident_reason(
                context.get("reason")
            ),
        }
        return hashlib.sha256(
            json.dumps(
                compact, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()[:20]

    def dump_incident(
        self,
        kind: str,
        context: Optional[dict] = None,
        *,
        severity: str = "diagnostic",
    ) -> Optional[str]:
        safe_context = self._sanitize(context or {})
        signature = self._incident_signature(str(kind), safe_context)
        now = time.time()
        critical_kinds = {
            "regulator_off",
            "device_identity_lost",
            "crash",
            "recovery_failed",
            "hard_temperature",
            "hard_power",
            "hard_current",
            "output_overcurrent",
        }
        critical = str(severity).lower() in {
            "critical",
            "crash",
            "safety",
        } or str(kind) in critical_kinds
        prior = self._incident_signatures.get(signature)
        occurrence = int((prior or {}).get("count", 0)) + 1
        if (
            self._incident_coalescing_enabled
            and not critical
            and prior is not None
            and now - float(prior.get("last_snapshot_epoch") or 0.0)
            < self._incident_coalesce_seconds
        ):
            prior["count"] = occurrence
            prior["last_seen_epoch"] = now
            prior["suppressed"] = int(prior.get("suppressed", 0)) + 1
            self._incident_signatures[signature] = prior
            if (
                prior["count"] % self._incident_repeat_snapshot_every
                != 0
            ):
                with self._health_lock:
                    self._counts["incidents_coalesced"] += 1
                self.emit(
                    "incident_coalesced",
                    {
                        "kind": str(kind),
                        "signature": signature,
                        "occurrence": prior["count"],
                        "suppressed_since_snapshot": prior["suppressed"],
                        "severity": str(severity),
                    },
                )
                return None
        self._incident_signatures[signature] = {
            "count": occurrence,
            "first_seen_epoch": float(
                (prior or {}).get("first_seen_epoch") or now
            ),
            "last_seen_epoch": now,
            "last_snapshot_epoch": now,
            "suppressed": 0,
        }
        incident_id = self.new_id("incident")
        incident = {
            "schema_version": SCHEMA_VERSION,
            "incident_id": incident_id,
            "session_id": self.session_id,
            "timestamp_utc": utc_now(),
            "miner_key": self.miner_key,
            "mode": self.mode,
            "kind": str(kind),
            "severity": str(severity),
            "signature": signature,
            "occurrence": self._incident_signatures[signature]["count"],
            "context": safe_context,
            "samples": list(self._incident_ring),
        }
        if self._enqueue(("incident", incident)):
            with self._health_lock:
                self._counts["incidents"] += 1
            self.emit(
                "incident_snapshot_requested",
                {
                    "incident_id": incident_id,
                    "kind": kind,
                    "severity": severity,
                    "signature": signature,
                    "occurrence": incident["occurrence"],
                },
            )
            return incident_id
        return None

    @staticmethod
    def _numeric(value: Any) -> Optional[float]:
        try:
            result = float(value)
        except (TypeError, ValueError):
            return None
        return result if math.isfinite(result) else None

    def _record_daily_event(self, event: dict) -> None:
        if not self._daily_summary_enabled:
            return
        day = str(event.get("timestamp_utc") or utc_now())[:10]
        payload = event.get("payload") or {}
        with self._daily_summary_lock:
            if day not in self._daily_summaries:
                self._daily_summaries[day] = self._load_daily_summary(
                    day, event.get("timestamp_utc")
                )
            summary = self._daily_summaries[day]
            session_ids = list(summary.get("session_ids") or [])
            if self.session_id not in session_ids:
                session_ids.append(self.session_id)
            summary["session_ids"] = session_ids
            summary["updated_at_utc"] = event.get("timestamp_utc")
            counts = Counter(summary.get("event_counts") or {})
            counts[str(event.get("event") or "unknown")] += 1
            summary["event_counts"] = dict(sorted(counts.items()))
            event_type = str(event.get("event") or "")
            if event_type == "decision" and payload.get("changed"):
                summary["setting_changes"] += 1
            if event_type == "incident_snapshot_requested":
                summary["incidents"] += 1
            if event_type == "incident_coalesced":
                summary["incidents_coalesced"] += 1
            if event_type != "window_completed":
                return
            observation = payload.get("observation") or {}
            point = observation.get("point") or {}
            try:
                point_key = (
                    f"{int(point['frequency_mhz'])}/"
                    f"{int(point['voltage_mv'])}"
                )
            except (KeyError, TypeError, ValueError):
                return
            row = summary["points"].setdefault(
                point_key,
                {
                    "windows": 0,
                    "hashrate_ghs_sum": 0.0,
                    "hashrate_ghs_min": None,
                    "hashrate_ghs_max": None,
                    "error_pct_sum": 0.0,
                    "error_samples": 0,
                    "power_w_sum": 0.0,
                    "power_samples": 0,
                    "output_current_a_sum": 0.0,
                    "output_current_samples": 0,
                    "output_current_p95_a_max": None,
                    "output_current_max_a": None,
                    "output_current_slope_a_per_min_max": None,
                    "qualification_windows": 0,
                    "diagnostic_windows": 0,
                    "observed_duration_seconds": 0.0,
                    "asic_temp_c_max": None,
                    "vr_temp_c_max": None,
                    "outdoor_temperature_c_min": None,
                    "outdoor_temperature_c_max": None,
                },
            )
            row["windows"] += 1
            kind = observation.get("window_kind", "qualification")
            kind_counter = (
                "qualification_windows" if kind == "qualification"
                else "diagnostic_windows"
            )
            row[kind_counter] = int(row.get(kind_counter) or 0) + 1
            duration = self._numeric(observation.get("window_duration_seconds"))
            if duration is not None and duration > 0:
                row["observed_duration_seconds"] = (
                    float(row.get("observed_duration_seconds") or 0.0) + duration
                )
            metric_map = {
                "hashrate": self._numeric(
                    observation.get("median_hashrate_ghs")
                ),
                "error": self._numeric(observation.get("error_pct")),
                "power": self._numeric(observation.get("power_w")),
                "output_current": self._numeric(observation.get("output_current_a")),
                "asic": self._numeric(observation.get("asic_temp_c")),
                "vr": self._numeric(observation.get("vr_temp_c")),
                "outdoor": self._numeric(
                    observation.get("outdoor_temperature_c")
                ),
            }
            if metric_map["hashrate"] is not None:
                value = metric_map["hashrate"]
                row["hashrate_ghs_sum"] += value
                row["hashrate_ghs_min"] = (
                    value
                    if row["hashrate_ghs_min"] is None
                    else min(row["hashrate_ghs_min"], value)
                )
                row["hashrate_ghs_max"] = (
                    value
                    if row["hashrate_ghs_max"] is None
                    else max(row["hashrate_ghs_max"], value)
                )
            if metric_map["error"] is not None:
                row["error_pct_sum"] += metric_map["error"]
                row["error_samples"] += 1
            if metric_map["power"] is not None:
                row["power_w_sum"] += metric_map["power"]
                row["power_samples"] += 1
            current = metric_map["output_current"]
            if current is not None and current >= 0:
                row["output_current_a_sum"] += current
                row["output_current_samples"] += 1
            for field, destination in (
                ("output_current_p95_a", "output_current_p95_a_max"),
                ("output_current_max_a", "output_current_max_a"),
                ("output_current_slope_a_per_min", "output_current_slope_a_per_min_max"),
            ):
                value = self._numeric(observation.get(field))
                if value is None or (field != "output_current_slope_a_per_min" and value < 0):
                    continue
                previous = row.get(destination)
                row[destination] = value if previous is None else max(previous, value)
            for metric, destination in (
                ("asic", "asic_temp_c_max"),
                ("vr", "vr_temp_c_max"),
            ):
                value = metric_map[metric]
                if value is not None:
                    row[destination] = (
                        value
                        if row[destination] is None
                        else max(row[destination], value)
                    )
            outdoor = metric_map["outdoor"]
            if outdoor is not None:
                row["outdoor_temperature_c_min"] = (
                    outdoor
                    if row["outdoor_temperature_c_min"] is None
                    else min(row["outdoor_temperature_c_min"], outdoor)
                )
                row["outdoor_temperature_c_max"] = (
                    outdoor
                    if row["outdoor_temperature_c_max"] is None
                    else max(row["outdoor_temperature_c_max"], outdoor)
                )

    def _load_daily_summary(
        self, day: str, timestamp_utc: Optional[str]
    ) -> dict:
        """Load and normalize today's aggregate across controller sessions."""
        default = {
            "schema_version": SCHEMA_VERSION,
            "date_utc": day,
            "miner_key": self.miner_key,
            "mode": self.mode,
            "session_ids": [self.session_id],
            "updated_at_utc": timestamp_utc,
            "event_counts": {},
            "setting_changes": 0,
            "incidents": 0,
            "incidents_coalesced": 0,
            "points": {},
        }
        path = (
            self._directories["summaries"]
            / f"daily-{self.miner_key}-{day}.json"
        )
        try:
            with path.open("r", encoding="utf-8") as handle:
                stored = json.load(handle)
            if (
                not isinstance(stored, dict)
                or stored.get("date_utc") != day
                or stored.get("miner_key") != self.miner_key
            ):
                return default
        except (OSError, ValueError, TypeError):
            return default
        result = {**default, **stored}
        result["event_counts"] = dict(stored.get("event_counts") or {})
        result["points"] = dict(stored.get("points") or {})
        for row in result["points"].values():
            windows = max(0, int(row.get("windows") or 0))
            error_samples = max(0, int(row.get("error_samples") or 0))
            power_samples = max(0, int(row.get("power_samples") or 0))
            current_samples = max(0, int(row.get("output_current_samples") or 0))
            row.setdefault("output_current_samples", current_samples)
            row.setdefault(
                "output_current_a_sum",
                (self._numeric(row.get("output_current_a_mean")) or 0.0)
                * current_samples,
            )
            row.setdefault("output_current_p95_a_max", None)
            row.setdefault("output_current_max_a", None)
            row.setdefault("output_current_slope_a_per_min_max", None)
            # Old journals had only qualification windows and no duration.
            row.setdefault("qualification_windows", windows)
            row.setdefault("diagnostic_windows", 0)
            row.setdefault("observed_duration_seconds", 0.0)
            row.setdefault(
                "hashrate_ghs_sum",
                (self._numeric(row.get("hashrate_ghs_mean")) or 0.0)
                * windows,
            )
            row.setdefault(
                "error_pct_sum",
                (self._numeric(row.get("error_pct_mean")) or 0.0)
                * error_samples,
            )
            row.setdefault(
                "power_w_sum",
                (self._numeric(row.get("power_w_mean")) or 0.0)
                * power_samples,
            )
        return result

    def _daily_summary_payload(self, day: str) -> Optional[dict]:
        with self._daily_summary_lock:
            raw = self._daily_summaries.get(day)
            if raw is None:
                return None
            result = json.loads(json.dumps(raw))
        for row in result.get("points", {}).values():
            windows = max(1, int(row.get("windows") or 0))
            error_samples = max(0, int(row.get("error_samples") or 0))
            power_samples = max(0, int(row.get("power_samples") or 0))
            current_samples = max(0, int(row.get("output_current_samples") or 0))
            row["hashrate_ghs_mean"] = round(
                float(row.pop("hashrate_ghs_sum", 0.0)) / windows, 6
            )
            error_sum = float(row.pop("error_pct_sum", 0.0))
            power_sum = float(row.pop("power_w_sum", 0.0))
            current_sum = float(row.pop("output_current_a_sum", 0.0))
            row["output_current_a_mean"] = (
                round(current_sum / current_samples, 6) if current_samples else None
            )
            row["error_pct_mean"] = (
                round(error_sum / error_samples, 6)
                if error_samples
                else None
            )
            row["power_w_mean"] = (
                round(power_sum / power_samples, 6)
                if power_samples
                else None
            )
        return result

    def _maybe_queue_daily_summary(self, *, force: bool = False) -> None:
        if not self._daily_summary_enabled or self._closed:
            return
        now = time.monotonic()
        if (
            not force
            and now - self._last_daily_summary_enqueue
            < self._daily_summary_interval_seconds
        ):
            return
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        payload = self._daily_summary_payload(day)
        if payload is not None and self._enqueue(
            ("daily_summary", payload)
        ):
            self._last_daily_summary_enqueue = now

    def health(self) -> dict:
        with self._health_lock:
            counts = dict(self._counts)
            last_error = self._last_error
            last_success = self._last_success_utc
        try:
            usage = shutil.disk_usage(self._directories["root"])
            disk = {
                "disk_free_bytes": usage.free,
                "disk_total_bytes": usage.total,
                "disk_used_pct": round((usage.used / usage.total) * 100.0, 3)
                if usage.total
                else None,
            }
        except OSError:
            disk = {
                "disk_free_bytes": None,
                "disk_total_bytes": None,
                "disk_used_pct": None,
            }
        return {
            "enabled": self._enabled,
            "session_id": self.session_id,
            "miner_key": self.miner_key,
            "mode": self.mode,
            "queue_depth": self._queue.qsize(),
            **counts,
            "last_error": last_error,
            "last_success_utc": last_success,
            "manifest": f"structured/sessions/{self._manifest_path.name}",
            **disk,
        }

    def close(self, reason: str, final_payload: Optional[dict] = None, timeout: float = 5.0) -> None:
        if self._closed:
            return
        self.emit(
            "session_stopped",
            {"reason": reason, **(final_payload or {})},
            critical=True,
        )
        self._maybe_queue_daily_summary(force=True)
        self._closed = True
        try:
            # A short bounded wait gives the writer a chance to free one slot;
            # graceful shutdown remains finite and outside the miner control path.
            self._queue.put(self._stop_sentinel, timeout=min(0.1, max(0.0, timeout)))
        except queue.Full:
            with self._health_lock:
                self._counts["dropped"] += 1
        self._worker.join(timeout=max(0.0, float(timeout)))
        self._manifest["ended_at_utc"] = utc_now()
        self._manifest["stop_reason"] = self._sanitize(str(reason))
        self._manifest["final"] = self._sanitize(final_payload or {})
        self._manifest["logger_health"] = self.health()
        try:
            self._write_manifest()
        except Exception as error:  # advisory boundary
            self._note_failure(error)

    def _enqueue(self, item: tuple, *, critical: bool = False) -> bool:
        if self._closed:
            return False
        try:
            if critical:
                self._queue.put(item, timeout=0.1)
            else:
                self._queue.put_nowait(item)
            with self._health_lock:
                self._counts["enqueued"] += 1
            return True
        except queue.Full:
            with self._health_lock:
                self._counts["dropped"] += 1
            return False
        except Exception as error:  # queue implementations may be injected in tests
            self._note_failure(error)
            return False

    def _sanitize(self, value: Any) -> Any:
        return _json_safe(_replace_private_values(value, self._private_values))

    def _writer_loop(self) -> None:
        while True:
            try:
                item = self._queue.get()
            except Exception as error:
                self._note_failure(error)
                return
            try:
                if item is self._stop_sentinel:
                    return
                stream, record = item
                if stream == "incident":
                    path = self._directories["incidents"] / f"incident-{record['incident_id']}.json"
                    self._atomic_json(path, record)
                elif stream == "daily_summary":
                    path = (
                        self._directories["summaries"]
                        / f"daily-{self.miner_key}-{record['date_utc']}.json"
                    )
                    self._atomic_json(path, record)
                elif stream == "csv":
                    self._write_csv(record)
                else:
                    path = self._stream_path(stream)
                    with path.open("a", encoding="utf-8", newline="\n") as output:
                        output.write(json.dumps(record, sort_keys=True, separators=(",", ":")))
                        output.write("\n")
                        output.flush()
                with self._health_lock:
                    self._counts["written"] += 1
                    self._last_success_utc = utc_now()
            except Exception as error:  # advisory boundary
                self._note_failure(error)
            finally:
                try:
                    self._queue.task_done()
                except ValueError:
                    pass

    @staticmethod
    def _write_csv(record: dict) -> None:
        path = Path(record["path"])
        fieldnames = list(record["fieldnames"])
        row = {key: record["row"].get(key, "") for key in fieldnames}
        path.parent.mkdir(parents=True, exist_ok=True)
        file_exists = path.exists()
        if file_exists:
            with path.open("r", encoding="utf-8", newline="") as source:
                header = next(csv.reader(source), None)
            if list(header or []) != fieldnames:
                temp_name = None
                try:
                    with tempfile.NamedTemporaryFile(
                        "w",
                        encoding="utf-8",
                        newline="",
                        dir=str(path.parent),
                        prefix=f".{path.stem}-",
                        suffix=".csv.tmp",
                        delete=False,
                    ) as output:
                        temp_name = output.name
                        writer = csv.DictWriter(output, fieldnames=fieldnames)
                        writer.writeheader()
                        with path.open("r", encoding="utf-8", newline="") as source:
                            for old_row in csv.DictReader(source):
                                writer.writerow(
                                    {key: old_row.get(key, "") for key in fieldnames}
                                )
                        output.flush()
                        os.fsync(output.fileno())
                    os.replace(temp_name, path)
                    temp_name = None
                finally:
                    if temp_name:
                        try:
                            os.remove(temp_name)
                        except OSError:
                            pass
        with path.open("a", encoding="utf-8", newline="") as output:
            writer = csv.DictWriter(output, fieldnames=fieldnames)
            if not file_exists:
                writer.writeheader()
            writer.writerow(row)
            output.flush()

    def _stream_path(self, stream: str) -> Path:
        part = self._parts[stream]
        base = self._directories[stream] / f"{self._stream_stems[stream]}-part{part:03d}.jsonl"
        try:
            if base.exists() and base.stat().st_size >= self._rotate_bytes:
                part += 1
                self._parts[stream] = part
                base = self._directories[stream] / f"{self._stream_stems[stream]}-part{part:03d}.jsonl"
        except OSError as error:
            self._note_failure(error)
        return base

    def _write_manifest(self) -> None:
        self._manifest["logger_health"] = self.health()
        self._atomic_json(self._manifest_path, self._manifest)

    @staticmethod
    def _atomic_json(path: Path, value: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_name = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=str(path.parent),
                prefix=f".{path.stem}-",
                suffix=".tmp",
                delete=False,
            ) as output:
                temp_name = output.name
                json.dump(value, output, indent=2, sort_keys=True)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(temp_name, path)
            temp_name = None
        finally:
            if temp_name:
                try:
                    os.remove(temp_name)
                except OSError:
                    pass

    def _prune_old_files(self) -> None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=self._retention_days)
        for category in (
            "sessions",
            "events",
            "samples",
            "incidents",
            "summaries",
        ):
            directory = self._directories[category]
            for path in directory.iterdir():
                if not path.is_file() or path == self._manifest_path:
                    continue
                try:
                    modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
                    if modified < cutoff:
                        path.unlink()
                except OSError as error:
                    self._note_failure(error)

    def _note_failure(self, error: Exception) -> None:
        error_number = getattr(error, "errno", None)
        detail = type(error).__name__
        if error_number is not None:
            detail += f" (errno {error_number})"
        with self._health_lock:
            self._counts["failures"] += 1
            self._last_error = detail
