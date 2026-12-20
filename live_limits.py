"""Worker-owned, per-miner limit changes. HTTP handlers can only queue proposals."""

import math
import threading
import time
import uuid

from capabilities import (
    GAMMA_EXTENDED_W, GAMMA_REFERENCE_W, current_trip_ceiling, current_warning_ceiling,
    resolve_output_current_policy, supports_extended_limits,
)
from config import (
    DEFAULT_MAX_ERROR_PCT, canonical_device_id, effective_config_for_miner, mutate_config,
    normalize_miner_host, validate_miners,
)
from safety_governor import POWER_FRACTIONS, power_fractions

WARNING = "regulator_current_warning_a"
TRIP = "regulator_current_hard_limit_a"
# Map durable configuration names to the controller's status and safety keys.
LIMIT_KEYS = {
    "max_freq": "frequency_mhz", "max_volt": "voltage_mv",
    "max_watts": "power_w", "hard_max_watts": "hard_power_w",
    "max_temp": "asic_c", "max_vr_temp": "vr_c", "max_error_pct": "error_pct",
    WARNING: "current_a", TRIP: "hard_current_a",
}
MAX_WAIT_SECONDS = 90


class LimitConflict(Exception):
    """An edit is stale, unsafe in the current phase, or addressed to another run."""


def _number(value):
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _saved(miner, config):
    values = {key: _number(miner.get(key)) for key in LIMIT_KEYS}
    values["target_hashrate"] = _number(miner.get("target_hashrate"))
    values["hard_max_watts"] = values["hard_max_watts"] or values["max_watts"]
    values["max_error_pct"] = values["max_error_pct"] or DEFAULT_MAX_ERROR_PCT
    values[WARNING] = _number(config.get(WARNING))
    values[TRIP] = _number(config.get(TRIP))
    values.update(power_fractions(config))
    return values


