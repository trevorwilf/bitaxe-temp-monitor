"""Durable, environment-aware accreditation for Bitaxe operating profiles.

The frontier optimizer answers "which point looks best right now?"  This module
answers the deliberately slower question "which exact point has accumulated
enough independent evidence to be trusted during recovery?"

The registry is advisory.  It never performs network I/O and it never bypasses
the live recovery, timing-margin, thermal, power, or firmware-capability gates.
Callers remain responsible for authorizing and applying every proposed point.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from capabilities import OutputCurrentPolicy, resolve_output_current_policy
from profile_tiers import RANK, tier_status


REGISTRY_VERSION = 1
QUALIFICATION_EVIDENCE_VERSION = 2
LEVELS = (
    "unobserved",
    "candidate",
    "optimizer_qualified",
    "soak_qualified",
    "restart_qualified",
    "recovery_certified",
    "environment_hardened",
)
LEVEL_RANK = {level: index for index, level in enumerate(LEVELS)}


def _number(value: Any) -> Optional[float]:
    try:
        if value in (None, "") or isinstance(value, bool):
            return None
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _integer(value: Any) -> Optional[int]:
    number = _number(value)
    return int(round(number)) if number is not None else None


def _round(value: Any, digits: int = 6):
    number = _number(value)
    return round(number, digits) if number is not None else None


def _utc_iso(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat(
        timespec="milliseconds"
    )


def _percentile(values, fraction: float):
    usable = sorted(
        number for number in (_number(value) for value in values) if number is not None
    )
    if not usable:
        return None
    if len(usable) == 1:
        return usable[0]
    position = (len(usable) - 1) * min(1.0, max(0.0, float(fraction)))
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return usable[lower]
    weight = position - lower
    return usable[lower] + (usable[upper] - usable[lower]) * weight


def _json_safe(value):
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    if value is None or isinstance(value, (str, int, bool)):
        return value
    return str(value)


class _FileWriter:
    """Atomic, ordered writes of one registry file, shared by every registry that uses it.

    The file is large and a busy disk can hold a synced write for 20 seconds. That is
    longer than the poll loop may pause, and a pause throws away a running comparison.
    Routine evidence is therefore written behind the loop. The newest snapshot wins.
    """
    _all: dict = {}
    _all_lock = threading.Lock()

    @classmethod
    def for_path(cls, path):
        key = os.path.abspath(path)
        with cls._all_lock:
            return cls._all.setdefault(key, cls(key))

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()  # Held for the whole write.
        self.state = threading.Lock()
        self.issued = self.written = 0
        self.waiting = None
        self.pool = None
        self.error = None

    def write(self, text, *, wait):
        """Return an error text or None. Without wait it reports the last finished write."""
        with self.state:
            self.issued += 1
            job = (self.issued, text)
            if not wait:
                try:
                    # Threads of this pool are joined at exit, so a normal stop finishes the write.
                    self.pool = self.pool or ThreadPoolExecutor(1, thread_name_prefix="profiles")
                    self.pool.submit(self.flush)
                    self.waiting = job
                    return self.error
                except RuntimeError:
                    pass  # The process is already stopping. Write it here.
        with self.lock:
            self._write(*job)
            return self.error

    def flush(self):
        """Finish a waiting write. Nobody can hold the lock with a job taken but not yet written."""
        with self.lock:
            with self.state:
                job, self.waiting = self.waiting, None
            if job:
                self._write(*job)
            return self.error

    def _write(self, number, text):
        if number <= self.written:
            return  # A newer snapshot is already on disk.
        temporary = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=os.path.dirname(self.path),
                                             prefix=".hardened-profiles-", suffix=".tmp", delete=False) as handle:
                temporary = handle.name
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            temporary = None
            self.written, self.error = number, None
        except OSError as error:
            self.error = f"{type(error).__name__}: {error}"
        finally:
            if temporary:
                try:
                    os.remove(temporary)
                except FileNotFoundError:
                    pass


def _point_dict(point) -> dict:
    if isinstance(point, dict):
        frequency = _integer(point.get("frequency_mhz"))
        voltage = _integer(point.get("voltage_mv"))
    else:
        frequency = _integer(getattr(point, "frequency_mhz", None))
        voltage = _integer(getattr(point, "voltage_mv", None))
    if frequency is None or frequency <= 0 or voltage is None or voltage <= 0:
        raise ValueError("A positive frequency_mhz and voltage_mv are required.")
    return {"frequency_mhz": frequency, "voltage_mv": voltage}


def _point_key(point) -> str:
    normalized = _point_dict(point)
    return (
        f"f{normalized['frequency_mhz']:04d}-"
        f"v{normalized['voltage_mv']:04d}"
    )


def _same_point(left, right) -> bool:
    try:
        return _point_dict(left) == _point_dict(right)
    except (TypeError, ValueError):
        return False


def _bounded_history(items, limit: int) -> list:
    return list(items[-max(1, int(limit)) :])


@dataclass(frozen=True)
class HardeningPolicy:
    enabled: bool = True
    min_eligible_windows: int = 120
    min_recent_eligible_windows: int = 3
    soak_seconds: float = 86400.0
    required_distinct_days: int = 2
    required_restart_tests: int = 2
    post_restart_soak_seconds: float = 900.0
    restart_reconnect_timeout_seconds: float = 600.0
    auto_restart_tests_enabled: bool = False
    restart_test_interval_seconds: float = 21600.0
    max_network_gap_seconds: float = 900.0
    failure_probation_seconds: float = 86400.0
    recovery_soak_seconds: float = 1800.0
    weather_guardband_c: float = 2.0
    min_weather_span_c: float = 10.0
    require_weather_match: bool = True
    max_profile_age_seconds: float = 90.0 * 86400.0
    restore_enabled: bool = True
    restore_step_mhz: int = 25
    restore_voltage_step_mv: int = 10
    restore_min_level: str = "restart_qualified"
    min_expected_yield_ratio: float = 0.85
    min_domain_ratio: float = 0.50
    actual_frequency_tolerance_mhz: float = 5.0
    actual_voltage_tolerance_mv: float = 50.0
    sample_limit: int = 512
    history_limit: int = 64
    gap_factor: float = 2.5

    @classmethod
    def from_config(cls, config: dict) -> "HardeningPolicy":
        def boolean(key: str, default: bool) -> bool:
            return bool(config.get(key, default))

        def integer(key: str, default: int, minimum: int = 0) -> int:
            value = _integer(config.get(key))
            return max(minimum, default if value is None else value)

        def number(key: str, default: float, minimum: float = 0.0) -> float:
            value = _number(config.get(key))
            return max(minimum, default if value is None else value)

        restore_min_level = str(
            config.get("hardened_profile_restore_min_level", "restart_qualified")
            or "restart_qualified"
        ).strip().lower()
        if restore_min_level not in {
            "restart_qualified",
            "recovery_certified",
            "environment_hardened",
        }:
            restore_min_level = "restart_qualified"

        return cls(
            enabled=boolean("hardened_profiles_enabled", True),
            min_eligible_windows=integer(
                "hardened_profile_min_eligible_windows", 120, 1
            ),
            min_recent_eligible_windows=integer(
                "hardened_profile_min_recent_eligible_windows", 3, 1
            ),
            soak_seconds=number("hardened_profile_soak_hours", 24.0, 0.0)
            * 3600.0,
            required_distinct_days=integer(
                "hardened_profile_required_distinct_days", 2, 1
            ),
            required_restart_tests=integer(
                "hardened_profile_required_restart_tests", 2, 0
            ),
            post_restart_soak_seconds=number(
                "hardened_profile_post_restart_soak_seconds", 900.0, 0.0
            ),
            restart_reconnect_timeout_seconds=number(
                "hardened_profile_restart_reconnect_timeout_seconds",
                600.0,
                30.0,
            ),
            auto_restart_tests_enabled=boolean(
                "hardened_profile_auto_restart_tests_enabled", False
            ),
            restart_test_interval_seconds=number(
                "hardened_profile_restart_test_interval_seconds", 21600.0, 0.0
            ),
            max_network_gap_seconds=number(
                "hardened_profile_max_network_gap_seconds", 900.0, 0.0
            ),
            failure_probation_seconds=number(
                "hardened_profile_failure_probation_seconds", 86400.0, 0.0
            ),
            recovery_soak_seconds=number(
                "hardened_profile_recovery_soak_seconds", 1800.0, 0.0
            ),
            weather_guardband_c=number(
                "hardened_profile_weather_guardband_c", 2.0, 0.0
            ),
            min_weather_span_c=number(
                "hardened_profile_min_weather_span_c", 10.0, 0.0
            ),
            require_weather_match=boolean(
                "hardened_profile_require_weather_match", True
            ),
            max_profile_age_seconds=number(
                "hardened_profile_max_age_days", 90.0, 0.0
            )
            * 86400.0,
            restore_enabled=boolean("hardened_profile_restore_enabled", True),
            restore_step_mhz=integer(
                "hardened_profile_restore_step_mhz", 25, 1
            ),
            restore_voltage_step_mv=integer(
                "hardened_profile_restore_voltage_step_mv", 10, 1
            ),
            restore_min_level=restore_min_level,
            min_expected_yield_ratio=min(
                1.0,
                number("hardened_profile_min_expected_yield_ratio", 0.85, 0.0),
            ),
            min_domain_ratio=min(
                1.0,
                number("hardened_profile_min_domain_ratio", 0.50, 0.0),
            ),
        )


class HardenedProfileRegistry:
    """Atomic, per-device evidence store for exact operating points."""

    def __init__(
        self,
        path: Optional[str],
        device_id: str,
        device_context: dict,
        cooling_profile: str,
        policy: HardeningPolicy,
        output_current_policy: Optional[OutputCurrentPolicy] = None,
    ):
        self.path = path
        self.device_id = str(device_id)
        self.device_context = _json_safe(dict(device_context or {}))
        self.cooling_profile = str(cooling_profile or "default").strip() or "default"
        self.policy = policy
        self.output_current_policy = (
            output_current_policy or resolve_output_current_policy(self.device_context)
        )
        self.last_error: Optional[str] = None
        self._lock = threading.RLock()
        self.data = {
            "version": REGISTRY_VERSION,
            "device_id": self.device_id,
            "contexts": {},
            "updated_at_epoch": None,
            "updated_at_utc": None,
        }
        self._load()
        self.context_id = self._context_id(
            self.device_context, self.cooling_profile, self.output_current_policy
        )
        with self._lock:
            self._ensure_context()

    @staticmethod
    def _context_id(
        device_context: dict, cooling_profile: str, output_current_policy=None
    ) -> str:
        payload = {
            # Preserve earlier contexts as history, but never reuse their soak
            # or restart accreditation without the newly required evidence.
            "qualification_evidence_version": QUALIFICATION_EVIDENCE_VERSION,
            "capability_fingerprint": device_context.get("fingerprint"),
            "capability_id": device_context.get("capability_id"),
            "firmware_version": device_context.get("firmware_version"),
            "asic_model": device_context.get("asic_model"),
            "board_version": device_context.get("board_version"),
            "asic_count": device_context.get("asic_count"),
            "cooling_profile": cooling_profile,
            "output_current_policy": (
                {
                    "warning_a": output_current_policy.warning_a,
                    "hard_limit_a": output_current_policy.hard_limit_a,
                }
                if output_current_policy is not None else None
            ),
        }
        if device_context.get("supply_revision", 1) != 1:
            payload["supply_revision"] = device_context["supply_revision"]
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()[:20]

    def verification_active(self, point) -> bool:
        with self._lock:
            restore = self._context().get("restore_request") or {}
            profile = self._profile(point, create=False) or {}
            return bool(restore.get("status") not in {None, "completed", "cancelled"}
                        or any((profile.get(name) or {}).get("pending")
                               for name in ("restart_tests", "recovery_tests")))

    def rebind_current(self, policy: OutputCurrentPolicy) -> None:
        """Keep the former profile archive separate from a new current policy."""
        with self._lock:
            self.output_current_policy = policy
            self.context_id = self._context_id(self.device_context, self.cooling_profile, policy)
            self._ensure_context()

    def rebind_supply(self, revision):
        with self._lock:
            self.device_context["supply_revision"] = revision
            self.rebind_current(self.output_current_policy)

    def update_policy(self, policy: HardeningPolicy) -> None:
        with self._lock:
            self.policy = policy
            self._refresh_all_levels(time.time())

    def _load(self) -> None:
        if not self.path:
            return
        _FileWriter.for_path(self.path).flush()
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                loaded = json.load(handle)
            if (
                isinstance(loaded, dict)
                and loaded.get("version") == REGISTRY_VERSION
                and loaded.get("device_id") == self.device_id
                and isinstance(loaded.get("contexts"), dict)
            ):
                self.data = loaded
            else:
                self.last_error = (
                    "ignored incompatible hardened-profile registry identity/schema"
                )
        except (OSError, TypeError, ValueError) as error:
            self.last_error = f"{type(error).__name__}: {error}"

    def _ensure_context(self) -> dict:
        contexts = self.data.setdefault("contexts", {})
        context = contexts.setdefault(
            self.context_id,
            {
                "context_id": self.context_id,
                "device_context": dict(self.device_context),
                "cooling_profile": self.cooling_profile,
                "qualification_evidence_version": QUALIFICATION_EVIDENCE_VERSION,
                "profiles": {},
                "restore_request": None,
                "created_at_epoch": time.time(),
            },
        )
        context.setdefault("profiles", {})
        context.setdefault("restore_request", None)
        return context

    def _context(self) -> dict:
        return self._ensure_context()

    def _new_profile(self, point: dict, now: float) -> dict:
        return {
            "point": dict(point),
            "created_at_epoch": now,
            "updated_at_epoch": now,
            "level": "unobserved",
            "level_reasons": [],
            "optimizer_qualifications": {},
            "evidence": {
                "eligible_windows": 0,
                "eligible_seconds": 0.0,
                "ineligible_windows": 0,
                "consecutive_eligible_windows": 0,
                "since_failure_windows": 0,
                "since_failure_seconds": 0.0,
                "current_streak_seconds": 0.0,
                "longest_streak_seconds": 0.0,
                "since_failure_longest_streak_seconds": 0.0,
                "last_eligible_at_epoch": None,
                "last_ineligible_at_epoch": None,
                "last_ineligible_reasons": [],
                "last_window_id": None,
                "last_session_id": None,
                "distinct_days": [],
                "since_failure_days": [],
                "sessions": {},
                "weather": {
                    "valid_windows": 0,
                    "temperature_c_min": None,
                    "temperature_c_max": None,
                    "humidity_pct_min": None,
                    "humidity_pct_max": None,
                    "dew_point_c_min": None,
                    "dew_point_c_max": None,
                    "asic_outdoor_delta_c_max": None,
                    "vr_outdoor_delta_c_max": None,
                    "buckets": [],
                },
                "recent_samples": [],
            },
            "failures": {
                "count": 0,
                "last_at_epoch": None,
                "recent": [],
            },
            "restart_tests": {
                "pending": None,
                "history": [],
            },
            "recovery_tests": {
                "pending": None,
                "history": [],
            },
        }

    def _profile(self, point, create: bool = True, now: Optional[float] = None):
        normalized = _point_dict(point)
        profiles = self._context()["profiles"]
        key = _point_key(normalized)
        profile = profiles.get(key)
        if profile is None and create:
            profile = self._new_profile(normalized, time.time() if now is None else now)
            profiles[key] = profile
        return profile

    def _must_wait_for_save(self, profile: dict) -> bool:
        """Tests, restores and retries must be on disk before the worker goes on."""
        request = (self._context().get("restore_request") or {}).get("status")
        return bool(
            profile["restart_tests"].get("pending")
            or profile["recovery_tests"].get("pending")
            or request not in (None, "completed", "cancelled")
            or self.last_error
        )

    def _save(self, now: Optional[float] = None, *, wait: bool = True) -> bool:
        """Persist everything. Without wait, a routine update is written behind the poll loop."""
        if not self.path:
            return True
        now = time.time() if now is None else float(now)
        self.data["updated_at_epoch"] = now
        self.data["updated_at_utc"] = _utc_iso(now)
        try:
            text = json.dumps(_json_safe(self.data), sort_keys=True, allow_nan=False, separators=(",", ":")) + "\n"
        except (TypeError, ValueError) as error:
            self.last_error = f"{type(error).__name__}: {error}"
            return False
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        except OSError as error:
            self.last_error = f"{type(error).__name__}: {error}"
            return False
        self.last_error = _FileWriter.for_path(self.path).write(text, wait=wait)
        return self.last_error is None

    @staticmethod
    def _update_range(container: dict, low_key: str, high_key: str, value) -> None:
        number = _number(value)
        if number is None:
            return
        current_low = _number(container.get(low_key))
        current_high = _number(container.get(high_key))
        container[low_key] = number if current_low is None else min(current_low, number)
        container[high_key] = (
            number if current_high is None else max(current_high, number)
        )

    @staticmethod
    def _update_max(container: dict, key: str, value) -> None:
        number = _number(value)
        if number is None:
            return
        current = _number(container.get(key))
        container[key] = number if current is None else max(current, number)

    def evaluate_observation(
        self,
        point,
        observation,
        *,
        max_asic_temp_c: float,
        max_vr_temp_c: Optional[float],
        max_power_w: float,
        max_error_pct: float,
        min_input_voltage_mv: float,
    ) -> dict:
        """Require full qualification evidence and healthy electrical headroom."""
        normalized = _point_dict(point)
        reasons = []

        def require(condition: bool, reason: str) -> None:
            if not condition:
                reasons.append(reason)

        median_hash = _number(getattr(observation, "median_hashrate_ghs", None))
        p10_hash = _number(getattr(observation, "p10_hashrate_ghs", None))
        actual_frequency = _number(
            getattr(observation, "actual_frequency_mhz", None)
        )
        actual_voltage = _number(getattr(observation, "actual_voltage_mv", None))
        asic_temp = _number(getattr(observation, "asic_temp_c", None))
        vr_temp = _number(getattr(observation, "vr_temp_c", None))
        power = _number(getattr(observation, "power_w", None))
        error = _number(getattr(observation, "error_pct", None))
        input_voltage = _number(
            getattr(observation, "min_input_voltage_mv", None)
        )
        expected_yield = _number(
            getattr(observation, "expected_yield_ratio", None)
        )
        domain_ratio = _number(
            getattr(observation, "domain_min_median_ratio", None)
        )
        collapsed_domains = tuple(
            getattr(observation, "collapsed_domain_indexes", ()) or ()
        )

        require(
            getattr(observation, "window_kind", "qualification") == "qualification",
            "diagnostic_window",
        )
        measured_duration = getattr(observation, "window_duration_seconds", None)
        if measured_duration is not None:
            require(
                (_number(measured_duration) or 0.0) > 0.0,
                "window_duration_invalid",
            )
        if self.output_current_policy is not None:
            current_values = [
                _number(getattr(observation, name, None))
                for name in (
                    "output_current_a", "output_current_p95_a", "output_current_max_a"
                )
            ]
            current_complete = all(
                value is not None and value > 0 for value in current_values
            ) and _number(
                getattr(observation, "output_current_slope_a_per_min", None)
            ) is not None
            require(current_complete, "output_current_telemetry_invalid")
            if current_complete:
                mean_current, p95_current, peak_current = current_values
                require(
                    mean_current <= peak_current and p95_current <= peak_current,
                    "output_current_telemetry_inconsistent",
                )
                assessments = [
                    self.output_current_policy.assess_amps(value)
                    for value in current_values
                ]
                require(
                    not any(item.hard_fault for item in assessments),
                    "output_current_hard_limit",
                )
                require(
                    not any(item.pressure for item in assessments),
                    "output_current_headroom",
                )

        require(bool(getattr(observation, "valid", False)), "telemetry_invalid")
        require(
            getattr(observation, "mining_paused", None) is not True,
            "mining_paused",
        )
        require(
            getattr(observation, "fault_active", None) is not True,
            "firmware_fault",
        )
        require(median_hash is not None and median_hash > 0, "hashrate_not_positive")
        require(p10_hash is not None and p10_hash > 0, "p10_hashrate_not_positive")
        require(
            actual_frequency is not None
            and abs(actual_frequency - normalized["frequency_mhz"])
            <= self.policy.actual_frequency_tolerance_mhz,
            "actual_frequency_mismatch",
        )
        require(
            actual_voltage is not None
            and abs(actual_voltage - normalized["voltage_mv"])
            <= self.policy.actual_voltage_tolerance_mv,
            "actual_voltage_mismatch",
        )
        require(
            asic_temp is not None and asic_temp < float(max_asic_temp_c),
            "asic_temperature_limit",
        )
        if max_vr_temp_c is not None and math.isfinite(float(max_vr_temp_c)):
            require(
                vr_temp is not None and vr_temp < float(max_vr_temp_c),
                "vr_temperature_limit",
            )
        require(
            power is not None and power < float(max_power_w),
            "power_limit",
        )
        require(
            error is None or error <= float(max_error_pct),
            "error_limit",
        )
        require(
            input_voltage is not None
            and input_voltage >= float(min_input_voltage_mv),
            "input_voltage_limit",
        )
        require(not collapsed_domains, "collapsed_domain")
        require(
            domain_ratio is None or domain_ratio >= self.policy.min_domain_ratio,
            "domain_balance",
        )
        require(
            expected_yield is None
            or expected_yield >= self.policy.min_expected_yield_ratio,
            "expected_yield",
        )
        return {"eligible": not reasons, "reasons": reasons}

    @staticmethod
    def _sample_from_observation(observation, now: float) -> dict:
        return {
            "timestamp_epoch": now,
            "hashrate_median_ghs": _round(
                getattr(observation, "median_hashrate_ghs", None)
            ),
            "hashrate_p10_ghs": _round(
                getattr(observation, "p10_hashrate_ghs", None)
            ),
            "hashrate_mad_ghs": _round(
                getattr(observation, "hashrate_mad_ghs", None)
            ),
            "error_pct": _round(getattr(observation, "error_pct", None)),
            "power_w": _round(getattr(observation, "power_w", None)),
            "output_current_a": _round(
                getattr(observation, "output_current_a", None)
            ),
            "output_current_p95_a": _round(
                getattr(observation, "output_current_p95_a", None)
            ),
            "output_current_max_a": _round(
                getattr(observation, "output_current_max_a", None)
            ),
            "output_current_slope_a_per_min": _round(
                getattr(observation, "output_current_slope_a_per_min", None)
            ),
            "window_duration_seconds": _round(
                getattr(observation, "window_duration_seconds", None)
            ),
            "window_kind": getattr(observation, "window_kind", "qualification"),
            "joules_per_th": _round(
                getattr(observation, "joules_per_th", None)
            ),
            "asic_temp_c": _round(getattr(observation, "asic_temp_c", None)),
            "vr_temp_c": _round(getattr(observation, "vr_temp_c", None)),
            "fan_speed_pct": _round(
                getattr(observation, "fan_speed_pct", None)
            ),
            "fan_rpm": _round(getattr(observation, "fan_rpm", None)),
            "input_voltage_mv": _round(
                getattr(observation, "min_input_voltage_mv", None)
            ),
            "expected_yield_ratio": _round(
                getattr(observation, "expected_yield_ratio", None)
            ),
            "domain_min_median_ratio": _round(
                getattr(observation, "domain_min_median_ratio", None)
            ),
            "outdoor_temperature_c": _round(
                getattr(observation, "outdoor_temperature_c", None)
            ),
            "outdoor_humidity_pct": _round(
                getattr(observation, "outdoor_humidity_pct", None)
            ),
            "outdoor_dew_point_c": _round(
                getattr(observation, "outdoor_dew_point_c", None)
            ),
            "asic_outdoor_delta_c": _round(
                getattr(observation, "asic_outdoor_delta_c", None)
            ),
            "vr_outdoor_delta_c": _round(
                getattr(observation, "vr_outdoor_delta_c", None)
            ),
            "weather_valid_ratio": _round(
                getattr(observation, "weather_valid_ratio", None)
            ),
        }

    def observe(
        self,
        point,
        observation,
        *,
        window_seconds: float,
        session_id: str = "",
        window_id: str = "",
        environment_bucket: str = "",
        max_asic_temp_c: float,
        max_vr_temp_c: Optional[float],
        max_power_w: float,
        max_error_pct: float,
        min_input_voltage_mv: float,
        now: Optional[float] = None,
    ) -> dict:
        """Accumulate one independently settled observation window."""
        now = time.time() if now is None else float(now)
        normalized = _point_dict(point)
        eligibility = self.evaluate_observation(
            normalized,
            observation,
            max_asic_temp_c=max_asic_temp_c,
            max_vr_temp_c=max_vr_temp_c,
            max_power_w=max_power_w,
            max_error_pct=max_error_pct,
            min_input_voltage_mv=min_input_voltage_mv,
        )
        duration = _number(window_seconds)
        if duration is None or duration <= 0:
            eligibility["eligible"] = False
            eligibility["reasons"].append("window_duration_invalid")
            duration = 0.0
        measured_duration = _number(
            getattr(observation, "window_duration_seconds", None)
        )
        if measured_duration is not None:
            # A short diagnostic must never receive the configured full-window
            # soak credit, even if a caller mislabels its window kind.
            duration = min(duration, max(0.0, measured_duration))
        if not self.policy.enabled:
            return {**eligibility, "recorded": False, "reason": "disabled"}

        with self._lock:
            profile = self._profile(normalized, now=now)
            critical = self._must_wait_for_save(profile)
            evidence = profile["evidence"]
            if window_id and evidence.get("last_window_id") == window_id:
                return {
                    **eligibility,
                    "recorded": False,
                    "reason": "duplicate_window",
                    "profile": self._profile_summary(profile, now),
                }

            last_eligible = _number(evidence.get("last_eligible_at_epoch"))
            last_session = evidence.get("last_session_id")
            continuous = bool(
                eligibility["eligible"]
                and last_eligible is not None
                and (not session_id or session_id == last_session)
                and now - last_eligible
                <= max(duration, 1.0) * max(1.0, self.policy.gap_factor)
            )

            if eligibility["eligible"]:
                evidence["eligible_windows"] = (
                    int(evidence.get("eligible_windows", 0)) + 1
                )
                evidence["consecutive_eligible_windows"] = (
                    int(evidence.get("consecutive_eligible_windows", 0)) + 1
                    if continuous
                    else 1
                )
                evidence["eligible_seconds"] = (
                    float(evidence.get("eligible_seconds", 0.0)) + duration
                )
                evidence["since_failure_windows"] = (
                    int(evidence.get("since_failure_windows", 0)) + 1
                )
                evidence["since_failure_seconds"] = (
                    float(evidence.get("since_failure_seconds", 0.0)) + duration
                )
                streak = (
                    float(evidence.get("current_streak_seconds", 0.0)) + duration
                    if continuous
                    else duration
                )
                evidence["current_streak_seconds"] = streak
                evidence["longest_streak_seconds"] = max(
                    float(evidence.get("longest_streak_seconds", 0.0)),
                    streak,
                )
                evidence["since_failure_longest_streak_seconds"] = max(
                    float(
                        evidence.get(
                            "since_failure_longest_streak_seconds", 0.0
                        )
                    ),
                    streak,
                )
                evidence["last_eligible_at_epoch"] = now
                evidence["last_session_id"] = session_id
                day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
                evidence["distinct_days"] = _bounded_history(
                    sorted(set(evidence.get("distinct_days", [])) | {day}),
                    366,
                )
                evidence["since_failure_days"] = _bounded_history(
                    sorted(set(evidence.get("since_failure_days", [])) | {day}),
                    366,
                )

                sessions = evidence.setdefault("sessions", {})
                session_key = session_id or "unidentified-session"
                session = sessions.setdefault(
                    session_key,
                    {
                        "first_at_epoch": now,
                        "last_at_epoch": now,
                        "eligible_windows": 0,
                        "eligible_seconds": 0.0,
                    },
                )
                session["last_at_epoch"] = now
                session["eligible_windows"] = int(
                    session.get("eligible_windows", 0)
                ) + 1
                session["eligible_seconds"] = float(
                    session.get("eligible_seconds", 0.0)
                ) + duration
                if len(sessions) > self.policy.history_limit:
                    oldest = sorted(
                        sessions,
                        key=lambda key: _number(
                            sessions[key].get("last_at_epoch")
                        )
                        or 0,
                    )
                    for key in oldest[
                        : len(sessions) - self.policy.history_limit
                    ]:
                        sessions.pop(key, None)

                sample = self._sample_from_observation(observation, now)
                sample["credited_duration_seconds"] = _round(duration)
                samples = evidence.setdefault("recent_samples", [])
                samples.append(sample)
                evidence["recent_samples"] = _bounded_history(
                    samples, self.policy.sample_limit
                )
                profile.pop("performance_summary", None)

                weather = evidence.setdefault("weather", {})
                weather_ratio = _number(sample.get("weather_valid_ratio"))
                outdoor = _number(sample.get("outdoor_temperature_c"))
                if (
                    outdoor is not None
                    and weather_ratio is not None
                    and weather_ratio >= 0.5
                ):
                    weather["valid_windows"] = int(
                        weather.get("valid_windows", 0)
                    ) + 1
                    self._update_range(
                        weather,
                        "temperature_c_min",
                        "temperature_c_max",
                        outdoor,
                    )
                    self._update_range(
                        weather,
                        "humidity_pct_min",
                        "humidity_pct_max",
                        sample.get("outdoor_humidity_pct"),
                    )
                    self._update_range(
                        weather,
                        "dew_point_c_min",
                        "dew_point_c_max",
                        sample.get("outdoor_dew_point_c"),
                    )
                    self._update_max(
                        weather,
                        "asic_outdoor_delta_c_max",
                        sample.get("asic_outdoor_delta_c"),
                    )
                    self._update_max(
                        weather,
                        "vr_outdoor_delta_c_max",
                        sample.get("vr_outdoor_delta_c"),
                    )
                    if environment_bucket:
                        weather["buckets"] = _bounded_history(
                            sorted(
                                set(weather.get("buckets", []))
                                | {str(environment_bucket)}
                            ),
                            64,
                        )

                self._advance_pending_test(
                    profile,
                    "restart_tests",
                    normalized,
                    duration,
                    now,
                    session_id,
                )
                self._advance_pending_test(
                    profile,
                    "recovery_tests",
                    normalized,
                    duration,
                    now,
                    session_id,
                )
            else:
                evidence["ineligible_windows"] = (
                    int(evidence.get("ineligible_windows", 0)) + 1
                )
                evidence["consecutive_eligible_windows"] = 0
                evidence["last_ineligible_at_epoch"] = now
                evidence["last_ineligible_reasons"] = list(
                    eligibility["reasons"]
                )
                evidence["current_streak_seconds"] = 0.0
                self._fail_pending_test(
                    profile,
                    "restart_tests",
                    "post-restart observation was not accreditation-eligible",
                    now,
                    details={"eligibility_reasons": eligibility["reasons"]},
                )
                self._fail_pending_test(
                    profile,
                    "recovery_tests",
                    "post-recovery observation was not accreditation-eligible",
                    now,
                    details={"eligibility_reasons": eligibility["reasons"]},
                )

            evidence["last_window_id"] = window_id or None
            profile["updated_at_epoch"] = now
            self._refresh_level(profile, now)
            self._complete_restore_request_if_ready(profile, now)
            saved = self._save(now, wait=critical)
            return {
                **eligibility,
                "recorded": True,
                "persisted": saved,
                "profile": self._profile_summary(profile, now),
            }

    def mark_optimizer_qualified(
        self,
        point,
        kind: str,
        *,
        summary: Optional[dict] = None,
        environment_bucket: str = "",
        session_id: str = "",
        criteria_version: str = "",
        now: Optional[float] = None,
    ) -> dict:
        if kind not in {"maximum", "efficient"}:
            raise ValueError("kind must be maximum or efficient")
        now = time.time() if now is None else float(now)
        with self._lock:
            profile = self._profile(point, now=now)
            previous = profile["optimizer_qualifications"].get(kind) or {}
            qualified_at = _number(previous.get("qualified_at_epoch"))
            previous_level = profile.get("level")
            context = {
                "environment_bucket": str(environment_bucket or ""),
                "session_id": str(session_id or ""),
                "criteria_version": str(criteria_version or ""),
            }
            # The controller repeats both qualifications after each window. A routine
            # refresh must not wait behind that window's background evidence write.
            refresh = (
                qualified_at is not None
                and 0 < qualified_at <= now
                and qualified_at > (_number(profile.get("failures", {}).get("last_at_epoch")) or 0)
                and all(previous.get(key) == value for key, value in context.items())
            )
            if qualified_at is None or now >= qualified_at:
                profile["optimizer_qualifications"][kind] = {
                    "qualified_at_epoch": now,
                    "qualified_at_utc": _utc_iso(now),
                    **context,
                    "summary": _json_safe(summary or {}),
                }
            profile["updated_at_epoch"] = now
            self._refresh_level(profile, now)
            critical = not refresh or profile["level"] != previous_level or self._must_wait_for_save(profile)
            self._save(now, wait=critical)
            return self._profile_summary(profile, now)

    def note_interruption(
        self,
        point,
        reason: str,
        *,
        fail_pending_tests: bool = False,
        now: Optional[float] = None,
    ) -> None:
        now = time.time() if now is None else float(now)
        with self._lock:
            profile = self._profile(point, create=False)
            if profile is None:
                return
            profile["evidence"]["current_streak_seconds"] = 0.0
            profile["evidence"]["last_session_id"] = None
            if fail_pending_tests:
                self._fail_pending_test(
                    profile, "restart_tests", reason, now
                )
                self._fail_pending_test(
                    profile, "recovery_tests", reason, now
                )
            profile["updated_at_epoch"] = now
            self._refresh_level(profile, now)
            self._save(now)

    def note_network_reconnect(
        self,
        pre_outage_point,
        post_outage_point,
        *,
        outage_seconds: float,
        now: Optional[float] = None,
    ) -> bool:
        """Bridge a short router/API outage without inventing mining evidence.

        The recovery tracker has already established that firmware uptime did not
        reset. We preserve the accumulated streak only when the exact requested
        point also persisted and the unobserved interval is bounded. No eligible
        seconds or windows are added for the outage itself.
        """
        now = time.time() if now is None else float(now)
        outage = max(0.0, float(outage_seconds))
        with self._lock:
            profile = self._profile(pre_outage_point, create=False)
            if profile is None:
                return False
            if (
                not _same_point(pre_outage_point, post_outage_point)
                or outage > self.policy.max_network_gap_seconds
            ):
                profile["evidence"]["current_streak_seconds"] = 0.0
                profile["evidence"]["consecutive_eligible_windows"] = 0
                profile["evidence"]["last_session_id"] = None
                profile["updated_at_epoch"] = now
                self._save(now)
                return False
            evidence = profile["evidence"]
            if evidence.get("last_eligible_at_epoch") is not None:
                # Move only the continuity reference. The duration counters remain
                # unchanged, so an unobserved router outage never becomes evidence.
                evidence["last_eligible_at_epoch"] = now
            profile["updated_at_epoch"] = now
            self._save(now)
            return True

    def record_failure(
        self,
        point,
        reason: str,
        *,
        telemetry: Optional[dict] = None,
        environment: Optional[dict] = None,
        source: str = "crash_recovery",
        now: Optional[float] = None,
    ) -> dict:
        now = time.time() if now is None else float(now)
        with self._lock:
            profile = self._profile(point, now=now)
            failures = profile["failures"]
            failure = {
                "timestamp_epoch": now,
                "timestamp_utc": _utc_iso(now),
                "reason": str(reason or "unknown_failure"),
                "source": str(source or "unknown"),
                "telemetry": _json_safe(telemetry or {}),
                "environment": _json_safe(environment or {}),
            }
            failures["count"] = int(failures.get("count", 0)) + 1
            failures["last_at_epoch"] = now
            failures["recent"] = _bounded_history(
                list(failures.get("recent", [])) + [failure],
                self.policy.history_limit,
            )
            evidence = profile["evidence"]
            evidence["since_failure_windows"] = 0
            evidence["since_failure_seconds"] = 0.0
            evidence["since_failure_longest_streak_seconds"] = 0.0
            evidence["since_failure_days"] = []
            evidence["current_streak_seconds"] = 0.0
            evidence["consecutive_eligible_windows"] = 0
            # Recovery selection must never use pre-failure performance or
            # environmental coverage as if it were fresh accreditation. Lifetime
            # counters remain for audit, while the selection-facing sample and
            # weather envelopes restart from zero.
            evidence["recent_samples"] = []
            profile.pop("performance_summary", None)
            evidence["weather"] = {
                "valid_windows": 0,
                "temperature_c_min": None,
                "temperature_c_max": None,
                "humidity_pct_min": None,
                "humidity_pct_max": None,
                "dew_point_c_min": None,
                "dew_point_c_max": None,
                "asic_outdoor_delta_c_max": None,
                "vr_outdoor_delta_c_max": None,
                "buckets": [],
            }
            self._fail_pending_test(
                profile,
                "restart_tests",
                f"profile failure: {reason}",
                now,
            )
            self._fail_pending_test(
                profile,
                "recovery_tests",
                f"profile failure: {reason}",
                now,
            )
            profile["updated_at_epoch"] = now
            self._refresh_level(profile, now)
            self._save(now)
            return self._profile_summary(profile, now)

    @staticmethod
    def _successful_tests_after(profile: dict, test_name: str, epoch: float) -> int:
        return sum(
            1
            for test in profile.get(test_name, {}).get("history", [])
            if test.get("outcome") == "passed"
            and (_number(test.get("completed_at_epoch")) or 0) > epoch
        )

    def _refresh_level(self, profile: dict, now: float) -> None:
        evidence = profile.get("evidence", {})
        failures = profile.get("failures", {})
        last_failure = _number(failures.get("last_at_epoch")) or 0.0
        qualifications = profile.get("optimizer_qualifications", {})
        latest_qualification = max(
            (
                _number(item.get("qualified_at_epoch")) or 0.0
                for item in qualifications.values()
            ),
            default=0.0,
        )
        windows = int(evidence.get("since_failure_windows", 0))
        longest = float(
            evidence.get("since_failure_longest_streak_seconds", 0.0)
        )
        distinct_days = len(evidence.get("since_failure_days", []))
        probation_elapsed = now - last_failure if last_failure else float("inf")
        optimizer_current = bool(
            latest_qualification > 0 and latest_qualification >= last_failure
        )
        soak_ready = bool(
            optimizer_current
            and probation_elapsed >= self.policy.failure_probation_seconds
            and windows >= self.policy.min_eligible_windows
            and longest >= self.policy.soak_seconds
            and distinct_days >= self.policy.required_distinct_days
        )
        restart_successes = self._successful_tests_after(
            profile, "restart_tests", last_failure
        )
        recovery_successes = self._successful_tests_after(
            profile, "recovery_tests", last_failure
        )
        restart_ready = bool(
            soak_ready
            and restart_successes >= self.policy.required_restart_tests
        )
        recovery_ready = bool(restart_ready and recovery_successes >= 1)
        weather = evidence.get("weather", {})
        weather_min = _number(weather.get("temperature_c_min"))
        weather_max = _number(weather.get("temperature_c_max"))
        weather_span = (
            weather_max - weather_min
            if weather_min is not None and weather_max is not None
            else 0.0
        )
        environment_ready = bool(
            recovery_ready
            and int(weather.get("valid_windows", 0))
            >= self.policy.min_eligible_windows
            and weather_span >= self.policy.min_weather_span_c
        )

        reasons = []
        if int(evidence.get("eligible_windows", 0)) <= 0:
            level = "unobserved"
            reasons.append("no accreditation-eligible windows")
        elif not optimizer_current:
            level = "candidate"
            reasons.append("optimizer qualification is missing or predates a failure")
        elif not soak_ready:
            level = "optimizer_qualified"
            if probation_elapsed < self.policy.failure_probation_seconds:
                reasons.append(
                    f"failure probation needs "
                    f"{self.policy.failure_probation_seconds - probation_elapsed:.0f}s"
                )
            if windows < self.policy.min_eligible_windows:
                reasons.append(
                    f"needs {self.policy.min_eligible_windows - windows} more "
                    "eligible windows"
                )
            if longest < self.policy.soak_seconds:
                reasons.append(
                    f"continuous soak needs "
                    f"{self.policy.soak_seconds - longest:.0f}s"
                )
            if distinct_days < self.policy.required_distinct_days:
                reasons.append(
                    f"needs {self.policy.required_distinct_days - distinct_days} "
                    "more distinct UTC day(s)"
                )
        elif not restart_ready:
            level = "soak_qualified"
            reasons.append(
                f"needs {self.policy.required_restart_tests - restart_successes} "
                "verified planned restart test(s)"
            )
        elif not recovery_ready:
            level = "restart_qualified"
            reasons.append("needs one successful post-crash restoration soak")
        elif not environment_ready:
            level = "recovery_certified"
            if weather_span < self.policy.min_weather_span_c:
                reasons.append(
                    f"modeled-weather span needs "
                    f"{self.policy.min_weather_span_c - weather_span:.1f}C"
                )
            if int(weather.get("valid_windows", 0)) < self.policy.min_eligible_windows:
                reasons.append("needs more weather-valid eligible windows")
        else:
            level = "environment_hardened"
            reasons.append("all configured hardening requirements are satisfied")

        profile["level"] = level
        profile["level_reasons"] = reasons
        profile["accreditation"] = {
            "optimizer_current": optimizer_current,
            "soak_ready": soak_ready,
            "restart_successes_after_failure": restart_successes,
            "restart_ready": restart_ready,
            "recovery_successes_after_failure": recovery_successes,
            "recovery_ready": recovery_ready,
            "environment_ready": environment_ready,
            "recent_health_ready": (
                int(evidence.get("consecutive_eligible_windows", 0))
                >= self.policy.min_recent_eligible_windows
            ),
            "weather_span_c": round(weather_span, 6),
            "failure_probation_remaining_seconds": round(
                max(0.0, self.policy.failure_probation_seconds - probation_elapsed),
                3,
            ),
        }

    def _refresh_all_levels(self, now: float) -> None:
        for profile in self._context().get("profiles", {}).values():
            self._refresh_level(profile, now)

    def begin_restart_test(
        self,
        point,
        *,
        source: str,
        telemetry: Optional[dict] = None,
        environment: Optional[dict] = None,
        session_id: str = "",
        now: Optional[float] = None,
    ) -> Optional[str]:
        now = time.time() if now is None else float(now)
        with self._lock:
            profile = self._profile(point, now=now)
            tests = profile["restart_tests"]
            if tests.get("pending"):
                return None
            test_id = f"restart-{int(now * 1000)}-{_point_key(point)}"
            tests["pending"] = {
                "test_id": test_id,
                "point": _point_dict(point),
                "source": str(source or "planned_restart"),
                "stage": "awaiting_reconnect",
                "requested_at_epoch": now,
                "requested_at_utc": _utc_iso(now),
                "reconnected_at_epoch": None,
                "healthy_seconds": 0.0,
                "session_id": str(session_id or ""),
                "telemetry_before": _json_safe(telemetry or {}),
                "environment_before": _json_safe(environment or {}),
            }
            profile["updated_at_epoch"] = now
            self._save(now)
            return test_id

    def note_planned_reconnect(
        self,
        pre_restart_point,
        post_restart_point,
        *,
        telemetry: Optional[dict] = None,
        environment: Optional[dict] = None,
        session_id: str = "",
        now: Optional[float] = None,
    ) -> dict:
        now = time.time() if now is None else float(now)
        with self._lock:
            profile = self._profile(pre_restart_point, now=now)
            tests = profile["restart_tests"]
            if tests.get("pending") is None:
                self.begin_restart_test(
                    pre_restart_point,
                    source="external_planned_restart",
                    telemetry=None,
                    environment=environment,
                    session_id=session_id,
                    now=now,
                )
            pending = tests.get("pending")
            # A real Bitaxe reboot starts a new continuous operating streak even
            # when it is planned and eventually passes restart accreditation.
            profile["evidence"]["current_streak_seconds"] = 0.0
            profile["evidence"]["consecutive_eligible_windows"] = 0
            profile["evidence"]["last_eligible_at_epoch"] = None
            if not _same_point(pre_restart_point, post_restart_point):
                self._fail_pending_test(
                    profile,
                    "restart_tests",
                    "configured point did not persist across the planned restart",
                    now,
                    details={
                        "post_restart_point": _point_dict(post_restart_point),
                        "telemetry_after": _json_safe(telemetry or {}),
                    },
                )
            else:
                pending["stage"] = "post_restart_soak"
                pending["reconnected_at_epoch"] = now
                pending["reconnected_at_utc"] = _utc_iso(now)
                pending["telemetry_after"] = _json_safe(telemetry or {})
                pending["environment_after"] = _json_safe(environment or {})
                pending["session_id"] = str(session_id or "")
            profile["updated_at_epoch"] = now
            self._refresh_level(profile, now)
            self._save(now)
            return self._profile_summary(profile, now)

    def _advance_pending_test(
        self,
        profile: dict,
        test_name: str,
        observed_point: dict,
        duration: float,
        now: float,
        session_id: str,
    ) -> None:
        tests = profile.get(test_name, {})
        pending = tests.get("pending")
        if not pending or pending.get("stage") not in {
            "post_restart_soak",
            "post_recovery_soak",
        }:
            return
        if not _same_point(pending.get("point"), observed_point):
            self._fail_pending_test(
                profile,
                test_name,
                "operating point changed during verification soak",
                now,
                details={"observed_point": observed_point},
            )
            return
        pending["healthy_seconds"] = float(
            pending.get("healthy_seconds", 0.0)
        ) + max(0.0, duration)
        pending["last_healthy_at_epoch"] = now
        pending["session_id"] = str(session_id or pending.get("session_id") or "")
        required = (
            self.policy.post_restart_soak_seconds
            if test_name == "restart_tests"
            else self.policy.recovery_soak_seconds
        )
        if pending["healthy_seconds"] >= required:
            completed = dict(pending)
            completed["outcome"] = "passed"
            completed["completed_at_epoch"] = now
            completed["completed_at_utc"] = _utc_iso(now)
            tests["history"] = _bounded_history(
                list(tests.get("history", [])) + [completed],
                self.policy.history_limit,
            )
            tests["pending"] = None

    def _fail_pending_test(
        self,
        profile: dict,
        test_name: str,
        reason: str,
        now: float,
        details: Optional[dict] = None,
    ) -> bool:
        tests = profile.get(test_name, {})
        pending = tests.get("pending")
        if not pending:
            return False
        completed = dict(pending)
        completed["outcome"] = "failed"
        completed["failure_reason"] = str(reason)
        completed["details"] = _json_safe(details or {})
        completed["completed_at_epoch"] = now
        completed["completed_at_utc"] = _utc_iso(now)
        tests["history"] = _bounded_history(
            list(tests.get("history", [])) + [completed],
            self.policy.history_limit,
        )
        tests["pending"] = None
        return True

    def fail_restart_test(
        self,
        point,
        reason: str,
        *,
        details: Optional[dict] = None,
        now: Optional[float] = None,
    ) -> bool:
        now = time.time() if now is None else float(now)
        with self._lock:
            profile = self._profile(point, create=False)
            if profile is None:
                return False
            changed = self._fail_pending_test(
                profile, "restart_tests", reason, now, details
            )
            if changed:
                self._refresh_level(profile, now)
                self._save(now)
            return changed

    def should_start_restart_test(
        self,
        point,
        *,
        now: Optional[float] = None,
    ) -> tuple[bool, str]:
        now = time.time() if now is None else float(now)
        if not self.policy.enabled or not self.policy.auto_restart_tests_enabled:
            return False, "automatic restart tests are disabled"
        with self._lock:
            profile = self._profile(point, create=False)
            if profile is None:
                return False, "profile has no hardening evidence"
            self._refresh_level(profile, now)
            if LEVEL_RANK.get(profile.get("level"), 0) < LEVEL_RANK["soak_qualified"]:
                return False, f"profile is only {profile.get('level')}"
            if (
                int(
                    profile.get("evidence", {}).get(
                        "consecutive_eligible_windows", 0
                    )
                )
                < self.policy.min_recent_eligible_windows
            ):
                return False, "recent healthy-window requirement is not satisfied"
            tests = profile["restart_tests"]
            pending = tests.get("pending")
            if pending:
                requested_at = _number(pending.get("requested_at_epoch")) or now
                if (
                    pending.get("stage") == "awaiting_reconnect"
                    and now - requested_at
                    >= self.policy.restart_reconnect_timeout_seconds
                ):
                    self._fail_pending_test(
                        profile,
                        "restart_tests",
                        "planned restart did not produce a verified reconnect "
                        "before the timeout",
                        now,
                    )
                    self._refresh_level(profile, now)
                    self._save(now)
                else:
                    return False, "a restart test is already pending"
            last_failure = _number(profile["failures"].get("last_at_epoch")) or 0.0
            passed = self._successful_tests_after(
                profile, "restart_tests", last_failure
            )
            if passed >= self.policy.required_restart_tests:
                return False, "required restart tests have already passed"
            completed = [
                _number(item.get("completed_at_epoch")) or 0.0
                for item in tests.get("history", [])
            ]
            last_test = max(completed, default=0.0)
            if last_test and now - last_test < self.policy.restart_test_interval_seconds:
                return (
                    False,
                    "minimum interval between restart tests has not elapsed",
                )
            return (
                True,
                f"profile is soak-qualified and needs "
                f"{self.policy.required_restart_tests - passed} restart test(s)",
            )

    def request_recovery_restore(
        self,
        failed_point,
        reason: str,
        *,
        environment: Optional[dict] = None,
        now: Optional[float] = None,
    ) -> dict:
        now = time.time() if now is None else float(now)
        with self._lock:
            request = {
                "request_id": f"restore-{int(now * 1000)}",
                "status": "waiting_for_candidate",
                "requested_at_epoch": now,
                "requested_at_utc": _utc_iso(now),
                "failed_point": _point_dict(failed_point),
                "reason": str(reason or "crash_recovery"),
                "environment_at_failure": _json_safe(environment or {}),
                "target": None,
                "last_reason": "",
            }
            self._context()["restore_request"] = request
            self._save(now)
            return dict(request)

    def restore_request(self) -> Optional[dict]:
        with self._lock:
            request = self._context().get("restore_request")
            return _json_safe(dict(request)) if isinstance(request, dict) else None

    def preview_restore_profiles(
        self,
        *,
        outdoor_temperature_c: Optional[float],
        runtime_max_frequency_mhz: int,
        max_voltage_mv: int,
        now: float,
    ) -> list[dict]:
        """Evaluate offline alternatives without creating or updating a restore request."""
        with self._lock:
            if not self.policy.enabled or not self.policy.restore_enabled or self.last_error:
                return []
            context = self.data["contexts"][self.context_id]
            request = context.get("restore_request") or {}
            failed = request.get("failed_point") if request.get("status") not in {
                "completed", "cancelled"
            } else None
            results = []
            for entry in context["profiles"].values():
                if failed and _same_point(entry["point"], failed):
                    continue
                # Eligibility refresh and performance calculation both cache results.
                profile = deepcopy(entry)
                if self._profile_selectable(
                    profile, outdoor_temperature_c, runtime_max_frequency_mhz,
                    max_voltage_mv, now,
                )[0]:
                    results.append(self._profile_summary(profile, now))
            return results

    def choose_restore_target(
        self,
        *,
        outdoor_temperature_c: Optional[float],
        runtime_max_frequency_mhz: int,
        max_voltage_mv: int,
        now: Optional[float] = None,
        preferred_point=None,
    ) -> Optional[dict]:
        now = time.time() if now is None else float(now)
        if not self.policy.enabled or not self.policy.restore_enabled:
            return None
        with self._lock:
            request = self._context().get("restore_request")
            if not isinstance(request, dict) or request.get("status") in {
                "completed",
                "cancelled",
            }:
                return None
            existing = request.get("target")
            if isinstance(existing, dict):
                profile = self._profile(existing.get("point", {}), create=False)
                if profile is not None and self._profile_selectable(
                    profile,
                    outdoor_temperature_c,
                    runtime_max_frequency_mhz,
                    max_voltage_mv,
                    now,
                )[0]:
                    return _json_safe(existing)
                request["target"] = None
                request["status"] = "waiting_for_candidate"

            candidates = []
            failed_point = request.get("failed_point")
            for profile in self._context().get("profiles", {}).values():
                if _same_point(profile.get("point"), failed_point):
                    continue
                selectable, reason = self._profile_selectable(
                    profile,
                    outdoor_temperature_c,
                    runtime_max_frequency_mhz,
                    max_voltage_mv,
                    now,
                )
                if not selectable:
                    continue
                performance = self._performance_summary(profile)
                recovery_floor = _number(
                    performance.get("recovery_hashrate_floor_ghs")
                ) or 0.0
                efficiency = _number(performance.get("joules_per_th_p50"))
                candidates.append(
                    (
                        recovery_floor,
                        -(efficiency if efficiency is not None else 1e9),
                        int(profile["point"]["frequency_mhz"]),
                        profile,
                        reason,
                    )
                )
            if not candidates:
                request["last_reason"] = (
                    "no hardened profile currently matches the live weather, "
                    "firmware/cooling context, and recovery constraints"
                )
                self._save(now)
                return None

            # A measured route can rank only independently selectable profiles.
            _, _, _, selected, selection_reason = max(candidates, key=lambda item: (
                bool(preferred_point and _same_point(item[3]["point"], preferred_point)), *item[:3]))
            summary = self._profile_summary(selected, now)
            target = {
                "point": dict(selected["point"]),
                "selected_at_epoch": now,
                "selected_at_utc": _utc_iso(now),
                "level": selected.get("level"),
                "performance": summary.get("performance"),
                "weather": summary.get("weather"),
                "selection_reason": selection_reason,
            }
            request["target"] = target
            request["status"] = "ramping"
            request["last_reason"] = selection_reason
            self._save(now)
            return _json_safe(target)

    def _profile_selectable(
        self,
        profile: dict,
        outdoor_temperature_c: Optional[float],
        runtime_max_frequency_mhz: int,
        max_voltage_mv: int,
        now: float,
    ) -> tuple[bool, str]:
        self._refresh_level(profile, now)
        required_rank = LEVEL_RANK.get(
            self.policy.restore_min_level, LEVEL_RANK["restart_qualified"]
        )
        if LEVEL_RANK.get(profile.get("level"), 0) < required_rank:
            return False, f"level {profile.get('level')} is below required level"
        return self._restore_checks(profile, outdoor_temperature_c, runtime_max_frequency_mhz,
                                    max_voltage_mv, now)

    def _restore_checks(self, profile, outdoor_temperature_c, runtime_max_frequency_mhz,
                        max_voltage_mv, now, *, arriving=False):
        point = profile["point"]
        if int(point["frequency_mhz"]) > int(runtime_max_frequency_mhz):
            return False, "profile exceeds the active recovery frequency cap"
        if int(point["voltage_mv"]) > int(max_voltage_mv):
            return False, "profile exceeds the configured voltage limit"
        last_eligible = _number(
            profile.get("evidence", {}).get("last_eligible_at_epoch")
        )
        if (
            last_eligible is None
            or now - last_eligible > self.policy.max_profile_age_seconds
        ):
            return False, "profile evidence is stale"
        if profile.get("restart_tests", {}).get("pending"):
            return False, "restart test is pending"
        if profile.get("recovery_tests", {}).get("pending"):
            return False, "recovery test is pending"
        if (not arriving and
            int(
                profile.get("evidence", {}).get(
                    "consecutive_eligible_windows", 0
                )
            )
            < self.policy.min_recent_eligible_windows
        ):
            return False, "recent healthy-window requirement is not satisfied"

        weather = profile.get("evidence", {}).get("weather", {})
        weather_min = _number(weather.get("temperature_c_min"))
        weather_max = _number(weather.get("temperature_c_max"))
        live_weather = _number(outdoor_temperature_c)
        if self.policy.require_weather_match:
            if live_weather is None or weather_min is None or weather_max is None:
                return False, "weather evidence is unavailable"
            lower = weather_min + self.policy.weather_guardband_c
            upper = weather_max - self.policy.weather_guardband_c
            if lower > upper or not lower <= live_weather <= upper:
                return (
                    False,
                    f"live weather {live_weather:.1f}C is outside the guarded "
                    f"{lower:.1f}-{upper:.1f}C certified envelope",
                )
        return (
            True,
            f"{profile.get('level')} profile matches the current device context "
            "and guarded modeled-weather envelope",
        )

    def tier_target(self, current, *, purpose, outdoor, cap, max_mv, now, exact=None, minimum=None):
        """A planned update may only park lower. A clean climb may only rise.

        Never called to select a destination after a fault. Returning a
        candidate never authorizes a write.
        """
        if (purpose not in {"park", "clean"} or not self.policy.enabled or self.last_error
                or (purpose == "clean" and not self.policy.restore_enabled)):
            return None
        with self._lock:
            current = _point_dict(current)
            if self.verification_active(current):
                return None
            eligible = []
            for profile in self._context()["profiles"].values():
                point = profile["point"]
                if exact and not _same_point(point, exact):
                    continue
                f, v = point["frequency_mhz"], point["voltage_mv"]
                if f > cap or v > max_mv or (minimum and (f < minimum[0] or v < minimum[1])):
                    continue
                self._refresh_level(profile, now)
                tier = tier_status(profile, self.policy, now)
                rank = RANK[tier["name"]]
                if not rank or self.verification_active(point):
                    continue
                same = _same_point(current, point)
                if purpose == "park":
                    if f > current["frequency_mhz"] or v > current["voltage_mv"]:
                        continue
                else:
                    if rank < RANK["silver"] or f < current["frequency_mhz"] or v < current["voltage_mv"]:
                        continue
                    if not exact and f == current["frequency_mhz"]:
                        continue
                    if not self._restore_checks(profile, outdoor, cap, max_mv, now,
                                                arriving=bool(exact and same))[0]:
                        continue
                floor = _number(self._performance_summary(profile).get("recovery_hashrate_floor_ghs"))
                if not floor or floor <= 0:
                    continue
                score = (same, floor, rank, f) if purpose == "park" else (rank, floor, f)
                eligible.append((score, profile))
            if eligible:
                return self._profile_summary(max(eligible, key=lambda pair: pair[0])[1], now)
            return None

    def next_restore_point(
        self,
        current_point,
        target_point,
        *,
        runtime_max_frequency_mhz: int,
        max_voltage_mv: int,
    ) -> dict:
        """Return one conservative voltage-first/clock-first restoration step."""
        current = _point_dict(current_point)
        target = _point_dict(target_point)
        target_frequency = min(
            target["frequency_mhz"], int(runtime_max_frequency_mhz)
        )
        target_voltage = min(target["voltage_mv"], int(max_voltage_mv))
        frequency_step = max(1, int(self.policy.restore_step_mhz))
        voltage_step = max(1, int(self.policy.restore_voltage_step_mv))

        if current["frequency_mhz"] < target_frequency:
            if current["voltage_mv"] < target_voltage:
                return {
                    "frequency_mhz": current["frequency_mhz"],
                    "voltage_mv": min(
                        target_voltage, current["voltage_mv"] + voltage_step
                    ),
                }
            return {
                "frequency_mhz": min(
                    target_frequency, current["frequency_mhz"] + frequency_step
                ),
                "voltage_mv": current["voltage_mv"],
            }
        if current["frequency_mhz"] > target_frequency:
            return {
                "frequency_mhz": max(
                    target_frequency, current["frequency_mhz"] - frequency_step
                ),
                "voltage_mv": current["voltage_mv"],
            }
        if current["voltage_mv"] < target_voltage:
            return {
                "frequency_mhz": target_frequency,
                "voltage_mv": min(
                    target_voltage, current["voltage_mv"] + voltage_step
                ),
            }
        if current["voltage_mv"] > target_voltage:
            return {
                "frequency_mhz": target_frequency,
                "voltage_mv": max(
                    target_voltage, current["voltage_mv"] - voltage_step
                ),
            }
        return dict(target)

    def begin_recovery_soak(
        self,
        point,
        *,
        session_id: str = "",
        now: Optional[float] = None,
    ) -> Optional[str]:
        now = time.time() if now is None else float(now)
        with self._lock:
            request = self._context().get("restore_request")
            if not isinstance(request, dict) or not _same_point(
                (request.get("target") or {}).get("point"), point
            ):
                return None
            profile = self._profile(point, now=now)
            tests = profile["recovery_tests"]
            if tests.get("pending"):
                return tests["pending"].get("test_id")
            test_id = f"recovery-{int(now * 1000)}-{_point_key(point)}"
            tests["pending"] = {
                "test_id": test_id,
                "point": _point_dict(point),
                "stage": "post_recovery_soak",
                "requested_at_epoch": request.get("requested_at_epoch"),
                "started_at_epoch": now,
                "started_at_utc": _utc_iso(now),
                "healthy_seconds": 0.0,
                "session_id": str(session_id or ""),
                "restore_request_id": request.get("request_id"),
            }
            request["status"] = "soaking"
            request["soak_started_at_epoch"] = now
            profile["updated_at_epoch"] = now
            self._save(now)
            return test_id

    def _complete_restore_request_if_ready(
        self, observed_profile: dict, now: float
    ) -> None:
        request = self._context().get("restore_request")
        if not isinstance(request, dict) or request.get("status") != "soaking":
            return
        target = (request.get("target") or {}).get("point")
        if not _same_point(target, observed_profile.get("point")):
            return
        matching = [
            test
            for test in observed_profile.get("recovery_tests", {}).get(
                "history", []
            )
            if test.get("outcome") == "passed"
            and test.get("restore_request_id") == request.get("request_id")
        ]
        if matching:
            request["status"] = "completed"
            request["completed_at_epoch"] = now
            request["completed_at_utc"] = _utc_iso(now)
            request["last_reason"] = (
                "hardened profile restoration and sustained health verification passed"
            )

    def _performance_summary(self, profile: dict) -> dict:
        cached = profile.get("performance_summary")
        if isinstance(cached, dict):
            return dict(cached)
        samples = profile.get("evidence", {}).get("recent_samples", [])

        def values(key: str) -> list:
            return [
                sample.get(key)
                for sample in samples
                if _number(sample.get(key)) is not None
            ]

        medians = values("hashrate_median_ghs")
        within_window_p10 = values("hashrate_p10_ghs")
        errors = values("error_pct")
        powers = values("power_w")
        currents = values("output_current_a")
        current_p95s = values("output_current_p95_a")
        current_peaks = values("output_current_max_a")
        efficiencies = values("joules_per_th")
        asic_temps = values("asic_temp_c")
        vr_temps = values("vr_temp_c")
        fan_pct = values("fan_speed_pct")
        domain_ratios = values("domain_min_median_ratio")
        recovery_floor_candidates = [
            value
            for value in (
                _percentile(medians, 0.10),
                _percentile(within_window_p10, 0.50),
            )
            if value is not None
        ]
        summary = {
            "sample_count": len(samples),
            "hashrate_median_ghs": _round(_percentile(medians, 0.50), 3),
            "hashrate_window_p10_ghs": _round(_percentile(medians, 0.10), 3),
            "within_window_p10_median_ghs": _round(
                _percentile(within_window_p10, 0.50), 3
            ),
            "recovery_hashrate_floor_ghs": _round(
                min(recovery_floor_candidates)
                if recovery_floor_candidates
                else None,
                3,
            ),
            "error_pct_p50": _round(_percentile(errors, 0.50), 4),
            "error_pct_p95": _round(_percentile(errors, 0.95), 4),
            "power_w_p50": _round(_percentile(powers, 0.50), 3),
            "power_w_p95": _round(_percentile(powers, 0.95), 3),
            "output_current_a_p50": _round(_percentile(currents, 0.50), 3),
            "output_current_p95_a_p95": _round(
                _percentile(current_p95s, 0.95), 3
            ),
            "output_current_max_a": _round(
                max(current_peaks) if current_peaks else None, 3
            ),
            "joules_per_th_p50": _round(
                _percentile(efficiencies, 0.50), 4
            ),
            "asic_temp_c_p95": _round(_percentile(asic_temps, 0.95), 3),
            "asic_temp_c_max": _round(max(asic_temps) if asic_temps else None, 3),
            "vr_temp_c_p95": _round(_percentile(vr_temps, 0.95), 3),
            "vr_temp_c_max": _round(max(vr_temps) if vr_temps else None, 3),
            "fan_speed_pct_p95": _round(_percentile(fan_pct, 0.95), 3),
            "domain_min_median_ratio_p10": _round(
                _percentile(domain_ratios, 0.10), 6
            ),
        }
        profile["performance_summary"] = summary
        return dict(summary)

    def _profile_summary(self, profile: dict, now: float) -> dict:
        evidence = profile.get("evidence", {})
        weather = evidence.get("weather", {})
        last_failure = _number(profile.get("failures", {}).get("last_at_epoch")) or 0
        return {
            "point": dict(profile.get("point") or {}),
            "level": profile.get("level", "unobserved"),
            "tier": tier_status(profile, self.policy, now),
            "level_reasons": list(profile.get("level_reasons", [])),
            "recovery_eligible": (
                LEVEL_RANK.get(profile.get("level"), 0)
                >= LEVEL_RANK.get(
                    self.policy.restore_min_level,
                    LEVEL_RANK["restart_qualified"],
                )
                and (
                    not last_failure
                    or now - last_failure >= self.policy.failure_probation_seconds
                )
                and int(evidence.get("consecutive_eligible_windows", 0))
                >= self.policy.min_recent_eligible_windows
            ),
            "optimizer_qualifications": _json_safe(
                profile.get("optimizer_qualifications", {})
            ),
            "eligible_windows": int(evidence.get("eligible_windows", 0)),
            "ineligible_windows": int(evidence.get("ineligible_windows", 0)),
            "consecutive_eligible_windows": int(
                evidence.get("consecutive_eligible_windows", 0)
            ),
            "eligible_hours": round(
                float(evidence.get("eligible_seconds", 0.0)) / 3600.0, 3
            ),
            "since_failure_windows": int(
                evidence.get("since_failure_windows", 0)
            ),
            "since_failure_hours": round(
                float(evidence.get("since_failure_seconds", 0.0)) / 3600.0,
                3,
            ),
            "longest_continuous_hours": round(
                float(evidence.get("longest_streak_seconds", 0.0)) / 3600.0,
                3,
            ),
            "since_failure_longest_continuous_hours": round(
                float(
                    evidence.get(
                        "since_failure_longest_streak_seconds", 0.0
                    )
                )
                / 3600.0,
                3,
            ),
            "distinct_days": len(evidence.get("distinct_days", [])),
            "since_failure_distinct_days": len(
                evidence.get("since_failure_days", [])
            ),
            "last_eligible_at_epoch": evidence.get("last_eligible_at_epoch"),
            "last_ineligible_at_epoch": evidence.get(
                "last_ineligible_at_epoch"
            ),
            "last_ineligible_reasons": list(
                evidence.get("last_ineligible_reasons", [])
            ),
            "performance": self._performance_summary(profile),
            "weather": {
                "source_type": "weather_model",
                "valid_windows": int(weather.get("valid_windows", 0)),
                "temperature_c_min": _round(
                    weather.get("temperature_c_min"), 3
                ),
                "temperature_c_max": _round(
                    weather.get("temperature_c_max"), 3
                ),
                "temperature_f_min": _round(
                    (
                        _number(weather.get("temperature_c_min")) * 9.0 / 5.0
                        + 32.0
                    )
                    if _number(weather.get("temperature_c_min")) is not None
                    else None,
                    2,
                ),
                "temperature_f_max": _round(
                    (
                        _number(weather.get("temperature_c_max")) * 9.0 / 5.0
                        + 32.0
                    )
                    if _number(weather.get("temperature_c_max")) is not None
                    else None,
                    2,
                ),
                "humidity_pct_min": _round(
                    weather.get("humidity_pct_min"), 3
                ),
                "humidity_pct_max": _round(
                    weather.get("humidity_pct_max"), 3
                ),
                "dew_point_c_min": _round(
                    weather.get("dew_point_c_min"), 3
                ),
                "dew_point_c_max": _round(
                    weather.get("dew_point_c_max"), 3
                ),
                "asic_outdoor_delta_c_max": _round(
                    weather.get("asic_outdoor_delta_c_max"), 3
                ),
                "vr_outdoor_delta_c_max": _round(
                    weather.get("vr_outdoor_delta_c_max"), 3
                ),
                "buckets": list(weather.get("buckets", [])),
            },
            "failures": {
                "count": int(profile.get("failures", {}).get("count", 0)),
                "last_at_epoch": profile.get("failures", {}).get(
                    "last_at_epoch"
                ),
                "recent": _json_safe(
                    profile.get("failures", {}).get("recent", [])[-5:]
                ),
            },
            "restart_tests": {
                "passed_after_failure": self._successful_tests_after(
                    profile, "restart_tests", last_failure
                ),
                "required": self.policy.required_restart_tests,
                "pending": _json_safe(
                    profile.get("restart_tests", {}).get("pending")
                ),
                "recent": _json_safe(
                    profile.get("restart_tests", {}).get("history", [])[-5:]
                ),
            },
            "recovery_tests": {
                "passed_after_failure": self._successful_tests_after(
                    profile, "recovery_tests", last_failure
                ),
                "pending": _json_safe(
                    profile.get("recovery_tests", {}).get("pending")
                ),
                "recent": _json_safe(
                    profile.get("recovery_tests", {}).get("history", [])[-5:]
                ),
            },
            "accreditation": _json_safe(profile.get("accreditation", {})),
        }

    def _milestones(self, profiles, now):
        """Group existing exact-point evidence by conservative output, without granting restore rights."""
        candidates = []
        for entry in profiles:
            if (entry["restart_tests"]["pending"] or entry["recovery_tests"]["pending"]
                    or not entry["since_failure_windows"]):
                continue
            point = entry["point"]
            profile = self._profile(point, create=False)
            last = _number(entry["last_eligible_at_epoch"])
            if not last or not 0 <= now - last <= self.policy.max_profile_age_seconds:
                continue
            cutoff = max([_number(entry["failures"]["last_at_epoch"]) or 0] + [
                _number(test.get("completed_at_epoch")) or 0
                for key in ("restart_tests", "recovery_tests")
                for test in profile.get(key, {}).get("history", []) if test.get("outcome") == "failed"
            ])
            if last <= cutoff:
                continue
            # Use the underlying samples, not the three-decimal display value.
            samples = [s for s in profile.get("evidence", {}).get("recent_samples", [])
                       if cutoff < (_number(s.get("timestamp_epoch")) or 0) <= now]
            if not samples:
                continue
            medians = [_number(s.get("hashrate_median_ghs")) for s in samples]
            tails = [_number(s.get("hashrate_p10_ghs")) for s in samples]
            if any(v is None or v <= 0 for v in medians + tails):
                continue
            floor = min(_percentile(medians, 0.10), _percentile(tails, 0.50))
            tier = entry["tier"]
            rank = RANK[tier["name"]]
            if cutoff > (_number(entry["failures"]["last_at_epoch"]) or 0):
                # The tier ledger predates the failed verification. Limit any
                # new claim to a continuous run wholly after the failure.
                seconds = min(tier["streak_seconds"], last - cutoff)
                for level, minimum in enumerate((0, 1800, 7200, 28800, max(86400, self.policy.soak_seconds))):
                    if seconds < minimum:
                        rank = min(rank, level - 1)
                        break
            candidates.append((floor, rank, entry))

        # Keep the next goal visible. Bound the table even on malformed evidence.
        top = max((floor for floor, _, _ in candidates), default=0)
        rows = []
        for goal in range(2000, min(10000, max(2300, int(top // 100) * 100 + 100)) + 1, 100):
            row = {"target_ghs": goal, "state": "awaiting_evidence"}
            if self.last_error or not self.policy.enabled:
                row.update(state="unavailable", reason=self.last_error or "Profile hardening is off")
            else:
                matching = [item for item in candidates if item[0] >= goal]
                if matching:
                    floor, rank, entry = min(matching, key=lambda item: (
                        -item[1], item[0], item[2]["point"]["frequency_mhz"], item[2]["point"]["voltage_mv"]))
                    tier = entry["tier"]
                    row.update(state="certified" if rank else "qualifying",
                               floor_ghs=math.floor(floor), point=dict(entry["point"]),
                               tier=next(k for k, v in RANK.items() if v == rank),
                               verified_restarts=tier["verified_restarts"],
                               best_seconds=tier["best_seconds"], last_at=entry["last_eligible_at_epoch"],
                               reason=tier["reason"] if rank == RANK[tier["name"]] else
                               "Awaiting a fresh continuous run after failed verification")
            rows.append(row)
        return rows

    def status(
        self,
        *,
        current_point=None,
        outdoor_temperature_c: Optional[float] = None,
        include_profiles: bool = True,
        now: Optional[float] = None,
    ) -> dict:
        now = time.time() if now is None else float(now)
        with self._lock:
            self._refresh_all_levels(now)
            profiles = [
                self._profile_summary(profile, now)
                for profile in self._context().get("profiles", {}).values()
            ]
            profiles.sort(
                key=lambda item: (
                    LEVEL_RANK.get(item.get("level"), 0),
                    _number(
                        item.get("performance", {}).get(
                            "recovery_hashrate_floor_ghs"
                        )
                    )
                    or 0.0,
                ),
                reverse=True,
            )
            current = None
            if current_point is not None:
                profile = self._profile(current_point, create=False)
                if profile is not None:
                    current = self._profile_summary(profile, now)
            counts = {
                level: sum(1 for item in profiles if item.get("level") == level)
                for level in LEVELS
            }
            best = profiles[0] if profiles else None
            tiers = [p for p in profiles if p["tier"]["name"] != "unrated"]
            return {
                "enabled": self.policy.enabled,
                "path": os.path.basename(self.path) if self.path else None,
                "persistence_warning": self.last_error,
                "device_id": self.device_id,
                "context_id": self.context_id,
                "device_context": dict(self.device_context),
                "cooling_profile": self.cooling_profile,
                "qualification_evidence_version": QUALIFICATION_EVIDENCE_VERSION,
                "profile_count": len(profiles),
                "counts_by_level": counts,
                "current_profile": current,
                "best_profile": best,
                "milestones": self._milestones(profiles, now),
                "tier_counts": {name: sum(p["tier"]["name"] == name for p in tiers)
                                for name in RANK if name != "unrated"},
                "tier_profiles": [{k: p[k] for k in ("point", "level", "tier", "performance")}
                                  for p in tiers[:12]],
                "profiles": profiles if include_profiles else [],
                "restore_request": _json_safe(
                    self._context().get("restore_request")
                ),
                "live_modeled_outdoor_temperature_c": _round(
                    outdoor_temperature_c, 3
                ),
                "policy": {
                    "min_eligible_windows": self.policy.min_eligible_windows,
                    "min_recent_eligible_windows": (
                        self.policy.min_recent_eligible_windows
                    ),
                    "soak_hours": self.policy.soak_seconds / 3600.0,
                    "required_distinct_days": self.policy.required_distinct_days,
                    "required_restart_tests": self.policy.required_restart_tests,
                    "post_restart_soak_seconds": (
                        self.policy.post_restart_soak_seconds
                    ),
                    "restart_reconnect_timeout_seconds": (
                        self.policy.restart_reconnect_timeout_seconds
                    ),
                    "auto_restart_tests_enabled": (
                        self.policy.auto_restart_tests_enabled
                    ),
                    "failure_probation_seconds": (
                        self.policy.failure_probation_seconds
                    ),
                    "max_network_gap_seconds": (
                        self.policy.max_network_gap_seconds
                    ),
                    "weather_guardband_c": self.policy.weather_guardband_c,
                    "min_weather_span_c": self.policy.min_weather_span_c,
                    "require_weather_match": self.policy.require_weather_match,
                    "restore_enabled": self.policy.restore_enabled,
                    "restore_min_level": self.policy.restore_min_level,
                },
            }
