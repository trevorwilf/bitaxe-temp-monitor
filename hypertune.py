"""Noise-aware, reversible optimizer for Bitaxe voltage/frequency tuning.

The optimizer deliberately contains no HTTP or device-control code.  It consumes
completed observation windows and returns an optional requested operating point.
The caller remains responsible for fast safety checks, fault recovery, applying a
decision, and resetting the optimizer whenever an external safety action changes the
device settings.

The search is intentionally conservative:

* Every challenger is bracketed by champion observations (A-B-A).
* A challenger must win repeatedly before it is promoted.
* Frequency steps shrink and reverse when marginal hashrate turns negative.
* Voltage is probed only after the frequency frontier is bracketed and only when
  telemetry indicates a cool, electrically healthy timing-margin problem.
* A hash-equivalent voltage step is kept as a *bridge* and the optimizer keeps
  climbing voltage one step at a time, re-probing the coarse frequency step at
  each level, for as long as every step stays inside the electrical/thermal
  gates.  The climb ends when a higher frequency wins, when a step is unsafe or
  loses hashrate, or when the voltage ceiling (``max_volt`` or
  ``hypertune_max_voltage_climb_mv``) is reached; a climb that never unlocked
  frequency rolls back to its origin.
* Once maximum sustainable hashrate is qualified, voltage/power are minimized under
  a fixed, noise-aware hashrate floor.
"""

from __future__ import annotations

import json
import math
import os
import statistics
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Dict, Iterable, List, NamedTuple, Optional, Tuple

from capabilities import CHIP_C_PER_W, OutputCurrentPolicy, clock_matches
from handoff import UpdateHandoff
from safety_governor import (
    PRESSURE_FRACTION, PROBE_FRACTION, high_fan_duty, power_fractions, verified_manual_full_fan,
    CurrentForecast, measured_step, projected_power_w, temperature_guardbands, temperature_trend,
)


# Bump whenever the win/qualification criteria change materially.  Durable
# "maximum" qualifications stamped with an older version are still valid soak
# evidence, but the optimizer must not park on them after a restart: it re-runs
# the frontier search under the current criteria instead.
OPTIMIZER_CRITERIA_VERSION = "2026-12-23.sensor-headroom"
# Warm reattachment still requires fresh health and readback checks.
# A checkpoint resumes a point, never a promotion, a win or a parked maximum.
MEASUREMENT_CRITERIA_VERSION = "2026-12-19.thermal-headroom"


class TunePhase(str, Enum):
    OBSERVE = "observe"
    COMMISSION_PREFLIGHT = "commission_preflight"
    COMMISSION_CHALLENGER = "commission_challenger"
    COMMISSION_RETURN = "commission_return"
    COMMISSION_ANCHOR = "commission_anchor"
    COMMISSION_COMPLETE = "commission_complete"
    COMMISSION_INCONCLUSIVE = "commission_inconclusive"
    COMMISSION_FAILED = "commission_failed"
    BASELINE = "baseline"
    MAXIMIZE = "maximize"
    MAX_CONFIRM = "max_confirm"
    MAXIMUM_SOAK = "maximum_soak"
    EFFICIENCY = "efficiency"
    EFFICIENCY_CONFIRM = "efficiency_confirm"
    HOLD = "hold"


class TrialRole(str, Enum):
    CHAMPION = "champion"
    CHALLENGER = "challenger"
    RETURN = "return_to_champion"


@dataclass(frozen=True, order=True)
class OperatingPoint:
    """Requested settings. Actual settings remain part of each observation."""

    frequency_mhz: int
    voltage_mv: int

    def as_dict(self) -> dict:
        return {
            "frequency_mhz": self.frequency_mhz,
            "voltage_mv": self.voltage_mv,
        }


class ShareCounters(NamedTuple):
    """A complete AxeOS snapshot. No pool messages are retained."""
    accepted: int
    rejected: int
    stale: int

    def follows(self, earlier: "ShareCounters") -> bool:
        return (self.accepted >= earlier.accepted and self.stale >= earlier.stale
                and self.rejected - self.stale >= earlier.rejected - earlier.stale)


@dataclass
class TuningObservation:
    point: OperatingPoint
    mean_hashrate_ghs: float
    median_hashrate_ghs: float
    p10_hashrate_ghs: float
    hashrate_mad_ghs: float
    actual_frequency_mhz: float
    actual_voltage_mv: float
    expected_hashrate_ghs: Optional[float] = None
    error_pct: Optional[float] = None
    power_w: Optional[float] = None
    joules_per_th: Optional[float] = None
    asic_temp_c: Optional[float] = None
    vr_temp_c: Optional[float] = None
    asic_temp_slope_c_per_min: Optional[float] = None
    vr_temp_slope_c_per_min: Optional[float] = None
    power_slope_w_per_min: Optional[float] = None
    min_input_voltage_mv: Optional[float] = None
    fan_speed_pct: Optional[float] = None
    fan_rpm: Optional[float] = None
    fan_auto: Optional[bool] = None
    domain_spread_ratio: Optional[float] = None
    domain_hashrates_ghs: Optional[Tuple[float, ...]] = None
    domain_p10_hashrates_ghs: Optional[Tuple[float, ...]] = None
    domain_near_zero_ratios: Optional[Tuple[float, ...]] = None
    domain_min_max_ratio: Optional[float] = None
    domain_min_median_ratio: Optional[float] = None
    collapsed_domain_indexes: Tuple[int, ...] = ()
    accepted_delta: Optional[int] = None
    rejected_delta: Optional[int] = None
    valid: bool = True
    mining_paused: Optional[bool] = None
    fault_active: Optional[bool] = None
    outdoor_temperature_c: Optional[float] = None
    outdoor_humidity_pct: Optional[float] = None
    outdoor_dew_point_c: Optional[float] = None
    outdoor_apparent_temperature_c: Optional[float] = None
    outdoor_temperature_slope_c_per_hour: Optional[float] = None
    weather_valid_ratio: Optional[float] = None
    asic_outdoor_delta_c: Optional[float] = None
    vr_outdoor_delta_c: Optional[float] = None
    sample_count: Optional[int] = None
    # Regulator output current, in amps, normalized only for a known capability.
    # Missing values remain unknown, never zero or inferred from reported power.
    output_current_a: Optional[float] = None
    output_current_p95_a: Optional[float] = None
    output_current_max_a: Optional[float] = None
    output_current_slope_a_per_min: Optional[float] = None
    window_duration_seconds: Optional[float] = None
    window_kind: str = "qualification"
    peak_power_w: Optional[float] = None
    peak_asic_temp_c: Optional[float] = None
    peak_vr_temp_c: Optional[float] = None
    vr_temp_range_c: Optional[float] = None
    asic_tail_slope_c_per_min: Optional[float] = None
    vr_tail_slope_c_per_min: Optional[float] = None
    thermal_horizon_seconds: Optional[float] = None
    # Aggregated windows flag missing hardware errors or domain samples even
    # when a display estimate is available from the share counters.
    asic_telemetry_complete: bool = True
    # Set only for continuous counters with an exact rejection breakdown.
    stale_delta: Optional[int] = None
    share_counts: Optional[ShareCounters] = None
    # Raw totals do not need a firmware-specific breakdown of stale shares.
    # Only populated for an uninterrupted window of measured 602 telemetry.
    work_totals: Optional[Tuple[int, int]] = None
    manual_full_fan_min_rpm: Optional[float] = None

    def work_follows(self, earlier: "TuningObservation") -> bool:
        """Reject a reset or rejected work between windows, including settling."""
        return bool(self.work_totals and earlier.work_totals and (self.accepted_delta or 0) > 0
                    and self.work_totals[0] - self.accepted_delta >= earlier.work_totals[0]
                    and self.work_totals[1] == earlier.work_totals[1] and self.rejected_delta == 0)

    def continuous_shares(self, earlier: Optional[ShareCounters]) -> bool:
        """Detect rejects and resets between two windows, even during a settling delay."""
        counts = self.share_counts
        return bool(earlier and counts and (self.accepted_delta or 0) > 0
                    and counts.accepted - self.accepted_delta >= earlier.accepted
                    and counts.rejected - earlier.rejected == self.rejected_delta
                    and counts.stale - earlier.stale == self.stale_delta)

    @property
    def hash_yield_per_mhz(self) -> Optional[float]:
        if self.actual_frequency_mhz <= 0:
            return None
        return self.median_hashrate_ghs / self.actual_frequency_mhz

    @property
    def expected_yield_ratio(self) -> Optional[float]:
        if not self.expected_hashrate_ghs or self.expected_hashrate_ghs <= 0:
            return None
        return self.median_hashrate_ghs / self.expected_hashrate_ghs

    def as_dict(self) -> dict:
        """Return the complete replay input for this evidence window."""
        return {
            "point": self.point.as_dict(),
            "mean_hashrate_ghs": self.mean_hashrate_ghs,
            "median_hashrate_ghs": self.median_hashrate_ghs,
            "p10_hashrate_ghs": self.p10_hashrate_ghs,
            "hashrate_mad_ghs": self.hashrate_mad_ghs,
            "sample_count": self.sample_count,
            "asic_telemetry_complete": self.asic_telemetry_complete,
            "window_duration_seconds": _rounded_or_none(self.window_duration_seconds),
            "window_kind": self.window_kind,
            "output_current_a": _rounded_or_none(self.output_current_a),
            "output_current_p95_a": _rounded_or_none(self.output_current_p95_a),
            "output_current_max_a": _rounded_or_none(self.output_current_max_a),
            "output_current_slope_a_per_min": _rounded_or_none(
                self.output_current_slope_a_per_min
            ),
            "actual_frequency_mhz": self.actual_frequency_mhz,
            "actual_voltage_mv": self.actual_voltage_mv,
            "expected_hashrate_ghs": self.expected_hashrate_ghs,
            "error_pct": self.error_pct,
            "power_w": self.power_w,
            "peak_power_w": self.peak_power_w,
            "joules_per_th": self.joules_per_th,
            "asic_temp_c": self.asic_temp_c,
            "vr_temp_c": self.vr_temp_c,
            "peak_asic_temp_c": self.peak_asic_temp_c,
            "peak_vr_temp_c": self.peak_vr_temp_c,
            "vr_temp_range_c": self.vr_temp_range_c,
            "asic_tail_slope_c_per_min": self.asic_tail_slope_c_per_min,
            "vr_tail_slope_c_per_min": self.vr_tail_slope_c_per_min,
            "thermal_horizon_seconds": self.thermal_horizon_seconds,
            "asic_temp_slope_c_per_min": self.asic_temp_slope_c_per_min,
            "vr_temp_slope_c_per_min": self.vr_temp_slope_c_per_min,
            "power_slope_w_per_min": self.power_slope_w_per_min,
            "min_input_voltage_mv": self.min_input_voltage_mv,
            "fan_speed_pct": self.fan_speed_pct,
            "fan_rpm": self.fan_rpm,
            "fan_auto": self.fan_auto,
            "domain_spread_ratio": self.domain_spread_ratio,
            "domain_hashrates_ghs": (
                list(self.domain_hashrates_ghs)
                if self.domain_hashrates_ghs is not None
                else None
            ),
            "domain_p10_hashrates_ghs": (
                list(self.domain_p10_hashrates_ghs)
                if self.domain_p10_hashrates_ghs is not None
                else None
            ),
            "domain_near_zero_ratios": (
                list(self.domain_near_zero_ratios)
                if self.domain_near_zero_ratios is not None
                else None
            ),
            "domain_min_max_ratio": self.domain_min_max_ratio,
            "domain_min_median_ratio": self.domain_min_median_ratio,
            "collapsed_domain_indexes": list(self.collapsed_domain_indexes),
            "accepted_delta": self.accepted_delta,
            "rejected_delta": self.rejected_delta,
            "stale_delta": self.stale_delta,
            "valid": self.valid,
            "mining_paused": self.mining_paused,
            "fault_active": self.fault_active,
            "outdoor_temperature_c": self.outdoor_temperature_c,
            "outdoor_humidity_pct": self.outdoor_humidity_pct,
            "outdoor_dew_point_c": self.outdoor_dew_point_c,
            "outdoor_apparent_temperature_c": self.outdoor_apparent_temperature_c,
            "outdoor_temperature_slope_c_per_hour": self.outdoor_temperature_slope_c_per_hour,
            "weather_valid_ratio": self.weather_valid_ratio,
            "asic_outdoor_delta_c": self.asic_outdoor_delta_c,
            "vr_outdoor_delta_c": self.vr_outdoor_delta_c,
            "hash_yield_per_mhz": self.hash_yield_per_mhz,
            "expected_yield_ratio": self.expected_yield_ratio,
        }


@dataclass
class OptimizerPolicy:
    enabled: bool = True
    efficiency_enabled: bool = True
    min_frequency_step_mhz: int = 5
    coarse_frequency_step_mhz: int = 25
    voltage_step_mv: int = 5
    # Maximum cumulative voltage (mV) a bridge climb may add above its origin
    # before rolling back when no frequency gain follows.  0 means the climb is
    # bounded only by max_volt and the live safety gates.
    max_voltage_climb_mv: int = 0
    challenger_confirmations: int = 2
    qualification_windows: int = 3
    noise_floor_pct: float = 0.5
    efficiency_hashrate_tolerance_pct: float = 0.0
    efficiency_noninferiority_margin_pct: float = 0.5
    maximum_soak_enabled: bool = False
    maximum_soak_require_restart_qualification: bool = True
    error_warning_pct: float = 0.05
    temperature_guardband_c: float = 2.0
    vr_temperature_guardband_c: float = 2.0
    max_temperature_slope_c_per_min: float = 0.25
    max_vr_temperature_slope_c_per_min: float = 0.25
    min_input_voltage_mv: float = 4750.0
    max_domain_spread_ratio: float = 0.50
    max_profile_observations: int = 100
    # High fan duty is cooling pressure, not an automatic safety failure.
    # Under pressure the optimizer uses direct thermal/electrical gates, smaller
    # steps, and additional confirmation instead of refusing every experiment.
    cooling_pressure_enabled: bool = True
    fan_telemetry_enabled: bool = True
    cooling_pressure_fan_pct: float = 90.0
    cooling_pressure_frequency_step_mhz: int = 5
    cooling_pressure_voltage_step_mv: int = 5
    cooling_pressure_extra_confirmations: int = 1
    cooling_pressure_temperature_guardband_c: float = 6.0
    cooling_pressure_vr_temperature_guardband_c: float = 10.0
    cooling_pressure_max_temperature_slope_c_per_min: float = 0.05
    cooling_pressure_max_vr_temperature_slope_c_per_min: float = 0.05
    voltage_probe_max_power_fraction: float = 0.95
    cooling_pressure_max_power_fraction: float = 0.95
    cooling_pressure_min_fan_rpm: float = 500.0
    sustained_search_enabled: bool = False

    @classmethod
    def from_config(cls, config: dict) -> "OptimizerPolicy":
        def integer(name: str, default: int, minimum: int = 1) -> int:
            try:
                return max(minimum, int(config.get(name, default)))
            except (TypeError, ValueError):
                return default

        def number(name: str, default: float, minimum: float = 0.0) -> float:
            try:
                value = float(config.get(name, default))
            except (TypeError, ValueError):
                return default
            return max(minimum, value) if math.isfinite(value) else default

        minimum_step = integer(
            "frequency_step",
            integer("hypertune_min_frequency_step_mhz", 5),
        )
        coarse_step = integer("hypertune_coarse_frequency_step_mhz", 25)
        coarse_step = max(minimum_step, coarse_step)
        fractions = power_fractions(config)
        return cls(
            enabled=bool(config.get("hypertune_enabled", True)),
            sustained_search_enabled=config.get("hypertune_sustained_search_enabled") is True,
            fan_telemetry_enabled=bool(config.get("fan_telemetry_enabled", True)),
            efficiency_enabled=bool(
                config.get("hypertune_efficiency_enabled", True)
            ),
            min_frequency_step_mhz=minimum_step,
            coarse_frequency_step_mhz=coarse_step,
            voltage_step_mv=integer(
                "hypertune_voltage_step_mv",
                integer("voltage_step", 5),
            ),
            max_voltage_climb_mv=integer("hypertune_max_voltage_climb_mv", 0, 0),
            challenger_confirmations=integer(
                "hypertune_challenger_confirmations", 2
            ),
            qualification_windows=integer("hypertune_qualification_windows", 3),
            noise_floor_pct=number("hypertune_noise_floor_pct", 0.5),
            efficiency_hashrate_tolerance_pct=number(
                "hypertune_efficiency_hashrate_tolerance_pct", 0.0
            ),
            efficiency_noninferiority_margin_pct=number(
                "hypertune_efficiency_noninferiority_margin_pct", 0.5
            ),
            maximum_soak_enabled=bool(
                config.get("hypertune_maximum_soak_enabled", True)
            ),
            maximum_soak_require_restart_qualification=bool(
                config.get(
                    "hypertune_maximum_soak_require_restart_qualification",
                    True,
                )
            ),
            error_warning_pct=number("hypertune_error_warning_pct", 0.05),
            temperature_guardband_c=number(
                "hypertune_temperature_guardband_c", 2.0
            ),
            vr_temperature_guardband_c=number(
                "hypertune_vr_temperature_guardband_c", 2.0
            ),
            max_temperature_slope_c_per_min=number(
                "hypertune_max_temperature_slope_c_per_min", 0.25
            ),
            max_vr_temperature_slope_c_per_min=number(
                "hypertune_max_vr_temperature_slope_c_per_min", 0.25
            ),
            min_input_voltage_mv=number(
                "recovery_min_input_voltage_mv", 4750.0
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
            cooling_pressure_frequency_step_mhz=integer(
                "hypertune_cooling_pressure_frequency_step_mhz", 5
            ),
            cooling_pressure_voltage_step_mv=integer(
                "hypertune_cooling_pressure_voltage_step_mv", 5
            ),
            cooling_pressure_extra_confirmations=integer(
                "hypertune_cooling_pressure_extra_confirmations", 1, 0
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
            voltage_probe_max_power_fraction=fractions[PROBE_FRACTION],
            cooling_pressure_max_power_fraction=fractions[PRESSURE_FRACTION],
            cooling_pressure_min_fan_rpm=number(
                "hypertune_cooling_pressure_min_fan_rpm", 500.0
            ),
        )


@dataclass
class ProfileStats:
    point: OperatingPoint
    observations: List[TuningObservation] = field(default_factory=list)

    def add(self, observation: TuningObservation, limit: int = 100) -> None:
        self.observations.append(observation)
        if len(self.observations) > limit:
            del self.observations[:-limit]

    @property
    def visits(self) -> int:
        return len(self.observations)

    @property
    def robust_hashrate_ghs(self) -> float:
        return _median(o.median_hashrate_ghs for o in self.observations)

    @property
    def p10_hashrate_ghs(self) -> float:
        return _median(o.p10_hashrate_ghs for o in self.observations)

    @property
    def between_window_mad_ghs(self) -> float:
        return _mad(o.median_hashrate_ghs for o in self.observations)

    @property
    def within_window_mad_ghs(self) -> float:
        return _median(o.hashrate_mad_ghs for o in self.observations)

    @property
    def median_error_pct(self) -> Optional[float]:
        return _optional_median(o.error_pct for o in self.observations)

    @property
    def median_power_w(self) -> Optional[float]:
        return _optional_median(o.power_w for o in self.observations)

    @property
    def median_joules_per_th(self) -> Optional[float]:
        return _optional_median(o.joules_per_th for o in self.observations)

    @property
    def median_actual_frequency_mhz(self) -> Optional[float]:
        return _optional_median(o.actual_frequency_mhz for o in self.observations)

    @property
    def median_actual_voltage_mv(self) -> Optional[float]:
        return _optional_median(o.actual_voltage_mv for o in self.observations)

    def noise_abs_ghs(self, policy: OptimizerPolicy) -> float:
        robust = self.robust_hashrate_ghs
        relative_floor = robust * policy.noise_floor_pct / 100.0
        robust_dispersion = 1.4826 * max(
            self.between_window_mad_ghs,
            self.within_window_mad_ghs,
        )
        return max(1.0, relative_floor, robust_dispersion)

    def summary(self, policy: OptimizerPolicy) -> dict:
        return {
            **self.point.as_dict(),
            "visits": self.visits,
            "robust_hashrate_ghs": round(self.robust_hashrate_ghs, 6),
            "p10_hashrate_ghs": round(self.p10_hashrate_ghs, 6),
            "noise_abs_ghs": round(self.noise_abs_ghs(policy), 6),
            "median_error_pct": _rounded_or_none(self.median_error_pct),
            "median_power_w": _rounded_or_none(self.median_power_w),
            "median_joules_per_th": _rounded_or_none(
                self.median_joules_per_th
            ),
            "median_actual_frequency_mhz": _rounded_or_none(
                self.median_actual_frequency_mhz
            ),
            "median_actual_voltage_mv": _rounded_or_none(
                self.median_actual_voltage_mv
            ),
        }


@dataclass
class TuneDecision:
    point: Optional[OperatingPoint]
    reason: str
    phase: TunePhase
    role: TrialRole
    changed: bool = False
    details: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "point": self.point.as_dict() if self.point else None,
            "reason": self.reason,
            "phase": self.phase.value,
            "role": self.role.value,
            "changed": self.changed,
            "details": dict(self.details),
        }


class QualifiedProfileStore:
    """Small, privacy-limited store of environment-conditioned champions."""

    VERSION = 1

    def __init__(self, path: Optional[str]):
        self.path = path
        self.data = {"version": self.VERSION, "buckets": {}}
        self.last_error: Optional[str] = None
        self._load()

    def _load(self) -> None:
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as file:
                loaded = json.load(file)
            if (
                isinstance(loaded, dict)
                and loaded.get("version") == self.VERSION
                and isinstance(loaded.get("buckets"), dict)
            ):
                self.data = loaded
        except (OSError, ValueError, TypeError):
            # Corrupt advisory tuning history must never prevent safe startup.
            self.data = {"version": self.VERSION, "buckets": {}}

    def promote(
        self,
        bucket: str,
        kind: str,
        profile: dict,
        baseline: Optional[dict] = None,
    ) -> bool:
        if kind not in {"maximum", "efficient"}:
            raise ValueError("kind must be maximum or efficient")
        row = self.data["buckets"].setdefault(bucket, {})
        row[kind] = profile
        if baseline:
            row["baseline"] = baseline
        try:
            self._save()
        except (OSError, TypeError, ValueError) as error:
            # Qualified profiles are an optimization hint, never a dependency
            # of the live safety and recovery loops.
            self.last_error = f"{type(error).__name__}: {error}"
            return False
        self.last_error = None
        return True

    def _save(self) -> None:
        if not self.path:
            return
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=parent or ".",
                prefix=".hypertune-",
                suffix=".tmp",
                delete=False,
            ) as file:
                temp_path = file.name
                json.dump(self.data, file, indent=2, sort_keys=True)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, self.path)
            temp_path = None
        finally:
            if temp_path:
                try:
                    os.remove(temp_path)
                except FileNotFoundError:
                    pass


@dataclass
class FrequencySweep:
    """A single fixed-voltage ascent. Only the endpoint can challenge the baseline."""

    target: OperatingPoint
    previous_clock: float
    promoting: bool = False
    waited: bool = False
    last_clean: Optional[TuningObservation] = None
    probation_remaining: int = 0
    probation_counts: Optional[ShareCounters] = None


class ClockEvidence(NamedTuple):
    """Measured gain of one complete clock comparison in GH/s."""
    point: OperatingPoint
    gain: float
    tail: float
    reference_air_c: float
    mean_gain: float


# A 5 MHz Gamma gain is about 10 GH/s. Five adjacent comparisons
# resolve it at the observed 602 window noise of roughly 15 GH/s.
CLOCK_PAIR_COUNT = 5
# One comparison of a clock step scatters by about 1.1% of the hashrate. That is
# 25 GH/s on the recorded Gamma 601 comparisons, against a promised 10 per 5 MHz.
CLOCK_SCATTER = 0.011
CLOCK_EVIDENCE_LIMIT = 5
# Log odds that settle a set early. The step-by-step final ascent still follows.
CLOCK_EVIDENCE_SCORE = 1.4
# Of 59 recorded Gamma 601 clock tests with errors in range, about 70 to 85% fit the
# promised gain better than none. Start from the lower figure, not from even odds.
CLOCK_PRIOR_SCORE = 0.85
# Turning down a real 5 MHz step loses about 10 GH/s. Taking an empty one costs 0.2 W.
CLOCK_ACCEPT_SCORE = 0.85
# A slowly warming room pushes a settled Gamma 601 into the load guard, which cuts
# 25 MHz and then needs clearly lower current to recover. Step down 5 MHz while the
# baseline is still this far below the power budget and the current warning.
EASE_POWER_W = 0.25
EASE_CURRENT_A = 0.15
# On a recorded Gamma 601, 1% more errors cost 0.9% of the hashrate (1490 windows). 5 mV
# less frees 0.4 to 0.5 W and 0.2 to 0.3 A. It multiplies errors by four when they are low
# and by two from about 0.2%. 5 MHz less frees 0.23 W and 0.18 A and costs 0.45%. When load
# is the limit, giving up voltage delivers more work up to about this share of the error limit.
SPARE_ERROR_SHARE = 0.16
# Spending the freed power on a faster clock raises errors twice, so it needs fewer to begin with.
TRADE_ERROR_SHARE = 0.06
SPARE_ERROR_WINDOWS = 3
# A 5 MHz step about doubles the error rate, and a clock test allows half the limit.
# Above a quarter of the limit, errors rather than load hold up the next clock.
REGAIN_ERROR_SHARE = 0.25
# 5 MHz more multiplied the errors by 1.7 to 2.1 in the recorded tests, and a clock test
# allows half the limit. From this share up the next step can only fail. It may also pass
# the full limit, and then the timing guard bars the good baseline for an hour.
CLOCK_ERROR_SHARE = 0.35


class ClockPair(NamedTuple):
    """Differences from the two bracketing reference windows in GH/s."""
    median: float
    mean: float
    tail: float
    noise: float


