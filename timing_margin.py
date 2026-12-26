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

from capabilities import clock_matches
from hypertune import OperatingPoint, TuningObservation
from safety_governor import (
    PRESSURE_FRACTION, PROBE_FRACTION, high_fan_duty, power_fractions, verified_manual_full_fan,
    CurrentForecast, temperature_guardbands, temperature_trend,
)


DOMAIN_MAX_STEPS = 10
DOMAIN_MAX_BOOST_MV = 50
DOMAIN_MAX_SECONDS = 1800
STANDARD_MAX_SECONDS = 1200
REGULATOR_OFF_MV = 100


def core_unpowered(reference) -> bool:
    """AxeOS cuts VCORE while no pool is reachable. That reading shows no direction."""
    measured = (reference or {}).get("coreVoltageActual")
    return measured is not None and 0 <= measured <= REGULATOR_OFF_MV


class TimingMarginPhase(str, Enum):
    IDLE = "idle"
    PROBE = "voltage_probe"
    SETTLING = "voltage_settling"
    CONFIRM = "voltage_confirm"
    RETURN = "voltage_return"
    RESTORE = "voltage_restore"
    DERATE = "frequency_derate"
    QUALIFIED = "voltage_qualified"
    HOLD = "hold"


@dataclass(frozen=True)
class TimingMarginPolicy:
    enabled: bool = True
    fan_telemetry_enabled: bool = True
    voltage_step_mv: int = 5
    max_probe_boost_mv: int = 25
    max_no_improvement_steps: int = 2
    confirmation_windows: int = 2
    error_trigger_windows: int = 1
    domain_trigger_windows: int = 1
    yield_trigger_windows: int = 2
    retry_cooldown_seconds: int = 3600
    retry_max_cooldown_seconds: int = 86400
    retry_backoff_multiplier: float = 4.0
    bridge_handoff_failures: int = 2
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
    max_power_fraction: float = 0.95
    # Retained as a compatibility fallback for older configurations.  Fan duty
    # at or above this threshold now activates adaptive cooling-pressure policy;
    # it is not, by itself, a reason to prohibit a VCORE experiment.
    max_fan_pct: float = 90.0
    cooling_pressure_enabled: bool = True
    cooling_pressure_fan_pct: float = 90.0
    cooling_pressure_voltage_step_mv: int = 5
    cooling_pressure_extra_confirmations: int = 1
    cooling_pressure_temperature_guardband_c: float = 6.0
    cooling_pressure_vr_temperature_guardband_c: float = 10.0
    cooling_pressure_max_temperature_slope_c_per_min: float = 0.05
    cooling_pressure_max_vr_temperature_slope_c_per_min: float = 0.05
    cooling_pressure_max_power_fraction: float = 0.95
    cooling_pressure_min_fan_rpm: float = 500.0
    min_input_voltage_mv: float = 4750.0
    min_actual_voltage_delta_mv: float = 2.0
    environment_retry_delta_c: float = 5.0
    settling_windows: int = 0
    settling_max_temperature_slope_c_per_min: float = 0.75
    settling_max_vr_temperature_slope_c_per_min: float = 1.0
    thermal_regression_windows: int = 4
    aba_verification_enabled: bool = False
    # Domain recovery is a bounded diagnostic, not a hill-climb. A dead domain
    # may not improve at all until the last voltage rung.
    max_episode_seconds: int = 1200
    max_episode_voltage_steps: int = 5
    domain_max_boost_mv: int = 0  # Zero inherits the original probe limit.
    write_settle_seconds: int = 30
    readback_seconds: int = 30
    diagnostic_window_seconds: int = 60
    qualification_window_seconds: int = 180
    min_recovery_domain_ratio: float = 0.80
    min_recovery_yield_ratio: float = 0.90
    domain_reapproach_enabled: bool = True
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

        fractions = power_fractions(config)
        return cls(
            enabled=bool(config.get("hypertune_timing_margin_enabled", True)),
            fan_telemetry_enabled=bool(config.get("fan_telemetry_enabled", True)),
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
            retry_max_cooldown_seconds=integer(
                "hypertune_timing_retry_max_cooldown_seconds", 86400
            ),
            retry_backoff_multiplier=number(
                "hypertune_timing_retry_backoff_multiplier", 4.0, 1.0
            ),
            bridge_handoff_failures=integer(
                "hypertune_bridge_frontier_handoff_failures", 2, 1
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
            max_power_fraction=fractions[PROBE_FRACTION],
            max_fan_pct=min(
                100.0,
                number("hypertune_timing_max_fan_pct", 90.0),
            ),
            cooling_pressure_enabled=bool(
                config.get("hypertune_cooling_pressure_enabled", True)
            ),
            cooling_pressure_fan_pct=min(
                100.0,
                number(
                    "hypertune_cooling_pressure_fan_pct",
                    number("hypertune_timing_max_fan_pct", 90.0),
                ),
            ),
            cooling_pressure_voltage_step_mv=integer(
                "hypertune_cooling_pressure_voltage_step_mv", 5, 1
            ),
            cooling_pressure_extra_confirmations=integer(
                "hypertune_cooling_pressure_extra_confirmations", 1
            ),
            cooling_pressure_temperature_guardband_c=number(
                "hypertune_cooling_pressure_temperature_guardband_c", 6.0
            ),
            cooling_pressure_vr_temperature_guardband_c=number(
                "hypertune_cooling_pressure_vr_temperature_guardband_c", 10.0
            ),
            cooling_pressure_max_temperature_slope_c_per_min=number(
                "hypertune_cooling_pressure_max_temperature_slope_c_per_min",
                0.05,
            ),
            cooling_pressure_max_vr_temperature_slope_c_per_min=number(
                "hypertune_cooling_pressure_max_vr_temperature_slope_c_per_min",
                0.05,
            ),
            cooling_pressure_max_power_fraction=fractions[PRESSURE_FRACTION],
            cooling_pressure_min_fan_rpm=number(
                "hypertune_cooling_pressure_min_fan_rpm", 500.0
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
            settling_windows=integer(
                "hypertune_timing_settling_windows", 2
            ),
            settling_max_temperature_slope_c_per_min=number(
                "hypertune_timing_settling_max_temperature_slope_c_per_min",
                0.75,
            ),
            settling_max_vr_temperature_slope_c_per_min=number(
                "hypertune_timing_settling_max_vr_temperature_slope_c_per_min",
                1.0,
            ),
            thermal_regression_windows=integer(
                "hypertune_timing_thermal_regression_windows", 4, 2
            ),
            aba_verification_enabled=bool(
                config.get("hypertune_timing_aba_verification_enabled", True)
            ),
            max_episode_seconds=min(DOMAIN_MAX_SECONDS, integer(
                "hypertune_timing_max_episode_seconds", 1200, 60)),
            max_episode_voltage_steps=min(DOMAIN_MAX_STEPS, integer(
                "hypertune_timing_max_episode_voltage_steps", 5, 1)),
            domain_max_boost_mv=min(DOMAIN_MAX_BOOST_MV, integer(
                "hypertune_timing_domain_max_boost_mv", 0)),
            write_settle_seconds=integer("autotune_settle_time", 30),
            readback_seconds=integer("hypertune_setting_verify_timeout_seconds", 30, 5),
            diagnostic_window_seconds=min(90, integer(
                "hypertune_timing_diagnostic_window_seconds", 60, 60)),
            qualification_window_seconds=integer(
                "hypertune_timing_qualification_window_seconds", 180, 180),
            min_recovery_domain_ratio=min(1.0, number(
                "hypertune_timing_min_recovery_domain_ratio", 0.80, 0.80)),
            min_recovery_yield_ratio=min(1.0, number(
                "hypertune_timing_min_recovery_yield_ratio", 0.90, 0.90)),
            domain_reapproach_enabled=bool(config.get(
                "hypertune_timing_domain_reapproach_enabled", True)),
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

    STATE_VERSION = 6
    REJECTION_POLICY_VERSION = 2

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
        output_current_policy=None,
        sustained_search: bool = False,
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
        self.output_current_policy = output_current_policy
        self.sustained_search = sustained_search
        self.current_forecast = CurrentForecast()
        self.phase = TimingMarginPhase.IDLE
        self.records: Dict[str, dict] = {}
        self.learned_floors: Dict[str, dict] = {}
        self.rejected_pairs: Dict[str, dict] = {}
        self.bridge_frontier: Optional[dict] = None
        self.active_trial: Optional[dict] = None
        self.derating: Optional[dict] = None
        self.last_healthy: Optional[dict] = None
        self.context_history: list = []
        self.episode_cooldowns: Dict[str, dict] = {}
        self.pending_rollback: Optional[OperatingPoint] = None
        self.rollback_reference = None
        self._healthy_streak: Optional[dict] = None
        self._window_seconds = 180.0
        self.last_reason = "waiting for timing-margin evidence"
        self.last_safety: Optional[dict] = None
        self.last_signal: Optional[dict] = None
        self.last_decision: Optional[dict] = None
        self.persistence_warning: Optional[str] = None
        self._legacy_context_loaded = False
        self._state_upgrade_loaded = False
        self.trial_sequence = 0
        self._load()
        self._prune(time.time())
        if self._legacy_context_loaded or self._state_upgrade_loaded:
            # Bind successfully parsed legacy evidence to the currently verified
            # firmware capability immediately. Waiting for the next observation
            # would leave a restart window in which old/unbound evidence could
            # be accepted without the current schema and capability context.
            self._persist()

    def apply_limits(self, limits, current_policy, point, reason):
        """Requalify under new limits while retaining failed pairs and cooldowns."""
        self.max_frequency = limits["frequency_mhz"]
        self.max_voltage = limits["voltage_mv"]
        self.max_temperature_c = limits["asic_c"]
        self.max_vr_temperature_c = limits["vr_c"]
        self.max_power_w = limits["power_w"]
        self.max_error_pct = limits["error_pct"]
        self.output_current_policy = current_policy
        self.device_context.update(current_warning_a=current_policy.warning_a,
                                   current_hard_limit_a=current_policy.hard_limit_a)
        self.records.clear()
        self.last_safety = self.last_signal = self.last_decision = None
        self.last_healthy = None
        self.note_external_action(point, reason)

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
        self,
        observation: TuningObservation,
        candidate_voltage_mv: Optional[int] = None,
        *,
        settling: bool = False,
        asic_slope_override: Optional[float] = None,
        vr_slope_override: Optional[float] = None,
    ) -> dict:
        gates = []

        def gate(name: str, passed: bool, detail: str) -> None:
            gates.append({"name": name, "passed": bool(passed), "detail": detail})

        cooling_pressure = self._cooling_pressure(observation)
        pressure_active = cooling_pressure["high_duty"]
        candidate_voltage = int(
            candidate_voltage_mv
            if candidate_voltage_mv is not None
            else observation.point.voltage_mv
            + int(cooling_pressure["voltage_step_mv"])
        )
        power = self._finite(observation.power_w)
        input_mv = self._finite(observation.min_input_voltage_mv)
        adaptive = self.sustained_search and self.output_current_policy is not None
        asic = temperature_trend(
            observation, "asic", self.max_temperature_c, self.policy,
            pressure=pressure_active, settling=settling,
            slope_override=asic_slope_override,
        )
        vr = temperature_trend(
            observation, "vr", self.max_vr_temperature_c, self.policy,
            pressure=pressure_active, settling=settling,
            slope_override=vr_slope_override,
        )
        asic_temp = self._finite(asic.temperature_c)
        vr_temp = self._finite(vr.temperature_c)
        asic_guardband, vr_guardband = temperature_guardbands(
            self.policy, pressure=pressure_active,
        )
        max_power_fraction = (
            self.policy.cooling_pressure_max_power_fraction
            if pressure_active
            else self.policy.max_power_fraction
        )

        gate("telemetry_valid", observation.valid, "observation must be valid")
        if adaptive:
            gate("asic_telemetry_complete", observation.asic_telemetry_complete,
                 "every poll must include hardware errors and all four ASIC domains")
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
            and asic_temp <= self.max_temperature_c - asic_guardband
            and asic.band != "near",
            f"ASIC requires {asic_guardband:.1f}C headroom",
        )
        gate("asic_temperature_runaway" if settling else "asic_temperature_trend",
             asic.passed, asic.detail)
        if self.max_vr_temperature_c is not None or adaptive:
            gate(
                "vr_temperature_headroom",
                vr_temp is not None
                and self.max_vr_temperature_c is not None
                and vr_temp <= self.max_vr_temperature_c - vr_guardband
                and vr.band != "near",
                f"VR requires {vr_guardband:.1f}C headroom",
            )
            gate("vr_temperature_runaway" if settling else "vr_temperature_trend",
                 vr.passed, vr.detail)
        gate(
            "power_headroom",
            power is not None
            and power <= self.max_power_w * max_power_fraction,
            f"power must remain at or below {max_power_fraction * 100:g}% of limit "
            f"({self.max_power_w * max_power_fraction:g} W)",
        )
        if self.output_current_policy is not None:
            current = self.output_current_policy.assess_amps(
                getattr(observation, "output_current_max_a", None)
            )
            gate(
                "output_current_headroom",
                current.valid and not current.pressure and not current.hard_fault,
                "regulator output current requires valid telemetry below its warning limit",
            )
            if candidate_voltage > observation.point.voltage_mv:
                estimate = self.current_forecast.for_window(
                    observation, observation.point.frequency_mhz, candidate_voltage)
                gate("projected_current", estimate is not None and estimate < self.output_current_policy.warning_a,
                     "predicted regulator current must remain below the exploration limit")
        gate(
            "input_voltage_reserve",
            input_mv is not None and input_mv >= self.policy.min_input_voltage_mv,
            f"input voltage must remain at or above {self.policy.min_input_voltage_mv:.0f}mV",
        )
        if pressure_active:
            fan_rpm = self._finite(observation.fan_rpm)
            gate(
                "fan_physical_health",
                fan_rpm is not None
                and fan_rpm >= self.policy.cooling_pressure_min_fan_rpm,
                "high-duty cooling requires healthy fan tachometer evidence",
            )
        gate(
            "actual_vcore_telemetry",
            self._finite(observation.actual_voltage_mv) is not None
            and observation.actual_voltage_mv > 100,
            "actual VCORE must be present, not a regulator-off reading",
        )
        failed = [entry["detail"] for entry in gates if not entry["passed"]]
        result = {
            "eligible": not failed,
            "candidate_voltage_mv": candidate_voltage,
            "gates": gates,
            "failed_gates": failed,
            "cooling_pressure": cooling_pressure,
            "effective_limits": {
                "asic_guardband_c": asic_guardband,
                "vr_guardband_c": vr_guardband,
                "asic_temperature_band": asic.band,
                "vr_temperature_band": vr.band,
                "max_asic_slope_c_per_min": asic.limit,
                "max_vr_slope_c_per_min": vr.limit,
                "settling": bool(settling),
                "effective_asic_slope_limit_c_per_min": asic.effective_limit,
                "effective_vr_slope_limit_c_per_min": (
                    vr.effective_limit if self.max_vr_temperature_c is not None else None
                ),
                "max_power_fraction": max_power_fraction,
            },
        }
        self.last_safety = result
        return result

    @classmethod
    def _thermal_regression_slope(
        cls,
        history: list,
        field_name: str,
    ) -> Optional[float]:
        """Return a multi-window least-squares slope in degrees C per minute."""
        points = []
        for item in history:
            timestamp = cls._finite(item.get("timestamp_epoch"))
            value = cls._finite(item.get(field_name))
            if timestamp is not None and value is not None:
                points.append((timestamp, value))
        if len(points) < 2:
            return None
        origin = points[0][0]
        xs = [(timestamp - origin) / 60.0 for timestamp, _ in points]
        ys = [value for _, value in points]
        x_mean = sum(xs) / len(xs)
        y_mean = sum(ys) / len(ys)
        denominator = sum((value - x_mean) ** 2 for value in xs)
        if denominator <= 0:
            return None
        return sum(
            (x_value - x_mean) * (y_value - y_mean)
            for x_value, y_value in zip(xs, ys)
        ) / denominator

    def _cooling_pressure(self, observation: TuningObservation) -> dict:
        fan = self._finite(observation.fan_speed_pct)
        high_duty = high_fan_duty(self.policy, fan)
        fixed = verified_manual_full_fan(self.policy, observation, self.max_temperature_c, self.max_vr_temperature_c)
        active = high_duty and not fixed
        voltage_step = self.policy.voltage_step_mv
        confirmations = self.policy.confirmation_windows
        if high_duty:
            voltage_step = max(
                1,
                min(
                    voltage_step,
                    self.policy.cooling_pressure_voltage_step_mv,
                ),
            )
        if active:
            confirmations += self.policy.cooling_pressure_extra_confirmations
        return {
            "active": active,
            "high_duty": high_duty,
            "manual_full_fan": fixed,
            "fan_telemetry_enabled": self.policy.fan_telemetry_enabled,
            "fan_speed_pct": self._round(fan, 3),
            "fan_auto": observation.fan_auto,
            "fan_rpm": self._round(observation.fan_rpm, 3),
            "threshold_pct": self.policy.cooling_pressure_fan_pct,
            "voltage_step_mv": voltage_step,
            "confirmation_windows": confirmations,
        }

    def _environment_changed(
        self, rejected: dict, observation: TuningObservation
    ) -> bool:
        # A modeled weather swing or a warmer board cannot clear a failure.
        threshold = max(1, self.policy.environment_retry_delta_c)
        for key, current in (("asic_temp_c", observation.asic_temp_c),
                             ("vr_temp_c", observation.vr_temp_c)):
            prior, value = self._finite(rejected.get(key)), self._finite(current)
            if prior is None or value is None or value > prior - threshold:
                return False
        return True

    def _pair_rejected(
        self, point: OperatingPoint, observation: TuningObservation, now: float
    ) -> Optional[dict]:
        exhausted = self.episode_cooldowns.get(self._point_key(point))
        if exhausted and (self._finite(exhausted.get("cooldown_until_epoch")) or 0) > now:
            return exhausted
        rejected = self.rejected_pairs.get(self._point_key(point))
        if not rejected:
            return None
        until = self._finite(rejected.get("cooldown_until_epoch")) or 0.0
        if until <= now or (not rejected.get("hard_fault") and self._environment_changed(rejected, observation)):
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
        existing_policy_version = int(
            existing.get("rejection_policy_version", 1)
        )
        failures = (
            int(existing.get("failures", 0))
            if existing_policy_version == self.REJECTION_POLICY_VERSION
            else 0
        ) + 1
        cooldown_seconds = min(
            max(
                self.policy.retry_cooldown_seconds,
                self.policy.retry_cooldown_seconds
                * (
                    self.policy.retry_backoff_multiplier
                    ** min(10, max(0, failures - 1))
                ),
            ),
            self.policy.retry_max_cooldown_seconds,
        )
        self.rejected_pairs[key] = {
            "point": point.as_dict(),
            "failures": failures,
            "rejection_policy_version": self.REJECTION_POLICY_VERSION,
            "reason": reason,
            "rejected_at_epoch": now,
            "cooldown_seconds": cooldown_seconds,
            "cooldown_until_epoch": now + cooldown_seconds,
            "asic_temp_c": self._round(observation.asic_temp_c, 3),
            "vr_temp_c": self._round(observation.vr_temp_c, 3),
            "outdoor_temperature_c": self._round(
                observation.outdoor_temperature_c, 3
            ),
        }

    def lock_bridge_frontier(
        self,
        champion: OperatingPoint,
        blocked_candidate: OperatingPoint,
        observation: TuningObservation,
        reason: str,
        *,
        now: Optional[float] = None,
    ) -> Optional[dict]:
        """Persist a local bridge frontier after repeated bounded failures."""
        now = time.time() if now is None else float(now)
        rejected = self.rejected_pairs.get(self._point_key(blocked_candidate))
        if not rejected:
            return None
        if (
            int(rejected.get("rejection_policy_version", 1))
            != self.REJECTION_POLICY_VERSION
        ):
            return None
        failures = int(rejected.get("failures", 0))
        if failures < self.policy.bridge_handoff_failures:
            return None
        self.bridge_frontier = {
            "champion": champion.as_dict(),
            "blocked_candidate": blocked_candidate.as_dict(),
            "failures": failures,
            "rejection_policy_version": self.REJECTION_POLICY_VERSION,
            "reason": str(reason),
            "locked_at_epoch": now,
            "asic_temp_c": self._round(observation.asic_temp_c, 3),
            "vr_temp_c": self._round(observation.vr_temp_c, 3),
            "outdoor_temperature_c": self._round(
                observation.outdoor_temperature_c, 3
            ),
            "firmware_fingerprint": self.device_context.get("fingerprint"),
        }
        self.last_reason = (
            f"Reachable bridge frontier locked at {champion.frequency_mhz}MHz/"
            f"{champion.voltage_mv}mV below repeatedly failed "
            f"{blocked_candidate.frequency_mhz}MHz/"
            f"{blocked_candidate.voltage_mv}mV."
        )
        self._persist()
        return dict(self.bridge_frontier)

    def active_bridge_frontier(
        self,
        observation: TuningObservation,
    ) -> Optional[dict]:
        """Return a still-comparable persisted frontier for the current point."""
        frontier = self.bridge_frontier
        if not isinstance(frontier, dict):
            return None
        champion = frontier.get("champion") or {}
        try:
            point = OperatingPoint(
                int(champion["frequency_mhz"]),
                int(champion["voltage_mv"]),
            )
        except (KeyError, TypeError, ValueError):
            return None
        if point != observation.point:
            return None
        if self._environment_changed(frontier, observation):
            self.bridge_frontier = None
            self.last_reason = (
                "Reachable bridge frontier was released after a material "
                "environment change."
            )
            self._persist()
            return None
        return dict(frontier)

    def release_bridge_frontier(
        self,
        observation: TuningObservation,
        blocked_candidate: OperatingPoint,
        *,
        now: Optional[float] = None,
    ) -> bool:
        """Reopen a locked climb once the blocked step may be tried again.

        The failure count stays, so another failure locks it for longer.
        """
        now = time.time() if now is None else float(now)
        if self._pair_rejected(blocked_candidate, observation, now):
            return False
        self.bridge_frontier = None
        self.last_reason = (
            f"Reachable bridge frontier released. The cooldown at "
            f"{blocked_candidate.frequency_mhz}MHz/"
            f"{blocked_candidate.voltage_mv}mV has ended."
        )
        self._persist()
        return True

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
            "domain_count": len(observation.domain_hashrates_ghs or ()),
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

    def _issue_categories(self, signals: dict) -> set:
        categories = set()
        if signals.get("domain_unhealthy") or signals.get(
            "domain_collapsed"
        ):
            categories.add("domain")
        if signals.get("high_error"):
            categories.add("error")
        if signals.get("yield_low"):
            categories.add("yield")
        return categories

    def _snapshot_issue_categories(self, snapshot: dict) -> set:
        categories = set()
        if snapshot.get("collapsed_domain_indexes"):
            categories.add("domain")
        domain_ratio = self._finite(snapshot.get("domain_ratio"))
        if (
            domain_ratio is not None
            and domain_ratio < self.policy.min_domain_ratio
        ):
            categories.add("domain")
        error = self._finite(snapshot.get("error_pct"))
        if error is not None and error > self.max_error_pct:
            categories.add("error")
        expected_yield = self._finite(
            snapshot.get("expected_yield_ratio")
        )
        if (
            expected_yield is not None
            and expected_yield < self.policy.min_expected_yield_ratio
        ):
            categories.add("yield")
        return categories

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

    def _domain_limits(self, trial: Optional[dict] = None) -> dict:
        """Extra rungs require an explicit domain policy and measured regulator current."""
        monitored = self.output_current_policy is not None and self.policy.domain_max_boost_mv > 0
        boost = min(25, self.policy.max_probe_boost_mv)
        if monitored:
            boost = min(DOMAIN_MAX_BOOST_MV, self.policy.domain_max_boost_mv)
        elif self.policy.domain_max_boost_mv > 0:
            boost = min(boost, self.policy.domain_max_boost_mv)
        limits = {
            "max_boost_mv": boost,
            "max_steps": min(self.policy.max_episode_voltage_steps, DOMAIN_MAX_STEPS if monitored else 5),
            "max_seconds": min(self.policy.max_episode_seconds, DOMAIN_MAX_SECONDS if monitored else STANDARD_MAX_SECONDS),
        }
        if trial is not None:
            # A restart or a more permissive config cannot grant an existing
            # trial extra steps. Older versions used the original five rungs.
            saved = trial.get("domain_limits") or {
                "max_boost_mv": 25, "max_steps": 5, "max_seconds": STANDARD_MAX_SECONDS,
            }
            for key, value in limits.items():
                bound = saved.get(key) if isinstance(saved, dict) else None
                limits[key] = min(value, bound) if type(bound) is int and bound > 0 else 0
        return limits

    def _episode_seconds(self, trial: dict) -> int:
        if trial.get("kind") == "domain_recovery":
            return self._domain_limits(trial)["max_seconds"]
        return min(STANDARD_MAX_SECONDS, self.policy.max_episode_seconds)

    def requested_window_seconds(self, default_seconds: int = 180) -> int:
        """Ask the worker for short diagnostics, never short qualifications."""
        trial = self.active_trial or {}
        if self.requested_window_kind(default_seconds) == "diagnostic":
            return max(60, min(90, self.policy.diagnostic_window_seconds))
        if trial:
            return max(180, self.policy.qualification_window_seconds)
        return max(1, int(default_seconds))

    def requested_window_kind(self, default_seconds: int = 180) -> str:
        trial = self.active_trial or {}
        stage = trial.get("stage")
        if stage == "deferred_start":
            return "diagnostic"
        if trial.get("kind") == "domain_recovery":
            return "qualification" if stage in ("qualifying", "recovery_verify") else "diagnostic"
        if stage in ("candidate", "restore_candidate") and (
                trial.get("settling_windows_remaining", 0)
                or (self.policy.settling_windows and not trial.get("thermal_history"))):
            # Two short settling reads and one regression seed fit the
            # full-length confirmations, A-B-A and restore inside 20 minutes.
            return "diagnostic"
        return "qualification"

    def _step_budget(self, trial, now, *, domain=False, restoring=False):
        """Reserve the HTTP write, measured readback, settling and a complete evaluation."""
        started = trial.get("started_at_epoch", now)
        deadline = min(started + STANDARD_MAX_SECONDS, started + self._episode_seconds(trial),
                       trial.get("deadline_epoch", math.inf))
        diagnostic = max(60, min(90, self.policy.diagnostic_window_seconds))
        settling = min(1, self.policy.settling_windows) if restoring else self.policy.settling_windows
        measurement = diagnostic if domain else max(180, self.policy.qualification_window_seconds)
        if not domain and settling:
            measurement += (settling + 1) * diagnostic  # include the regression seed
        # The write path first fetches the live identity and load. Both
        # that GET and the subsequent PATCH have a ten second timeout.
        required = 20 + self.policy.readback_seconds + self.policy.write_settle_seconds + measurement
        return {"required_seconds": required, "remaining_seconds": max(0, deadline - now),
                "deadline_epoch": deadline, "fits": started <= now and now + required < deadline}

    def _guard_step(self, observation, now, *, domain=False, restoring=False, comparison=None):
        budget = self._step_budget(self.active_trial or {}, now, domain=domain, restoring=restoring)
        if budget["fits"]:
            return None
        if self.active_trial:
            return self.poll_deadline(now=now, observation=observation,
                                      insufficient=budget, comparison=comparison)
        return self._decision(True, "hold", None, "No complete voltage evaluation fits the episode.",
                              step_budget=budget)

    def poll_deadline(
        self, *, now: Optional[float] = None, point: Optional[OperatingPoint] = None,
        observation: Optional[TuningObservation] = None, insufficient=None, comparison=None,
    ) -> Optional[TimingMarginDecision]:
        """Expire an episode at sample cadence, including during a long window.

        Budget exhaustion is not a hardware fault or proof a VCORE pair failed.
        It receives a short separate cooldown, so starting a new episode cannot
        silently renew the wall-clock budget. The returned point never raises
        frequency or voltage; the caller still owns verified device writes.
        """
        trial = self.active_trial
        if not trial:
            return None
        now = time.time() if now is None else float(now)
        started = self._finite(trial.get("started_at_epoch"))
        started = now if started is None else started
        limit = started + self._episode_seconds(trial)
        deadline = min(self._finite(trial.get("deadline_epoch")) or limit, limit)
        # Time beyond the normal budget is exclusively for validating a
        # recovery or retrying an already measured voltage. Never renew a climb.
        if trial.get("stage") in ("deferred_start", "candidate", "voltage_prepare"):
            deadline = min(deadline, started + STANDARD_MAX_SECONDS)
        if started <= now < deadline and insufficient is None:
            return None
        live = observation.point if observation is not None else (point or self.current_point)
        origin_data = trial.get("origin") or live.as_dict()
        origin = OperatingPoint(int(origin_data["frequency_mhz"]), int(origin_data["voltage_mv"]))
        fallback = OperatingPoint(min(live.frequency_mhz, max(self.min_frequency, live.frequency_mhz - self.frequency_step_mhz)),
                                  min(live.voltage_mv, origin.voltage_mv))
        for blocked in dict.fromkeys((origin, live)):
            key = self._point_key(blocked)
            attempts = int(self.episode_cooldowns.get(key, {}).get("expirations", 0)) + 1
            cooldown = min(21600, 300 * 4 ** min(4, attempts - 1))
            self.episode_cooldowns[key] = {
                "point": blocked.as_dict(), "reason": "bounded diagnostic episode expired",
                "result": "episode_exhausted", "failures": 0,
                "cooldown_until_epoch": now + cooldown, "expirations": attempts,
                "expires_at_epoch": now + 86400,
            }
        self.active_trial = None
        # Commit the intent with the expired episode, before any HTTP request.
        # A timeout can mean either a lost request or a lost acknowledgement.
        self.pending_rollback = fallback
        self.derating = {"reason": "bounded diagnostic episode expired",
                         "origin_point": origin.as_dict(), "origin_voltage_mv": fallback.voltage_mv,
                         "started_at_epoch": now}
        self.phase = TimingMarginPhase.DERATE
        reason = "Bounded timing episode expired."
        if insufficient:
            reason = (f"Next voltage evaluation needs {insufficient['required_seconds']}s with "
                      f"{insufficient['remaining_seconds']:.1f}s remaining.")
            if comparison and comparison.get("unmet"):
                reason += " Unmet checks: " + ", ".join(comparison["unmet"]) + "."
        return self._decision(True, "rollback_derate", fallback,
            reason + " Lower load and defer renewed diagnosis without learning a hardware fault.",
            trial_id=trial.get("trial_id"), budget_expired=True, step_budget=insufficient,
            comparison=comparison)

    def confirm_rollback(self, point: OperatingPoint) -> None:
        target = self.pending_rollback
        if (target is None or point.frequency_mhz > target.frequency_mhz
                or point.voltage_mv > target.voltage_mv):
            raise ValueError("rollback readback exceeds the pending target")
        self.pending_rollback = None
        self.rollback_reference = None
        self.note_timing_action_applied(point)

    def require_reduction(self, point: OperatingPoint, *, reference=None) -> None:
        """A stronger protection action may tighten, never relax, a pending rollback."""
        prior = self.pending_rollback
        if prior:
            point = OperatingPoint(min(point.frequency_mhz, prior.frequency_mhz),
                                   min(point.voltage_mv, prior.voltage_mv))
        self.pending_rollback = point
        if reference and (not self.rollback_reference or point != prior):
            fresh = self._readback_reference(reference)
            # Keep the last energized reading. Raising VCORE from an unpowered
            # core to the safe pair would otherwise look like an increase.
            if not (self.rollback_reference and core_unpowered(fresh)):
                self.rollback_reference = fresh
        self._persist()

    def _readback_reference(self, source):
        """Never persist a raw firmware payload or any credentials."""
        if not isinstance(source, dict):
            return None
        values = {k: self._finite(source.get(k)) for k in
                  ("frequency", "actualFrequency", "coreVoltage", "coreVoltageActual")}
        return values if all(x is not None and x > 0 for x in values.values()) else None

    def _hard_fault_reason(self, observation: TuningObservation) -> Optional[str]:
        """Independent containment; a timing symptom is not a power fault."""
        if observation.fault_active is True:
            return "firmware reports an active hardware/power fault"
        actual = self._finite(observation.actual_voltage_mv)
        if actual is not None and actual <= REGULATOR_OFF_MV:
            return "regulator-off actual VCORE signature"
        for value, limit, name in (
            (observation.asic_temp_c, self.max_temperature_c, "ASIC temperature"),
            (observation.vr_temp_c, self.max_vr_temperature_c, "VR temperature"),
            (observation.power_w, self.max_power_w, "power"),
        ):
            measured = self._finite(value)
            if limit is not None and measured is not None and measured >= limit:
                return f"{name} reached the hard limit"
        input_mv = self._finite(observation.min_input_voltage_mv)
        if input_mv is not None and input_mv < self.policy.min_input_voltage_mv:
            return "input voltage is below the recovery reserve"
        if self.output_current_policy is not None:
            current = self.output_current_policy.assess_amps(
                getattr(observation, "output_current_max_a", None)
            )
            if current.hard_fault:
                return "regulator output current reached the containment limit"
        return None

    def interrupt_trial(self, reason, point, *, now, reference=None):
        """An interrupted voltage experiment must shed load on reconnection."""
        if not self.active_trial:
            return None
        origin = self.active_trial.get("origin") or {}
        fallback = OperatingPoint(
            min(point.frequency_mhz, max(self.min_frequency, point.frequency_mhz - self.frequency_step_mhz)),
            min(point.voltage_mv, int(origin.get("voltage_mv") or point.voltage_mv)),
        )
        # Persist the intent before discarding the trial. A worker restart
        # during an outage must still reconcile this reduction first.
        self.require_reduction(fallback, reference=reference)
        self.abort_for_safety(reason, now=now)
        return self.pending_rollback

    def abort_for_safety(
        self, reason: str, observation: Optional[TuningObservation] = None,
        *, now: Optional[float] = None,
    ) -> TimingMarginDecision:
        """Relinquish hardware recovery and invalidate this diagnostic episode.

        The worker invokes this at sample cadence, before its recovery action.
        No point is returned: this hook must never command an upward VCORE step.
        """
        now = time.time() if now is None else float(now)
        trial = self.active_trial or {}
        if observation is not None:
            rejected_keys = set()
            for payload in (trial.get("origin"), trial.get("target"), observation.point.as_dict()):
                if not isinstance(payload, dict):
                    continue
                point = OperatingPoint(int(payload["frequency_mhz"]), int(payload["voltage_mv"]))
                if self._point_key(point) not in rejected_keys:
                    self._reject(point, observation, f"Hard-fault quarantine: {reason}", now)
                    self.rejected_pairs[self._point_key(point)]["hard_fault"] = True
                    rejected_keys.add(self._point_key(point))
        self.active_trial = None
        self.derating = None
        self.last_healthy = None
        self._healthy_streak = None
        self.phase = TimingMarginPhase.HOLD
        return self._decision(True, "safety_abort", None,
                              f"Timing diagnosis relinquished to recovery: {reason}",
                              trial_id=trial.get("trial_id"))

    def _recovery_healthy(self, observation: TuningObservation, signals: dict) -> bool:
        domains = observation.domain_hashrates_ghs or ()
        expected_domains = int(((self.active_trial or {}).get("baseline") or {}).get("domain_count", len(domains)))
        if self.output_current_policy is not None:
            # The currently verified current policy is Gamma 601 / BM1370:
            # one ASIC with four productive voltage domains is required.
            expected_domains = max(4, expected_domains)
        near_zero = observation.domain_near_zero_ratios
        ratio = self._finite(signals.get("domain_ratio"))
        expected_yield = self._finite(signals.get("expected_yield_ratio"))
        error = self._finite(observation.error_pct)
        actual = self._finite(observation.actual_voltage_mv)
        frequency = self._finite(observation.actual_frequency_mhz)
        return bool(
            observation.valid and observation.mining_paused is not True
            and observation.fault_active is not True
            and actual is not None and actual > 100
            and frequency is not None
            and clock_matches(observation.point.frequency_mhz, frequency, gamma601=self.output_current_policy is not None)
            and self._finite(observation.median_hashrate_ghs) is not None
            and observation.median_hashrate_ghs > 0
            and domains and len(domains) == expected_domains
            and all(self._finite(value) is not None and value > 0 for value in domains)
            and near_zero is not None and len(near_zero) == len(domains)
            and all(self._finite(value) == 0 for value in near_zero)
            and not signals["domain_collapsed"]
            and ratio is not None and ratio >= max(0.80, self.policy.min_recovery_domain_ratio)
            and expected_yield is not None
            and expected_yield >= max(0.90, self.policy.min_recovery_yield_ratio)
            and error is not None and error <= self.max_error_pct
        )

    def _telemetry_problem(self, observation: TuningObservation) -> str:
        required = ["actual_voltage_mv", "actual_frequency_mhz", "median_hashrate_ghs", "error_pct",
                    "power_w", "asic_temp_c", "asic_temp_slope_c_per_min", "min_input_voltage_mv"]
        if self.max_vr_temperature_c is not None:
            required.extend(["vr_temp_c", "vr_temp_slope_c_per_min"])
        missing = [key for key in required if self._finite(getattr(observation, key)) is None]
        if missing:
            return "Missing or invalid " + ", ".join(missing) + "."
        if not observation.valid:
            return "The telemetry window is incomplete."
        if not clock_matches(observation.point.frequency_mhz, observation.actual_frequency_mhz,
                             gamma601=self.output_current_policy is not None):
            return (f"Reported clock {observation.actual_frequency_mhz:g} MHz does not match "
                    f"the {observation.point.frequency_mhz:g} MHz request.")
        if self.output_current_policy and abs(observation.actual_voltage_mv - observation.point.voltage_mv) > 30:
            return "Measured VCORE differs from the requested voltage by more than 30 mV."
        if self.output_current_policy is not None and not self.output_current_policy.assess_amps(
            getattr(observation, "output_current_max_a", None)
        ).valid:
            return "Peak regulator output current is unavailable."
        if (self.active_trial or {}).get("kind") == "domain_recovery":
            domains = observation.domain_hashrates_ghs
            near_zero = observation.domain_near_zero_ratios
            expected_domains = int((self.active_trial.get("baseline") or {}).get("domain_count", len(domains or ())))
            if self.output_current_policy is not None:
                expected_domains = max(4, expected_domains)
            if (not domains or near_zero is None or len(near_zero) != len(domains)
                    or len(domains) != expected_domains
                    or any(self._finite(value) is None for value in (*domains, *near_zero))
                    or self._domain_ratio(observation) is None
                    or self._finite(observation.expected_yield_ratio) is None):
                return "The domain recovery window lacks complete per-domain or yield measurements."
        return ""

    def _inconclusive_telemetry(self, observation: TuningObservation) -> bool:
        return bool(self._telemetry_problem(observation))

    def _remember_healthy(self, observation: TuningObservation, signals: dict, now: float) -> None:
        if (self._window_seconds < 60
                or not self._recovery_healthy(observation, signals)
                or not self.voltage_safety(observation, observation.point.voltage_mv)["eligible"]):
            self._healthy_streak = None
            return
        streak = self._healthy_streak or {}
        same = streak.get("point") == observation.point.as_dict()
        last = self._finite(streak.get("last_epoch"))
        consecutive = (same and last is not None
                       and self._window_seconds <= now - last <= self._window_seconds * 2 + 60)
        self._healthy_streak = {
            "point": observation.point.as_dict(), "last_epoch": now,
            "windows": int(streak.get("windows", 0)) + 1 if consecutive else 1,
            "seconds": (float(streak.get("seconds", 0)) if consecutive else 0) + self._window_seconds,
        }
        if self._healthy_streak["windows"] >= 2 and self._healthy_streak["seconds"] >= 360:
            self.last_healthy = {"point": observation.point.as_dict(), "verified_at_epoch": now}

    def _transient_safety_failure(self, observation: TuningObservation, safety: dict) -> bool:
        failed = {gate["name"] for gate in safety["gates"] if not gate["passed"]}
        return bool(failed and failed <= {"asic_temperature_trend", "vr_temperature_trend"}
                    and self.voltage_safety(observation, safety["candidate_voltage_mv"], settling=True)["eligible"])

    def _defer_start(self, observation: TuningObservation, signals: dict, now: float, safety: dict):
        if self.active_trial is None:
            self.trial_sequence += 1
            domain = signals["domain_unhealthy"] or signals["domain_collapsed"]
            limits = self._domain_limits() if domain else None
            self.active_trial = {
                "trial_id": f"timing-{self.trial_sequence:06d}",
                "kind": "domain_recovery" if domain else "error_recovery",
                "domain_limits": limits,
                "origin": observation.point.as_dict(), "target": observation.point.as_dict(),
                "baseline": self._snapshot(observation, signals), "stage": "deferred_start",
                "started_at_epoch": now,
                "attempted_voltages_mv": [], "reapproach_count": 0,
                "last_healthy": dict(self.last_healthy) if self.last_healthy else None,
            }
            self.active_trial["deadline_epoch"] = now + self._episode_seconds(self.active_trial)
        self.active_trial["pause_reason"] = "; ".join(safety["failed_gates"])
        self.phase = TimingMarginPhase.SETTLING
        return self._decision(True, "deferred", None,
                              "Thermal trend is settling; preserving the bounded episode without rejecting this pair.",
                              voltage_safety=safety, trial_id=self.active_trial["trial_id"])

    def _start_probe(
        self,
        observation: TuningObservation,
        signals: dict,
        now: float,
    ) -> TimingMarginDecision:
        cooling_pressure = self._cooling_pressure(observation)
        voltage_step = int(cooling_pressure["voltage_step_mv"])
        domain = signals["domain_unhealthy"] or signals["domain_collapsed"]
        limits = self._domain_limits(self.active_trial) if domain else None
        if domain:
            voltage_step = max(1, min(5, voltage_step, limits["max_boost_mv"]))
        target_voltage = min(
            self.max_voltage,
            observation.point.voltage_mv + voltage_step,
        )
        safety = self.voltage_safety(observation, target_voltage)
        if self._transient_safety_failure(observation, safety):
            return self._defer_start(observation, signals, now, safety)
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
            self.active_trial = None
            self._reject(observation.point, observation, reason, now)
            self.phase = TimingMarginPhase.DERATE
            self.derating = {
                "reason": reason,
                "origin_voltage_mv": observation.point.voltage_mv,
                "origin_point": observation.point.as_dict(),
                "started_at_epoch": now,
            }
            return self._next_derate(observation, signals, now)

        blocked = self._guard_step(observation, now, domain=domain)
        if blocked:
            return blocked
        deferred = self.active_trial or {}
        if not deferred:
            self.trial_sequence += 1
        trial_id = deferred.get("trial_id") or f"timing-{self.trial_sequence:06d}"
        self.active_trial = {
            "trial_id": trial_id,
            "kind": (
                "domain_recovery"
                if domain
                else "error_recovery"
                if signals["high_error"]
                else "yield_recovery"
            ),
            "origin": observation.point.as_dict(),
            "target": target.as_dict(),
            "candidate_point": target.as_dict(),
            "stage": "candidate",
            "baseline": self._snapshot(observation, signals),
            "started_at_epoch": deferred.get("started_at_epoch", now),
            "domain_limits": limits,
            "last_healthy": deferred.get("last_healthy", dict(self.last_healthy) if self.last_healthy else None),
            "reapproach_count": 0,
            "rung_started_at_epoch": now,
            "last_observation_epoch": now,
            "prior_rung_actual_mv": self._finite(observation.actual_voltage_mv),
            "boost_mv": target_voltage - observation.point.voltage_mv,
            "confirmations": 0,
            "required_confirmations": int(
                cooling_pressure["confirmation_windows"]
            ),
            "cooling_pressure": cooling_pressure,
            "no_improvement_steps": 0,
            "attempted_voltages_mv": [target_voltage],
            "settling_windows_remaining": self.policy.settling_windows,
            "thermal_history": [],
            "aba_verified": False,
        }
        started = self.active_trial["started_at_epoch"]
        self.active_trial["deadline_epoch"] = min(
            deferred.get("deadline_epoch", math.inf), started + self._episode_seconds(self.active_trial)
        )
        self.phase = TimingMarginPhase.PROBE
        reason = (
            f"Timing-margin diagnosis ({self._issue_text(signals)}) has independent "
            f"thermal/electrical headroom. Testing the same {target.frequency_mhz}MHz "
            f"at {target.voltage_mv}mV (+{voltage_step}mV)"
            + (
                " under adaptive cooling-pressure limits"
                if cooling_pressure["active"]
                else ""
            )
            + "; frequency "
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
            "median_floor_ghs": hash_floor, "median_delta_ghs": current_hash - hash_floor,
            "unmet": [name for name, passed in (
                ("domains", domain_healthy), ("errors", error_healthy),
                ("median hashrate", hash_healthy or kind == "yield_recovery"),
                ("expected yield", yield_healthy or kind != "yield_recovery")) if not passed],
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

    def _rollback_trial(
        self,
        trial: dict,
        observation: TuningObservation,
        now: float,
        reason: str,
        *,
        safety: Optional[dict] = None,
        comparison: Optional[dict] = None,
        reject_pair: bool = True,
    ) -> TimingMarginDecision:
        origin_data = trial.get("origin") or {}
        origin = OperatingPoint(
            int(origin_data.get("frequency_mhz", observation.point.frequency_mhz)),
            int(origin_data.get("voltage_mv", self.min_voltage)),
        )
        fallback = OperatingPoint(
            max(
                self.min_frequency,
                observation.point.frequency_mhz - self.frequency_step_mhz,
            ),
            min(origin.voltage_mv, observation.point.voltage_mv),
        )
        if reject_pair:
            self._reject(observation.point, observation, reason, now)
        if reject_pair and origin != observation.point:
            self._reject(
                origin,
                observation,
                f"Low-margin origin is cooling down after its diagnostic probe. "
                f"{reason}",
                now,
            )
        trial_id = trial.get("trial_id")
        self.active_trial = None
        self.derating = {
            "reason": reason,
            "origin_voltage_mv": fallback.voltage_mv,
            "origin_point": origin.as_dict(),
            "started_at_epoch": now,
        }
        self.phase = TimingMarginPhase.DERATE
        return self._decision(
            True,
            "rollback_derate",
            fallback,
            reason,
            trial_id=trial_id,
            voltage_safety=safety,
            comparison=comparison,
        )

    def _qualify_trial(
        self,
        trial: dict,
        observation: TuningObservation,
        comparison: dict,
        now: float,
    ) -> TimingMarginDecision:
        floor_key = str(observation.point.frequency_mhz)
        previous_floor = self.learned_floors.get(floor_key) or {}
        learned = {
            "frequency_mhz": observation.point.frequency_mhz,
            "voltage_mv": observation.point.voltage_mv,
            "source": trial.get("kind") or "timing_trial",
            "origin": dict(trial.get("origin") or {}),
            "qualified_at_epoch": now,
            "expires_at_epoch": now
            + self.policy.learned_floor_ttl_seconds,
            "asic_temp_c": self._round(observation.asic_temp_c, 3),
            "outdoor_temperature_c": self._round(
                observation.outdoor_temperature_c, 3
            ),
            "trial_id": trial.get("trial_id"),
            "aba_verified": bool(trial.get("aba_verified")),
            "provisional": trial.get("kind") == "domain_recovery",
            "qualification_windows": int(trial.get("confirmations", 0)),
            "qualification_seconds": float(trial.get("healthy_seconds", 0)),
            "thermal_history": list(trial.get("thermal_history") or []),
        }
        # A lower-voltage result cannot re-date, certify or weaken a higher
        # protection floor. Keep the incident and expiry together.
        if ((self._finite(previous_floor.get("expires_at_epoch")) or 0) <= now
                or int(previous_floor.get("voltage_mv", 0)) <= learned["voltage_mv"]):
            self.learned_floors[floor_key] = learned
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
        if (
            isinstance(self.bridge_frontier, dict)
            and int(
                (self.bridge_frontier.get("blocked_candidate") or {}).get(
                    "frequency_mhz", -1
                )
            )
            == observation.point.frequency_mhz
        ):
            self.bridge_frontier = None
        trial_id = trial.get("trial_id")
        self.active_trial = None
        self.derating = None
        self.phase = TimingMarginPhase.QUALIFIED
        return self._decision(
            True,
            "qualified",
            None,
            f"Timing-margin trial {trial_id} qualified "
            f"{observation.point.frequency_mhz}MHz/"
            f"{observation.point.voltage_mv}mV with productive domains, "
            "acceptable errors, settled thermal evidence"
            + (
                ", and an A-B-A drift check."
                if trial.get("aba_verified")
                else "."
            ),
            trial_id=trial_id,
            comparison=comparison,
            learned_floor=self.learned_floors[floor_key],
        )

    def _domain_target(self, trial: dict, point: OperatingPoint, stage: str, now: float,
                       reason: str, action: str = "voltage_probe") -> TimingMarginDecision:
        trial.update(target=point.as_dict(), stage=stage, rung_started_at_epoch=now,
                     confirmations=0, healthy_seconds=0, thermal_history=[])
        trial.pop("pause_reason", None)
        self.active_trial = trial
        self.phase = TimingMarginPhase.PROBE
        return self._decision(True, action, point, reason, trial_id=trial.get("trial_id"))

    def _retry_fits(self, trial: dict, anchor: OperatingPoint, now: float) -> bool:
        """Reserve time for readbacks, one full lower-clock window and both confirmations."""
        origin = trial["origin"]
        clock_steps = math.ceil((int(origin["frequency_mhz"]) - anchor.frequency_mhz) / self.frequency_step_mhz)
        voltage_steps = math.ceil((int(trial["candidate_point"]["voltage_mv"]) - anchor.voltage_mv)
                                  / max(1, min(5, self.policy.voltage_step_mv)))
        window = max(180, self.policy.qualification_window_seconds)
        confirmations = max(2, int(trial.get("required_confirmations", self.policy.confirmation_windows)))
        settle = self.policy.write_settle_seconds
        diagnostic = max(60, min(90, self.policy.diagnostic_window_seconds))
        # Reserve the next voltage write. Each later step must fit again
        # against the original deadline using the actual elapsed time.
        preparation = settle + window + voltage_steps * (settle + diagnostic)
        if voltage_steps:
            preparation += 20 + self.policy.readback_seconds
        if voltage_steps and now + preparation >= trial["started_at_epoch"] + STANDARD_MAX_SECONDS:
            return False
        required = preparation + window * confirmations + clock_steps * (settle + diagnostic)
        return now + required < trial["deadline_epoch"]

    def _retry_domain(self, trial: dict, observation: TuningObservation, now: float):
        anchor = trial.get("last_healthy") or {}
        payload = anchor.get("point") or {}
        verified = self._finite(anchor.get("verified_at_epoch"))
        origin = trial["origin"]
        if (not self.policy.domain_reapproach_enabled or trial.get("reapproach_count", 0)
                or verified is None or not 0 <= now - verified <= self.policy.evidence_ttl_seconds):
            return None
        try:
            safe = OperatingPoint(int(payload["frequency_mhz"]), int(payload["voltage_mv"]))
        except (KeyError, TypeError, ValueError):
            return None
        if not (self.min_frequency <= safe.frequency_mhz < int(origin["frequency_mhz"])
                and self.min_voltage <= safe.voltage_mv <= observation.point.voltage_mv):
            return None
        candidate_mv = int(trial["candidate_point"]["voltage_mv"])
        if self._pair_rejected(safe, observation, now):
            return None
        # The last rung has already passed voltage readback and all independent
        # safety gates. On a current-monitored board, lower only the clock if
        # replaying the whole ladder would leave no time to qualify the retry.
        # No voltage increase is permitted on this path.
        if not self._retry_fits(trial, safe, now):
            if self.output_current_policy is None or observation.point.voltage_mv != candidate_mv:
                return None
            safe = OperatingPoint(safe.frequency_mhz, candidate_mv)
            if not self._retry_fits(trial, safe, now) or self._pair_rejected(safe, observation, now):
                return None
        trial["reapproach_count"] = 1
        trial["retry_voltage_mv"] = candidate_mv
        return self._domain_target(trial, safe, "recovery_verify", now,
                                  f"Verify all domains at the previously healthy clock of {safe.frequency_mhz} MHz "
                                  f"at {safe.voltage_mv} mV before the single voltage-first retry.",
                                  "recovery_reapproach")

    def _observe_domain_trial(self, trial: dict, observation: TuningObservation,
                              signals: dict, now: float) -> TimingMarginDecision:
        stage = trial.get("stage", "candidate")
        strict = self.voltage_safety(observation, observation.point.voltage_mv)
        relaxed = self.voltage_safety(observation, observation.point.voltage_mv, settling=True)
        if not relaxed["eligible"]:
            return self._rollback_trial(trial, observation, now,
                                        "Domain diagnostic lost independent thermal/electrical headroom: " + "; ".join(relaxed["failed_gates"]), safety=relaxed)
        if not strict["eligible"]:
            trial["confirmations"] = 0
            trial["healthy_seconds"] = 0
            trial["pause_reason"] = "; ".join(strict["failed_gates"])
            self.phase = TimingMarginPhase.SETTLING
            return self._decision(True, "deferred", None,
                                  "Domain diagnostic is waiting for a settled thermal trend; no pair rejection and no upward step.",
                                  voltage_safety=strict, trial_id=trial.get("trial_id"))
        trial.pop("pause_reason", None)
        elapsed = now - float(trial.get("rung_started_at_epoch", now))
        minimum = max(60, min(90, self.policy.diagnostic_window_seconds))
        if self._window_seconds < minimum or elapsed < minimum:
            return self._decision(True, "hold", None, "Waiting for a fresh diagnostic window and verified setting readback.")
        healthy = self._recovery_healthy(observation, signals)
        baseline_actual = self._finite((trial.get("baseline") or {}).get("actual_voltage_mv"))
        actual = self._finite(observation.actual_voltage_mv)
        actual_delta = actual - baseline_actual if actual is not None and baseline_actual is not None else None
        applied = actual_delta is not None and actual_delta >= self.policy.min_actual_voltage_delta_mv
        prior_actual = self._finite(trial.get("prior_rung_actual_mv"))
        if stage in ("candidate", "qualifying") and prior_actual is not None:
            applied = applied and actual - prior_actual >= self.policy.min_actual_voltage_delta_mv
        comparison = {"candidate": self._snapshot(observation, signals),
                      "all_domain_health": healthy,
                      "actual_voltage_delta_mv": actual_delta,
                      "actual_voltage_change_verified": applied}
        if stage in ("recovery_verify", "voltage_prepare", "reapproach"):
            if not healthy:
                return self._rollback_trial(trial, observation, now,
                                            "The single verified recovery/reapproach failed; no further upward search is permitted.", comparison=comparison)
            if stage == "recovery_verify" and self._window_seconds < max(180, self.policy.qualification_window_seconds):
                return self._decision(True, "hold", None, "Verifying the prior healthy anchor with a full fresh window.")
            candidate_voltage = int(trial["retry_voltage_mv"])
            if candidate_voltage != int(trial["candidate_point"]["voltage_mv"]):
                return self._rollback_trial(trial, observation, now, "Unverified retry voltage.", reject_pair=False)
            if stage == "voltage_prepare":
                prior = self._finite(trial.get("prepare_prior_actual_mv"))
                if prior is None or actual - prior < self.policy.min_actual_voltage_delta_mv:
                    return self._rollback_trial(trial, observation, now,
                                                "Voltage preparation readback did not demonstrate the requested VCORE increase.",
                                                comparison=comparison, reject_pair=False)
            if observation.point.voltage_mv < candidate_voltage:
                voltage = min(candidate_voltage, observation.point.voltage_mv + min(5, self.policy.voltage_step_mv))
                safety = self.voltage_safety(observation, voltage)
                prepare = OperatingPoint(observation.point.frequency_mhz, voltage)
                if (not safety["eligible"] or self._pair_rejected(prepare, observation, now)
                        or now >= trial["started_at_epoch"] + STANDARD_MAX_SECONDS):
                    return self._rollback_trial(trial, observation, now, "Voltage preparation blocked by headroom, cooldown or time budget.", safety=safety, reject_pair=False)
                blocked = self._guard_step(observation, now, domain=True)
                if blocked:
                    return blocked
                trial["prepare_prior_actual_mv"] = actual
                return self._domain_target(trial, prepare,
                                           "voltage_prepare", now,
                                           "Verified healthy lower-frequency operation; prepare candidate voltage before raising frequency.",
                                           "voltage_prepare")
            origin_frequency = int(trial["origin"]["frequency_mhz"])
            if observation.point.frequency_mhz < origin_frequency:
                trial.pop("prior_rung_actual_mv", None)
                next_frequency = min(origin_frequency, observation.point.frequency_mhz + self.frequency_step_mhz)
                retry = OperatingPoint(next_frequency, candidate_voltage)
                if not applied or self._pair_rejected(retry, observation, now):
                    return self._rollback_trial(trial, observation, now, "Retry lacks verified voltage or the pair is cooling down.", reject_pair=False)
                if self.output_current_policy is not None:
                    predicted = self.current_forecast.for_window(observation, next_frequency, candidate_voltage)
                    if predicted is None or predicted >= self.output_current_policy.warning_a:
                        return self._rollback_trial(trial, observation, now, "Retry would exceed the regulator current reserve.", reject_pair=False)
                return self._domain_target(trial, retry, "reapproach", now,
                                           "Candidate voltage is established at a verified healthy point; approach the original clock in a bounded frequency step.",
                                           "frequency_reapproach")
            # At the original clock the normal two-window qualification applies.
            stage = "candidate"

        if not applied:
            # A readback/telemetry failure is not evidence that more VCORE works.
            return self._rollback_trial(trial, observation, now,
                                        "Requested VCORE change was not verified; aborting inconclusive diagnostic without learning a failure.",
                                        comparison=comparison, reject_pair=False)
        if healthy:
            trial["stage"] = "qualifying"
            self.phase = TimingMarginPhase.CONFIRM
            if self._window_seconds >= max(180, self.policy.qualification_window_seconds):
                trial["confirmations"] = int(trial.get("confirmations", 0)) + 1
                trial["healthy_seconds"] = float(trial.get("healthy_seconds", 0)) + self._window_seconds
                history = list(trial.get("thermal_history") or [])
                history.append({"timestamp_epoch": now, "asic_temp_c": self._round(observation.asic_temp_c),
                                "vr_temp_c": self._round(observation.vr_temp_c)})
                trial["thermal_history"] = history[-self.policy.thermal_regression_windows:]
            required = max(2, int(trial.get("required_confirmations", self.policy.confirmation_windows)),
                           int(self._cooling_pressure(observation)["confirmation_windows"]))
            trial["required_confirmations"] = required
            if int(trial.get("confirmations", 0)) >= required:
                return self._qualify_trial(trial, observation, comparison, now)
            return self._decision(True, "hold", None,
                                  f"Recovered domains are provisional; require {required} complete healthy windows of at least 180 seconds (no return to a collapsed baseline).",
                                  comparison=comparison, trial_id=trial.get("trial_id"))
        trial["confirmations"] = 0
        trial["healthy_seconds"] = 0
        trial["stage"] = "candidate"
        if int(trial.get("reapproach_count", 0)):
            return self._rollback_trial(trial, observation, now, "Domain recovery failed after the one permitted reapproach.", comparison=comparison)
        origin_voltage = int(trial["origin"]["voltage_mv"])
        step = min(5, int(self._cooling_pressure(observation)["voltage_step_mv"]))
        next_voltage = observation.point.voltage_mv + step
        attempted = list(trial.get("attempted_voltages_mv") or [])
        limits = self._domain_limits(trial)
        stop_reason = f"Domain recovery reached {len(attempted)} steps and +{observation.point.voltage_mv - origin_voltage} mV."
        if next_voltage > self.max_voltage:
            stop_reason = f"The next step exceeds the {self.max_voltage} mV limit."
        elif now >= trial["started_at_epoch"] + STANDARD_MAX_SECONDS:
            stop_reason = "The voltage search reached its time limit."
        elif next_voltage <= origin_voltage + limits["max_boost_mv"] and len(attempted) < limits["max_steps"]:
            target = OperatingPoint(observation.point.frequency_mhz, next_voltage)
            safety = self.voltage_safety(observation, next_voltage)
            if safety["eligible"] and not self._pair_rejected(target, observation, now):
                blocked = self._guard_step(observation, now, domain=True)
                if blocked:
                    return blocked
                trial["attempted_voltages_mv"] = attempted + [next_voltage]
                trial["prior_rung_actual_mv"] = actual
                trial["candidate_point"] = target.as_dict()
                trial["boost_mv"] = next_voltage - origin_voltage
                return self._domain_target(trial, target, "candidate", now,
                                           f"Domains have not qualified. Testing {next_voltage} mV at {target.frequency_mhz} MHz "
                                           f"(step {len(attempted) + 1} of {limits['max_steps']}, +{trial['boost_mv']} mV).")
            if safety["eligible"]:
                stop_reason = f"The {next_voltage} mV point is cooling down."
            else:
                stop_reason = "Voltage increase blocked. " + ". ".join(safety["failed_gates"])
        retry = self._retry_domain(trial, observation, now)
        if retry is not None:
            return retry
        return self._rollback_trial(trial, observation, now,
                                    f"{stop_reason} No eligible retry remains. Lowering the clock and restoring voltage.",
                                    comparison=comparison)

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

        expired = self.poll_deadline(now=now, observation=observation)
        if expired is not None:
            return expired
        prior = self._finite(trial.get("last_observation_epoch"))
        if prior is not None and now <= prior:
            return self._decision(True, "hold", None, "Duplicate or stale timing evidence cannot advance the episode.")
        if prior is not None and now - prior + 0.001 < self._window_seconds:
            return self._decision(True, "inconclusive", None, "Overlapping timing windows cannot qualify independent recovery evidence.")
        trial["last_observation_epoch"] = now
        if problem := self._telemetry_problem(observation):
            return self._decision(True, "inconclusive", None, f"Timing diagnostic on hold. {problem}")
        if trial.get("stage") == "deferred_start":
            if self._fully_healthy(signals):
                self.active_trial = None
                self.phase = TimingMarginPhase.IDLE
                return self._decision(True, "hold", None, "Timing symptom cleared while deferred; no voltage test or failure was learned.")
            return self._start_probe(observation, signals, now)
        if trial.get("kind") == "domain_recovery":
            return self._observe_domain_trial(trial, observation, signals, now)

        stage = str(trial.get("stage") or "candidate")
        origin_data = trial.get("origin") or {}
        origin = OperatingPoint(
            int(origin_data.get("frequency_mhz", observation.point.frequency_mhz)),
            int(origin_data.get("voltage_mv", self.min_voltage)),
        )
        candidate_data = trial.get("candidate_point") or target.as_dict()
        candidate = OperatingPoint(
            int(candidate_data.get("frequency_mhz", target.frequency_mhz)),
            int(candidate_data.get("voltage_mv", target.voltage_mv)),
        )

        full_window = (observation.window_kind == "qualification"
                       and self._window_seconds >= max(180, self.policy.qualification_window_seconds))
        if stage == "return_baseline":
            if not full_window:
                return self._decision(True, "hold", None, "Waiting for a full A-B-A return window.")
            safety = self.voltage_safety(
                observation,
                origin.voltage_mv,
                settling=True,
            )
            if not safety["eligible"]:
                reason = (
                    "A-B-A baseline return encountered a hard safety failure; "
                    "derating before any learned floor is accepted. "
                    + "; ".join(safety["failed_gates"])
                )
                return self._rollback_trial(
                    trial, observation, now, reason, safety=safety
                )
            returned_snapshot = self._snapshot(observation, signals)
            baseline_issues = self._snapshot_issue_categories(
                trial.get("baseline") or {}
            )
            returned_issues = self._issue_categories(signals)
            reproduced_issues = sorted(baseline_issues & returned_issues)
            if not reproduced_issues:
                trial_id = trial.get("trial_id")
                self.active_trial = None
                self.derating = None
                self.phase = TimingMarginPhase.HOLD
                return self._decision(
                    True,
                    "aba_inconclusive",
                    None,
                    "A-B-A baseline return did not reproduce any original "
                    "timing-margin symptom. The VCORE candidate is not being "
                    "learned because its apparent improvement may have been "
                    "environmental or workload drift.",
                    trial_id=trial_id,
                    baseline_issue_categories=sorted(baseline_issues),
                    returned_issue_categories=sorted(returned_issues),
                    baseline_after=returned_snapshot,
                )
            blocked = self._guard_step(observation, now, restoring=True)
            if blocked:
                return blocked
            trial["return_baseline"] = returned_snapshot
            trial["reproduced_issue_categories"] = reproduced_issues
            trial["aba_verified"] = True
            trial["stage"] = "restore_candidate"
            trial["target"] = candidate.as_dict()
            trial["settling_windows_remaining"] = min(
                1, self.policy.settling_windows
            )
            trial["thermal_history"] = []
            self.active_trial = trial
            self.phase = TimingMarginPhase.RESTORE
            return self._decision(
                True,
                "restore_candidate",
                candidate,
                f"A-B-A drift baseline captured at {origin.frequency_mhz}MHz/"
                f"{origin.voltage_mv}mV; restoring the qualified candidate "
                f"{candidate.frequency_mhz}MHz/{candidate.voltage_mv}mV for "
                "a final hard-safety verification.",
                trial_id=trial.get("trial_id"),
                baseline_after=trial["return_baseline"],
                reproduced_issue_categories=reproduced_issues,
            )

        settling_remaining = max(
            0, int(trial.get("settling_windows_remaining", 0))
        )
        history = list(trial.get("thermal_history") or [])
        if settling_remaining <= 0:
            history.append(
                {
                    "timestamp_epoch": now,
                    "asic_temp_c": self._round(observation.asic_temp_c, 6),
                    "vr_temp_c": self._round(observation.vr_temp_c, 6),
                }
            )
            history = history[-self.policy.thermal_regression_windows :]
        regression_asic = self._thermal_regression_slope(
            history, "asic_temp_c"
        )
        regression_vr = self._thermal_regression_slope(
            history, "vr_temp_c"
        )
        regression_required = self.policy.settling_windows > 0
        relaxed_for_settling = bool(
            settling_remaining > 0
            or (regression_required and len(history) < 2)
        )
        safety = self.voltage_safety(
            observation,
            target.voltage_mv,
            settling=relaxed_for_settling,
            asic_slope_override=regression_asic,
            vr_slope_override=regression_vr,
        )
        trial["thermal_history"] = history
        trial["thermal_regression"] = {
            "asic_slope_c_per_min": self._round(regression_asic, 6),
            "vr_slope_c_per_min": self._round(regression_vr, 6),
            "sample_count": len(history),
        }
        if not safety["eligible"]:
            reason = (
                "Timing-margin voltage trial lost "
                + (
                    "hard safety headroom during thermal settling"
                    if relaxed_for_settling
                    else "settled thermal/electrical safety headroom"
                )
                + "; rolling voltage back and derating. "
                + "; ".join(safety["failed_gates"])
            )
            return self._rollback_trial(
                trial, observation, now, reason, safety=safety
            )

        if settling_remaining > 0:
            trial["settling_windows_remaining"] = settling_remaining - 1
            if trial["settling_windows_remaining"] == 0:
                trial["thermal_history"] = []
            self.active_trial = trial
            self.phase = TimingMarginPhase.SETTLING
            return self._decision(
                True,
                "hold",
                None,
                f"Timing-margin voltage trial is thermally settling at "
                f"{observation.point.frequency_mhz}MHz/"
                f"{observation.point.voltage_mv}mV; "
                f"{trial['settling_windows_remaining']} stabilization "
                "window(s) remain. Hard safety gates remain active.",
                trial_id=trial.get("trial_id"),
                voltage_safety=safety,
            )
        if regression_required and len(history) < 2:
            self.active_trial = trial
            self.phase = TimingMarginPhase.SETTLING
            return self._decision(
                True,
                "hold",
                None,
                f"Timing-margin voltage trial completed its configured settling "
                f"interval at {observation.point.frequency_mhz}MHz/"
                f"{observation.point.voltage_mv}mV; collecting one additional "
                "window so steady-state thermal slope is based on multiple "
                "completed windows.",
                trial_id=trial.get("trial_id"),
                voltage_safety=safety,
            )

        if not full_window:
            return self._decision(True, "hold", None, "Settling reads cannot confirm a timing floor.")
        baseline_actual = self._finite(
            (trial.get("baseline") or {}).get("actual_voltage_mv")
        )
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
        comparison["thermal_regression"] = dict(
            trial.get("thermal_regression") or {}
        )
        comparison["baseline_after"] = trial.get("return_baseline")
        if not actual_applied:
            successful = False
            partial = False

        if stage == "restore_candidate":
            if successful and actual_applied:
                return self._qualify_trial(
                    trial, observation, comparison, now
                )
            reason = (
                "A-B-A candidate restore did not reproduce the qualified "
                "all-domain response; rolling back and derating."
            )
            return self._rollback_trial(
                trial,
                observation,
                now,
                reason,
                safety=safety,
                comparison=comparison,
            )

        if successful and actual_applied:
            trial["confirmations"] = int(trial.get("confirmations", 0)) + 1
            trial["healthy_seconds"] = float(trial.get("healthy_seconds", 0)) + self._window_seconds
            required_confirmations = int(
                trial.get(
                    "required_confirmations",
                    self.policy.confirmation_windows,
                )
            )
            self.phase = TimingMarginPhase.CONFIRM
            if trial["confirmations"] < required_confirmations:
                self.active_trial = trial
                return self._decision(
                    True,
                    "hold",
                    None,
                    f"Timing-margin probe restored a qualified all-domain response; "
                    f"confirming window {trial['confirmations']}/"
                    f"{required_confirmations} at "
                    f"{observation.point.frequency_mhz}MHz/"
                    f"{observation.point.voltage_mv}mV.",
                    trial_id=trial.get("trial_id"),
                    comparison=comparison,
                )
            if self.policy.aba_verification_enabled:
                trial["candidate_point"] = observation.point.as_dict()
                trial["candidate_comparison"] = comparison
                trial["stage"] = "return_baseline"
                trial["target"] = origin.as_dict()
                self.active_trial = trial
                self.phase = TimingMarginPhase.RETURN
                return self._decision(
                    True,
                    "return_to_baseline",
                    origin,
                    f"Timing-margin candidate passed settled confirmation at "
                    f"{observation.point.frequency_mhz}MHz/"
                    f"{observation.point.voltage_mv}mV; returning once to "
                    f"{origin.voltage_mv}mV for an A-B-A drift check before "
                    "learning the voltage floor.",
                    trial_id=trial.get("trial_id"),
                    comparison=comparison,
                )
            return self._qualify_trial(
                trial, observation, comparison, now
            )

        if partial:
            trial["no_improvement_steps"] = 0
        else:
            trial["no_improvement_steps"] = int(
                trial.get("no_improvement_steps", 0)
            ) + 1

        origin_voltage = origin.voltage_mv
        current_boost = observation.point.voltage_mv - origin_voltage
        current_pressure = self._cooling_pressure(observation)
        initial_pressure = trial.get("cooling_pressure") or {}
        pressure_during_trial = bool(initial_pressure.get("active") or current_pressure["active"])
        voltage_step = self.policy.voltage_step_mv
        if initial_pressure.get("high_duty", initial_pressure.get("active")) or current_pressure["high_duty"]:
            voltage_step = max(
                1,
                min(
                    voltage_step,
                    self.policy.cooling_pressure_voltage_step_mv,
                ),
            )
        if pressure_during_trial:
            trial["required_confirmations"] = max(
                int(
                    trial.get(
                        "required_confirmations",
                        self.policy.confirmation_windows,
                    )
                ),
                self.policy.confirmation_windows
                + self.policy.cooling_pressure_extra_confirmations,
            )
        next_voltage = observation.point.voltage_mv + voltage_step
        can_continue = (
            next_voltage <= self.max_voltage
            and current_boost + voltage_step
            <= self.policy.max_probe_boost_mv
            and (
                partial
                or trial["no_improvement_steps"]
                <= self.policy.max_no_improvement_steps
            )
        )
        if can_continue:
            next_safety = self.voltage_safety(
                observation,
                next_voltage,
                settling=True,
            )
            can_continue = next_safety["eligible"]
        else:
            next_safety = safety

        if can_continue:
            blocked = self._guard_step(observation, now, comparison=comparison)
            if blocked:
                return blocked
            next_point = OperatingPoint(
                observation.point.frequency_mhz, next_voltage
            )
            trial["target"] = next_point.as_dict()
            trial["candidate_point"] = next_point.as_dict()
            trial["stage"] = "candidate"
            trial["boost_mv"] = next_voltage - origin_voltage
            trial["confirmations"] = 0
            trial["healthy_seconds"] = 0
            trial["settling_windows_remaining"] = (
                self.policy.settling_windows
            )
            trial["thermal_history"] = []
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
                f"{voltage_step}mV step at the same "
                f"{next_point.frequency_mhz}MHz ({next_point.voltage_mv}mV total, "
                f"+{trial['boost_mv']}mV from baseline) with a fresh thermal "
                "settling interval.",
                trial_id=trial.get("trial_id"),
                comparison=comparison,
                voltage_safety=next_safety,
            )

        reason = (
            f"Bounded timing-margin voltage diagnosis did not produce a qualified "
            f"all-domain result within +{current_boost}mV. The failed pair is "
            "entering adaptive cooldown and frequency will be reduced."
        )
        return self._rollback_trial(
            trial,
            observation,
            now,
            reason,
            safety=safety,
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
        self, observation: TuningObservation, signals: dict, now: float, *, retreat_frequency=None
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
        if (self.output_current_policy and signals["domain_collapsed"]
                and isinstance(retreat_frequency, int) and not self.pending_rollback
                and self.min_frequency <= retreat_frequency < target.frequency_mhz
                and 0 < observation.point.frequency_mhz - retreat_frequency <= 25
                and target.voltage_mv == observation.point.voltage_mv):
            recent = OperatingPoint(retreat_frequency, observation.point.voltage_mv)
            if self.resume_allowed(recent, now):
                target = recent
                derate_context += " Returning to this miner's recent clean clock at the same VCORE."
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
        window_seconds: Optional[float] = None,
        retreat_frequency: Optional[int] = None,
    ) -> TimingMarginDecision:
        now = time.time() if now is None else float(now)
        self.current_point = observation.point
        supplied_duration = window_seconds if window_seconds is not None else getattr(observation, "window_duration_seconds", None)
        duration = self._finite(supplied_duration)
        self._window_seconds = max(0.0, duration) if duration is not None else (180.0 if supplied_duration is None else 0.0)
        self._prune(now)
        signals = self._signals(observation)
        self.last_signal = signals
        record = self._record(observation, signals, now) if observation.valid else {}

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
        hard_fault = self._hard_fault_reason(observation)
        if hard_fault:
            return self.abort_for_safety(hard_fault, observation, now=now)
        if self.active_trial is not None:
            return self._observe_trial(observation, signals, now)
        if problem := self._telemetry_problem(observation):
            return self._decision(True, "inconclusive", None, f"Timing diagnostic on hold. {problem}")
        self._remember_healthy(observation, signals, now)
        if self.derating is not None:
            return self._next_derate(observation, signals, now, retreat_frequency=retreat_frequency)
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

    @classmethod
    def saved_point_allowed(cls, state: dict, point: OperatingPoint, now: float) -> bool:
        """Check a manual request without loading or rewriting the live worker's state."""
        key = cls._point_key(point)
        for name in ("episode_cooldowns", "rejected_pairs", "learned_floors"):
            table = state.get(name, {})
            if not isinstance(table, dict):
                return False
            if name != "learned_floors":
                if key in table:
                    item = table[key]
                    if not isinstance(item, dict):
                        return False
                    until = cls._finite(item.get("cooldown_until_epoch"))
                    if until is None or until > now:
                        return False
                continue
            for item in table.values():
                if not isinstance(item, dict):
                    return False
                expiry = cls._finite(item.get("expires_at_epoch"))
                frequency = cls._finite(item.get("frequency_mhz"))
                voltage = cls._finite(item.get("voltage_mv"))
                if None in (expiry, frequency, voltage):
                    return False
                if expiry > now and frequency <= point.frequency_mhz and voltage > point.voltage_mv:
                    return False
        return True

    def resume_allowed(self, point: OperatingPoint, now: float) -> bool:
        """Never skip a cooldown based on weather when resuming a worker."""
        if point.voltage_mv < self.minimum_voltage_for_frequency(point.frequency_mhz, now):
            return False
        key = self._point_key(point)
        return all((self._finite((table.get(key) or {}).get("cooldown_until_epoch")) or 0) <= now
                   for table in (self.episode_cooldowns, self.rejected_pairs))

    def bridge_clear(self, point: OperatingPoint, distance: int, now: float) -> bool:
        """A distant failed pair should not slow every recovery step below it."""
        for table in (self.episode_cooldowns, self.rejected_pairs):
            for item in table.values():
                target = item.get("point") or {}
                frequency = self._finite(target.get("frequency_mhz"))
                if (frequency is None or
                        (point.frequency_mhz <= frequency <= point.frequency_mhz + distance
                         and (self._finite(item.get("cooldown_until_epoch")) or 0) > now)):
                    return False
        return not any(point.frequency_mhz < f <= point.frequency_mhz + distance and v > point.voltage_mv
                       for f, v in self.learned_floor_entries())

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
            if observation.point.voltage_mv >= floor:
                return {"allowed": False, "redirected": False, "point": observation.point,
                        "reason": f"Undervolt would cross the learned {floor}mV timing floor."}
            cooling_pressure = self._cooling_pressure(observation)
            # A learned floor is a destination, not permission to jump VCORE
            # multiple rungs when the external fan has no duty telemetry.
            prepared_voltage = min(
                floor, observation.point.voltage_mv + int(cooling_pressure["voltage_step_mv"])
            )
            safety = self.voltage_safety(observation, prepared_voltage)
            if safety["eligible"]:
                # Prepare voltage at the current frequency first so only one
                # independent variable changes in this evidence window.
                return {
                    "allowed": True,
                    "redirected": True,
                    "point": OperatingPoint(
                        observation.point.frequency_mhz, prepared_voltage
                    ),
                    "reason": (
                        f"Incrementally preparing learned {floor}mV timing floor "
                        f"at {prepared_voltage}mV before entering "
                        f"{candidate.frequency_mhz}MHz"
                        + (
                            " under adaptive cooling-pressure limits."
                            if cooling_pressure["active"]
                            else "."
                        )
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
        self.derating = None
        self._healthy_streak = None
        self.phase = TimingMarginPhase.IDLE
        self.last_reason = reason
        self._persist()

    def learned_floor_entries(self, *, verified_only: bool = False) -> list[tuple[int, int]]:
        """All floors constrain clock steps. Only confirmed floors can justify a wider trial."""
        self._prune(time.time())
        return sorted(
            (
                int(item["frequency_mhz"]),
                int(item["voltage_mv"]),
            )
            for item in self.learned_floors.values()
            if not verified_only or (item.get("aba_verified") is True and item.get("provisional") is False)
        )

    def status(self) -> dict:
        now = time.time()
        self._prune(now)
        active = dict(self.active_trial) if self.active_trial else None
        if active:
            active["step_budget"] = self._step_budget(active, now,
                domain=active.get("kind") == "domain_recovery")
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
            "domain_limits": self._domain_limits(),
            "active_trial": active,
            "last_healthy": self.last_healthy,
            "context_history": list(self.context_history),
            "episode_cooldowns": list(self.episode_cooldowns.values()),
            "pending_rollback": self.pending_rollback.as_dict() if self.pending_rollback else None,
            "derating": dict(self.derating) if self.derating else None,
            "bridge_frontier": (
                dict(self.bridge_frontier)
                if self.bridge_frontier is not None
                else None
            ),
            "last_reason": self.last_reason,
            "last_signal": self.last_signal,
            "last_voltage_safety": self.last_safety,
            "last_decision": self.last_decision,
            "learned_voltage_floors": sorted(
                (dict(item,
                      age_seconds=(max(0, int(now - float(item["qualified_at_epoch"])))
                                   if self._finite(item.get("qualified_at_epoch")) is not None else None),
                      remaining_seconds=max(0, math.ceil(float(item["expires_at_epoch"]) - now)),
                      verified=item.get("aba_verified") is True and item.get("provisional") is False)
                 for item in self.learned_floors.values()),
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
        self.episode_cooldowns = {
            key: item for key, item in self.episode_cooldowns.items()
            if (self._finite(item.get("expires_at_epoch") or item.get("cooldown_until_epoch")) or 0) > now
        }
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
                self.policy.retry_max_cooldown_seconds,
            )
        }

    def _state_payload(self) -> dict:
        return {
            "version": self.STATE_VERSION,
            "saved_at_epoch": time.time(),
            "records": self.records,
            "learned_floors": self.learned_floors,
            "rejected_pairs": self.rejected_pairs,
            "bridge_frontier": self.bridge_frontier,
            "active_trial": self.active_trial,
            "last_healthy": self.last_healthy,
            "context_history": list(self.context_history),
            "episode_cooldowns": self.episode_cooldowns,
            "pending_rollback": self.pending_rollback.as_dict() if self.pending_rollback else None,
            "rollback_reference": self.rollback_reference,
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
            try:
                saved_version = int(payload.get("version", 1))
            except (TypeError, ValueError):
                saved_version = 1
            self._state_upgrade_loaded = saved_version < self.STATE_VERSION
            saved_context = payload.get("device_context")
            saved_fingerprint = (
                saved_context.get("fingerprint")
                if isinstance(saved_context, dict)
                else None
            )
            current_fingerprint = self.device_context.get("fingerprint")
            history = payload.get("context_history")
            self.context_history = list(history[-5:]) if isinstance(history, list) else []
            cooling_changed = any(
                name in self.device_context
                and (saved_context if isinstance(saved_context, dict) else {}).get(name) != self.device_context[name]
                for name in ("cooling_profile", "current_warning_a", "current_hard_limit_a")
            )
            if (
                cooling_changed or (saved_fingerprint
                and current_fingerprint
                and str(saved_fingerprint) != str(current_fingerprint))
            ):
                self.context_history.append({
                    "device_context": saved_context,
                    "saved_at_epoch": payload.get("saved_at_epoch"),
                    "learned_floors": payload.get("learned_floors") or {},
                    "rejected_pairs": payload.get("rejected_pairs") or {},
                    "retired_reason": "firmware/capability or cooling context changed",
                })
                self.context_history = self.context_history[-5:]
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
            if saved_version < 6 and self.learned_floors:
                self.context_history.append({
                    "device_context": saved_context,
                    "saved_at_epoch": payload.get("saved_at_epoch"),
                    "learned_floors": self.learned_floors,
                    "retired_reason": "legacy floors require new sustained domain/yield qualification",
                })
                self.context_history = self.context_history[-5:]
                self.learned_floors = {}
            self.rejected_pairs = dict(payload.get("rejected_pairs") or {})
            self.episode_cooldowns = dict(payload.get("episode_cooldowns") or {})
            pending = payload.get("pending_rollback")
            if isinstance(pending, dict):
                frequency = int(pending.get("frequency_mhz") or 0)
                voltage = int(pending.get("voltage_mv") or 0)
                if frequency > 0 and voltage > 0:
                    self.rollback_reference = self._readback_reference(payload.get("rollback_reference"))
                    self.pending_rollback = OperatingPoint(
                        max(self.min_frequency, min(frequency, self.max_frequency)),
                        max(self.min_voltage, min(voltage, self.max_voltage)),
                    )
            loaded_frontier = payload.get("bridge_frontier")
            self.bridge_frontier = (
                dict(loaded_frontier)
                if isinstance(loaded_frontier, dict)
                else None
            )
            # The prior rejection policy applied the tight steady-state slope
            # gate immediately after a VCORE change. Settling-aware policy v2
            # cannot treat those failures as causal frontier evidence. Preserve
            # their reason for audit, but retire their cooldown and count so the
            # corrected bounded trial receives fresh evidence.
            migrated_rejections = False
            for item in self.rejected_pairs.values():
                if not isinstance(item, dict):
                    continue
                try:
                    policy_version = int(
                        item.get("rejection_policy_version", 1)
                    )
                except (TypeError, ValueError):
                    policy_version = 1
                if policy_version >= self.REJECTION_POLICY_VERSION:
                    continue
                item["superseded_failures"] = int(
                    item.get("failures", 0)
                )
                item["failures"] = 0
                item["cooldown_seconds"] = 0
                item["cooldown_until_epoch"] = 0.0
                item["superseded_by_rejection_policy_version"] = (
                    self.REJECTION_POLICY_VERSION
                )
                migrated_rejections = True
            if isinstance(self.bridge_frontier, dict):
                try:
                    frontier_policy_version = int(
                        self.bridge_frontier.get(
                            "rejection_policy_version", 1
                        )
                    )
                except (TypeError, ValueError):
                    frontier_policy_version = 1
                if frontier_policy_version < self.REJECTION_POLICY_VERSION:
                    self.bridge_frontier = None
                    migrated_rejections = True
            if migrated_rejections:
                self._state_upgrade_loaded = True
            self.trial_sequence = max(0, int(payload.get("trial_sequence", 0)))
            self.last_reason = str(
                payload.get("last_reason")
                or "restored timing-margin evidence"
            )
            now = time.time()
            anchor = payload.get("last_healthy")
            if isinstance(anchor, dict):
                verified = self._finite(anchor.get("verified_at_epoch"))
                if verified is not None and 0 <= now - verified <= self.policy.evidence_ttl_seconds:
                    self.last_healthy = dict(anchor)
            trial = payload.get("active_trial")
            if isinstance(trial, dict):
                origin = trial.get("origin")
                target = trial.get("target")
                started = self._finite(trial.get("started_at_epoch"))
                maximum_age = min(
                    self.policy.evidence_ttl_seconds,
                    self._episode_seconds(trial),
                )
                try:
                    origin_frequency = int(origin["frequency_mhz"])
                    origin_voltage = int(origin["voltage_mv"])
                    target_frequency = int(target["frequency_mhz"])
                    target_voltage = int(target["voltage_mv"])
                    candidate_payload = trial.get("candidate_point") or target
                    candidate_frequency = int(
                        candidate_payload["frequency_mhz"]
                    )
                    candidate_voltage = int(candidate_payload["voltage_mv"])
                except (KeyError, TypeError, ValueError):
                    origin_frequency = origin_voltage = -1
                    target_frequency = target_voltage = -1
                    candidate_frequency = candidate_voltage = -1
                stage = str(trial.get("stage") or "candidate")
                target_valid = bool(
                    target_frequency == origin_frequency
                    and (
                        (
                            stage == "return_baseline"
                            and target_voltage == origin_voltage
                        )
                        or (
                            stage != "return_baseline"
                            and origin_voltage < target_voltage <= self.max_voltage
                        )
                    )
                )
                if stage == "deferred_start":
                    target_valid = target_frequency == origin_frequency and target_voltage == origin_voltage
                if stage in ("recovery_verify", "voltage_prepare", "reapproach"):
                    target_valid = bool(
                        int(trial.get("reapproach_count", 0)) == 1
                        and self.min_frequency <= target_frequency <= origin_frequency
                        and self.min_voltage <= target_voltage <= candidate_voltage
                    )
                deferred = stage == "deferred_start"
                attempted = trial.get("attempted_voltages_mv") or []
                domain = trial.get("kind") == "domain_recovery"
                limits = self._domain_limits(trial) if domain else {
                    "max_boost_mv": min(25, self.policy.max_probe_boost_mv),
                    "max_steps": min(5, self.policy.max_episode_voltage_steps),
                }
                # Validate structure separately from age. Dropping an expired
                # episode here would grant a fresh voltage ladder from its last
                # candidate after restart. Retain it for poll_deadline(), which
                # contains it before any further search and records a separate
                # exhaustion cooldown. This also fails closed on clock rollback.
                trial_valid = bool(
                    started is not None
                    and self.min_frequency
                    <= origin_frequency
                    <= self.max_frequency
                    and self.min_voltage <= origin_voltage <= self.max_voltage
                    and target_valid
                    and stage in {"candidate", "qualifying", "deferred_start", "recovery_verify",
                                  "voltage_prepare", "reapproach", "return_baseline", "restore_candidate"}
                    and candidate_frequency == origin_frequency
                    and (origin_voltage <= candidate_voltage if deferred else origin_voltage < candidate_voltage)
                    and candidate_voltage <= self.max_voltage
                    and isinstance(trial.get("baseline"), dict)
                )
                if trial_valid:
                    self.active_trial = dict(trial)
                    if domain:
                        self.active_trial["domain_limits"] = limits
                    within_budget = (
                        candidate_voltage - origin_voltage <= limits["max_boost_mv"]
                        and isinstance(attempted, list)
                        and len(attempted) <= limits["max_steps"]
                        and all(type(value) is int and origin_voltage < value <= candidate_voltage
                                for value in attempted)
                        and len(set(attempted)) == len(attempted)
                    )
                    if domain:
                        within_budget = within_budget and (
                            (deferred and not attempted and candidate_voltage == origin_voltage)
                            or (not deferred and attempted and attempted[-1] == candidate_voltage
                                and all(0 < end - start <= 5 for start, end in
                                        zip([origin_voltage] + attempted[:-1], attempted)))
                        )
                        if stage in ("recovery_verify", "voltage_prepare", "reapproach"):
                            within_budget = within_budget and trial.get("retry_voltage_mv") == candidate_voltage
                        elif not deferred:
                            within_budget = within_budget and target_voltage == candidate_voltage
                    # State version 3 did not persist the richer trial-stage
                    # evidence.  Preserve the in-flight diagnosis while
                    # requiring the newly configured settling/verification
                    # behavior after an upgrade.
                    self.active_trial.setdefault("stage", stage)
                    self.active_trial.setdefault(
                        "candidate_point", candidate_payload
                    )
                    self.active_trial.setdefault(
                        "settling_windows_remaining",
                        self.policy.settling_windows,
                    )
                    self.active_trial.setdefault("thermal_history", [])
                    self.active_trial.setdefault("aba_verified", False)
                    self.active_trial["deadline_epoch"] = min(
                        self._finite(trial.get("deadline_epoch")) or started + maximum_age,
                        started + maximum_age,
                    )
                    self.active_trial.setdefault("rung_started_at_epoch", now)
                    self.active_trial.setdefault("reapproach_count", 0)
                    # A restart cannot splice two disconnected windows into a
                    # qualification, or repeat an old unsafe baseline return.
                    self.active_trial["confirmations"] = 0
                    self.active_trial["healthy_seconds"] = 0
                    if not within_budget or (domain and stage == "return_baseline"):
                        # A tightened policy, broken step history or legacy
                        # return to a collapsed origin may only roll back.
                        self.active_trial["deadline_epoch"] = min(
                            now, self.active_trial["deadline_epoch"]
                        )
                    requested_phase = str(payload.get("phase") or "")
                    phase_map = {
                        phase.value: phase
                        for phase in (
                            TimingMarginPhase.PROBE,
                            TimingMarginPhase.SETTLING,
                            TimingMarginPhase.CONFIRM,
                            TimingMarginPhase.RETURN,
                            TimingMarginPhase.RESTORE,
                        )
                    }
                    self.phase = phase_map.get(
                        requested_phase,
                        TimingMarginPhase.PROBE,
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
