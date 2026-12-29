"""Fault-aware crash detection and recovery state for Bitaxe miners.

This module deliberately keeps policy/state separate from the autotuning loop so
recovery decisions can be tested without a live miner.  It never performs network
I/O itself; callers remain responsible for applying settings and restarting a miner.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone

from capabilities import OutputCurrentPolicy, assess_output_current, resolve_output_current_policy


RECOVERY_STATE_VERSION = 2
_state_lock = threading.Lock()

_ACCEPTED_SHARE_KEYS = (
    "sharesAccepted",
    "acceptedShares",
    "accepted_shares",
    "shares_accepted",
    "accepted",
)

_REJECTED_SHARE_KEYS = (
    "sharesRejected",
    "rejectedShares",
    "rejected_shares",
    "shares_rejected",
    "rejected",
)


def _number(value):
    try:
        if value in (None, "") or isinstance(value, bool):
            return None
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _truthy_fault(value) -> str:
    """Return a useful fault string, treating absent/false-like values as clear."""
    if value in (None, "", False, 0):
        return ""
    text = str(value).strip()
    if text.lower() in {"", "0", "false", "none", "null", "ok", "clear"}:
        return ""
    return text


def _firmware_fault(info: dict, *keys: str) -> str:
    return next((value for key in keys if (value := _truthy_fault(info.get(key)))), "")


def _overcurrent_fault(value: str) -> bool:
    normalized = str(value).lower().replace("-", "").replace(" ", "")
    return "overcurrent" in normalized or "ioutoc" in normalized


def _json_safe(value):
    """Normalize telemetry/events so diagnostics can never break safety actions."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if value is None or isinstance(value, (str, int, bool)):
        return value
    return str(value)


def input_voltage_mv(info: dict):
    """Normalize firmware input-voltage telemetry to millivolts.

    Current Gamma firmware reports millivolts (for example, 5289), while some API
    clients and older firmware expose volts.  Values below 100 are interpreted as
    volts so policy thresholds remain unambiguous.
    """
    value = _number(info.get("voltage")) if isinstance(info, dict) else None
    if value is None:
        return None
    return value * 1000.0 if value < 100.0 else value


def safe_telemetry_snapshot(info: dict) -> dict:
    """Return recovery-relevant telemetry without network or pool identifiers."""
    if not isinstance(info, dict):
        return {}
    keys = (
        "version",
        "axeOSVersion",
        "boardVersion",
        "ASICModel",
        "frequency",
        "actualFrequency",
        "coreVoltage",
        "coreVoltageActual",
        "hashRate",
        "hashRate_1m",
        "hashRate_10m",
        "hashRate_1h",
        "expectedHashrate",
        "errorPercentage",
        "power",
        "voltage",
        "current",
        "temp",
        "vrTemp",
        "fanspeed",
        "fanrpm",
        "power_fault",
        "powerFault",
        "hardware_fault",
        "hardwareFault",
        "asicFault",
        "resetReason",
        "miningPaused",
        "uptimeSeconds",
        "sharesAccepted",
        "sharesRejected",
        "bestDiff",
        "bestSessionDiff",
        "networkDifficulty",
        "blockFound",
    )
    snapshot = {key: info.get(key) for key in keys if key in info}
    # Per-domain ASIC hashrate contains no pool or identity information and is
    # essential for distinguishing a truly healthy recovery from one where a
    # domain stopped hashing and thereby stopped contributing errors.
    try:
        monitor = info.get("hashrateMonitor")
        asics = monitor.get("asics") if isinstance(monitor, dict) else None
        first_asic = asics[0] if isinstance(asics, list) and asics else None
        domains = first_asic.get("domains") if isinstance(first_asic, dict) else None
        if isinstance(domains, list):
            clean_domains = []
            for value in domains:
                numeric = _number(value)
                if numeric is None or numeric < 0:
                    clean_domains.append(None)
                else:
                    clean_domains.append(numeric)
            snapshot["domainHashrates"] = clean_domains
            error_count = first_asic.get("errorCount")
            if isinstance(error_count, int) and error_count >= 0:
                snapshot["asicDomainErrorCount"] = error_count
    except (IndexError, TypeError, ValueError):
        pass
    return snapshot


def _accepted_share_count(info: dict):
    """Return the first finite accepted-share counter exposed by the firmware."""
    if not isinstance(info, dict):
        return None
    for key in _ACCEPTED_SHARE_KEYS:
        value = _number(info.get(key))
        if value is not None:
            return value
    return None


def _rejected_share_count(info: dict):
    """Return the first finite rejected-share counter exposed by the firmware."""
    if not isinstance(info, dict):
        return None
    for key in _REJECTED_SHARE_KEYS:
        value = _number(info.get(key))
        if value is not None:
            return value
    return None


@dataclass(frozen=True)
class RecoveryPolicy:
    enabled: bool = True
    fan_telemetry_enabled: bool = True
    zero_hash_seconds: int = 30
    api_failure_threshold: int = 3
    verify_seconds: int = 120
    boot_timeout_seconds: int = 300
    cooldown_seconds: int = 1800
    max_restarts: int = 2
    restart_window_seconds: int = 3600
    max_crashes: int = 3
    derate_step_mhz: int = 50
    quarantine_seconds: int = 86400
    min_input_voltage_mv: float = 4750.0
    min_hashrate_ratio: float = 0.50
    poll_seconds: int = 5
    share_stall_enabled: bool = True
    share_stall_seconds: int = 1800
    share_reject_storm_count: int = 12
    policy_mode: str = "adaptive"
    probation_healthy_windows: int = 3
    probation_release_step_mhz: int = 5
    regulator_alternate_voltage_delta_mv: int = 25
    zero_hash_quarantine_seconds: int = 3600
    unexpected_reset_quarantine_seconds: int = 21600
    recurrence_window_seconds: int = 86400
    escalation_containment_seconds: int = 21600
    environment_cooler_margin_c: float = 5.0
    regulator_current_warning_a: float = 25.0
    regulator_current_hard_limit_a: float = 27.0

    @classmethod
    def from_config(cls, config: dict) -> "RecoveryPolicy":
        config = config if isinstance(config, dict) else {}
        return cls(
            regulator_current_warning_a=config.get("regulator_current_warning_a", 25.0),
            regulator_current_hard_limit_a=config.get("regulator_current_hard_limit_a", 27.0),
            enabled=bool(config.get("crash_recovery_enabled", True)),
            fan_telemetry_enabled=bool(config.get("fan_telemetry_enabled", True)),
            zero_hash_seconds=max(5, int(config.get("recovery_zero_hash_seconds", 30) or 30)),
            api_failure_threshold=max(1, int(config.get("recovery_api_failure_threshold", 3) or 3)),
            verify_seconds=max(10, int(config.get("recovery_verify_seconds", 120) or 120)),
            boot_timeout_seconds=max(30, int(config.get("recovery_boot_timeout_seconds", 300) or 300)),
            cooldown_seconds=max(0, int(config.get("recovery_cooldown_seconds", 1800) or 0)),
            max_restarts=max(1, int(config.get("recovery_max_restarts", 2) or 2)),
            restart_window_seconds=max(60, int(config.get("recovery_restart_window_seconds", 3600) or 3600)),
            max_crashes=max(1, int(config.get("recovery_max_crashes", 3) or 3)),
            derate_step_mhz=max(5, int(config.get("recovery_derate_step_mhz", 50) or 50)),
            quarantine_seconds=max(60, int(config.get("recovery_quarantine_seconds", 86400) or 86400)),
            min_input_voltage_mv=float(config.get("recovery_min_input_voltage_mv", 4750.0) or 4750.0),
            min_hashrate_ratio=float(config.get("recovery_min_hashrate_ratio", 0.50) or 0.50),
            poll_seconds=max(1, int(config.get("recovery_poll_seconds", 5) or 5)),
            share_stall_enabled=bool(config.get("recovery_share_stall_enabled", True)),
            share_stall_seconds=max(
                120, int(config.get("recovery_share_stall_seconds", 1800) or 1800)
            ),
            share_reject_storm_count=max(
                3, int(config.get("recovery_share_reject_storm_count", 12) or 12)
            ),
            policy_mode=(
                str(config.get("recovery_policy_mode") or "adaptive").strip().lower()
                if str(config.get("recovery_policy_mode") or "adaptive").strip().lower()
                in {"legacy", "shadow", "adaptive"}
                else "legacy"
            ),
            probation_healthy_windows=max(
                1,
                int(config.get("recovery_probation_healthy_windows", 3) or 3),
            ),
            probation_release_step_mhz=max(
                1,
                int(config.get("recovery_probation_release_step_mhz", 5) or 5),
            ),
            regulator_alternate_voltage_delta_mv=max(
                0,
                int(
                    config.get(
                        "recovery_regulator_alternate_voltage_delta_mv", 25
                    )
                    or 0
                ),
            ),
            zero_hash_quarantine_seconds=max(
                60,
                int(config.get("recovery_zero_hash_quarantine_seconds", 3600) or 3600),
            ),
            unexpected_reset_quarantine_seconds=max(
                60,
                int(
                    config.get(
                        "recovery_unexpected_reset_quarantine_seconds", 21600
                    )
                    or 21600
                ),
            ),
            recurrence_window_seconds=max(
                60,
                int(config.get("recovery_recurrence_window_seconds", 86400) or 86400),
            ),
            escalation_containment_seconds=max(
                60,
                int(
                    config.get(
                        "recovery_escalation_containment_seconds", 21600
                    )
                    or 21600
                ),
            ),
            environment_cooler_margin_c=max(
                0.0,
                float(config.get("recovery_environment_cooler_margin_c", 5.0) or 0.0),
            ),
        )


