"""Worker-side state for operator-requested maintenance. No device I/O."""
import ast
import hashlib
import threading
import time
import uuid
from functools import lru_cache
from pathlib import Path

# Compare the installed and replacement checkers without importing a second
# controller or disclosing telemetry and settings to the deploy command.
CHECKERS = {
    "autotune.py": ("_validated_checkpoint", "_checkpoint_power_limit_w", "_exploration_budget",
                    "_get_first_float", "_upward_write_denial", "_setting_matches",
                    "_validate_commission_receipt", "bind_history_settings", "history_context"),
    "hypertune.py": ("MEASUREMENT_CRITERIA_VERSION",),
    "recovery.py": ("evaluate_recovery_health", "authorize_candidate", "input_voltage_mv"),
    "timing_margin.py": ("resume_allowed", "minimum_voltage_for_frequency"),
    "capabilities.py": ("GAMMA_REFERENCE_W", "GAMMA_EXTENDED_W", "supports_extended_limits",
                        "assess_output_current", "capability_context", "output_current_amps",
                        "resolve_output_current_policy", "clock_matches"),
    "performance.py": ("pool_disconnected",),
    "safety_governor.py": ("power_fractions", "high_fan_duty"),
}
MAX_AGE = 12


class PowerOffPlan:
    """One worker, one observed outage and one verified low-setting boot.

    Only the worker advances the plan. Cancellation detaches it from the
    controller. Losing the worker also loses the intent.
    """
    def __init__(self, now):
        self.deadline = now + 900
        self.parked = None
        self.offline = None
        self.blocked = False
        self.pending = False
        self.clear("Waiting for a healthy baseline before reducing load")

    def clear(self, reason):
        self.reason = reason
        self.first = self.last = None
        self.ready_until = 0

    def invalidate(self, reason):
        self.blocked = True
        self.clear(reason)

    def begin_poll(self, now):
        if self.blocked or self.offline is not None:
            return
        if now >= self.deadline:
            self.invalidate("Preparation expired. Resume comparisons before trying again.")
        elif self.pending or self.last and not 0 < now - self.last.at <= MAX_AGE:
            self.clear("Waiting for uninterrupted readings at the recovery setting")
        self.pending = True

    def verify(self, reading):
        self.pending = False
        if self.blocked or self.parked is None:
            return
        if not reading or reading.point != self.parked or reading.uptime < 60:
            self.clear("Waiting for recovery settings, uptime and share counters")
            return
        if self.last and not reading.follows(self.last):
            self.clear("Waiting for continuous accepted work")
        self.first = self.first or reading
        self.last = reading
        self.reason = "Checking the recovery setting and accepted work for 30 seconds"
        if reading.at - self.first.at >= 30 and reading.accepted > self.first.accepted:
            self.ready_until = min(reading.at + MAX_AGE, self.deadline)

    def lost_contact(self, now):
        if self.offline is not None or self.blocked:
            return
        if self.last and self.last.at < now < self.ready_until:
            self.offline = now
            self.clear("Contact lost. Waiting up to 30 minutes for a power-on reset.")
        else:
            self.invalidate("Lost contact before preparation was verified")

    def matches_boot(self, now, uptime, reset_reason):
        return (not self.blocked and self.offline is not None and 0 < now - self.offline <= 1800
                and uptime is not None and 0 <= uptime <= min(90, now - self.offline + MAX_AGE)
                and reset_reason == "Reset due to power-on event")

    def status(self):
        now = time.time()
        last, deadline = self.last, self.ready_until
        return dict(ready=bool(last and last.at <= now < deadline and not self.pending and not self.blocked),
                    valid_until=deadline, reason=self.reason,
                    point=self.parked.as_dict() if self.parked else None)


@lru_cache(maxsize=1)
def validator_id():
    digest = hashlib.sha256()
    for filename, names in CHECKERS.items():
        source = Path(__file__).with_name(filename).read_text(encoding="utf-8-sig")
        lines = source.splitlines(keepends=True)
        checks = {}
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.FunctionDef):
                checks.setdefault(node.name, []).append(node)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in names:
                        checks.setdefault(target.id, []).append(node)
        for name in names:
            if len(checks.get(name, [])) != 1:
                raise ValueError(f"Cannot identify the {name} handoff check")
            # Hash normalized source, independent of the local Python AST version.
            node = checks[name][0]
            digest.update("".join(lines[node.lineno - 1:node.end_lineno]).encode())
    return digest.hexdigest()