class LiveLimits:
    """A single outstanding edit, bound to one running controller and revision."""

    def __init__(self, *, device_id, host, info, miner, config, limits, bounds,
                 power_ceiling, receipt_required, stop_event, global_config=None):
        self._lock = threading.Lock()
        self._stop = stop_event
        self._device_id = device_id
        self._host = host
        self._saved = _saved(miner, config)
        self.active = {key: limits[name] for key, name in LIMIT_KEYS.items()}
        self.active["target_hashrate"] = self._saved["target_hashrate"]
        self.active.update(power_fractions(config))
        self._defaults = power_fractions(config if global_config is None else global_config)
        self._overrides = self._power_overrides(miner)
        self._gamma_offset_w = 5 if supports_extended_limits(info) else None
        self._floor = {
            "max_freq": max(bounds["start_frequency_mhz"], _number(miner.get("recovery_freq")) or 0),
            "max_volt": max(bounds["start_voltage_mv"], _number(miner.get("recovery_volt")) or 0),
            WARNING: 1, TRIP: 1, **dict.fromkeys(POWER_FRACTIONS, 0.01),
        }
        self._ceiling = {
            "max_freq": self.active["max_freq"], "max_volt": self.active["max_volt"],
            "max_temp": self.active["max_temp"], "max_vr_temp": self.active["max_vr_temp"],
            "max_watts": power_ceiling, "hard_max_watts": self.active["hard_max_watts"],
            "max_error_pct": max(DEFAULT_MAX_ERROR_PCT, self.active["max_error_pct"]),
            WARNING: current_warning_ceiling(info), TRIP: current_trip_ceiling(info),
            **dict.fromkeys(POWER_FRACTIONS, 1.0),
        }
        self._locked = {}
        if receipt_required:
            for key in ("max_freq", "max_volt"):
                self._locked[key] = "The commissioning receipt binds this ceiling."
        if self.active["max_vr_temp"] is None:
            self._locked["max_vr_temp"] = "Configure a VR limit before starting the tuner."
        self._pending = None
        self._revision = uuid.uuid4().hex
        self._state = "ready"
        self._message = ""

    @staticmethod
    def _power_overrides(miner):
        return {key for key in POWER_FRACTIONS if key in (miner.get("policy_overrides") or {})}

    def _bounds(self):
        ceiling = self._ceiling.copy()
        # Raising the search envelope is incremental. No edit commands a clock or VCORE.
        for key, step in (("max_freq", 25), ("max_volt", 5)):
            if key not in self._locked:
                ceiling[key] = max(ceiling[key], self.active[key] + step)
        return {key: {"min": self._floor.get(key), "max": ceiling.get(key),
                      "locked": self._locked.get(key)} for key in self.active}

    def _finish(self, state, message):
        self._pending = None
        self._revision = uuid.uuid4().hex
        self._state, self._message = state, message

    def _expire(self):
        if self._state == "pending" and time.monotonic() - self._submitted >= MAX_WAIT_SECONDS:
            self._finish("rejected", "Timed out waiting for a safe reading. No settings changed.")

    def _status(self):
        return dict(active=dict(self.active), saved=dict(self._saved), bounds=self._bounds(),
                    revision=self._revision, state=self._state, message=self._message,
                    pending=dict(self._pending or {}), power_defaults=dict(self._defaults),
                    power_overrides=sorted(self._overrides), gamma_power_offset_w=self._gamma_offset_w)

    def status(self):
        with self._lock:
            self._expire()
            return self._status()

    def _proposed(self, changes):
        # Null removes a local fraction override and resumes following the fleet.
        return {**self.active, **{key: self._defaults[key] if value is None and key in POWER_FRACTIONS
                                  else value for key, value in changes.items()}}

    def _validate(self, changes):
        if not isinstance(changes, dict) or not changes or changes.keys() - self.active.keys():
            raise ValueError("Choose one or more supported tuning limits.")
        bounds = self._bounds()
        result = {}
        for key, value in changes.items():
            spec = bounds[key]
            if spec["locked"]:
                raise ValueError(spec["locked"])
            if value is None and (key == "target_hashrate" or key in self._overrides):
                result[key] = None
                continue
            number = _number(value)
            if type(value) not in (int, float) or number is None or number <= 0:
                raise ValueError(f"{key} must be a positive finite number.")
            if spec["min"] is not None and number < spec["min"]:
                raise ValueError(f"{key} must be at least {spec['min']:g}.")
            if spec["max"] is not None and number > spec["max"]:
                raise ValueError(f"{key} cannot exceed {spec['max']:g}.")
            if key in ("max_freq", "max_volt"):
                if not number.is_integer():
                    raise ValueError(f"{key} must be a whole number.")
                number = int(number)
            result[key] = number
        proposed = self._proposed(result)
        if proposed[WARNING] > proposed[TRIP]:
            raise ValueError("Current warning must not exceed the hard trip.")
        if proposed["max_watts"] > proposed["hard_max_watts"]:
            raise ValueError("The exploration budget must not exceed the hard power trip.")
        if proposed == self.active and all(self._saved[k] == v for k, v in result.items()):
            raise ValueError("No limits changed.")
        return result

    def submit(self, payload):
        if not isinstance(payload, dict) or set(payload) != {"revision", "changes"}:
            raise ValueError("Supply exactly revision and changes.")
        with self._lock:
            self._expire()
            if self._stop.is_set() or payload["revision"] != self._revision:
                raise LimitConflict("The session or limits changed. Refresh and review the active values.")
            if self._pending:
                raise LimitConflict("A limit change is already pending.")
            self._pending = self._validate(payload["changes"])
            self._submitted = time.monotonic()
            self._state = "pending"
            self._message = "Waiting for the tuner to verify fresh readings."
            return self._status()

    def ready(self, poll_started):
        """Only consider a poll that began after the edit was queued."""
        with self._lock:
            self._expire()
            return self._state == "pending" and self._submitted <= poll_started

    def refresh_saved(self, miner, config, global_config=None):
        with self._lock:
            values = _saved(miner, config)
            defaults = power_fractions(config if global_config is None else global_config)
            overrides = self._power_overrides(miner)
            if values != self._saved or defaults != self._defaults or overrides != self._overrides:
                # These two policies are also refreshed by the worker on a fleet edit.
                self.active.update(power_fractions(config))
                self._saved = values
                self._defaults, self._overrides = defaults, overrides
                self._finish("stale", "Saved limits changed elsewhere. Review the active values.")

    def _persist(self, data, changes, proposed, info):
        rows = [row for row in data["miners"] if canonical_device_id(row.get("mac")) == self._device_id]
        if len(rows) != 1 or normalize_miner_host(rows[0]["ip"]) != self._host:
            raise LimitConflict("Miner identity or address changed.")
        row = rows[0]
        config = effective_config_for_miner(data, row)
        if (not row.get("enabled") or config["hypertune_mode"] != "active"
                or not config.get("hypertune_enabled", True)
                or _saved(row, config) != self._saved or power_fractions(data) != self._defaults
                or self._power_overrides(row) != self._overrides):
            raise LimitConflict("Miner settings changed. Review the saved limits before retrying.")
        for key, value in changes.items():
            if key in POWER_FRACTIONS and value is None:
                row["policy_overrides"].pop(key)
            elif key in (WARNING, TRIP, *POWER_FRACTIONS):
                row.setdefault("policy_overrides", {})[key] = value
            else:
                row[key] = "" if value is None else value
        if "max_watts" in changes and row.get("hard_max_watts") in (None, ""):
            # A legacy implicit trip must not move when just the budget changes.
            row["hard_max_watts"] = proposed["hard_max_watts"]
        if proposed["max_watts"] > GAMMA_REFERENCE_W and (
            not supports_extended_limits(info) or proposed["max_watts"] > GAMMA_EXTENDED_W
        ):
            raise LimitConflict("The current board or firmware does not support this power budget.")
        if "max_watts" in changes:
            # Never upgrade a legacy high power target implicitly at the next startup.
            if proposed["max_watts"] > GAMMA_REFERENCE_W:
                row["gamma601_live_budget_w"] = proposed["max_watts"]
            else:
                row.pop("gamma601_live_budget_w", None)
        validated = validate_miners([row])[0]
        config = effective_config_for_miner(data, row)
        policy = resolve_output_current_policy(info, config)
        if (not policy or policy.warning_a != proposed[WARNING] or policy.hard_limit_a != proposed[TRIP]
                or validated["max_watts"] != float(row["max_watts"])
                or any(value != proposed[key] for key, value in power_fractions(config).items())):
            raise LimitConflict("Saved and active limits conflict. Check both current and power limits.")
        if self._stop.is_set() or time.monotonic() - self._submitted >= MAX_WAIT_SECONDS:
            raise LimitConflict("The worker stopped or the edit expired.")
        return row, config, policy

    def commit(self, poll_started, info, denial=None):
        """Only called by the worker after its existing safety logic ran on this poll."""
        with self._lock:
            self._expire()
            if self._state != "pending" or self._submitted > poll_started:
                return None
            changes = self._pending
            proposed = self._proposed(changes)
            try:
                if denial:
                    raise LimitConflict(denial)
                if self._stop.is_set() or time.monotonic() - poll_started > 10:
                    raise LimitConflict("A fresh reading from the running worker is required.")
                for field, key in (("frequency", "max_freq"), ("coreVoltage", "max_volt")):
                    reading = _number(info.get(field))
                    if not reading or reading > proposed[key]:
                        raise LimitConflict(f"{key} must cover the current operating point.")
                for field, key, scale in (("power", "max_watts", 1), ("temp", "max_temp", 1),
                                          ("vrTemp", "max_vr_temp", 1), ("current", WARNING, .001)):
                    reading = _number(info.get(field))
                    if reading is None or reading <= 0 or proposed[key] is None or reading * scale >= proposed[key]:
                        raise LimitConflict(f"Check {field}. A valid reading below the new limit is required.")
                row, config, policy = mutate_config(
                    lambda data: self._persist(data, changes, proposed, info)
                )
            except LimitConflict as exc:
                self._finish("rejected", str(exc))
                return None
            except (OSError, ValueError, KeyError, TypeError, OverflowError, RuntimeError):
                self._finish("rejected", "Could not validate or save the miner configuration. Limits unchanged.")
                return None
            self._state = "applying"
            self._message = "Saved. Updating the running controller."
            self._saved = _saved(row, config)
            self._overrides = self._power_overrides(row)
            return proposed, row, config, policy

    def applied(self, values):
        with self._lock:
            self.active = values
            self._finish("applied", "Applied at the current clock and voltage. Collecting a fresh window.")
