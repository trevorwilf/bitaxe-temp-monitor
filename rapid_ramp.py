"""Measured startup ramp. This module has no device interface.

A short interval can authorize a guarded step along a previously measured
path. It can never qualify a profile, a restart, or a live checkpoint.
"""
import json
import sqlite3
import time
from collections import deque
from dataclasses import dataclass
from math import isfinite
from statistics import mean, median

from capabilities import ROOM_A_PER_C, ROOM_W_PER_C, clock_matches
from hypertune import OperatingPoint
from performance import CHIP_C_PER_W, MAX_POLL_GAP, pool_disconnected
from recovery_routes import restore_step_allowed


PREPARATION_GRACE_SECONDS = 30
ROUTE_DAYS = 14
TARGET_DAYS = 7
ROUTE_DWELL_SECONDS = 15
ROUTE_HORIZON_SECONDS = 3600  # Same horizon as the measured return watchdog.
FAILED_STEP_SECONDS = 86400
QUALIFIED_TARGET_WINDOWS = 12
LATEST_LOAD_WINDOWS = 3
# Load at a fixed setting follows the room. Measured on the recorded Gamma 601 at
# 1000 MHz and above: the chip runs 0.87 C per watt above its intake air, and air
# one degree warmer adds about 0.5 W and 0.38 A. Over 1,184 later windows and room
# changes up to 7 C this cut the typical error from 1.03 W to 0.41 W.
ROOM_AGE_SECONDS, ROOM_CHANGE_C = 3 * 3600, 7
ROOM_MINUTES = 10
NO_ROUTE = "no reachable proven baseline"
NETWORK_INTERRUPTIONS = ("Connection lost", "Polling gap", "Pool lost")
# A short sample can fail these on a healthy miner. Everything else, such as a
# load limit, a fault or an outside change, leaves the ordinary climb in charge.
CHANCE_FAILURES = ("Persistent hardware errors", "Impaired hashrate, domains or error rate",
                   "Work did not settle before the deadline",
                   "Sample gap, setting change, reboot or share error")


def _positive(n):
    return type(n) in (int, float) and isfinite(n) and n > 0


def _counter(n):
    return type(n) in (int, float) and isfinite(n) and n >= 0 and n == int(n)


@dataclass(frozen=True)
class Reading:
    at: float
    uptime: int
    point: OperatingPoint
    ghs: float
    one: float
    accepted: int
    rejected: int
    error: float
    domains: tuple
    watts: float
    amps: float
    asic: float
    vr: float
    vin: float

    @classmethod
    def capture(cls, now, info, point):
        """Call only after checking identity, energized load and measured movement."""
        try:
            asics = info["hashrateMonitor"]["asics"]
            domains = tuple(asics[0]["domains"])
            if (not _positive(now) or len(asics) != 1 or len(domains) != 4
                    or not all(map(_positive, domains))):
                return None
            if (not all(_positive(info[key]) for key in (
                    "hashRate", "power", "current", "temp", "vrTemp", "voltage", "uptimeSeconds"))
                    or not all(_counter(info[key]) for key in ("sharesAccepted", "sharesRejected"))
                    or info["frequency"] != point.frequency_mhz or info["coreVoltage"] != point.voltage_mv
                    or info.get("miningPaused") or info.get("overheat_mode") or pool_disconnected(info)):
                return None
            error = info["errorPercentage"]
            if type(error) not in (int, float) or not 0 <= error <= 100:
                return None
            return cls(now, info["uptimeSeconds"], point, info["hashRate"], info.get("hashRate_1m"),
                       info["sharesAccepted"], info["sharesRejected"], error, domains, info["power"],
                       info["current"] / 1000, info["temp"], info["vrTemp"], info["voltage"])
        except (KeyError, TypeError, IndexError, ValueError):
            return None

    def follows(self, prior):
        gap = self.at - prior.at
        return (0 < gap <= MAX_POLL_GAP and self.uptime > prior.uptime
                and abs((self.uptime - prior.uptime) - gap) <= 2
                and self.accepted >= prior.accepted and self.rejected == prior.rejected)


