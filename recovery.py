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


RECOVERY_STATE_VERSION = 1
_state_lock = threading.Lock()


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
        "hardware_fault",
        "resetReason",
        "miningPaused",
        "uptimeSeconds",
        "sharesAccepted",
        "sharesRejected",
    )
    return {key: info.get(key) for key in keys if key in info}


@dataclass(frozen=True)
class RecoveryPolicy:
    enabled: bool = True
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

    @classmethod
    def from_config(cls, config: dict) -> "RecoveryPolicy":
        config = config if isinstance(config, dict) else {}
        return cls(
            enabled=bool(config.get("crash_recovery_enabled", True)),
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
    ):
        self.policy = policy
        self.configured_max_frequency = int(configured_max_frequency)
        self.safe_frequency = int(safe_frequency)
        self.safe_voltage = int(safe_voltage)
        self.state_path = state_path
        self.event_path = event_path
        self.runtime_max_frequency = int(configured_max_frequency)
        self.cooldown_until = 0.0
        self.crash_count = 0
        self.failed_profiles = []
        self.restart_timestamps = deque()
        self.zero_hash_since = None
        self.fan_stall_since = None
        self.api_failure_count = 0
        self.api_outage_started = None
        self.last_uptime = None
        self.last_reset_reason = None
        self.hold = False
        self.hold_reason = ""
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
        return not self.hold and now >= self.cooldown_until

    def update_policy(self, policy: RecoveryPolicy) -> None:
        self.policy = policy

    def refresh(self, now: float | None = None) -> bool:
        """Expire old failed profiles and lift their caps during a long-running process."""
        now = time.time() if now is None else now
        previous_profiles = len(self.failed_profiles)
        previous_cap = self.runtime_max_frequency
        previous_crashes = self.crash_count
        self.failed_profiles = [
            item
            for item in self.failed_profiles
            if float(item.get("expires_at", 0) or 0) > now
        ][-20:]
        if not self.hold:
            self.crash_count = len(self.failed_profiles)
            active_cap = self.configured_max_frequency
            for profile in self.failed_profiles:
                frequency = _number(profile.get("frequency_mhz"))
                if frequency is not None:
                    active_cap = min(
                        active_cap,
                        max(
                            self.safe_frequency,
                            int(round(frequency)) - self.policy.derate_step_mhz,
                        ),
                    )
            self.runtime_max_frequency = active_cap
        changed = (
            len(self.failed_profiles) != previous_profiles
            or self.runtime_max_frequency != previous_cap
            or self.crash_count != previous_crashes
        )
        if changed:
            append_recovery_event(
                self.event_path,
                {
                    "event": "recovery_quarantine_expired",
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
        if not self.policy.enabled or not isinstance(info, dict):
            return None
        now = time.time() if now is None else now

        power_fault = _truthy_fault(info.get("power_fault"))
        if power_fault:
            return CrashSignal(
                "power_fault",
                f"Voltage regulator reported a power fault: {power_fault}",
                details={"fault": power_fault},
            )

        hardware_fault = _truthy_fault(info.get("hardware_fault"))
        if hardware_fault:
            return CrashSignal(
                "hardware_fault",
                f"Firmware reported a hardware fault: {hardware_fault}",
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
            self.zero_hash_since = None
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
            fan_rpm is not None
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
                self.zero_hash_since = now
            elif now - self.zero_hash_since >= self.policy.zero_hash_seconds:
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
                    details={"hashrate": hash_rate, "power": power, "actual_voltage": actual_voltage},
                )
        else:
            self.zero_hash_since = None
        return None

    def record_crash(
        self,
        signal: CrashSignal,
        failed_frequency: float,
        failed_voltage: float,
        telemetry: dict,
        now: float | None = None,
    ) -> None:
        now = time.time() if now is None else now
        self.crash_count += 1
        derated_cap = max(
            self.safe_frequency,
            int(round(float(failed_frequency))) - self.policy.derate_step_mhz,
        )
        self.runtime_max_frequency = min(self.runtime_max_frequency, derated_cap)
        self.cooldown_until = max(self.cooldown_until, now + self.policy.cooldown_seconds)
        profile = {
            "timestamp": now,
            "profile": _profile_key(failed_frequency, failed_voltage),
            "frequency_mhz": int(round(float(failed_frequency))),
            "voltage_mv": int(round(float(failed_voltage))),
            "reason": signal.reason,
            "expires_at": now + self.policy.quarantine_seconds,
        }
        self.failed_profiles.append(profile)
        self.failed_profiles = [
            item for item in self.failed_profiles
            if float(item.get("expires_at", 0)) > now
        ][-20:]
        append_recovery_event(
            self.event_path,
            {
                "event": "crash_detected",
                "reason": signal.reason,
                "message": signal.message,
                "failed_profile": profile,
                "runtime_max_frequency_mhz": self.runtime_max_frequency,
                "telemetry": safe_telemetry_snapshot(telemetry),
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
        self.fan_stall_since = None
        self._save(now)

    def mark_failed(self, reason: str, telemetry: dict | None = None, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self.hold = True
        self.hold_reason = reason
        append_recovery_event(
            self.event_path,
            {
                "event": "recovery_failed",
                "reason": reason,
                "telemetry": safe_telemetry_snapshot(telemetry or {}),
            },
        )
        self._save(now)

    def mark_manual_hold(self, reason: str, telemetry: dict, now: float | None = None) -> None:
        self.mark_failed(reason, telemetry, now)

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
        self.failed_profiles = []
        self.restart_timestamps.clear()
        self.zero_hash_since = None
        self.fan_stall_since = None
        self.api_failure_count = 0
        self.api_outage_started = None
        self.hold = False
        self.hold_reason = ""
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
            "failed_profiles": self.failed_profiles,
            "restart_timestamps": list(self.restart_timestamps),
            "last_state": self.state,
            "hold_reason": self.hold_reason,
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
            if payload.get("version") != RECOVERY_STATE_VERSION:
                return
            updated_at = float(payload.get("updated_at", 0) or 0)
            persisted_hold = payload.get("last_state") == "safe_hold"
            if updated_at <= 0 or (
                not persisted_hold
                and now - updated_at > self.policy.quarantine_seconds
            ):
                return
            cap = int(payload.get("runtime_max_frequency_mhz", self.configured_max_frequency))
            self.runtime_max_frequency = min(self.configured_max_frequency, max(self.safe_frequency, cap))
            self.cooldown_until = max(0.0, float(payload.get("cooldown_until", 0) or 0))
            self.crash_count = max(0, int(payload.get("crash_count", 0) or 0))
            self.failed_profiles = [
                item for item in payload.get("failed_profiles", [])
                if isinstance(item, dict) and float(item.get("expires_at", 0) or 0) > now
            ][-20:]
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
) -> tuple[bool, list[str]]:
    """Return whether one telemetry poll is healthy enough for verification."""
    reasons = []
    if not isinstance(info, dict):
        return False, ["telemetry unavailable"]

    power_fault = _truthy_fault(info.get("power_fault"))
    hardware_fault = _truthy_fault(info.get("hardware_fault"))
    if power_fault:
        reasons.append(f"power fault: {power_fault}")
    if hardware_fault:
        reasons.append(f"hardware fault: {hardware_fault}")
    if bool(info.get("miningPaused", False)):
        reasons.append("mining paused")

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
    if fan_rpm is None:
        reasons.append("fan RPM unavailable")
    elif fan_rpm <= 0 and (temp is None or temp >= 40.0):
        reasons.append("fan RPM is zero")

    hash_values = [
        value
        for value in (
            _number(info.get("hashRate")),
            _number(info.get("hashRate_1m")),
        )
        if value is not None
    ]
    observed_hash = max(hash_values) if hash_values else None
    required_hash = max(1.0, float(expected_hashrate or 0.0) * policy.min_hashrate_ratio)
    if observed_hash is None or observed_hash < required_hash:
        value_text = "unavailable" if observed_hash is None else f"{observed_hash:.0f} GH/s"
        reasons.append(f"hashrate {value_text} below {required_hash:.0f} GH/s")

    return not reasons, reasons