@dataclass(frozen=True)
class PerformanceRetry:
    """One bounded experiment after an otherwise healthy comparison missed."""
    anchor: OperatingPoint
    mode: str
    span: int = 0
    rejected: Optional[TuningObservation] = None


class TrialMiss(NamedTuple):
    """A temporary scheduling hint. Never counts as a comparison or voltage floor."""
    expires: float
    anchor: OperatingPoint
    failed: OperatingPoint
    asic: float
    vr: float

    def matches(self, reference):
        return (self.anchor == reference.point
                and abs(self.asic - reference.asic_temp_c) <= 3
                and abs(self.vr - reference.vr_temp_c) <= 5)


class HypertuneController:
    """Stateful champion/challenger optimizer for one miner."""

    def __init__(
        self,
        policy: OptimizerPolicy,
        min_frequency: int,
        max_frequency: int,
        min_voltage: int,
        max_voltage: int,
        max_temperature: float,
        max_power: float,
        max_vr_temperature: Optional[float],
        max_error_pct: float,
        initial_point: OperatingPoint,
        store_path: Optional[str] = None,
        voltage_floor_by_frequency: Optional[List[Tuple[int, int]]] = None,
        context: Optional[dict] = None,
        output_current_policy: Optional[OutputCurrentPolicy] = None,
    ):
        self.policy = policy
        self.output_current_policy = output_current_policy
        self.current_forecast = CurrentForecast()
        self.learned_voltage_floors = ()
        self.verified_voltage_floors = ()
        self.confirmed_points = ()
        self.intake_points = ()
        self.retreat_points = set()
        self.min_frequency = int(min_frequency)
        self.configured_max_frequency = int(max_frequency)
        self.min_voltage = int(min_voltage)
        self.max_voltage = int(max_voltage)
        self.max_temperature = float(max_temperature)
        self.max_power = float(max_power)
        self.max_vr_temperature = (
            float(max_vr_temperature)
            if max_vr_temperature is not None
            and math.isfinite(float(max_vr_temperature))
            else None
        )
        self.max_error_pct = float(max_error_pct)
        self.voltage_floor_by_frequency = sorted(
            [
                (int(frequency), int(voltage))
                for frequency, voltage in (voltage_floor_by_frequency or [])
            ]
        )
        self.context = dict(context or {})
        self.phase = TunePhase.BASELINE
        self.role = TrialRole.CHAMPION
        self.champion = initial_point
        self.maximum_champion: Optional[OperatingPoint] = None
        self.efficiency_champion: Optional[OperatingPoint] = None
        self.hashrate_floor_ghs: Optional[float] = None
        self.profiles: Dict[OperatingPoint, ProfileStats] = {}
        self.reference_before: Optional[TuningObservation] = None
        self.challenger: Optional[OperatingPoint] = None
        self.challenger_kind: Optional[str] = None
        self.challenger_observation: Optional[TuningObservation] = None
        self.pending_candidate: Optional[Tuple[OperatingPoint, str]] = None
        self.paired_deltas = []
        self.headroom_probe_pending = False
        self.sweep: Optional[FrequencySweep] = None
        self.pending_retest: Optional[OperatingPoint] = None
        self.comparison_retry = False
        self.consistent_gains = 0
        self.voltage_target_mhz: Optional[int] = None
        self.stale_retry_counts: Optional[ShareCounters] = None
        self.stale_retry_point: Optional[OperatingPoint] = None
        self.settling_point = None
        self._trial_misses = deque(maxlen=32)
        self._undervolt_miss = None
        self._retest_counts = None
        self._waiting_reference = False
        self.interrupted_target = None
        self._soak_rechecked = set()
        self._soak_recheck_pending = False
        self.audit = deque(maxlen=64)
        self.maintenance = False
        self.handoff = UpdateHandoff()
        self.power_off = None
        self._reset_hold_wait()
        self.recheck_misses = 0
        self.shorter_target = None
        self.performance_retry = None
        self.clock_pairs = []
        self.clock_evidence = []
        self.pending_wins = 0
        self.pending_required_wins = self.policy.challenger_confirmations
        self.search_step_mhz = self._aligned_coarse_step()
        self.search_direction = 1
        self.up_exhausted = False
        self.down_exhausted = False
        self.voltage_probe_attempted = False
        self.voltage_bridge_origin: Optional[OperatingPoint] = None
        # The tested point left behind by an early step down, until it fits again.
        self.eased_from: Optional[OperatingPoint] = None
        self.eased_windows = 0
        self.frequency_gain_after_bridge = False
        self.last_rejection_unsafe = False
        self.last_frequency_rejection: Optional[TuningObservation] = None
        self.last_frequency_rejection_unsafe = False
        self.confirm_windows = 0
        self.confirmation_required_windows = self.policy.qualification_windows
        self.efficiency_voltage_exhausted = False
        self.efficiency_frequency_exhausted = False
        self.environment_bucket = "unclassified"
        self.environment_baseline: Optional[dict] = None
        self.last_reason = "waiting for the first qualified observation"
        self.last_preflight: Optional[dict] = None
        self.last_comparison: Optional[dict] = None
        self.last_cooling_pressure: Optional[dict] = None
        self.maximum_soak_reason: Optional[str] = None
        self.frontier_adoption: Optional[dict] = None
        self.trial_sequence = 0
        self.active_trial_id: Optional[str] = None
        self.hold_temperatures = None
        self.cooler_windows = 0
        self.chip_caution = None
        self.store = QualifiedProfileStore(store_path)

    def apply_limits(self, limits, current_policy, point, reason):
        """Reopen search from the live point without mixing comparison windows."""
        self.configured_max_frequency = limits["frequency_mhz"]
        self.max_voltage = limits["voltage_mv"]
        self.max_temperature = limits["asic_c"]
        self.max_vr_temperature = limits["vr_c"]
        self.max_power = limits["power_w"]
        self.max_error_pct = limits["error_pct"]
        self.output_current_policy = current_policy
        self.current_forecast.fit([])
        self.chip_caution = None
        self.reset(point, reason, preserve_profiles=False)

    def interrupt_search(self, reason: str, *, queue_retest=False) -> OperatingPoint:
        """Discard comparisons without adopting an unverified clock or voltage."""
        anchor = self.voltage_bridge_origin if self._voltage_climb_active() else self.champion
        eased_from = self.eased_from if queue_retest else None
        target = self.pending_retest or self.shorter_target
        if target is None and self.challenger_kind == "max_frequency":
            target = self.sweep.target if self.sweep else self.challenger
        if (self.role != TrialRole.CHAMPION or self.pending_wins or self._waiting_reference
                or self.stale_retry_counts or self.pending_retest):
            self.audit.append(("interrupted", target or self.challenger or self.champion, {
                "wins": self.pending_wins, "cause": "telemetry" if queue_retest else "protection_or_reset"}))
        self.reset(anchor, reason, preserve_profiles=False)
        self.eased_from = eased_from
        if (queue_retest and target and target.voltage_mv == anchor.voltage_mv
                and target.frequency_mhz > anchor.frequency_mhz):
            self.interrupted_target = (anchor, target, time.monotonic() + 1800)
            self.audit.append(("retest_queued", target, {}))
        # BASELINE would silently adopt the next reading, even if a requested
        # return was refused or the device is still at an intermediate step.
        self.phase = TunePhase.MAXIMIZE
        return anchor

    def update_policy(self, policy: OptimizerPolicy) -> None:
        previous = self.policy
        self.policy = policy
        if previous != policy:
            self._trial_misses.clear()
            self._undervolt_miss = None
        if (previous.voltage_probe_max_power_fraction != policy.voltage_probe_max_power_fraction
                or previous.cooling_pressure_max_power_fraction != policy.cooling_pressure_max_power_fraction):
            self.interrupt_search("Trial power limits changed. Rechecking the last tested point.")
        self.search_step_mhz = max(
            self.policy.min_frequency_step_mhz,
            self._align_step(self.search_step_mhz),
        )

    def update_context(self, **values) -> None:
        for key, value in values.items():
            if value not in (None, ""):
                self.context[key] = value

    def note_environment_baseline(self, observation: TuningObservation) -> None:
        if observation.asic_temp_c is None:
            return
        width = 3.0
        if observation.outdoor_temperature_c is not None:
            center = int(round(observation.outdoor_temperature_c / width) * width)
            self.environment_bucket = f"outdoor-{center:+03d}C"
        else:
            center = int(round(observation.asic_temp_c / width) * width)
            self.environment_bucket = f"asic-baseline-{center:02d}C"
        self.environment_baseline = {
            "asic_temp_c": round(observation.asic_temp_c, 3),
            "vr_temp_c": _rounded_or_none(observation.vr_temp_c),
            "power_w": _rounded_or_none(observation.power_w),
            "fan_speed_pct": _rounded_or_none(observation.fan_speed_pct),
            "fan_rpm": _rounded_or_none(observation.fan_rpm),
            "outdoor_temperature_c": _rounded_or_none(
                observation.outdoor_temperature_c
            ),
            "outdoor_humidity_pct": _rounded_or_none(
                observation.outdoor_humidity_pct
            ),
            "asic_outdoor_delta_c": _rounded_or_none(
                observation.asic_outdoor_delta_c
            ),
            "weather_valid_ratio": _rounded_or_none(
                observation.weather_valid_ratio
            ),
        }

    def _clear_comparison_evidence(self):
        self._soak_recheck_pending = False
        self._retest_counts = None
        self._waiting_reference = False
        self.pending_candidate = None
        self.pending_wins = 0
        self.pending_required_wins = self.policy.challenger_confirmations
        self.paired_deltas.clear()
        self.clock_pairs.clear()
        self.clock_evidence.clear()
        self.comparison_retry = False
        self.consistent_gains = 0
        self.voltage_target_mhz = None
        self.stale_retry_counts = None
        self.stale_retry_point = None

    def reset(
        self,
        point: OperatingPoint,
        reason: str,
        preserve_profiles: bool = True,
        *,
        keep_retest_target: bool = False,
    ) -> None:
        if (not keep_retest_target or not self.interrupted_target
                or point != self.interrupted_target[0] or time.monotonic() >= self.interrupted_target[2]):
            self.interrupted_target = None
        self._retest_counts = None
        self._waiting_reference = False
        self.phase = TunePhase.BASELINE
        self.role = TrialRole.CHAMPION
        self.champion = point
        self.maximum_champion = None
        self.efficiency_champion = None
        self.hashrate_floor_ghs = None
        self.reference_before = None
        self.challenger = None
        self.challenger_kind = None
        self.challenger_observation = None
        self._clear_comparison_evidence()
        self.headroom_probe_pending = False
        self.sweep = None
        self.pending_retest = None
        self.settling_point = None
        self._trial_misses.clear()
        self._undervolt_miss = None
        self._reset_hold_wait()
        self.recheck_misses = 0
        self.shorter_target = None
        self.performance_retry = None
        self.confirmed_points = ()
        self.intake_points = ()
        self.retreat_points.clear()
        self.search_step_mhz = self._aligned_coarse_step()
        self.search_direction = 1
        self.up_exhausted = False
        self.down_exhausted = False
        self.voltage_probe_attempted = False
        self.voltage_bridge_origin = None
        self.eased_from = None
        self.eased_windows = 0
        self.frequency_gain_after_bridge = False
        self.last_rejection_unsafe = False
        self.last_frequency_rejection = None
        self.last_frequency_rejection_unsafe = False
        self.confirm_windows = 0
        self.confirmation_required_windows = self.policy.qualification_windows
        self.efficiency_voltage_exhausted = False
        self.efficiency_frequency_exhausted = False
        self.last_reason = reason
        self.last_preflight = None
        self.last_comparison = None
        self.last_cooling_pressure = None
        self.maximum_soak_reason = None
        self.frontier_adoption = None
        self.active_trial_id = None
        self.hold_temperatures = None
        self.cooler_windows = 0
        if not preserve_profiles:
            self.profiles.clear()

    def observe_only(self, observation: TuningObservation) -> TuneDecision:
        """Capture evidence without ever requesting an operating-point change."""
        if observation.window_kind != "qualification":
            return self._hold("diagnostic window cannot qualify optimizer evidence")
        if not self._current_headroom_available(observation):
            self.preflight(observation)
            return self._hold("regulator current evidence is unsafe or inconclusive")
        if observation.valid and observation.median_hashrate_ghs > 0:
            self._profile(observation.point).add(
                observation, self.policy.max_profile_observations
            )
        self.champion = observation.point
        self.phase = TunePhase.OBSERVE
        self.role = TrialRole.CHAMPION
        self.last_preflight = self.preflight(observation)
        eligible = self.last_preflight["eligible"]
        reason = (
            "observe mode captured a fully qualified evidence window"
            if eligible
            else "observe mode captured evidence; preflight is not yet qualified: "
            + "; ".join(self.last_preflight["failed_gates"])
        )
        return self._hold(reason)

    def observe(
        self,
        observation: TuningObservation,
        *,
        can_optimize: bool,
        runtime_max_frequency: Optional[int] = None,
        target_hashrate_cap: Optional[float] = None,
        probation_remaining: int = 0,
    ) -> TuneDecision:
        blocked = not can_optimize or not self.policy.enabled or observation.window_kind != "qualification"
        if blocked and self.gamma602_search and (
                self.role != TrialRole.CHAMPION or self.pending_candidate or self.comparison_retry
                or self._voltage_climb_active()):
            reason = "602 comparison interrupted before the next qualified measurement"
            self.interrupt_search(reason)
            return self._hold(reason)
        current_ok = self._current_headroom_available(observation)
        if self.pending_retest and (blocked or not current_ok):
            # Recovery and diagnostics retain control. Never revive a comparison
            # across a gap in the qualification sequence.
            self._cancel_sweep("shorter comparison interrupted")
            return self._hold("Shorter comparison canceled while optimization is unavailable")
        if (self.consistent_gains or self.voltage_target_mhz is not None or self.stale_retry_counts
                or self.clock_pairs or self.clock_evidence or self.shorter_target) and (
                blocked or not self.staged_search
                or (not current_ok and not (self.sweep and observation.point == self.challenger))):
            # An interruption breaks the sequence. The governor owns any
            # immediate retreat, and the next search starts at the tested point.
            reason = "Comparison interrupted before the next qualified measurement"
            self.interrupt_search(reason)
            return self._hold(reason)
        if (self.phase != TunePhase.HOLD or self.role != TrialRole.CHAMPION or blocked
                or not current_ok or not observation.valid or observation.point != self.champion):
            self._reset_hold_wait()
        elif self.sustained_search:
            hold = self._check_hold_shares(observation)
            if hold is not None:
                return hold
        if self.performance_retry and (
                blocked or self.chip_caution or self.performance_retry.anchor != observation.point
                or self.phase not in (TunePhase.HOLD, TunePhase.MAX_CONFIRM)
                or not self._sweep_ready(observation)):
            self.performance_retry = None
            self._reset_hold_wait()
        if self.phase != TunePhase.HOLD or not can_optimize:
            self.cooler_windows = 0
            self.hold_temperatures = None
        if observation.window_kind != "qualification":
            self.cooler_windows = 0
            return self._hold("diagnostic window cannot qualify optimizer evidence")
        if not current_ok:
            self.cooler_windows = 0
            self.recheck_windows = 0
            self.preflight(observation)
            if self.sweep and can_optimize and observation.point == self.challenger:
                return self._cancel_sweep("regulator current unavailable or at the warning limit")
            return self._hold("regulator current evidence is unsafe or inconclusive")
        runtime_max = min(
            self.configured_max_frequency,
            int(runtime_max_frequency or self.configured_max_frequency),
        )
        if not blocked and self.sustained_search and not (self.sweep and self.sweep.probation_remaining):
            retry = self._handle_stale_share(observation, runtime_max, target_hashrate_cap)
            if retry is not None:
                return retry
        if (observation.valid and observation.median_hashrate_ghs > 0
                and not (self.staged_search and observation.rejected_delta)):
            self._profile(observation.point).add(
                observation, self.policy.max_profile_observations
            )

        if not self.policy.enabled:
            return self._hold("noise-aware hypertuning is disabled")

        if self.phase == TunePhase.BASELINE:
            self.champion = observation.point
            self.phase = TunePhase.MAXIMIZE
            self.role = TrialRole.CHAMPION
            self.last_reason = "baseline captured; beginning reversible frontier search"

        if not can_optimize:
            return self._hold("recovery/startup governor is holding optimization")

        if self.maintenance and self.role == TrialRole.CHAMPION and observation.point == self.champion:
            if self._voltage_climb_active():
                anchor = self.voltage_bridge_origin
                self.reset(anchor, "Maintenance requested during voltage preparation")
                self.phase = TunePhase.MAXIMIZE
                return self._change(anchor, "Returning to the tested point for maintenance")
            self._clear_comparison_evidence()
            return self._hold("Maintenance requested. Holding the baseline for fresh health checks.")

        if (self.sustained_search and self.role in (TrialRole.RETURN, TrialRole.CHALLENGER)
                and self.challenger_kind in ("max_frequency", "headroom_frequency", "max_voltage")
                and observation.point == (self.champion if self.role == TrialRole.RETURN else self.challenger)
                and self.settling_point != observation.point and not self.sweep
                and self._minor_vr_tick(observation)):
            self.settling_point = observation.point
            return self._hold("Waiting one window for the regulator to settle before comparison")
        self.settling_point = None

        if self.role == TrialRole.CHALLENGER:
            if observation.point != self.challenger:
                if self.gamma602_search:
                    return self._defer_602(observation, "unexpected settings during a trial")
                return self._resynchronize(
                    observation.point,
                    "observed settings did not match the scheduled challenger",
                )
            if self.sweep:
                step = self._advance_sweep(observation, runtime_max, target_hashrate_cap, probation_remaining)
                if step is not None:
                    return step
            blocked = self._settle_below(observation)
            if blocked is not None:
                return blocked
            self.challenger_observation = observation
            self.role = TrialRole.RETURN
            reason = (
                f"challenger {self._point_text(observation.point)} measured; "
                f"returning to champion {self._point_text(self.champion)} for "
                "drift-controlled comparison"
            )
            return self._change(self.champion, reason)

        if self.role == TrialRole.RETURN:
            if observation.point != self.champion:
                return self._settle_below(observation) or self._change(
                    self.champion,
                    "return-to-champion observation is not yet at the champion point",
                )
            if self.pending_retest:
                return self._retest_intermediate(observation, runtime_max, target_hashrate_cap)
            return self._finish_trial(
                observation,
                runtime_max=runtime_max,
                target_hashrate_cap=target_hashrate_cap,
            )

        if observation.point != self.champion:
            return self._settle_below(observation) or self._change(
                self.champion,
                "external setting change detected; restoring the optimizer champion",
            )

        if self.sustained_search:
            step = (self._ease_load(observation) or self._restore_eased(observation, runtime_max)
                    or self._regain_voltage(observation)
                    or self._trade_voltage(observation, runtime_max, target_hashrate_cap))
            if step is not None:
                return step

        if self.phase == TunePhase.MAXIMIZE:
            return self._next_maximum_trial(
                observation, runtime_max, target_hashrate_cap
            )
        if self.phase == TunePhase.MAX_CONFIRM:
            return self._confirm_maximum(observation)
        if self.phase == TunePhase.MAXIMUM_SOAK:
            return self._hold(
                self.maximum_soak_reason
                or "maximum profile is parked while hardened evidence accumulates"
            )
        if self.phase == TunePhase.EFFICIENCY:
            return self._next_efficiency_trial(observation)
        if self.phase == TunePhase.EFFICIENCY_CONFIRM:
            return self._confirm_efficiency(observation)
        if self.phase == TunePhase.HOLD and self.headroom_probe_pending:
            self.headroom_probe_pending = False
            if (not self.sustained_search and
                    self._efficiency_freed_current(observation, runtime_max, target_hashrate_cap)):
                return self._start_trial(
                    OperatingPoint(self.champion.frequency_mhz + self.policy.min_frequency_step_mhz,
                                   self.champion.voltage_mv),
                    "headroom_frequency", observation,
                    "verified lower voltage freed current for one fixed-voltage frequency probe",
                )
        if self.phase == TunePhase.HOLD and self._cooler_hold_ready(
            observation, runtime_max, target_hashrate_cap
        ):
            self.reset(observation.point, "sustained cooling at the same operating point",
                       preserve_profiles=False)
            self._profile(observation.point).add(observation)
            self.phase = TunePhase.MAXIMIZE
            self.search_step_mhz = self.policy.min_frequency_step_mhz
            return self._next_maximum_trial(observation, runtime_max, target_hashrate_cap)
        if self.phase == TunePhase.HOLD and self.gamma602_search:
            return self._recheck_602(observation, runtime_max, target_hashrate_cap)
        if self.phase == TunePhase.HOLD and self.sustained_search:
            return self._recheck_maximum(observation, runtime_max, target_hashrate_cap)
        return self._hold("qualified profile hold")

    def _spare_voltage(self, o, share=SPARE_ERROR_SHARE, windows=1):
        """The next lower voltage at this clock, if recent errors leave room for it."""
        f, v = self.champion.frequency_mhz, self.champion.voltage_mv - self.policy.voltage_step_mv
        risk = self.chip_caution
        errors = [x.error_pct for x in self._profile(self.champion).observations[-SPARE_ERROR_WINDOWS:]]
        if (o.point != self.champion or len(errors) < windows or None in errors or o.error_pct is None
                or max(o.error_pct, statistics.fmean(errors or [o.error_pct])) > share * self.max_error_pct
                or v < max(self.min_voltage, self._efficiency_floor(f))
                or risk and v <= risk["voltage_mv"] and f >= risk["frequency_mhz"]):
            return None
        return OperatingPoint(f, v)

    def _trade_voltage(self, o, runtime_max, target):
        """Give up voltage that only lowers errors when load alone keeps blocking the next clock."""
        clock = self.champion.frequency_mhz + self.policy.min_frequency_step_mhz
        recent = self._profile(self.champion).observations[-SPARE_ERROR_WINDOWS:]
        if (self.phase not in (TunePhase.HOLD, TunePhase.EFFICIENCY) or self._voltage_climb_active()
                or self.pending_wins or self.clock_evidence or clock > runtime_max
                or (target and target > 0 and o.median_hashrate_ghs >= target)
                or not o.valid or o.rejected_delta or (o.window_duration_seconds or 0) < 175
                or (o.sample_count or 0) < 35
                or any(self._projected_headroom(x, clock, self.champion.voltage_mv) for x in (o, *recent))):
            return None
        lower = self._spare_voltage(o, TRADE_ERROR_SHARE, SPARE_ERROR_WINDOWS)
        if lower is None:
            return None
        reason = (f"Load blocks {clock} MHz and errors are only {o.error_pct:.3f}%. "
                  f"Trying {self._point_text(lower)} to make room")
        self.audit.append(("voltage_traded", lower, {"from_mv": self.champion.voltage_mv, "error_pct": o.error_pct,
                                                     "peak_w": o.peak_power_w, "peak_a": o.output_current_max_a}))
        self.reset(lower, reason)
        self.phase = TunePhase.MAXIMIZE
        return self._change(lower, reason)

    def _regain_voltage(self, o):
        """Take back 5 mV once errors hold up the next clock and the load has room for it.

        A warm room makes the baseline give up voltage. When the room cools the load falls but
        errors rise, and a waiting hold would stay at a voltage that no clock test can pass.
        """
        higher = OperatingPoint(self.champion.frequency_mhz, self.champion.voltage_mv + self.policy.voltage_step_mv)
        errors = [x.error_pct for x in self._profile(self.champion).observations[-SPARE_ERROR_WINDOWS:]]
        if (self._voltage_climb_active() or self.pending_wins or self.clock_evidence
                or len(errors) < SPARE_ERROR_WINDOWS or None in errors
                or statistics.fmean(errors) <= REGAIN_ERROR_SHARE * self.max_error_pct
                or higher.voltage_mv > self._voltage_climb_ceiling() or not self._voltage_step_safe(o)[0]):
            return None
        average = statistics.fmean(errors)
        reason = f"Errors average {average:.3f}% and the load has room. Returning to {self._point_text(higher)}"
        self.audit.append(("voltage_regained", higher, {"from_mv": self.champion.voltage_mv, "error_pct": average,
                                                        "peak_w": o.peak_power_w, "peak_a": o.output_current_max_a}))
        eased_from = self.eased_from
        self.reset(higher, reason)
        self.phase, self.eased_from = TunePhase.MAXIMIZE, eased_from
        return self._change(higher, reason)

    def _near_load_limit(self, o):
        peak_w, peak_a = o.peak_power_w, o.output_current_max_a
        return (peak_w is not None and peak_w >= self.max_power - EASE_POWER_W
                or peak_a is not None and peak_a >= self.output_current_policy.warning_a - EASE_CURRENT_A)

    def _load_can_stay(self, o):
        """Would this load keep its place if adopted, with its present trend and reserve?"""
        return (not self._near_load_limit(o)
                and self._projected_headroom(o, o.point.frequency_mhz, o.point.voltage_mv))

    def _return_fits(self, o):
        """Would the write check allow this same point again after a test below it?"""
        peak_a, trend = o.output_current_max_a, o.output_current_slope_a_per_min or 0
        return (peak_a is not None and self._projected_headroom(o, o.point.frequency_mhz, o.point.voltage_mv)
                and peak_a + self.current_forecast.MIN_RESERVE_A + max(0, trend) < self.output_current_policy.warning_a)

    @property
    def _clock_error_limit(self):
        """Errors above this leave no chance for 5 MHz more at the same voltage."""
        return self.max_error_pct * (CLOCK_ERROR_SHARE if self.sustained_search else 0.5)

    def _undervolt_can_pass(self, o):
        """Could 5 mV less stay below the error share at which the baseline takes voltage back?

        It at least doubles the errors. On December 28 a test from 0.40% reached 1.006%. That
        is past the full limit, so the timing guard stepped in and barred the good baseline too.
        """
        errors = [x.error_pct for x in self._profile(self.champion).observations[-SPARE_ERROR_WINDOWS:]]
        errors.append(o.error_pct)
        return None not in errors and statistics.fmean(errors) <= REGAIN_ERROR_SHARE / 2 * self.max_error_pct

    def _settle_below(self, o):
        """Settle when the load no longer allows the return from a lower voltage.

        The write check refuses that return. Asking again in every window would stop the search
        and leave the clock at a voltage that may have failed its test.
        """
        goal, now = self.champion, o.point
        if (not self.sustained_search or self._voltage_climb_active() or not o.valid
                or o.peak_power_w is None or now.frequency_mhz != goal.frequency_mhz
                or now.voltage_mv >= goal.voltage_mv
                or self._projected_headroom(o, goal.frequency_mhz, goal.voltage_mv)):
            return None
        clean = o.error_pct is not None and o.error_pct <= self.max_error_pct / 2 and not o.rejected_delta
        lower = now if clean else OperatingPoint(
            now.frequency_mhz - self.policy.min_frequency_step_mhz, now.voltage_mv)
        if lower.frequency_mhz < self.min_frequency:
            return None
        eased_from = None if clean else self.eased_from or goal
        reason = (f"The load leaves no room to return to {self._point_text(goal)}. "
                  + (f"Keeping the clean {self._point_text(lower)}" if clean
                     else f"Stepping down to {self._point_text(lower)}"))
        self.audit.append(("return_blocked", lower, {"from_mhz": goal.frequency_mhz, "from_mv": goal.voltage_mv,
                                                     "peak_w": o.peak_power_w, "peak_a": o.output_current_max_a,
                                                     "error_pct": o.error_pct}))
        self.reset(lower, reason)
        self.phase = TunePhase.MAXIMIZE
        self.eased_from = eased_from
        return self._hold(reason) if clean else self._change(lower, reason)

    def _ease_load(self, o):
        """Take one small step down before a slow rise reaches the load guard."""
        peak_w, peak_a = o.peak_power_w, o.output_current_max_a
        if not self._near_load_limit(o):
            return None
        origin = self.voltage_bridge_origin if self._voltage_climb_active() else None
        lower = origin or self._spare_voltage(o) or OperatingPoint(
            self.champion.frequency_mhz - self.policy.min_frequency_step_mhz, self.champion.voltage_mv)
        if lower.frequency_mhz < self.min_frequency:
            return None
        # Only a clock step leaves something to restore.
        eased_from = self.eased_from or (
            None if lower.frequency_mhz == self.champion.frequency_mhz else self.champion)
        reason = (f"Load is close to its limit ({peak_w or 0:.2f} W, {peak_a or 0:.2f} A). "
                  f"Stepping down to {self._point_text(lower)} early")
        self.audit.append(("load_eased", lower, {"peak_w": peak_w, "peak_a": peak_a,
                                                 "from_mhz": self.champion.frequency_mhz,
                                                 "from_mv": self.champion.voltage_mv}))
        self.reset(lower, reason)
        self.phase = TunePhase.MAXIMIZE
        self.eased_from = eased_from
        return self._change(lower, reason)

    def _restore_eased(self, o, runtime_max):
        """Return to the tested point one step at a time once its load fits again."""
        goal, now = self.eased_from, self.champion
        if goal is None:
            return None
        if now.frequency_mhz >= goal.frequency_mhz or now.voltage_mv > goal.voltage_mv:
            self.eased_from = None
            return None
        # Voltage first. The next clock was only tested at the original voltage.
        if now.voltage_mv < goal.voltage_mv:
            step = OperatingPoint(now.frequency_mhz, min(goal.voltage_mv, now.voltage_mv + self.policy.voltage_step_mv))
        else:
            step = OperatingPoint(now.frequency_mhz + self.policy.min_frequency_step_mhz, now.voltage_mv)
        clock = now.frequency_mhz + self.policy.min_frequency_step_mhz
        if (self._voltage_climb_active() or self.pending_wins or self.clock_evidence or clock > runtime_max
                or not self._sweep_ready(o, timing=True)
                or not self._projected_headroom(o, clock, goal.voltage_mv)):
            self.eased_windows = 0
            return None
        self.eased_windows += 1
        if self.eased_windows < 2:
            return self._hold(f"{self._point_text(goal)} may fit again. Checking one more window")
        reason = f"Load fits again. Returning toward the tested {self._point_text(goal)}"
        self.audit.append(("load_restored", step, {"goal_mhz": goal.frequency_mhz}))
        self.reset(step, reason)
        self.phase = TunePhase.MAXIMIZE
        self.eased_from = goal
        return self._change(step, reason)

    @property
    def sustained_search(self):
        # Only the registered single-chip Gamma supplies verified output amps.
        return (self.policy.sustained_search_enabled and self.output_current_policy is not None
                and self.policy.min_frequency_step_mhz == 5 and self.policy.voltage_step_mv <= 5)

    @property
    def gamma602_search(self):
        """The registered 602 has board watts but no validated current units."""
        return (self.context.get("capability_id") == "bitaxe-gamma-600"
                and str(self.context.get("board_version")) == "602"
                and str(self.context.get("asic_model")).upper() == "BM1370"
                and self.context.get("asic_count") == 1 and self.context.get("firmware_major") == 2
                and self.output_current_policy is None and self.policy.min_frequency_step_mhz == 5)

    @property
    def staged_search(self):
        return self.sustained_search or self.gamma602_search

    @property
    def gamma602_trial_watts(self):
        return self.max_power * min(self.policy.voltage_probe_max_power_fraction,
                                    self.policy.cooling_pressure_max_power_fraction)

    def _defer_602(self, o, reason, *, next_span=None):
        """Keep a temporary setback out of maximum qualification and voltage diagnosis."""
        anchor = self.voltage_bridge_origin or self.champion
        if self.sweep and self.sweep.last_clean and anchor == self.champion:
            # A clean intermediate is a possible destination, never a win.
            next_span = self.sweep.last_clean.point.frequency_mhz - anchor.frequency_mhz
        self.audit.append(("search_deferred", o.point, {"cause": reason, "wins": self.pending_wins}))
        misses, comparison = self.recheck_misses, self.last_comparison
        self.reset(anchor, reason)
        if next_span and next_span >= 5:
            self.search_step_mhz = min(next_span, self.search_step_mhz)
        self.last_comparison = comparison
        self.phase = TunePhase.HOLD
        self.recheck_misses = misses + 1
        if o.point != anchor:
            if o.point.frequency_mhz < anchor.frequency_mhz or o.point.voltage_mv < anchor.voltage_mv:
                return self._resynchronize(o.point, "Lower settings observed during 602 rollback")
            return self._change(anchor, f"{reason}. Returning to the tested baseline before rechecking")
        return self._hold(f"{reason}. Waiting for clean windows before rechecking")

    def _recheck_602(self, o, runtime_max, target):
        if (not self._sweep_ready(o, timing=True) or o.point.frequency_mhz >= runtime_max
                or (target and target > 0 and o.median_hashrate_ghs >= target)
                or (self._hold_reference is not None and not o.work_follows(self._hold_reference))):
            self._reset_hold_wait()
            return self._hold("602 recheck waiting for continuous work and measured headroom")
        # A moderate error rate qualifies only for timing diagnosis. The normal
        # frequency gate still requires errors at or below half the limit.
        timing = o.error_pct > self.max_error_pct * 0.5
        if timing:
            next_mv = min(self._voltage_climb_ceiling(),
                          o.point.voltage_mv + self._cooling_pressure(o)["voltage_step_mv"])
            if (next_mv <= o.point.voltage_mv or not self._voltage_step_safe(o)[0]
                    or not self._projected_headroom(o, o.point.frequency_mhz + 5, next_mv)):
                self._reset_hold_wait()
                return self._hold("602 elevated errors. No headroom for a separate voltage trial")
        span = self._sweep_span(o, self.search_step_mhz, runtime_max, target)
        if not span and not self._next_voltage_floor(o, runtime_max, target):
            self._reset_hold_wait()
            return self._hold("602 recheck waiting for a step within the clock, voltage and power limits")
        if span and not timing:
            self._hold_span = min(self._hold_span or span, span)
        self._hold_reference = o
        # Errors can oscillate just above and below half the limit. Require
        # a full clean run for clock increases, or a repeated warning that is
        # still present now for a voltage-only diagnosis.
        required = self.recheck_required
        self._hold_warnings.append(timing)
        while len(self._hold_warnings) > required:
            self._hold_warnings.popleft()
        self.recheck_windows = len(self._hold_warnings)
        if self.recheck_windows < required:
            kind = "voltage" if timing else "clock"
            return self._hold(f"602 {kind} recheck: {self.recheck_windows}/{required} eligible windows")
        warnings = sum(self._hold_warnings)
        if warnings and (not timing or 2 * warnings < required):
            return self._hold("Waiting for a clean 602 clock baseline or a sustained timing warning")
        if self._hold_span:
            self.search_step_mhz = min(self.search_step_mhz, self._hold_span)
        self._reset_hold_wait()
        self._reset_frequency_frontier(keep_step=True)
        self.phase = TunePhase.MAXIMIZE
        return self._next_maximum_trial(o, runtime_max, target)

    def _failed_replacement(self, scope, point, o, continuous):
        # A hold can reset on its first reject, before any retry was granted.
        if o.rejected_delta:
            first = scope == "hold" and not self._hold_stale_used and o.rejected_delta == 1
            cause = "single_reject" if first else "repeated_reject"
        else:
            cause = "counter_gap" if not continuous or o.stale_delta is None else "health_or_limits"
        self.audit.append(("replacement_failed", point, {"scope": scope, "rejects": o.rejected_delta,
                                                         "cause": cause}))

    def _handle_stale_share(self, o, runtime_max, target):
        """A stale window earns no credit. Keep prior wins for one clean replacement."""
        counts = o.share_counts
        if self.stale_retry_counts is not None:
            clean = (o.rejected_delta == o.stale_delta == 0
                     and o.continuous_shares(self.stale_retry_counts))
            if clean and self.stale_retry_point is not None:
                clean = o.point == self.stale_retry_point and self._can_remeasure(o, runtime_max, target)
            if not clean:
                self._failed_replacement("comparison", o.point, o, o.continuous_shares(self.stale_retry_counts))
                decision = self._cancel_sweep("no clean measurement after a stale share")
                # Only issue a reduction. A stale retry never restores a higher point.
                if (o.point != self.champion and o.point.frequency_mhz >= self.champion.frequency_mhz
                        and o.point.voltage_mv >= self.champion.voltage_mv):
                    return decision
                return self._hold(decision.reason)
            if self.stale_retry_point is not None:
                self.audit.append(("replacement_clean", o.point, {"scope": "comparison"}))
            self.stale_retry_point = None
            self.stale_retry_counts = counts
            return None
        if (o.rejected_delta == o.stale_delta == 1 and self.reference_before is not None
                and o.continuous_shares(self.reference_before.share_counts)
                and self._can_remeasure(o, runtime_max, target)):
            self.clock_pairs.clear()
            self.clock_evidence.clear()
            self.stale_retry_counts = counts
            self.stale_retry_point = o.point
            self.audit.append(("stale_replaced", o.point, {"scope": "comparison", "wins": self.pending_wins}))
            return self._hold("One stale share. Discarding this window and repeating once at "
                              f"{self._point_text(o.point)}. A clean window is required.")
        return None

    def _can_remeasure(self, o, runtime_max, target):
        """Check the active comparison without counting or changing the rejected window."""
        before = self.reference_before
        returning = self.role == TrialRole.RETURN
        candidate = self.challenger_observation if returning else o
        after = o if returning else before
        if (self.challenger_kind not in ("max_frequency", "headroom_frequency", "max_voltage")
                or self.role not in (TrialRole.RETURN, TrialRole.CHALLENGER)
                or not before or not candidate or candidate.point != self.challenger
                or before.point != self.champion or after.point != self.champion
                or not self._sweep_measurements_valid(o, timing=False)
                or (returning and not self._sweep_ready(candidate))):
            return False
        voltage = self.challenger_kind == "max_voltage"
        if voltage:
            next_clock = candidate.point.frequency_mhz + self.policy.min_frequency_step_mhz
            if (next_clock > runtime_max
                    or (target and target > 0 and after.expected_hashrate_ghs * next_clock / after.point.frequency_mhz > target)
                    or candidate.point.voltage_mv > self._voltage_climb_ceiling()
                    or candidate.actual_voltage_mv < (before.actual_voltage_mv + after.actual_voltage_mv) / 2 + 1
                    or not self._projected_headroom(after, candidate.point.frequency_mhz, candidate.point.voltage_mv)):
                return False
            if self.voltage_target_mhz is not None:
                plan = self._wider_comparison(after, runtime_max, target)
                if (plan != OperatingPoint(self.voltage_target_mhz, candidate.point.voltage_mv)
                        or not self._projected_headroom(candidate, plan.frequency_mhz, plan.voltage_mv)):
                    return False
        else:
            destination = self.sweep.target if self.sweep else candidate.point
            distance = destination.frequency_mhz - self.champion.frequency_mhz
            previous = self.sweep.previous_clock if self.sweep else (before.actual_frequency_mhz + after.actual_frequency_mhz) / 2
            if (not self._staged_trial(self.challenger_kind, destination)
                    or candidate.actual_frequency_mhz < previous + 0.5
                    or self._sweep_span(after, distance, runtime_max, target) != distance
                    or (candidate.point != destination and not self._sweep_span(candidate, 5, runtime_max, target))):
                return False
            if self.gamma602_search and self.sweep and self.sweep.promoting and candidate.point == destination:
                if (candidate.median_hashrate_ghs < before.median_hashrate_ghs * 0.995
                        or candidate.p10_hashrate_ghs < before.p10_hashrate_ghs * 0.98):
                    return False
        # Do not use the stale exception to erase a throughput regression.
        noise = self._comparison_noise_ghs(before, candidate, after, self._profile(self.champion))
        return (o.mean_hashrate_ghs >= before.mean_hashrate_ghs * 0.98
                and o.p10_hashrate_ghs >= before.p10_hashrate_ghs * 0.96
                and candidate.mean_hashrate_ghs >= 0.98 * (before.mean_hashrate_ghs + after.mean_hashrate_ghs) / 2
                and candidate.median_hashrate_ghs >= (before.median_hashrate_ghs + after.median_hashrate_ghs) / 2 - noise
                and candidate.p10_hashrate_ghs >= (before.p10_hashrate_ghs + after.p10_hashrate_ghs) / 2 - noise)

    def _sweep_ready(self, o, *, timing=False):
        return o.rejected_delta == 0 and self._sweep_measurements_valid(o, timing=timing)

    def _sweep_measurements_valid(self, o, *, timing):
        """Validate the measurements. A reject separately disqualifies every ascent."""
        if self.gamma602_search:
            hardware_ok = (o.work_totals is not None and o.asic_telemetry_complete
                           and o.peak_power_w is not None and o.peak_power_w < self.gamma602_trial_watts
                           and o.peak_asic_temp_c is not None and o.peak_vr_temp_c is not None)
        else:
            cooling = self._cooling_pressure(o)
            hardware_ok = (self.sustained_search and not cooling["active"]
                           and (not cooling["high_duty"] or (o.peak_power_w is not None
                                and o.peak_power_w < self.max_power * self.policy.cooling_pressure_max_power_fraction))
                           and o.output_current_slope_a_per_min is not None
                           and math.isfinite(o.output_current_slope_a_per_min))
        return bool(
            hardware_ok and self.frontier_adoption is None
            and self._probe_measurements_valid(o, timing=timing)
            and all(x is not None and math.isfinite(x) for x in (
                o.asic_temp_slope_c_per_min, o.vr_temp_slope_c_per_min,
                o.power_slope_w_per_min,
                o.power_w, o.peak_power_w, o.mean_hashrate_ghs, o.p10_hashrate_ghs,
                o.expected_hashrate_ghs,
            ))
            and o.expected_hashrate_ghs > 0 and o.p10_hashrate_ghs > 0 and o.mean_hashrate_ghs > 0
            and 0 < o.power_w <= o.peak_power_w + 1e-6 and o.peak_power_w < self.max_power
            and o.vr_temp_c is not None and self.max_vr_temperature is not None
            and (o.accepted_delta or 0) > 0
            and len(o.domain_hashrates_ghs or ()) == 4
            and all(x is not None and math.isfinite(x) and x > 0 for x in o.domain_hashrates_ghs)
        )

    def _projected_headroom(self, o, frequency, voltage):
        watts = projected_power_w(o.peak_power_w, o.point.frequency_mhz, o.point.voltage_mv,
                                  frequency, voltage, o.power_slope_w_per_min)
        if self.gamma602_search:
            return watts is not None and watts < self.gamma602_trial_watts
        amps = self.current_forecast.for_window(o, frequency, voltage)
        budget = self.max_power
        if high_fan_duty(self.policy, o.fan_speed_pct):
            budget *= self.policy.cooling_pressure_max_power_fraction
        return (amps is not None and amps < self.output_current_policy.warning_a
                and watts is not None and watts < budget)

    def _next_voltage_floor(self, o, runtime_max, target):
        """A reachable learned or configured floor can justify a separate voltage trial."""
        f = o.point.frequency_mhz + self.policy.min_frequency_step_mhz
        floor = self._efficiency_floor(f)
        if (f <= runtime_max and o.point.voltage_mv < floor <= self._voltage_climb_ceiling()
                and (not target or target <= 0 or o.expected_hashrate_ghs * f / o.point.frequency_mhz <= target)
                and self._projected_headroom(o, f, floor)):
            return floor
        return None

    def chip_step(self, point, wanted):
        """Approach a recently weak clock in fine steps at the affected VCORE."""
        risk = self.chip_caution
        if not self.sustained_search or not risk or risk["voltage_mv"] != point.voltage_mv:
            return wanted
        distance = risk["frequency_mhz"] - point.frequency_mhz
        if distance <= 0 or distance > wanted:
            return wanted
        proven = (risk.get("confirmed_below_mhz") or 0) - point.frequency_mhz
        if 0 < proven < distance and proven % 5 == 0:
            return min(wanted, proven)
        # Finish the next comparison below the troublesome setting. A later
        # 5 MHz retest still needs the normal electrical and timing gates.
        return min(wanted, max(5, ((distance - 1) // 5) * 5))

    def _sweep_span(self, o, wanted, runtime_max, target, *, voltage=None):
        """Select a comparison distance. Each individual write still moves only 5 MHz."""
        f = o.point.frequency_mhz
        v = o.point.voltage_mv if voltage is None else voltage
        limit = self.chip_step(OperatingPoint(f, v), min(wanted, 25, runtime_max - f))
        if self.gamma602_search and self._cooling_pressure(o)["active"]:
            limit = min(limit, 5)
        if target and target > 0:
            # Do not use a wider trial to leap past an operator's hashrate cap.
            limit = min(limit, math.floor(f * (target / o.expected_hashrate_ghs - 1) + 1e-6))
        for step in range(int(limit) // 5 * 5, 0, -5):
            if self._efficiency_floor(f + step) <= v and self._projected_headroom(o, f + step, v):
                return step
        return 0

    def rank_intake(self, qualified, loaded):
        """Discount a qualified destination if matching heavy runs did worse.

        A good heavy result cannot add a point or increase its score.
        The normal span, confirmation and write checks still apply.
        """
        self.retreat_points = {
            pair for pair, (amps, watts, _, _) in loaded.items()
            if amps >= self.output_current_policy.warning_a - EASE_CURRENT_A
            or watts >= self.max_power - EASE_POWER_W
        }

        def score(p):
            pair = p["frequency_mhz"], p["voltage_mv"]
            work = (2 * p["ghs"] + p["p10_ghs"]) / 3
            if pair in loaded:
                _, _, typical, tail = loaded[pair]
                work = min(work, (2 * typical + tail) / 3)
            return pair not in self.retreat_points, work

        self.intake_points = tuple((p["frequency_mhz"], p["voltage_mv"])
                                   for p in sorted(qualified, key=score, reverse=True))

    def _preferred_span(self, point, span):
        """Prefer a recently confirmed endpoint inside the independently allowed span."""
        if not self.sustained_search or self.chip_caution or span < 10:
            return span
        # Preserve a wide comparison when available. On a narrow route,
        # change the destination only if both alternatives have evidence.
        minimum = 15 if span >= 15 else 5
        allowed = {(f, v) for f, v in self.confirmed_points
                   if v == point.voltage_mv and minimum <= f - point.frequency_mhz <= span
                   and (f - point.frequency_mhz) % 5 == 0}
        ranked = [pair for pair in self.intake_points if pair in allowed]
        if span < 15 and len(ranked) < 2:
            # A hot endpoint can lack qualified windows at this intake.
            # Only shorten to a separately confirmed, matched alternative.
            top = point.frequency_mhz + span, point.voltage_mv
            if (top in allowed and top in self.retreat_points and ranked
                    and ranked[0] not in self.retreat_points):
                return ranked[0][0] - point.frequency_mhz
            return span
        if ranked:
            return ranked[0][0] - point.frequency_mhz
        candidates = (allowed - self.retreat_points) or allowed
        return max((f - point.frequency_mhz for f, _ in candidates), default=span)

    def _wider_comparison(self, o, runtime_max, target):
        """Can one proven voltage step open a more informative clock comparison?"""
        if not self.sustained_search or not self.verified_voltage_floors or self.chip_caution:
            return None
        coarse = self._aligned_coarse_step()
        span = self._sweep_span(o, coarse, runtime_max, target)
        if span not in (5, 10):
            return None
        f, v = o.point.frequency_mhz, o.point.voltage_mv
        first = f + span + 5
        floor = self._efficiency_floor(first)
        if ((first, floor) not in self.verified_voltage_floors
                or not v < floor <= min(self._voltage_climb_ceiling(), v + self.policy.voltage_step_mv)):
            return None
        wider = self._sweep_span(o, coarse, runtime_max, target, voltage=floor)
        if wider >= 15:
            # A suggestion may disappear between legs. Pin the destination,
            # but only while it still fits the live, verified route.
            if self.voltage_target_mhz is not None:
                if not f + 15 <= self.voltage_target_mhz <= f + wider:
                    return None
                return OperatingPoint(self.voltage_target_mhz, floor)
            destination = (f + self._preferred_span(OperatingPoint(f, floor), wider), floor)
            # Skip an optional voltage experiment when a verified clock at
            # the current voltage already did better under similar cooling.
            direct = (f + self._preferred_span(o.point, span), v)
            if (direct in self.confirmed_points and destination in self.confirmed_points
                    and direct in self.intake_points and destination in self.intake_points
                    and self.intake_points.index(direct) < self.intake_points.index(destination)):
                return None
            return OperatingPoint(*destination)
        return None

    def _cancel_sweep(self, reason, *, timing_evidence=None, retest=None):
        """Discard partial evidence and return directly to the lower, tested baseline."""
        kind = self.challenger_kind
        self.audit.append(("sweep_stopped", self.challenger or self.pending_retest or self.champion,
                           {"wins": self.pending_wins, "cause": "timing" if timing_evidence else "ineligible",
                            "retest": retest.frequency_mhz if retest else None}))
        self.shorter_target = None
        self.performance_retry = None
        self.sweep = self.challenger = self.challenger_kind = None
        self.pending_retest = None
        self.reference_before = self.challenger_observation = self.active_trial_id = None
        self._clear_comparison_evidence()
        self.role = TrialRole.CHAMPION
        if retest is not None:
            # Remember only where to test. No prior win, failed window or
            # intermediate sample can count toward qualifying the shorter run.
            self.pending_retest = retest
            self.challenger_kind = kind
            self.role = TrialRole.RETURN
            return self._change(
                self.champion, f"Stopped frequency comparison: {reason}. Returning to baseline "
                f"before a fresh comparison at {retest.frequency_mhz} MHz.",
            )
        if timing_evidence is not None:
            # A clock step needs better timing. Return to the tested lower clock
            # before asking the normal voltage controller for any extra VCORE.
            self.phase = TunePhase.MAXIMIZE
            if kind == "headroom_frequency":
                self.recheck_misses += 1
            self.last_frequency_rejection = timing_evidence
            self.last_frequency_rejection_unsafe = self.last_rejection_unsafe = False
            self.up_exhausted = self.down_exhausted = True
            self.voltage_probe_attempted = False
        else:
            self.last_rejection_unsafe = True
            self.voltage_probe_attempted = True
            self._after_rejection(kind)
        label = "voltage" if kind == "max_voltage" else "frequency"
        return self._change(self.champion, f"Stopped {label} comparison: {reason}. Returning to baseline.")

    def _retest_intermediate(self, baseline, runtime_max, target):
        point, kind = self.pending_retest, self.challenger_kind
        if self.maintenance:
            self._cancel_sweep("maintenance requested")
            return self._hold("Maintenance requested. Shorter retest deferred.")
        continuous = baseline.continuous_shares(self._retest_counts)
        if (not self._waiting_reference and continuous
                and baseline.rejected_delta == baseline.stale_delta == 1
                and self._sweep_measurements_valid(baseline, timing=False)
                and point.frequency_mhz <= runtime_max and not self.chip_caution
                and (not target or target <= 0 or baseline.expected_hashrate_ghs *
                     point.frequency_mhz / baseline.point.frequency_mhz <= target)):
            self._waiting_reference = True
            self._retest_counts = baseline.share_counts
            self.audit.append(("stale_replaced", point, {"scope": "retest", "wins": 0}))
            return self._hold("One stale share on return. Waiting once for a fresh baseline.")
        replacement = self._waiting_reference
        self._waiting_reference = False
        self._retest_counts = None
        self.pending_retest = None
        distance = point.frequency_mhz - self.champion.frequency_mhz
        if ((replacement and (not continuous or baseline.stale_delta != 0))
                or not self._staged_trial(kind, point) or not self._sweep_ready(baseline)
                or self._sweep_span(baseline, distance, runtime_max, target) != distance):
            if replacement:
                self._failed_replacement("retest", point, baseline, continuous)
            decision = self._cancel_sweep("baseline or limits no longer support the shorter comparison")
            return self._hold(decision.reason)
        if replacement:
            self.audit.append(("replacement_clean", point, {"scope": "retest"}))
        self.audit.append(("retest_baseline", point, {"return_mhz": baseline.point.frequency_mhz,
                                                      "return_mv": baseline.point.voltage_mv}))
        return self._start_trial(
            point, kind, baseline,
            f"Retesting the last clean step at {point.frequency_mhz} MHz with fresh measurements",
        )

    def _minor_vr_tick(self, o):
        return (set(self.preflight(o)["failed_gates"]) == {"vr_temperature_trend"}
                and o.vr_temp_slope_c_per_min is not None and 0 < o.vr_temp_slope_c_per_min <= 0.52
                and self.max_vr_temperature is not None and o.vr_temp_c is not None
                and o.vr_temp_c < self.max_vr_temperature - 10
                and not o.collapsed_domain_indexes and (o.expected_yield_ratio or 0) >= 0.95
                and (o.accepted_delta or 0) > 0 and o.rejected_delta == 0
                and o.error_pct is not None and 0 <= o.error_pct <= self.max_error_pct * 0.5
                and 0 < (o.peak_power_w or 0) < self.max_power)

    def _timing_retest_worthwhile(self, anchor, step):
        """Is the last clean step worth its own comparison after errors stopped the climb?

        A cool room lets the load forecast aim past the point where errors rise. The
        step below that point ran cleanly, so test it instead of starting over.
        """
        climbing = self._voltage_climb_active()
        kinds = ("max_frequency",) if climbing else ("max_frequency", "headroom_frequency")
        if (self.shorter_target or self.chip_caution or self.challenger_kind not in kinds
                or not climbing and not self.sustained_search
                or step.point.frequency_mhz - self.champion.frequency_mhz < (15 if climbing else 10)):
            return False
        # Only the opening baseline is available. Use its noise allowance
        # to veto a regression, never to award a win without a fresh return.
        noise = self._comparison_noise_ghs(anchor, step, anchor, self._profile(self.champion))
        return (math.isfinite(noise)
                and step.mean_hashrate_ghs >= anchor.mean_hashrate_ghs - noise
                and step.median_hashrate_ghs >= anchor.median_hashrate_ghs - noise
                and step.p10_hashrate_ghs >= anchor.p10_hashrate_ghs - noise)

    def _note_trial_result(self, reference, point, *, missed):
        if not missed:
            # A clean visit supersedes past misses even if the weather has changed.
            for miss in list(self._trial_misses):
                if miss.failed == point:
                    self._trial_misses.remove(miss)
        elif not self.chip_caution and self._sweep_ready(reference):
            self._trial_misses.append(TrialMiss(
                time.monotonic() + 6 * 3600, reference.point, point,
                reference.asic_temp_c, reference.vr_temp_c,
            ))

    def _repeated_miss(self, reference, points):
        """Skip one repeat only, then require two more independent misses."""
        now = time.monotonic()
        while self._trial_misses and self._trial_misses[0].expires <= now:
            self._trial_misses.popleft()
        if (not self._trial_misses or self.chip_caution or self._voltage_climb_active()
                or reference.point != self.champion or not self._sweep_ready(reference)):
            return None
        for point in points:
            matches = [m for m in self._trial_misses if m.failed == point and m.matches(reference)]
            if len(matches) >= 2:
                self._note_trial_result(reference, point, missed=False)
                self.audit.append(("deferred", point, {"reason": "two matched timing failures",
                    "window_seconds": reference.window_duration_seconds,
                    "return_mhz": reference.point.frequency_mhz, "return_mv": reference.point.voltage_mv}))
                return point
        return None

    def _defer_undervolt(self, reference, lower):
        """Skip one optional repeat if the measured lower voltage cannot open a clock step.

        Use the same pair, similar intake and regulator temperature, and the
        load change actually measured between the two surrounding baselines.
        This estimate cannot start a trial or authorize a write.
        """
        if not self._undervolt_miss or self.chip_caution or not self._sweep_ready(reference):
            return False
        expires, before, trial, after = self._undervolt_miss
        if time.monotonic() >= expires:
            self._undervolt_miss = None
            return False
        if before.point != reference.point or trial.point != lower:
            return False
        samples = (before, trial, after, reference)
        air = [o.asic_temp_c - CHIP_C_PER_W * o.power_w for o in samples]
        vr = [o.vr_temp_c for o in samples]
        if max(air) - min(air) > 1 or max(vr) - min(vr) > 3:
            return False
        clock = lower.frequency_mhz + self.policy.min_frequency_step_mhz

        def estimate(key):
            base = (getattr(before, key) + getattr(after, key)) / 2
            return getattr(reference, key) + getattr(trial, key) - base

        amps = self.current_forecast.predict(
            estimate("output_current_max_a"), lower.frequency_mhz, lower.voltage_mv,
            clock, lower.voltage_mv, reference.output_current_slope_a_per_min)
        watts = projected_power_w(estimate("peak_power_w"), lower.frequency_mhz,
                                  lower.voltage_mv, clock, lower.voltage_mv,
                                  reference.power_slope_w_per_min)
        if amps is None or watts is None:
            return False
        if (lower.voltage_mv >= self._efficiency_floor(clock)
                and estimate("error_pct") <= self._clock_error_limit
                and amps < self.output_current_policy.warning_a and watts < self.max_power):
            return False
        self._undervolt_miss = None
        self._note_trial_result(reference, lower, missed=False)
        self.audit.append(("deferred", lower, {"reason": "no clock headroom after undervolt",
                                                "return_mhz": reference.point.frequency_mhz,
                                                "return_mv": reference.point.voltage_mv}))
        return True

    def _alternative_clock_trial(self, reference, span, runtime_max, target, kind):
        if self.shorter_target or self.pending_candidate or self.pending_retest:
            return None
        f, v = self.champion.frequency_mhz, self.champion.voltage_mv
        miss = self._repeated_miss(reference, (OperatingPoint(f + step, v)
                                               for step in range(5, span + 1, 5)))
        if not miss:
            return None
        reason = f"Skipping one repeat after two timing stops at {miss.frequency_mhz} MHz / {v} mV"
        # History can change trial order only. Require independent timing
        # evidence now, a reachable destination and the normal voltage path.
        next_mv = v + self.policy.voltage_step_mv
        if ((self.phase == TunePhase.HOLD or not self.voltage_probe_attempted)
                and next_mv <= self._voltage_climb_ceiling()
                and self._voltage_probe_allowed(reference, fresh_only=True)[0]
                and self._sweep_span(reference, span, runtime_max, target, voltage=next_mv)
                >= miss.frequency_mhz - f):
            self.phase = TunePhase.MAXIMIZE
            self._reset_frequency_frontier()
            self.up_exhausted = self.down_exhausted = True
            decision = self._next_maximum_trial(reference, runtime_max, target)
            self.last_reason = decision.reason = f"{reason}. {decision.reason}"
            return decision
        shorter = self._sweep_span(reference, miss.frequency_mhz - f - 5, runtime_max, target)
        if shorter:
            return self._start_trial(OperatingPoint(f + shorter, v), kind, reference, reason)
        if self.phase == TunePhase.HOLD:
            return self._hold(reason)
        return self._enter_max_confirmation(reason)

    def probation_window_ready(self, o):
        """Check a fixed-clock recovery sample before the tracker credits it."""
        anchor = self.reference_before
        return bool(
            self.sweep and anchor and self.sustained_search
            and o.point == self.challenger == self.sweep.target
            and o.point.voltage_mv == self.champion.voltage_mv
            and not (self.maintenance or self.chip_caution or o.stale_delta)
            and o.continuous_shares(self.sweep.probation_counts or anchor.share_counts)
            and self._sweep_ready(o) and self._load_can_stay(o)
            and o.actual_frequency_mhz >= self.sweep.previous_clock + 0.5
            and o.error_pct <= self._clock_error_limit
            and o.mean_hashrate_ghs >= anchor.mean_hashrate_ghs * 0.98
            and o.p10_hashrate_ghs >= anchor.p10_hashrate_ghs * 0.96
        )

    def _advance_sweep(self, o, runtime_max, target, probation_remaining=0):
        sweep = self.sweep
        anchor = self.reference_before

        def stop(reason):
            return self._defer_602(o, reason) if self.gamma602_search else self._cancel_sweep(reason)

        if (not self.staged_search or sweep.target.frequency_mhz > runtime_max
                or o.point.voltage_mv != self.champion.voltage_mv
                or o.actual_frequency_mhz < sweep.previous_clock + 0.5):
            return stop("clock readback, policy or runtime limit changed")
        if not self._sweep_ready(o):
            if self.gamma602_search:
                failed = self.preflight(o)["failed_gates"]
                return stop(", ".join(sorted(failed)) or "602 step lacked clean work or stable telemetry")
            valid = self._sweep_measurements_valid(o, timing=True)
            can_retest = (valid and sweep.last_clean is not None
                          and o.mean_hashrate_ghs >= anchor.mean_hashrate_ghs * 0.98
                          and o.p10_hashrate_ghs >= anchor.p10_hashrate_ghs * 0.96)
            if can_retest and o.rejected_delta == 1:
                reason = f"{o.point.frequency_mhz} MHz had one rejected share and {o.error_pct:.3f}% errors"
                decision = self._cancel_sweep(reason, retest=sweep.last_clean.point)
                self._retest_counts = o.share_counts
                return decision
            if valid and o.rejected_delta == 0:
                reason = f"errors rose to {o.error_pct:.3f}%"
                if (o.mean_hashrate_ghs >= anchor.mean_hashrate_ghs * 0.98
                        and o.p10_hashrate_ghs >= anchor.p10_hashrate_ghs * 0.96):
                    self._note_trial_result(anchor, o.point, missed=True)
                if can_retest and self._timing_retest_worthwhile(anchor, sweep.last_clean):
                    decision = self._cancel_sweep(reason, retest=sweep.last_clean.point)
                    self._retest_counts = o.share_counts
                    self.shorter_target = sweep.last_clean.point
                    return decision
                return self._cancel_sweep(reason, timing_evidence=o)
            # A 1 C regulator tick can dominate one window. Permit settling at
            # this same clock once. Never use the failed window for an increase.
            if not sweep.probation_remaining and not sweep.waited and self._minor_vr_tick(o):
                sweep.waited = True
                return self._hold("Waiting one window for the regulator to settle at this clock")
            failed = self.preflight(o)["failed_gates"]
            return self._cancel_sweep(", ".join(sorted(failed)) or "incomplete or unstable window")
        if self.gamma602_search and (
                self.maintenance or not o.work_follows(sweep.last_clean or anchor)
                or (target and target > 0 and o.expected_hashrate_ghs > target)
                or self._efficiency_floor(o.point.frequency_mhz) > o.point.voltage_mv
                or (sweep.target.frequency_mhz - anchor.point.frequency_mhz > 5
                    and self._cooling_pressure(o)["active"])):
            return stop("602 work, cooling or operating constraints changed")
        if (o.mean_hashrate_ghs < anchor.mean_hashrate_ghs * 0.98
                or o.p10_hashrate_ghs < anchor.p10_hashrate_ghs * 0.96):
            return stop("delivered hashrate deteriorated")
        self._note_trial_result(anchor, o.point, missed=False)
        if o.point != sweep.target:
            hopeless = not sweep.promoting and o.error_pct > self._clock_error_limit
            if hopeless or not self._sweep_span(o, 5, runtime_max, target):
                if self.gamma602_search or sweep.promoting or not self._load_can_stay(o):
                    return stop("insufficient headroom for the next step")
                # This step ran cleanly and fits. Judge it instead of starting over.
                self.audit.append(("sweep_shortened", o.point, {"wanted_mhz": sweep.target.frequency_mhz}))
                self._clear_comparison_evidence()
                self.shorter_target = o.point
                self.sweep = None
                return None
            sweep.previous_clock = o.actual_frequency_mhz
            sweep.last_clean = o
            sweep.waited = False
            self.challenger = OperatingPoint(o.point.frequency_mhz + 5, o.point.voltage_mv)
            return self._change(
                self.challenger,
                f"Verified {o.point.frequency_mhz} MHz, stepping toward {sweep.target.frequency_mhz} MHz "
                f"at fixed {o.point.voltage_mv} mV",
            )
        if sweep.promoting:
            # The comparisons already decided. On the Gamma 601 one window differs from the
            # next by 1% at an unchanged setting, so a 0.5% limit here discarded one real
            # win in five. The step limits above still catch a true loss.
            if self.gamma602_search and (
                    o.median_hashrate_ghs < anchor.median_hashrate_ghs * 0.995
                    or o.p10_hashrate_ghs < anchor.p10_hashrate_ghs * 0.98):
                return stop("final ascent did not sustain the baseline")
            self.sweep = None
            return self._promote(o.point, self.challenger_kind, "win", self.active_trial_id,
                                 "Repeated comparison confirmed and final ascent verified", applied=True)
        # Returning after just one clean window resets recovery's consecutive
        # evidence. Stay only while the tracker reports real progress at the
        # adjacent cap. No extra write, comparison win or cap change here.
        if (probation_remaining > 0 and self.sustained_search and self.challenger_kind == "max_frequency"
                and o.point.frequency_mhz == runtime_max < self.configured_max_frequency
                and runtime_max == self.champion.frequency_mhz + self.policy.min_frequency_step_mhz
                and (not sweep.probation_remaining or probation_remaining < sweep.probation_remaining)
                and not (self.stale_retry_counts or self.shorter_target or self.pending_wins
                         or self.clock_pairs or self.clock_evidence)
                and not (target and target > 0 and o.expected_hashrate_ghs > target)
                and self.probation_window_ready(o)):
            sweep.probation_remaining = probation_remaining
            sweep.probation_counts = o.share_counts
            windows = "window" if probation_remaining == 1 else "windows"
            return self._hold(f"Recovery probation at {runtime_max} MHz needs "
                              f"{probation_remaining} more qualified {windows}")
        if sweep.probation_remaining:
            # An extended visit is no longer a drift-controlled comparison.
            # Get a fresh reference at the tested baseline before searching.
            self.sweep = self.challenger = self.challenger_kind = None
            self.reference_before = self.challenger_observation = self.active_trial_id = None
            self._clear_comparison_evidence()
            self.role = TrialRole.CHAMPION
            return self._change(self.champion, "Returning from recovery probation for a fresh baseline")
        self.sweep = None
        return None

    @property
    def recheck_required(self):
        if self.gamma602_search:
            return max(self.policy.qualification_windows, 6 * 2 ** min(2, max(0, self.recheck_misses - 1)))
        if self.performance_retry and not self.chip_caution and self.sustained_search:
            # Only the unchanged baseline can supply these fresh clean windows.
            return max(self.policy.qualification_windows, 3 if self.recheck_misses < 2 else 6)
        risk = self.chip_caution
        cautious = (self.sustained_search and self.champion and risk
                    and risk["voltage_mv"] == self.champion.voltage_mv
                    and 0 < risk["frequency_mhz"] - self.champion.frequency_mhz <= 10)
        return max(self.policy.qualification_windows, 12 if cautious else 6,
                   6 * (2 ** min(2, self.recheck_misses)))

    def _reset_hold_wait(self):
        if getattr(self, "_hold_replacement_pending", False):
            self.audit.append(("replacement_failed", self.champion,
                               {"scope": "hold", "cause": "interruption"}))
        self.recheck_windows = 0
        self._hold_reference = None
        self._hold_span = None
        self._hold_warnings = deque()
        self._hold_counts = None
        self._hold_stale_used = False
        self._hold_replacement_pending = False

    def interrupt_hold_wait(self):
        """A gap between windows also invalidates a pending stale replacement."""
        if self.phase == TunePhase.HOLD and self.role == TrialRole.CHAMPION:
            self._reset_hold_wait()
            self.performance_retry = None
            self.cooler_windows = 0

    def _check_hold_shares(self, o):
        # A stale window earns no credit. Keep the preceding wait once, only
        # on the ordinary hold path and with a proven counter transition.
        continuous = self._hold_counts is not None and o.continuous_shares(self._hold_counts)
        if (o.rejected_delta == o.stale_delta == 1 and continuous and self.recheck_windows
                and not self._hold_stale_used and not self.performance_retry
                and not self.chip_caution and self.maximum_champion
                and self._sweep_measurements_valid(o, timing=True)):
            self._hold_stale_used = self._hold_replacement_pending = True
            self.audit.append(("stale_replaced", o.point, {"scope": "hold", "windows": self.recheck_windows}))
            self._hold_counts = o.share_counts
            self.cooler_windows = 0
            return self._hold("One stale share during hold. Waiting for a clean replacement window")
        if (o.rejected_delta != 0 or (self._hold_counts is not None and not continuous)
                or (self._hold_replacement_pending and not self._sweep_ready(o, timing=True))):
            self._failed_replacement("hold", o.point, o, continuous)
            self._hold_replacement_pending = False
            self.interrupt_hold_wait()
            return self._hold("Hold progress reset after a reject, counter gap or failed replacement")
        if self._hold_replacement_pending:
            self.audit.append(("replacement_clean", o.point, {"scope": "hold"}))
        self._hold_replacement_pending = False
        return None

    def _recheck_maximum(self, o, runtime_max, target):
        """Permit another fixed-voltage comparison even in steady winter conditions."""
        if (not self.maximum_champion or not self._sweep_ready(o, timing=True)
                or o.point.frequency_mhz >= runtime_max
                or (target and target > 0 and o.median_hashrate_ghs >= target)):
            self._reset_hold_wait()
            return self._hold("Holding the best profile until steady mining and headroom are verified")
        span = self._sweep_span(o, self._aligned_coarse_step(), runtime_max, target)
        timing_warning = o.error_pct > self._clock_error_limit
        if timing_warning and (o.point.voltage_mv >= self._voltage_climb_ceiling()
                               or not self._voltage_step_safe(o)[0]):
            self._reset_hold_wait()
            return self._hold("Elevated errors with insufficient headroom for a voltage recheck")
        if not span and not self._next_voltage_floor(o, runtime_max, target):
            self._reset_hold_wait()
            return self._hold("No fixed-voltage step fits the clock, current, power and voltage limits")
        self.recheck_windows += 1
        self._hold_counts = o.share_counts
        if self.recheck_windows < self.recheck_required:
            return self._hold(f"Stable windows before the next frequency check: "
                              f"{self.recheck_windows}/{self.recheck_required}")
        self._reset_hold_wait()
        retry, self.performance_retry = self.performance_retry, None
        if retry and not timing_warning and span:
            if retry.mode == "shorter clock":
                span = min(span, retry.span)
                self.shorter_target = OperatingPoint(self.champion.frequency_mhz + span,
                                                     self.champion.voltage_mv)
                return self._start_trial(
                    self.shorter_target, "headroom_frequency", o,
                    "Trying a shorter comparison after a clean performance miss",
                )
            if (retry.mode == "voltage" and retry.rejected
                    and self.champion.voltage_mv < self._voltage_climb_ceiling()
                    and self._voltage_step_safe(o)[0]):
                self.phase = TunePhase.MAXIMIZE
                self._reset_frequency_frontier()
                self.last_frequency_rejection = retry.rejected
                self.last_frequency_rejection_unsafe = False
                self.up_exhausted = self.down_exhausted = True
                return self._next_maximum_trial(o, runtime_max, target)
        if (timing_warning or not span
                or (self._wider_comparison(o, runtime_max, target) and self._voltage_step_safe(o)[0])):
            self.phase = TunePhase.MAXIMIZE
            self.recheck_misses += 1
            self._reset_frequency_frontier()
            return self._next_maximum_trial(o, runtime_max, target)
        span = self._preferred_span(self.champion, span)
        alternative = self._alternative_clock_trial(o, span, runtime_max, target, "headroom_frequency")
        if alternative:
            return alternative
        return self._start_trial(
            OperatingPoint(self.champion.frequency_mhz + span, self.champion.voltage_mv),
            "headroom_frequency", o, "Rechecking sustained hashrate with fresh electrical headroom",
        )

    def _efficiency_freed_current(self, observation, runtime_max, target):
        """One neighbor per qualified undervolt, with the old maximum as a floor."""
        old, new = self.maximum_champion, self.champion
        next_frequency = new.frequency_mhz + self.policy.min_frequency_step_mhz
        if (not old or not self.output_current_policy or self.frontier_adoption
                or old.frequency_mhz != new.frequency_mhz or old.voltage_mv <= new.voltage_mv
                or next_frequency > runtime_max or self._efficiency_floor(next_frequency) > new.voltage_mv
                or (target and target > 0 and observation.median_hashrate_ghs >= target)):
            return False
        before = self._profile(old).observations[-3:]
        after = self._profile(new).observations[-3:]
        if (len(before) < 2 or len(after) < 3
                or not all(self._stable_for_fine_probe(o) for o in before + after)):
            return False
        peak = max(o.output_current_max_a for o in after)
        return (self.current_forecast.for_window(observation, next_frequency, new.voltage_mv)
                < self.output_current_policy.warning_a
                and peak < self.output_current_policy.warning_a * 0.98
                and peak <= statistics.median(o.output_current_max_a for o in before) - 0.20
                and max(o.power_w for o in after) < statistics.median(o.power_w for o in before))

    def _stable_for_fine_probe(self, o, *, timing=False):
        return (o.rejected_delta or 0) == 0 and self._probe_measurements_valid(o, timing=timing)

    def _probe_measurements_valid(self, o, *, timing):
        return bool(
            (self.gamma602_search or (self.output_current_policy
             and 0 < (o.output_current_max_a or 0) < self.output_current_policy.warning_a))
            and self._eligible(o)[0]
            and (o.window_duration_seconds or 0) >= 175 and (o.sample_count or 0) >= 35
            and not o.collapsed_domain_indexes and (o.domain_min_max_ratio or 0) >= 0.8
            and (o.expected_yield_ratio or 0) >= 0.95
            and o.error_pct is not None and 0 <= o.error_pct <= self.max_error_pct * (1 if timing else 0.5)
            and abs(o.actual_frequency_mhz - o.point.frequency_mhz) <= 5
            and abs(o.actual_voltage_mv - o.point.voltage_mv) <= 30
        )

    def _cooler_hold_ready(self, observation, runtime_max, target):
        """Reopen fine search only on sustained, real cooling at fixed load."""
        o = observation
        peak = o.output_current_max_a
        if (self.maximum_champion is None or self.output_current_policy is None
                or self.champion.frequency_mhz >= runtime_max
                or self.frontier_adoption is not None
                or not self._eligible(o)[0] or o.collapsed_domain_indexes
                or o.vr_temp_c is None or o.domain_min_max_ratio is None
                or o.domain_min_max_ratio < 0.8 or (o.expected_yield_ratio or 0) < 0.95
                or o.error_pct is None or o.error_pct > self.max_error_pct * 0.5
                or not peak or peak >= self.output_current_policy.warning_a * 0.98
                or (o.window_duration_seconds or 0) < 175
                or (target and target > 0 and o.median_hashrate_ghs >= target)):
            self.cooler_windows = 0
            return False
        if self.hold_temperatures is None:
            self.hold_temperatures = (o.asic_temp_c, o.vr_temp_c)
        asic, vr = self.hold_temperatures
        cooler = o.asic_temp_c <= asic - 5 and o.vr_temp_c <= vr - 5
        self.cooler_windows = self.cooler_windows + 1 if cooler else 0
        return self.cooler_windows >= max(3, self.policy.qualification_windows)

    def status(self) -> dict:
        champion_stats = self.profiles.get(self.champion)
        return {
            "phase": self.phase.value,
            "voltage_climb": self._voltage_climb_status(),
            "role": self.role.value,
            "champion": self.champion.as_dict(),
            "maximum_champion": (
                self.maximum_champion.as_dict() if self.maximum_champion else None
            ),
            "efficiency_champion": (
                self.efficiency_champion.as_dict()
                if self.efficiency_champion
                else None
            ),
            "hashrate_floor_ghs": _rounded_or_none(self.hashrate_floor_ghs),
            "environment_bucket": self.environment_bucket,
            "search_step_mhz": self.search_step_mhz,
            "effective_search_step_mhz": (
                self.last_cooling_pressure.get("frequency_step_mhz")
                if self.last_cooling_pressure
                else self.search_step_mhz
            ),
            "cooling_pressure": self.last_cooling_pressure,
            "pending_wins": self.pending_wins,
            "maintenance_requested": self.maintenance,
            "handoff": self.handoff.status(),
            "power_off": plan.status() if (plan := self.power_off) else None,
            "waiting_for_fresh_reference": self._waiting_reference,
            "paired_deltas_ghs": list(self.paired_deltas),
            "headroom_probe_pending": self.headroom_probe_pending,
            "gamma602_search": {
                "enabled": self.gamma602_search,
                "trial_watts": self.gamma602_trial_watts if self.gamma602_search else None,
                "retry": self.gamma602_search and self.comparison_retry,
                "warning_windows": sum(self._hold_warnings),
                "recheck_span_mhz": (self._hold_span or self.search_step_mhz
                                     if self.gamma602_search and self.phase == TunePhase.HOLD else None),
            },
            "sustained_search": {
                "enabled": self.sustained_search,
                "chip_caution": self.chip_caution if self.sustained_search else None,
                "target_mhz": self.sweep.target.frequency_mhz if self.sweep else None,
                "retest_mhz": self.pending_retest.frequency_mhz if self.pending_retest else None,
                "consistent_gains": self.consistent_gains,
                "clock_pairs": len(self.clock_pairs),
                "clock_pairs_required": CLOCK_PAIR_COUNT,
                "clock_evidence": len(self.clock_evidence),
                "clock_evidence_limit": CLOCK_EVIDENCE_LIMIT,
                "historical_target": (OperatingPoint(*self.confirmed_points[0]).as_dict()
                                      if self.sustained_search and self.confirmed_points else None),
                "shorter_target": self.shorter_target.as_dict() if self.shorter_target else None,
                "next_experiment": self.performance_retry.mode if self.performance_retry else None,
                "stale_retry": self.stale_retry_point.as_dict() if self.stale_retry_point else None,
                "hold_replacement_pending": self._hold_replacement_pending,
                "voltage_target_mhz": self.voltage_target_mhz,
                "eased_from": self.eased_from.as_dict() if self.eased_from else None,
                "verifying_promotion": bool(self.sweep and self.sweep.promoting),
                "recheck_windows": self.recheck_windows,
                "required_windows": self.recheck_required,
                "unsuccessful_rechecks": self.recheck_misses,
            },
            "pending_required_wins": self.pending_required_wins,
            "challenger": self.challenger.as_dict() if self.challenger else None,
            "challenger_kind": self.challenger_kind,
            "last_reason": self.last_reason,
            "active_trial_id": self.active_trial_id,
            "last_preflight": self.last_preflight,
            "last_comparison": self.last_comparison,
            "maximum_soak": {
                "active": self.phase == TunePhase.MAXIMUM_SOAK,
                "reason": self.maximum_soak_reason,
                "require_restart_qualification": (
                    self.policy.maximum_soak_require_restart_qualification
                ),
            },
            "frontier_adoption": (
                dict(self.frontier_adoption)
                if self.frontier_adoption is not None
                else None
            ),
            "persistence_warning": self.store.last_error,
            "device_context": dict(self.context),
            "champion_stats": (
                champion_stats.summary(self.policy) if champion_stats else None
            ),
        }

    def _cooling_pressure(self, observation: TuningObservation) -> dict:
        fan = observation.fan_speed_pct
        high_duty = high_fan_duty(self.policy, fan)
        fixed = verified_manual_full_fan(self.policy, observation, self.max_temperature, self.max_vr_temperature)
        active = high_duty and not fixed
        frequency_step = self.search_step_mhz
        if self.output_current_policy is not None:
            frequency_step = measured_step(
                observation, fine=self.policy.min_frequency_step_mhz,
                coarse=frequency_step, current_policy=self.output_current_policy,
                max_temp=self.max_temperature, max_vr_temp=self.max_vr_temperature,
                max_power=self.max_power, max_error_pct=self.max_error_pct,
                adaptive_thermal=self.sustained_search and not active,
            )
        voltage_step = self.policy.voltage_step_mv
        confirmations = self.policy.challenger_confirmations
        qualification_windows = self.policy.qualification_windows
        if high_duty:
            frequency_step = max(
                self.policy.min_frequency_step_mhz,
                min(
                    frequency_step,
                    self.policy.cooling_pressure_frequency_step_mhz,
                ),
            )
            voltage_step = max(
                1,
                min(
                    voltage_step,
                    self.policy.cooling_pressure_voltage_step_mv,
                ),
            )
        if self.gamma602_search:
            frequency_step = min(5, frequency_step)
            voltage_step = min(5, voltage_step)
            confirmations = max(2, confirmations)
        if active:
            confirmations += self.policy.cooling_pressure_extra_confirmations
            qualification_windows += (
                self.policy.cooling_pressure_extra_confirmations
            )
        return {
            "active": active,
            "manual_full_fan": fixed,
            "high_duty": high_duty,
            "fan_telemetry_enabled": self.policy.fan_telemetry_enabled,
            "fan_speed_pct": _rounded_or_none(fan),
            "fan_auto": observation.fan_auto,
            "fan_rpm": _rounded_or_none(observation.fan_rpm),
            "threshold_pct": self.policy.cooling_pressure_fan_pct,
            "frequency_step_mhz": frequency_step,
            "voltage_step_mv": voltage_step,
            "challenger_confirmations": confirmations,
            "qualification_windows": qualification_windows,
        }

    def _current_safety_gates(self, observation: TuningObservation) -> List[dict]:
        """Keep every optimizer path, including A-B-A returns, below pressure.

        The worker owns fast containment. This gate also prevents an ordinary
        optimizer/commissioning path from issuing an upward return or promoting
        evidence after the timing controller has correctly refused an increase.
        """
        policy = self.output_current_policy
        if policy is None:
            return []
        values = [observation.output_current_a]
        values.extend(
            value
            for value in (
                observation.output_current_p95_a,
                observation.output_current_max_a,
            )
            if value is not None
        )
        assessments = [policy.assess_amps(value) for value in values]
        trend = observation.output_current_slope_a_per_min
        trend_valid = trend is None or (
            not isinstance(trend, bool)
            and isinstance(trend, (int, float))
            and math.isfinite(trend)
        )
        return [
            {
                "name": "output_current_available",
                "passed": all(item.valid for item in assessments) and trend_valid,
                "detail": "valid regulator output-current telemetry is required",
            },
            {
                "name": "output_current_headroom",
                "passed": not any(item.pressure for item in assessments),
                "detail": (
                    "regulator output current must remain below "
                    f"{policy.warning_a:.3f}A before optimization or qualification"
                ),
            },
            {
                "name": "output_current_hard_limit",
                "passed": not any(item.hard_fault for item in assessments),
                "detail": (
                    "regulator output current must remain below "
                    f"{policy.hard_limit_a:.3f}A controller containment limit"
                ),
            },
        ]

    def _current_headroom_available(self, observation: TuningObservation) -> bool:
        return all(item["passed"] for item in self._current_safety_gates(observation))

    def preflight(
        self, observation: TuningObservation, for_voltage: bool = False
    ) -> dict:
        """Evaluate all exploration gates instead of stopping at the first one."""
        return self._load_checks(observation, for_voltage, "qualification")

    def ramp_preflight(self, observation: TuningObservation) -> dict:
        """Screen transit telemetry without making it optimizer evidence."""
        return self._load_checks(observation, False, "rapid_ramp")

    def _load_checks(self, observation, for_voltage, required_kind):
        gates = []
        cooling_pressure = self._cooling_pressure(observation)
        self.last_cooling_pressure = cooling_pressure
        pressure_active = cooling_pressure["high_duty"]
        asic_guardband, vr_guardband = temperature_guardbands(
            self.policy, pressure=pressure_active,
        )
        asic = temperature_trend(observation, "asic", self.max_temperature, self.policy,
                                  pressure=pressure_active)
        vr = temperature_trend(observation, "vr", self.max_vr_temperature, self.policy,
                                pressure=pressure_active)
        max_power_fraction = (
            self.policy.cooling_pressure_max_power_fraction
            if pressure_active
            else self.policy.voltage_probe_max_power_fraction
        )
        if self.gamma602_search:
            max_power_fraction = min(self.policy.voltage_probe_max_power_fraction,
                                     self.policy.cooling_pressure_max_power_fraction)

        def gate(name: str, passed: bool, detail: str) -> None:
            gates.append({"name": name, "passed": bool(passed), "detail": detail})

        gates.extend(self._current_safety_gates(observation))
        gate(
            "qualification_window",
            observation.window_kind == required_kind,
            "short diagnostic windows cannot qualify optimizer evidence",
        )
        gate("telemetry_valid", observation.valid, "observation telemetry must be valid")
        if self.sustained_search:
            gate("asic_telemetry_complete", observation.asic_telemetry_complete,
                 "every poll must include hardware errors and all four ASIC domains")
        gate(
            "mining_active",
            observation.mining_paused is not True,
            "firmware must not report mining paused",
        )
        gate(
            "faults_clear",
            observation.fault_active is not True,
            "firmware power and hardware fault fields must be clear",
        )
        gate(
            "hashrate_positive",
            observation.median_hashrate_ghs > 0,
            "median hashrate must be positive",
        )
        gate(
            "actual_frequency_available",
            observation.actual_frequency_mhz > 0,
            "actual frequency telemetry must be positive",
        )
        gate(
            "actual_voltage_available",
            observation.actual_voltage_mv > 0,
            "actual voltage telemetry must be positive",
        )
        if self.output_current_policy is not None:
            gate(
                "clock_readback",
                clock_matches(observation.point.frequency_mhz, observation.actual_frequency_mhz, gamma601=True),
                "the reported clock must match the request or its BM1370 divider result",
            )
            gate(
                "vcore_readback",
                abs(observation.actual_voltage_mv - observation.point.voltage_mv) <= 30,
                "measured VCORE must be within 30 mV of the request",
            )
        gate(
            "asic_temperature_available",
            observation.asic_temp_c is not None,
            "ASIC temperature telemetry is required",
        )
        gate("power_available", observation.power_w is not None, "power telemetry is required")
        gate(
            "vr_temperature_available",
            self.max_vr_temperature is None or observation.vr_temp_c is not None,
            "VR temperature telemetry is required when a VR limit is configured",
        )
        gate(
            "input_voltage_available",
            observation.min_input_voltage_mv is not None,
            "input-voltage telemetry is required",
        )
        if self.policy.fan_telemetry_enabled:
            gate(
                "fan_available",
                observation.fan_speed_pct is not None or observation.fan_rpm is not None,
                "fan percentage or RPM telemetry is required",
            )
        gate(
            "error_limit",
            for_voltage
            or observation.error_pct is None
            or observation.error_pct <= self.max_error_pct,
            (
                "elevated error may justify a bounded voltage diagnosis"
                if for_voltage
                else f"error must not exceed {self.max_error_pct:.3f}%"
            ),
        )
        gate(
            "asic_temperature_guardband",
            asic.temperature_c is not None
            and asic.temperature_c < self.max_temperature - asic_guardband,
            f"ASIC temperature requires {asic_guardband:.1f}C exploration headroom",
        )
        gate(
            "vr_temperature_guardband",
            self.max_vr_temperature is None
            or (
                vr.temperature_c is not None
                and vr.temperature_c < self.max_vr_temperature - vr_guardband
            ),
            f"VR temperature requires {vr_guardband:.1f}C exploration headroom",
        )
        gate(
            "power_guardband",
            observation.power_w is not None
            and observation.power_w < self.max_power * max_power_fraction,
            f"power must remain below {max_power_fraction * 100:g}% of the budget "
            f"({self.max_power * max_power_fraction:g} W)",
        )
        gate(
            "input_voltage",
            observation.min_input_voltage_mv is not None
            and observation.min_input_voltage_mv >= self.policy.min_input_voltage_mv,
            f"input voltage must remain at or above {self.policy.min_input_voltage_mv:.0f}mV",
        )
        gate("asic_temperature_trend", asic.passed, asic.detail)
        if self.max_vr_temperature is not None or self.sustained_search:
            gate("vr_temperature_trend", vr.passed, vr.detail)
        gate(
            "domain_balance",
            for_voltage
            or observation.domain_spread_ratio is None
            or observation.domain_spread_ratio
            <= self.policy.max_domain_spread_ratio,
            (
                "domain imbalance is diagnostic evidence for a voltage trial"
                if for_voltage
                else "ASIC-domain imbalance must remain within the exploration limit"
            ),
        )
        if pressure_active:
            gate(
                "fan_physical_health",
                observation.fan_rpm is not None
                and observation.fan_rpm
                >= self.policy.cooling_pressure_min_fan_rpm,
                "high-duty cooling requires healthy fan tachometer evidence",
            )
        failed = [item["name"] for item in gates if not item["passed"]]
        result = {
            "eligible": not failed,
            "failed_gates": failed,
            "gates": gates,
            "cooling_pressure": cooling_pressure,
            "effective_limits": {
                "output_current_warning_a": (
                    self.output_current_policy.warning_a
                    if self.output_current_policy is not None else None
                ),
                "output_current_hard_limit_a": (
                    self.output_current_policy.hard_limit_a
                    if self.output_current_policy is not None else None
                ),
                "asic_guardband_c": asic_guardband,
                "vr_guardband_c": vr_guardband,
                "asic_temperature_band": asic.band,
                "vr_temperature_band": vr.band,
                "max_asic_slope_c_per_min": asic.limit,
                "max_vr_slope_c_per_min": vr.limit,
                "max_power_fraction": max_power_fraction,
            },
        }
        self.last_preflight = result
        return result

    def _profile(self, point: OperatingPoint) -> ProfileStats:
        if point not in self.profiles:
            self.profiles[point] = ProfileStats(point)
        return self.profiles[point]

    def _track_small_gain(self, before, candidate, after, kind):
        """Consistent gains can justify one more test, never a substitute win."""
        c = self.last_comparison
        step = candidate.point.frequency_mhz - before.point.frequency_mhz
        if (not self._staged_trial(kind, candidate.point) or step > 10 or self.paired_deltas
                or not (c["outcome"] == "win" or c.get("inconclusive"))):
            self.consistent_gains = 0
            return
        # Adjacent A-B-A tests share a baseline. Do not average their deltas
        # into a confidence score or let one spike pay for two negligible gains.
        minimum = 0.5 * before.expected_hashrate_ghs * step / before.point.frequency_mhz
        mean_gain = candidate.mean_hashrate_ghs - (before.mean_hashrate_ghs + after.mean_hashrate_ghs) / 2
        if c["delta_ghs"] >= minimum and mean_gain >= minimum and c["p10_delta_ghs"] >= 0:
            self.consistent_gains += 1
        else:
            self.consistent_gains = 0

    def _retry_voltage_floor(self, before, candidate, after):
        """A small dip at a verified floor can be remeasured, never counted as a pass."""
        c = self.last_comparison
        noise = c["noise_requirement_ghs"]
        return bool(
            self.voltage_target_mhz and not self.last_rejection_unsafe
            and c.get("actual_point_changed") is not False
            and all(self._sweep_ready(x) for x in (before, candidate, after))
            and candidate.error_pct <= max(before.error_pct, after.error_pct)
            and -2 * noise <= c["delta_ghs"] <= noise and c["p10_delta_ghs"] >= -2 * noise
            and candidate.median_hashrate_ghs >= 0.98 * c["reference_hashrate_ghs"]
            and candidate.mean_hashrate_ghs >= 0.98 * (before.mean_hashrate_ghs + after.mean_hashrate_ghs) / 2
            and candidate.p10_hashrate_ghs >= 0.96 * c["reference_p10_ghs"]
        )

    def _pooled_clock_check(self, before, candidate, after, kind):
        """Add up repeated clock comparisons until they settle the question.

        One comparison is noisier than the gain it looks for, so asking for
        separate wins lets one unlucky result end a climb that pays. Weigh "gains
        what the clock promises" against "gains nothing" over the whole set.
        Return None to leave the decision to the individual comparison.
        """
        c = self.last_comparison
        step = candidate.point.frequency_mhz - before.point.frequency_mhz
        healthy = (self._staged_trial(kind, candidate.point) and step > 0
                   and not self.gamma602_search
                   and (kind == "max_frequency" or self.maximum_champion == self.champion)
                   and candidate.continuous_shares(before.share_counts)
                   and after.continuous_shares(candidate.share_counts)
                   and self._performance_miss(before, candidate, after))
        if not healthy or any(e.point != candidate.point for e in self.clock_evidence):
            self.clock_evidence.clear()
        if not healthy:
            if self.sustained_search and self._staged_trial(kind, candidate.point):
                c["pool_skipped"] = self._pool_blockers(before, candidate, after)
            return None
        # A draft can look like an entire 5 MHz gain. Compare against
        # interpolated intake, so a slow linear change cancels out. Never
        # award work by applying an assumed GH/s per degree correction.
        start, trial, end = (o.asic_temp_c - CHIP_C_PER_W * o.power_w
                             for o in (before, candidate, after))
        reference = (start + end) / 2
        c["intake_offset_c"] = round(trial - reference, 2)
        if (abs(trial - reference) > 1 or abs(end - start) > 2
                or any(abs(e.reference_air_c - reference) > 1 for e in self.clock_evidence)):
            self.clock_evidence.clear()
            self.pending_wins = self.consistent_gains = 0
            c.update(failed_metric="intake_drift", inconclusive=True)
            return "reject", "Cooling changed too much to compare these clock readings"
        promised = before.expected_hashrate_ghs * step / before.point.frequency_mhz
        work = candidate.mean_hashrate_ghs - (before.mean_hashrate_ghs + after.mean_hashrate_ghs) / 2
        # Mean work carries more weight than the median of the same window.
        self.clock_evidence.append(ClockEvidence(candidate.point, (c["delta_ghs"] + 2 * work) / 3,
                                                 c["p10_delta_ghs"], reference, work))
        n = len(self.clock_evidence)
        scatter = CLOCK_SCATTER * c["reference_hashrate_ghs"]
        score = CLOCK_PRIOR_SCORE + promised / scatter ** 2 * sum(
            e.gain - promised / 2 for e in self.clock_evidence)
        gain = statistics.mean(e.gain for e in self.clock_evidence)
        tail_ok = statistics.mean(e.tail for e in self.clock_evidence) >= -c["noise_requirement_ghs"]
        c.update(clock_comparisons=n, clock_score=round(score, 2), pooled_gain_ghs=gain, inconclusive=False)
        self.consistent_gains = 0
        summary = f"{n} pooled clock comparison{'s' * (n > 1)} averaged {gain:+.1f} of {promised:.1f} GH/s"
        # For a single 5 MHz step the gain is smaller than the scatter.
        # After three comparable trials, avoid another round trip when
        # both typical and accumulated work agree on a positive gain.
        repeated = (step == 5 and n >= 3 and gain >= promised / 4
                    and statistics.median(e.gain for e in self.clock_evidence) > 0
                    and sum(e.mean_gain for e in self.clock_evidence) > 0)
        last = n >= CLOCK_EVIDENCE_LIMIT
        # For small steps the prior alone can still outweigh five flat
        # observations. Require positive measured work even at the cutoff.
        if tail_ok and gain > 0 and (score >= CLOCK_ACCEPT_SCORE or (repeated or last) and score > 0):
            self.clock_evidence.clear()
            c.pop("failed_metric", None)
            return "win", summary
        if last or score <= -CLOCK_EVIDENCE_SCORE:
            self.clock_evidence.clear()
            c["failed_metric"] = "median_gain" if tail_ok else "lower_tail"
            return "reject", summary
        return "remeasure", f"{summary}. Gathering another complete comparison"

    def _paired_clock_check(self, before, candidate, after, kind, outcome, detail):
        """Let a fixed set of small 602 clock comparisons earn one confirmation.

        Keep strong individual wins. Once a set is open, no member can win
        alone or replace an earlier observation. A gap invalidates the set.
        """
        step = candidate.point.frequency_mhz - before.point.frequency_mhz
        c = self.last_comparison
        if not self.gamma602_search or not 0 < step <= 10:
            return outcome, detail
        noise = c["noise_requirement_ghs"]
        mean_gain = candidate.mean_hashrate_ghs - (before.mean_hashrate_ghs + after.mean_hashrate_ghs) / 2
        minimum = before.expected_hashrate_ghs * step / before.point.frequency_mhz * 0.5
        # Never pool losses or let one large gain rescue a weak set.
        # The 602 uses the full comparison noise, including baseline drift.
        if outcome == "win" and not self.clock_pairs:
            return outcome, detail
        if (kind != "max_frequency" or (outcome != "win" and not c.get("inconclusive"))
                or c["delta_ghs"] < minimum or mean_gain < minimum or c["p10_delta_ghs"] < 0
                or not candidate.work_follows(before) or not after.work_follows(candidate)
                or not all(self._sweep_ready(o) for o in (before, candidate, after))):
            partial = bool(self.clock_pairs)
            self.clock_pairs.clear()
            if partial and outcome == "win":
                c.update(inconclusive=True, failed_metric="paired_gain")
                return "reject", "Incomplete 602 set cannot count as a confirmation"
            return outcome, detail
        self.clock_pairs.append(ClockPair(c["delta_ghs"], mean_gain, c["p10_delta_ghs"], noise))
        n = len(self.clock_pairs)
        c.update(clock_pairs=n, inconclusive=False)
        self.consistent_gains = 0
        if n < CLOCK_PAIR_COUNT:
            c.pop("failed_metric", None)
            return "remeasure", (f"Small clock comparison {n}/{CLOCK_PAIR_COUNT} measured. "
                                 "Gathering another complete pair")

        pairs, self.clock_pairs = self.clock_pairs, []
        typical = max(p.noise for p in pairs)
        # Adjacent A-B-A comparisons share an A window. Both interior A
        # windows count twice. Retain the noise floor and observed spread.
        # Mean work carries more weight, with a separate median and tail gate.
        scores = [(p.median + 2 * p.mean) / 3 for p in pairs]
        threshold = max(minimum, before.median_hashrate_ghs * self.policy.noise_floor_pct / 100,
                        typical * math.sqrt(2 * n - 0.5) / n, statistics.stdev(scores) / math.sqrt(n))
        gain = statistics.mean(p.median for p in pairs)
        work = statistics.mean(p.mean for p in pairs)
        tail = statistics.mean(p.tail for p in pairs)
        score = statistics.median(scores)
        consistent = sum(p.median > 0 and p.mean > 0 for p in pairs)
        c.update(paired_gain_ghs=gain, paired_work_ghs=work, paired_tail_ghs=tail,
                 paired_score_ghs=score, paired_threshold_ghs=threshold)
        if (consistent >= 2 and gain > minimum and work > minimum and score > threshold
                and tail >= (0 if step == 5 else -0.5 * threshold)):
            c.pop("failed_metric", None)
            return "win", (f"{n} paired comparisons scored {score:.1f} GH/s "
                           f"above {threshold:.1f} GH/s uncertainty. One confirmation earned")
        c.update(inconclusive=True, failed_metric="paired_gain")
        return "reject", f"{n} paired comparisons did not establish a sustained clock gain"

    def _pool_blockers(self, before, candidate, after):
        """Name what kept a clock comparison out of the pool. For the record only."""
        c, legs = self.last_comparison, (before, candidate, after)
        checks = {
            "shares": candidate.continuous_shares(before.share_counts)
                      and after.continuous_shares(candidate.share_counts),
            "caution": not self.chip_caution, "unsafe": not self.last_rejection_unsafe,
            "baseline": before.point == after.point == self.champion,
            "windows": all(self._sweep_ready(o) for o in legs),
            "candidate_drop": (candidate.median_hashrate_ghs >= c["reference_hashrate_ghs"] * 0.98
                               and candidate.p10_hashrate_ghs >= c["reference_p10_ghs"] * 0.96),
            "baseline_drift": (after.mean_hashrate_ghs >= before.mean_hashrate_ghs * 0.98
                               and after.p10_hashrate_ghs >= before.p10_hashrate_ghs * 0.96),
        }
        return [name for name, ok in checks.items() if not ok] or ["other"]

    def _performance_miss(self, before, candidate, after):
        """Permit a different experiment only after an intact, healthy A-B-A."""
        return bool(
            self.sustained_search and not self.policy.maximum_soak_enabled
            and not self.chip_caution and not self.last_rejection_unsafe
            and self.last_comparison.get("actual_point_changed") is not False
            and before.point == after.point == self.champion
            and all(self._sweep_ready(o) for o in (before, candidate, after))
            and candidate.median_hashrate_ghs >= self.last_comparison["reference_hashrate_ghs"] * 0.98
            and candidate.mean_hashrate_ghs >= (before.mean_hashrate_ghs + after.mean_hashrate_ghs) * 0.49
            and candidate.p10_hashrate_ghs >= self.last_comparison["reference_p10_ghs"] * 0.96
            and after.mean_hashrate_ghs >= before.mean_hashrate_ghs * 0.98
            and after.p10_hashrate_ghs >= before.p10_hashrate_ghs * 0.96
        )

    def _shorter_comparison(self, after, kind, point, runtime_max, target):
        """Spend a qualified bridge on one shorter clock trial before rolling back."""
        if self.shorter_target or (kind != "max_voltage" and not self._voltage_climb_active()):
            return None
        if kind == "max_voltage" and self.voltage_target_mhz:
            # The rejected voltage is gone. Recompute at the measured return
            # point, never assuming that the extra VCORE is still available.
            span = self._sweep_span(after, self._aligned_coarse_step(), runtime_max, target)
            if not 0 < span <= 10:
                return None
        elif kind == "max_frequency" and point.frequency_mhz - self.champion.frequency_mhz >= 20:
            span = self._sweep_span(after, point.frequency_mhz - self.champion.frequency_mhz - 5,
                                    runtime_max, target)
            if not span:
                return None
        else:
            return None
        self._clear_comparison_evidence()
        self.shorter_target = OperatingPoint(self.champion.frequency_mhz + span, self.champion.voltage_mv)
        return self._start_trial(
            self.shorter_target, "max_frequency", after,
            f"Wider comparison missed. Retesting at the qualified {self.champion.voltage_mv} mV",
        )

    def _finish_trial(
        self,
        after: TuningObservation,
        *,
        runtime_max: int,
        target_hashrate_cap: Optional[float],
    ) -> TuneDecision:
        before = self.reference_before
        candidate = self.challenger_observation
        point = self.challenger
        kind = self.challenger_kind
        completed_trial_id = self.active_trial_id
        self.role = TrialRole.CHAMPION
        self.reference_before = None
        self.challenger_observation = None

        # The return is also the reference for the next repeat. A bad
        # reference invalidates the comparison, without supplying evidence
        # that the candidate lost or needs extra voltage.
        discard_reason = None
        if not before or not candidate or not point or not kind:
            discard_reason = "incomplete trial evidence discarded"
        elif not self._staged_trial(kind, point):
            eligible, reason = self._eligible(after, for_voltage="voltage" in kind)
            if not eligible:
                discard_reason = f"comparison discarded at return to baseline: {reason}"

        if discard_reason:
            self.audit.append(("comparison_discarded", point or self.champion,
                               {"wins": self.pending_wins, "cause": "rejected_work" if any(
                                   o and o.rejected_delta for o in (before, candidate, after)) else "ineligible"}))
            self.shorter_target = None
            self._clear_comparison_evidence()
            self.challenger = None
            self.challenger_kind = None
            self.last_comparison = None
            decision = self._hold(discard_reason)
            decision.details = {"trial_id": completed_trial_id, "discarded": True}
            self.active_trial_id = None
            return decision

        if self.gamma602_search and kind in ("max_frequency", "max_voltage"):
            if (not candidate.work_follows(before) or not after.work_follows(candidate)
                    or not self._sweep_ready(after, timing=True)
                    or not self._sweep_ready(candidate, timing=True)
                    or point.frequency_mhz > runtime_max):
                return self._defer_602(after, "Work or telemetry interrupted the comparison")
            if kind == "max_voltage" and candidate.error_pct > self.max_error_pct * 0.5:
                return self._defer_602(after, "602 voltage trial did not clear the timing warning")
            if kind == "max_voltage" and (
                    not self._voltage_step_safe(after)[0]
                    or point.voltage_mv > self._voltage_climb_ceiling()
                    or not self._projected_headroom(candidate, point.frequency_mhz + 5, point.voltage_mv)):
                return self._defer_602(after, "Voltage trial no longer leaves clock headroom")
        if self._staged_trial(kind, point):
            distance = point.frequency_mhz - self.champion.frequency_mhz
            span = (self._sweep_span(after, distance, runtime_max, target_hashrate_cap)
                    if self._sweep_ready(after) and point.frequency_mhz <= runtime_max else 0)
            if span < distance:
                # A small rise in baseline load can rule out the original
                # endpoint. Keep only the shorter distance, never prior wins.
                reason = "Baseline no longer supports another ascent"
                shorter = (span > 0 and not self.maintenance and not self._voltage_climb_active()
                           and (self.gamma602_search or not (self.chip_caution or self.shorter_target)))
                if shorter:
                    reason += f". Rechecking up to +{span} MHz with fresh evidence"
                if self.gamma602_search:
                    return self._defer_602(after, reason, next_span=span if shorter else None)
                retest = None
                if shorter:
                    retest = OperatingPoint(self.champion.frequency_mhz + span, self.champion.voltage_mv)
                decision = self._cancel_sweep(reason, retest=retest)
                if retest:
                    self._retest_counts = after.share_counts
                    self.shorter_target = retest
                return self._hold(decision.reason)
        outcome, detail = self._compare(before, candidate, after, kind)

        def record_comparison(result):
            details = self.last_comparison
            self.audit.append(("comparison", point, {
                "outcome": result, "purpose": kind, "delta_ghs": details["delta_ghs"],
                "noise_ghs": details["noise_requirement_ghs"],
                "tail_delta_ghs": details["p10_delta_ghs"],
                "failed_metric": details.get("failed_metric") if result == "reject" else None,
                "gates": (details.get("preflight") or {}).get("failed_gates", []),
                "error_pct": candidate.error_pct, "wins_before": self.pending_wins,
                "return_mhz": after.point.frequency_mhz, "return_mv": after.point.voltage_mv,
                **{k: details[k] for k in ("clock_score", "pool_skipped") if k in details},
            }))

        if self.maintenance:
            record_comparison("maintenance")
            self._clear_comparison_evidence()
            self.challenger = self.challenger_kind = self.active_trial_id = self.shorter_target = None
            decision = self._hold("Comparison returned to baseline. No new trial during maintenance.")
            decision.details.update(completed_trial_id=completed_trial_id, comparison=self.last_comparison)
            return decision
        if kind == "eff_voltage":
            self._undervolt_miss = None
        if (kind == "eff_voltage" and self.sustained_search
                and before.point == after.point == self.champion and candidate.point == point
                and self._sweep_ready(before) and self._sweep_ready(after)
                and self._sweep_ready(candidate, timing=True)):
            if (outcome == "reject" and not self.chip_caution
                    and candidate.continuous_shares(before.share_counts)
                    and after.continuous_shares(candidate.share_counts)
                    and any(self.last_comparison.get(k) is False for k in ("error_ok", "hash_ok", "tail_ok"))):
                self._undervolt_miss = (time.monotonic() + 6 * 3600, before, candidate, after)
            if outcome == "reject" and self.last_comparison.get("error_ok") is False:
                self._note_trial_result(before, point, missed=True)
            elif outcome == "win" or self.last_comparison.get("error_ok") is True:
                self._note_trial_result(before, point, missed=False)
        self._track_small_gain(before, candidate, after, kind)
        pooled = None
        if self._staged_trial(kind, point):
            pooled = self._pooled_clock_check(before, candidate, after, kind)
            outcome, detail = pooled or self._paired_clock_check(before, candidate, after, kind, outcome, detail)
            self.last_comparison.update(outcome=outcome, detail=detail)
            if outcome == "remeasure":
                record_comparison(outcome)
                decision = self._start_trial(point, kind, after, detail)
                decision.details.update(completed_trial_id=completed_trial_id, comparison=self.last_comparison)
                return decision
        key = (point, kind)
        if self.gamma602_search and kind == "max_voltage" and outcome == "win":
            # Voltage alone is never a new maximum. Require a verified clock gain.
            outcome = "bridge"
            self.last_comparison["outcome"] = outcome
        if self.sustained_search and kind == "max_voltage":
            target = self.voltage_target_mhz
            if (not self._voltage_step_safe(after)[0] or not self._sweep_ready(candidate, timing=True)
                    or point.voltage_mv > self._voltage_climb_ceiling()
                    or point.frequency_mhz > runtime_max
                    or (target and (self._wider_comparison(after, runtime_max, target_hashrate_cap)
                                    != OperatingPoint(target, point.voltage_mv)
                                    or not self._projected_headroom(candidate, target, point.voltage_mv)))):
                outcome, detail = "reject", "voltage trial no longer has a qualified candidate and baseline"
                self.last_rejection_unsafe = True
                self.last_comparison.update(outcome=outcome, detail=detail, inconclusive=False)
            elif outcome == "reject" and target:
                self.last_comparison["inconclusive"] = self._retry_voltage_floor(before, candidate, after)
            elif outcome == "win":
                # Higher VCORE alone does not demonstrate faster sustained mining.
                # Roll it back unless it unlocks a verified clock gain.
                outcome = "bridge"
                self.last_comparison.update(outcome=outcome)
        record_comparison(outcome)
        if self.gamma602_search and kind == "max_frequency" and outcome == "reject":
            comparison = self.last_comparison
            if (self.last_rejection_unsafe or comparison.get("actual_point_changed") is False
                    or comparison.get("failed_metric") == "rejected_work"):
                return self._defer_602(after, detail)
            if comparison.get("inconclusive"):
                if self.comparison_retry:
                    span = point.frequency_mhz - self.champion.frequency_mhz
                    return self._defer_602(after, "Two inconclusive comparisons at the same clock",
                                           next_span=span - 5 if span > 10 else None)
                # Even a preceding win cannot carry through a noisy comparison.
                self._clear_comparison_evidence()
                self.comparison_retry = True
                self.challenger = self.challenger_kind = self.active_trial_id = None
                self.audit.append(("noise_retry", point, {"cause": comparison.get("failed_metric", "median_gain")}))
                decision = self._hold("Waiting for a fresh baseline to retry an inconclusive 602 trial")
                decision.details.update(completed_trial_id=completed_trial_id, comparison=comparison)
                return decision
        extra = self.consistent_gains == 3 and self.pending_wins == 1
        if (outcome == "reject" and self.sustained_search and (not self.comparison_retry or extra)
                and not self.paired_deltas and self.last_comparison.get("inconclusive")):
            self.comparison_retry = True
            if extra:
                detail = ("Three consistent small gains but only one confirmed win. "
                          "Requiring a fresh comparison above the noise threshold")
            decision = self._start_trial(point, kind, after,
                                         f"{detail}. Collecting another complete comparison")
            decision.details.update(completed_trial_id=completed_trial_id, comparison=self.last_comparison)
            return decision
        if outcome == "reject" and self.last_comparison.get("failed_metric") == "intake_drift":
            # A second draft is no evidence of a timing problem. Do not
            # spend another comparison or try more voltage on that basis.
            self._cancel_sweep(detail)
            decision = self._hold(detail)
            decision.details.update(completed_trial_id=completed_trial_id, comparison=self.last_comparison)
            return decision
        # One independent low-anchor comparison before a long soak. A weak
        # lower tail, a reject, or a failed protection check is never noise.
        if (outcome == "reject" and kind == "max_frequency"
                and self.policy.maximum_soak_enabled and not self.staged_search
                and not self.chip_caution and not self.last_rejection_unsafe
                and not self.pending_wins and self.champion not in self._soak_rechecked
                and self.champion.frequency_mhz <= self.min_frequency + self.policy.min_frequency_step_mhz
                and self.champion.frequency_mhz < point.frequency_mhz <= runtime_max
                and point.frequency_mhz - self.champion.frequency_mhz <= self.policy.min_frequency_step_mhz
                and point.voltage_mv == self.champion.voltage_mv
                and self.last_comparison.get("actual_point_changed") is not False
                and abs(self.last_comparison["delta_ghs"]) <= self.last_comparison["noise_requirement_ghs"]
                and self.last_comparison["p10_delta_ghs"] >= -self.last_comparison["noise_requirement_ghs"]
                and (not target_hashrate_cap or after.median_hashrate_ghs < target_hashrate_cap)
                and all(o.rejected_delta == 0 and (o.accepted_delta or 0) > 0
                        and o.error_pct is not None and 0 <= o.error_pct <= self.max_error_pct / 2
                        and self._eligible(o)[0] for o in (before, candidate, after))):
            self._soak_rechecked.add(self.champion)
            self.audit.append(("soak_recheck", point, {}))
            self._clear_comparison_evidence()
            self.challenger = self.challenger_kind = self.active_trial_id = None
            self._soak_recheck_pending = True
            # Do not reuse the last return as the next baseline. Re-enter
            # ordinary candidate selection so reduced caps still apply.
            decision = self._hold("Waiting for an independent baseline before a low-clock maximum soak")
            decision.details.update(completed_trial_id=completed_trial_id, comparison=self.last_comparison)
            return decision
        if outcome in {"win", "bridge"}:
            pressure_confirmations = max(
                self._cooling_pressure(item)["challenger_confirmations"]
                for item in (before, candidate, after)
            )
            if self.paired_deltas:
                pressure_confirmations = max(3, pressure_confirmations)
                if len(self.paired_deltas) == 1:
                    # Earlier ordinary wins did not pass the stricter paired gates.
                    self.pending_wins = 0
            # A settled set has already repeated what a second win would show.
            wins = 2 if pooled else 1
            if self.pending_candidate == key:
                self.pending_wins += wins
                self.pending_required_wins = max(
                    self.pending_required_wins,
                    pressure_confirmations,
                )
            else:
                self.pending_candidate = key
                self.pending_wins = wins
                self.pending_required_wins = pressure_confirmations
            if self._provisional_voltage(kind, before, candidate, after):
                self.pending_required_wins = 1

            if self.pending_wins < self.pending_required_wins:
                self.challenger = point
                self.challenger_kind = kind
                decision = self._start_trial(
                    point,
                    kind,
                    after,
                    f"{detail}; repeating challenger confirmation "
                    f"{self.pending_wins + 1}/{self.pending_required_wins}",
                )
                decision.details.update(
                    {
                        "completed_trial_id": completed_trial_id,
                        "comparison": self.last_comparison,
                    }
                )
                return decision

            if self._staged_trial(kind, point):
                self.audit.append(("verification", point, {"wins": self.pending_wins}))
                decision = self._start_trial(
                    point, kind, after, f"{detail}; verifying the winning clock step by step",
                    promoting=True,
                )
                decision.details.update(completed_trial_id=completed_trial_id, comparison=self.last_comparison)
                return decision
            return self._promote(point, kind, outcome, completed_trial_id,
                                 f"{detail}; promoted after repeated A-B-A confirmation")

        performance_only = (kind in ("max_frequency", "headroom_frequency", "max_voltage")
                            and self._performance_miss(before, candidate, after))
        if performance_only:
            fallback = self._shorter_comparison(after, kind, point, runtime_max, target_hashrate_cap)
            if fallback:
                fallback.details.update(completed_trial_id=completed_trial_id, comparison=self.last_comparison)
                return fallback
        shorter = self.shorter_target
        self.shorter_target = None
        self._clear_comparison_evidence()
        self.challenger = None
        self.challenger_kind = None
        if (
            kind == "max_frequency"
            and candidate.point.frequency_mhz > self.champion.frequency_mhz
        ):
            # Preserve the failed upward frontier as timing-margin evidence. The
            # deliberate lower-neighbor probe must not overwrite it before the
            # voltage diagnosis runs, and the finer steps that follow a rejected
            # coarse step must not erase the coarse step's stronger evidence.
            # A gate rejection never displaces a real (safe) measurement.
            current = self.last_frequency_rejection
            if (
                current is None
                or self.last_frequency_rejection_unsafe
                or (
                    not self.last_rejection_unsafe
                    and candidate.point.frequency_mhz >= current.point.frequency_mhz
                )
            ):
                self.last_frequency_rejection = candidate
                self.last_frequency_rejection_unsafe = self.last_rejection_unsafe
        self._after_rejection(kind)
        if performance_only and kind == "headroom_frequency":
            # Avoid repeating the identical hold probe indefinitely. Recheck
            # the lower clock first, then test voltage if that also misses.
            span = point.frequency_mhz - self.champion.frequency_mhz
            if not shorter and span >= 10:
                self.performance_retry = PerformanceRetry(self.champion, "shorter clock", span - 5)
            else:
                self.performance_retry = PerformanceRetry(self.champion, "voltage", rejected=candidate)
            self.recheck_windows = 1
        elif performance_only and (kind == "max_voltage" or shorter):
            anchor = self.voltage_bridge_origin or self.champion
            mode = "voltage floor" if self._efficiency_floor(anchor.frequency_mhz + 5) > anchor.voltage_mv else "clock"
            self.performance_retry = PerformanceRetry(anchor, mode)
        if shorter and kind == "max_frequency":
            # This was the last chance at the previous voltage. No new
            # voltage request can be justified by the same failed comparison.
            self.up_exhausted = self.down_exhausted = self.voltage_probe_attempted = True

        if self.phase == TunePhase.MAXIMIZE:
            next_decision = self._next_maximum_trial(
                after, runtime_max, target_hashrate_cap
            )
        elif self.phase == TunePhase.EFFICIENCY:
            next_decision = self._next_efficiency_trial(after)
        else:
            next_decision = self._hold(detail)
        next_decision.reason = f"{detail}; {next_decision.reason}"
        self.last_reason = next_decision.reason
        next_decision.details.update(
            {
                "completed_trial_id": completed_trial_id,
                "comparison": self.last_comparison,
                "promoted": False,
            }
        )
        if self.role != TrialRole.CHALLENGER:
            self.active_trial_id = None
        return next_decision

    def _promote(self, point, kind, outcome, completed_trial_id, reason, *, applied=False):
        previous = self.champion
        clock_target = self.voltage_target_mhz
        self._clear_comparison_evidence()
        self.shorter_target = self.performance_retry = None
        self.champion = point
        self.role = TrialRole.CHAMPION
        self.challenger = self.challenger_kind = self.reference_before = None
        self._after_promotion(previous, point, kind, outcome)
        if kind == "max_voltage" and outcome == "bridge" and clock_target:
            # A thermal band change can remove the historical hint between
            # windows. It must never enlarge an already planned comparison.
            self.search_step_mhz = min(self.search_step_mhz, clock_target - point.frequency_mhz)
        self.active_trial_id = None
        decision = self._hold(reason) if applied else self._change(point, reason)
        decision.details = {
            "trial_id": completed_trial_id,
            "comparison": self.last_comparison,
            "promoted": True,
            "previous_champion": previous.as_dict(),
            "new_champion": point.as_dict(),
        }
        return decision

    def _compare(
        self,
        before: TuningObservation,
        candidate: TuningObservation,
        after: TuningObservation,
        kind: str,
    ) -> Tuple[str, str]:
        reference_hash = statistics.median(
            [before.median_hashrate_ghs, after.median_hashrate_ghs]
        )
        reference_p10 = statistics.median(
            [before.p10_hashrate_ghs, after.p10_hashrate_ghs]
        )
        champion_stats = self._profile(self.champion)
        noise = self._comparison_noise_ghs(before, candidate, after, champion_stats)
        delta = candidate.median_hashrate_ghs - reference_hash
        p10_delta = candidate.p10_hashrate_ghs - reference_p10
        diagnostics = {
            "kind": kind,
            "reference_hashrate_ghs": reference_hash,
            "reference_p10_ghs": reference_p10,
            "candidate_hashrate_ghs": candidate.median_hashrate_ghs,
            "candidate_p10_ghs": candidate.p10_hashrate_ghs,
            "delta_ghs": delta,
            "p10_delta_ghs": p10_delta,
            "noise_requirement_ghs": noise,
        }

        def result(outcome: str, detail: str, **extra) -> Tuple[str, str]:
            self.last_comparison = {
                **diagnostics,
                **extra,
                "outcome": outcome,
                "detail": detail,
            }
            return outcome, detail

        safe, unsafe_reason = self._eligible(candidate, for_voltage="voltage" in kind)
        diagnostics["preflight"] = self.last_preflight
        self.last_rejection_unsafe = not safe
        if not safe:
            return result("reject", f"challenger rejected: {unsafe_reason}")
        if any(o.rejected_delta for o in (before, candidate, after)):
            return result("reject", "comparison included rejected work", failed_metric="rejected_work")

        actual_changed = True
        if "frequency" in kind:
            reference_actual = statistics.median(
                [before.actual_frequency_mhz, after.actual_frequency_mhz]
            )
            direction = 1 if candidate.point.frequency_mhz > before.point.frequency_mhz else -1
            actual_changed = (candidate.actual_frequency_mhz - reference_actual) * direction >= 0.5
        elif "voltage" in kind:
            reference_actual = statistics.median(
                [before.actual_voltage_mv, after.actual_voltage_mv]
            )
            direction = 1 if candidate.point.voltage_mv > before.point.voltage_mv else -1
            actual_changed = (candidate.actual_voltage_mv - reference_actual) * direction >= 1.0
        if not actual_changed:
            return result(
                "reject",
                "challenger rejected: requested step did not change the actual operating point",
                actual_point_changed=False,
            )

        if self.phase == TunePhase.MAXIMIZE or kind == "headroom_frequency":
            if kind == "headroom_frequency" and (
                not self.maximum_champion or not all(self._stable_for_fine_probe(o) for o in (before, candidate, after))
                or candidate.median_hashrate_ghs <= self._profile(self.maximum_champion).robust_hashrate_ghs
                or candidate.p10_hashrate_ghs < self._profile(self.maximum_champion).p10_hashrate_ghs
            ):
                return result("reject", "fixed-voltage probe did not improve the previous qualified maximum")
            mean_gain = candidate.mean_hashrate_ghs - (before.mean_hashrate_ghs + after.mean_hashrate_ghs) / 2
            if (delta > noise and p10_delta >= -noise and not self.paired_deltas
                    and (not self.gamma602_search or kind != "max_frequency" or mean_gain > 0)):
                return result(
                    "win",
                    f"challenger improved robust hashrate by {delta:.1f} GH/s "
                    f"(required > {noise:.1f} GH/s)",
                )
            # A 5 MHz step above 1 GHz can be smaller than the fixed 0.5%
            # floor even with perfect scaling. Only that floor may be pooled.
            # Never discount observed scatter, drift, or an impaired lower tail.
            step = candidate.point.frequency_mhz - before.point.frequency_mhz
            floor = reference_hash * self.policy.noise_floor_pct / 100
            if (kind in {"max_frequency", "headroom_frequency"} and not self.sustained_search and not self.gamma602_search
                    and before.point == after.point and 0 < step <= self.policy.min_frequency_step_mhz
                    and candidate.point.voltage_mv == before.point.voltage_mv
                    and delta > 0 and p10_delta >= 0 and noise <= floor
                    and all(self._stable_for_fine_probe(o) for o in (before, candidate, after))):
                observed = self._comparison_noise_ghs(before, candidate, after, champion_stats,
                                                      include_floor=False)
                threshold = max(observed, floor / math.sqrt(3),
                                0.5 * reference_hash * step / before.point.frequency_mhz)
                if delta > threshold:
                    self.paired_deltas.append(delta)
                    n = len(self.paired_deltas)
                    # Adjacent A-B-A trials share their bracketing window.
                    # This is a consistency requirement, not a significance test.
                    spread = statistics.stdev(self.paired_deltas) if n > 1 else 0
                    lower = statistics.mean(self.paired_deltas) - 3 * spread / math.sqrt(n)
                    diagnostics.update(paired_deltas_ghs=list(self.paired_deltas),
                                       paired_lower_ghs=lower, paired_threshold_ghs=threshold)
                    if n < 3 or lower > threshold:
                        return result("win", f"fine probe gained {delta:.1f} GH/s, paired pass {n} of at least 3")
                    return result("reject", "fine steps lacked consistent paired gains")
            if (
                kind == "max_voltage"
                and abs(delta) <= noise
                and p10_delta >= -noise
            ):
                ref_error = _optional_median([before.error_pct, after.error_pct])
                cand_error = candidate.error_pct
                if (
                    ref_error is not None
                    and cand_error is not None
                    and ref_error >= self.policy.error_warning_pct
                    and cand_error <= ref_error * 0.75
                ):
                    return result(
                        "bridge",
                        f"voltage probe was hash-equivalent and reduced error from "
                        f"{ref_error:.3f}% to {cand_error:.3f}%",
                    )
                # Extra voltage rarely pays off at the same frequency; it pays
                # off by unlocking the next frequency step.  Keep the safe,
                # hash-equivalent step as a bridge and go look for that gain.
                return result(
                    "bridge",
                    f"voltage step was hash-equivalent ({delta:+.1f} GH/s within "
                    f"the {noise:.1f} GH/s noise requirement); bridging to "
                    f"{candidate.point.voltage_mv}mV to search for frequency headroom",
                )
            # Extra voltage at the same clock cannot be expected to lower the
            # tail while errors hold steady. Repeat such a dip once, as for the median.
            reference_errors = [o.error_pct for o in (before, after) if o.error_pct is not None]
            tail_dip = (kind == "max_voltage" and self.sustained_search
                        and -3 * noise <= p10_delta < -noise and delta >= -2 * noise
                        and reference_errors and candidate.error_pct is not None
                        and candidate.error_pct <= max(reference_errors))
            return result(
                "reject",
                f"challenger produced {delta:+.1f} GH/s with a {noise:.1f} GH/s "
                "noise requirement; " + (f"lower tail fell {abs(p10_delta):.1f} GH/s"
                                        if p10_delta < -noise else "marginal gain was not reproducible"),
                failed_metric="lower_tail" if p10_delta < -noise else "median_gain",
                inconclusive=bool(tail_dip or p10_delta >= -noise and (
                    (self.gamma602_search and kind == "max_frequency" and delta >= -noise and mean_gain >= -noise)
                    or (self.sustained_search and (
                        (self._staged_trial(kind, candidate.point) and 0 < delta <= noise)
                        or (kind == "max_voltage" and -2 * noise <= delta < -noise))))),
            )

        maximum_stats = (
            self._profile(self.maximum_champion)
            if self.maximum_champion is not None
            else champion_stats
        )
        floor = self.hashrate_floor_ghs or (
            maximum_stats.robust_hashrate_ghs
            - maximum_stats.noise_abs_ghs(self.policy)
        )
        lower_tail_floor = (
            maximum_stats.p10_hashrate_ghs
            - maximum_stats.noise_abs_ghs(self.policy)
        )
        hash_ok = candidate.median_hashrate_ghs >= floor
        tail_ok = candidate.p10_hashrate_ghs >= lower_tail_floor
        ref_power = _optional_median([before.power_w, after.power_w])
        ref_eff = _optional_median([before.joules_per_th, after.joules_per_th])
        power_better = (
            ref_power is not None
            and candidate.power_w is not None
            and candidate.power_w < ref_power - 0.05
        )
        efficiency_better = (
            ref_eff is not None
            and candidate.joules_per_th is not None
            and candidate.joules_per_th < ref_eff * 0.999
        )
        reference_error = _optional_median([before.error_pct, after.error_pct])
        error_ok = (
            candidate.error_pct is None
            or reference_error is None
            or candidate.error_pct
            <= min(
                self.max_error_pct,
                reference_error + self.policy.error_warning_pct,
            )
        )
        if hash_ok and tail_ok and error_ok and (power_better or efficiency_better):
            return result(
                "win",
                f"efficiency challenger preserved the {floor:.1f} GH/s floor and "
                "reduced power/J/TH",
            )
        reasons = []
        if not hash_ok:
            reasons.append(
                f"hash {candidate.median_hashrate_ghs:.1f} < floor {floor:.1f} GH/s"
            )
        if not tail_ok:
            reasons.append("lower-tail hashrate regressed")
        if not error_ok:
            reasons.append("error regressed")
        if not (power_better or efficiency_better):
            reasons.append("no reproducible power/efficiency gain")
        return result(
            "reject",
            f"efficiency challenger rejected: {', '.join(reasons)}",
            hashrate_floor_ghs=floor,
            lower_tail_floor_ghs=lower_tail_floor,
            hash_ok=hash_ok,
            tail_ok=tail_ok,
            error_ok=error_ok,
            power_better=power_better,
            efficiency_better=efficiency_better,
        )

    def _provisional_voltage(self, kind, *observations):
        """One clean comparison is enough for voltage that must still earn a clock gain.

        The bridge rolls back to its origin unless a faster clock wins its own
        repeated comparisons. Cooling pressure and chip caution keep the full count.
        """
        return (kind == "max_voltage" and self.sustained_search and not self.chip_caution
                and not any(self._cooling_pressure(o)["active"] for o in observations))

    def _comparison_noise_ghs(
        self,
        before: TuningObservation,
        candidate: TuningObservation,
        after: TuningObservation,
        champion_stats: "ProfileStats",
        *, include_floor=True,
    ) -> float:
        """Noise requirement for an A-B-A comparison of window medians.

        The raw samples inside a 3-minute window scatter several percent, but
        the *median* of a window wanders far less.  Using the raw within-window
        MAD as the requirement demanded gains that a 25 MHz step can never
        produce.  The requirement is therefore built from evidence about window
        medians: the between-window scatter of the champion profile, the
        disagreement between the two bracketing champion windows, and the
        within-window MAD scaled to the standard error of a median.
        """
        reference_hash = statistics.median(
            [before.median_hashrate_ghs, after.median_hashrate_ghs]
        )
        terms = [
            1.0,
            reference_hash * self.policy.noise_floor_pct / 100.0 if include_floor else 0,
            1.4826 * champion_stats.between_window_mad_ghs,
            abs(before.median_hashrate_ghs - after.median_hashrate_ghs),
        ]
        terms.extend(
            _window_median_noise_ghs(item) for item in (before, candidate, after)
        )
        return max(terms)

    def _after_promotion(
        self,
        previous: OperatingPoint,
        promoted: OperatingPoint,
        kind: str,
        outcome: str,
    ) -> None:
        if kind == "headroom_frequency":
            self.phase = TunePhase.MAXIMIZE if self.sustained_search else TunePhase.MAX_CONFIRM
            if self.sustained_search:
                self.recheck_misses = 0
                self.last_frequency_rejection = None
                self._reset_frequency_frontier()
            self.confirm_windows = 0
            self.confirmation_required_windows = self.policy.qualification_windows
            self.hold_temperatures = None
            self.cooler_windows = 0
        elif self.phase == TunePhase.MAXIMIZE:
            if kind == "max_frequency":
                self.recheck_misses = 0
                self.last_frequency_rejection = None
                self.last_frequency_rejection_unsafe = False
                direction = 1 if promoted.frequency_mhz > previous.frequency_mhz else -1
                self.search_direction = direction
                if self.voltage_bridge_origin:
                    self.frequency_gain_after_bridge = True
                    if self.staged_search:
                        self.voltage_bridge_origin = None
                self._reset_frequency_frontier(keep_step=not self.staged_search)
            elif kind == "max_voltage":
                if outcome == "bridge":
                    if not self._voltage_climb_active():
                        # First bridge of a new climb: remember where to roll
                        # back to.  Later bridges keep the original origin.
                        self.voltage_bridge_origin = previous
                    self.frequency_gain_after_bridge = False
                    # The bridge exists to unlock the coarse frequency step that
                    # failed at the lower voltage, so probe that step directly
                    # and skip the lower-frequency neighbour.
                    self.search_step_mhz = self._aligned_coarse_step()
                    self._reset_frequency_frontier(keep_step=True)
                    self.down_exhausted = True
                else:
                    self.voltage_bridge_origin = None
                    self.frequency_gain_after_bridge = True
                    self.search_step_mhz = self.policy.min_frequency_step_mhz
                    self._reset_frequency_frontier(keep_step=True)
        elif self.phase == TunePhase.EFFICIENCY:
            self.efficiency_champion = promoted
            if kind == "eff_voltage":
                self.efficiency_voltage_exhausted = False
                self.efficiency_frequency_exhausted = False
            elif kind == "eff_frequency":
                self.efficiency_voltage_exhausted = False
                self.efficiency_frequency_exhausted = False

    def _after_rejection(self, kind: str) -> None:
        if kind == "headroom_frequency" and self.sustained_search:
            self.recheck_misses += 1
            self.recheck_windows = 0
            return
        if self.phase == TunePhase.MAXIMIZE:
            if kind == "max_frequency":
                if self._voltage_climb_active():
                    # During a voltage climb the coarse step is the target.  A
                    # miss means the next voltage step (or the end of the
                    # climb), not a finer frequency step.
                    self.up_exhausted = True
                    self.down_exhausted = True
                    self.search_direction = -1
                    if self.last_rejection_unsafe:
                        # A thermal/electrical gate stopped the frequency step;
                        # more voltage only makes that worse.  End the climb.
                        self.voltage_probe_attempted = True
                elif self.search_direction > 0:
                    if self.search_step_mhz > self.policy.min_frequency_step_mhz:
                        self.search_step_mhz = (
                            self.search_step_mhz - 5 if self.sustained_search and self.search_step_mhz >= 20
                            else self._smaller_step(self.search_step_mhz)
                        )
                    else:
                        self.up_exhausted = True
                        self.search_direction = -1
                else:
                    self.down_exhausted = True
            elif kind == "max_voltage":
                self.voltage_probe_attempted = True
        elif self.phase == TunePhase.EFFICIENCY:
            if kind == "eff_voltage":
                self.efficiency_voltage_exhausted = True
            elif kind == "eff_frequency":
                self.efficiency_frequency_exhausted = True

    def _next_maximum_trial(
        self,
        reference: TuningObservation,
        runtime_max: int,
        target_hashrate_cap: Optional[float],
    ) -> TuneDecision:
        eligible, reason = self._eligible(reference)
        if not eligible:
            return self._hold(f"frontier search paused: {reason}")
        if self._soak_recheck_pending:
            self._soak_recheck_pending = False
            if (reference.rejected_delta != 0 or (reference.accepted_delta or 0) <= 0
                    or reference.error_pct is None or not 0 <= reference.error_pct <= self.max_error_pct / 2):
                self.last_rejection_unsafe = True
                self._after_rejection("max_frequency")
                return self._hold("Independent baseline was unhealthy. Cancelling the soak recheck.")
        if self.interrupted_target:
            anchor, point, expires = self.interrupted_target
            self.interrupted_target = None
            span = point.frequency_mhz - anchor.frequency_mhz
            if (time.monotonic() < expires and anchor == reference.point == self.champion
                    and not self.chip_caution and self._sweep_ready(reference)
                    and self._sweep_span(reference, span, runtime_max, target_hashrate_cap) == span):
                self.shorter_target = point
                self.audit.append(("retest_restarted", point, {}))
                return self._start_trial(point, "max_frequency", reference,
                                         "Restarting interrupted comparison with fresh evidence")
        cooling_pressure = self._cooling_pressure(reference)
        self.last_cooling_pressure = cooling_pressure

        champion_stats = self._profile(self.champion)
        cap_margin = 0.0 if self.staged_search else champion_stats.noise_abs_ghs(self.policy)
        if (
            target_hashrate_cap is not None
            and target_hashrate_cap > 0
            and champion_stats.robust_hashrate_ghs >= target_hashrate_cap - cap_margin
        ):
            return self._enter_max_confirmation(
                "optional operator hashrate cap reached"
            )

        required_floor = wider = None
        if self.gamma602_search and not self.up_exhausted:
            if not self._sweep_ready(reference, timing=True):
                return self._hold("602 trial needs a complete, healthy window with accepted work")
            if self._voltage_climb_active() and reference.error_pct > self.max_error_pct * 0.5:
                return self._defer_602(reference, "602 timing warning returned after voltage preparation")
            if self.champion.frequency_mhz + 5 > runtime_max:
                if runtime_max < self.configured_max_frequency:
                    return self._defer_602(reference, "Temporary recovery ceiling reached")
                return self._enter_max_confirmation("configured clock ceiling reached")
        if self.staged_search and not self.up_exhausted and self._sweep_ready(reference, timing=True):
            required_floor = self._next_voltage_floor(reference, runtime_max, target_hashrate_cap)
            # After a plateau, avoid repeating a 5-10 MHz comparison that is
            # smaller than ordinary variation when a verified floor opens a
            # longer route. Never skip a voltage or clock qualification.
            if (not required_floor and not self.voltage_probe_attempted
                    and reference.error_pct <= self.max_error_pct * 0.5):
                plan = self._wider_comparison(reference, runtime_max, target_hashrate_cap)
                if (plan and (self.recheck_misses or (plan.frequency_mhz, plan.voltage_mv) in self.confirmed_points)
                        and self._voltage_step_safe(reference)[0]):
                    wider = plan
                    required_floor = plan.voltage_mv
            if required_floor or reference.error_pct > self._clock_error_limit:
                if not required_floor and not self._sweep_span(reference, 5, runtime_max, target_hashrate_cap):
                    if self.gamma602_search:
                        return self._defer_602(reference, "No headroom for a clock increase")
                    return self._enter_max_confirmation("no room for a clock increase after a voltage trial")
                self.up_exhausted = self.down_exhausted = True
        if not self.up_exhausted:
            self.search_direction = 1
            if self.staged_search:
                if not self._sweep_ready(reference):
                    return self._hold("Waiting for a complete, stable four-domain window with accepted shares")
                safe_step = self._sweep_span(
                    reference, self.search_step_mhz, runtime_max, target_hashrate_cap,
                )
                if not safe_step:
                    if self.gamma602_search:
                        return self._defer_602(reference, "No 5 MHz step fits the current limits")
                    return self._enter_max_confirmation(
                        "no further clock step fits the measured current, power, voltage and clock limits"
                    )
                safe_step = self._preferred_span(self.champion, safe_step)
                alternative = self._alternative_clock_trial(
                    reference, safe_step, runtime_max, target_hashrate_cap, "max_frequency",
                )
                if alternative:
                    return alternative
            else:
                safe_step = self.current_forecast.safe_step(
                    reference, int(cooling_pressure["frequency_step_mhz"]),
                    self.policy.min_frequency_step_mhz, self.output_current_policy,
                )
            candidate_frequency = min(
                runtime_max,
                self.champion.frequency_mhz + safe_step,
            )
            candidate = self._frequency_point(candidate_frequency)
            if candidate and self.output_current_policy:
                predicted = self.current_forecast.for_window(reference, candidate_frequency, candidate.voltage_mv)
                if predicted is None or predicted >= self.output_current_policy.warning_a:
                    candidate = None
            if (
                candidate is not None
                and candidate.frequency_mhz > self.champion.frequency_mhz
            ):
                # A throttled fine step must count as a fine step on rejection.
                self.search_step_mhz = min(self.search_step_mhz, safe_step)
                return self._start_trial(
                    candidate,
                    "max_frequency",
                    reference,
                    f"probing +{candidate.frequency_mhz - self.champion.frequency_mhz} MHz "
                    "at fixed voltage"
                    + (
                        " under adaptive cooling-pressure step limits"
                        if cooling_pressure["active"]
                        else ""
                    ),
                )
            self.up_exhausted = True
            self.search_direction = -1

        if not self.down_exhausted and not self.staged_search:
            step = self.policy.min_frequency_step_mhz
            candidate = OperatingPoint(
                max(self.min_frequency, self.champion.frequency_mhz - step),
                self.champion.voltage_mv,
            )
            if candidate.frequency_mhz < self.champion.frequency_mhz:
                return self._start_trial(
                    candidate,
                    "max_frequency",
                    reference,
                    "probing the lower-frequency neighbor because the upward "
                    "marginal response was exhausted",
                )
            self.down_exhausted = True

        skipped_probe_reason = None
        if not self.voltage_probe_attempted:
            climbing = self._voltage_climb_active()
            if required_floor:
                allowed, voltage_reason = self._voltage_step_safe(reference)
                if allowed:
                    voltage_reason = f"preparing the {required_floor} mV timing floor for the next clock step"
            elif climbing:
                # The bridge already established timing-margin justification;
                # each further step only has to stay electrically safe.
                allowed, voltage_reason = self._voltage_step_safe(reference)
            else:
                allowed, voltage_reason = self._voltage_probe_allowed(reference)
            ceiling = required_floor or self._voltage_climb_ceiling()
            candidate_voltage = min(
                ceiling,
                self.champion.voltage_mv
                + int(cooling_pressure["voltage_step_mv"]),
            )
            if allowed and candidate_voltage > self.champion.voltage_mv:
                if climbing:
                    origin = self.voltage_bridge_origin
                    climbed = candidate_voltage - origin.voltage_mv
                    budget = int(self.policy.max_voltage_climb_mv or 0)
                    text = (
                        f"voltage climb: {self.champion.voltage_mv}mV has not "
                        f"unlocked a frequency gain; probing {candidate_voltage}mV "
                        f"(+{climbed} mV above the {origin.voltage_mv}mV origin"
                        + (f", budget {budget} mV" if budget else "")
                        + f", ceiling {ceiling}mV)"
                    )
                else:
                    text = f"frequency frontier bracketed; {voltage_reason}"
                if not required_floor:
                    wider = self._wider_comparison(reference, runtime_max, target_hashrate_cap)
                if wider and wider.voltage_mv == candidate_voltage:
                    self.voltage_target_mhz = wider.frequency_mhz
                    text = (f"qualifying the learned {candidate_voltage} mV floor at "
                            f"{self.champion.frequency_mhz} MHz before comparing up to "
                            f"{wider.frequency_mhz} MHz in 5 MHz steps")
                return self._start_trial(
                    OperatingPoint(self.champion.frequency_mhz, candidate_voltage),
                    "max_voltage",
                    reference,
                    text
                    + (
                        " under adaptive cooling-pressure limits"
                        if cooling_pressure["active"]
                        else ""
                    ),
                )
            self.voltage_probe_attempted = True
            if climbing:
                voltage_reason = (
                    f"voltage climb stopped: {voltage_reason}"
                    if not allowed
                    else f"voltage climb stopped: {ceiling}mV ceiling reached"
                )
            self.last_reason = voltage_reason
            skipped_probe_reason = voltage_reason

        if self.gamma602_search and not self.last_frequency_rejection:
            return self._defer_602(reference, "No measured clock loss to qualify a maximum")
        if self._voltage_climb_active():
            return self._enter_max_confirmation(
                f"{self.last_reason}; the voltage climb produced no reproducible "
                "frequency gain"
            )
        if skipped_probe_reason:
            return self._enter_max_confirmation(
                "adjacent frequency points produced no reproducible hashrate gain; "
                f"{skipped_probe_reason}"
            )
        return self._enter_max_confirmation(
            "adjacent frequency points and the permitted voltage probe produced no "
            "reproducible hashrate gain"
        )

    def _voltage_climb_active(self) -> bool:
        return (
            self.voltage_bridge_origin is not None
            and not self.frequency_gain_after_bridge
        )

    def _voltage_climb_ceiling(self) -> int:
        ceiling = self.max_voltage
        budget = int(self.policy.max_voltage_climb_mv or 0)
        if budget > 0 and (self._voltage_climb_active() or self.staged_search):
            origin = self.voltage_bridge_origin if self._voltage_climb_active() else self.champion
            ceiling = min(ceiling, origin.voltage_mv + budget)
        return ceiling

    def _voltage_climb_status(self) -> dict:
        active = self._voltage_climb_active()
        origin = self.voltage_bridge_origin if active else None
        return {
            "active": active,
            "origin": origin.as_dict() if origin else None,
            "climbed_mv": (
                self.champion.voltage_mv - origin.voltage_mv if origin else 0
            ),
            "budget_mv": int(self.policy.max_voltage_climb_mv or 0),
            "ceiling_mv": self._voltage_climb_ceiling(),
        }

    def _voltage_step_safe(
        self, reference: TuningObservation
    ) -> Tuple[bool, str]:
        """Electrical/thermal gates that every upward voltage step must pass."""
        safe, reason = self._eligible(reference, for_voltage=True)
        if not safe:
            return False, f"voltage probe prohibited: {reason}"
        if self.policy.fan_telemetry_enabled and reference.fan_speed_pct is None:
            return False, "voltage probe prohibited without fan-reserve telemetry"
        if reference.asic_temp_slope_c_per_min is None:
            return False, "voltage probe prohibited without an ASIC temperature trend"
        if (
            self.max_vr_temperature is not None
            and reference.vr_temp_slope_c_per_min is None
        ):
            return False, "voltage probe prohibited without a VR temperature trend"
        pressure = self._cooling_pressure(reference)
        if self.staged_search:
            if not self._sweep_ready(reference, timing=True):
                return False, "voltage probe needs a complete four-domain window with accepted shares"
            if not self._projected_headroom(reference, reference.point.frequency_mhz,
                                            reference.point.voltage_mv + pressure["voltage_step_mv"]):
                return False, "predicted current or power leaves insufficient room for a voltage step"
        if self.output_current_policy:
            projected = self.current_forecast.for_window(
                reference, reference.point.frequency_mhz, reference.point.voltage_mv + pressure["voltage_step_mv"])
            if projected is None or projected >= self.output_current_policy.warning_a:
                return False, "voltage probe prohibited by predicted regulator current"
        max_power_fraction = (
            self.policy.cooling_pressure_max_power_fraction
            if pressure["high_duty"]
            else self.policy.voltage_probe_max_power_fraction
        )
        if (
            reference.power_w is not None
            and reference.power_w >= self.max_power * max_power_fraction
        ):
            return (
                False,
                f"voltage probe prohibited at or above "
                f"{max_power_fraction * 100:g}% of the power budget "
                f"({self.max_power * max_power_fraction:g} W)",
            )
        return True, "electrical headroom supports a voltage step"

    def _voltage_probe_allowed(
        self, reference: TuningObservation, *, fresh_only=False
    ) -> Tuple[bool, str]:
        safe, reason = self._voltage_step_safe(reference)
        if not safe:
            return False, reason
        rejected = None if fresh_only else self.last_frequency_rejection
        error = max(
            reference.error_pct or 0.0,
            rejected.error_pct if rejected and rejected.error_pct is not None else 0.0,
        )
        domain_timing_evidence = any(
            observation is not None
            and (
                bool(observation.collapsed_domain_indexes)
                or (
                    observation.domain_min_max_ratio is not None
                    and observation.domain_min_max_ratio
                    < (1.0 - self.policy.max_domain_spread_ratio)
                )
                or (
                    observation.domain_spread_ratio is not None
                    and observation.domain_spread_ratio
                    > self.policy.max_domain_spread_ratio
                )
            )
            for observation in (reference, rejected)
        )
        yield_decline = False
        lower_points = [
            stats
            for point, stats in self.profiles.items()
            if point.voltage_mv == self.champion.voltage_mv
            and point.frequency_mhz < self.champion.frequency_mhz
            and stats.visits
        ]
        if lower_points and reference.hash_yield_per_mhz is not None:
            nearest = max(lower_points, key=lambda stats: stats.point.frequency_mhz)
            lower_yield = _optional_median(
                o.hash_yield_per_mhz for o in nearest.observations
            )
            if lower_yield is not None:
                yield_decline = reference.hash_yield_per_mhz < lower_yield * 0.995
        if rejected is not None:
            if (
                rejected.expected_yield_ratio is not None
                and reference.expected_yield_ratio is not None
                and rejected.expected_yield_ratio
                < reference.expected_yield_ratio * 0.995
            ):
                yield_decline = True
            elif (
                rejected.hash_yield_per_mhz is not None
                and reference.hash_yield_per_mhz is not None
                and rejected.hash_yield_per_mhz
                < reference.hash_yield_per_mhz * 0.995
            ):
                yield_decline = True
        if (
            error >= self.policy.error_warning_pct
            or yield_decline
            or domain_timing_evidence
        ):
            return (
                True,
                "timing-margin evidence (error, domain, or yield) and electrical "
                "headroom support a voltage probe",
            )
        if rejected is not None and not self.last_frequency_rejection_unsafe:
            # A higher clock that hashes no faster at this voltage is itself the
            # timing-margin evidence: the frontier is voltage-limited, not
            # frequency-limited.
            return (
                True,
                f"the upward frequency step to {rejected.point.frequency_mhz}MHz "
                f"produced no reproducible gain at {self.champion.voltage_mv}mV; "
                "probing voltage for frequency headroom",
            )
        return (
            False,
            "voltage probe not justified: no safe upward frequency step has "
            "been rejected and there is no elevated error, domain collapse, or "
            "hash-yield decline",
        )

    def _enter_max_confirmation(self, reason: str) -> TuneDecision:
        self.shorter_target = None
        if self.voltage_bridge_origin and not self.frequency_gain_after_bridge:
            previous = self.voltage_bridge_origin
            climbed = self.champion.voltage_mv - previous.voltage_mv
            self.champion = previous
            self.voltage_bridge_origin = None
            self.phase = TunePhase.MAX_CONFIRM
            self.confirm_windows = 0
            self.confirmation_required_windows = (
                self.policy.qualification_windows
            )
            return self._change(
                previous,
                f"{reason}; rolling back the +{climbed} mV voltage climb to "
                f"{self._point_text(previous)} because it did not unlock more hashrate",
            )
        if (self.performance_retry and self.performance_retry.anchor == self.champion
                and self.maximum_champion == self.champion and not self.policy.maximum_soak_enabled):
            # The final A window is fresh. No new point is being qualified or saved.
            self.phase = TunePhase.HOLD
            self.recheck_windows = 1
            return self._hold("Retaining the qualified baseline after a performance-only miss")
        self.phase = TunePhase.MAX_CONFIRM
        self.confirm_windows = 0
        self.confirmation_required_windows = self.policy.qualification_windows
        return self._hold(f"maximum frontier bracketed: {reason}")

    def _confirm_maximum(self, observation: TuningObservation) -> TuneDecision:
        eligible, reason = self._eligible(observation)
        self.confirmation_required_windows = max(
            self.confirmation_required_windows,
            self._cooling_pressure(observation)["qualification_windows"],
        )
        profile = self._profile(self.champion)
        floor = profile.robust_hashrate_ghs - profile.noise_abs_ghs(self.policy)
        if self.gamma602_search and not self.frontier_adoption and not self._sweep_ready(observation):
            return self._defer_602(observation, "Maximum confirmation needs a clean 602 baseline")
        if not eligible or observation.median_hashrate_ghs < floor:
            self.performance_retry = None
            self.confirm_windows = 0
            self.phase = TunePhase.MAXIMIZE
            self.search_step_mhz = self.policy.min_frequency_step_mhz
            self._reset_frequency_frontier(keep_step=True)
            return self._hold(
                f"maximum confirmation failed ({reason if not eligible else 'hashrate regression'}); "
                "reopening fine search"
            )
        self.confirm_windows += 1
        if self.confirm_windows < self.confirmation_required_windows:
            return self._hold(
                f"qualifying maximum frontier window {self.confirm_windows}/"
                f"{self.confirmation_required_windows}"
            )

        self.maximum_champion = self.champion
        maximum = self._profile(self.maximum_champion)
        tolerance = (
            maximum.robust_hashrate_ghs
            * max(
                self.policy.efficiency_hashrate_tolerance_pct,
                self.policy.efficiency_noninferiority_margin_pct,
            )
            / 100.0
        )
        self.hashrate_floor_ghs = maximum.robust_hashrate_ghs - max(
            maximum.noise_abs_ghs(self.policy), tolerance
        )
        if self.staged_search:
            # Noise must not turn into permission to trade away sustained work.
            self.hashrate_floor_ghs = max(self.hashrate_floor_ghs, maximum.robust_hashrate_ghs * 0.995)
        self.store.promote(
            self.environment_bucket,
            "maximum",
            {
                **maximum.summary(self.policy),
                "qualified_at": datetime.now(timezone.utc).isoformat(),
                "context": dict(self.context),
            },
            self.environment_baseline,
        )
        if self.policy.maximum_soak_enabled:
            self.phase = TunePhase.MAXIMUM_SOAK
            self.maximum_soak_reason = (
                f"maximum frontier qualified at "
                f"{maximum.robust_hashrate_ghs:.1f} GH/s; parking the exact "
                f"{self.champion.frequency_mhz}MHz/{self.champion.voltage_mv}mV "
                "profile until hardened soak"
                + (
                    " and restart qualification complete"
                    if self.policy.maximum_soak_require_restart_qualification
                    else " qualification completes"
                )
            )
            return self._hold(self.maximum_soak_reason)
        if (self.performance_retry and self.sustained_search
                and self.champion.voltage_mv <= self._efficiency_floor(self.champion.frequency_mhz)):
            # No lower-voltage neighbor exists. These clean confirmations are
            # already at the exact point we would otherwise confirm a second time.
            self.phase = TunePhase.HOLD
            self.recheck_windows = min(self.confirm_windows, self.recheck_required - 1)
            return self._hold("Maximum confirmed at the voltage floor. Reusing clean baseline windows for recheck")
        if self.policy.efficiency_enabled:
            self.phase = TunePhase.EFFICIENCY
            self.efficiency_champion = self.champion
            self.efficiency_voltage_exhausted = False
            self.efficiency_frequency_exhausted = False
            return self._hold(
                f"maximum frontier qualified at {maximum.robust_hashrate_ghs:.1f} GH/s; "
                f"beginning efficiency descent with floor {self.hashrate_floor_ghs:.1f} GH/s"
            )
        self.phase = TunePhase.HOLD
        return self._hold("maximum frontier qualified; efficiency descent is disabled")

    def adopt_reachable_frontier(
        self,
        observation: TuningObservation,
        *,
        blocked_candidate: OperatingPoint,
        reason: str,
        failure_count: int,
    ) -> TuneDecision:
        """Hand a bridge-discovered local frontier to maximum confirmation.

        The desired search minimum is an exploration goal, not a prerequisite
        for the optimizer.  Repeated bounded failures immediately above a
        healthy bridge point are useful frontier evidence and must not reset the
        optimizer to ``baseline`` forever.
        """
        if (
            observation.window_kind != "qualification"
            or not self._current_headroom_available(observation)
        ):
            return self._hold("reachable frontier requires qualified current evidence")
        if observation.valid and observation.median_hashrate_ghs > 0:
            self._profile(observation.point).add(
                observation, self.policy.max_profile_observations
            )
        self.champion = observation.point
        self.maximum_champion = None
        self.efficiency_champion = None
        self.hashrate_floor_ghs = None
        self.phase = TunePhase.MAX_CONFIRM
        self.role = TrialRole.CHAMPION
        self.reference_before = None
        self.challenger = None
        self.challenger_kind = None
        self.challenger_observation = None
        self.pending_candidate = None
        self.pending_wins = 0
        self.sweep = self.pending_retest = None
        self.active_trial_id = None
        self.confirm_windows = 0
        self.confirmation_required_windows = self.policy.qualification_windows
        self.up_exhausted = True
        self.down_exhausted = True
        self.voltage_probe_attempted = True
        self.frontier_adoption = {
            "champion": observation.point.as_dict(),
            "blocked_candidate": blocked_candidate.as_dict(),
            "failure_count": max(1, int(failure_count)),
            "reason": str(reason),
            "adopted_at_epoch": time.time(),
        }
        return self._hold(
            f"reachable frontier adopted below the desired search range at "
            f"{observation.point.frequency_mhz}MHz/"
            f"{observation.point.voltage_mv}mV after "
            f"{max(1, int(failure_count))} bounded failures at "
            f"{blocked_candidate.frequency_mhz}MHz/"
            f"{blocked_candidate.voltage_mv}mV; beginning maximum confirmation"
        )

    def release_maximum_soak(self, reason: str) -> TuneDecision:
        """Release a parked maximum after external hardening accreditation."""
        if self.phase != TunePhase.MAXIMUM_SOAK:
            return self._hold("maximum soak is not active")
        self.maximum_soak_reason = str(reason)
        if self.policy.efficiency_enabled:
            self.phase = TunePhase.EFFICIENCY
            self.efficiency_champion = self.champion
            self.efficiency_voltage_exhausted = False
            self.efficiency_frequency_exhausted = False
            return self._hold(
                f"{reason}; beginning efficiency descent with non-inferiority "
                f"floor {self.hashrate_floor_ghs or 0.0:.1f} GH/s"
            )
        self.phase = TunePhase.HOLD
        return self._hold(
            f"{reason}; maximum profile remains in qualified hold because "
            "efficiency descent is disabled"
        )

    def resume_hardened_maximum(
        self,
        observation: TuningObservation,
        *,
        reason: str,
    ) -> TuneDecision:
        """Resume an exact, durable maximum qualification after process restart."""
        if (
            observation.window_kind != "qualification"
            or not self._current_headroom_available(observation)
        ):
            return self._hold("persisted maximum requires qualified current evidence")
        if not observation.valid or observation.median_hashrate_ghs <= 0:
            return self._hold(
                "persisted maximum cannot be resumed from an invalid observation"
            )
        if not self.preflight(observation)["eligible"]:
            return self._hold("persisted maximum does not meet the current exploration limits")
        self.reset(
            observation.point,
            f"resuming persisted maximum qualification: {reason}",
            preserve_profiles=True,
        )
        profile = self._profile(observation.point)
        profile.add(observation, self.policy.max_profile_observations)
        self.note_environment_baseline(observation)
        self.maximum_champion = observation.point
        tolerance = (
            profile.robust_hashrate_ghs
            * max(
                self.policy.efficiency_hashrate_tolerance_pct,
                self.policy.efficiency_noninferiority_margin_pct,
            )
            / 100.0
        )
        self.hashrate_floor_ghs = profile.robust_hashrate_ghs - max(
            profile.noise_abs_ghs(self.policy), tolerance
        )
        self.phase = TunePhase.MAXIMUM_SOAK
        self.maximum_soak_reason = (
            f"resumed hardened maximum at "
            f"{observation.point.frequency_mhz}MHz/"
            f"{observation.point.voltage_mv}mV after controller restart: "
            f"{reason}"
        )
        return self._hold(self.maximum_soak_reason)

    def _next_efficiency_trial(
        self, reference: TuningObservation
    ) -> TuneDecision:
        eligible, reason = self._eligible(reference)
        if not eligible:
            return self._hold(f"efficiency search paused: {reason}")
        skipped = None
        no_headroom = False
        if not self.efficiency_voltage_exhausted:
            lower_voltage = max(
                self.min_voltage,
                self._efficiency_floor(self.champion.frequency_mhz),
                self.champion.voltage_mv - self.policy.voltage_step_mv,
            )
            if (lower_voltage < self.champion.voltage_mv
                    and (not self.sustained_search
                         or self._return_fits(reference) and self._undervolt_can_pass(reference))):
                point = OperatingPoint(self.champion.frequency_mhz, lower_voltage)
                skipped = self._repeated_miss(reference, (point,))
                if skipped:
                    self._undervolt_miss = None
                elif self.sustained_search and self._defer_undervolt(reference, point):
                    no_headroom = True
                else:
                    return self._start_trial(
                        point, "eff_voltage", reference,
                        "testing lower voltage under the qualified hashrate floor",
                    )
            self.efficiency_voltage_exhausted = True
        if not self.efficiency_frequency_exhausted and not self.staged_search:
            lower_frequency = max(
                self.min_frequency,
                self.champion.frequency_mhz
                - self.policy.min_frequency_step_mhz,
            )
            if lower_frequency < self.champion.frequency_mhz:
                return self._start_trial(
                    OperatingPoint(lower_frequency, self.champion.voltage_mv),
                    "eff_frequency",
                    reference,
                    "testing whether a lower frequency preserves or improves actual TH/s",
                )
            self.efficiency_frequency_exhausted = True
        self.phase = TunePhase.EFFICIENCY_CONFIRM
        self.confirm_windows = 0
        self.confirmation_required_windows = self.policy.qualification_windows
        if no_headroom:
            return self._hold("Previous undervolt lost work or raised errors without room for a higher "
                              "clock. Skipping one repeat and confirming the unchanged profile")
        if skipped:
            return self._hold(f"Skipping one {skipped.voltage_mv} mV test after two error regressions. "
                              "Confirming the unchanged profile")
        return self._hold("local efficiency neighbors exhausted; confirming final profile")

    def _confirm_efficiency(self, observation: TuningObservation) -> TuneDecision:
        eligible, reason = self._eligible(observation)
        self.confirmation_required_windows = max(
            self.confirmation_required_windows,
            self._cooling_pressure(observation)["qualification_windows"],
        )
        floor = self.hashrate_floor_ghs or 0.0
        if not eligible or observation.median_hashrate_ghs < floor:
            if self.maximum_champion and self.champion != self.maximum_champion:
                self.champion = self.maximum_champion
                self.efficiency_champion = self.maximum_champion
                self.phase = TunePhase.HOLD
                return self._change(
                    self.maximum_champion,
                    "efficiency confirmation regressed; returning to maximum-TH champion",
                )
            self.phase = TunePhase.HOLD
            return self._hold(f"efficiency confirmation failed: {reason if not eligible else 'below the hashrate floor'}")
        self.confirm_windows += 1
        if self.confirm_windows < self.confirmation_required_windows:
            return self._hold(
                f"qualifying efficiency profile window {self.confirm_windows}/"
                f"{self.confirmation_required_windows}"
            )
        self.efficiency_champion = self.champion
        profile = self._profile(self.efficiency_champion)
        self.store.promote(
            self.environment_bucket,
            "efficient",
            {
                **profile.summary(self.policy),
                "qualified_at": datetime.now(timezone.utc).isoformat(),
                "context": dict(self.context),
            },
            self.environment_baseline,
        )
        self.phase = TunePhase.HOLD
        self.headroom_probe_pending = True
        return self._hold(
            f"efficiency profile qualified at {profile.robust_hashrate_ghs:.1f} GH/s "
            f"and {profile.median_joules_per_th or float('nan'):.2f} J/TH"
        )

    def _staged_trial(self, kind, point):
        return (self.staged_search and kind in {"max_frequency", "headroom_frequency"}
                and self.policy.min_frequency_step_mhz == 5
                and point.voltage_mv == self.champion.voltage_mv
                and point.frequency_mhz > self.champion.frequency_mhz)

    def _start_trial(
        self,
        point: OperatingPoint,
        kind: str,
        reference: TuningObservation,
        reason: str,
        *,
        promoting: bool = False,
    ) -> TuneDecision:
        cooling_pressure = self._cooling_pressure(reference)
        if self._staged_trial(kind, point):
            self.sweep = FrequencySweep(point, reference.actual_frequency_mhz, promoting)
            point = OperatingPoint(self.champion.frequency_mhz + 5, self.champion.voltage_mv)
            reason += f"; first step {point.frequency_mhz} MHz toward {self.sweep.target.frequency_mhz} MHz"
            cooling_pressure["frequency_step_mhz"] = 5
        self.last_cooling_pressure = cooling_pressure
        self.reference_before = reference
        self.challenger = point
        self.challenger_kind = kind
        self.challenger_observation = None
        self.role = TrialRole.CHALLENGER
        self.trial_sequence += 1
        self.active_trial_id = f"trial-{self.trial_sequence:06d}"
        decision = self._change(point, reason)
        decision.details = {
            "trial_id": self.active_trial_id,
            "kind": kind,
            "reference": reference.as_dict(),
            "cooling_pressure": cooling_pressure,
        }
        return decision

    def _eligible(
        self, observation: TuningObservation, for_voltage: bool = False
    ) -> Tuple[bool, str]:
        result = self.preflight(observation, for_voltage=for_voltage)
        if result["eligible"]:
            return True, "qualified"
        failed_details = [
            item["detail"] for item in result["gates"] if not item["passed"]
        ]
        return False, "; ".join(failed_details)

    def _reset_frequency_frontier(self, keep_step: bool = False) -> None:
        if not keep_step:
            self.search_step_mhz = self._aligned_coarse_step()
        self.up_exhausted = False
        self.down_exhausted = False
        self.voltage_probe_attempted = False

    def _resynchronize(self, point: OperatingPoint, reason: str) -> TuneDecision:
        self.reset(point, reason)
        return self._hold(reason)

    def _change(self, point: OperatingPoint, reason: str) -> TuneDecision:
        self.last_reason = reason
        return TuneDecision(point, reason, self.phase, self.role, changed=True)

    def _hold(self, reason: str) -> TuneDecision:
        self.last_reason = reason
        return TuneDecision(None, reason, self.phase, self.role, changed=False)

    def _smaller_step(self, current: int) -> int:
        minimum = self.policy.min_frequency_step_mhz
        if current <= minimum:
            return minimum
        half = current // 2
        aligned = (half // minimum) * minimum
        return max(minimum, aligned)

    def _aligned_coarse_step(self) -> int:
        return max(
            self.policy.min_frequency_step_mhz,
            self._align_step(self.policy.coarse_frequency_step_mhz),
        )

    def _align_step(self, step: int) -> int:
        minimum = max(1, self.policy.min_frequency_step_mhz)
        aligned = (max(minimum, int(step)) // minimum) * minimum
        return max(minimum, aligned)

    def _voltage_floor(self, frequency_mhz: int) -> int:
        floor = self.min_voltage
        for frequency, voltage in self.voltage_floor_by_frequency:
            if frequency_mhz >= frequency:
                floor = max(floor, voltage)
            else:
                break
        return floor

    def _efficiency_floor(self, frequency_mhz: int) -> int:
        # The worker prepares learned floors in single voltage steps. Keep
        # them out of _frequency_point, which constructs ordinary clock probes.
        floor = self._voltage_floor(frequency_mhz)
        return max([floor] + [v for f, v in self.learned_voltage_floors if f <= frequency_mhz])

    def _frequency_point(self, frequency_mhz: int) -> Optional[OperatingPoint]:
        voltage_mv = max(
            self.champion.voltage_mv,
            self._voltage_floor(frequency_mhz),
        )
        if voltage_mv > self.max_voltage:
            return None
        return OperatingPoint(int(frequency_mhz), voltage_mv)

    @staticmethod
    def _point_text(point: OperatingPoint) -> str:
        return f"{point.frequency_mhz}MHz/{point.voltage_mv}mV"


class CommissioningController:
    """Bounded reversible commissioning with an explicit at-floor path.

    The preferred probe remains one frequency step below the attached point.  If
    the miner is already at the firmware/recovery floor, commissioning performs
    the same A-B-A validation one step *above* the floor and, after the required
    confirmations, performs a final qualified B observation.  That A-B-A-B
    sequence establishes a live commissioned anchor above the floor without
    turning commissioning into an open-ended performance search.
    """

    TERMINAL_PHASES = {
        TunePhase.COMMISSION_COMPLETE,
        TunePhase.COMMISSION_INCONCLUSIVE,
        TunePhase.COMMISSION_FAILED,
    }

    def __init__(
        self,
        gate_controller: HypertuneController,
        original_point: OperatingPoint,
        *,
        minimum_frequency: int,
        maximum_frequency: Optional[int] = None,
        frequency_step_mhz: int = 5,
        baseline_windows: int = 2,
        confirmations: int = 2,
        max_duration_seconds: int = 7200,
        establish_upward_anchor: bool = True,
    ):
        self.gates = gate_controller
        self.attached_point = original_point
        self.original_point = original_point
        self.champion = original_point
        self.minimum_frequency = int(minimum_frequency)
        self.maximum_frequency = int(
            original_point.frequency_mhz
            if maximum_frequency is None
            else maximum_frequency
        )
        self.frequency_step_mhz = max(1, int(frequency_step_mhz))
        self.establish_upward_anchor = bool(establish_upward_anchor)

        lower_frequency = original_point.frequency_mhz - self.frequency_step_mhz
        upper_frequency = original_point.frequency_mhz + self.frequency_step_mhz
        if lower_frequency >= self.minimum_frequency:
            self.direction = "down"
            self.candidate: Optional[OperatingPoint] = OperatingPoint(
                lower_frequency, original_point.voltage_mv
            )
        elif upper_frequency <= self.maximum_frequency:
            self.direction = "up"
            self.candidate = OperatingPoint(
                upper_frequency, original_point.voltage_mv
            )
        else:
            self.direction = None
            self.candidate = None

        self.required_baseline_windows = max(1, int(baseline_windows))
        self.required_confirmations = max(1, int(confirmations))
        self.max_duration_seconds = max(60, int(max_duration_seconds))
        self.started_monotonic = time.monotonic()
        self._last_observe_monotonic = self.started_monotonic
        self._last_can_optimize: Optional[bool] = None
        self.active_elapsed_seconds = 0.0
        self.phase = TunePhase.COMMISSION_PREFLIGHT
        self.role = TrialRole.CHAMPION
        self.outcome = "pending"
        self.anchor_point: Optional[OperatingPoint] = None
        self.baseline_windows = 0
        self.completed_trials = 0
        self.successful_trials = 0
        self.trial_sequence = 0
        self.active_trial_id: Optional[str] = None
        self.reference_before: Optional[TuningObservation] = None
        self.challenger_observation: Optional[TuningObservation] = None
        self.last_preflight: Optional[dict] = None
        self.last_comparison: Optional[dict] = None
        self.last_reason = "waiting for commissioning preflight evidence"

    @property
    def trial_kind(self) -> Optional[str]:
        if self.direction == "down":
            return "commission_lower_frequency"
        if self.direction == "up":
            return "commission_upper_frequency_from_floor"
        return None

    def observe(self, observation: TuningObservation, *, can_optimize: bool) -> TuneDecision:
        self._account_active_time(can_optimize)
        self.last_preflight = self.gates.preflight(observation)
        if observation.window_kind != "qualification":
            return self._hold("diagnostic window cannot qualify commissioning evidence")
        if not self.gates._current_headroom_available(observation):
            self.baseline_windows = 0
            return self._hold("regulator current evidence is unsafe or inconclusive")
        if (
            self.active_elapsed_seconds >= self.max_duration_seconds
            and self.phase not in self.TERMINAL_PHASES
        ):
            self.phase = TunePhase.COMMISSION_FAILED
            self.role = TrialRole.CHAMPION
            self.outcome = "failed"
            return self._restore_or_hold(
                observation,
                "commissioning active duration expired; restoring the attached operating point",
            )

        if not can_optimize:
            self.baseline_windows = 0
            return self._restore_or_hold(
                observation,
                "recovery/startup governor is holding commissioning",
            )

        if self.phase in self.TERMINAL_PHASES:
            return self._restore_or_hold(observation, self.last_reason)

        if self.phase == TunePhase.COMMISSION_PREFLIGHT:
            if observation.point != self.original_point:
                return self._restore_or_hold(
                    observation,
                    "commissioning preflight requires the original attached point",
                )
            if not self.last_preflight["eligible"]:
                self.baseline_windows = 0
                return self._hold(
                    "commissioning preflight is not qualified: "
                    + "; ".join(self.last_preflight["failed_gates"])
                )
            self.baseline_windows += 1
            if self.baseline_windows < self.required_baseline_windows:
                return self._hold(
                    f"commissioning baseline {self.baseline_windows}/"
                    f"{self.required_baseline_windows} captured"
                )
            if self.candidate is None:
                self.phase = TunePhase.COMMISSION_INCONCLUSIVE
                self.outcome = "inconclusive"
                return self._hold(
                    "commissioning is inconclusive: no distinct bounded frequency "
                    "step exists between the recovery floor and runtime ceiling"
                )
            return self._start_trial(observation)

        if self.phase == TunePhase.COMMISSION_CHALLENGER:
            if observation.point != self.candidate:
                self.phase = TunePhase.COMMISSION_RETURN
                self.role = TrialRole.RETURN
                self.challenger_observation = None
                return self._change(
                    self.original_point,
                    "commissioning challenger settings were not observed; returning to origin",
                )
            self.challenger_observation = observation
            self.phase = TunePhase.COMMISSION_RETURN
            self.role = TrialRole.RETURN
            return self._change(
                self.original_point,
                f"{self.direction_text}-frequency commissioning evidence captured; "
                "returning to exact origin",
            )

        if self.phase == TunePhase.COMMISSION_RETURN:
            if observation.point != self.original_point:
                return self._change(
                    self.original_point,
                    "commissioning return has not reached the original point",
                )
            return self._finish_trial(observation)

        if self.phase == TunePhase.COMMISSION_ANCHOR:
            return self._qualify_anchor(observation)

        self.phase = TunePhase.COMMISSION_FAILED
        self.outcome = "failed"
        return self._restore_or_hold(observation, "invalid commissioning state; restored origin")

    @property
    def direction_text(self) -> str:
        return "lower" if self.direction == "down" else "higher"

    def pause_for_errors(self, observed, target):
        """An interrupted baseline is no longer consecutive evidence."""
        if self.phase in self.TERMINAL_PHASES:
            return
        self._account_active_time(False)
        self.baseline_windows = 0
        detail = f"Hardware errors must settle at or below {target:.3f}%"
        self.last_preflight = {
            "eligible": False, "failed_gates": ["error_recovery"],
            "gates": [{"name": "error_recovery", "passed": False, "detail": detail}],
            "observed_error_pct": observed, "target_error_pct": target,
        }
        self.last_reason = detail

    def note_external_action(
        self, reason: str, point: Optional[OperatingPoint] = None
    ) -> None:
        if point is not None:
            self.original_point = point
            self.champion = point
        self.phase = TunePhase.COMMISSION_FAILED
        self.role = TrialRole.CHAMPION
        self.outcome = "failed"
        self.anchor_point = None
        self.active_trial_id = None
        self.last_reason = reason

    def status(self) -> dict:
        return {
            "phase": self.phase.value,
            "role": self.role.value,
            "outcome": self.outcome,
            "attached_point": self.attached_point.as_dict(),
            "anchor_point": self.anchor_point.as_dict() if self.anchor_point else None,
            "trial_direction": self.direction,
            "champion": self.original_point.as_dict(),
            "maximum_champion": None,
            "efficiency_champion": None,
            "hashrate_floor_ghs": None,
            "environment_bucket": self.gates.environment_bucket,
            "search_step_mhz": self.frequency_step_mhz if self.candidate else 0,
            "pending_wins": 0,
            "challenger": (
                self.candidate.as_dict()
                if self.candidate is not None
                and self.phase in {
                    TunePhase.COMMISSION_CHALLENGER,
                    TunePhase.COMMISSION_RETURN,
                    TunePhase.COMMISSION_ANCHOR,
                }
                else None
            ),
            "challenger_kind": self.trial_kind,
            "last_reason": self.last_reason,
            "active_trial_id": self.active_trial_id,
            "last_preflight": self.last_preflight,
            "last_comparison": self.last_comparison,
            "baseline_windows": self.baseline_windows,
            "completed_trials": self.completed_trials,
            "successful_trials": self.successful_trials,
            "required_confirmations": self.required_confirmations,
            "elapsed_seconds": round(self.active_elapsed_seconds, 3),
            "persistence_warning": self.gates.store.last_error,
            "champion_stats": None,
        }

    def _start_trial(self, reference: TuningObservation) -> TuneDecision:
        if self.candidate is None:
            raise RuntimeError("commissioning trial requires a distinct candidate")
        self.trial_sequence += 1
        self.active_trial_id = f"commission-trial-{self.trial_sequence:06d}"
        self.reference_before = reference
        self.challenger_observation = None
        self.phase = TunePhase.COMMISSION_CHALLENGER
        self.role = TrialRole.CHALLENGER
        decision = self._change(
            self.candidate,
            f"commissioning trial {self.trial_sequence}: applying one bounded "
            f"{self.direction_text}-frequency step",
        )
        decision.details = {
            "trial_id": self.active_trial_id,
            "kind": self.trial_kind,
            "direction": self.direction,
            "reference": reference.as_dict(),
            "original_point": self.original_point.as_dict(),
            "candidate_point": self.candidate.as_dict(),
        }
        return decision

    def _finish_trial(self, after: TuningObservation) -> TuneDecision:
        before = self.reference_before
        candidate = self.challenger_observation
        trial_id = self.active_trial_id
        self.completed_trials += 1
        actual_lowered = bool(
            before
            and candidate
            and candidate.actual_frequency_mhz <= before.actual_frequency_mhz - 0.5
        )
        actual_raised = bool(
            before
            and candidate
            and candidate.actual_frequency_mhz >= before.actual_frequency_mhz + 0.5
        )
        actual_transitioned = actual_lowered if self.direction == "down" else actual_raised
        actual_restored = bool(
            before
            and abs(after.actual_frequency_mhz - before.actual_frequency_mhz) < 0.5
        )
        challenger_eligible = bool(candidate and self.gates.preflight(candidate)["eligible"])
        return_eligible = self.gates.preflight(after)["eligible"]
        passed = bool(
            before
            and candidate
            and actual_transitioned
            and actual_restored
            and challenger_eligible
            and return_eligible
        )
        self.last_comparison = {
            "trial_id": trial_id,
            "kind": self.trial_kind,
            "direction": self.direction,
            "passed": passed,
            "actual_transitioned": actual_transitioned,
            "actual_lowered": actual_lowered,
            "actual_raised": actual_raised,
            "actual_restored": actual_restored,
            "challenger_eligible": challenger_eligible,
            "return_eligible": return_eligible,
            "before": before.as_dict() if before else None,
            "candidate": candidate.as_dict() if candidate else None,
            "after": after.as_dict(),
        }
        self.active_trial_id = None
        self.reference_before = None
        self.challenger_observation = None
        self.role = TrialRole.CHAMPION
        if passed:
            self.successful_trials += 1
        if not passed:
            self.phase = TunePhase.COMMISSION_FAILED
            self.outcome = "failed"
            decision = self._hold(
                "commissioning trial failed its telemetry, actuation, or return checks; "
                "holding origin"
            )
        elif self.successful_trials >= self.required_confirmations:
            if self.direction == "up" and self.establish_upward_anchor:
                self.phase = TunePhase.COMMISSION_ANCHOR
                self.role = TrialRole.CHALLENGER
                decision = self._change(
                    self.candidate,
                    f"commissioning completed {self.successful_trials} reversible "
                    "at-floor trials; establishing the qualified point above the floor",
                )
            else:
                self.phase = TunePhase.COMMISSION_COMPLETE
                self.outcome = "passed"
                self.anchor_point = self.original_point
                decision = self._hold(
                    f"commissioning passed {self.successful_trials} reversible "
                    f"{self.direction_text}-frequency trials; holding origin"
                )
        else:
            decision = self._start_trial(after)
            decision.reason = (
                f"commissioning trial {self.completed_trials} passed; "
                f"starting confirmation {self.successful_trials + 1}/"
                f"{self.required_confirmations}"
            )
            self.last_reason = decision.reason
        decision.details.update(
            {"completed_trial_id": trial_id, "comparison": self.last_comparison}
        )
        return decision

    def _qualify_anchor(self, observation: TuningObservation) -> TuneDecision:
        if self.candidate is None:
            self.phase = TunePhase.COMMISSION_FAILED
            self.outcome = "failed"
            return self._restore_or_hold(
                observation, "commissioning anchor disappeared; restoring origin"
            )
        if observation.point != self.candidate:
            return self._change(
                self.candidate,
                "commissioning anchor has not reached the verified candidate point",
            )
        anchor_preflight = self.gates.preflight(observation)
        moved_up = (
            observation.actual_frequency_mhz
            >= float(self.attached_point.frequency_mhz) + 0.5
        )
        if not anchor_preflight["eligible"] or not moved_up:
            self.phase = TunePhase.COMMISSION_FAILED
            self.role = TrialRole.RETURN
            self.outcome = "failed"
            return self._change(
                self.attached_point,
                "final commissioning anchor failed qualification; restoring the "
                "attached floor point",
            )

        self.original_point = self.candidate
        self.champion = self.candidate
        self.anchor_point = self.candidate
        self.phase = TunePhase.COMMISSION_COMPLETE
        self.role = TrialRole.CHAMPION
        self.outcome = "passed"
        return self._hold(
            f"commissioning passed {self.successful_trials} reversible at-floor "
            f"trials and qualified anchor {self.candidate.frequency_mhz}MHz/"
            f"{self.candidate.voltage_mv}mV"
        )

    def _account_active_time(self, can_optimize: bool) -> None:
        now = time.monotonic()
        delta = max(0.0, now - self._last_observe_monotonic)
        if self._last_can_optimize:
            self.active_elapsed_seconds += delta
        self._last_observe_monotonic = now
        self._last_can_optimize = bool(can_optimize)

    def _restore_or_hold(self, observation: TuningObservation, reason: str) -> TuneDecision:
        if observation.point != self.original_point:
            return self._change(self.original_point, reason)
        return self._hold(reason)

    def _change(self, point: OperatingPoint, reason: str) -> TuneDecision:
        self.last_reason = reason
        return TuneDecision(point, reason, self.phase, self.role, changed=True)

    def _hold(self, reason: str) -> TuneDecision:
        self.last_reason = reason
        return TuneDecision(None, reason, self.phase, self.role, changed=False)


def _values(values: Iterable[Optional[float]]) -> List[float]:
    result = []
    for value in values:
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            result.append(number)
    return result


def _median(values: Iterable[Optional[float]]) -> float:
    usable = _values(values)
    return statistics.median(usable) if usable else 0.0


def _window_median_noise_ghs(observation: TuningObservation) -> float:
    """Standard-error style noise of one window's median hashrate.

    Returns 0 when the sample count is unknown; the between-window terms then
    carry the requirement on their own.
    """
    count = observation.sample_count
    if count is None or count <= 1:
        return 0.0
    mad = max(0.0, float(observation.hashrate_mad_ghs or 0.0))
    return 1.4826 * 1.2533 * mad / math.sqrt(count)


def _optional_median(values: Iterable[Optional[float]]) -> Optional[float]:
    usable = _values(values)
    return statistics.median(usable) if usable else None


def _mad(values: Iterable[Optional[float]]) -> float:
    usable = _values(values)
    if not usable:
        return 0.0
    center = statistics.median(usable)
    return statistics.median(abs(value - center) for value in usable)


def _rounded_or_none(value: Optional[float]) -> Optional[float]:
    if value is None or not math.isfinite(float(value)):
        return None
    return round(float(value), 6)