class UpdateHandoff:
    """A readiness result expires unless the original worker keeps validating it."""
    def __init__(self):
        self._lock = threading.RLock()
        self.worker = uuid.uuid4().hex
        try:
            self.validator = validator_id()
        except (OSError, SyntaxError, ValueError):
            self.validator = None
        self.request(False)

    def request(self, enabled):
        with self._lock:
            self.requested = enabled
            self.target = self.tier = None
            self.prepared_at = self.checked_at = self.uptime = self.valid_until = None
            self.poll_pending = False
            self.checks = 0
            self.reason = "Waiting for the tested baseline" if enabled else "Not requested"
            if enabled and not self.validator:
                self.reason = "Cannot identify the installed checkpoint checks"

    def begin_poll(self):
        with self._lock:
            if self.requested:
                if self.poll_pending:
                    self.block("Waiting for uninterrupted healthy telemetry")
                self.poll_pending = True

    def block(self, reason):
        with self._lock:
            if self.requested:
                self.reason = reason
                self.checks = 0
                self.checked_at = self.valid_until = self.uptime = None
                self.poll_pending = False

    def plan(self, current, candidate, *, now, allowed, mhz, mv):
        """Park one axis at a time. A pending trial must have returned first."""
        with self._lock:
            if not self.requested or not self.validator:
                return None
            # Without a reachable tier, the existing same-boot checkpoint
            # remains available at the independently qualified live baseline.
            point = type(current)(**candidate["point"]) if candidate else current
            if self.target and (self.target != point or (not candidate and self.tier != "checkpoint")):
                self.block("The selected setting is no longer available")
                self.prepared_at = self.target = self.tier = None
                return None
            if (point.frequency_mhz > current.frequency_mhz or point.voltage_mv > current.voltage_mv
                    or not allowed(point)):
                self.block("The selected setting is restricted")
                return None
            self.target = point
            self.tier = candidate["tier"]["name"] if candidate else "checkpoint"
            if point == current:
                self.prepared_at = now
                return None
            self.prepared_at = None
            if current.frequency_mhz > point.frequency_mhz:
                step = type(current)(max(point.frequency_mhz, current.frequency_mhz - min(5, mhz)),
                                     current.voltage_mv)
            else:
                step = type(current)(current.frequency_mhz,
                                     max(point.voltage_mv, current.voltage_mv - min(5, mv)))
            if not allowed(step):
                self.block("Intermediate setting is restricted")
                return None
            self.block("Parking at the selected setting")
            return step

    def lighten(self, current, *, allowed, mhz, floor):
        """Step down once when only load keeps a healthy setting from reconnecting."""
        with self._lock:
            if not self.requested or not self.validator:
                return None
            self.target = self.tier = self.prepared_at = None
            step = type(current)(current.frequency_mhz - min(5, mhz), current.voltage_mv)
            if step.frequency_mhz < floor:
                self.block("Load is too high to reconnect at the lowest clock")
                return None
            if not allowed(step):
                self.block("The next lower setting is restricted")
                return None
            self.block("Stepping down until the load is low enough to reconnect")
            return step

    def check(self, point, proof, now, uptime, validate):
        with self._lock:
            if not self.requested or not self.validator:
                return
            if self.target != point or self.prepared_at is None:
                self.block("Waiting for a verified return to the selected setting")
                return
            if not proof or proof.get("at", 0) < self.prepared_at:
                self.block("Collecting three consecutive checkpoint windows")
                return
            verified, reason = validate(proof)
            if verified != point or uptime is None:
                self.block(reason)
                return
            if self.checked_at is not None and (not 0 < now - self.checked_at <= MAX_AGE
                    or uptime <= self.uptime or abs((uptime - self.uptime) - (now - self.checked_at)) > 5):
                self.block("Waiting for consecutive readings on the same boot")
            self.checks = min(2, self.checks + 1)
            self.checked_at, self.uptime = now, uptime
            self.poll_pending = False
            self.valid_until = min(now + MAX_AGE, proof["at"] + 600)
            self.reason = reason if self.checks == 2 else "Waiting for another healthy reading"

    def status(self, now=None):
        now = time.time() if now is None else now
        with self._lock:
            fresh = not self.poll_pending and self.checked_at is not None and self.checked_at <= now < self.valid_until
            return dict(worker=self.worker, requested=self.requested, ready=bool(fresh and self.checks == 2),
                        reason=self.reason if fresh or self.checked_at is None else "Live checks expired",
                        checked_at=self.checked_at, valid_until=self.valid_until, uptime=self.uptime,
                        point=self.target.as_dict() if self.target else None, tier=self.tier,
                        validator=self.validator)
