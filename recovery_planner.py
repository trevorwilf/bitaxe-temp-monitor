"""Compare previously measured Bitaxe recovery routes.

There is no device I/O or worker entry point here. A route is a forecast.
Only its first move is a candidate for fresh independent authorization.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from enum import Enum
from statistics import median
from typing import Callable, Iterable

from hardened_profiles import HardenedProfileRegistry
from hypertune import OperatingPoint
from recovery import RecoveryTracker
from safety_governor import projected_power_w


class Goal(Enum):
    RESTORE = "restore"
    RESUME_TUNING = "resume_tuning"


@dataclass(frozen=True)
class Context:
    device_id: str
    context_id: str  # Registry identity includes firmware, board and cooling.
    setup: str  # Supply, operating limits and policy revision.
    environment_band: str
    event: str  # planned_reboot, power_loss, unexpected_reset, crash or reconnect


@dataclass(frozen=True)
class Step:
    point: OperatingPoint
    seconds: float  # Write, readback, settling and successful observation.
    useful_gh: float  # Integrated work during this step, including any downtime.
    peak_w: float


@dataclass(frozen=True)
class Episode:
    context: Context
    boot_id: str
    ended_at: float
    start: OperatingPoint
    steps: tuple[Step, ...]
    verified: bool  # Every step verified, all counters and observations complete.


@dataclass(frozen=True)
class Replay:
    context: Context
    boot_id: str
    now: float
    outdoor_c: float | None
    previous_sustained_ghs: float
    visited: tuple[OperatingPoint, ...]  # Verified points on this boot, including start.
    max_voltage_mv: int
    step_mhz: int
    step_mv: int
    trial_limit_w: float
    peak_w: float
    power_slope_w_per_min: float
    ready: bool  # All normal startup, commissioning and live health checks passed.
    failed_point: OperatingPoint | None = None
    checkpoint_verified: bool = False


@dataclass(frozen=True)
class Plan:
    action: str
    reason: str
    route: tuple[OperatingPoint, ...] = ()
    floor_ghs: float | None = None
    ramp_seconds: float | None = None
    lost_gh: float | None = None
    soak_seconds: float | None = None
    boots: int = 0


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _positive_int(value):
    return type(value) is int and value > 0


def _point_ok(point):
    return (isinstance(point, OperatingPoint) and _positive_int(point.frequency_mhz)
            and _positive_int(point.voltage_mv))


def _route_samples(state, episodes, max_age):
    """Use whole measured prefixes. Discard evidence predating a failed attempt."""
    by_boot = {}
    cutoff = state.now - max_age
    for run in episodes:
        if run.context != state.context:
            continue
        if not _finite(run.ended_at) or run.ended_at > state.now:
            if run.verified is not True:
                return  # A failure with an ambiguous time cannot be cleared by this replay.
            continue
        if run.ended_at <= cutoff:
            continue
        if run.verified is not True:
            cutoff = run.ended_at
            continue
        if not run.boot_id or run.boot_id == state.boot_id or not _point_ok(run.start) or not run.steps:
            continue
        # Duplicated exports count once. Conflicting records for a boot count zero.
        if by_boot.setdefault(run.boot_id, run) != run:
            by_boot[run.boot_id] = None
    for run in by_boot.values():
        if run is None or run.ended_at <= cutoff:
            continue
        if any(not _point_ok(s.point) or not _finite(s.seconds) or s.seconds <= 0
               or not _finite(s.useful_gh) or s.useful_gh < 0
               or not _finite(s.peak_w) or not 0 < s.peak_w < state.trial_limit_w for s in run.steps):
            continue
        if run.ended_at - sum(s.seconds for s in run.steps) < cutoff:
            continue
        points = (run.start,) + tuple(s.point for s in run.steps)
        if points[:len(state.visited)] == state.visited:
            yield run.steps[len(state.visited) - 1:]


def plan_recovery(
    goal: Goal,
    state: Replay,
    episodes: Iterable[Episode],
    *,
    registry: HardenedProfileRegistry,
    tracker: RecoveryTracker,
    permits: Callable[[OperatingPoint, OperatingPoint], bool],
    resume_fraction: float = 0.95,
    continuing_target: OperatingPoint | None = None,
) -> Plan:
    """Rank observed routes after the normal recovery checks have released control.

    permits must screen *each* interval against the offline policy snapshot,
    including any intervening voltage floors and timing restrictions. The result
    never authorizes a write. Re-evaluate after each fresh observation.
    """
    if not isinstance(goal, Goal) or not _finite(resume_fraction) or not 0 < resume_fraction <= 1:
        raise ValueError("Choose a recovery goal and a fraction in (0, 1].")
    ctx = state.context
    if (not all((ctx.device_id, ctx.context_id, ctx.setup, ctx.environment_band, state.boot_id))
            or ctx.device_id != registry.device_id or ctx.context_id != registry.context_id
            or tracker.output_current_policy != registry.output_current_policy):
        return Plan("hold", "missing or mismatched device context")
    if (state.ready is not True or not state.visited or not all(map(_point_ok, state.visited))
            or not _finite(state.now) or state.now <= 0 or not tracker.policy.enabled
            or tracker.hold or not _finite(tracker.cooldown_until) or state.now < tracker.cooldown_until):
        return Plan("hold", "startup, recovery or health checks still pending")
    current_check = tracker.current_assessment
    if tracker.output_current_policy is not None and (
        current_check is None or not current_check.valid or current_check.pressure
        or current_check.hard_fault or not _finite(current_check.current_a)
        or not 0 < current_check.current_a < tracker.output_current_policy.warning_a
    ):
        return Plan("hold", "fresh regulator current headroom required")
    if ctx.event == "reconnect":
        if state.checkpoint_verified is True:
            return Plan("reattach", "same boot and checkpoint verified, no settings change")
        return Plan("ordinary_recovery", "no matching uninterrupted checkpoint")
    if ctx.event not in {"planned_reboot", "power_loss", "unexpected_reset", "crash"}:
        return Plan("ordinary_recovery", "unclassified interruption")
    if (not all(map(_finite, (state.trial_limit_w, state.peak_w, state.power_slope_w_per_min)))
            or not 0 < state.peak_w < state.trial_limit_w):
        return Plan("hold", "missing power data or insufficient headroom")
    if (not all(map(_positive_int, (state.step_mhz, state.step_mv, state.max_voltage_mv)))
            or not _finite(state.previous_sustained_ghs) or state.previous_sustained_ghs <= 0):
        return Plan("ordinary_recovery", "missing operating bounds or sustained baseline")
    request = registry.restore_request() or {}
    if request.get("status") == "soaking" or (request.get("status") == "ramping" and (
            not _point_ok(continuing_target)
            or (request.get("target") or {}).get("point") != continuing_target.as_dict())):
        return Plan("hold", "existing restoration or verification in progress")
    failed = set()
    if request.get("status") in {"waiting_for_candidate", "ramping"} and request.get("failed_point"):
        failed.add(OperatingPoint(**request["failed_point"]))
    if state.failed_point is not None:
        failed.add(state.failed_point)
    if (not all(map(_point_ok, failed))
            or (ctx.event in {"unexpected_reset", "crash"} and not failed)):
        return Plan("ordinary_recovery", "failed point unknown")
    policy = registry.policy
    cap = min(tracker.runtime_max_frequency, tracker.configured_max_frequency)
    current = state.visited[-1]
    if (current.frequency_mhz > cap or current.voltage_mv > state.max_voltage_mv
            or failed.intersection(state.visited)
            or not tracker.authorize_candidate(current.frequency_mhz, current.voltage_mv,
                                               now=state.now).allowed):
        return Plan("hold", "current setting requires recovery review")

    targets = {}
    for profile in registry.preview_restore_profiles(
        outdoor_temperature_c=state.outdoor_c, runtime_max_frequency_mhz=cap,
        max_voltage_mv=state.max_voltage_mv, now=state.now,
    ):
        point = OperatingPoint(**profile["point"])
        if continuing_target is not None and point != continuing_target:
            continue
        floor = profile["performance"].get("recovery_hashrate_floor_ghs")
        if (point in failed or not profile["recovery_eligible"]
                or profile.get("tier", {}).get("name") != "platinum"
                or profile["last_eligible_at_epoch"] > state.now
                or not _finite(floor) or floor <= 0):
            continue
        if goal is Goal.RESUME_TUNING and floor < resume_fraction * state.previous_sustained_ghs:
            continue
        targets[point] = floor
    if not targets:
        return Plan("ordinary_recovery", "no eligible destination for this goal")

    def allowed(start, end):
        df = end.frequency_mhz - start.frequency_mhz
        dv = end.voltage_mv - start.voltage_mv
        if not ((0 < df <= min(state.step_mhz, policy.restore_step_mhz) and dv == 0)
                or (0 < dv <= min(state.step_mv, policy.restore_voltage_step_mv) and df == 0)):
            return False
        if end.frequency_mhz > cap or end.voltage_mv > state.max_voltage_mv or end in failed:
            return False
        if start == current:
            projected = projected_power_w(
                state.peak_w, start.frequency_mhz, start.voltage_mv,
                end.frequency_mhz, end.voltage_mv, state.power_slope_w_per_min,
            )
            if projected is None or projected >= state.trial_limit_w:
                return False
        auth = tracker.authorize_candidate(
            end.frequency_mhz, end.voltage_mv,
            current_frequency_mhz=start.frequency_mhz, current_voltage_mv=start.voltage_mv,
            source="optimizer", now=state.now,
        )
        return auth.allowed and permits(start, end) is True

    samples = defaultdict(list)
    for steps in _route_samples(state, episodes, policy.max_profile_age_seconds):
        route = (current,)
        seconds = lost = 0.0
        for step in steps:
            if not allowed(route[-1], step.point):
                break
            route += (step.point,)
            seconds += step.seconds
            lost += max(0.0, state.previous_sustained_ghs * step.seconds - step.useful_gh)
            if step.point in targets:
                samples[route].append((seconds, lost))

    candidates = []
    if current in targets:
        candidates.append(Plan("verify", "already at eligible target", (current,),
                               targets[current], 0.0, 0.0, policy.recovery_soak_seconds))
    for route, observations in samples.items():
        if len(observations) < 2:
            continue
        elapsed, work = zip(*observations)
        candidates.append(Plan("compare", "observed route, recheck before every step", route,
                               targets[route[-1]], median(elapsed), median(work),
                               policy.recovery_soak_seconds, len(observations)))
    if not candidates:
        return Plan("ordinary_recovery", "no repeated, admissible route to an eligible target")

    def rank(plan):
        time_and_work = (plan.ramp_seconds, plan.lost_gh)
        if goal is Goal.RESTORE:
            return (-plan.floor_ghs, *time_and_work, plan.route)
        return (*time_and_work, -plan.floor_ghs, plan.route)

    return min(candidates, key=rank)