class MinuteMeter:
    """First complete minute at a measured point, independently of profile tiers."""

    def __init__(self, started):
        self.started = started
        self.samples = deque(maxlen=128)
        self.minutes = {}

    def reset(self):
        self.samples.clear()

    def add(self, sample, max_error):
        rows = self.samples
        if (sample is None or rows and
                (sample.point != rows[-1].point or not sample.follows(rows[-1]))):
            self.reset()
        if sample is None or sample.at < self.started:
            return []
        rows.append(sample)
        cutoff = sample.at - 60
        while len(rows) > 1 and rows[1].at <= cutoff:
            rows.popleft()
        if (rows[0].at > cutoff or sample.uptime - rows[0].uptime < 60
                or not _positive(sample.one) or sample.accepted <= rows[0].accepted
                or mean(x.error for x in rows) > max_error):
            return []
        # Interpolate just the clipped interval at the start of the minute.
        work = 0.0
        for a, b in zip(rows, list(rows)[1:]):
            start = max(a.at, cutoff)
            initial = a.ghs + (b.ghs - a.ghs) * (start - a.at) / (b.at - a.at)
            work += (initial + b.ghs) * 0.5 * (b.at - start)
        rate = min(work / 60, sample.one)
        hits = []
        for target in range(2000, min(int(rate), 10000) + 1, 100):
            if target in self.minutes:
                continue
            self.minutes[target] = dict(
                point=sample.point.as_dict(), elapsed_seconds=round(sample.at - self.started, 2),
                ghs=round(work / 60, 2), firmware_ghs=round(sample.one, 2),
                accepted=sample.accepted - rows[0].accepted,
            )
            hits.append(target)
        return hits


@dataclass(frozen=True)
class Step:
    point: OperatingPoint
    seconds: int
    peak_a: float
    peak_w: float
    asic: float
    vr: float
    error: float
    ghs: float


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _point(raw):
    h, v = raw["f"], raw["v"]
    _require(type(h) is int and 0 < h <= 2000 and type(v) is int and 0 < v <= 1600, "invalid point")
    return OperatingPoint(h, v)


def _trial_reading(raw):
    row = Reading(raw["at"], raw["up"], _point(raw), raw["ghs"], raw["one"], raw["accepted"],
                  raw["rejected"], raw["error"], tuple(raw["domains"]), raw["w"], raw["a"],
                  raw["asic"], raw["vr"], raw["vin"])
    _require(len(row.domains) == 4 and all(map(_positive, (
        row.at, row.uptime, row.ghs, row.one, *row.domains, row.watts, row.amps, row.asic, row.vr,
        row.vin, raw["clock"], raw["mv"]))) and _counter(row.accepted) and _counter(row.rejected)
        and type(row.error) in (float, int) and 0 <= row.error <= 100, "invalid probe telemetry")
    _require(clock_matches(row.point.frequency_mhz, raw["clock"], gamma601=True)
             and abs(row.point.voltage_mv - raw["mv"]) <= 30, "unconfirmed probe setting")
    return row


def _balance(samples):
    rates = [mean(axis) for axis in zip(*(s.domains for s in samples))]
    return min(rates) / max(rates)


def _step_ok(start, end, boundary, coarse, fine, mv):
    dh = end.frequency_mhz - start.frequency_mhz
    dv = end.voltage_mv - start.voltage_mv
    limit = min(coarse, 25) if start.frequency_mhz < boundary else min(fine, 5)
    return ((0 < dh <= limit and dh % fine == 0 and not dv
             and not start.frequency_mhz < boundary < end.frequency_mhz)
            or (not dh and 0 < dv <= min(mv, 5)))


def _measured_step(samples, stamp):
    point = samples[0].point
    elapsed = samples[-1].at - stamp
    return Step(point, max(12, 3 * round(elapsed / 3)),
                max(s.amps for s in samples), max(s.watts for s in samples),
                max(s.asic for s in samples), max(s.vr for s in samples),
                mean(s.error for s in samples), mean(s.ghs for s in samples))


