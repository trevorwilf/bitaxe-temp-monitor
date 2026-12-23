"""Record natural recovery ramps and offer one independently checked move.

The journal has no device interface. One device owns each database. An
incomplete attempt is a failure barrier until every step and endpoint pass.
"""
import hashlib
import json
import math
import sqlite3
from dataclasses import asdict

from hypertune import OperatingPoint
from performance import MAX_POLL_GAP, _rolling_hours, number, pool_disconnected
from recovery_planner import Context, Episode, Goal, Replay, Step, plan_recovery
from safety_governor import projected_power_w


def previous_hour(db, now):
    """Use the most recent complete hour ending within 30 minutes before the incident."""
    if db is None:
        return None
    rows = {t: json.loads(data) for t, data in db.execute(
        "SELECT minute,payload FROM minutes WHERE minute BETWEEN ? AND ?",
        (now - 5460, now - 60))}
    h = _rolling_hours(rows, now).get("current")
    return h if h and 0 <= now - h["end"] <= 1800 else None


def setup_key(history_context, settings):
    policy = {k: settings[k] for k in settings if k.startswith(
        ("hypertune_", "recovery_", "hardened_profile_", "regulator_current_"))
        or k in {"frequency_step", "voltage_step", "autotune_settle_time", "refresh_interval"}}
    return hashlib.sha256(json.dumps([history_context, policy], sort_keys=True,
                                     allow_nan=False).encode()).hexdigest()


def interval_allowed(start, end, timing, tracker, failed, now):
    """A longer move cannot jump a protected frequency or voltage."""
    df, dv = end.frequency_mhz - start.frequency_mhz, end.voltage_mv - start.voltage_mv
    if df < 0 or dv < 0 or bool(df) == bool(dv) or df > 100 or dv > 100:
        return False
    if df and not timing.bridge_clear(start, df, now):
        return False
    for offset in range(1, max(df, dv) + 1):
        point = OperatingPoint(start.frequency_mhz + (offset if df else 0),
                               start.voltage_mv + (offset if dv else 0))
        if point == failed or not timing.resume_allowed(point, now):
            return False
        if not tracker.authorize_candidate(point.frequency_mhz, point.voltage_mv,
                current_frequency_mhz=start.frequency_mhz, current_voltage_mv=start.voltage_mv,
                now=now, source="optimizer").allowed:
            return False
    return True


def restore_step_allowed(o, point, *, timing, tracker, failed, now, trial_w, forecast):
    """Also screen the ordinary upward step if no matching route remains."""
    start = o.point
    if point.frequency_mhz <= start.frequency_mhz and point.voltage_mv <= start.voltage_mv:
        return True
    if not interval_allowed(start, point, timing, tracker, failed, now):
        return False
    if point.voltage_mv > start.voltage_mv and not timing.voltage_safety(o, point.voltage_mv)["eligible"]:
        return False
    watts = projected_power_w(o.peak_power_w, start.frequency_mhz, start.voltage_mv,
                              point.frequency_mhz, point.voltage_mv, o.power_slope_w_per_min)
    if number(watts) is None or not 0 < watts < trial_w:
        return False
    if tracker.output_current_policy:
        amps = forecast.for_window(o, point.frequency_mhz, point.voltage_mv)
        if number(amps) is None or not 0 < amps < tracker.output_current_policy.warning_a:
            return False
    return True


