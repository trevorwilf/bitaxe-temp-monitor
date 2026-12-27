"""Load management independent of weather, fan duty, and the optimizer."""

import math
import statistics
from collections import deque
from dataclasses import dataclass

from capabilities import clock_matches


PROBE_FRACTION = "hypertune_timing_max_power_fraction"
PRESSURE_FRACTION = "hypertune_cooling_pressure_max_power_fraction"
POWER_FRACTIONS = (PROBE_FRACTION, PRESSURE_FRACTION)


def power_fractions(config):
    """Use identical effective limits in the UI, worker and both controllers."""
    fractions = {}
    for key in POWER_FRACTIONS:
        value = config.get(key)
        try:
            value = float(value) if not isinstance(value, bool) else None
        except (ValueError, TypeError, OverflowError):
            value = None
        fractions[key] = min(1.0, max(0.01, value)) if _finite(value) else 0.95
    return fractions


def _finite(value):
    return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)


def high_fan_duty(policy, speed_pct):
    """An externally powered fan with telemetry disabled cannot trigger this rule."""
    return bool(policy.fan_telemetry_enabled and policy.cooling_pressure_enabled
                and _finite(speed_pct) and speed_pct >= policy.cooling_pressure_fan_pct)


NEAR_LIMIT_C = 2.0
# Below this distance a one-degree regulator step still counts as heating.
VR_STEP_ROOM_C = 10.0


def temperature_guardbands(policy, *, pressure=False):
    """Reserve at least the last two degrees on every rig, including at write time."""
    asic = max(NEAR_LIMIT_C, policy.temperature_guardband_c)
    vr = max(NEAR_LIMIT_C, policy.vr_temperature_guardband_c)
    if pressure:
        asic = max(asic, policy.cooling_pressure_temperature_guardband_c)
        vr = max(vr, policy.cooling_pressure_vr_temperature_guardband_c)
    return asic, vr


def verified_manual_full_fan(policy, observation, max_temp, max_vr_temp):
    """A fixed fan command is not feedback about cooling demand.

    The minimum RPM is populated only for uninterrupted, fully manual
    100% windows. Keep all high-duty thermal and power reserves in force.
    """
    o = observation
    rpm = o.manual_full_fan_min_rpm
    if (not policy.fan_telemetry_enabled or not o.valid or o.fan_auto is not False
            or o.fan_speed_pct != 100 or not _finite(rpm) or rpm <= 0
            or rpm < policy.cooling_pressure_min_fan_rpm
            or not _finite(o.fan_rpm) or o.fan_rpm < rpm):
        return False
    asic, vr = temperature_guardbands(policy, pressure=True)

    def cool(measured, peak, limit, reserve):
        return (all(_finite(x) for x in (measured, peak, limit))
                and 0 < min(measured, peak) and max(measured, peak) < limit - reserve)

    return (cool(o.asic_temp_c, o.peak_asic_temp_c, max_temp, asic)
            and (max_vr_temp is None or cool(o.vr_temp_c, o.peak_vr_temp_c, max_vr_temp, vr)))


@dataclass(frozen=True)
class TemperatureTrend:
    temperature_c: float | None
    band: str
    limit: float | None
    effective_limit: float | None
    passed: bool
    detail: str