@dataclass(frozen=True)
class MeasuredPath:
    """A single continuous supervised trace in the same hardware and policy context."""
    steps: tuple
    first: Reading
    last: Reading
    minutes: dict

    @classmethod
    def parse(cls, rows, *, safe, boundary, min_mv, coarse, fine, mv, limits):
        _require(isinstance(rows, list) and 2 <= len(rows) <= 2400, "invalid trace length")
        _require(min(coarse, fine, mv) > 0 and safe.frequency_mhz < boundary, "invalid bridge bounds")
        first = prior = _trial_reading(rows[0])
        _require(first.point == safe, "probe started elsewhere")
        meter = MinuteMeter(first.at)
        steps, samples = [], []
        stamp = first.at
        previous = rows[0]
        accepted = first.accepted

        def finish():
            _require(len(samples) >= 4 and 12 <= samples[-1].at - stamp <= 360,
                     "probe duration incomplete")
            step = _measured_step(samples, stamp)
            h, v = step.point.frequency_mhz, step.point.voltage_mv
            error_cap = 0.85 if h == safe.frequency_mhz and v < min_mv else 0.5
            _require(step.error <= limits["error_pct"] * error_cap and _balance(samples) >= .80
                     and step.ghs >= .95 * h * 2.04 and samples[-1].accepted > accepted
                     and max(x.error for x in samples[-2:]) <= limits["error_pct"],
                     "insufficient work in probe")
            steps.append(step)

        for raw in rows[1:]:
            sample = _trial_reading(raw)
            _require(sample.follows(prior) and sample.at - prior.at <= 8
                     and abs(sample.at - first.at - (sample.uptime - first.uptime)) <= 5,
                     "gap or counter change in probe")
            point = sample.point
            if point != prior.point:
                finish()
                _require(_step_ok(prior.point, point, boundary, coarse, fine, mv), "unproven step size")
                dh = point.frequency_mhz - prior.point.frequency_mhz
                dv = point.voltage_mv - prior.point.voltage_mv
                _require((not dh or raw["clock"] - previous["clock"] >= max(.5, dh * .35))
                         and (not dv or raw["mv"] - previous["mv"] >= max(1, dv * .35)),
                         "missing movement in probe")
                stamp = prior.at
                accepted = prior.accepted
                samples.clear()
            _require((point.voltage_mv >= min_mv or point.frequency_mhz == safe.frequency_mhz)
                     and point.frequency_mhz <= limits["frequency_mhz"]
                     and point.voltage_mv <= limits["voltage_mv"]
                     and sample.amps < limits["current_a"] and sample.watts < limits["power_w"]
                     and sample.asic < limits["asic_c"] and sample.vr < limits["vr_c"]
                     and sample.vin >= limits["input_mv"] and min(sample.domains) >= .4 * max(sample.domains)
                     and sample.ghs >= point.frequency_mhz * 2.04 * .5, "probe outside load limits")
            samples.append(sample)
            _require(len(samples) < 3 or min(x.error for x in samples[-3:]) <= limits["error_pct"],
                     "persistent error in probe")
            meter.add(sample, limits["error_pct"])
            prior, previous = sample, raw
        finish()
        _require(2 <= len(steps) <= 200 and 2000 in meter.minutes,
                 "no measured minute at 2 TH/s")
        return cls(tuple(steps), first, prior, meter.minutes)


def _proven_points(history, now, bounds):
    """Only count full, qualified windows from this hardware and set of limits."""
    rows = history.db.execute("""
        SELECT freq, volt, COUNT(*), MAX(peak), MAX(watts), AVG(ghs)
        FROM windows WHERE context=? AND at BETWEEN ? AND ?
        GROUP BY freq, volt
    """, (history.context, now - 7 * 86400, now))
    return {OperatingPoint(f, v): count for f, v, count, amps, watts, rate in rows
            if all(map(_positive, (f, v, count, amps, watts, rate)))
            and amps < bounds["current_a"] and watts < bounds["power_w"]
            and rate >= .95 * f * 2.04}


def _covered(point, proven, boundary, min_mv):
    if point in proven:
        return True
    if point.frequency_mhz >= boundary:
        return False
    # Moving a measured +5 mV preparation earlier may create a new
    # intermediate pair. Require a qualified higher load at the same
    # voltage as well as a lower-voltage starting clock in that range.
    f, v = point.frequency_mhz, point.voltage_mv
    return (v >= min_mv
            and any(p.voltage_mv == v and f < p.frequency_mhz <= min(boundary, f + 125) for p in proven)
            and any(f - 25 < p.frequency_mhz <= f and v - 10 <= p.voltage_mv <= v for p in proven))


def _fresh_boot(trace, info, now):
    seconds = now - trace.last.at
    return (0 <= seconds <= 7 * 86400 and _positive(info.get("uptimeSeconds"))
            and abs(info["uptimeSeconds"] - trace.last.uptime - seconds) <= 5
            and _counter(info.get("sharesAccepted")) and info["sharesAccepted"] >= trace.last.accepted
            and _counter(info.get("sharesRejected")) and info["sharesRejected"] >= trace.last.rejected)


def choose_path(trace, *, history, profiles, info, now, policy, limits):
    """Pick a reachable same-boot Active baseline, never a post-fault restore."""
    _require(_fresh_boot(trace, info, now), "ramp evidence is stale or from a different boot")
    _require(history.db and not history.error and profiles.get("enabled")
             and not profiles.get("persistence_warning"), "qualified history unavailable")
    _require(not history.db.execute("""
        SELECT 1 FROM events WHERE at >= ? AND kind IN
        ('unexpected_reboot','planned_restart','derate','current_trip','emergency_pause','pause_verified',
         'cooling_warning','current_warning','share_counter_reset','limits_updated','recovery',
         'rollback_pending','clock_discontinuity') LIMIT 1
    """, (trace.first.at,)).fetchone(), "later event invalidated the measured path")
    _require(not history.db.execute("SELECT 1 FROM tuning_notes WHERE at>=? AND kind='ramp_failed' LIMIT 1",
                                    (trace.first.at,)).fetchone(), "previous rapid attempt failed")
    proven = _proven_points(history, now, limits)
    tiers = {OperatingPoint(**p["point"]) for p in profiles.get("profiles", [])
             if p["tier"]["name"] in {"bronze", "silver", "gold", "platinum"}
             and not p["restart_tests"]["pending"] and not p["recovery_tests"]["pending"]
             and p["tier"]["best_seconds"] >= 1800}
    last = None
    for index, step in enumerate(trace.steps[1:], 1):
        if not _covered(step.point, proven, policy["boundary"], policy["min_mv"]):
            break
        if (step.point in tiers and step.point.frequency_mhz >= policy["boundary"]
                and proven[step.point] >= 3 and step.ghs >= 2000):
            last = index
    _require(last is not None, NO_ROUTE)
    return trace.steps[:last + 1]