class RecoveryRoutes:
    def __init__(self, history):
        self.history = history
        self.request_id = self.context = self.target = self.pending = None
        self.reference = self.boot_time = self.last = None
        self.visited, self.steps = [], []
        self.status = {"action": "idle"}
        self.goal = Goal.RESUME_TUNING
        self.disabled = False

    def arm(self, request, event, now):
        if self.disabled or self.history.db is None:
            return
        if self.context:
            self.finish(now, False, "another interruption")
        self.__init__(self.history)
        self.request_id = request["request_id"]
        self.event = event
        self.failed = OperatingPoint(**request["failed_point"])
        try:
            db = self.history.db
            db.execute("""CREATE TABLE IF NOT EXISTS recovery_routes (
                id TEXT PRIMARY KEY, boot REAL, ended REAL, context TEXT,
                verified INTEGER, payload TEXT)""")
            db.execute("CREATE INDEX IF NOT EXISTS routes_by_setup ON recovery_routes(context,ended)")
            # History is operational evidence, never crash-containment state.
            self.reference = previous_hour(db, now)
            self.status = {"action": "waiting", "reason": "startup and commissioning checks pending"}
        except (sqlite3.Error, TypeError, ValueError, KeyError):
            self.unavailable()

    def unavailable(self):
        self.disabled = True
        self.request_id = self.pending = self.context = self.target = None
        self.status = {"action": "ordinary_recovery", "reason": "route evidence unavailable"}

    def _save(self, now, verified):
        payload = json.dumps({"start": self.visited[0].as_dict(),
                              "steps": [asdict(s) for s in self.steps]}, allow_nan=False)
        self.history.db.execute("INSERT OR REPLACE INTO recovery_routes VALUES (?,?,?,?,?,?)",
            (self.request_id, self.boot_time, now, json.dumps(asdict(self.context), sort_keys=True),
             int(verified), payload))

    def finish(self, now, verified, reason, *, ordinary=False):
        if not self.request_id:
            return
        verified = bool(verified and self.steps and self.pending is None)
        if self.context and self.history.db is not None:
            try:
                self._save(now, verified)
            except (sqlite3.Error, ValueError, TypeError):
                self.unavailable()
                return
        event = ("ordinary_ramp" if ordinary else "route_verified") if verified else "route_interrupted"
        self.history.note(now, event,
                          self.visited[-1] if self.visited else None, steps=len(self.steps), reason=reason)
        self.status = {"action": "verified" if verified and not ordinary else "ordinary_recovery", "reason": reason,
                       "steps": len(self.steps)}
        self.request_id = self.pending = self.context = self.target = None

    def _episodes(self):
        rows = self.history.db.execute(
            "SELECT boot,ended,verified,payload FROM recovery_routes WHERE context=? AND id<>? "
            "ORDER BY ended DESC LIMIT 128",
            (json.dumps(asdict(self.context), sort_keys=True), self.request_id))
        boots = [self.boot_time]
        for boot, ended, verified, payload in rows:
            # Collapse small variations in the boot epoch from uptime sampling.
            key = next((b for b in boots if abs(b - boot) <= 30), boot)
            boots.append(key)
            saved = json.loads(payload)
            yield Episode(self.context, str(key), ended, OperatingPoint(**saved["start"]),
                          tuple(Step(OperatingPoint(**s["point"]), s["seconds"], s["useful_gh"],
                                     s["peak_w"]) for s in saved["steps"]), verified == 1)

    def requested(self, now, point, dispatched):
        if not self.context:
            return
        last = self.visited[-1]
        df, dv = point.frequency_mhz - last.frequency_mhz, point.voltage_mv - last.voltage_mv
        if (not dispatched or self.pending or df < 0 or dv < 0 or bool(df) == bool(dv)
                or point == self.failed or not self.last or now < self.last[0]
                or now - self.last[0] > MAX_POLL_GAP):
            self.finish(now, False, "rollback or unverified change")
            return
        self.pending = point
        self.readback = False
        self.start_time = now
        self.work, self.peak = 0.0, self.last[2]
        self.last = (now, *self.last[1:])

    def verified(self, point):
        if self.pending == point:
            self.readback = True

    def poll(self, now, info):
        if not self.context:
            return
        if not isinstance(info, dict):
            self.finish(now, False, "missing telemetry")
            return
        uptime, ghs, watts, accepted, rejected = (number(info.get(k)) for k in
            ("uptimeSeconds", "hashRate", "power", "sharesAccepted", "sharesRejected"))
        if (None in (uptime, ghs, watts, accepted, rejected) or min(uptime, ghs, watts) <= 0
                or min(accepted, rejected) < 0 or not accepted.is_integer() or not rejected.is_integer()
                or abs(now - uptime - self.boot_time) > MAX_POLL_GAP or pool_disconnected(info)
                or info.get("miningPaused") in (True, 1, "1", "true")):
            self.finish(now, False, "unverified coverage or boot")
            return
        if self.last:
            at, previous, peak, count, rejects = self.last
            if not 0 < now - at <= MAX_POLL_GAP or accepted < count or rejected != rejects:
                self.finish(now, False, "gap, rejected work or counter reset")
                return
            if self.pending:
                self.work += previous * (now - at)
                self.peak = max(self.peak, watts)
        self.last = now, ghs, watts, accepted, rejected

    def window(self, now, info, o, request, *, ready, registry, tracker, timing, settings,
               step_mhz, step_mv, max_mv, trial_w, outdoor, cap, forecast, confirmed_anchor=False):
        """Replan on a complete verified window. Only the next point can be proposed."""
        if not self.request_id:
            return None
        if not request or request.get("request_id") != self.request_id:
            self.finish(now, False, "restoration request changed")
            return None
        completed = request["status"] == "completed"
        if request["status"] == "cancelled" or (completed and (
                not ready or not self.context or self.pending is not None
                or (request.get("target") or {}).get("point") != o.point.as_dict()
                or (self.target is not None and self.target != o.point))):
            self.finish(now, False, "cancelled or unverified endpoint")
            return None
        if not ready:
            if self.context:
                self.finish(now, False, "health checks interrupted")
            return None
        if not self.history.db or number(outdoor) is None or number(info.get("uptimeSeconds")) is None:
            self.finish(now, False, "missing environment or boot evidence")
            return None
        try:
            context = Context(registry.device_id, registry.context_id, setup_key(self.history.context, settings),
                              str(math.floor(outdoor / 5)), self.event)
            if not self.context:
                if o.point == self.failed:
                    self.finish(now, False, "failed starting point")
                    return None
                self.context = context
                self.goal = (Goal.RESUME_TUNING if settings.get("hypertune_recovery_resume_tuning", True)
                             else Goal.RESTORE)
                self.boot_time = now - number(info["uptimeSeconds"])
                self.visited = [o.point]
                self._save(now, False)
                self.poll(now, info)
                if not self.context:
                    return None
            elif context != self.context or o.point == self.failed:
                self.finish(now, False, "context or failed point changed")
                return None
            if self.pending:
                if (not self.readback or o.point != self.pending or self.peak >= trial_w
                        or now <= self.start_time or self.last[0] != now):
                    self.finish(now, False, "step lacked verified readback or headroom")
                    return None
                self.steps.append(Step(o.point, now - self.start_time, self.work, self.peak))
                self.visited.append(o.point)
                self.pending = None
                self._save(now, False)
                self.history.note(now, "route_step", o.point, seconds=round(now - self.start_time, 3),
                                  useful_gh=round(self.work, 2), peak_w=self.peak)
            if o.point != self.visited[-1] or len(self.steps) > 256:
                self.finish(now, False, "sequence changed")
                return None
            if completed:
                self.finish(now, True, "restore and recovery soak verified")
                return None
            if (request["status"] == "waiting_for_candidate" and not request.get("target")
                    and self.steps and confirmed_anchor):
                # This is evidence of the climb only. Registry eligibility
                # remains independent of every observation in this journal.
                self.finish(now, True, "ordinary ramp to stable baseline", ordinary=True)
                return None
            if request["status"] == "soaking":
                self.status = {**self.status, "action": "soaking", "reason": "verifying sustained output",
                               "steps": len(self.steps)}
                return None
            if request["status"] == "ramping" and not self.target:
                return None  # The regular restore owns this ramp.
            state = Replay(context, str(self.boot_time), now, outdoor,
                           (self.reference or {}).get("useful_ghs"), tuple(self.visited), int(max_mv),
                           int(step_mhz), int(step_mv), trial_w, o.peak_power_w, o.power_slope_w_per_min,
                           ready, self.failed)

            def permits(a, b):
                if b.frequency_mhz > cap:
                    return False
                if a != o.point:
                    return interval_allowed(a, b, timing, tracker, self.failed, now)
                return restore_step_allowed(o, b, timing=timing, tracker=tracker, failed=self.failed,
                                            now=now, trial_w=trial_w, forecast=forecast)

            plan = plan_recovery(self.goal, state, self._episodes(), registry=registry, tracker=tracker,
                                 permits=permits, continuing_target=self.target)
            self.status = dict(action=plan.action, reason=plan.reason, goal=self.goal.value,
                               steps=len(self.steps), boots=plan.boots, reference_ghs=state.previous_sustained_ghs,
                               floor_ghs=plan.floor_ghs, seconds=plan.ramp_seconds, lost_gh=plan.lost_gh,
                               soak_seconds=plan.soak_seconds)
            if plan.route:
                self.target = plan.route[-1]
                self.status["target"] = self.target.as_dict()
                return plan
            self.target = None
            return plan
        except (sqlite3.Error, TypeError, ValueError, KeyError, OverflowError, AttributeError):
            self.unavailable()
            return None