def temperature_trend(o, sensor, ceiling, policy, *, pressure,
                      settling=False, slope_override=None):
    """Check one sensor against its own live ceiling. Rates are in C/min.

    Keep the raw regression for logs and comparisons. A settled step can make
    that regression steep without indicating continued heating. Only the
    projection in the cool band uses the last minute to distinguish the two.
    """
    if sensor == "asic":
        label, temp, peak = "ASIC", o.asic_temp_c, o.peak_asic_temp_c
        measured, recent = o.asic_temp_slope_c_per_min, o.asic_tail_slope_c_per_min
        configured = policy.max_temperature_slope_c_per_min
        pressure_limit = policy.cooling_pressure_max_temperature_slope_c_per_min
    else:
        label, temp, peak = "VR", o.vr_temp_c, o.peak_vr_temp_c
        measured, recent = o.vr_temp_slope_c_per_min, o.vr_tail_slope_c_per_min
        configured = policy.max_vr_temperature_slope_c_per_min
        pressure_limit = policy.cooling_pressure_max_vr_temperature_slope_c_per_min
    slope = measured if slope_override is None else slope_override
    if (not _finite(temp) or temp < 0 or not _finite(ceiling)
            or (peak is not None and (not _finite(peak) or peak < 0))):
        return TemperatureTrend(None, "unknown", None, None, False,
                                f"{label} temperature and ceiling are required")
    if peak is not None:
        temp = max(temp, peak)
    room = ceiling - temp
    if room <= NEAR_LIMIT_C:
        band, limit = "near", min(configured, 0.25)
        if pressure:
            limit = min(pressure_limit, limit)
    else:
        # Fan duty changes reserves and step sizes. It cannot turn normal
        # warming far from a trip into a failed comparison.
        band = "warm" if room <= 5 else "cool"
        # Preserve a deliberately stricter operator limit in every band.
        limit = configured if configured < 0.25 else None
    effective = limit
    if settling:
        # This is a separate runaway check during a voltage transition.
        effective = (policy.settling_max_temperature_slope_c_per_min if sensor == "asic"
                     else policy.settling_max_vr_temperature_slope_c_per_min)
    passed = _finite(slope) and (effective is None or slope <= effective)
    detail = (f"{label} temperature trend has no fixed cap with more than {NEAR_LIMIT_C:g}C headroom"
              if effective is None else f"{label} temperature trend must be at or below {effective:.3f}C/min")
    if not _finite(slope) or not _finite(measured):
        passed = False
        detail = f"{label} temperature trend is unavailable"
    else:
        # A multi-window regression must not hide a fresh surge. Treat a
        # plateau as settled only away from the last five degrees.
        # The regulator reports whole degrees. One step makes a short settling
        # window look steep, although nothing is known to have heated by more.
        one_step = (settling and sensor == "vr" and room >= VR_STEP_ROOM_C
                    and _finite(o.vr_temp_range_c) and o.vr_temp_range_c <= 1)
        if one_step:
            passed = True
        elif effective is not None and measured > effective:
            passed = False
        rising = max(0.0, measured, slope)
        if band == "cool" and _finite(recent):
            rising = min(rising, max(0.0, recent))
        horizon = o.thermal_horizon_seconds
        if horizon is None:
            horizon = o.window_duration_seconds if o.window_duration_seconds is not None else 180
        if not _finite(horizon) or horizon <= 0:
            passed, detail = False, f"{label} temperature forecast interval is invalid"
        elif rising > 0 and rising * horizon / 60 >= room:
            passed = False
            detail = f"{label} temperature trend could reach {ceiling:g}C within {horizon:g}s"
    return TemperatureTrend(temp, band, limit, effective, passed, detail)


def current_step_limit(amps, warning, fine):
    """Clock step ceiling shared by window planning and fresh write checks."""
    if amps >= warning * 0.96:
        return fine
    return max(fine, 10 if amps >= warning * 0.90 else 25)


def projected_power_w(peak, frequency, voltage, next_frequency, next_voltage, slope=0):
    """Extra veto only. Scale the whole peak by the positive clock and VCORE changes.

    Leave at least 0.5 W plus one minute of positive drift. This estimate never
    replaces a current reading, a power trip or the regulator's own protection.
    """
    if not all(_finite(x) and x > 0 for x in
               (peak, frequency, voltage, next_frequency, next_voltage)):
        return None
    scaled = peak * max(1, next_frequency / frequency) * max(1, next_voltage / voltage) ** 2
    return scaled + 0.5 + (max(0, slope) if _finite(slope) else 0)