def below_return_stops(amps, watts, limits):
    """A return keeps this distance from the ordinary current warning and power budget."""
    return amps < limits["current_a"] * .94 and watts < limits["power_w"] * .95


def _room(history, now, boundary):
    """Intake air over the last steady minutes, on a scale that is only good for differences.

    Full windows are not enough. None is saved while the current is close to its
    warning, which is where a tuned miner spends most of its time. The minute
    record has no such gap. Against 322 windows the typical difference was 0.03 C.
    """
    air = []
    for (payload,) in history.db.execute(
            "SELECT payload FROM minutes WHERE minute BETWEEN ? AND ? ORDER BY minute DESC",
            (now - ROOM_AGE_SECONDS, now)):
        row = json.loads(payload)
        steady = sum(seconds for key, seconds in row.items()
                     if key.startswith("point_") and int(key[6:].split("/")[0]) >= boundary)
        if min(steady, row.get("asic_c_seconds", 0), row.get("watts_seconds", 0)) < 59:
            continue
        air.append(row["asic_c"] / row["asic_c_seconds"] - CHIP_C_PER_W * row["watts"] / row["watts_seconds"])
        if len(air) == ROOM_MINUTES:
            return median(air)
    return None


def _return_history(history, now, limits, boundary):
    """Qualified windows for this exact setup, with room below every ramp stop.

    Judge current and power by the latest windows. One warm evening would
    otherwise bar a setting for two weeks. Correct them for a room that has
    warmed or cooled since. The highest readings still bound each step, and a
    live reading at a ramp stop still ends the return.
    """
    rows = history.db.execute("""
        SELECT freq, volt, COUNT(*), SUM(at >= ?), MAX(at), MAX(peak), MAX(watts), MAX(asic), MAX(vr), AVG(ghs)
        FROM windows WHERE context=? AND at BETWEEN ? AND ? GROUP BY freq, volt
    """, (now - TARGET_DAYS * 86400, history.context, now - ROUTE_DAYS * 86400, now)).fetchall()
    room = _room(history, now, boundary)
    latest = {}
    for f, v, peak, power, asic in history.db.execute(
            "SELECT freq, volt, peak, watts, asic FROM windows WHERE context=? AND at BETWEEN ? AND ? ORDER BY at DESC",
            (history.context, now - ROUTE_DAYS * 86400, now)):
        loads = latest.setdefault((f, v), [])
        if len(loads) < LATEST_LOAD_WINDOWS:
            if room is not None and f >= boundary and all(map(_positive, (peak, power, asic))):
                change = max(-ROOM_CHANGE_C, min(ROOM_CHANGE_C, room - (asic - CHIP_C_PER_W * power)))
                peak, power = peak + ROOM_A_PER_C * change, power + ROOM_W_PER_C * change
            loads.append((peak, power))
    found = {}
    for f, v, count, recent, last, amps, watts, asic, vr, rate in rows:
        if (all(map(_positive, (f, v, amps, watts, asic, vr, rate))) and rate >= .95 * f * 2.04
                and all(_positive(peak) and _positive(power) and below_return_stops(peak, power, limits)
                        for peak, power in latest[f, v])
                and asic < limits["asic_c"] - 6 and vr < limits["vr_c"] - 10
                and f <= limits["frequency_mhz"] and v <= limits["voltage_mv"]):
            found[OperatingPoint(f, v)] = dict(recent=recent or 0, last=last, amps=amps, watts=watts,
                                               asic=asic, vr=vr, ghs=rate)
    # A step that ended an earlier ramp needs fresh full windows or a day to pass.
    # One full window answers a short sample that can fail by chance.
    barred = set()
    for f, v, at, details in history.db.execute(
            "SELECT freq, volt, at, details FROM tuning_notes WHERE kind='ramp_failed' AND at>=?",
            (now - FAILED_STEP_SECONDS,)).fetchall():
        needed = 1 if json.loads(details or "{}").get("reason") in CHANCE_FAILURES else 3
        fresh = history.db.execute("SELECT COUNT(*) FROM windows WHERE context=? AND freq=? AND volt=? AND at>?",
                                   (history.context, f, v, at)).fetchone()[0]
        if fresh < needed and f is not None:
            barred.add(OperatingPoint(f, v))
            found.pop(OperatingPoint(f, v), None)
    return found, barred


