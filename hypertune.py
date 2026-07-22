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
* Once maximum sustainable hashrate is qualified, voltage/power are minimized under
  a fixed, noise-aware hashrate floor.
"""

from __future__ import annotations

import json
import math
import os
import statistics
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Dict, Iterable, List, Optional, Tuple


class TunePhase(str, Enum):
    BASELINE = "baseline"
    MAXIMIZE = "maximize"
    MAX_CONFIRM = "max_confirm"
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
    accepted_delta: Optional[int] = None
    rejected_delta: Optional[int] = None
    valid: bool = True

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


@dataclass
class OptimizerPolicy:
    enabled: bool = True
    efficiency_enabled: bool = True
    min_frequency_step_mhz: int = 5
    coarse_frequency_step_mhz: int = 25
    voltage_step_mv: int = 5
    challenger_confirmations: int = 2
    qualification_windows: int = 3
    noise_floor_pct: float = 0.5
    efficiency_hashrate_tolerance_pct: float = 0.0
    error_warning_pct: float = 0.05
    temperature_guardband_c: float = 2.0
    vr_temperature_guardband_c: float = 2.0
    max_temperature_slope_c_per_min: float = 0.25
    max_vr_temperature_slope_c_per_min: float = 0.25
    min_input_voltage_mv: float = 4750.0
    max_domain_spread_ratio: float = 0.50
    max_profile_observations: int = 100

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
        return cls(
            enabled=bool(config.get("hypertune_enabled", True)),
            efficiency_enabled=bool(
                config.get("hypertune_efficiency_enabled", True)
            ),
            min_frequency_step_mhz=minimum_step,
            coarse_frequency_step_mhz=coarse_step,
            voltage_step_mv=integer(
                "hypertune_voltage_step_mv",
                integer("voltage_step", 5),
            ),
            challenger_confirmations=integer(
                "hypertune_challenger_confirmations", 2
            ),
            qualification_windows=integer("hypertune_qualification_windows", 3),
            noise_floor_pct=number("hypertune_noise_floor_pct", 0.5),
            efficiency_hashrate_tolerance_pct=number(
                "hypertune_efficiency_hashrate_tolerance_pct", 0.0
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
    ):
        self.policy = policy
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
        self.pending_wins = 0
        self.search_step_mhz = self._aligned_coarse_step()
        self.search_direction = 1
        self.up_exhausted = False
        self.down_exhausted = False
        self.voltage_probe_attempted = False
        self.voltage_bridge_origin: Optional[OperatingPoint] = None
        self.frequency_gain_after_bridge = False
        self.last_frequency_rejection: Optional[TuningObservation] = None
        self.confirm_windows = 0
        self.efficiency_voltage_exhausted = False
        self.efficiency_frequency_exhausted = False
        self.environment_bucket = "unclassified"
        self.environment_baseline: Optional[dict] = None
        self.last_reason = "waiting for the first qualified observation"
        self.store = QualifiedProfileStore(store_path)

    def update_policy(self, policy: OptimizerPolicy) -> None:
        self.policy = policy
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
        center = int(round(observation.asic_temp_c / width) * width)
        self.environment_bucket = f"baseline-{center:02d}C"
        self.environment_baseline = {
            "asic_temp_c": round(observation.asic_temp_c, 3),
            "vr_temp_c": _rounded_or_none(observation.vr_temp_c),
            "power_w": _rounded_or_none(observation.power_w),
            "fan_speed_pct": _rounded_or_none(observation.fan_speed_pct),
            "fan_rpm": _rounded_or_none(observation.fan_rpm),
        }

    def reset(
        self,
        point: OperatingPoint,
        reason: str,
        preserve_profiles: bool = True,
    ) -> None:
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
        self.pending_candidate = None
        self.pending_wins = 0
        self.search_step_mhz = self._aligned_coarse_step()
        self.search_direction = 1
        self.up_exhausted = False
        self.down_exhausted = False
        self.voltage_probe_attempted = False
        self.voltage_bridge_origin = None
        self.frequency_gain_after_bridge = False
        self.last_frequency_rejection = None
        self.confirm_windows = 0
        self.efficiency_voltage_exhausted = False
        self.efficiency_frequency_exhausted = False
        self.last_reason = reason
        if not preserve_profiles:
            self.profiles.clear()

    def observe(
        self,
        observation: TuningObservation,
        *,
        can_optimize: bool,
        runtime_max_frequency: Optional[int] = None,
        target_hashrate_cap: Optional[float] = None,
    ) -> TuneDecision:
        if observation.valid and observation.median_hashrate_ghs > 0:
            self._profile(observation.point).add(
                observation, self.policy.max_profile_observations
            )
        runtime_max = min(
            self.configured_max_frequency,
            int(runtime_max_frequency or self.configured_max_frequency),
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

        if self.role == TrialRole.CHALLENGER:
            if observation.point != self.challenger:
                return self._resynchronize(
                    observation.point,
                    "observed settings did not match the scheduled challenger",
                )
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
                return self._change(
                    self.champion,
                    "return-to-champion observation is not yet at the champion point",
                )
            return self._finish_trial(
                observation,
                runtime_max=runtime_max,
                target_hashrate_cap=target_hashrate_cap,
            )

        if observation.point != self.champion:
            return self._change(
                self.champion,
                "external setting change detected; restoring the optimizer champion",
            )

        if self.phase == TunePhase.MAXIMIZE:
            return self._next_maximum_trial(
                observation, runtime_max, target_hashrate_cap
            )
        if self.phase == TunePhase.MAX_CONFIRM:
            return self._confirm_maximum(observation)
        if self.phase == TunePhase.EFFICIENCY:
            return self._next_efficiency_trial(observation)
        if self.phase == TunePhase.EFFICIENCY_CONFIRM:
            return self._confirm_efficiency(observation)
        return self._hold("qualified profile hold")

    def status(self) -> dict:
        champion_stats = self.profiles.get(self.champion)
        return {
            "phase": self.phase.value,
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
            "pending_wins": self.pending_wins,
            "challenger": self.challenger.as_dict() if self.challenger else None,
            "challenger_kind": self.challenger_kind,
            "last_reason": self.last_reason,
            "persistence_warning": self.store.last_error,
            "champion_stats": (
                champion_stats.summary(self.policy) if champion_stats else None
            ),
        }

    def _profile(self, point: OperatingPoint) -> ProfileStats:
        if point not in self.profiles:
            self.profiles[point] = ProfileStats(point)
        return self.profiles[point]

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
        self.role = TrialRole.CHAMPION
        self.reference_before = None
        self.challenger_observation = None

        if not before or not candidate or not point or not kind:
            self.challenger = None
            self.challenger_kind = None
            return self._hold("incomplete trial evidence discarded")

        outcome, detail = self._compare(before, candidate, after, kind)
        key = (point, kind)
        if outcome in {"win", "bridge"}:
            if self.pending_candidate == key:
                self.pending_wins += 1
            else:
                self.pending_candidate = key
                self.pending_wins = 1

            if self.pending_wins < self.policy.challenger_confirmations:
                self.challenger = point
                self.challenger_kind = kind
                return self._start_trial(
                    point,
                    kind,
                    after,
                    f"{detail}; repeating challenger confirmation "
                    f"{self.pending_wins + 1}/{self.policy.challenger_confirmations}",
                )

            previous = self.champion
            self.champion = point
            self.pending_candidate = None
            self.pending_wins = 0
            self.challenger = None
            self.challenger_kind = None
            self._after_promotion(previous, point, kind, outcome)
            return self._change(
                point,
                f"{detail}; promoted after repeated A-B-A confirmation",
            )

        self.pending_candidate = None
        self.pending_wins = 0
        self.challenger = None
        self.challenger_kind = None
        if (
            kind == "max_frequency"
            and candidate.point.frequency_mhz > self.champion.frequency_mhz
        ):
            # Preserve the failed upward frontier as timing-margin evidence. The
            # deliberate lower-neighbor probe must not overwrite it before the
            # voltage diagnosis runs.
            self.last_frequency_rejection = candidate
        self._after_rejection(kind)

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
        return next_decision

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
        noise = max(
            champion_stats.noise_abs_ghs(self.policy),
            1.4826 * before.hashrate_mad_ghs,
            1.4826 * after.hashrate_mad_ghs,
            reference_hash * self.policy.noise_floor_pct / 100.0,
        )
        delta = candidate.median_hashrate_ghs - reference_hash
        p10_delta = candidate.p10_hashrate_ghs - reference_p10
        safe, unsafe_reason = self._eligible(candidate, for_voltage="voltage" in kind)
        if not safe:
            return "reject", f"challenger rejected: {unsafe_reason}"

        actual_changed = True
        if "frequency" in kind:
            reference_actual = statistics.median(
                [before.actual_frequency_mhz, after.actual_frequency_mhz]
            )
            actual_changed = abs(candidate.actual_frequency_mhz - reference_actual) >= 0.5
        elif "voltage" in kind:
            reference_actual = statistics.median(
                [before.actual_voltage_mv, after.actual_voltage_mv]
            )
            actual_changed = abs(candidate.actual_voltage_mv - reference_actual) >= 1.0
        if not actual_changed:
            return "reject", "challenger rejected: requested step did not change the actual operating point"

        if self.phase == TunePhase.MAXIMIZE:
            if delta > noise and p10_delta >= -noise:
                return (
                    "win",
                    f"challenger improved robust hashrate by {delta:.1f} GH/s "
                    f"(required > {noise:.1f} GH/s)",
                )
            if kind == "max_voltage" and abs(delta) <= noise:
                ref_error = _optional_median([before.error_pct, after.error_pct])
                cand_error = candidate.error_pct
                if (
                    ref_error is not None
                    and cand_error is not None
                    and ref_error >= self.policy.error_warning_pct
                    and cand_error <= ref_error * 0.75
                ):
                    return (
                        "bridge",
                        f"voltage probe was hash-equivalent and reduced error from "
                        f"{ref_error:.3f}% to {cand_error:.3f}%",
                    )
            return (
                "reject",
                f"challenger produced {delta:+.1f} GH/s with a {noise:.1f} GH/s "
                "noise requirement; marginal gain was not reproducible",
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
            return (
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
        return "reject", f"efficiency challenger rejected: {', '.join(reasons)}"

    def _after_promotion(
        self,
        previous: OperatingPoint,
        promoted: OperatingPoint,
        kind: str,
        outcome: str,
    ) -> None:
        if self.phase == TunePhase.MAXIMIZE:
            if kind == "max_frequency":
                self.last_frequency_rejection = None
                direction = 1 if promoted.frequency_mhz > previous.frequency_mhz else -1
                self.search_direction = direction
                if self.voltage_bridge_origin:
                    self.frequency_gain_after_bridge = True
                self._reset_frequency_frontier(keep_step=True)
            elif kind == "max_voltage":
                if outcome == "bridge":
                    self.voltage_bridge_origin = previous
                    self.frequency_gain_after_bridge = False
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
        if self.phase == TunePhase.MAXIMIZE:
            if kind == "max_frequency":
                if self.search_direction > 0:
                    if self.search_step_mhz > self.policy.min_frequency_step_mhz:
                        self.search_step_mhz = self._smaller_step(
                            self.search_step_mhz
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

        champion_stats = self._profile(self.champion)
        if (
            target_hashrate_cap is not None
            and target_hashrate_cap > 0
            and champion_stats.robust_hashrate_ghs
            >= target_hashrate_cap - champion_stats.noise_abs_ghs(self.policy)
        ):
            return self._enter_max_confirmation(
                "optional operator hashrate cap reached"
            )

        if not self.up_exhausted:
            self.search_direction = 1
            candidate_frequency = min(
                runtime_max, self.champion.frequency_mhz + self.search_step_mhz
            )
            candidate = self._frequency_point(candidate_frequency)
            if (
                candidate is not None
                and candidate.frequency_mhz > self.champion.frequency_mhz
            ):
                return self._start_trial(
                    candidate,
                    "max_frequency",
                    reference,
                    f"probing +{candidate.frequency_mhz - self.champion.frequency_mhz} MHz "
                    "at fixed voltage",
                )
            self.up_exhausted = True
            self.search_direction = -1

        if not self.down_exhausted:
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

        if not self.voltage_probe_attempted:
            allowed, voltage_reason = self._voltage_probe_allowed(reference)
            candidate_voltage = min(
                self.max_voltage,
                self.champion.voltage_mv + self.policy.voltage_step_mv,
            )
            if allowed and candidate_voltage > self.champion.voltage_mv:
                return self._start_trial(
                    OperatingPoint(self.champion.frequency_mhz, candidate_voltage),
                    "max_voltage",
                    reference,
                    "frequency frontier bracketed; performing one diagnosed voltage probe",
                )
            self.voltage_probe_attempted = True
            self.last_reason = voltage_reason

        return self._enter_max_confirmation(
            "adjacent frequency points and the permitted voltage probe produced no "
            "reproducible hashrate gain"
        )

    def _voltage_probe_allowed(
        self, reference: TuningObservation
    ) -> Tuple[bool, str]:
        safe, reason = self._eligible(reference, for_voltage=True)
        if not safe:
            return False, f"voltage probe prohibited: {reason}"
        if reference.fan_speed_pct is None:
            return False, "voltage probe prohibited without fan-reserve telemetry"
        if reference.asic_temp_slope_c_per_min is None:
            return False, "voltage probe prohibited without an ASIC temperature trend"
        if (
            self.max_vr_temperature is not None
            and reference.vr_temp_slope_c_per_min is None
        ):
            return False, "voltage probe prohibited without a VR temperature trend"
        if reference.fan_speed_pct is not None and reference.fan_speed_pct >= 99.5:
            return False, "voltage probe prohibited while cooling is saturated"
        if reference.power_w is not None and reference.power_w >= self.max_power * 0.90:
            return False, "voltage probe prohibited without at least 10% power headroom"
        rejected = self.last_frequency_rejection
        error = max(
            reference.error_pct or 0.0,
            rejected.error_pct if rejected and rejected.error_pct is not None else 0.0,
        )
        profile = self._profile(self.champion)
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
        if error < self.policy.error_warning_pct and not yield_decline:
            return (
                False,
                "voltage probe not justified: no elevated error or hash-yield decline",
            )
        return True, "timing-margin evidence and electrical headroom support a voltage probe"

    def _enter_max_confirmation(self, reason: str) -> TuneDecision:
        if self.voltage_bridge_origin and not self.frequency_gain_after_bridge:
            previous = self.voltage_bridge_origin
            self.champion = previous
            self.voltage_bridge_origin = None
            self.phase = TunePhase.MAX_CONFIRM
            self.confirm_windows = 0
            return self._change(
                previous,
                f"{reason}; rolling back a voltage bridge that did not unlock more hashrate",
            )
        self.phase = TunePhase.MAX_CONFIRM
        self.confirm_windows = 0
        return self._hold(f"maximum frontier bracketed: {reason}")

    def _confirm_maximum(self, observation: TuningObservation) -> TuneDecision:
        eligible, reason = self._eligible(observation)
        profile = self._profile(self.champion)
        floor = profile.robust_hashrate_ghs - profile.noise_abs_ghs(self.policy)
        if not eligible or observation.median_hashrate_ghs < floor:
            self.confirm_windows = 0
            self.phase = TunePhase.MAXIMIZE
            self.search_step_mhz = self.policy.min_frequency_step_mhz
            self._reset_frequency_frontier(keep_step=True)
            return self._hold(
                f"maximum confirmation failed ({reason if not eligible else 'hashrate regression'}); "
                "reopening fine search"
            )
        self.confirm_windows += 1
        if self.confirm_windows < self.policy.qualification_windows:
            return self._hold(
                f"qualifying maximum frontier window {self.confirm_windows}/"
                f"{self.policy.qualification_windows}"
            )

        self.maximum_champion = self.champion
        maximum = self._profile(self.maximum_champion)
        tolerance = (
            maximum.robust_hashrate_ghs
            * self.policy.efficiency_hashrate_tolerance_pct
            / 100.0
        )
        self.hashrate_floor_ghs = maximum.robust_hashrate_ghs - max(
            maximum.noise_abs_ghs(self.policy), tolerance
        )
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

    def _next_efficiency_trial(
        self, reference: TuningObservation
    ) -> TuneDecision:
        eligible, reason = self._eligible(reference)
        if not eligible:
            return self._hold(f"efficiency search paused: {reason}")
        if not self.efficiency_voltage_exhausted:
            lower_voltage = max(
                self.min_voltage,
                self._voltage_floor(self.champion.frequency_mhz),
                self.champion.voltage_mv - self.policy.voltage_step_mv,
            )
            if lower_voltage < self.champion.voltage_mv:
                return self._start_trial(
                    OperatingPoint(self.champion.frequency_mhz, lower_voltage),
                    "eff_voltage",
                    reference,
                    "testing lower voltage under the qualified hashrate floor",
                )
            self.efficiency_voltage_exhausted = True
        if not self.efficiency_frequency_exhausted:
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
        return self._hold("local efficiency neighbors exhausted; confirming final profile")

    def _confirm_efficiency(self, observation: TuningObservation) -> TuneDecision:
        eligible, reason = self._eligible(observation)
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
            return self._hold(f"efficiency confirmation failed: {reason}")
        self.confirm_windows += 1
        if self.confirm_windows < self.policy.qualification_windows:
            return self._hold(
                f"qualifying efficiency profile window {self.confirm_windows}/"
                f"{self.policy.qualification_windows}"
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
        return self._hold(
            f"efficiency profile qualified at {profile.robust_hashrate_ghs:.1f} GH/s "
            f"and {profile.median_joules_per_th or float('nan'):.2f} J/TH"
        )

    def _start_trial(
        self,
        point: OperatingPoint,
        kind: str,
        reference: TuningObservation,
        reason: str,
    ) -> TuneDecision:
        self.reference_before = reference
        self.challenger = point
        self.challenger_kind = kind
        self.challenger_observation = None
        self.role = TrialRole.CHALLENGER
        return self._change(point, reason)

    def _eligible(
        self, observation: TuningObservation, for_voltage: bool = False
    ) -> Tuple[bool, str]:
        if not observation.valid:
            return False, "observation telemetry is invalid"
        if observation.median_hashrate_ghs <= 0:
            return False, "hashrate is zero"
        if observation.asic_temp_c is None:
            return False, "ASIC temperature telemetry is unavailable"
        if observation.power_w is None:
            return False, "power telemetry is unavailable"
        if self.max_vr_temperature is not None and observation.vr_temp_c is None:
            return False, "VR temperature telemetry is unavailable"
        if observation.min_input_voltage_mv is None:
            return False, "input-voltage telemetry is unavailable"
        if observation.fan_speed_pct is None and observation.fan_rpm is None:
            return False, "fan telemetry is unavailable"
        if (
            observation.error_pct is not None
            and observation.error_pct > self.max_error_pct
        ):
            return False, f"error {observation.error_pct:.3f}% exceeds limit"
        if (
            observation.asic_temp_c is not None
            and observation.asic_temp_c
            >= self.max_temperature - self.policy.temperature_guardband_c
        ):
            return False, "ASIC temperature guardband is exhausted"
        if (
            self.max_vr_temperature is not None
            and observation.vr_temp_c is not None
            and observation.vr_temp_c
            >= self.max_vr_temperature
            - self.policy.vr_temperature_guardband_c
        ):
            return False, "VR temperature guardband is exhausted"
        if (
            observation.power_w is not None
            and observation.power_w >= self.max_power * 0.95
        ):
            return False, "power guardband is exhausted"
        if (
            observation.min_input_voltage_mv is not None
            and observation.min_input_voltage_mv < self.policy.min_input_voltage_mv
        ):
            return False, "input voltage is below the minimum"
        if (
            observation.asic_temp_slope_c_per_min is not None
            and observation.asic_temp_slope_c_per_min
            > self.policy.max_temperature_slope_c_per_min
        ):
            return False, "ASIC temperature is still rising"
        if (
            observation.vr_temp_slope_c_per_min is not None
            and observation.vr_temp_slope_c_per_min
            > self.policy.max_vr_temperature_slope_c_per_min
        ):
            return False, "VR temperature is still rising"
        if (
            observation.domain_spread_ratio is not None
            and observation.domain_spread_ratio
            > self.policy.max_domain_spread_ratio
        ):
            return False, "domain imbalance exceeds the exploration limit"
        if (
            observation.fan_speed_pct is not None
            and observation.fan_speed_pct >= 99.5
            and for_voltage
        ):
            return False, "cooling is saturated; voltage increases are prohibited"
        return True, "qualified"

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