@dataclass(frozen=True)
class CrashSignal:
    reason: str
    message: str
    restart_recommended: bool = True
    manual_hold: bool = False
    details: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ReconnectStatus:
    had_outage: bool = False
    outage_seconds: float = 0.0
    rebooted: bool = False
    previous_failures: int = 0


@dataclass(frozen=True)
class CandidateAuthorization:
    allowed: bool
    reason: str
    mode: str
    effective_max_frequency_mhz: int
    required_min_voltage_mv: int | None = None
    constraint_ids: tuple[str, ...] = ()
    shadow_allowed: bool | None = None

    def as_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "mode": self.mode,
            "effective_max_frequency_mhz": self.effective_max_frequency_mhz,
            "required_min_voltage_mv": self.required_min_voltage_mv,
            "constraint_ids": list(self.constraint_ids),
            "shadow_allowed": self.shadow_allowed,
        }


def _profile_key(frequency, voltage) -> str:
    return f"{int(round(float(frequency)))}MHz/{int(round(float(voltage)))}mV"


def _safe_stem(name: str) -> str:
    value = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(name or "miner")).strip("._")
    return (value or "miner")[:100]


def recovery_paths(logs_dir: str, miner_name: str, miner_mac: str = ""):
    identity = str(miner_mac or "").replace(":", "-").strip("-") or miner_name
    stem = _safe_stem(identity)
    return (
        os.path.join(logs_dir, f"recovery-state-{stem}.json"),
        os.path.join(logs_dir, f"recovery-events-{stem}.jsonl"),
    )


def append_recovery_event(path: str, event: dict) -> bool:
    if not path:
        return True
    record = dict(event or {})
    record.setdefault("timestamp", datetime.now(timezone.utc).isoformat())
    parent = os.path.dirname(path)
    try:
        if parent:
            os.makedirs(parent, exist_ok=True)
        with _state_lock:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        _json_safe(record),
                        sort_keys=True,
                        allow_nan=False,
                    )
                    + "\n"
                )
        return True
    except (OSError, TypeError, ValueError):
        return False