def _route_load(point, found, barred, bounds):
    """Measured load for a route point, or None if this board has not covered it.

    Below the tuning range an ordinary climb raises voltage and then the clock
    without a window in between. Use the next higher proven clock at that
    voltage, which carries more load than the point itself.
    """
    if point in barred:
        return None
    if point in found:
        return found[point]
    # Between two proven voltages at one clock, load is below the higher one
    # and timing margin is above the lower one.
    same = [p for p in found if p.frequency_mhz == point.frequency_mhz
            and abs(p.voltage_mv - point.voltage_mv) <= 10]
    above = [p for p in same if p.voltage_mv > point.voltage_mv]
    if above and len(above) < len(same):
        return found[min(above, key=lambda p: p.voltage_mv)]
    if not _covered(point, found, bounds["boundary"], bounds["min_mv"]):
        return None
    higher = [p for p in found if p.voltage_mv == point.voltage_mv
              and point.frequency_mhz < p.frequency_mhz <= bounds["boundary"]]
    return found[min(higher, key=lambda p: p.frequency_mhz)]


def proven_route(start, found, targets, errors, *, bounds, error_limit, allowed, barred=frozenset()):
    """Rank proven routes by work during the climb and the rest of the first hour.

    Price a risky transition as extra dwells at the slower of the two
    rates. Mining continues while the clock is held. A covered point can
    borrow load evidence but never gets credit for a higher clock's work.
    """
    def rate(point):
        load = _route_load(point, found, barred, bounds)
        nominal = point.frequency_mhz * 2.04
        return min(nominal, load["ghs"]) if load else .95 * nominal

    def penalty(point):
        error = errors.get(point)
        if error is None or error <= .25 * error_limit:
            return 0
        return 2 if error <= .4 * error_limit else 9

    def moves(point):
        f, v = point.frequency_mhz, point.voltage_mv
        mv = min(bounds["mv"], 5)
        yield OperatingPoint(f, v + mv)
        if v >= bounds["min_mv"]:
            low = f < bounds["boundary"]
            for df in range(min(bounds["coarse"], 25) if low else min(bounds["fine"], 5), 0, -bounds["fine"]):
                yield OperatingPoint(f + df, v)

    # Price a step against the best reachable work rate, not an unreachable
    # profile. Enumerate the guarded graph once before scoring paths.
    parents = {start: []}
    queue = [start]
    while queue:
        point = queue.pop()
        for target in moves(point):
            if (_route_load(target, found, barred, bounds) is None
                    or not _step_ok(point, target, bounds["boundary"], bounds["coarse"], bounds["fine"], bounds["mv"])
                    or not allowed(point, target)):
                continue
            if target not in parents:
                parents[target] = []
                queue.append(target)
            parents[target].append(point)
    reached = [p for p in targets if p in parents and p.frequency_mhz > start.frequency_mhz]
    _require(reached, NO_ROUTE)
    rates = {p: rate(p) for p in parents}
    ceiling = max(rates[p] for p in reached)
    def transition(q, p):
        shortfall = max(0, ceiling - rates[q])
        exposed = max(shortfall, ceiling - rates[p])
        return shortfall + penalty(p) * exposed

    # Both axes only increase. A topological pass avoids extrapolating work
    # from a fast endpoint back across the time spent at slower settings.
    best = {start: (0.0, 0, None)}
    for p in sorted(parents, key=lambda x: (x.frequency_mhz, x.voltage_mv)):
        if p == start:
            continue
        best[p] = min(
            ((best[q][0] + transition(q, p), best[q][1] + 1, q)
             for q in parents[p]), key=lambda item: item[:2])

    def lost_work(p):
        loss, steps, _ = best[p]
        remaining = max(0, ROUTE_HORIZON_SECONDS - steps * ROUTE_DWELL_SECONDS)
        return (loss * ROUTE_DWELL_SECONDS + (ceiling - rates[p]) * remaining, steps)

    point = min(reached, key=lost_work)
    route = []
    while point is not None:
        route.append(point)
        point = best[point][2]
    return route[::-1]


