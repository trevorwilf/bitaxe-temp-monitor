"""Domain-aware timing-margin diagnosis for Bitaxe tuning.

This controller sits between fault/crash recovery and the ordinary throughput
optimizer.  It treats persistent ASIC errors, domain collapse, and severe yield
loss as *diagnostic evidence*, while keeping temperature, regulator, power,
input-voltage, fan, fault, and VCORE limits as independent *safety gates*.

The controller has no device or network I/O.  It consumes complete observation
windows and returns a requested operating point.  Its compact evidence store is
safe to persist and is deliberately separate from qualified optimizer profiles.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, Optional

from hypertune import OperatingPoint, TuningObservation


class TimingMarginPhase(str, Enum):
    IDLE = "idle"
    PROBE = "voltage_probe"
    CONFIRM = "voltage_confirm"
    DERATE = "frequency_derate"
    QUALIFIED = "voltage_qualified"
    HOLD = "hold"


@dataclass(frozen=True)
class TimingMarginPolicy:
    enabled: bool = True
    voltage_step_mv: int = 5
    max_probe_boost_mv: int = 25
    max_no_improvement_steps: int = 2
    confirmation_windows: int = 2
    error_trigger_windows: int = 1
    domain_trigger_windows: int = 1
    yield_trigger_windows: int = 2
    retry_cooldown_seconds: int = 3600
    evidence_ttl_seconds: int = 86400
    learned_floor_ttl_seconds: int = 2592000
    min_domain_ratio: float = 0.50
    collapse_domain_ratio: float = 0.20
    collapse_window_fraction: float = 0.50
    min_expected_yield_ratio: float = 0.80
    material_error_improvement_pct: float = 25.0
    material_domain_improvement: float = 0.10
    material_hashrate_improvement_pct: float = 0.50
    temperature_guardband_c: float = 4.0
    vr_temperature_guardband_c: float = 4.0
    max_temperature_slope_c_per_min: float = 0.25
    max_vr_temperature_slope_c_per_min: float = 0.25
    max_power_fraction: float = 0.90
    max_fan_pct: float = 90.0
    min_input_voltage_mv: float = 4750.0
    min_actual_voltage_delta_mv: float = 2.0
    environment_retry_delta_c: float = 5.0
    max_records: int = 500

    @classmethod
    def from_config(cls, config: dict) -> "TimingMarginPolicy":
        def integer(name: str, default: int, minimum: int = 0) -> int:
            try:
                value = int(config.get(name, default))
            except (TypeError, ValueError):
                return default
            return max(minimum, value)

        def number(name: str, default: float, minimum: float = 0.0) -> float:
            try:
                value = float(config.get(name, default))
            except (TypeError, ValueError):
                return default
            if not math.isfinite(value):
                return default
            return max(minimum, value)

        return cls(
            enabled=bool(config.get("hypertune_timing_margin_enabled", True)),
            voltage_step_mv=integer(
                "hypertune_timing_voltage_step_mv",
                integer("hypertune_voltage_step_mv", 5, 1),
                1,
            ),
            max_probe_boost_mv=integer(
                "hypertune_timing_max_voltage_boost_mv", 25, 1
            ),
            max_no_improvement_steps=integer(
                "hypertune_timing_max_no_improvement_steps", 2
            ),
            confirmation_windows=integer(
                "hypertune_timing_confirmation_windows", 2, 1
            ),
            error_trigger_windows=integer(
                "hypertune_timing_error_trigger_windows", 1, 1
            ),
            domain_trigger_windows=integer(
                "hypertune_timing_domain_trigger_windows", 1, 1
            ),
            yield_trigger_windows=integer(
                "hypertune_timing_yield_trigger_windows", 2, 1
            ),
            retry_cooldown_seconds=integer(
                "hypertune_timing_retry_cooldown_seconds", 3600
            ),
            evidence_ttl_seconds=integer(
                "hypertune_timing_evidence_ttl_seconds", 86400, 60
            ),
            learned_floor_ttl_seconds=integer(
                "hypertune_timing_learned_floor_ttl_seconds", 2592000, 60
            ),
            min_domain_ratio=min(
                1.0,
                number("hypertune_timing_min_domain_ratio", 0.50),
            ),
            collapse_domain_ratio=min(
                1.0,
                number("hypertune_timing_collapse_domain_ratio", 0.20),
            ),
            collapse_window_fraction=min(
                1.0,
                number(
                    "hypertune_timing_collapse_window_fraction",
                    0.50,
                ),
            ),
            min_expected_yield_ratio=min(
                1.0,
                number("hypertune_timing_min_expected_yield_ratio", 0.80),
            ),
            material_error_improvement_pct=min(
                100.0,
                number(
                    "hypertune_timing_material_error_improvement_pct",
                    25.0,
                ),
            ),
            material_domain_improvement=min(
                1.0,
                number(
                    "hypertune_timing_material_domain_improvement",
                    0.10,
                ),
            ),
            material_hashrate_improvement_pct=min(
                100.0,
                number(
                    "hypertune_timing_material_hashrate_improvement_pct",
                    0.50,
                ),
            ),
            temperature_guardband_c=number(
                "hypertune_timing_temperature_guardband_c", 4.0
            ),
            vr_temperature_guardband_c=number(
                "hypertune_timing_vr_temperature_guardband_c", 4.0
            ),
            max_temperature_slope_c_per_min=number(
                "hypertune_max_temperature_slope_c_per_min", 0.25
            ),
            max_vr_temperature_slope_c_per_min=number(
                "hypertune_max_vr_temperature_slope_c_per_min", 0.25
            ),
            max_power_fraction=min(
                1.0,
                number("hypertune_timing_max_power_fraction", 0.90, 0.01),
            ),
            max_fan_pct=min(
                100.0,
                number("hypertune_timing_max_fan_pct", 90.0),
            ),
            min_input_voltage_mv=number(
                "recovery_min_input_voltage_mv", 4750.0
            ),
            min_actual_voltage_delta_mv=number(
                "hypertune_timing_min_actual_voltage_delta_mv", 2.0
            ),
            environment_retry_delta_c=number(
                "hypertune_timing_environment_retry_delta_c", 5.0
            ),
            max_records=integer("hypertune_timing_max_records", 500, 10),
        )


@dataclass
class TimingMarginDecision:
    handled: bool
    action: str = "pass"
    point: Optional[OperatingPoint] = None
    reason: str = ""
    details: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "handled": self.handled,
            "action": self.action,
            "point": self.point.as_dict() if self.point else None,
            "reason": self.reason,
            "details": dict(self.details),
        }


class TimingMarginController:
    """Diagnose and repair low timing margin without bypassing hard safety."""

    STATE_VERSION = 3

    def __init__(
        self,
        policy: TimingMarginPolicy,
        *,
        min_frequency: int,
        max_frequency: int,
        min_voltage: int,
        max_voltage: int,
        frequency_step_mhz: int,
        max_temperature_c: float,
        max_power_w: float,
        max_vr_temperature_c: Optional[float],
        max_error_pct: float,
        initial_point: OperatingPoint,
        store_path: str = "",
        device_context: Optional[dict] = None,
    ):
        self.policy = policy
        self.min_frequency = int(min_frequency)
        self.max_frequency = int(max_frequency)
        self.min_voltage = int(min_voltage)
        self.max_voltage = int(max_voltage)
        self.frequency_step_mhz = max(1, int(frequency_step_mhz))
        self.max_temperature_c = float(max_temperature_c)
        self.max_power_w = float(max_power_w)
        self.max_vr_temperature_c = (
            float(max_vr_temperature_c)
            if max_vr_temperature_c is not None
            and math.isfinite(float(max_vr_temperature_c))
            else None
        )
        self.max_error_pct = max(0.0, float(max_error_pct))
        self.current_point = initial_point
        self.store_path = store_path
        self.device_context = dict(device_context or {})
        self.phase = TimingMarginPhase.IDLE
        self.records: Dict[str, dict] = {}
        self.learned_floors: Dict[str, dict] = {}
        self.rejected_pairs: Dict[str, dict] = {}
        self.active_trial: Optional[dict] = None
        self.derating: Optional[dict] = None
        self.last_reason = "waiting for timing-margin evidence"
        self.last_safety: Optional[dict] = None
        self.last_signal: Optional[dict] = None
        self.last_decision: Optional[dict] = None
        self.persistence_warning: Optional[str] = None
        self._legacy_context_loaded = False
        self.trial_sequence = 0
        self._load()
        self._prune(time.time())
        if self._legacy_context_loaded:
            # Bind successfully parsed legacy evidence to the currently verified
            # firmware capability immediately. Waiting for the next observation
            # would leave a restart window in which the same unbound evidence
            # could be accepted under a changed firmware context.
            self._persist()

    def update_policy(self, policy: TimingMarginPolicy) -> None:
        self.policy = policy
        self._prune(time.time())

    @staticmethod
    def _point_key(point: OperatingPoint) -> str:
        return f"{int(point.frequency_mhz)}:{int(point.voltage_mv)}"

    @staticmethod
    def _finite(value) -> Optional[float]:
        try:
            result = float(value)
        except (TypeError, ValueError):
            return None
        return result if math.isfinite(result) else None

    @staticmethod
    def _round(value, digits=3):
        numeric = TimingMarginController._finite(value)
        return round(numeric, digits) if numeric is not None else None

    def _domain_ratio(self, observation: TuningObservation) -> Optional[float]:
        ratio = self._finite(observation.domain_min_max_ratio)
        if ratio is not None:
            return max(0.0, min(1.0, ratio))
        spread = self._finite(observation.domain_spread_ratio)
        if spread is None:
            return None
        return max(0.0, min(1.0, 1.0 - spread))

    def _signals(self, observation: TuningObservation) -> dict:
        domain_ratio = self._domain_ratio(observation)
        near_zero = list(observation.domain_near_zero_ratios or ())
        collapsed = list(observation.collapsed_domain_indexes or ())
        if not collapsed and near_zero:
            collapsed = [
                index
                for index, fraction in enumerate(near_zero)
                if self._finite(fraction) is not None
                and float(fraction) >= self.policy.collapse_window_fraction
            ]
        domain_collapsed = bool(collapsed) or (
            domain_ratio is not None
            and domain_ratio < self.policy.collapse_domain_ratio
        )
        domain_unhealthy = domain_ratio is not None and (
            domain_ratio < self.policy.min_domain_ratio
        )
        error_pct = self._finite(observation.error_pct)
        high_error = error_pct is not None and error_pct > self.max_error_pct
        expected_yield = self._finite(observation.expected_yield_ratio)
        yield_low = expected_yield is not None and (
            expected_yield < self.policy.min_expected_yield_ratio
        )
        return {
            "high_error": high_error,
            "error_pct": self._round(error_pct, 6),
            "domain_unhealthy": domain_unhealthy,
            "domain_collapsed": domain_collapsed,
            "domain_ratio": self._round(domain_ratio, 6),
            "collapsed_domain_indexes": collapsed,
            "yield_low": yield_low,
            "expected_yield_ratio": self._round(expected_yield, 6),
        }

    def _record(self, observation: TuningObservation, signals: dict, now: float) -> dict:
        key = self._point_key(observation.point)
        record = dict(self.records.get(key) or {})
        last_seen = self._finite(record.get("last_seen_epoch"))
        if last_seen is None or now - last_seen > self.policy.evidence_ttl_seconds:
            record = {
                "point": observation.point.as_dict(),
                "visits": 0,
                "high_error_windows": 0,
                "domain_unhealthy_windows": 0,
                "domain_collapse_windows": 0,
                "low_yield_windows": 0,
            }
        record["visits"] = int(record.get("visits", 0)) + 1
        for field_name, signal_name in (
            ("high_error_windows", "high_error"),
            ("domain_unhealthy_windows", "domain_unhealthy"),
            ("domain_collapse_windows", "domain_collapsed"),
            ("low_yield_windows", "yield_low"),
        ):
            count = int(record.get(field_name, 0))
            record[field_name] = count + 1 if signals[signal_name] else max(0, count - 1)
        record.update(
            {
                "last_seen_epoch": now,
                "last_error_pct": signals["error_pct"],
                "last_domain_ratio": signals["domain_ratio"],
                "last_collapsed_domain_indexes": list(
                    signals["collapsed_domain_indexes"]
                ),
                "last_hashrate_ghs": self._round(
                    observation.median_hashrate_ghs, 6
                ),
                "last_expected_yield_ratio": signals["expected_yield_ratio"],
                "last_actual_voltage_mv": self._round(
                    observation.actual_voltage_mv,
                    3,
                ),
                "last_asic_temp_c": self._round(observation.asic_temp_c, 3),
                "last_vr_temp_c": self._round(observation.vr_temp_c, 3),
                "last_outdoor_temperature_c": self._round(
                    observation.outdoor_temperature_c, 3
                ),
            }
        )
        self.records[key] = record
        self._trim_records()
        return record

    def _trim_records(self) -> None:
        if len(self.records) <= self.policy.max_records:
            return
        ordered = sorted(
            self.records.items(),
            key=lambda item: self._finite(item[1].get("last_seen_epoch")) or 0.0,
        )
        for key, _ in ordered[: len(self.records) - self.policy.max_records]:
            self.records.pop(key, None)

    def _triggered(self, record: dict, signals: dict) -> bool:
        if signals["domain_collapsed"]:
            return int(record.get("domain_collapse_windows", 0)) >= (
                self.policy.domain_trigger_windows
            )
        if signals["domain_unhealthy"]:
            return int(record.get("domain_unhealthy_windows", 0)) >= (
                self.policy.domain_trigger_windows
            )
        if signals["high_error"]:
            return int(record.get("high_error_windows", 0)) >= (
                self.policy.error_trigger_windows
            )
        if signals["yield_low"]:
            return int(record.get("low_yield_windows", 0)) >= (
                self.policy.yield_trigger_windows
            )
        return False

    def voltage_safety(
        self, observation: TuningObservation, candidate_voltage_mv: Optional[int] = None
    ) -> dict:
        gates = []

        def gate(name: str, passed: bool, detail: str) -> None:
            gates.append({"name": name, "passed": bool(passed), "detail": detail})

        candidate_voltage = int(
            candidate_voltage_mv
            if candidate_voltage_mv is not None
            else observation.point.voltage_mv + self.policy.voltage_step_mv
        )
        asic_temp = self._finite(observation.asic_temp_c)
        vr_temp = self._finite(observation.vr_temp_c)
        power = self._finite(observation.power_w)
        fan = self._finite(observation.fan_speed_pct)
        input_mv = self._finite(observation.min_input_voltage_mv)
        asic_slope = self._finite(observation.asic_temp_slope_c_per_min)
        vr_slope = self._finite(observation.vr_temp_slope_c_per_min)

        gate("telemetry_valid", observation.valid, "observation must be valid")
        gate(
            "mining_active",
            observation.mining_paused is not True,
            "firmware must not report mining paused",
        )
        gate(
            "no_hardware_fault",
            observation.fault_active is not True,
            "no hardware or power fault may be active",
        )
        gate(
            "voltage_ceiling",
            candidate_voltage <= self.max_voltage,
            f"candidate VCORE must not exceed {self.max_voltage}mV",
        )
        gate(
            "asic_temperature_headroom",
            asic_temp is not None
            and asic_temp
            <= self.max_temperature_c - self.policy.temperature_guardband_c,
            f"ASIC requires {self.policy.temperature_guardband_c:.1f}C headroom",
        )
        gate(
            "asic_temperature_trend",
            asic_slope is not None
            and asic_slope <= self.policy.max_temperature_slope_c_per_min,
            "ASIC temperature trend must be known and bounded",
        )
        if self.max_vr_temperature_c is not None:
            gate(
                "vr_temperature_headroom",
                vr_temp is not None
                and vr_temp
                <= self.max_vr_temperature_c
                - self.policy.vr_temperature_guardband_c,
                f"VR requires {self.policy.vr_temperature_guardband_c:.1f}C headroom",
            )
            gate(
                "vr_temperature_trend",
                vr_slope is not None
                and vr_slope <= self.policy.max_vr_temperature_slope_c_per_min,
                "VR temperature trend must be known and bounded",
            )
        gate(
            "power_headroom",
            power is not None
            and power <= self.max_power_w * self.policy.max_power_fraction,
            f"power must remain at or below {self.policy.max_power_fraction * 100:.0f}% of limit",
        )
        gate(
            "input_voltage_reserve",
            input_mv is not None and input_mv >= self.policy.min_input_voltage_mv,
            f"input voltage must remain at or above {self.policy.min_input_voltage_mv:.0f}mV",
        )
        gate(
            "fan_reserve",
            fan is not None and fan < self.policy.max_fan_pct,
            f"fan must remain below {self.policy.max_fan_pct:.1f}%",
        )
        gate(
            "actual_vcore_telemetry",
            self._finite(observation.actual_voltage_mv) is not None
            and observation.actual_voltage_mv > 0,
            "actual VCORE telemetry is required",
        )
        failed = [entry["detail"] for entry in gates if not entry["passed"]]
        result = {
            "eligible": not failed,
            "candidate_voltage_mv": candidate_voltage,
            "gates": gates,
            "failed_gates": failed,
        }
        self.last_safety = result
        return result

    def _environment_changed(
        self, rejected: dict, observation: TuningObservation
    ) -> bool:
        threshold = self.policy.environment_retry_delta_c
        for key, current in (
            ("outdoor_temperature_c", observation.outdoor_temperature_c),
            ("asic_temp_c", observation.asic_temp_c),
        ):
            prior = self._finite(rejected.get(key))
            current_value = self._finite(current)
            if (
                prior is not None
                and current_value is not None
                and abs(current_value - prior) >= threshold
            ):
                return True
        return False

    def _pair_rejected(
        self, point: OperatingPoint, observation: TuningObservation, now: float
    ) -> Optional[dict]:
        rejected = self.rejected_pairs.get(self._point_key(point))
        if not rejected:
            return None
        until = self._finite(rejected.get("cooldown_until_epoch")) or 0.0
        if until <= now or self._environment_changed(rejected, observation):
            return None
        return rejected

    def _reject(
        self,
        point: OperatingPoint,
        observation: TuningObservation,
        reason: str,
        now: float,
    ) -> None:
        key = self._point_key(point)
        existing = dict(self.rejected_pairs.get(key) or {})
        self.rejected_pairs[key] = {
            "point": point.as_dict(),
            "failures": int(existing.get("failures", 0)) + 1,
            "reason": reason,
            "rejected_at_epoch": now,
            "cooldown_until_epoch": now + self.policy.retry_cooldown_seconds,
            "asic_temp_c": self._round(observation.asic_temp_c, 3),
            "outdoor_temperature_c": self._round(
                observation.outdoor_temperature_c, 3
            ),
        }

    def _snapshot(self, observation: TuningObservation, signals: dict) -> dict:
        return {
            "point": observation.point.as_dict(),
            "actual_voltage_mv": self._round(observation.actual_voltage_mv, 3),
            "median_hashrate_ghs": self._round(
                observation.median_hashrate_ghs, 6
            ),
            "p10_hashrate_ghs": self._round(observation.p10_hashrate_ghs, 6),
            "error_pct": signals["error_pct"],
            "domain_ratio": signals["domain_ratio"],
            "collapsed_domain_indexes": list(
                signals["collapsed_domain_indexes"]
            ),
            "expected_yield_ratio": signals["expected_yield_ratio"],
        }

    def _issue_text(self, signals: dict) -> str:
        issues = []
        if signals["domain_collapsed"]:
            suffix = (
                f" {signals['collapsed_domain_indexes']}"
                if signals["collapsed_domain_indexes"]
                else ""
            )
            issues.append(f"near-zero domain{suffix}")
        elif signals["domain_unhealthy"]:
            issues.append(
                f"domain ratio {signals['domain_ratio']:.3f}"
                if signals["domain_ratio"] is not None
                else "domain imbalance"
            )
        if signals["high_error"]:
            issues.append(f"errors {signals['error_pct']:.3f}%")
        if signals["yield_low"]:
            issues.append(
                f"expected yield {signals['expected_yield_ratio']:.3f}"
                if signals["expected_yield_ratio"] is not None
                else "low expected yield"
            )
        return ", ".join(issues) or "timing-margin degradation"

    def _decision(
        self,
        handled: bool,
        action: str,
        point: Optional[OperatingPoint],
        reason: str,
        **details,
    ) -> TimingMarginDecision:
        decision = TimingMarginDecision(
            handled=handled,
            action=action,
            point=point,
            reason=reason,
            details=details,
        )
        self.last_reason = reason
        self.last_decision = decision.as_dict()
        self._persist()
        return decision

    def _start_probe(
        self,
        observation: TuningObservation,
        signals: dict,
        now: float,
    ) -> TimingMarginDecision:
        target_voltage = min(
            self.max_voltage,
            observation.point.voltage_mv + self.policy.voltage_step_mv,
        )
        safety = self.voltage_safety(observation, target_voltage)
        target = OperatingPoint(observation.point.frequency_mhz, target_voltage)
        target_rejection = self._pair_rejected(target, observation, now)
        if (
            not safety["eligible"]
            or target_voltage <= observation.point.voltage_mv
            or target_rejection is not None
        ):
            failed_reasons = list(safety["failed_gates"])
            if target_rejection is not None:
                failed_reasons.append(
                    f"candidate {target.frequency_mhz}MHz/"
                    f"{target.voltage_mv}mV is cooling down: "
                    f"{target_rejection.get('reason', 'previous failed probe')}"
                )
            reason = (
                f"{self._issue_text(signals)}; voltage probe prohibited: "
                + "; ".join(failed_reasons or ["no upward VCORE step is available"])
            )
            self._reject(observation.point, observation, reason, now)
            self.phase = TimingMarginPhase.DERATE
            self.derating = {
                "reason": reason,
                "origin_voltage_mv": observation.point.voltage_mv,
                "origin_point": observation.point.as_dict(),
                "started_at_epoch": now,
            }
            return self._next_derate(observation, signals, now)

        self.trial_sequence += 1
        trial_id = f"timing-{self.trial_sequence:06d}"
        self.active_trial = {
            "trial_id": trial_id,
            "kind": (
                "domain_recovery"
                if signals["domain_unhealthy"]
                else "error_recovery"
                if signals["high_error"]
                else "yield_recovery"
            ),
            "origin": observation.point.as_dict(),
            "target": target.as_dict(),
            "baseline": self._snapshot(observation, signals),
            "started_at_epoch": now,
            "boost_mv": target_voltage - observation.point.voltage_mv,
            "confirmations": 0,
            "no_improvement_steps": 0,
            "attempted_voltages_mv": [target_voltage],
        }
        self.phase = TimingMarginPhase.PROBE
        reason = (
            f"Timing-margin diagnosis ({self._issue_text(signals)}) has independent "
            f"thermal/electrical headroom. Testing the same {target.frequency_mhz}MHz "
            f"at {target.voltage_mv}mV (+{self.policy.voltage_step_mv}mV); frequency "
            "is held constant to isolate VCORE."
        )
        return self._decision(
            True,
            "voltage_probe",
            target,
            reason,
            trial_id=trial_id,
            signals=signals,
            voltage_safety=safety,
        )

    def _trial_improvement(
        self, observation: TuningObservation, signals: dict
    ) -> tuple[bool, bool, dict]:
        trial = self.active_trial or {}
        baseline = trial.get("baseline") or {}
        kind = trial.get("kind")
        baseline_error = self._finite(baseline.get("error_pct"))
        current_error = self._finite(signals.get("error_pct"))
        baseline_domain = self._finite(baseline.get("domain_ratio"))
        current_domain = self._finite(signals.get("domain_ratio"))
        baseline_hash = self._finite(baseline.get("median_hashrate_ghs")) or 0.0
        current_hash = max(0.0, float(observation.median_hashrate_ghs))

        domain_healthy = (
            current_domain is None
            or current_domain >= self.policy.min_domain_ratio
        ) and not signals["domain_collapsed"]
        error_healthy = current_error is None or current_error <= self.max_error_pct
        hash_floor = baseline_hash * (
            1.0 - self.policy.material_hashrate_improvement_pct / 100.0
        )
        hash_healthy = current_hash >= hash_floor
        expected_yield = self._finite(signals.get("expected_yield_ratio"))
        yield_healthy = (
            expected_yield is None
            or expected_yield >= self.policy.min_expected_yield_ratio
        )

        if kind == "domain_recovery":
            successful = domain_healthy and error_healthy and hash_healthy
        elif kind == "error_recovery":
            successful = error_healthy and domain_healthy and hash_healthy
        else:
            successful = yield_healthy and domain_healthy and error_healthy

        error_improved = (
            baseline_error is not None
            and current_error is not None
            and baseline_error > 0
            and current_error
            <= baseline_error
            * (1.0 - self.policy.material_error_improvement_pct / 100.0)
        )
        domain_improved = (
            baseline_domain is not None
            and current_domain is not None
            and current_domain
            >= baseline_domain + self.policy.material_domain_improvement
        )
        hash_improved = current_hash >= baseline_hash * (
            1.0 + self.policy.material_hashrate_improvement_pct / 100.0
        )
        partial = error_improved or domain_improved or hash_improved
        return successful, partial, {
            "domain_healthy": domain_healthy,
            "error_healthy": error_healthy,
            "hash_healthy": hash_healthy,
            "yield_healthy": yield_healthy,
            "error_improved": error_improved,
            "domain_improved": domain_improved,
            "hashrate_improved": hash_improved,
            "baseline": baseline,
            "candidate": self._snapshot(observation, signals),
        }

    def _observe_trial(
        self,
        observation: TuningObservation,
        signals: dict,
        now: float,
    ) -> TimingMarginDecision:
        trial = self.active_trial or {}
        target_data = trial.get("target") or {}
        target = OperatingPoint(
            int(target_data.get("frequency_mhz", observation.point.frequency_mhz)),
            int(target_data.get("voltage_mv", observation.point.voltage_mv)),
        )
        if observation.point != target:
            self.active_trial = None
            self.phase = TimingMarginPhase.IDLE
            return self._decision(
                False,
                "pass",
                None,
                "Timing-margin trial was superseded by an external operating-point change.",
                observed=observation.point.as_dict(),
                expected=target.as_dict(),
            )

        safety = self.voltage_safety(observation, target.voltage_mv)
        if not safety["eligible"]:
            origin = trial.get("origin") or {}
            origin_point = OperatingPoint(
                int(origin.get("frequency_mhz", observation.point.frequency_mhz)),
                int(origin.get("voltage_mv", self.min_voltage)),
            )
            fallback = OperatingPoint(
                max(
                    self.min_frequency,
                    observation.point.frequency_mhz - self.frequency_step_mhz,
                ),
                origin_point.voltage_mv,
            )
            reason = (
                "Timing-margin voltage trial lost safety headroom; rolling voltage "
                f"back and derating to {fallback.frequency_mhz}MHz/"
                f"{fallback.voltage_mv}mV. "
                + "; ".join(safety["failed_gates"])
            )
            self._reject(observation.point, observation, reason, now)
            if origin_point != observation.point:
                self._reject(
                    origin_point,
                    observation,
                    f"Low-margin origin is cooling down after its diagnostic "
                    f"probe lost safety headroom. {reason}",
                    now,
                )
            self.active_trial = None
            self.derating = {
                "reason": reason,
                "origin_voltage_mv": fallback.voltage_mv,
                "origin_point": origin_point.as_dict(),
                "started_at_epoch": now,
            }
            self.phase = TimingMarginPhase.DERATE
            return self._decision(
                True,
                "rollback_derate",
                fallback,
                reason,
                voltage_safety=safety,
            )

        baseline_actual = self._finite((trial.get("baseline") or {}).get("actual_voltage_mv"))
        actual_delta = (
            observation.actual_voltage_mv - baseline_actual
            if baseline_actual is not None
            else None
        )
        actual_applied = (
            actual_delta is not None
            and actual_delta >= self.policy.min_actual_voltage_delta_mv
        )
        successful, partial, comparison = self._trial_improvement(
            observation, signals
        )
        comparison["actual_voltage_delta_mv"] = self._round(actual_delta, 3)
        comparison["actual_voltage_change_verified"] = actual_applied
        # A response cannot be attributed to VCORE when readback shows that the
        # requested voltage step was not physically applied.
        if not actual_applied:
            successful = False
            partial = False

        if successful and actual_applied:
            trial["confirmations"] = int(trial.get("confirmations", 0)) + 1
            self.phase = TimingMarginPhase.CONFIRM
            if trial["confirmations"] < self.policy.confirmation_windows:
                self.active_trial = trial
                return self._decision(
                    True,
                    "hold",
                    None,
                    f"Timing-margin probe restored a qualified all-domain response; "
                    f"confirming window {trial['confirmations']}/"
                    f"{self.policy.confirmation_windows} at "
                    f"{observation.point.frequency_mhz}MHz/"
                    f"{observation.point.voltage_mv}mV.",
                    trial_id=trial.get("trial_id"),
                    comparison=comparison,
                )

            floor_key = str(observation.point.frequency_mhz)
            previous_floor = self.learned_floors.get(floor_key) or {}
            self.learned_floors[floor_key] = {
                "frequency_mhz": observation.point.frequency_mhz,
                "voltage_mv": max(
                    observation.point.voltage_mv,
                    int(previous_floor.get("voltage_mv", self.min_voltage)),
                ),
                "qualified_at_epoch": now,
                "expires_at_epoch": now
                + self.policy.learned_floor_ttl_seconds,
                "asic_temp_c": self._round(observation.asic_temp_c, 3),
                "outdoor_temperature_c": self._round(
                    observation.outdoor_temperature_c, 3
                ),
                "trial_id": trial.get("trial_id"),
            }
            origin_data = trial.get("origin") or {}
            origin = OperatingPoint(
                int(origin_data.get("frequency_mhz", observation.point.frequency_mhz)),
                int(origin_data.get("voltage_mv", self.min_voltage)),
            )
            self._reject(
                origin,
                observation,
                f"replaced by qualified {observation.point.voltage_mv}mV timing floor",
                now,
            )
            trial_id = trial.get("trial_id")
            self.active_trial = None
            self.phase = TimingMarginPhase.QUALIFIED
            return self._decision(
                True,
                "qualified",
                None,
                f"Timing-margin trial {trial_id} qualified "
                f"{observation.point.frequency_mhz}MHz/"
                f"{observation.point.voltage_mv}mV with productive domains and "
                "acceptable errors. The learned VCORE floor will guide subsequent "
                "bridge and optimizer candidates.",
                trial_id=trial_id,
                comparison=comparison,
                learned_floor=self.learned_floors[floor_key],
            )

        if partial:
            trial["no_improvement_steps"] = 0
        else:
            trial["no_improvement_steps"] = int(
                trial.get("no_improvement_steps", 0)
            ) + 1

        origin = trial.get("origin") or {}
        origin_voltage = int(origin.get("voltage_mv", self.min_voltage))
        current_boost = observation.point.voltage_mv - origin_voltage
        next_voltage = observation.point.voltage_mv + self.policy.voltage_step_mv
        can_continue = (
            next_voltage <= self.max_voltage
            and current_boost + self.policy.voltage_step_mv
            <= self.policy.max_probe_boost_mv
            and (
                partial
                or trial["no_improvement_steps"]
                <= self.policy.max_no_improvement_steps
            )
        )
        if can_continue:
            next_safety = self.voltage_safety(observation, next_voltage)
            can_continue = next_safety["eligible"]
        else:
            next_safety = safety

        if can_continue:
            next_point = OperatingPoint(observation.point.frequency_mhz, next_voltage)
            trial["target"] = next_point.as_dict()
            trial["boost_mv"] = next_voltage - origin_voltage
            trial["confirmations"] = 0
            trial.setdefault("attempted_voltages_mv", []).append(next_voltage)
            self.active_trial = trial
            self.phase = TimingMarginPhase.PROBE
            qualifier = (
                "produced material improvement but is not yet healthy"
                if partial
                else "has not yet produced a material response within the bounded diagnostic allowance"
            )
            return self._decision(
                True,
                "voltage_probe",
                next_point,
                f"Timing-margin probe {qualifier}. Testing another "
                f"{self.policy.voltage_step_mv}mV step at the same "
                f"{next_point.frequency_mhz}MHz ({next_point.voltage_mv}mV total, "
                f"+{trial['boost_mv']}mV from baseline).",
                trial_id=trial.get("trial_id"),
                comparison=comparison,
                voltage_safety=next_safety,
            )

        reason = (
            f"Bounded timing-margin voltage diagnosis did not produce a qualified "
            f"all-domain result within +{current_boost}mV. The failed pair is "
            "cooling down and frequency will be reduced without further VCORE."
        )
        origin_point = OperatingPoint(
            int(origin.get("frequency_mhz", observation.point.frequency_mhz)),
            origin_voltage,
        )
        self._reject(origin_point, observation, reason, now)
        if observation.point != origin_point:
            self._reject(
                observation.point,
                observation,
                f"Ineffective timing-margin probe is cooling down. {reason}",
                now,
            )
        fallback = OperatingPoint(
            max(
                self.min_frequency,
                observation.point.frequency_mhz - self.frequency_step_mhz,
            ),
            origin_voltage,
        )
        trial_id = trial.get("trial_id")
        self.active_trial = None
        self.derating = {
            "reason": reason,
            "origin_voltage_mv": origin_voltage,
            "origin_point": origin_point.as_dict(),
            "started_at_epoch": now,
        }
        self.phase = TimingMarginPhase.DERATE
        return self._decision(
            True,
            "rollback_derate",
            fallback,
            reason,
            trial_id=trial_id,
            comparison=comparison,
        )

    def _fully_healthy(self, signals: dict) -> bool:
        return not (
            signals["high_error"]
            or signals["domain_unhealthy"]
            or signals["domain_collapsed"]
            or signals["yield_low"]
        )

    def _next_derate(
        self, observation: TuningObservation, signals: dict, now: float
    ) -> TimingMarginDecision:
        if self._fully_healthy(signals):
            self.derating = None
            self.phase = TimingMarginPhase.HOLD
            return self._decision(
                True,
                "hold",
                None,
                f"Frequency derating found an all-domain, error-qualified point at "
                f"{observation.point.frequency_mhz}MHz/"
                f"{observation.point.voltage_mv}mV. Holding one window before "
                "ordinary tuning resumes.",
                signals=signals,
            )
        if observation.point.frequency_mhz <= self.min_frequency:
            self.phase = TimingMarginPhase.HOLD
            return self._decision(
                True,
                "hold",
                None,
                f"Timing-margin derating reached the configured safety floor "
                f"{self.min_frequency}MHz, but the point is still unhealthy "
                f"({self._issue_text(signals)}). Holding; automatic VCORE is "
                "not permitted by the current diagnosis/safety state.",
                signals=signals,
            )
        voltage = int(
            (self.derating or {}).get(
                "origin_voltage_mv", observation.point.voltage_mv
            )
        )
        target = OperatingPoint(
            max(
                self.min_frequency,
                observation.point.frequency_mhz - self.frequency_step_mhz,
            ),
            max(self.min_voltage, min(self.max_voltage, voltage)),
        )
        self.phase = TimingMarginPhase.DERATE
        derate_context = str((self.derating or {}).get("reason") or "").strip()
        prefix = (
            f"{derate_context} "
            if derate_context
            else ""
        )
        return self._decision(
            True,
            "frequency_derate",
            target,
            f"{prefix}Timing-margin condition remains unhealthy "
            f"({self._issue_text(signals)}). Lowering frequency to "
            f"{target.frequency_mhz}MHz while holding/rolling back VCORE at "
            f"{target.voltage_mv}mV until every domain and the error rate recover.",
            signals=signals,
        )

    def observe(
        self,
        observation: TuningObservation,
        *,
        active_mode: bool,
        can_adjust: bool,
        now: Optional[float] = None,
    ) -> TimingMarginDecision:
        now = time.time() if now is None else float(now)
        self.current_point = observation.point
        self._prune(now)
        signals = self._signals(observation)
        self.last_signal = signals
        record = self._record(observation, signals, now)

        if not self.policy.enabled or not active_mode:
            return self._decision(
                False,
                "pass",
                None,
                "Timing-margin controller is passive outside Active mode.",
                signals=signals,
            )
        if not can_adjust:
            return self._decision(
                False,
                "pass",
                None,
                "Recovery/startup governor currently owns the operating point.",
                signals=signals,
            )
        if self.active_trial is not None:
            return self._observe_trial(observation, signals, now)
        if self.derating is not None:
            return self._next_derate(observation, signals, now)
        if self._fully_healthy(signals):
            self.phase = TimingMarginPhase.IDLE
            return self._decision(
                False,
                "pass",
                None,
                "No timing-margin intervention is required.",
                signals=signals,
            )
        if not self._triggered(record, signals):
            self.phase = TimingMarginPhase.HOLD
            return self._decision(
                True,
                "hold",
                None,
                f"Timing-margin symptom observed ({self._issue_text(signals)}); "
                "holding the point until the configured evidence count is met.",
                signals=signals,
                evidence=record,
            )

        rejected = self._pair_rejected(observation.point, observation, now)
        if rejected:
            self.derating = {
                "reason": rejected.get("reason", "pair is cooling down"),
                "origin_voltage_mv": observation.point.voltage_mv,
                "origin_point": observation.point.as_dict(),
                "started_at_epoch": now,
            }
            self.phase = TimingMarginPhase.DERATE
            return self._next_derate(observation, signals, now)
        return self._start_probe(observation, signals, now)

    def minimum_voltage_for_frequency(
        self, frequency_mhz: int, now: Optional[float] = None
    ) -> int:
        now = time.time() if now is None else float(now)
        self._prune(now)
        floor = self.min_voltage
        for item in self.learned_floors.values():
            frequency = int(item.get("frequency_mhz", 0))
            voltage = int(item.get("voltage_mv", self.min_voltage))
            if frequency <= int(frequency_mhz):
                floor = max(floor, voltage)
        return min(self.max_voltage, floor)

    def review_candidate(
        self,
        observation: TuningObservation,
        candidate: OperatingPoint,
        *,
        now: Optional[float] = None,
    ) -> dict:
        """Apply learned floors and exact-pair cooldowns before a device write."""
        now = time.time() if now is None else float(now)
        floor = self.minimum_voltage_for_frequency(candidate.frequency_mhz, now)
        if candidate.voltage_mv < floor:
            safety = self.voltage_safety(observation, floor)
            if safety["eligible"]:
                # Prepare voltage at the current frequency first so only one
                # independent variable changes in this evidence window.
                return {
                    "allowed": True,
                    "redirected": True,
                    "point": OperatingPoint(
                        observation.point.frequency_mhz, floor
                    ),
                    "reason": (
                        f"Preparing learned {floor}mV timing floor before entering "
                        f"{candidate.frequency_mhz}MHz."
                    ),
                    "safety": safety,
                }
            return {
                "allowed": False,
                "redirected": False,
                "point": observation.point,
                "reason": (
                    f"Candidate {candidate.frequency_mhz}MHz requires learned "
                    f"{floor}mV timing floor, but voltage safety gates fail: "
                    + "; ".join(safety["failed_gates"])
                ),
                "safety": safety,
            }
        rejected = self._pair_rejected(candidate, observation, now)
        if rejected:
            return {
                "allowed": False,
                "redirected": False,
                "point": observation.point,
                "reason": (
                    f"Candidate {candidate.frequency_mhz}MHz/"
                    f"{candidate.voltage_mv}mV is cooling down after a timing-margin "
                    f"failure: {rejected.get('reason', 'rejected pair')}."
                ),
                "rejection": rejected,
            }
        return {
            "allowed": True,
            "redirected": False,
            "point": candidate,
            "reason": "candidate is not blocked by timing-margin evidence",
        }

    def note_write_failed(self, point: OperatingPoint, reason: str) -> None:
        if self.active_trial is not None:
            target = self.active_trial.get("target") or {}
            if (
                int(target.get("frequency_mhz", -1)) == point.frequency_mhz
                and int(target.get("voltage_mv", -1)) == point.voltage_mv
            ):
                self.active_trial = None
                self.phase = TimingMarginPhase.HOLD
        self.last_reason = f"Timing-margin setting write failed: {reason}"
        self._persist()

    def note_timing_action_applied(self, point: OperatingPoint) -> None:
        """Record readback-pending progress without cancelling the active trial."""
        self.current_point = point
        self._persist()

    def note_external_action(self, point: OperatingPoint, reason: str) -> None:
        self.current_point = point
        self.active_trial = None
        if self.derating is None:
            self.phase = TimingMarginPhase.IDLE
        self.last_reason = reason
        self._persist()

    def learned_floor_entries(self) -> list[tuple[int, int]]:
        self._prune(time.time())
        return sorted(
            (
                int(item["frequency_mhz"]),
                int(item["voltage_mv"]),
            )
            for item in self.learned_floors.values()
        )

    def status(self) -> dict:
        now = time.time()
        self._prune(now)
        active = dict(self.active_trial) if self.active_trial else None
        rejected = [
            {
                **item,
                "cooldown_remaining_seconds": max(
                    0,
                    int(
                        math.ceil(
                            (self._finite(item.get("cooldown_until_epoch")) or 0.0)
                            - now
                        )
                    ),
                ),
            }
            for item in self.rejected_pairs.values()
            if (self._finite(item.get("cooldown_until_epoch")) or 0.0) > now
        ]
        return {
            "enabled": self.policy.enabled,
            "phase": self.phase.value,
            "current_point": self.current_point.as_dict(),
            "active_trial": active,
            "derating": dict(self.derating) if self.derating else None,
            "last_reason": self.last_reason,
            "last_signal": self.last_signal,
            "last_voltage_safety": self.last_safety,
            "last_decision": self.last_decision,
            "learned_voltage_floors": sorted(
                self.learned_floors.values(),
                key=lambda item: int(item.get("frequency_mhz", 0)),
            ),
            "rejected_pairs": sorted(
                rejected,
                key=lambda item: (
                    int((item.get("point") or {}).get("frequency_mhz", 0)),
                    int((item.get("point") or {}).get("voltage_mv", 0)),
                ),
            ),
            "evidence_points": len(self.records),
            "persistence_warning": self.persistence_warning,
            "device_context": dict(self.device_context),
        }

    def _prune(self, now: float) -> None:
        self.records = {
            key: item
            for key, item in self.records.items()
            if now - (self._finite(item.get("last_seen_epoch")) or 0.0)
            <= self.policy.evidence_ttl_seconds
        }
        self.learned_floors = {
            key: item
            for key, item in self.learned_floors.items()
            if (self._finite(item.get("expires_at_epoch")) or 0.0) > now
        }
        self.rejected_pairs = {
            key: item
            for key, item in self.rejected_pairs.items()
            if now
            - (self._finite(item.get("rejected_at_epoch")) or 0.0)
            <= max(
                self.policy.evidence_ttl_seconds,
                self.policy.retry_cooldown_seconds,
            )
        }

    def _state_payload(self) -> dict:
        return {
            "version": self.STATE_VERSION,
            "saved_at_epoch": time.time(),
            "records": self.records,
            "learned_floors": self.learned_floors,
            "rejected_pairs": self.rejected_pairs,
            "active_trial": self.active_trial,
            "derating": self.derating,
            "phase": self.phase.value,
            "trial_sequence": self.trial_sequence,
            "last_reason": self.last_reason,
            "device_context": dict(self.device_context),
        }

    def _persist(self) -> None:
        if not self.store_path:
            return
        temporary = None
        try:
            parent = os.path.dirname(self.store_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=parent or ".",
                prefix=f".{os.path.basename(self.store_path)}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary = handle.name
                json.dump(
                    self._state_payload(),
                    handle,
                    indent=2,
                    sort_keys=True,
                    allow_nan=False,
                )
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.store_path)
            temporary = None
            self.persistence_warning = None
        except (OSError, TypeError, ValueError) as exc:
            self.persistence_warning = str(exc)
        finally:
            if temporary:
                try:
                    os.remove(temporary)
                except FileNotFoundError:
                    pass

    def _load(self) -> None:
        if not self.store_path or not os.path.exists(self.store_path):
            return
        try:
            with open(self.store_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            if not isinstance(payload, dict):
                raise ValueError("timing-margin state must be an object")
            saved_context = payload.get("device_context")
            saved_fingerprint = (
                saved_context.get("fingerprint")
                if isinstance(saved_context, dict)
                else None
            )
            current_fingerprint = self.device_context.get("fingerprint")
            if (
                saved_fingerprint
                and current_fingerprint
                and str(saved_fingerprint) != str(current_fingerprint)
            ):
                self.last_reason = (
                    "persisted timing-margin evidence was isolated because the "
                    "device firmware/capability context changed"
                )
                self.persistence_warning = self.last_reason
                return
            legacy_context_warning = bool(
                self.device_context and not isinstance(saved_context, dict)
            )
            self._legacy_context_loaded = legacy_context_warning
            self.records = dict(payload.get("records") or {})
            self.learned_floors = dict(payload.get("learned_floors") or {})
            self.rejected_pairs = dict(payload.get("rejected_pairs") or {})
            self.trial_sequence = max(0, int(payload.get("trial_sequence", 0)))
            self.last_reason = str(
                payload.get("last_reason")
                or "restored timing-margin evidence"
            )
            now = time.time()
            trial = payload.get("active_trial")
            if isinstance(trial, dict):
                origin = trial.get("origin")
                target = trial.get("target")
                started = self._finite(trial.get("started_at_epoch"))
                maximum_age = min(
                    self.policy.evidence_ttl_seconds,
                    max(600, self.policy.retry_cooldown_seconds),
                )
                try:
                    origin_frequency = int(origin["frequency_mhz"])
                    origin_voltage = int(origin["voltage_mv"])
                    target_frequency = int(target["frequency_mhz"])
                    target_voltage = int(target["voltage_mv"])
                except (KeyError, TypeError, ValueError):
                    origin_frequency = origin_voltage = -1
                    target_frequency = target_voltage = -1
                trial_valid = bool(
                    started is not None
                    and 0.0 <= now - started <= maximum_age
                    and self.min_frequency
                    <= origin_frequency
                    <= self.max_frequency
                    and self.min_voltage <= origin_voltage <= self.max_voltage
                    and target_frequency == origin_frequency
                    and origin_voltage < target_voltage <= self.max_voltage
                    and target_voltage - origin_voltage
                    <= self.policy.max_probe_boost_mv
                    and isinstance(trial.get("baseline"), dict)
                )
                if trial_valid:
                    self.active_trial = dict(trial)
                    requested_phase = str(payload.get("phase") or "")
                    self.phase = (
                        TimingMarginPhase.CONFIRM
                        if requested_phase == TimingMarginPhase.CONFIRM.value
                        else TimingMarginPhase.PROBE
                    )

            derating = payload.get("derating")
            if self.active_trial is None and isinstance(derating, dict):
                started = self._finite(derating.get("started_at_epoch"))
                try:
                    origin_voltage = int(derating["origin_voltage_mv"])
                except (KeyError, TypeError, ValueError):
                    origin_voltage = -1
                if (
                    started is not None
                    and 0.0
                    <= now - started
                    <= self.policy.evidence_ttl_seconds
                    and self.min_voltage <= origin_voltage <= self.max_voltage
                ):
                    self.derating = dict(derating)
                    self.phase = TimingMarginPhase.DERATE
                    # Earlier live trials only cooled down the unsafe probe
                    # target. Recover the paired low-margin origin from that
                    # target so upgrading cannot recreate the old oscillation.
                    if not isinstance(self.derating.get("origin_point"), dict):
                        recent = sorted(
                            self.rejected_pairs.values(),
                            key=lambda item: (
                                self._finite(item.get("rejected_at_epoch")) or 0.0
                            ),
                            reverse=True,
                        )
                        for item in recent:
                            point = item.get("point") or {}
                            try:
                                target_frequency = int(point["frequency_mhz"])
                                target_voltage = int(point["voltage_mv"])
                            except (KeyError, TypeError, ValueError):
                                continue
                            cooldown_until = (
                                self._finite(item.get("cooldown_until_epoch")) or 0.0
                            )
                            if (
                                target_voltage == origin_voltage
                                or cooldown_until <= now
                            ):
                                continue
                            origin_point = OperatingPoint(
                                target_frequency, origin_voltage
                            )
                            self.derating["origin_point"] = origin_point.as_dict()
                            origin_key = self._point_key(origin_point)
                            if origin_key not in self.rejected_pairs:
                                self.rejected_pairs[origin_key] = {
                                    **dict(item),
                                    "point": origin_point.as_dict(),
                                    "reason": (
                                        "Migrated low-margin origin cooldown: "
                                        + str(
                                            item.get("reason")
                                            or "paired voltage probe failed"
                                        )
                                    ),
                                }
                            break
            self.persistence_warning = (
                "legacy timing-margin state had no capability fingerprint; "
                "it will be bound on the next persistence update"
                if legacy_context_warning
                else None
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            self.persistence_warning = str(exc)