class CurrentForecast:
    """A veto based on measured output current. No inference from input watts.

    Start with proportional frequency and voltage scaling, reserve room for
    scatter and positive trend, and only increase the estimate using history.
    Historical observations must already be qualified for this device/context.
    """

    # A quarter amp of remaining room is a planning margin at the default
    # 25 A warning. It never raises a configured threshold or the hard trip.
    MIN_RESERVE_A = 0.25

    def __init__(self):
        self.points = {}
        self.per_mhz = self.per_mv = 0.0

    def fit(self, points):
        self.points = {(p["frequency_mhz"], p["voltage_mv"]): p["peak_a"]
                       for p in points if p["windows"] >= 2}
        clock_slopes, voltage_slopes = [], []
        for (f, v), current in self.points.items():
            for (other_f, other_v), other_current in self.points.items():
                if other_v == v and 10 <= other_f - f <= 75:
                    clock_slopes.append((other_current - current) / (other_f - f))
                if other_f == f and 5 <= other_v - v <= 30:
                    voltage_slopes.append((other_current - current) / (other_v - v))
        self.per_mhz = max(0.0, statistics.median(clock_slopes)) if clock_slopes else 0.0
        self.per_mv = max(0.0, statistics.median(voltage_slopes)) if voltage_slopes else 0.0

    def predict(self, peak, f, v, target_f, target_v, slope=0):
        if not all(_finite(x) and x > 0 for x in (peak, f, v, target_f, target_v)):
            return None
        if target_f <= f and target_v <= v:
            return peak
        df, dv = max(0, target_f - f), max(0, target_v - v)
        # Never assume a simultaneous decrease will compensate an increase.
        base = peak * (1 + df / f) * (1 + dv / v)
        learned = peak + df * self.per_mhz + dv * self.per_mv
        estimate = max(base, learned, self.points.get((target_f, target_v), 0))
        trend = max(0, slope) if _finite(slope) else 0
        return estimate + max(self.MIN_RESERVE_A, 0.25 * (estimate - peak)) + trend

    def for_window(self, o, frequency, voltage):
        return self.predict(o.output_current_max_a or o.output_current_a,
                            o.point.frequency_mhz, o.point.voltage_mv, frequency, voltage,
                            o.output_current_slope_a_per_min)

    def safe_step(self, o, wanted, fine, policy):
        if policy is None:
            return wanted
        while wanted > 0:
            estimate = self.for_window(o, o.point.frequency_mhz + wanted, o.point.voltage_mv)
            if estimate is not None and estimate < policy.warning_a:
                return wanted
            wanted = ((wanted - 1) // fine) * fine
        return 0


# A room warms slowly and a failing fan does not. In the recorded week the Gamma 601 warmed
# at most 2.6 C more than its load explains within two hours. Against the week before, a
# warm room alone often passed 5 C. Only one evening and one night passed 8 C.
FAST_WARMING_C, FAST_CLEAR_C, FAST_WARNING_SECONDS = 2.75, 1.5, 6 * 3600
SLOW_WARMING_C = 9


class CoolingMonitor:
    """Watch heating at constant load without assuming an intake temperature."""

    def __init__(self):
        self.readings = deque(maxlen=7)
        self.warning = ""
        self.rise = None
        self.warm_windows = 0
        self.baseline_delta = None
        self.warming = None
        self.fast_windows = 0
        self.fast_since = self.fast_anchor = None

    def reset(self):
        self.readings.clear()
        self.rise = None

    def sample(self, now, point, asic, vr, watts, *, max_temp, max_vr, settled):
        if not all(_finite(x) and x >= 0 for x in (asic, vr, watts)) or watts <= 0:
            self.reset()
            return
        if self.readings and (point != self.readings[-1][1]
                              or not 0 < now - self.readings[-1][0] <= 10):
            self.reset()
        if self.readings:
            _, _, last_asic, last_vr, last_watts = self.readings[-1]
            da, dv = asic - last_asic, vr - last_vr
            imminent = asic + 3 * da >= max_temp - 1 or vr + 3 * dv >= max_vr - 1
            if ((settled or imminent) and min(da, dv) >= 3 and max(da, dv) >= 4
                    and abs(watts - last_watts) <= max(1, watts * 0.08)):
                self.reset()
                return f"rapid heating at {watts:.1f}W (ASIC {da:+.1f} C, regulator {dv:+.1f} C)"
        self.readings.append((now, point, asic, vr, watts))
        if len(self.readings) < 6 or now - self.readings[0][0] < 24:
            return
        early, late = list(self.readings)[:2], list(self.readings)[-2:]
        def change(i):
            return statistics.mean(x[i] for x in late) - statistics.mean(x[i] for x in early)
        da, dv = change(2), change(3)
        self.rise = {"asic_c": round(da, 2), "vr_c": round(dv, 2),
                     "seconds": round(now - self.readings[0][0] - 5, 1)}
        close = ((da >= 2 and asic + 2 * da >= max_temp - 1)
                 or (dv >= 2 and vr + 2 * dv >= max_vr - 1))
        rapid = (settled and abs(change(4)) <= max(1, watts * 0.08)
                 and (max(da, dv) >= 5 or min(da, dv) >= 3))
        if close or rapid:
            self.reset()
            return f"rapid heating at {watts:.1f}W (ASIC {da:+.1f} C, regulator {dv:+.1f} C)"

    def _fast(self, now, warmth):
        """Has it warmed faster than a room does? A fault soon looks normal, so remember the start."""
        self.warming = warmth and {"now_c": round(warmth[0], 2), "earlier_c": round(warmth[1], 2)}
        if self.fast_since is not None:
            if (now - self.fast_since >= FAST_WARNING_SECONDS
                    or warmth and warmth[0] < self.fast_anchor + FAST_CLEAR_C):
                self.fast_since = self.fast_anchor = None
                self.fast_windows = 0
        elif warmth:
            self.fast_windows = self.fast_windows + 1 if warmth[0] - warmth[1] >= FAST_WARMING_C else 0
            if self.fast_windows >= 2:
                self.fast_since, self.fast_anchor = now, warmth[1]
        return self.fast_since is not None

    def compare(self, o, baseline, *, now=0.0, warmth=None):
        self.baseline_delta = None
        if baseline is not None:
            self.baseline_delta = {
                "asic_c": round(o.asic_temp_c - baseline["asic_c"], 2),
                "vr_c": round(o.vr_temp_c - baseline["vr_c"], 2),
                "watts": round(baseline["watts"], 2),
            }
        warm = self.baseline_delta and max(self.baseline_delta["asic_c"],
                                           self.baseline_delta["vr_c"]) >= SLOW_WARMING_C
        self.warm_windows = self.warm_windows + 1 if warm else 0
        if self._fast(now, warmth):
            self.warning = "Warming faster than a room does. Check the fan, its power and the airflow."
        elif self.warm_windows >= 2:
            self.warning = "Warmer at comparable load. Check airflow, fan power, heatsinks and room temperature."
        elif not warm and (self.baseline_delta or self.warning.startswith("Warming faster")):
            self.warning = ""

    def status(self):
        return {"rise": self.rise, "baseline_delta": self.baseline_delta, "warming": self.warming,
                "warning": self.warning}


def _settled_cool_bridge(o, samples, forecast, step, current_policy, max_temp, max_vr_temp, max_power):
    """Extra evidence for fixed-voltage steps well below the search floor.

    A single 1 C regulator tick near the middle of a three-minute window
    fits a slope of about 0.5 C/min. Distinguish a plateau from continuing
    heating. Never change the measurements used for recovery or qualification.
    """
    if (not samples or len(samples) != o.sample_count or forecast is None
            or o.asic_temp_slope_c_per_min > 0.25 or o.vr_temp_slope_c_per_min > 0.52
            or o.output_current_slope_a_per_min > 0.25):
        return False
    estimate = forecast.for_window(o, o.point.frequency_mhz + step, o.point.voltage_mv)
    if not _finite(estimate) or estimate >= min(20, current_policy.warning_a * 0.8):
        return False
    for s in samples:
        if (not all(_finite(s.get(k)) for k in ("ts", "asic_temp", "vr_temp", "power", "output_current_a"))
                or not 0 < s["asic_temp"] < min(45, max_temp - 20)
                or not 0 < s["vr_temp"] < min(55, max_vr_temp - 30)
                or not 0 < s["power"] < min(30, max_power * 0.75)
                or not 0 < s["output_current_a"] < min(20, current_policy.warning_a * 0.8)):
            return False
    if any(not 0 < b["ts"] - a["ts"] <= 8 for a, b in zip(samples, samples[1:])):
        return False
    # Reject an accelerating tail even if the whole-window slope is small.
    tail = samples[-13:]
    if (tail[-1]["ts"] - tail[0]["ts"] < 60
            or max(s["asic_temp"] for s in tail[-3:]) - min(s["asic_temp"] for s in tail[:3]) > 0.25
            or any(s["vr_temp"] != tail[-1]["vr_temp"] for s in tail)):
        return False
    vr = [s["vr_temp"] for s in samples]
    if max(vr) == min(vr):
        return True
    return (o.asic_temp_slope_c_per_min <= 0.15
            and float(vr[0]).is_integer() and vr[-1] == vr[0] + 1
            and sum(a != b for a, b in zip(vr, vr[1:])) == 1)


def measured_step(observation, *, fine, coarse, current_policy, max_temp,
                  max_vr_temp, max_power, max_error_pct, bridge_samples=(), forecast=None,
                  adaptive_thermal=False):
    """Allow a larger fixed-voltage probe only on stable, low-load hardware.

    Callers still own preflight, tier, recovery, and exact candidate checks.
    The current trend is a one-minute caution signal, never authorization
    to exceed a peak or a substitute for a real current reading.
    """
    fine = min(fine, coarse)
    if current_policy is None or coarse <= fine:
        return fine
    o = observation
    if (not o.valid or o.window_kind != "qualification" or o.mining_paused
            or o.fault_active or o.collapsed_domain_indexes
            or not all(_finite(v) for v in (
                o.window_duration_seconds, o.sample_count, o.output_current_max_a,
                o.output_current_slope_a_per_min, o.asic_temp_c, o.vr_temp_c,
                o.asic_temp_slope_c_per_min, o.vr_temp_slope_c_per_min,
                o.power_w, o.error_pct, o.domain_min_max_ratio, o.expected_yield_ratio,
                o.actual_frequency_mhz, o.actual_voltage_mv, max_vr_temp,
            ))):
        return fine
    if (o.window_duration_seconds < 175 or o.sample_count < 35
            or o.output_current_max_a <= 0
            or o.asic_temp_c >= max_temp - 6 or o.vr_temp_c >= max_vr_temp - 10
            or o.power_w <= 0 or o.power_w >= max_power * 0.85
            or not 0 <= o.error_pct <= max_error_pct * 0.5
            or o.domain_min_max_ratio < 0.8 or o.expected_yield_ratio < 0.95
            or not clock_matches(o.point.frequency_mhz, o.actual_frequency_mhz, gamma601=True)
            or abs(o.actual_voltage_mv - o.point.voltage_mv) > 30):
        return fine
    if adaptive_thermal and (
            (o.peak_asic_temp_c is not None and o.peak_asic_temp_c >= max_temp - 6)
            or (o.peak_vr_temp_c is not None and o.peak_vr_temp_c >= max_vr_temp - 10)):
        return fine
    # Sustained search already checks each sensor's band in preflight. Do not
    # impose the legacy 0.15 C/min accelerator limit on a cool, eligible board.
    if (not adaptive_thermal
            and max(o.asic_temp_slope_c_per_min, o.vr_temp_slope_c_per_min) > 0.15
            and not _settled_cool_bridge(o, bridge_samples, forecast, coarse, current_policy,
                                         max_temp, max_vr_temp, max_power)):
        return fine
    projected = o.output_current_max_a + max(0, o.output_current_slope_a_per_min)
    ceiling = current_step_limit(projected, current_policy.warning_a, fine)
    return max(fine, min(coarse, ceiling) // fine * fine)


@dataclass
class LoadGuard:
    """Back off sustained pressure before a hard trip. Never relax hard limits."""

    strikes: int = 0
    missing_current: int = 0
    previous_poll: float | None = None
    hold_until: float = 0
    reason: str = ""
    clear_windows: int = 0
    impaired_windows: int = 0
    floor_alerted: bool = False

    def sample(self, now, *, current, temp, vr_temp, max_temp, max_vr_temp,
               power=None, power_budget=None):
        reason = ""
        if current and current.pressure:
            reason = "regulator output current at the exploration limit"
        elif _finite(power_budget) and _finite(power) and power >= power_budget:
            reason = "board power at the exploration limit"
        elif temp >= max_temp - 1:
            reason = "ASIC within 1 C of the hard limit"
        elif vr_temp >= max_vr_temp - 1:
            reason = "regulator within 1 C of the hard limit"
        if self.previous_poll is None or not 0 < now - self.previous_poll <= 10:
            self.strikes = 0
            self.missing_current = 0
        self.previous_poll = now
        self.missing_current = self.missing_current + 1 if current and not current.valid else 0
        if self.missing_current >= 3:
            self.missing_current = 0
            self.contain(now, "regulator current telemetry unavailable")
            return self.reason
        self.strikes = self.strikes + 1 if reason else 0
        if self.strikes < 3:
            return None
        self.strikes = 0
        self.contain(now, reason)
        return reason

    def contain(self, now, reason):
        self.reason = reason
        self.hold_until = now + 300
        self.clear_windows = 0
        self.impaired_windows = 0

    def qualify(self, now, observation, *, eligible, current_policy, max_error_pct=1,
                min_yield=0.8, min_domain_ratio=0.5, failed_gates=()):
        """Return a reason for a clock-only retreat if recovery is stalled."""
        if not self.reason:
            return
        o = observation
        peak = o.output_current_max_a
        full = o.valid and o.window_kind == "qualification" and not (o.mining_paused or o.fault_active)
        collapse = bool(o.collapsed_domain_indexes)
        impaired = (
            collapse or (_finite(o.domain_min_max_ratio) and o.domain_min_max_ratio < min_domain_ratio)
            or (_finite(o.expected_yield_ratio) and o.expected_yield_ratio < min_yield)
            or (_finite(o.error_pct) and o.error_pct > max_error_pct)
        )
        limited = bool({"asic_temperature_guardband", "vr_temperature_guardband",
                        "power_guardband", "domain_balance"}.intersection(failed_gates))
        if current_policy and _finite(peak) and peak >= current_policy.warning_a * 0.98:
            limited = True
        self.impaired_windows = self.impaired_windows + 1 if full and (impaired or limited) else 0
        clear = (full and eligible and not impaired and not limited
                 and (current_policy is None or (
                     _finite(peak) and 0 < peak < current_policy.warning_a * 0.98)))
        self.clear_windows = self.clear_windows + 1 if clear else 0
        if full and (collapse or self.impaired_windows >= 2):
            return ("ASIC domain collapse" if collapse else
                    "poor domain balance, error rate or yield" if impaired else
                    "insufficient electrical or thermal headroom")
        if now >= self.hold_until and self.clear_windows >= 2:
            self.reason = ""
            self.hold_until = 0
            self.clear_windows = 0
            self.floor_alerted = False

    def status(self):
        return {"reason": self.reason, "hold_until_epoch": self.hold_until,
                "clear_windows": self.clear_windows, "impaired_windows": self.impaired_windows,
                "floor_alerted": self.floor_alerted}


@dataclass
class EmergencyPause:
    """Escalate persistent measured hard limits after a first reduction."""

    previous: float | None = None
    attempts: int = 0
    next_attempt: float = 0
    confirmed: bool = False
    reason: str = ""

    def due(self, now, reason, *, recovery_exhausted=False):
        if not reason:
            self.previous = None
            return False
        consecutive = self.previous is not None and 0 < now - self.previous <= 15
        self.previous = now
        if not (consecutive or recovery_exhausted) or now < self.next_attempt:
            return False
        self.attempts += 1
        self.next_attempt = now + min(60, 10 * 2 ** min(3, self.attempts - 1))
        self.reason = reason
        self.confirmed = False
        return True


@dataclass
class RollbackRetry:
    """Space retries even when an HTTP acknowledgement never reaches hardware."""

    attempts: int = 0
    next_attempt: float = 0
    alerted: bool = False

    def scheduled(self, now, acknowledged, verify_timeout):
        self.attempts += 1
        delay = min(60, 5 * 2 ** min(self.attempts - 1, 4))
        self.next_attempt = now + (max(delay, verify_timeout) if acknowledged else delay)