def step_denial(o, target, *, now, tracker, timing, optimizer, limits, bounds):
    """Run normal load, thermal, forecast, timing and recovery guards on a proposed move."""
    start = o.point
    if (o.window_kind != "rapid_ramp" or not o.asic_telemetry_complete
            or not _step_ok(start, target, bounds["boundary"], bounds["coarse"], bounds["fine"], bounds["mv"])
            or target.frequency_mhz > min(limits["frequency_mhz"], tracker.runtime_max_frequency)
            or target.voltage_mv > limits["voltage_mv"]):
        return "Outside active ramp bounds"
    check = optimizer.ramp_preflight(o)
    if not check["eligible"]:
        return "Load checks failed: " + ", ".join(check["failed_gates"])
    budget = limits["power_w"]
    if start.voltage_mv >= bounds["min_mv"]:
        if not restore_step_allowed(o, target, timing=timing, tracker=tracker, failed=None, now=now,
                                    trial_w=budget, forecast=optimizer.current_forecast):
            return "Timing, recovery or projected load veto"
    else:
        # The configured safe pair can start below the search voltage.
        # Only prepare voltage there. Enforce every learned floor and cooldown.
        if (start.frequency_mhz != bounds["safe"].frequency_mhz
                or target.frequency_mhz != start.frequency_mhz or target.voltage_mv > bounds["min_mv"]
                or not timing.voltage_safety(o, target.voltage_mv)["eligible"]):
            return "Voltage preparation unavailable"
        state = dict(learned_floors=timing.learned_floors, episode_cooldowns=timing.episode_cooldowns,
                     rejected_pairs=timing.rejected_pairs)
        for mv in range(start.voltage_mv + 1, target.voltage_mv + 1):
            p = OperatingPoint(start.frequency_mhz, mv)
            if (not timing.saved_point_allowed(state, p, now)
                    or not tracker.authorize_candidate(p.frequency_mhz, mv,
                        current_frequency_mhz=start.frequency_mhz, current_voltage_mv=start.voltage_mv,
                        source="rapid_ramp", now=now).allowed):
                return "Voltage preparation blocked"
    return ""