class RecoveryTracker:
    """Stateful detector, restart budget, cooldown, and failed-profile quarantine."""

    def __init__(
        self,
        policy: RecoveryPolicy,
        configured_max_frequency: int,
        safe_frequency: int,
        safe_voltage: int,
        state_path: str = "",
        event_path: str = "",
        now: float | None = None,
        output_current_policy: OutputCurrentPolicy | None = None,
    ):
        self.policy = policy
        self.output_current_policy = output_current_policy
        self.current_assessment = None
        self.configured_max_frequency = int(configured_max_frequency)
        self.safe_frequency = int(safe_frequency)
        self.safe_voltage = int(safe_voltage)
        self.state_path = state_path
        self.event_path = event_path
        self.runtime_max_frequency = int(configured_max_frequency)
        self.cooldown_until = 0.0
        self.crash_count = 0
        self.latched_fault_restart_at = None
        self.crash_budget_reset_at = 0.0
        # Durable authorization boundary: unlike the rolling quarantine list,
        # this timestamp is retained after a failed profile expires.  Active
        # mode uses it to reject any commissioning receipt issued before the
        # most recently observed crash.
        self.last_crash_at = 0.0
        self.failed_profiles = []
        self.failure_history = []
        self._constraint_transitions = deque()
        self.restart_timestamps = deque()
        self.zero_hash_since = None
        self.zero_hash_started_accepted = None
        self.zero_hash_recent_starts = deque()
        self._zero_hash_transitions = deque()
        self.share_progress_at = None
        self.share_last_accepted = None
        self.share_rejected_baseline = None
        self.share_stall_streak = 0
        self.fan_stall_since = None
        self.api_failure_count = 0
        self.api_outage_started = None
        self.last_uptime = None
        self.last_reset_reason = None
        self.hold = False
        self.hold_reason = ""
        # Automatic recovery exhaustion may be retried once by a freshly
        # launched controller. Explicit hardware/manual holds must never gain
        # that authorization merely because the process restarted.
        self.startup_release_allowed = False
        self._load(now=time.time() if now is None else now)

    @property
    def state(self) -> str:
        now = time.time()
        if self.hold:
            return "safe_hold"
        if now < self.cooldown_until:
            return "cooldown"
        return "normal"

    def can_optimize(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        current_safe = self.output_current_policy is None or (
            self.current_assessment is not None
            and self.current_assessment.valid and not self.current_assessment.pressure
        )
        return not self.hold and now >= self.cooldown_until and current_safe

    def _active_crash_budget_count(self, now: float) -> int:
        profiles = self._active_profiles(now)
        if self.crash_budget_reset_at <= 0:
            return len(profiles)
        return sum(
            1
            for profile in profiles
            if float(profile.get("timestamp", 0) or 0)
            > self.crash_budget_reset_at
        )

    def update_policy(self, policy: RecoveryPolicy) -> None:
        if policy == self.policy:
            return
        previous_cap = self.runtime_max_frequency
        self.policy = policy
        now = time.time()
        self.runtime_max_frequency = self._recompute_runtime_cap(now)
        if self.runtime_max_frequency != previous_cap or self.failed_profiles or self.hold:
            self._save(now)

    def _start_zero_hash_watch(
        self,
        info: dict,
        expected_hashrate: float,
        now: float,
    ) -> None:
        self.zero_hash_since = now
        self.zero_hash_started_accepted = _accepted_share_count(info)
        one_hour_ago = now - 3600.0
        while (
            self.zero_hash_recent_starts
            and self.zero_hash_recent_starts[0] < one_hour_ago
        ):
            self.zero_hash_recent_starts.popleft()
        self.zero_hash_recent_starts.append(now)
        self._zero_hash_transitions.append(
            {
                "transition": "started",
                "timestamp": now,
                "expected_hashrate_ghs": float(expected_hashrate),
                "baseline_accepted_shares": self.zero_hash_started_accepted,
                "starts_last_hour": len(self.zero_hash_recent_starts),
                "telemetry": safe_telemetry_snapshot(info),
            }
        )

    def _clear_zero_hash_watch(self, info: dict, now: float, reason: str) -> None:
        if self.zero_hash_since is None:
            return
        accepted = _accepted_share_count(info)
        accepted_delta = None
        if accepted is not None and self.zero_hash_started_accepted is not None:
            accepted_delta = accepted - self.zero_hash_started_accepted
        self._zero_hash_transitions.append(
            {
                "transition": "cleared",
                "timestamp": now,
                "started_at": self.zero_hash_since,
                "duration_seconds": max(0.0, now - self.zero_hash_since),
                "reason": reason,
                "accepted_share_delta": accepted_delta,
                "telemetry": safe_telemetry_snapshot(info),
            }
        )
        self.zero_hash_since = None
        self.zero_hash_started_accepted = None

    def consume_zero_hash_transitions(self) -> list[dict]:
        """Drain transient-liveness events produced by :meth:`inspect`."""
        transitions = list(self._zero_hash_transitions)
        self._zero_hash_transitions.clear()
        return transitions

    def _reset_share_flow_watch(self) -> None:
        self.share_progress_at = None
        self.share_last_accepted = None
        self.share_rejected_baseline = None

    def _inspect_share_flow(self, info: dict, hash_rate, now: float) -> CrashSignal | None:
        """Detect a live miner whose shares stopped being credited by the pool.

        A stratum-session desync can leave the miner hashing at full speed while
        the pool rejects (or silently drops) every submitted share; hashrate,
        power, and temperature telemetry all look healthy, so only the
        accepted-share counter exposes the fault.  Restarting the miner
        re-establishes the stratum session.
        """
        if not self.policy.share_stall_enabled:
            self._reset_share_flow_watch()
            return None
        if hash_rate is None or hash_rate <= 1.0:
            # Near-zero hashrate is owned by the zero-hash liveness watch.
            return None
        accepted = _accepted_share_count(info)
        if accepted is None:
            self._reset_share_flow_watch()
            return None
        rejected = _rejected_share_count(info)
        if (
            self.share_progress_at is None
            or self.share_last_accepted is None
            or accepted != self.share_last_accepted
        ):
            # First observation, accepted-share progress, or a firmware counter
            # reset after a reboot: re-baseline the watch.  Only genuine
            # accepted-share progress (an increase) ends a stall streak; a
            # counter reset after a stall-triggered reboot must not, so a pool
            # that stays broken across reboots escalates to pool failover.
            if (
                self.share_last_accepted is not None
                and accepted > self.share_last_accepted
            ):
                self.share_stall_streak = 0
            self.share_last_accepted = accepted
            self.share_progress_at = now
            self.share_rejected_baseline = rejected
            return None
        if rejected is not None and (
            self.share_rejected_baseline is None
            or rejected < self.share_rejected_baseline
        ):
            self.share_rejected_baseline = rejected
        elapsed = max(0.0, now - self.share_progress_at)
        rejected_since = (
            rejected - self.share_rejected_baseline
            if rejected is not None and self.share_rejected_baseline is not None
            else 0.0
        )
        reject_storm = bool(
            elapsed >= 120.0
            and rejected_since >= self.policy.share_reject_storm_count
        )
        stall_threshold = float(self.policy.share_stall_seconds)
        pool_difficulty = _number(info.get("poolDifficulty"))
        if pool_difficulty is None:
            pool_difficulty = _number(info.get("stratumDiff"))
        if pool_difficulty and pool_difficulty > 0:
            # Twenty expected share intervals keeps false-trigger odds
            # negligible even on pools that assign a high share difficulty.
            expected_share_seconds = (
                pool_difficulty * 4294967296.0 / (hash_rate * 1e9)
            )
            stall_threshold = max(stall_threshold, 20.0 * expected_share_seconds)
        if not reject_storm and elapsed < stall_threshold:
            return None
        self.share_stall_streak += 1
        details = {
            "accepted_shares": accepted,
            "rejected_shares": rejected,
            "rejected_since_last_accept": rejected_since,
            "seconds_since_last_accept": elapsed,
            "stall_threshold_seconds": stall_threshold,
            "pool_difficulty": pool_difficulty,
            "hashrate": hash_rate,
            "consecutive_stalls": self.share_stall_streak,
        }
        self._reset_share_flow_watch()
        if reject_storm:
            message = (
                f"The pool rejected {int(rejected_since)} consecutive share(s) "
                f"with no accepted share for {elapsed:.0f}s while the miner is "
                "hashing normally; the stratum session is likely desynced."
            )
        else:
            message = (
                f"No share has been accepted for {elapsed:.0f}s while the miner "
                "is hashing normally; the stratum session or pool connection is "
                "likely dead."
            )
        return CrashSignal("share_stall", message, details=details)

    def consume_constraint_transitions(self) -> list[dict]:
        transitions = list(self._constraint_transitions)
        self._constraint_transitions.clear()
        return transitions

    def _emit_constraint_event(self, event: str, payload: dict) -> None:
        record = {"event": event, **dict(payload or {})}
        self._constraint_transitions.append(record)
        append_recovery_event(self.event_path, record)

    def _active_profiles(self, now: float) -> list[dict]:
        return [
            profile
            for profile in self.failed_profiles
            if float(profile.get("expires_at", 0) or 0) > now
        ]

    def _adaptive_profile_cap(
        self,
        profile: dict,
        now: float,
        *,
        adaptive_shadow: bool = False,
    ) -> int:
        failed_frequency = int(
            round(_number(profile.get("frequency_mhz")) or self.safe_frequency)
        )
        conservative_cap = max(
            self.safe_frequency,
            failed_frequency - int(profile.get("derate_step_mhz") or self.policy.derate_step_mhz),
        )
        if profile.get("legacy") or self.policy.policy_mode == "legacy" or (
            self.policy.policy_mode == "shadow" and not adaptive_shadow
        ):
            return conservative_cap
        containment_until = float(profile.get("containment_until", 0) or 0)
        if now < containment_until:
            return conservative_cap
        return max(
            conservative_cap,
            min(
                self.configured_max_frequency,
                int(profile.get("probation_max_frequency_mhz") or conservative_cap),
            ),
        )

    def _recompute_runtime_cap(self, now: float) -> int:
        if self.hold:
            return self.safe_frequency
        active_cap = self.configured_max_frequency
        for profile in self._active_profiles(now):
            active_cap = min(active_cap, self._adaptive_profile_cap(profile, now))
        return max(self.safe_frequency, active_cap)

    def effective_safe_point(self, now: float | None = None) -> tuple[int, int]:
        """Return the fixed recovery pair, never a fault-induced voltage boost.

        Regulator-off telemetry cannot distinguish undervoltage from a latched
        overcurrent shutdown. Raising voltage to recover it is unsafe; only the
        verified default/operator recovery pair may be retried within budget.
        """
        return self.safe_frequency, self.safe_voltage

    def _failure_policy(self, reason: str) -> dict:
        reason = str(reason or "unknown")
        if reason in {"regulator_off", "output_overcurrent", "power_fault", "hardware_fault"}:
            return {
                "kind": "output_overcurrent" if reason == "output_overcurrent" else "profile_electrical",
                "derate_step_mhz": self.policy.derate_step_mhz,
                "quarantine_seconds": self.policy.quarantine_seconds,
                "required_voltage_delta_mv": 0,
                "profile_radius_mhz": max(5, self.policy.probation_release_step_mhz),
            }
        if reason == "zero_hash":
            return {
                "kind": "profile_liveness",
                "derate_step_mhz": max(5, self.policy.derate_step_mhz // 2),
                "quarantine_seconds": min(
                    self.policy.quarantine_seconds,
                    self.policy.zero_hash_quarantine_seconds,
                ),
                "required_voltage_delta_mv": 0,
                "profile_radius_mhz": max(5, self.policy.probation_release_step_mhz),
            }
        if reason in {"unexpected_reset", "api_outage"}:
            return {
                "kind": "system_reset",
                "derate_step_mhz": self.policy.derate_step_mhz,
                "quarantine_seconds": min(
                    self.policy.quarantine_seconds,
                    self.policy.unexpected_reset_quarantine_seconds,
                ),
                "required_voltage_delta_mv": 0,
                "profile_radius_mhz": max(5, self.policy.probation_release_step_mhz),
            }
        if reason == "input_undervoltage":
            return {
                "kind": "external_power",
                "derate_step_mhz": self.policy.derate_step_mhz,
                "quarantine_seconds": min(
                    self.policy.quarantine_seconds,
                    self.policy.unexpected_reset_quarantine_seconds,
                ),
                "required_voltage_delta_mv": 0,
                "profile_radius_mhz": 0,
            }
        return {
            "kind": "profile_unknown",
            "derate_step_mhz": self.policy.derate_step_mhz,
            "quarantine_seconds": self.policy.quarantine_seconds,
            "required_voltage_delta_mv": 0,
            "profile_radius_mhz": max(5, self.policy.probation_release_step_mhz),
        }

    def authorize_candidate(
        self,
        frequency_mhz: int,
        voltage_mv: int,
        *,
        current_frequency_mhz: int | None = None,
        current_voltage_mv: int | None = None,
        source: str = "optimizer",
        now: float | None = None,
    ) -> CandidateAuthorization:
        """Authorize one requested point against every active recovery constraint."""
        now = time.time() if now is None else float(now)
        frequency = int(frequency_mhz)
        voltage = int(voltage_mv)
        current_frequency = (
            int(current_frequency_mhz)
            if current_frequency_mhz is not None
            else frequency
        )
        current_voltage = int(current_voltage_mv) if current_voltage_mv is not None else voltage
        upward = frequency > current_frequency or voltage > current_voltage
        exact_safe = (frequency, voltage) == self.effective_safe_point(now)
        electrical_constraints = [
            profile for profile in self._active_profiles(now)
            if profile.get("reason") in {"regulator_off", "output_overcurrent", "power_fault", "hardware_fault"}
        ]
        # A lower clock must not act as a loophole for a simultaneous VCORE boost.
        # Neither legacy nor shadow mode disables confirmed electrical containment.
        if upward and not exact_safe:
            containing = [
                profile for profile in electrical_constraints
                if now < float(profile.get("containment_until", 0) or 0)
            ]
            if containing:
                return CandidateAuthorization(
                    False, "electrical fault containment prohibits upward frequency or voltage changes",
                    self.policy.policy_mode, self.runtime_max_frequency,
                    constraint_ids=tuple(str(item.get("constraint_id", "")) for item in containing),
                )
            if self.output_current_policy is not None and (
                self.current_assessment is None or not self.current_assessment.valid
                or self.current_assessment.pressure
            ):
                return CandidateAuthorization(
                    False, "fresh regulator output-current headroom required for upward changes",
                    self.policy.policy_mode, self.runtime_max_frequency,
                )
        if not exact_safe and any(
            frequency >= int(profile.get("frequency_mhz") or 0)
            and voltage >= int(profile.get("voltage_mv") or 0)
            for profile in electrical_constraints
        ):
            return CandidateAuthorization(
                False, "failed electrical operating region remains quarantined",
                self.policy.policy_mode, self.runtime_max_frequency,
            )
        if source in {"crash_recovery", "persisted_recovery_state"}:
            return CandidateAuthorization(
                True,
                "authoritative recovery action",
                self.policy.policy_mode,
                self.runtime_max_frequency,
            )
        effective_safe_frequency, effective_safe_voltage = self.effective_safe_point(now)
        if self.hold and (
            frequency != effective_safe_frequency
            or voltage != effective_safe_voltage
        ):
            return CandidateAuthorization(
                False,
                (
                    f"{self.hold_reason}; recovery safe hold permits only "
                    f"{effective_safe_frequency}MHz/{effective_safe_voltage}mV"
                    if self.hold_reason
                    else "recovery safe hold permits only the effective safe profile"
                ),
                self.policy.policy_mode,
                effective_safe_frequency,
                effective_safe_voltage,
            )
        # Frequency-first safety derating must always remain possible. A lower
        # voltage at the same frequency still changes the electrical pairing and
        # therefore must pass regulator-pairing constraints below.
        if frequency < current_frequency:
            return CandidateAuthorization(
                True,
                "frequency-reducing safety action",
                self.policy.policy_mode,
                self.runtime_max_frequency,
            )

        active = self._active_profiles(now)
        adaptive_denials = []
        required_voltage = None
        constraint_ids = []
        for profile in active:
            constraint_id = str(profile.get("constraint_id") or profile.get("profile") or "constraint")
            constraint_ids.append(constraint_id)
            cap = self._adaptive_profile_cap(
                profile,
                now,
                adaptive_shadow=self.policy.policy_mode == "shadow",
            )
            if frequency > cap:
                adaptive_denials.append(
                    f"{constraint_id} limits probation to {cap}MHz"
                )
            if profile.get("legacy"):
                continue
            failed_frequency = int(profile.get("frequency_mhz") or 0)
            failed_voltage = int(profile.get("voltage_mv") or 0)
            radius = int(profile.get("profile_radius_mhz") or 0)
            voltage_delta = int(profile.get("required_voltage_delta_mv") or 0)
            if (
                voltage_delta > 0
                and abs(frequency - failed_frequency) <= radius
                and voltage < failed_voltage + voltage_delta
            ):
                required = failed_voltage + voltage_delta
                required_voltage = max(required_voltage or required, required)
                adaptive_denials.append(
                    f"{constraint_id} quarantines the failed voltage pairing near "
                    f"{failed_frequency}MHz; at least {required}mV is required"
                )

        adaptive_allowed = not adaptive_denials
        legacy_allowed = frequency <= self.runtime_max_frequency
        if self.policy.policy_mode == "shadow":
            return CandidateAuthorization(
                legacy_allowed,
                (
                    "legacy cap permits candidate; adaptive shadow also permits it"
                    if legacy_allowed and adaptive_allowed
                    else "; ".join(adaptive_denials)
                    if legacy_allowed
                    else f"legacy runtime cap is {self.runtime_max_frequency}MHz"
                ),
                "shadow",
                self.runtime_max_frequency,
                required_voltage,
                tuple(constraint_ids),
                shadow_allowed=adaptive_allowed,
            )
        allowed = legacy_allowed and (
            adaptive_allowed if self.policy.policy_mode == "adaptive" else True
        )
        reason = (
            "candidate is inside the active recovery envelope"
            if allowed
            else "; ".join(adaptive_denials)
            if adaptive_denials and self.policy.policy_mode == "adaptive"
            else f"recovery runtime cap is {self.runtime_max_frequency}MHz"
        )
        return CandidateAuthorization(
            allowed,
            reason,
            self.policy.policy_mode,
            self.runtime_max_frequency,
            required_voltage,
            tuple(constraint_ids),
        )

    def note_qualified_window(
        self,
        point_frequency_mhz: int,
        point_voltage_mv: int,
        *,
        eligible: bool,
        environment: dict | None = None,
        now: float | None = None,
    ) -> bool:
        """Advance adaptive probation only from complete qualified boundary windows."""
        now = time.time() if now is None else float(now)
        if self.policy.policy_mode not in {"adaptive", "shadow"} or self.hold:
            return False
        changed = False
        environment = environment if isinstance(environment, dict) else {}
        for profile in self._active_profiles(now):
            if profile.get("legacy") or now < float(profile.get("containment_until", 0) or 0):
                continue
            cap = self._adaptive_profile_cap(
                profile,
                now,
                adaptive_shadow=self.policy.policy_mode == "shadow",
            )
            if int(point_frequency_mhz) < cap:
                if int(profile.get("healthy_windows", 0) or 0):
                    profile["healthy_windows"] = 0
                    profile["last_evidence_rejection"] = (
                        f"point below current probation boundary ({cap}MHz)"
                    )
                    self._emit_constraint_event(
                        "recovery_evidence_sequence_reset",
                        {
                            "constraint_id": profile.get("constraint_id"),
                            "reason": profile["last_evidence_rejection"],
                            "point_frequency_mhz": int(point_frequency_mhz),
                        },
                    )
                    changed = True
                continue
            if not eligible:
                if int(profile.get("healthy_windows", 0) or 0):
                    profile["healthy_windows"] = 0
                    profile["last_evidence_rejection"] = "preflight failed"
                    self._emit_constraint_event(
                        "recovery_evidence_sequence_reset",
                        {
                            "constraint_id": profile.get("constraint_id"),
                            "reason": "preflight failed",
                            "point_frequency_mhz": int(point_frequency_mhz),
                        },
                    )
                    changed = True
                continue
            required_windows = self.policy.probation_healthy_windows
            failed_environment = profile.get("environment") or {}
            failed_outdoor = _number(failed_environment.get("temperature_c"))
            current_outdoor = _number(environment.get("temperature_c"))
            if (
                failed_outdoor is not None
                and current_outdoor is not None
                and current_outdoor
                < failed_outdoor - self.policy.environment_cooler_margin_c
            ):
                required_windows *= 2
                profile["environment_qualification"] = "cooler_than_failure"
            else:
                profile["environment_qualification"] = (
                    "comparable_or_warmer"
                    if failed_outdoor is not None and current_outdoor is not None
                    else "internal_telemetry_only"
                )
            profile["healthy_windows"] = int(profile.get("healthy_windows", 0) or 0) + 1
            profile["required_healthy_windows"] = required_windows
            profile["last_qualified_point"] = {
                "frequency_mhz": int(point_frequency_mhz),
                "voltage_mv": int(point_voltage_mv),
            }
            profile["last_environment"] = _json_safe(environment)
            self._emit_constraint_event(
                "recovery_evidence_window_accepted",
                {
                    "constraint_id": profile.get("constraint_id"),
                    "healthy_windows": profile["healthy_windows"],
                    "required_healthy_windows": required_windows,
                    "point": profile["last_qualified_point"],
                    "environment_qualification": profile.get("environment_qualification"),
                },
            )
            changed = True
            if profile["healthy_windows"] >= required_windows:
                old_cap = int(profile.get("probation_max_frequency_mhz") or cap)
                new_cap = min(
                    self.configured_max_frequency,
                    old_cap + self.policy.probation_release_step_mhz,
                )
                profile["probation_max_frequency_mhz"] = new_cap
                profile["healthy_windows"] = 0
                profile["stage"] = (
                    "localized" if new_cap >= self.configured_max_frequency else "probation"
                )
                self._emit_constraint_event(
                    "recovery_constraint_relaxed",
                    {
                        "constraint_id": profile.get("constraint_id"),
                        "previous_cap_mhz": old_cap,
                        "new_cap_mhz": new_cap,
                        "stage": profile["stage"],
                    },
                )
        if changed:
            self.runtime_max_frequency = self._recompute_runtime_cap(now)
            self._save(now)
        return changed

    def probation_windows_remaining(self, frequency_mhz: int, voltage_mv: int, *, now: float) -> int:
        """Report unfinished evidence at this exact binding cap, without granting credit."""
        if (self.policy.policy_mode != "adaptive" or not self.can_optimize(now)
                or frequency_mhz != self.runtime_max_frequency
                or frequency_mhz >= self.configured_max_frequency
                or not self.authorize_candidate(frequency_mhz, voltage_mv, now=now).allowed):
            return 0
        remaining = []
        for profile in self._active_profiles(now):
            if self._adaptive_profile_cap(profile, now) != frequency_mhz:
                continue
            healthy = int(profile.get("healthy_windows") or 0)
            required = int(profile.get("required_healthy_windows") or 0)
            if (profile.get("legacy") or profile.get("stage") != "probation"
                    or now < float(profile.get("containment_until") or 0)
                    or not 0 < healthy < required
                    or profile.get("last_qualified_point") != {
                        "frequency_mhz": frequency_mhz, "voltage_mv": voltage_mv,
                    }):
                return 0
            remaining.append(required - healthy)
        return max(remaining, default=0)

    def status_snapshot(self, now: float | None = None) -> dict:
        now = time.time() if now is None else float(now)
        effective_safe_frequency, effective_safe_voltage = self.effective_safe_point(now)
        profiles = []
        for profile in self._active_profiles(now):
            profiles.append(
                {
                    key: profile.get(key)
                    for key in (
                        "constraint_id",
                        "kind",
                        "reason",
                        "stage",
                        "frequency_mhz",
                        "voltage_mv",
                        "probation_max_frequency_mhz",
                        "containment_until",
                        "expires_at",
                        "healthy_windows",
                        "required_healthy_windows",
                        "required_voltage_delta_mv",
                        "environment_qualification",
                        "legacy",
                    )
                }
            )
        return {
            "state": self.state,
            "policy_mode": self.policy.policy_mode,
            "hold": self.hold,
            "hold_reason": self.hold_reason,
            "startup_release_allowed": self.startup_release_allowed,
            "runtime_max_frequency_mhz": self.runtime_max_frequency,
            "configured_max_frequency_mhz": self.configured_max_frequency,
            "configured_safe_frequency_mhz": self.safe_frequency,
            "configured_safe_voltage_mv": self.safe_voltage,
            "effective_safe_frequency_mhz": effective_safe_frequency,
            "effective_safe_voltage_mv": effective_safe_voltage,
            "cooldown_until_epoch": self.cooldown_until,
            "crash_count": self.crash_count,
            "crash_budget_reset_at_epoch": self.crash_budget_reset_at,
            "last_crash_at_epoch": self.last_crash_at,
            "constraints": profiles,
        }

    def refresh(self, now: float | None = None) -> bool:
        """Expire constraints and advance containment into evidence probation."""
        now = time.time() if now is None else now
        previous_profiles = len(self.failed_profiles)
        previous_cap = self.runtime_max_frequency
        previous_crashes = self.crash_count
        self.failed_profiles = [
            item
            for item in self.failed_profiles
            if float(item.get("expires_at", 0) or 0) > now
        ][-20:]
        stage_changed = False
        for profile in self.failed_profiles:
            if (
                not profile.get("legacy")
                and profile.get("stage") == "containment"
                and now >= float(profile.get("containment_until", 0) or 0)
            ):
                profile["stage"] = "probation"
                stage_changed = True
                self._emit_constraint_event(
                    "recovery_stage_changed",
                    {
                        "constraint_id": profile.get("constraint_id"),
                        "from": "containment",
                        "to": "probation",
                        "probation_max_frequency_mhz": profile.get(
                            "probation_max_frequency_mhz"
                        ),
                    },
                )
        self.crash_count = self._active_crash_budget_count(now)
        self.runtime_max_frequency = self._recompute_runtime_cap(now)
        changed = (
            len(self.failed_profiles) != previous_profiles
            or self.runtime_max_frequency != previous_cap
            or self.crash_count != previous_crashes
            or stage_changed
        )
        if changed:
            self._emit_constraint_event(
                "recovery_constraints_refreshed",
                {
                    "runtime_max_frequency_mhz": self.runtime_max_frequency,
                    "active_failed_profiles": len(self.failed_profiles),
                },
            )
            self._save(now)
        return changed

    def note_api_failure(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        if self.api_failure_count == 0:
            self.api_outage_started = now
        self.api_failure_count += 1
        return self.api_failure_count == self.policy.api_failure_threshold

    def note_api_success(self, info: dict, now: float | None = None) -> ReconnectStatus:
        now = time.time() if now is None else now
        failures = self.api_failure_count
        had_outage = failures > 0
        outage_seconds = (
            max(0.0, now - self.api_outage_started)
            if had_outage and self.api_outage_started is not None
            else 0.0
        )
        uptime = _number(info.get("uptimeSeconds")) if isinstance(info, dict) else None
        rebooted = bool(
            uptime is not None
            and self.last_uptime is not None
            and uptime + 10.0 < self.last_uptime
        )
        reset_reason = str(info.get("resetReason") or "") if isinstance(info, dict) else ""
        self.api_failure_count = 0
        self.api_outage_started = None
        if uptime is not None:
            self.last_uptime = uptime
        if reset_reason:
            self.last_reset_reason = reset_reason
        return ReconnectStatus(had_outage, outage_seconds, rebooted, failures)

    def inspect(
        self,
        info: dict,
        expected_hashrate: float,
        configured_voltage: float,
        detection_allowed: bool,
        now: float | None = None,
    ) -> CrashSignal | None:
        """Classify fast crash signatures from one telemetry response."""
        if not isinstance(info, dict):
            return None
        now = time.time() if now is None else now

        resolved = resolve_output_current_policy(info, {
            "regulator_current_warning_a": self.policy.regulator_current_warning_a,
            "regulator_current_hard_limit_a": self.policy.regulator_current_hard_limit_a,
        })
        if resolved is not None:
            previous = self.output_current_policy
            self.output_current_policy = OutputCurrentPolicy(
                warning_a=min(resolved.warning_a, previous.warning_a) if previous else resolved.warning_a,
                hard_limit_a=min(resolved.hard_limit_a, previous.hard_limit_a) if previous else resolved.hard_limit_a,
            )
        elif (
            (info.get("ASICModel") or info.get("asicModel"))
            and (info.get("boardVersion") or info.get("board"))
            and (info.get("version") or info.get("axeOSVersion"))
        ):
            # A caller must independently reject device-identity changes. Do not
            # reinterpret an explicitly different board's current using Gamma units.
            self.output_current_policy = None
            self.current_assessment = None
        if self.output_current_policy is not None:
            self.current_assessment = assess_output_current(info, self.output_current_policy)
            if self.current_assessment.hard_fault:
                return CrashSignal(
                    "output_overcurrent", "; ".join(self.current_assessment.reasons),
                    restart_recommended=False, manual_hold=True,
                    details={"output_current_a": self.current_assessment.current_a,
                             "hard_limit_a": self.output_current_policy.hard_limit_a},
                )

        if not self.policy.enabled:
            return None

        power_fault = _firmware_fault(info, "power_fault", "powerFault")
        if power_fault:
            return CrashSignal(
                "output_overcurrent" if _overcurrent_fault(power_fault) else "power_fault",
                f"Voltage regulator reported a power fault: {power_fault}",
                restart_recommended=False,
                manual_hold=True,
                details={"fault": power_fault},
            )

        hardware_fault = _firmware_fault(info, "hardware_fault", "hardwareFault", "asicFault")
        if hardware_fault:
            return CrashSignal(
                "hardware_fault",
                f"Firmware reported a hardware fault: {hardware_fault}",
                restart_recommended=False,
                manual_hold=True,
                details={"fault": hardware_fault},
            )

        if bool(info.get("miningPaused", False)):
            return CrashSignal(
                "mining_paused",
                "Mining is paused; automatic voltage/frequency recovery is suspended.",
                restart_recommended=False,
                manual_hold=True,
            )

        if not detection_allowed:
            self._clear_zero_hash_watch(info, now, "detection_suspended")
            self._reset_share_flow_watch()
            self.fan_stall_since = None
            return None

        hash_rate = _number(info.get("hashRate"))
        power = _number(info.get("power"))
        actual_voltage = _number(info.get("coreVoltageActual"))
        expected = max(0.0, float(expected_hashrate or 0.0))

        # A configured core with near-zero measured VCORE, zero hash, and idle-like
        # power is the characteristic Gamma/TPS546 regulator-off signature.
        regulator_off = bool(
            configured_voltage
            and actual_voltage is not None
            and actual_voltage <= max(50.0, float(configured_voltage) * 0.25)
            and hash_rate is not None
            and hash_rate <= 1.0
            and (power is None or power <= 10.0)
        )
        if regulator_off:
            return CrashSignal(
                "regulator_off",
                "ASIC core voltage is near zero while the miner is configured to hash.",
                details={"core_voltage_actual": actual_voltage, "power": power, "hashrate": hash_rate},
            )

        fan_rpm = _number(info.get("fanrpm"))
        fan_pct = _number(info.get("fanspeed"))
        asic_temp = _number(info.get("temp"))
        fan_stalled = bool(
            self.policy.fan_telemetry_enabled
            and fan_rpm is not None
            and fan_rpm <= 0
            and fan_pct is not None
            and fan_pct >= 20.0
            and asic_temp is not None
            and asic_temp >= 40.0
        )
        if fan_stalled:
            if self.fan_stall_since is None:
                self.fan_stall_since = now
            elif now - self.fan_stall_since >= min(30, self.policy.zero_hash_seconds):
                return CrashSignal(
                    "fan_stall",
                    "Fan command is active but reported fan RPM remains zero.",
                    restart_recommended=False,
                    manual_hold=True,
                    details={"fan_speed_pct": fan_pct, "fan_rpm": fan_rpm, "temp": asic_temp},
                )
        else:
            self.fan_stall_since = None

        zero_hash = bool(expected > 0 and hash_rate is not None and hash_rate <= 1.0)
        if zero_hash:
            if self.zero_hash_since is None:
                self._start_zero_hash_watch(info, expected, now)
            else:
                accepted = _accepted_share_count(info)
                if (
                    accepted is not None
                    and self.zero_hash_started_accepted is not None
                    and accepted > self.zero_hash_started_accepted
                ):
                    # A newly accepted share is definitive mining liveness even
                    # when axeOS emits a volatile zero in its instantaneous
                    # hashrate field.  Do not classify that telemetry artifact as
                    # a crash; the caller still excludes the raw zero from tuning
                    # evidence for this poll.
                    self._clear_zero_hash_watch(
                        info,
                        now,
                        "accepted_share_progress",
                    )
                    return None
            if (
                self.zero_hash_since is not None
                and now - self.zero_hash_since >= self.policy.zero_hash_seconds
            ):
                voltage_mv = input_voltage_mv(info)
                if voltage_mv is not None and voltage_mv < self.policy.min_input_voltage_mv:
                    return CrashSignal(
                        "input_undervoltage",
                        f"Hashrate is zero and input voltage is low ({voltage_mv:.0f} mV).",
                        details={"input_voltage_mv": voltage_mv, "hashrate": hash_rate},
                    )
                return CrashSignal(
                    "zero_hash",
                    f"Hashrate remained at zero for {self.policy.zero_hash_seconds} seconds.",
                    details={
                        "hashrate": hash_rate,
                        "power": power,
                        "actual_voltage": actual_voltage,
                        "baseline_accepted_shares": self.zero_hash_started_accepted,
                        "accepted_shares": _accepted_share_count(info),
                    },
                )
        else:
            self._clear_zero_hash_watch(
                info,
                now,
                "instantaneous_hash_recovered",
            )
            share_signal = self._inspect_share_flow(info, hash_rate, now)
            if share_signal is not None:
                return share_signal
        return None

    def record_crash(
        self,
        signal: CrashSignal,
        failed_frequency: float,
        failed_voltage: float,
        telemetry: dict,
        environment: dict | None = None,
        now: float | None = None,
    ) -> None:
        now = time.time() if now is None else now
        failed_frequency = int(round(float(failed_frequency)))
        failed_voltage = int(round(float(failed_voltage)))
        failure_policy = self._failure_policy(signal.reason)
        cutoff = now - self.policy.recurrence_window_seconds
        self.failure_history = [
            item
            for item in self.failure_history
            if float(item.get("timestamp", 0) or 0) >= cutoff
        ][-50:]
        related = [
            item
            for item in self.failure_history
            if str(item.get("kind")) == failure_policy["kind"]
            and abs(int(item.get("frequency_mhz", 0)) - failed_frequency)
            <= max(self.policy.derate_step_mhz, 25)
        ]
        recurrence_count = len(related) + 1
        history_entry = {
            "timestamp": now,
            "kind": failure_policy["kind"],
            "reason": signal.reason,
            "frequency_mhz": failed_frequency,
            "voltage_mv": failed_voltage,
        }
        self.failure_history.append(history_entry)
        self.crash_count += 1
        self.last_crash_at = max(self.last_crash_at, now)
        derated_cap = max(
            self.safe_frequency,
            failed_frequency - int(failure_policy["derate_step_mhz"]),
        )
        containment_seconds = (
            self.policy.escalation_containment_seconds
            if recurrence_count >= 2
            else self.policy.cooldown_seconds
        )
        containment_until = now + containment_seconds
        self.cooldown_until = max(self.cooldown_until, containment_until)
        constraint_id = (
            f"{int(now * 1000)}-{signal.reason}-{failed_frequency}-{failed_voltage}"
        )
        profile = {
            "timestamp": now,
            "profile": _profile_key(failed_frequency, failed_voltage),
            "constraint_id": constraint_id,
            "kind": failure_policy["kind"],
            "stage": "containment",
            "frequency_mhz": failed_frequency,
            "voltage_mv": failed_voltage,
            "reason": signal.reason,
            "expires_at": now
            + max(
                int(failure_policy["quarantine_seconds"]),
                int(containment_seconds),
            ),
            "containment_until": containment_until,
            "probation_max_frequency_mhz": derated_cap,
            "derate_step_mhz": int(failure_policy["derate_step_mhz"]),
            "required_voltage_delta_mv": int(
                failure_policy["required_voltage_delta_mv"]
            ),
            "profile_radius_mhz": int(failure_policy["profile_radius_mhz"]),
            "healthy_windows": 0,
            "required_healthy_windows": self.policy.probation_healthy_windows,
            "recurrence_count": recurrence_count,
            "environment": _json_safe(environment or {}),
            "legacy": self.policy.policy_mode == "legacy",
        }
        self.failed_profiles.append(profile)
        self.failed_profiles = [
            item for item in self.failed_profiles
            if float(item.get("expires_at", 0)) > now
        ][-20:]
        self.runtime_max_frequency = self._recompute_runtime_cap(now)
        append_recovery_event(
            self.event_path,
            {
                "event": "crash_detected",
                "reason": signal.reason,
                "message": signal.message,
                "failed_profile": profile,
                "runtime_max_frequency_mhz": self.runtime_max_frequency,
                "telemetry": safe_telemetry_snapshot(telemetry),
                "environment": _json_safe(environment or {}),
            },
        )
        self._emit_constraint_event(
            "recovery_constraint_created",
            {
                "constraint": profile,
                "runtime_max_frequency_mhz": self.runtime_max_frequency,
            },
        )
        self._save(now)

    def restart_allowed(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        self._prune_restarts(now)
        return len(self.restart_timestamps) < self.policy.max_restarts

    def record_restart(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self._prune_restarts(now)
        self.restart_timestamps.append(now)
        append_recovery_event(
            self.event_path,
            {"event": "restart_requested", "restart_count_in_window": len(self.restart_timestamps)},
        )
        self._save(now)

    def mark_success(self, telemetry: dict, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self.hold = self.crash_count >= self.policy.max_crashes
        self.hold_reason = (
            f"Crash budget exhausted ({self.crash_count}/{self.policy.max_crashes}); "
            "holding the safe recovery profile."
            if self.hold
            else ""
        )
        self.startup_release_allowed = self.hold
        self.latched_fault_restart_at = None
        append_recovery_event(
            self.event_path,
            {
                "event": "recovery_verified",
                "state": self.state,
                "runtime_max_frequency_mhz": self.runtime_max_frequency,
                "telemetry": safe_telemetry_snapshot(telemetry),
            },
        )
        self.zero_hash_since = None
        self.zero_hash_started_accepted = None
        self._reset_share_flow_watch()
        self.fan_stall_since = None
        self._save(now)

    def mark_failed(
        self,
        reason: str,
        telemetry: dict | None = None,
        now: float | None = None,
        *,
        startup_release_allowed: bool = True,
    ) -> None:
        now = time.time() if now is None else now
        self.hold = True
        self.hold_reason = reason
        self.startup_release_allowed = bool(startup_release_allowed)
        append_recovery_event(
            self.event_path,
            {
                "event": "recovery_failed",
                "reason": reason,
                "telemetry": safe_telemetry_snapshot(telemetry or {}),
            },
        )
        self._save(now)

    def classify_repeat_fault(
        self,
        signal: CrashSignal | None,
        current_frequency,
        current_voltage,
        now: float | None = None,
    ) -> str:
        """Classify a manual-hold fault that the firmware is still reporting.

        Returns ``"new"`` when the signal must be handled as a fresh crash,
        ``"latched"`` when the same fault persists at the effective safe point
        and no clearing restart has been issued yet, and ``"held"`` when it
        persists after that restart.  A regulator fault latches until the board
        reboots, so re-recording it on every poll would inflate the crash count
        and cooldown without changing anything.
        """
        if signal is None or not signal.manual_hold or not self.hold:
            return "new"
        if str(self.hold_reason or "") != str(signal.message or ""):
            return "new"
        safe_frequency, safe_voltage = self.effective_safe_point()
        try:
            at_safe_point = (
                int(round(float(current_frequency))) == int(safe_frequency)
                and int(round(float(current_voltage))) == int(safe_voltage)
            )
        except (TypeError, ValueError):
            return "new"
        if not at_safe_point:
            return "new"
        return "held" if self.latched_fault_restart_at is not None else "latched"

    def note_latched_fault_restart(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self.latched_fault_restart_at = now
        append_recovery_event(
            self.event_path,
            {
                "event": "latched_fault_restart",
                "hold_reason": self.hold_reason,
                "crash_count": self.crash_count,
            },
        )
        self._save(now)

    def mark_manual_hold(self, reason: str, telemetry: dict, now: float | None = None) -> None:
        self.mark_failed(
            reason,
            telemetry,
            now,
            startup_release_allowed=False,
        )

    @staticmethod
    def _legacy_hold_allows_startup_release(reason: str) -> bool:
        """Infer retry authorization for state written before the flag existed."""
        normalized = str(reason or "").strip().lower()
        return (
            "restart budget exhausted" in normalized
            or "crash budget exhausted" in normalized
            or "safe recovery profile could not be applied" in normalized
            or "recovery verification" in normalized
        )

    def release_automatic_startup_hold(
        self,
        reason: str = "headless controller process restarted",
        now: float | None = None,
    ) -> bool:
        """Release an automatic hold while retaining learned safety evidence.

        This is intentionally narrower than :meth:`clear`: failed-profile
        constraints, cooldown, failure history, and the last-crash authorization
        boundary remain intact. Only automatic retry budgets and the lockout are
        reset so a fresh controller process can make one guarded attempt.
        """
        if not self.hold or not self.startup_release_allowed:
            return False

        now = time.time() if now is None else float(now)
        previous = {
            "state": self.state,
            "crash_count": self.crash_count,
            "restart_count_in_window": len(self.restart_timestamps),
            "runtime_max_frequency_mhz": self.runtime_max_frequency,
            "hold_reason": self.hold_reason,
        }
        self.hold = False
        self.hold_reason = ""
        self.startup_release_allowed = False
        self.crash_count = 0
        self.latched_fault_restart_at = None
        self.crash_budget_reset_at = now
        self.restart_timestamps.clear()
        self.zero_hash_since = None
        self.zero_hash_started_accepted = None
        self.zero_hash_recent_starts.clear()
        self._zero_hash_transitions.clear()
        self._reset_share_flow_watch()
        self.share_stall_streak = 0
        self.fan_stall_since = None
        self.api_failure_count = 0
        self.api_outage_started = None
        self.runtime_max_frequency = self._recompute_runtime_cap(now)
        append_recovery_event(
            self.event_path,
            {
                "event": "recovery_startup_lockout_released",
                "reason": reason,
                "previous": previous,
                "preserved_failed_profile_count": len(self._active_profiles(now)),
                "preserved_cooldown_until": self.cooldown_until,
                "preserved_last_crash_at": self.last_crash_at,
                "runtime_max_frequency_mhz": self.runtime_max_frequency,
            },
        )
        return self._save(now)

    def clear(self, reason: str = "operator reset", now: float | None = None) -> bool:
        """Explicitly clear persisted lockout/quarantine after operator review."""
        now = time.time() if now is None else now
        previous = {
            "state": self.state,
            "crash_count": self.crash_count,
            "runtime_max_frequency_mhz": self.runtime_max_frequency,
            "hold_reason": self.hold_reason,
        }
        self.runtime_max_frequency = self.configured_max_frequency
        self.cooldown_until = 0.0
        self.crash_count = 0
        self.latched_fault_restart_at = None
        self.crash_budget_reset_at = 0.0
        self.last_crash_at = 0.0
        self.failed_profiles = []
        self.failure_history = []
        self._constraint_transitions.clear()
        self.restart_timestamps.clear()
        self.zero_hash_since = None
        self.zero_hash_started_accepted = None
        self.zero_hash_recent_starts.clear()
        self._zero_hash_transitions.clear()
        self._reset_share_flow_watch()
        self.share_stall_streak = 0
        self.fan_stall_since = None
        self.api_failure_count = 0
        self.api_outage_started = None
        self.hold = False
        self.hold_reason = ""
        self.startup_release_allowed = False
        append_recovery_event(
            self.event_path,
            {
                "event": "recovery_state_cleared",
                "reason": reason,
                "previous": previous,
            },
        )
        return self._save(now)

    def _prune_restarts(self, now: float) -> None:
        cutoff = now - self.policy.restart_window_seconds
        while self.restart_timestamps and self.restart_timestamps[0] < cutoff:
            self.restart_timestamps.popleft()

    def _state_payload(self, now: float) -> dict:
        self._prune_restarts(now)
        return {
            "version": RECOVERY_STATE_VERSION,
            "updated_at": now,
            "safe_frequency_mhz": self.safe_frequency,
            "safe_voltage_mv": self.safe_voltage,
            "runtime_max_frequency_mhz": self.runtime_max_frequency,
            "cooldown_until": self.cooldown_until,
            "crash_count": self.crash_count,
            "crash_budget_reset_at": self.crash_budget_reset_at,
            "last_crash_at": self.last_crash_at,
            "failed_profiles": self.failed_profiles,
            "failure_history": self.failure_history,
            "restart_timestamps": list(self.restart_timestamps),
            "last_state": self.state,
            "hold_reason": self.hold_reason,
            "startup_release_allowed": self.startup_release_allowed,
        }

    def _save(self, now: float | None = None) -> bool:
        if not self.state_path:
            return True
        now = time.time() if now is None else now
        parent = os.path.dirname(self.state_path)
        payload = self._state_payload(now)
        tmp_path = None
        try:
            if parent:
                os.makedirs(parent, exist_ok=True)
            with _state_lock:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=parent or None,
                    prefix=f".{os.path.basename(self.state_path)}.",
                    suffix=".tmp",
                    delete=False,
                ) as handle:
                    tmp_path = handle.name
                    json.dump(
                        _json_safe(payload),
                        handle,
                        indent=2,
                        sort_keys=True,
                        allow_nan=False,
                    )
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, self.state_path)
                tmp_path = None
            return True
        except (OSError, TypeError, ValueError):
            return False
        finally:
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def _load(self, now: float) -> None:
        if not self.state_path or not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            version = int(payload.get("version", 0) or 0)
            if version not in {1, RECOVERY_STATE_VERSION}:
                return
            # Load the durable crash marker even when the rolling recovery
            # quarantine itself is too old to restore.  This prevents a week-old
            # commissioning receipt from becoming valid again merely because a
            # one-day failed-profile quarantine expired while the controller was
            # offline.
            self.last_crash_at = max(
                0.0, float(payload.get("last_crash_at", 0) or 0)
            )
            updated_at = float(payload.get("updated_at", 0) or 0)
            persisted_hold = payload.get("last_state") == "safe_hold"
            unexpired_payload_profiles = [
                item
                for item in payload.get("failed_profiles", [])
                if isinstance(item, dict)
                and float(item.get("expires_at", 0) or 0) > now
            ][-20:]
            if updated_at <= 0 or (
                not persisted_hold
                and not unexpired_payload_profiles
                and now - updated_at > self.policy.quarantine_seconds
            ):
                return
            saved_cap = int(
                payload.get(
                    "runtime_max_frequency_mhz", self.configured_max_frequency
                )
            )
            saved_cap = min(
                self.configured_max_frequency,
                max(self.safe_frequency, saved_cap),
            )
            self.cooldown_until = max(0.0, float(payload.get("cooldown_until", 0) or 0))
            self.crash_count = max(0, int(payload.get("crash_count", 0) or 0))
            self.crash_budget_reset_at = max(
                0.0,
                float(payload.get("crash_budget_reset_at", 0) or 0),
            )
            loaded_profiles = unexpired_payload_profiles
            self.failed_profiles = []
            for index, item in enumerate(loaded_profiles):
                profile = dict(item)
                failed_frequency = int(
                    round(_number(profile.get("frequency_mhz")) or self.safe_frequency)
                )
                failed_voltage = int(
                    round(_number(profile.get("voltage_mv")) or self.safe_voltage)
                )
                derate = int(
                    _number(profile.get("derate_step_mhz"))
                    or self.policy.derate_step_mhz
                )
                conservative_cap = max(
                    self.safe_frequency,
                    min(saved_cap, failed_frequency - derate),
                )
                # Version 1 encoded only a global cap.  Treat it as a legacy
                # constraint until its original expiry so a software upgrade
                # cannot silently release a live safety boundary.
                legacy = version == 1 or not profile.get("constraint_id")
                profile.update(
                    {
                        "constraint_id": str(
                            profile.get("constraint_id")
                            or f"legacy-{int(float(profile.get('timestamp', 0) or 0) * 1000)}-{index}"
                        ),
                        "kind": str(
                            profile.get("kind") or "legacy_frequency_cap"
                        ),
                        "stage": str(
                            profile.get("stage") or "legacy_quarantine"
                        ),
                        "frequency_mhz": failed_frequency,
                        "voltage_mv": failed_voltage,
                        "containment_until": float(
                            profile.get("containment_until")
                            or profile.get("cooldown_until")
                            or self.cooldown_until
                        ),
                        "probation_max_frequency_mhz": int(
                            _number(profile.get("probation_max_frequency_mhz"))
                            or conservative_cap
                        ),
                        "derate_step_mhz": derate,
                        "required_voltage_delta_mv": int(
                            _number(profile.get("required_voltage_delta_mv")) or 0
                        ),
                        "profile_radius_mhz": int(
                            _number(profile.get("profile_radius_mhz")) or 0
                        ),
                        "healthy_windows": int(
                            _number(profile.get("healthy_windows")) or 0
                        ),
                        "required_healthy_windows": int(
                            _number(profile.get("required_healthy_windows"))
                            or self.policy.probation_healthy_windows
                        ),
                        "legacy": bool(profile.get("legacy", legacy)),
                    }
                )
                if profile.get("reason") in {"regulator_off", "output_overcurrent", "power_fault", "hardware_fault"}:
                    # Old versions prescribed an automatic +25 mV alternate
                    # following regulator-off. Preserve quarantine, not that unsafe
                    # prescription, when loading existing state.
                    profile["required_voltage_delta_mv"] = 0
                self.failed_profiles.append(profile)
            self.failure_history = [
                item
                for item in payload.get("failure_history", [])
                if isinstance(item, dict)
                and float(item.get("timestamp", 0) or 0)
                >= now - self.policy.recurrence_window_seconds
            ][-50:]
            if not persisted_hold:
                self.crash_count = self._active_crash_budget_count(now)
            restart_values = []
            for value in payload.get("restart_timestamps", []):
                numeric = _number(value)
                if numeric is not None:
                    restart_values.append(numeric)
            self.restart_timestamps = deque(sorted(restart_values))
            self._prune_restarts(now)
            if persisted_hold:
                self.hold = True
                self.hold_reason = str(
                    payload.get("hold_reason")
                    or "A previous recovery entered safe hold; review is required."
                )
                persisted_release_allowed = payload.get(
                    "startup_release_allowed"
                )
                self.startup_release_allowed = (
                    bool(persisted_release_allowed)
                    if isinstance(persisted_release_allowed, bool)
                    else self._legacy_hold_allows_startup_release(
                        self.hold_reason
                    )
                )
            computed_cap = self._recompute_runtime_cap(now)
            # The persisted cap is authoritative during migration and may be
            # more conservative than what can be reconstructed from old data.
            self.runtime_max_frequency = min(saved_cap, computed_cap)
            if version == 1:
                self._emit_constraint_event(
                    "recovery_state_migrated",
                    {
                        "from_version": 1,
                        "to_version": RECOVERY_STATE_VERSION,
                        "runtime_max_frequency_mhz": self.runtime_max_frequency,
                        "active_constraints": len(self.failed_profiles),
                        "policy": "preserve_legacy_cap_until_original_expiry",
                    },
                )
                self._save(now)
        except (OSError, ValueError, TypeError):
            # Recovery metadata must never prevent the tuner from starting.  A bad
            # file is ignored and will be replaced after the next recovery event.
            return


def evaluate_recovery_health(
    info: dict,
    expected_hashrate: float,
    recovery_frequency: float,
    recovery_voltage: float,
    policy: RecoveryPolicy,
    output_current_policy: OutputCurrentPolicy | None = None,
) -> tuple[bool, list[str]]:
    """Return whether one telemetry poll is healthy enough for verification."""
    reasons = []
    if not isinstance(info, dict):
        return False, ["telemetry unavailable"]

    power_fault = _firmware_fault(info, "power_fault", "powerFault")
    hardware_fault = _firmware_fault(info, "hardware_fault", "hardwareFault", "asicFault")
    if power_fault:
        reasons.append(f"power fault: {power_fault}")
    if hardware_fault:
        reasons.append(f"hardware fault: {hardware_fault}")
    if bool(info.get("miningPaused", False)):
        reasons.append("mining paused")

    current_policy = output_current_policy or resolve_output_current_policy(info, {
        "regulator_current_warning_a": policy.regulator_current_warning_a,
        "regulator_current_hard_limit_a": policy.regulator_current_hard_limit_a,
    })
    if current_policy is not None:
        current = assess_output_current(info, current_policy)
        if not current.valid or current.pressure:
            reasons.extend(current.reasons)

    actual_voltage = _number(info.get("coreVoltageActual"))
    if actual_voltage is None:
        reasons.append("actual core voltage unavailable")
    elif recovery_voltage:
        if actual_voltage < float(recovery_voltage) * 0.75:
            reasons.append(f"actual core voltage low ({actual_voltage:.0f} mV)")
        elif actual_voltage > float(recovery_voltage) * 1.15:
            reasons.append(f"actual core voltage unexpectedly high ({actual_voltage:.0f} mV)")

    actual_frequency = _number(info.get("actualFrequency"))
    if actual_frequency is None:
        actual_frequency = _number(info.get("frequency"))
    if actual_frequency is not None and recovery_frequency:
        if actual_frequency < float(recovery_frequency) * 0.85:
            reasons.append(f"actual frequency low ({actual_frequency:.0f} MHz)")
        elif actual_frequency > float(recovery_frequency) * 1.15:
            reasons.append(f"actual frequency unexpectedly high ({actual_frequency:.0f} MHz)")

    voltage_mv = input_voltage_mv(info)
    if voltage_mv is None:
        reasons.append("input voltage unavailable")
    elif voltage_mv < policy.min_input_voltage_mv:
        reasons.append(f"input voltage low ({voltage_mv:.0f} mV)")

    fan_rpm = _number(info.get("fanrpm"))
    temp = _number(info.get("temp"))
    if policy.fan_telemetry_enabled:
        if fan_rpm is None:
            reasons.append("fan RPM unavailable")
        elif fan_rpm <= 0 and (temp is None or temp >= 40.0):
            reasons.append("fan RPM is zero")

    # Moving averages remain high after a latched power shutdown and must never
    # stand in for fresh hashing evidence during recovery qualification.
    observed_hash = _number(info.get("hashRate"))
    required_hash = max(1.0, float(expected_hashrate or 0.0) * policy.min_hashrate_ratio)
    if observed_hash is None or observed_hash < required_hash:
        value_text = "unavailable" if observed_hash is None else f"{observed_hash:.0f} GH/s"
        reasons.append(f"hashrate {value_text} below {required_hash:.0f} GH/s")

    monitor = info.get("hashrateMonitor")
    if monitor is not None:
        asics = monitor.get("asics") if isinstance(monitor, dict) else None
        if not isinstance(asics, list) or not asics:
            reasons.append("ASIC domain telemetry unavailable")
        else:
            for asic in asics:
                domains = asic.get("domains") if isinstance(asic, dict) else None
                if not isinstance(domains, list) or not domains or any(
                    _number(value) is None or _number(value) <= 0 for value in domains
                ):
                    reasons.append("ASIC domains are unavailable or not all hashing")
                    break

    return not reasons, reasons