class RapidRamp:
    """One attempt per worker. All actual writes remain in the normal dispatcher."""

    def __init__(self, history, started):
        self.history = history
        self.started = started
        self.meter = MinuteMeter(started)
        self.phase = "idle"
        self.reason = ""
        self.path = ()
        self.index = 0
        self.samples = []
        self.previous = None
        self.requested_at = None
        self.pending = False
        self.baseline = None
        self.first_move = None
        self.proven = False
        self.interrupted = False
        self.failed_step = None

    @property
    def active(self):
        return self.phase in ("startup", "ramping", "confirming")

    @property
    def status(self):
        return dict(phase=self.phase, reason=self.reason,
                    target=self.path[-1].point.as_dict() if self.path else None,
                    steps=self.index, total_steps=max(0, len(self.path) - 1),
                    started_at=self.started, first_move_at=self.first_move,
                    minutes=dict(self.meter.minutes))

    def stop(self, reason, *, failed=True):
        if not self.active:
            return
        if self.proven and reason in NETWORK_INTERRUPTIONS:
            # Losing the network says nothing about the setting. Plan again
            # from wherever the miner is once it is healthy.
            failed, self.interrupted = False, True
        elif self.proven and failed and reason in CHANCE_FAILURES:
            self.failed_step = self.path[self.index].point
        self.phase = "fallback" if failed else "cancelled"
        self.reason = reason
        self.samples.clear()
        self.meter.reset()
        if self.history is not None:
            self.history.note(time.time(), "ramp_failed" if failed else "ramp_cancelled",
                              self.path[self.index].point if self.path else None,
                              reason=reason, step=self.index)

    def arm(self, path, *, now, info, profiles, bounds, limits):
        """Load operator measurements only. A missing file means ordinary startup."""
        try:
            if not path.is_file():
                return
            _require(not path.is_symlink(), "invalid ramp trace path")
            _require(path.stat().st_size <= 2_000_000, "oversized ramp trace")
            source = json.loads(path.read_bytes())
            _require(source["version"] == 1 and source["context"] == self.history.context,
                     "probe context changed")
            trace = MeasuredPath.parse(source["readings"], **bounds, limits=limits)
            self.bounds = bounds
            self.path = choose_path(trace, history=self.history, profiles=profiles(), info=info,
                                    now=now, policy=bounds, limits=limits)
            self.phase, self.reason = "startup", "Waiting for healthy startup"
            self.history.note(now, "ramp_armed", self.path[-1].point, length=len(self.path) - 1)
        except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, AttributeError,
                KeyError, IndexError, RecursionError) as exc:
            self.phase = "unavailable"
            self.reason = str(exc) if type(exc) is ValueError else "Invalid or unavailable ramp evidence"

    def arm_proven(self, start, *, now, info, profiles, bounds, limits, allowed):
        """Return after a pool loss or controller restart using many qualified windows.

        Unlike a supervised trace this needs no single recording. Each setting
        on the route has already passed full windows on this board and setup.
        The same measured checks run before every move.
        """
        try:
            _require(self.history is not None and self.history.db and not self.history.error,
                     "qualified history unavailable")
            _require(profiles.get("enabled") and not profiles.get("persistence_warning"),
                     "qualified history unavailable")
            _require((info.get("uptimeSeconds") or 0) >= 600, "miner restarted recently")
            _require(not self.history.db.execute("""
                SELECT 1 FROM events e WHERE at >= ? AND (kind IN
                ('unexpected_reboot','current_trip','emergency_pause','pause_verified','recovery')
                OR kind='derate' AND COALESCE(freq, 0) < ? AND NOT EXISTS (SELECT 1 FROM events p WHERE p.kind IN
                   ('pool_disconnected','pool_reconnected') AND ABS(p.at - e.at) <= 180)) LIMIT 1
            """, (now - 86400, bounds["boundary"])).fetchone(), "recent protective event")
            # Only the load guard's own small clock step stays inside the tuning range.
            # Faults, hard limits and rapid heating drop to the recovery pair and are
            # blocked above. Full windows record peaks below the warning, so three of
            # them near that clock show the step was enough. Every target still needs
            # its own wider load margin.
            _require(not self.history.db.execute("""
                SELECT 1 FROM events e WHERE at >= ? AND (kind='current_warning'
                OR kind='derate' AND freq >= ? AND NOT EXISTS (SELECT 1 FROM events p WHERE p.kind IN
                   ('pool_disconnected','pool_reconnected') AND ABS(p.at - e.at) <= 180))
                AND (SELECT COUNT(*) FROM windows w WHERE w.context=? AND w.at > e.at AND w.at <= ?
                 AND w.freq >= e.freq - 50 AND w.asic < ? AND w.vr < ?) < 3 LIMIT 1
            """, (now - 86400, bounds["boundary"], self.history.context, now,
                  limits["asic_c"] - 6, limits["vr_c"] - 10)).fetchone(), "unanswered load cut")
            _require(not self.history.unanswered_cooling_warning(now - 86400, now, limits),
                     "unanswered cooling warning")
            found, barred = _return_history(self.history, now, limits, bounds["boundary"])
            targets, errors = [], {}
            for p in profiles.get("profiles", []):
                point = OperatingPoint(**p["point"])
                error = (p.get("performance") or {}).get("error_pct_p50")
                if type(error) in (int, float):
                    errors[point] = error
                # The optimizer has compared and confirmed this pair, but the search
                # moved on before 30 unbroken minutes. Ask for more windows instead.
                tiered = (p["tier"]["name"] in {"bronze", "silver", "gold", "platinum"}
                          and p["tier"]["best_seconds"] >= 1800)
                needed = 3 if tiered else QUALIFIED_TARGET_WINDOWS
                if ((tiered or p.get("level") == "optimizer_qualified" and not (p.get("failures") or {}).get("count"))
                        and not p["restart_tests"]["pending"] and not p["recovery_tests"]["pending"]
                        and point.frequency_mhz >= bounds["boundary"] and point in found
                        and found[point]["recent"] >= needed and found[point]["ghs"] >= 2000):
                    targets.append(point)
            _require(targets, "no recent qualified baseline")
            route = proven_route(start, found, targets, errors, bounds=bounds,
                                 error_limit=limits["error_pct"], allowed=allowed, barred=barred)
            _require(2 <= len(route) <= 200, NO_ROUTE)
            loads = [_route_load(p, found, barred, bounds) for p in route]
            loads[0] = loads[0] or loads[1]
            self.bounds = bounds
            self.path = tuple(Step(p, ROUTE_DWELL_SECONDS, load["amps"], load["watts"], load["asic"], load["vr"],
                                   errors.get(p, 0.0), load["ghs"]) for p, load in zip(route, loads))
            self.proven = True
            self.phase, self.reason = "startup", "Waiting for healthy startup"
            self.history.note(now, "ramp_armed", self.path[-1].point, length=len(self.path) - 1)
        except (sqlite3.Error, ValueError, TypeError, OverflowError, AttributeError, KeyError, IndexError) as exc:
            self.phase = "unavailable"
            self.reason = str(exc) if type(exc) is ValueError else "Invalid or unavailable ramp evidence"

    def sent(self, point, when):
        """Advance only after positive acknowledgement. Block until measured readback."""
        if (not self.active or self.pending or self.index + 1 >= len(self.path)
                or self.path[self.index + 1].point != point):
            self.stop("Unexpected request")
            return
        self.index += 1
        self.pending = True
        self.requested_at = when
        self.first_move = self.first_move or when
        self.reason = "Waiting for measured motion"
        self.baseline = self.previous
        self.samples.clear()
        self.meter.reset()

    def verified(self, point):
        if self.active and self.pending and self.path[self.index].point == point:
            self.pending = False
            if self.index == len(self.path) - 1:
                self.phase = "confirming"
        elif self.active:
            self.stop("Readback was for another setting")

    def observe(self, sample, *, nominal, limits, min_mv):
        """Return a proposal only. No short sample is sent to the optimizer or tier ledger."""
        if not self.active or self.pending:
            return None
        step = self.path[self.index]
        # The first reading after a move also spans the readback, so a normal one
        # is already more than 7 s old. follows() still limits it to 12 s.
        moved = self.previous and self.previous.point != step.point
        if (not sample or sample.point != step.point or not _positive(nominal)
                or self.previous and (not sample.follows(self.previous)
                                      or not moved and sample.at - self.previous.at > 8)):
            return self.stop("Sample gap, setting change, reboot or share error")
        if not self.history.db or self.history.error:
            return self.stop("History unavailable")
        if (sample.at - self.started > ROUTE_HORIZON_SECONDS or sample.at < self.started
                or not below_return_stops(sample.amps, sample.watts, limits)
                or sample.amps >= step.peak_a + 1.5 or sample.watts >= step.peak_w + 3
                or sample.vin < limits["input_mv"] + 50
                or sample.asic >= min(limits["asic_c"] - 6, step.asic + 6)
                or sample.vr >= min(limits["vr_c"] - 10, step.vr + 10)
                or sample.ghs < nominal * .5 or min(sample.domains) < max(sample.domains) * .4):
            return self.stop("Outside the measured work or load range")
        if self.phase == "startup":
            self.phase = "ramping"
            self.requested_at = sample.at
            self.baseline = sample
        self.previous = sample
        self.samples.append(sample)
        rows = self.samples
        elapsed = sample.at - self.requested_at
        error_limit = limits["error_pct"]
        # Only a measured voltage correction at the recovery clock can wait
        # out marginal errors. Never extend the grace on a new warning.
        point = step.point
        target = self.path[self.index + 1].point if self.index + 1 < len(self.path) else None
        preparing = (target is not None
                     and point.frequency_mhz == target.frequency_mhz == self.path[0].point.frequency_mhz
                     and point.voltage_mv < target.voltage_mv <= min_mv
                     and target.voltage_mv - point.voltage_mv <= 5)
        grace = (preparing and elapsed < PREPARATION_GRACE_SECONDS
                 and max(x.error for x in rows) <= min(2.0, 2 * error_limit))
        if not grace and len(rows) >= 3 and min(x.error for x in rows[-3:]) > error_limit:
            return self.stop("Persistent hardware errors")
        for goal in self.meter.add(sample, error_limit):
            result = self.meter.minutes[goal]
            self.history.note(sample.at, "ramp_minute", sample.point, target_ghs=goal,
                              seconds=result["elapsed_seconds"], ghs=result["ghs"],
                              firmware_ghs=result["firmware_ghs"], accepted=result["accepted"])
        self.reason = ("Holding clock for voltage preparation errors to settle"
                       if grace and sample.error > error_limit else "Checking measured work")
        if len(rows) < 4:
            return None
        error = mean(x.error for x in rows)
        work = mean(x.ghs for x in rows)
        balance = _balance(rows)
        recent = max(x.error for x in rows[-2:])
        if work < nominal * .8 or balance < .55:
            return self.stop("Impaired hashrate, domains or error rate")
        if error > error_limit or recent > error_limit:
            if grace:
                self.reason = "Holding clock for voltage preparation errors to settle"
                return None
            if error > error_limit and (elapsed >= 24 or recent > error_limit):
                return self.stop("Impaired hashrate, domains or error rate")
        error_cap = error_limit if preparing else error_limit * .5
        # A slow response can extend the dwell. Extra headroom can never
        # increase the measured step or reduce a hard limit.
        dwell = step.seconds
        if error > .8 * error_cap or balance < .85:
            dwell = max(18, dwell)
        if elapsed > max(50, dwell + 35):
            return self.stop("Work did not settle before the deadline")
        if (elapsed < dwell or error > error_cap or recent > error_limit
                or sample.accepted <= self.baseline.accepted or work < nominal * .95 or balance < .8):
            return None
        if self.index == len(self.path) - 1:
            self.phase, self.reason = "completed", "Measured path complete. Collecting a fresh baseline"
            self.history.note(sample.at, "ramp_complete", sample.point,
                              seconds=round(sample.at - self.started, 2), steps=self.index)
            return None
        return self.path[self.index + 1].point
