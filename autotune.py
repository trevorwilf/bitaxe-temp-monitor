import requests
import socket
import time
import threading
import math
import os
from pathlib import Path
import json
import hashlib
import csv
import glob
import re
import statistics
import sqlite3
import tempfile
import shutil
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, timezone
from collections import deque
from config import (
    load_config,
    update_miner,
    _normalize_mac,
    _derive_type_from_info,
    canonical_device_id,
    device_identity_slug,
    effective_config_for_miner,
    exploration_power_limit,
    normalize_miner_host,
    resolve_pool_group_user,
    validate_miners,
    validate_tuning_settings,
    DEFAULT_MAX_ERROR_PCT,
)
from capabilities import (
    GAMMA_EXTENDED_W,
    GAMMA_REFERENCE_W,
    GAMMA_WARNING_A,
    supports_extended_limits,
    assess_capability,
    capability_context,
    lookup_capability,
    resolve_output_current_policy,
    output_current_amps,
    assess_output_current,
    verified_mining_pause,
    clock_matches,
)
from recovery import (
    CrashSignal,
    RecoveryPolicy,
    RecoveryTracker,
    append_recovery_event,
    evaluate_recovery_health,
    input_voltage_mv,
    recovery_paths,
    safe_telemetry_snapshot,
)
from handoff import PowerOffPlan
from hypertune import (
    MEASUREMENT_CRITERIA_VERSION, OPTIMIZER_CRITERIA_VERSION,
    CommissioningController,
    HypertuneController,
    OperatingPoint,
    ShareCounters,
    OptimizerPolicy,
    TunePhase,
    TrialRole,
    TuningObservation,
)
from timing_margin import (
    TimingMarginController,
    TimingMarginDecision,
    TimingMarginPolicy,
    core_unpowered,
)
from hardened_profiles import HardenedProfileRegistry, HardeningPolicy
from safety_governor import (
    CoolingMonitor, CurrentForecast, EmergencyPause, LoadGuard, RollbackRetry, current_step_limit, measured_step,
    PRESSURE_FRACTION, PROBE_FRACTION, high_fan_duty, power_fractions, projected_power_w, temperature_guardbands,
)
from live_limits import LIMIT_KEYS, LimitConflict, LiveLimits
from notifications import send_alert
from run_logging import RunLogger
from performance import MAX_POLL_GAP, OperatingHistory, history_report, pool_disconnected
from recovery_routes import RecoveryRoutes, interval_allowed, restore_step_allowed
from rapid_ramp import NO_ROUTE, RapidRamp, Reading, below_return_stops, step_denial
from profile_tiers import CleanClimb
from environment import configure_weather, get_weather_snapshot, get_weather_status

# Load global configuration
config = load_config()
VOLTAGE_STEP = config["voltage_step"]
FREQUENCY_STEP = config["frequency_step"]
MONITOR_INTERVAL = config["monitor_interval"]
TEMP_TOLERANCE = config["temp_tolerance"]

# Active workers are tracked by their per-run stop event. Unlike the previous
# shared boolean, a new run cannot accidentally wake workers from an older run.
_active_worker_events = {}
_active_worker_lock = threading.Lock()
_apply_best_active = False
_planned_restart_deadlines = {}
_planned_restart_lock = threading.Lock()
_active_recovery_trackers = {}
_active_recovery_tracker_lock = threading.Lock()
_active_hypertune_controllers = {}
_active_timing_margin_controllers = {}
_active_hardened_registries = {}
_active_run_loggers = {}
_active_device_hosts = {}
_active_device_metadata = {}
_active_histories = {}
_active_limit_sessions = {}
_active_hypertune_lock = threading.Lock()

COMMISSION_RECEIPT_VERSION = 2
SUPPORTED_COMMISSION_RECEIPT_VERSIONS = frozenset({1, 2})


def _prune_inactive_workers_locked():
    """Drop worker registrations whose threads have already exited."""
    for event, workers in list(_active_worker_events.items()):
        live_workers = {worker for worker in workers if worker.is_alive()}
        if live_workers:
            _active_worker_events[event] = live_workers
        else:
            _active_worker_events.pop(event, None)


def _register_worker(stop_event):
    with _active_worker_lock:
        _prune_inactive_workers_locked()
        if _apply_best_active:
            return False
        _active_worker_events.setdefault(stop_event, set()).add(threading.current_thread())
        return True


def _unregister_worker(stop_event):
    with _active_worker_lock:
        workers = _active_worker_events.get(stop_event)
        if workers is None:
            return
        workers.discard(threading.current_thread())
        if not workers:
            _active_worker_events.pop(stop_event, None)


def is_autotuning_active():
    with _active_worker_lock:
        _prune_inactive_workers_locked()
        return any(
            workers and not event.is_set()
            for event, workers in _active_worker_events.items()
        )


def is_apply_best_active():
    with _active_worker_lock:
        return _apply_best_active


def submit_live_limits(device_id, payload):
    """Only the worker that verified this exact MAC may accept a proposal."""
    with _active_hypertune_lock:
        session = _active_limit_sessions.get(device_id)
        if getattr(_active_hypertune_controllers.get(device_id), "power_off", None):
            raise LimitConflict("Cancel power-off preparation before changing limits.")
    if session is None:
        raise LimitConflict("No active tuner for this device supports live limits.")
    return session.submit(payload)


def request_maintenance(device_id, enabled, *, prepare_update=False, prepare_power_off=False):
    """Stop opening new comparisons on one active worker. Never restart it."""
    if type(enabled) is not bool:
        raise ValueError("Choose whether to hold for maintenance.")
    if type(prepare_update) is not bool or (prepare_update and not enabled):
        raise ValueError("Choose a maintenance hold before preparing an update.")
    if type(prepare_power_off) is not bool or (prepare_power_off and (not enabled or prepare_update)):
        raise ValueError("Choose a separate maintenance hold for power-off.")
    with _active_hypertune_lock:
        controller = _active_hypertune_controllers.get(device_id)
        metadata = _active_device_metadata.get(device_id, {})
        if metadata.get("mode") != "active" or not isinstance(controller, HypertuneController):
            raise ValueError("Maintenance requires an active optimizer for this device.")
        if prepare_update and not (metadata.get("telemetry") or {}).get("checkpoint_supported"):
            raise ValueError("This worker does not support same-boot handoff.")
        if prepare_power_off:
            telemetry = metadata.get("telemetry") or {}
            session = _active_limit_sessions.get(device_id)
            if (not telemetry.get("power_off_supported") or not 0 <= time.time() - telemetry["at"] <= MAX_POLL_GAP
                    or controller.handoff.requested or session and session.status()["pending"]):
                raise ValueError("Wait for a healthy active worker with no pending update or limits.")
            if controller.power_off is None:
                controller.power_off = PowerOffPlan(time.time())
        elif enabled and controller.power_off:
            raise ValueError("Cancel power-off preparation before another maintenance request.")
        elif not enabled:
            controller.power_off = None
        if controller.handoff.requested != prepare_update:
            controller.handoff.request(prepare_update)
        controller.maintenance = enabled
        return {"maintenance_requested": enabled, "handoff": controller.handoff.status()}


def get_hypertune_status():
    """Return privacy-limited optimizer state for active miners."""
    with _active_hypertune_lock:
        controllers = dict(_active_hypertune_controllers)
        timing_controllers = dict(_active_timing_margin_controllers)
        hardened_registries = dict(_active_hardened_registries)
        loggers = dict(_active_run_loggers)
        device_hosts = dict(_active_device_hosts)
        device_metadata = dict(_active_device_metadata)
        sessions = dict(_active_limit_sessions)
    with _active_recovery_tracker_lock:
        recovery_trackers = dict(_active_recovery_trackers)
    weather = get_weather_status()
    result = {}
    for device_id, controller in controllers.items():
        host = device_hosts.get(device_id, device_id)
        status = controller.status()
        status["device_id"] = device_id
        status["host"] = host
        status.update(device_metadata.get(device_id, {}))
        if device_id in sessions:
            status["live_limits"] = sessions[device_id].status()
        timing_controller = timing_controllers.get(device_id)
        status["timing_margin"] = (
            timing_controller.status() if timing_controller else None
        )
        logger = loggers.get(device_id)
        status["logger"] = logger.health() if logger else {"enabled": False}
        tracker = recovery_trackers.get(device_id)
        status["recovery"] = tracker.status_snapshot() if tracker else None
        status["weather"] = weather
        registry = hardened_registries.get(device_id)
        status["hardened_profiles"] = (
            registry.status(
                current_point=(
                    status.get("current_point") or status.get("champion")
                ),
                outdoor_temperature_c=weather.get("temperature_c"),
                include_profiles=False,
            )
            if registry
            else {"enabled": False}
        )
        result[host] = status
    return result


def get_performance_history(miner_reference: str, period="24h") -> dict:
    """Only configured device identities select a history file."""
    cfg = load_config()
    miner = next((m for m in cfg.get("miners", []) if miner_reference in
                  (m.get("ip"), canonical_device_id(m.get("mac")), m.get("mac"))), None)
    if not miner or not miner.get("mac"):
        raise ValueError("Unknown miner identity.")
    device_id = canonical_device_id(miner["mac"], required=True)
    with _active_hypertune_lock:
        history = _active_histories.get(device_id)
    path = history.path if history else _history_path(cfg.get("logs_dir") or DEFAULT_LOGS_DIR, miner["mac"])
    try:
        return history_report(path, time.time(), period, history.live if history else None,
                              device=device_id if not history or history.silicon else None,
                              profile=history.silicon.key if history and history.silicon else None)
    except (sqlite3.Error, OSError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError("History is temporarily unavailable.") from exc


def get_hardened_profile_status(miner_reference: str) -> dict:
    """Return the durable hardening ledger for one configured physical miner."""
    current_config = load_config()
    reference = str(miner_reference or "").strip()
    miner = next(
        (
            item
            for item in current_config.get("miners", [])
            if item.get("ip") == reference
            or canonical_device_id(item.get("mac")) == reference
            or _normalize_mac(item.get("mac")) == _normalize_mac(reference)
        ),
        None,
    )
    if miner is None:
        raise ValueError(f"Miner {reference} is not configured.")
    device_id = canonical_device_id(miner.get("mac"), required=True)
    weather = get_weather_status()
    with _active_hypertune_lock:
        active_registry = _active_hardened_registries.get(device_id)
        active_metadata = dict(_active_device_metadata.get(device_id) or {})
    if active_registry is not None:
        status = active_registry.status(
            current_point=active_metadata.get("current_point"),
            outdoor_temperature_c=weather.get("temperature_c")
        )
        status["active"] = True
        return status

    host = normalize_miner_host(miner.get("ip"))
    system_info = get_system_info(host)
    if not isinstance(system_info, dict):
        raise ValueError(
            f"Could not read live firmware/capability context for {reference}."
        )
    effective = effective_config_for_miner(current_config, miner)
    logs_dir = current_config.get("logs_dir", DEFAULT_LOGS_DIR) or DEFAULT_LOGS_DIR
    registry = HardenedProfileRegistry(
        _hardened_profile_state_path(
            miner.get("nickname") or "miner",
            miner.get("mac"),
            logs_dir,
        ),
        device_id=device_id,
        device_context={**capability_context(system_info),
                        "supply_revision": effective.get("hypertune_supply_revision", 1)},
        cooling_profile=effective.get("hypertune_cooling_profile", "default"),
        policy=HardeningPolicy.from_config(effective),
        output_current_policy=resolve_output_current_policy(system_info, effective),
    )
    current_point = None
    frequency = _coerce_int(system_info.get("frequency"))
    voltage = _coerce_int(system_info.get("coreVoltage"))
    if frequency and voltage:
        current_point = {
            "frequency_mhz": frequency,
            "voltage_mv": voltage,
        }
    status = registry.status(
        current_point=current_point,
        outdoor_temperature_c=weather.get("temperature_c"),
    )
    status["active"] = False
    status["host"] = host
    return status


def _begin_apply_best():
    global _apply_best_active
    with _active_worker_lock:
        _prune_inactive_workers_locked()
        workers_active = any(
            workers and not event.is_set()
            for event, workers in _active_worker_events.items()
        )
        if _apply_best_active or workers_active:
            return False
        _apply_best_active = True
        return True


def _end_apply_best():
    global _apply_best_active
    with _active_worker_lock:
        _apply_best_active = False


def _register_planned_restart(bitaxe_ip, ttl_seconds=300.0, *, operator=False):
    """Remember a UI/scheduled restart so it is not classified as a crash."""
    try:
        host = normalize_miner_host(bitaxe_ip)
    except ValueError:
        return
    now = time.monotonic()
    with _planned_restart_lock:
        for key, (deadline, _) in list(_planned_restart_deadlines.items()):
            if deadline <= now:
                _planned_restart_deadlines.pop(key, None)
        _planned_restart_deadlines[host] = (now + max(30.0, float(ttl_seconds)), operator)


def _clear_planned_restart(bitaxe_ip):
    try:
        host = normalize_miner_host(bitaxe_ip)
    except ValueError:
        return
    with _planned_restart_lock:
        _planned_restart_deadlines.pop(host, None)


def _take_planned_restart(bitaxe_ip):
    try:
        host = normalize_miner_host(bitaxe_ip)
    except ValueError:
        return None
    now = time.monotonic()
    with _planned_restart_lock:
        deadline, operator = _planned_restart_deadlines.pop(host, (0, False))
        if deadline > now:
            return "operator" if operator else "planned"
        return None


def _consume_planned_restart(bitaxe_ip):
    return _take_planned_restart(bitaxe_ip) is not None


def clear_recovery_state(bitaxe_ip):
    """Clear a miner's crash lockout/quarantine after explicit operator review."""
    host = normalize_miner_host(bitaxe_ip)
    current_config = load_config()
    miner = next(
        (
            item
            for item in current_config.get("miners", [])
            if item.get("ip") == host
        ),
        None,
    )
    if miner is None:
        raise ValueError(f"Miner {host} is not configured.")
    device_id = canonical_device_id(miner.get("mac"), required=True)
    with _active_recovery_tracker_lock:
        tracker = _active_recovery_trackers.get(device_id)

    if tracker is not None:
        raise RuntimeError(
            "Stop autotuning for this miner and wait for its worker to exit before "
            "clearing recovery state."
        )
    logs_dir = current_config.get("logs_dir", DEFAULT_LOGS_DIR) or DEFAULT_LOGS_DIR
    state_path, event_path = recovery_paths(
        logs_dir,
        miner.get("nickname") or "miner",
        _normalize_mac(miner.get("mac")),
    )
    safe_frequency = (
        _coerce_int(miner.get("recovery_freq"))
        or _coerce_int(miner.get("min_freq"))
        or 1
    )
    safe_voltage = (
        _coerce_int(miner.get("recovery_volt"))
        or _coerce_int(miner.get("min_volt"))
        or 1
    )
    tracker = RecoveryTracker(
        RecoveryPolicy.from_config(
            effective_config_for_miner(current_config, miner)
        ),
        configured_max_frequency=_coerce_int(miner.get("max_freq")) or safe_frequency,
        safe_frequency=safe_frequency,
        safe_voltage=safe_voltage,
        state_path=state_path,
        event_path=event_path,
    )

    if not tracker.clear("operator reset from control interface"):
        raise OSError("Recovery state could not be persisted; lockout was not cleared on disk.")
    return f"{host} -> Recovery lockout, cooldown, and failed-profile quarantine cleared."


def release_automatic_recovery_holds_for_enabled_miners(current_config=None):
    """Release retryable persisted holds before headless workers are created.

    Unlike the operator-facing full clear, this preserves cooldowns, crash
    attribution, and adaptive failed-profile constraints. The next worker can
    therefore retry from the learned effective safe point instead of forgetting
    the electrical evidence that caused the lockout.
    """
    current_config = current_config or load_config()
    logs_dir = current_config.get("logs_dir", DEFAULT_LOGS_DIR) or DEFAULT_LOGS_DIR
    results = []

    for miner in current_config.get("miners", []):
        if not isinstance(miner, dict) or not miner.get("enabled"):
            continue
        try:
            device_id = canonical_device_id(miner.get("mac"), required=True)
        except ValueError as exc:
            results.append({
                "released": False,
                "reason": str(exc),
                "miner": miner.get("nickname") or miner.get("ip") or "miner",
            })
            continue

        with _active_recovery_tracker_lock:
            active_tracker = _active_recovery_trackers.get(device_id)
        if active_tracker is not None:
            results.append({
                "released": False,
                "reason": "a tuning worker is already active",
                "miner": miner.get("nickname") or miner.get("ip") or device_id,
            })
            continue

        state_path, event_path = recovery_paths(
            logs_dir,
            miner.get("nickname") or "miner",
            _normalize_mac(miner.get("mac")),
        )
        persisted_safe_frequency = None
        persisted_safe_voltage = None
        try:
            with open(state_path, "r", encoding="utf-8") as handle:
                persisted_state = json.load(handle)
            if isinstance(persisted_state, dict):
                persisted_safe_frequency = _coerce_int(
                    persisted_state.get("safe_frequency_mhz")
                )
                persisted_safe_voltage = _coerce_int(
                    persisted_state.get("safe_voltage_mv")
                )
        except (OSError, TypeError, ValueError):
            pass

        safe_frequency = (
            _coerce_int(miner.get("recovery_freq"))
            or persisted_safe_frequency
            or _coerce_int(miner.get("min_freq"))
            or 1
        )
        safe_voltage = (
            _coerce_int(miner.get("recovery_volt"))
            or persisted_safe_voltage
            or _coerce_int(miner.get("min_volt"))
            or 1
        )
        tracker = RecoveryTracker(
            RecoveryPolicy.from_config(
                effective_config_for_miner(current_config, miner)
            ),
            configured_max_frequency=(
                _coerce_int(miner.get("max_freq")) or safe_frequency
            ),
            safe_frequency=safe_frequency,
            safe_voltage=safe_voltage,
            state_path=state_path,
            event_path=event_path,
        )
        if not tracker.hold:
            continue

        previous_reason = tracker.hold_reason
        effective_frequency, effective_voltage = tracker.effective_safe_point()
        if not tracker.startup_release_allowed:
            results.append({
                "released": False,
                "reason": (
                    "manual/hardware recovery hold requires operator review: "
                    f"{previous_reason}"
                ),
                "miner": miner.get("nickname") or miner.get("ip") or device_id,
                "device_id": device_id,
            })
            continue

        released = tracker.release_automatic_startup_hold()
        results.append({
            "released": released,
            "reason": (
                previous_reason
                if released
                else "the released recovery state could not be persisted"
            ),
            "miner": miner.get("nickname") or miner.get("ip") or device_id,
            "device_id": device_id,
            "effective_safe_frequency_mhz": effective_frequency,
            "effective_safe_voltage_mv": effective_voltage,
            "preserved_constraint_count": len(tracker.failed_profiles),
            "runtime_max_frequency_mhz": tracker.runtime_max_frequency,
        })
    return results

# ---- CSV metrics logging (observation-window averages) ----
# Per-miner CSV file: logs/autotune_metrics-{name}-{mac}.csv (MAC sanitized for Windows)
CSV_FIELDS = [
    "timestamp",
    "timestamp_utc",
    "window_end_epoch",
    "profile_context",
    "profile_eligible",
    "session_id",
    "window_id",
    "trial_id",
    "hypertune_mode",
    "name",
    "mac",
    "ip",
    "frequency_mhz",
    "voltage_mv",
    "hashrate_ghs",
    "error_pct",
    "joules_per_th",
    "fan_speed_pct",
    "vr_temp_c",
    "asic_temp_c",
    "board_temp_c",
    "requested_frequency_mhz",
    "requested_voltage_mv",
    "hashrate_median_ghs",
    "hashrate_p10_ghs",
    "hashrate_mad_ghs",
    "power_w",
    "output_current_a",
    "output_current_p95_a",
    "output_current_max_a",
    "output_current_slope_a_per_min",
    "window_duration_seconds",
    "window_kind",
    "actual_frequency_mhz",
    "actual_voltage_mv",
    "expected_hashrate_ghs",
    "hash_yield_per_mhz",
    "asic_temp_slope_c_per_min",
    "vr_temp_slope_c_per_min",
    "power_slope_w_per_min",
    "min_input_voltage_mv",
    "fan_rpm",
    "domain_spread_ratio",
    "domain_min_max_ratio",
    "domain_min_median_ratio",
    "domain_hashrates_ghs",
    "domain_p10_hashrates_ghs",
    "domain_near_zero_ratios",
    "collapsed_domain_indexes",
    "accepted_delta",
    "rejected_delta",
    "optimizer_phase",
    "optimizer_role",
    "timing_margin_phase",
    "environment_bucket",
    "weather_valid_ratio",
    "outdoor_temperature_c",
    "outdoor_humidity_pct",
    "outdoor_dew_point_c",
    "outdoor_apparent_temperature_c",
    "outdoor_temperature_slope_c_per_hour",
    "asic_outdoor_delta_c",
    "vr_outdoor_delta_c",
    "cloud_cover_pct",
    "shortwave_radiation_w_m2",
    "wind_speed_kmh",
]
# ---- Outlier filtering for metrics CSV selection ----
# These protect against bad telemetry rows (e.g., impossible PH/s readings).
# Values are in GH/s and J/TH.
MAX_REASONABLE_HASHRATE_GHS = 20000  # 20 TH/s cap (Bitaxe is far below this)
MIN_REASONABLE_J_PER_TH = 1.0        # below this is almost certainly bad telemetry
MAX_REASONABLE_J_PER_TH = 500.0      # absurdly inefficient rows are ignored

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LOGS_DIR = os.environ.get("BITAXE_LOGS_DIR", os.path.join(APP_DIR, "logs"))
_csv_lock = threading.Lock()
# Paths whose header has already been verified/migrated this process (avoids
# re-reading the header from disk on every append).
_verified_csv_paths = set()

def _ensure_parent_dir(path: str) -> None:
    parent = os.path.dirname(path)
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)


def _csv_header_matches(csv_path: str) -> bool:
    """Return True if the existing CSV header matches the current field list."""
    try:
        with open(csv_path, "r", encoding="utf-8", newline="") as f:
            reader = csv.reader(f)
            header = next(reader, None)
            if not header:
                return False
            return list(header) == list(CSV_FIELDS)
    except Exception:
        return False


def _migrate_metrics_csv(csv_path: str) -> None:
    """Rewrite an older metrics CSV to the current CSV_FIELDS header.

    This keeps existing data and fills new columns with blanks, ensuring consistent
    headers for later review and parsing.
    """
    tmp_path = f"{csv_path}.tmp"
    with open(csv_path, "r", encoding="utf-8", newline="") as fin:
        reader = csv.DictReader(fin)
        with open(tmp_path, "w", encoding="utf-8", newline="") as fout:
            writer = csv.DictWriter(fout, fieldnames=CSV_FIELDS)
            writer.writeheader()
            for row in reader:
                out = {k: row.get(k, "") for k in CSV_FIELDS}
                writer.writerow(out)
    os.replace(tmp_path, csv_path)

def _append_metrics_to_csv(csv_path: str, row: dict) -> bool:
    """Append a metrics row without allowing disk failure into the control loop."""
    if not csv_path:
        return False
    try:
        _ensure_parent_dir(csv_path)
        with _csv_lock:
            file_exists = os.path.exists(csv_path)

            # If we're appending to an older log, migrate it once so the header matches
            # the current schema (keeps prior rows, adds new columns as blank).
            if file_exists and csv_path not in _verified_csv_paths and not _csv_header_matches(csv_path):
                _migrate_metrics_csv(csv_path)

            with open(csv_path, "a", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
                if not file_exists:
                    writer.writeheader()
                writer.writerow({key: row.get(key, "") for key in CSV_FIELDS})
            _verified_csv_paths.add(csv_path)
        return True
    except (OSError, csv.Error, TypeError, ValueError):
        return False


def _sanitize_name_for_filename(name: str) -> str:
    name = (name or "").strip() or "miner"
    # Windows-safe: remove problematic characters
    name = re.sub(r"[\\/:*?\"<>|]", "_", name)
    name = re.sub(r"\s+", "_", name)
    return name[:60]  # keep paths reasonable


def _sanitize_mac_for_filename(mac: str) -> str:
    # ':' is illegal on Windows filenames, so we use '-'
    return _normalize_mac(mac).replace(":", "-")


def _round_half_up(value, ndigits: int = 0):
    """Decimal-based rounding (half-up) to avoid banker's rounding surprises."""
    try:
        d = Decimal(str(value))
        q = Decimal("1") if ndigits == 0 else Decimal("1").scaleb(-ndigits)
        return float(d.quantize(q, rounding=ROUND_HALF_UP))
    except Exception:
        return round(float(value), ndigits)


def _metrics_csv_path(miner_name: str, miner_mac: str, logs_dir: str = DEFAULT_LOGS_DIR) -> str:
    safe_mac = device_identity_slug(miner_mac, required=True)
    return os.path.join(logs_dir, f"autotune_metrics-{safe_mac}.csv")


def _hypertune_state_path(
    miner_name: str, miner_mac: str, logs_dir: str = DEFAULT_LOGS_DIR
) -> str:
    safe_mac = device_identity_slug(miner_mac, required=True)
    return os.path.join(logs_dir, f"hypertune-state-{safe_mac}.json")


def _history_path(logs_dir, mac):
    return os.path.join(logs_dir, f"performance-{device_identity_slug(mac, required=True)}.sqlite3")


def _timing_margin_state_path(
    miner_name: str, miner_mac: str, logs_dir: str = DEFAULT_LOGS_DIR
) -> str:
    safe_mac = device_identity_slug(miner_mac, required=True)
    return os.path.join(logs_dir, f"timing-margin-state-{safe_mac}.json")


def _hardened_profile_state_path(
    miner_name: str, miner_mac: str, logs_dir: str = DEFAULT_LOGS_DIR
) -> str:
    safe_mac = device_identity_slug(miner_mac, required=True)
    return os.path.join(logs_dir, f"hardened-profiles-{safe_mac}.json")


def _commission_receipt_path(
    miner_name: str, miner_mac: str, logs_dir: str = DEFAULT_LOGS_DIR
) -> str:
    safe_mac = device_identity_slug(miner_mac, required=True)
    return os.path.join(logs_dir, f"commission-receipt-{safe_mac}.json")


def _copy_state_atomically(source: str, destination: str) -> None:
    parent = os.path.dirname(destination)
    if parent:
        os.makedirs(parent, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=parent or ".",
            prefix=f".{os.path.basename(destination)}.",
            suffix=".migration",
            delete=False,
        ) as handle:
            temporary = handle.name
            with open(source, "rb") as source_handle:
                shutil.copyfileobj(source_handle, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        temporary = None
    finally:
        if temporary:
            try:
                os.remove(temporary)
            except FileNotFoundError:
                pass


def _migrate_mac_identity_state(
    logs_dir: str,
    miner_mac: str,
) -> list[dict]:
    """Copy the newest nickname-keyed state into canonical MAC-only paths."""
    safe_mac = device_identity_slug(miner_mac, required=True)
    migrations = []
    specifications = (
        ("autotune_metrics", "csv"),
        ("hypertune-state", "json"),
        ("timing-margin-state", "json"),
        ("hardened-profiles", "json"),
        ("commission-receipt", "json"),
    )
    for prefix, extension in specifications:
        source = None
        canonical = os.path.join(logs_dir, f"{prefix}-{safe_mac}.{extension}")
        if os.path.exists(canonical):
            continue
        pattern = os.path.join(
            logs_dir,
            f"{prefix}-*-{safe_mac}.{extension}",
        )
        candidates = [
            path
            for path in glob.glob(pattern)
            if os.path.abspath(path) != os.path.abspath(canonical)
        ]
        if not candidates:
            continue
        try:
            source = max(candidates, key=os.path.getmtime)
            _copy_state_atomically(source, canonical)
            migrations.append(
                {
                    "kind": prefix,
                    "source": os.path.basename(source),
                    "destination": os.path.basename(canonical),
                }
            )
        except OSError as exc:
            migrations.append(
                {
                    "kind": prefix,
                    "source": os.path.basename(source) if source else None,
                    "destination": os.path.basename(canonical),
                    "error": str(exc),
                }
            )
    return migrations


def _commission_bounds(tuning: dict) -> dict:
    """Return the exact settings envelope bound to a commissioning receipt."""
    return {
        "min_frequency_mhz": int(tuning["min_freq"]),
        "max_frequency_mhz": int(tuning["max_freq"]),
        "start_frequency_mhz": int(tuning["start_freq"]),
        "min_voltage_mv": int(tuning["min_volt"]),
        "max_voltage_mv": int(tuning["max_volt"]),
        "start_voltage_mv": int(tuning["start_volt"]),
    }


def _save_commission_receipt(path: str, payload: dict) -> tuple[bool, str]:
    """Atomically persist a passed commissioning result used by Active startup."""
    temp_path = None
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent or None,
            prefix=f".{os.path.basename(path)}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_path = handle.name
            json.dump(payload, handle, indent=2, sort_keys=True, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        temp_path = None
        return True, path
    except (OSError, TypeError, ValueError) as error:
        return False, f"{type(error).__name__}: {error}"
    finally:
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass


def _load_commission_receipt(path: str) -> tuple[dict | None, str | None]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            return None, "receipt is not a JSON object"
        return payload, None
    except FileNotFoundError:
        return None, "no passed commissioning receipt exists"
    except (OSError, ValueError, TypeError) as error:
        return None, f"receipt could not be read: {type(error).__name__}: {error}"


def _validate_commission_receipt(
    receipt: dict | None,
    *,
    configured_bounds: dict,
    recovery_point: OperatingPoint,
    runtime_max_frequency: int,
    system_info: dict,
    max_age_hours: float,
    latest_recovery_failure_epoch: float = 0.0,
    device_id: str = "",
    current_capability_context: dict | None = None,
    now: float | None = None,
) -> tuple[OperatingPoint | None, list[str]]:
    """Validate that Active may start from a durable commissioned anchor."""
    reasons = []
    if not isinstance(receipt, dict):
        return None, ["no valid commissioning receipt is available"]
    receipt_version = _coerce_int(receipt.get("version"))
    if receipt_version not in SUPPORTED_COMMISSION_RECEIPT_VERSIONS:
        reasons.append("commissioning receipt schema is unsupported")
    if receipt.get("outcome") != "passed":
        reasons.append("commissioning receipt does not record a passed outcome")

    completed = _coerce_int(receipt.get("completed_trials")) or 0
    successful = _coerce_int(receipt.get("successful_trials")) or 0
    required = _coerce_int(receipt.get("required_confirmations")) or 0
    if required < 1 or completed < required or successful < required:
        reasons.append("commissioning confirmations are incomplete")

    saved_bounds = receipt.get("configured_bounds")
    if saved_bounds != configured_bounds:
        reasons.append("tuning bounds changed after commissioning")

    now = time.time() if now is None else float(now)
    issued_at = _coerce_float(receipt.get("issued_at_epoch"))
    max_age_seconds = max(1.0, float(max_age_hours)) * 3600.0
    if issued_at is None or issued_at > now + 60.0:
        reasons.append("commissioning receipt timestamp is invalid")
    elif now - issued_at > max_age_seconds:
        reasons.append("commissioning receipt has expired")
    if (
        issued_at is not None
        and float(latest_recovery_failure_epoch or 0.0) > issued_at
    ):
        reasons.append("a crash occurred after this commissioning receipt was issued")

    saved_device_id = str(receipt.get("device_id") or "")
    if saved_device_id and device_id and saved_device_id != device_id:
        reasons.append("commissioning receipt belongs to a different device")

    saved_context = receipt.get("device_context") or {}
    current_context = dict(
        current_capability_context or capability_context(system_info)
    )
    saved_fingerprint = saved_context.get("fingerprint")
    current_fingerprint = current_context.get("fingerprint")
    if saved_fingerprint and current_fingerprint:
        if str(saved_fingerprint) != str(current_fingerprint):
            reasons.append(
                "device firmware/capability context changed after commissioning"
            )
    else:
        # Version-one receipts predate capability fingerprints. Retain a
        # backward-compatible, field-by-field check so existing commissioned
        # devices are not unnecessarily stranded during the migration.
        for key in ("asic_model", "board_version", "firmware_version"):
            current_value = current_context.get(key)
            saved_value = saved_context.get(key)
            if saved_value not in (None, "") and current_value not in (None, ""):
                if str(saved_value).upper() != str(current_value).upper():
                    reasons.append(
                        f"device {key.replace('_', ' ')} changed after commissioning"
                    )

    point = receipt.get("anchor_point") or {}
    frequency = _coerce_int(point.get("frequency_mhz"))
    voltage = _coerce_int(point.get("voltage_mv"))
    if frequency is None or voltage is None:
        reasons.append("commissioning receipt has no usable anchor point")
        anchor = None
    else:
        anchor = OperatingPoint(frequency, voltage)
        if frequency <= recovery_point.frequency_mhz:
            reasons.append("commissioned anchor is not above the recovery floor")
        if frequency > int(runtime_max_frequency):
            reasons.append("commissioned anchor exceeds the recovery runtime cap")
        if frequency > int(configured_bounds["max_frequency_mhz"]):
            reasons.append("commissioned anchor exceeds configured maximum frequency")
        if voltage > int(configured_bounds["max_voltage_mv"]):
            reasons.append("commissioned anchor exceeds configured maximum voltage")
        if voltage < recovery_point.voltage_mv:
            reasons.append("commissioned anchor is below the recovery voltage")

    return (anchor if not reasons else None), reasons


def _auto_recommission_eligible(
    receipt: dict | None,
    *,
    latest_recovery_failure_epoch: float,
    tolerance_seconds: float = 300.0,
) -> tuple[bool, str]:
    """Allow unattended recommissioning only for this tracker's recorded crash.

    A missing, expired, corrupt, manually invalidated, or capability-mismatched
    receipt must continue to fail closed.  The automatic path is deliberately
    narrow: it accepts only the invalidation record written by Active's crash
    handler at approximately the same time as the persisted recovery failure.
    """
    if not isinstance(receipt, dict):
        return False, "no crash-invalidated receipt is available"
    if receipt.get("outcome") != "invalidated":
        return False, "receipt was not invalidated by crash recovery"
    if receipt.get("reason") != "Active authorization revoked after a crash":
        return False, "receipt invalidation was not created by Active crash recovery"
    if not str(receipt.get("crash_reason") or "").strip():
        return False, "receipt does not identify the crash reason"

    latest_crash = _coerce_float(latest_recovery_failure_epoch)
    invalidated_at = _coerce_float(receipt.get("issued_at_epoch"))
    if latest_crash is None or latest_crash <= 0:
        return False, "recovery state does not contain a matching crash"
    if invalidated_at is None:
        return False, "receipt invalidation timestamp is unavailable"
    if abs(invalidated_at - latest_crash) > max(1.0, float(tolerance_seconds)):
        return False, "receipt invalidation does not match the latest recovery crash"
    return True, "receipt matches the latest recorded Active crash"


def _auto_recommission_retry_delay(
    attempt: int,
    *,
    base_seconds: int,
    maximum_seconds: int,
) -> int:
    """Return bounded exponential retry delay for failed safe requalification."""
    base = max(60, int(base_seconds))
    maximum = max(base, int(maximum_seconds))
    exponent = max(0, min(20, int(attempt) - 1))
    return min(maximum, base * (2**exponent))


def _commissioned_602_floor(info, anchor, minimum, recovery_frequency):
    """Never raise a 602 by one clock step merely to restart its worker.

    Called only after validating the commissioning receipt. This selects a
    lower startup request, with the usual authorization, write and soak.
    It grants no checkpoint or change of voltage.
    """
    if not isinstance(info, dict) or not anchor or minimum != recovery_frequency:
        return None
    context = capability_context(info)
    if (context.get("capability_id") != "bitaxe-gamma-600"
            or str(context.get("board_version")) != "602"
            or str(context.get("asic_model")).upper() != "BM1370"
            or context.get("asic_count") != 1 or context.get("firmware_major") != 2
            or anchor.frequency_mhz != minimum + 5
            or info.get("frequency") != minimum or info.get("coreVoltage") != anchor.voltage_mv):
        return None
    return OperatingPoint(int(minimum), anchor.voltage_mv)


def _validate_live_active_bridge_point(
    system_info: dict,
    *,
    commissioned_anchor: OperatingPoint,
    configured_bounds: dict,
    runtime_max_frequency: int,
    recovery_policy: RecoveryPolicy,
    max_temperature_c: float,
    max_power_w: float,
    max_vr_temperature_c=None,
) -> tuple[OperatingPoint | None, list[str]]:
    """Validate a live below-floor point that Active may safely reattach to.

    This narrowly preserves verified bridge progress across a controller restart.
    It cannot be used to bypass commissioning or enter the optimization range:
    points at or above the configured minimum are deliberately rejected until a
    durable frontier checkpoint exists.
    """
    if not isinstance(system_info, dict):
        return None, ["live telemetry is unavailable"]

    reasons = []
    frequency = _coerce_int(system_info.get("frequency"))
    voltage = _coerce_int(system_info.get("coreVoltage"))
    if frequency is None or voltage is None:
        return None, ["live requested frequency/voltage telemetry is unavailable"]

    min_frequency = int(configured_bounds["min_frequency_mhz"])
    max_frequency = int(configured_bounds["max_frequency_mhz"])
    max_voltage = int(configured_bounds["max_voltage_mv"])
    if frequency < commissioned_anchor.frequency_mhz:
        reasons.append("live frequency is below the commissioned anchor")
    if frequency >= min_frequency:
        reasons.append("live point is already inside the optimization range")
    if frequency > max_frequency:
        reasons.append("live frequency exceeds the configured maximum")
    if frequency > int(runtime_max_frequency):
        reasons.append("live frequency exceeds the recovery runtime cap")
    if voltage < commissioned_anchor.voltage_mv:
        reasons.append("live voltage is below the commissioned anchor")
    if voltage > max_voltage:
        reasons.append("live voltage exceeds the configured maximum")

    actual_frequency = _coerce_float(system_info.get("actualFrequency"))
    if actual_frequency is None:
        reasons.append("actual frequency telemetry is unavailable")

    expected_hashrate = max(1.0, float(frequency) * 2.04)
    healthy, health_reasons = evaluate_recovery_health(
        system_info,
        expected_hashrate=expected_hashrate,
        recovery_frequency=frequency,
        recovery_voltage=voltage,
        policy=recovery_policy,
    )
    if not healthy:
        reasons.extend(f"live health: {reason}" for reason in health_reasons)

    temp = _coerce_float(system_info.get("temp"))
    if temp is None:
        reasons.append("ASIC temperature telemetry is unavailable")
    elif temp >= float(max_temperature_c):
        reasons.append("ASIC temperature is at or above the configured limit")

    power = _coerce_float(system_info.get("power"))
    if power is None:
        reasons.append("power telemetry is unavailable")
    elif power >= float(max_power_w):
        reasons.append("power is at or above the configured limit")

    vr_limit = _coerce_float(max_vr_temperature_c)
    vr_temp = _coerce_float(system_info.get("vrTemp"))
    if vr_limit is not None and math.isfinite(vr_limit):
        if vr_temp is None:
            reasons.append("voltage-regulator temperature telemetry is unavailable")
        elif vr_temp >= vr_limit:
            reasons.append(
                "voltage-regulator temperature is at or above the configured limit"
            )

    # Preserve ordering while removing duplicate messages produced by layered
    # envelope and health checks.
    reasons = list(dict.fromkeys(reasons))
    return (
        OperatingPoint(int(frequency), int(voltage)) if not reasons else None,
        reasons,
    )


def _hashrate_basis(info, current_frequency):
    """Return the ordinary target in GH/s and the reference GH/s per MHz.

    AxeOS can report the requested clock's expected work while the PLL
    is still starting. The measured clock is for readback, never the
    denominator of a rate calculated at a different setting.
    """
    def positive(key):
        raw = info.get(key)
        value = None if isinstance(raw, bool) else _coerce_float(raw)
        return value if value is not None and value > 0 else 0.0

    board = lookup_capability(info)
    gamma_rate = 2.04 * board.asic_count if board and board.asic_model == "BM1370" else 0
    cores = positive("smallCoreCount")
    per_mhz = cores * positive("asicCount") / 1000.0
    if per_mhz > 0 and math.isfinite(per_mhz * current_frequency):
        return int(current_frequency * per_mhz), max(per_mhz, gamma_rate)
    expected = positive("expectedHashrate")
    requested = positive("frequency")
    # Single-chip Gamma firmware can omit asicCount. Known chip geometry
    # still works while the requested and expected fields update separately.
    if gamma_rate and cores == 2040:
        return int(expected), gamma_rate
    if expected and requested and math.isfinite(expected / requested):
        # A requested-clock change can precede the firmware's next expected
        # rate update. Do not let an old, lower rate weaken the boot check.
        return int(expected), max(expected / requested, gamma_rate)
    # Preserve the existing default when a paired reference is unavailable.
    return int(expected), gamma_rate or 2.04


def _checkpoint_power_limit_w(info, limits, timing_policy):
    """Strict ceiling for reattaching without a write on the same miner boot."""
    budget = limits["power_w"]
    fan = _get_first_float(info, ("fanspeed", "fanSpeed"))
    pressure = high_fan_duty(timing_policy, fan)
    trial = (timing_policy.cooling_pressure_max_power_fraction if pressure
             else timing_policy.max_power_fraction)
    # _exploration_budget admits >40 W only after a per-miner live opt-in.
    # Reconfirm the board and firmware on this poll. Keep the usual reserve
    # under cooling pressure, and never relax a more restrictive trial cap.
    fan_known = not timing_policy.fan_telemetry_enabled or (fan is not None and 0 < fan <= 100)
    extended = (fan_known and not pressure and GAMMA_REFERENCE_W < budget <= GAMMA_EXTENDED_W
                and supports_extended_limits(info))
    return min(limits["hard_power_w"], budget * min(0.97 if extended else 0.95, trial))


# Power readings at one setting differ by a few tenths of a watt.
CHECKPOINT_POWER_SCATTER_W = 0.4
CHECKPOINT_POLLS = 4


def _validated_checkpoint(proof, info, *, now, tracker, timing, bounds, limits, policy, weather,
                          evidence=None):
    """Reattach only to the same uninterrupted miner boot and exact live pair."""
    if not proof or not policy or not isinstance(info, dict):
        return None, "no matching verified checkpoint"
    if (now < tracker.cooldown_until or tracker.hold or timing.pending_rollback
            or timing.active_trial or timing.derating or timing.persistence_warning):
        return None, "recovery or timing review pending"
    for k in ("at", "uptime", "freq", "volt", "asic", "vr", "streak"):
        if not (_coerce_float(proof.get(k)) or 0) > 0 or isinstance(proof[k], bool):
            return None, "invalid checkpoint"
    age = now - float(proof["at"])
    uptime = _coerce_float(info.get("uptimeSeconds"))
    if (not 0 <= age <= 600 or float(proof["streak"]) < 3 or uptime is None
            or uptime < float(proof["uptime"]) or abs(uptime - float(proof["uptime"]) - age) > 10):
        return None, "checkpoint expired or miner boot changed"
    f, v = int(float(proof["freq"])), int(float(proof["volt"]))
    point = OperatingPoint(f, v)
    if (not bounds["min_frequency_mhz"] <= f <= min(bounds["max_frequency_mhz"], tracker.runtime_max_frequency)
            or not bounds["min_voltage_mv"] <= v <= bounds["max_voltage_mv"]
            or not tracker.authorize_candidate(f, v, source="warm_resume").allowed
            or not timing.resume_allowed(point, now)
            or not _setting_matches(info, f, v, measured=True)):
        return None, "checkpoint pair is no longer eligible or does not match live readback"
    healthy, reasons = evaluate_recovery_health(info, f * 2.04, f, v, tracker.policy, policy)
    error = _coerce_float(info.get("errorPercentage", info.get("error_percentage")))
    expected = _coerce_float(info.get("expectedHashrate")) or f * 2.04
    asics = (info.get("hashrateMonitor") or {}).get("asics") if isinstance(info.get("hashrateMonitor"), dict) else None
    domains = asics[0].get("domains") if (isinstance(asics, list) and len(asics) == 1
                                          and isinstance(asics[0], dict)) else None
    rate = _coerce_float(info.get("hashRate"))
    required = max(0.90 * expected, f * 1.80)
    if evidence is not None:
        evidence.update(hashrate_ghs=rate, required_ghs=required, error_pct=error,
                        max_error_pct=limits["error_pct"] * 0.5, current_a=output_current_amps(info, policy),
                        input_mv=input_voltage_mv(info), power_w=_coerce_float(info.get("power")),
                        asic_c=_coerce_float(info.get("temp")), vr_c=_coerce_float(info.get("vrTemp")))
    if not healthy:
        # Never copy arbitrary firmware fault text into the worker status.
        reason = reasons[0].split(":")[0] if reasons else "unavailable"
        return None, f"recovery health check failed ({reason})"
    if pool_disconnected(info):
        return None, "pool disconnected"
    if (not isinstance(domains, list) or len(domains) != 4
            or not all((_coerce_float(d) or 0) > 0 for d in domains)):
        return None, "missing or inactive ASIC domain"
    if min(map(float, domains)) < 0.75 * max(map(float, domains)):
        return None, "ASIC domain balance below 75%"
    # Single readings scatter. One just outside its limit, with every other check
    # satisfied, may be read again. No limit moves and nothing is written meanwhile.
    noisy = None
    if error is None or not 0 <= error <= limits["error_pct"] * 0.5:
        noisy = "error rate missing or outside the checkpoint limit"
        if error is None or not 0 <= error <= limits["error_pct"]:
            return None, noisy
    live_weather = _coerce_float(weather.get("temperature_c")) if weather.get("valid") else None
    old_weather = _coerce_float(proof.get("weather"))
    if old_weather is not None and live_weather is not None and live_weather > old_weather + 5:
        return None, "outdoor conditions warmed since checkpoint"
    power_limit = _checkpoint_power_limit_w(info, limits, timing.policy)
    watts = _coerce_float(info.get("power"))
    if evidence is not None:
        evidence["checkpoint_power_limit_w"] = power_limit
    if watts is None or watts <= 0 or isinstance(info.get("power"), bool):
        return None, "live checkpoint power unavailable"
    if watts >= power_limit:
        noisy = f"live power {watts:.3f} W must be below {power_limit:g} W to reconnect"
        if watts >= power_limit + CHECKPOINT_POWER_SCATTER_W:
            return None, noisy
    if (_upward_write_denial(info, v, f, policy, {
            "max_temp": min(limits["asic_c"] - 4, float(proof["asic"]) + 5),
            "max_vr_temp": min(limits["vr_c"] - 6, float(proof["vr"]) + 5),
            "hard_max_watts": power_limit + CHECKPOINT_POWER_SCATTER_W * (watts >= power_limit),
            "min_input_voltage_mv": tracker.policy.min_input_voltage_mv,
    }, verify_load=True) or not 0 < (output_current_amps(info, policy) or 0) < policy.warning_a * 0.98):
        return None, "insufficient live thermal or electrical headroom"
    if rate is None or rate < required:
        noisy = "live hashrate below checkpoint minimum"
        if rate is None or rate < 0.85 * max(expected, f * 2.04):
            return None, noisy
    if noisy:
        if evidence is not None:
            evidence["retry_sample"] = True
        return None, noisy
    return point, "verified recent checkpoint on the same miner boot"


def _next_bridge_frequency(
    current_frequency: int,
    minimum_frequency: int,
    runtime_max_frequency: int,
    step_mhz: int,
) -> int:
    """Return the next bounded bridge clock, including a possible no-op cap."""
    return min(
        int(minimum_frequency),
        int(current_frequency) + max(1, int(step_mhz)),
        int(runtime_max_frequency),
    )


def _bridge_cap_hold_note(
    bitaxe_ip: str,
    runtime_max_frequency: int,
    minimum_frequency: int,
) -> str:
    return (
        f"{bitaxe_ip} -> Safe-start bridge is holding at the recovery runtime "
        f"cap ({int(runtime_max_frequency)}MHz). The climb toward the "
        f"{int(minimum_frequency)}MHz optimization floor can resume when "
        "the cap rises or expires."
    )


def _build_commission_receipt(
    controller_status: dict,
    *,
    configured_bounds: dict,
    recovery_point: OperatingPoint,
    system_info: dict,
    session_id: str = "",
    observation: TuningObservation | None = None,
    device_id: str = "",
    current_capability_context: dict | None = None,
    now: float | None = None,
) -> dict:
    """Build the durable evidence summary consumed by Active startup."""
    now = time.time() if now is None else float(now)
    return {
        "version": COMMISSION_RECEIPT_VERSION,
        "issued_at_epoch": now,
        "issued_at_utc": datetime.fromtimestamp(now, timezone.utc).isoformat(
            timespec="milliseconds"
        ),
        "outcome": controller_status.get("outcome"),
        "device_id": device_id,
        "session_id": session_id,
        "attached_point": controller_status.get("attached_point"),
        "anchor_point": controller_status.get("anchor_point"),
        "trial_direction": controller_status.get("trial_direction"),
        "completed_trials": controller_status.get("completed_trials"),
        "successful_trials": controller_status.get("successful_trials"),
        "required_confirmations": controller_status.get("required_confirmations"),
        "configured_bounds": dict(configured_bounds),
        "recovery_point": recovery_point.as_dict(),
        "device_context": dict(
            current_capability_context or capability_context(system_info)
        ),
        "anchor_observation": observation.as_dict() if observation else None,
    }


def _failed_requested_point(
    info: dict,
    current_frequency: float,
    current_voltage: float,
) -> tuple[float, float, dict]:
    """Attribute a live crash to requested settings, retaining collapsed actuals."""
    requested_frequency = (
        _coerce_float((info or {}).get("frequency"))
        or _coerce_float(current_frequency)
        or 0.0
    )
    requested_voltage = (
        _coerce_float((info or {}).get("coreVoltage"))
        or _coerce_float(current_voltage)
        or 0.0
    )
    actual = {
        "frequency_mhz": _coerce_float((info or {}).get("actualFrequency")),
        "voltage_mv": _coerce_float((info or {}).get("coreVoltageActual")),
    }
    return requested_frequency, requested_voltage, actual


def _find_metrics_csv_for_mac(miner_mac: str, logs_dir: str = DEFAULT_LOGS_DIR):
    """Find canonical metrics for a miner, with read-only legacy fallback."""
    try:
        canonical = _metrics_csv_path("", miner_mac, logs_dir)
    except ValueError:
        return None
    if os.path.exists(canonical):
        return canonical

    # A deployment may call Apply Best before a tuner worker has had a chance to
    # perform the one-time identity migration. Continue to read the newest
    # nickname-keyed file, but never create new state under that nickname.
    norm_mac = _sanitize_mac_for_filename(miner_mac)
    pattern = os.path.join(logs_dir, f"autotune_metrics-*-{norm_mac}.csv")
    matches = glob.glob(pattern)
    if not matches:
        return None
    try:
        return max(matches, key=os.path.getmtime)
    except OSError:
        return sorted(matches)[0]


def _mad(values):
    """Median absolute deviation."""
    if not values:
        return 0.0
    med = statistics.median(values)
    return float(statistics.median([abs(v - med) for v in values]))


def _metrics_context(mac, capability, settings, current_policy):
    """Bind automatic reuse to one physical miner and one qualification policy."""
    evidence = [
        _normalize_mac(mac), capability.get("fingerprint"), OPTIMIZER_CRITERIA_VERSION,
        settings.get("hypertune_cooling_profile", "default"),
        settings.get("fan_telemetry_enabled", True),
        settings.get("hypertune_sustained_search_enabled", False),
        current_policy.warning_a if current_policy else None,
        current_policy.hard_limit_a if current_policy else None,
    ]
    # Keep historical evidence for unchanged defaults, but never mix a custom
    # exploration margin with a different qualification policy.
    fractions = power_fractions(settings)
    if fractions != power_fractions({}):
        evidence.append(fractions)
    return hashlib.sha256(json.dumps(evidence, allow_nan=False).encode()).hexdigest()[:24]


def _load_metrics_candidates(
    csv_path,
    min_freq=None,
    max_freq=None,
    min_volt=None,
    max_volt=None,
    max_temp=None,
    max_watts=None,
    max_vr_temp=None,
    max_error_pct=None,
    current_policy=None,
    profile_context=None,
):
    """Read a metrics CSV and return filtered candidate rows with rounded metrics.

    Shared by the selector functions below: applies basic sanity checks, hard
    outlier caps, optional freq/volt bounds, and MAD-based outlier filtering,
    then attaches rounded metrics to each row.

    Rounding rules (per spec):
      - Hashrate rounded to nearest 10 GH/s
      - Efficiency (J/TH) rounded to 2 decimals
    """
    if not csv_path or not os.path.exists(csv_path):
        return []

    raw = []
    now = time.time()
    last_window = {}
    with open(csv_path, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            # Brief timing diagnostics are never qualified historical targets.
            # A blank/missing marker is retained for pre-marker legacy logs.
            window_kind = str(row.get("window_kind") or "").strip().lower()
            if window_kind and window_kind != "qualification":
                continue
            if profile_context is not None:
                ended = _coerce_float(row.get("window_end_epoch"))
                duration = _coerce_float(row.get("window_duration_seconds"))
                if (row.get("profile_context") != profile_context or row.get("profile_eligible") != "1"
                        or ended is None or not 0 <= now - ended <= 86400
                        or duration is None or duration < 175 or window_kind != "qualification"):
                    continue
            if current_policy is not None:
                peak = current_policy.assess_amps(row.get("output_current_max_a"))
                if (window_kind != "qualification" or not peak.valid or not peak.current_a
                        or peak.pressure or row.get("collapsed_domain_indexes") not in (None, "", "[]")):
                    continue
            # New logs keep requested and actual values separately. Re-applying an
            # actual PLL/VCORE reading as though it were a request can select a
            # different physical point, so requested settings win when available.
            freq = _coerce_float(row.get("requested_frequency_mhz"))
            if freq is None:
                freq = _coerce_float(row.get("frequency_mhz"))
            volt = _coerce_float(row.get("requested_voltage_mv"))
            if volt is None:
                volt = _coerce_float(row.get("voltage_mv"))
            h = _coerce_float(row.get("hashrate_median_ghs"))
            if h is None:
                h = _coerce_float(row.get("hashrate_ghs"))
            if not freq or not volt or not h:
                continue

            # Basic sanity
            if h <= 0 or freq <= 0 or volt <= 0:
                continue

            # Hard outlier caps (protect against telemetry glitches)
            if h > MAX_REASONABLE_HASHRATE_GHS:
                continue

            # Optional bounds
            if min_freq is not None and freq < float(min_freq):
                continue
            if max_freq is not None and freq > float(max_freq):
                continue
            if min_volt is not None and volt < float(min_volt):
                continue
            if max_volt is not None and volt > float(max_volt):
                continue

            j = _coerce_float(row.get("joules_per_th"))
            err = _coerce_float(row.get("error_pct"))
            fan = _coerce_float(row.get("fan_speed_pct"))
            asic_temp = _coerce_float(row.get("asic_temp_c"))
            vr_temp = _coerce_float(row.get("vr_temp_c"))
            estimated_power = _coerce_float(row.get("power_w"))
            if estimated_power is None and j is not None:
                estimated_power = j * h / 1000.0

            # Efficiency sanity (ignore obviously broken values)
            if j is not None and (j < MIN_REASONABLE_J_PER_TH or j > MAX_REASONABLE_J_PER_TH):
                continue

            # Never re-apply a recorded profile known to exceed this miner's
            # configured safety/error limits. Missing legacy columns remain
            # eligible so older log files are still usable.
            if (
                max_temp not in (None, "")
                and asic_temp is not None
                and asic_temp >= float(max_temp)
            ):
                continue
            if (
                max_watts not in (None, "")
                and estimated_power is not None
                and estimated_power >= float(max_watts)
            ):
                continue
            if (
                max_vr_temp not in (None, "")
                and vr_temp is not None
                and vr_temp >= float(max_vr_temp)
            ):
                continue
            if (
                max_error_pct not in (None, "")
                and err is not None
                and err > float(max_error_pct)
            ):
                continue

            if profile_context is not None:
                # Require repeat evidence from distinct, non-overlapping windows.
                if (any(metric is None or metric <= 0 for metric in (asic_temp, vr_temp, estimated_power, j))
                        or err is None or err < 0 or not freq.is_integer() or not volt.is_integer()
                        or ended - duration < last_window.get((freq, volt), 0) - 0.01):
                    continue
                last_window[(freq, volt)] = ended
            raw.append({
                "freq": freq,
                "volt": volt,
                "hash": h,
                "joules": j if j is not None else float("inf"),
                "error": err if err is not None else float("inf"),
                "fan": fan if fan is not None else float("inf"),
                "asic_temp": asic_temp,
                "vr_temp": vr_temp,
                "estimated_power": estimated_power,
            })

    if not raw:
        return []

    # Robust outlier filtering (MAD-based) when we have enough points
    filtered = raw
    if len(raw) >= 8:
        hashes = [r["hash"] for r in raw if r["hash"] != float("inf")]
        effs = [r["joules"] for r in raw if r["joules"] not in (None, float("inf"))]

        h_med = statistics.median(hashes) if hashes else None
        h_mad = _mad(hashes) if hashes else 0.0

        e_med = statistics.median(effs) if effs else None
        e_mad = _mad(effs) if effs else 0.0

        # Allow generous range; we mainly want to catch absurd spikes.
        if h_med is not None and h_mad > 0:
            h_hi = h_med + 10 * h_mad
        elif h_med is not None and h_med > 0:
            # A zero MAD is common when most telemetry rows are identical. Keep
            # a single implausible spike from winning merely because dispersion
            # is zero, while still allowing substantial real tuning gains.
            h_hi = h_med * 2.0
        else:
            h_hi = None
        e_lo = (e_med - 10 * e_mad) if (e_med is not None and e_mad > 0) else None
        e_hi = (e_med + 10 * e_mad) if (e_med is not None and e_mad > 0) else None

        tmp = []
        for r in raw:
            if h_hi is not None and r["hash"] > h_hi:
                continue
            if r["joules"] != float("inf"):
                if e_lo is not None and r["joules"] < e_lo:
                    continue
                if e_hi is not None and r["joules"] > e_hi:
                    continue
            tmp.append(r)
        if tmp:
            filtered = tmp

    candidates = []
    for r in filtered:
        j = r["joules"]
        candidates.append({
            **r,
            "rounded_hash": int(_round_half_up(r["hash"] / 10.0, 0) * 10),
            "rounded_eff": _round_half_up(j, 2) if j != float("inf") else float("inf"),
        })
    return candidates


def _metrics_result(best):
    """Build the selector result dict from a candidate row."""
    return {
        "frequency_mhz": int(round(best["freq"])),
        "voltage_mv": int(round(best["volt"])),
        "hashrate_ghs": float(best["hash"]),
        "joules_per_th": float(best["joules"]) if best["joules"] != float("inf") else float("nan"),
        "error_pct": float(best["error"]) if best["error"] != float("inf") else float("nan"),
        "fan_speed_pct": float(best["fan"]) if best["fan"] != float("inf") else float("nan"),
        "rounded_hash": int(best["rounded_hash"]),
        "rounded_eff": float(best["rounded_eff"]) if best["rounded_eff"] != float("inf") else float("nan"),
        "visits": int(best.get("visits", 1)),
        "p10_hashrate_ghs": float(best.get("p10_hash", best["hash"])),
        "hashrate_mad_ghs": float(best.get("hash_mad", 0.0)),
    }


def _aggregate_metrics_candidates(candidates):
    """Aggregate repeat visits so one lucky window cannot become the champion."""
    groups = {}
    for candidate in candidates:
        key = (int(round(candidate["freq"])), int(round(candidate["volt"])))
        groups.setdefault(key, []).append(candidate)

    aggregated = []
    for (frequency, voltage), rows in groups.items():
        hashes = [row["hash"] for row in rows]
        finite_efficiencies = [
            row["joules"]
            for row in rows
            if row["joules"] not in (None, float("inf"))
        ]
        finite_errors = [
            row["error"]
            for row in rows
            if row["error"] not in (None, float("inf"))
        ]
        finite_fans = [
            row["fan"]
            for row in rows
            if row["fan"] not in (None, float("inf"))
        ]
        robust_hash = statistics.median(hashes)
        efficiency = (
            statistics.median(finite_efficiencies)
            if finite_efficiencies
            else float("inf")
        )
        error = (
            _percentile(finite_errors, 0.90)
            if finite_errors
            else float("inf")
        )
        fan = statistics.median(finite_fans) if finite_fans else float("inf")
        aggregated.append({
            **rows[0],
            "freq": frequency,
            "volt": voltage,
            "hash": robust_hash,
            "joules": efficiency,
            "error": error,
            "fan": fan,
            "rounded_hash": int(_round_half_up(robust_hash / 10.0, 0) * 10),
            "rounded_eff": (
                _round_half_up(efficiency, 2)
                if efficiency != float("inf")
                else float("inf")
            ),
            "visits": len(rows),
            "p10_hash": _percentile(hashes, 0.10) or robust_hash,
            "hash_mad": _mad(hashes),
        })
    return aggregated


def _select_best_settings_from_metrics_csv(
    csv_path: str,
    goal: str = "best_hashrate",
    min_freq=None,
    max_freq=None,
    min_volt=None,
    max_volt=None,
    max_temp=None,
    max_watts=None,
    max_vr_temp=None,
    max_error_pct=None,
    efficiency_hashrate_tolerance_pct=0.5,
    min_profile_visits=2,
    current_policy=None,
    profile_context=None,
):
    """Select best historical settings from a miner's metrics CSV.

    Goal options:
      - best_hashrate (default): max rounded hashrate, then min rounded J/TH, then min error
      - efficiency: min rounded J/TH, then max rounded hashrate, then min error
      - sound: min average fan speed, then max rounded hashrate, then min rounded J/TH, then min error
    """
    try:
        candidates = _load_metrics_candidates(
            csv_path,
            min_freq,
            max_freq,
            min_volt,
            max_volt,
            max_temp,
            max_watts,
            max_vr_temp,
            max_error_pct,
            current_policy=current_policy,
            profile_context=profile_context,
        )
        candidates = _aggregate_metrics_candidates(candidates)
        if not candidates:
            return None
        try:
            required_visits = max(1, int(min_profile_visits))
        except (TypeError, ValueError):
            required_visits = 2
        if profile_context is not None:
            required_visits = max(2, required_visits)
        repeated = [
            candidate
            for candidate in candidates
            if candidate.get("visits", 0) >= required_visits
        ]
        if repeated or current_policy is not None:
            candidates = repeated
        if not candidates:
            return None

        goal = (goal or "best_hashrate").strip().lower()
        if goal not in ("best_hashrate", "efficiency", "sound"):
            goal = "best_hashrate"

        if goal == "efficiency":
            best_hash = max(candidate["hash"] for candidate in candidates)
            try:
                tolerance_pct = max(0.0, float(efficiency_hashrate_tolerance_pct))
            except (TypeError, ValueError):
                tolerance_pct = 0.5
            floor = best_hash * (1.0 - tolerance_pct / 100.0)
            noninferior = [
                candidate for candidate in candidates if candidate["hash"] >= floor
            ]
            candidates = noninferior or candidates
            candidates.sort(
                key=lambda r: (
                    r["rounded_eff"],
                    -r["p10_hash"],
                    r["error"],
                    -r["visits"],
                )
            )
        elif goal == "sound":
            candidates.sort(key=lambda r: (r["fan"], -r["rounded_hash"], r["rounded_eff"], r["error"], -r["visits"]))
        else:
            candidates.sort(
                key=lambda r: (
                    -r["rounded_hash"],
                    -r["p10_hash"],
                    r["rounded_eff"],
                    r["error"],
                    -r["visits"],
                )
            )

        return _metrics_result(candidates[0])
    except Exception:
        return None


def _select_settings_near_target_hashrate_from_metrics_csv(
    csv_path: str,
    target_hashrate_ghs: float,
    tolerance_pct: float = 3.0,
    min_freq=None,
    max_freq=None,
    min_volt=None,
    max_volt=None,
    max_temp=None,
    max_watts=None,
    max_vr_temp=None,
    max_error_pct=None,
):
    """Select settings near a target hashrate, prioritizing best efficiency (lowest J/TH).

    Intended for flatline recovery: filters rows to a tolerance band around the
    target (widening if nothing matches), then falls back to the closest points.
    """
    try:
        try:
            target_hashrate_ghs = float(target_hashrate_ghs)
        except Exception:
            return None
        if target_hashrate_ghs <= 0:
            return None

        candidates_all = [
            {**c, "abs_diff": abs(c["hash"] - target_hashrate_ghs)}
            for c in _load_metrics_candidates(
                csv_path,
                min_freq,
                max_freq,
                min_volt,
                max_volt,
                max_temp,
                max_watts,
                max_vr_temp,
                max_error_pct,
            )
        ]
        if not candidates_all:
            return None

        # Widen tolerance if we have no hits.
        chosen = None
        for tol in [float(tolerance_pct), 5.0, 8.0]:
            tol_abs = target_hashrate_ghs * (tol / 100.0)
            hits = [c for c in candidates_all if c["abs_diff"] <= tol_abs]
            if hits:
                chosen = hits
                break

        # If still nothing, pick the closest point overall, then use efficiency
        # and error rate only as tie-breakers.
        if not chosen:
            candidates_all.sort(
                key=lambda c: (
                    c["abs_diff"],
                    c["rounded_eff"],
                    c["error"],
                    -c["rounded_hash"],
                )
            )
            chosen = candidates_all
        else:
            # Within the target band, prefer efficiency and then closeness.
            chosen.sort(
                key=lambda c: (
                    c["rounded_eff"],
                    c["abs_diff"],
                    c["error"],
                    -c["rounded_hash"],
                )
            )
        best = chosen[0]

        result = _metrics_result(best)
        result["abs_diff"] = float(best["abs_diff"])
        return result
    except Exception:
        return None


def _wait_for_hashrate_recovery(
    bitaxe_ip: str,
    wait_seconds: float = 300.0,
    min_hashrate_ghs: float = 1000.0,
    poll_interval: float = 5.0,
    stop_event=None,
    expected_hashrate_ghs: float = None,
    recovery_frequency: float = None,
    recovery_voltage: float = None,
    policy: RecoveryPolicy = None,
    output_current_policy=None,
    poll_check=None,
):
    """Verify sustained, fault-free mining after a recovery restart.

    Unlike the former single-poll check, rejected shares never count as recovery and
    healthy telemetry must remain continuous for policy.verify_seconds.  Returns a
    tuple of ``(success, last_info, reasons)``.
    """
    policy = policy or RecoveryPolicy(
        verify_seconds=10,
        boot_timeout_seconds=max(30, int(wait_seconds)),
        poll_seconds=max(1, int(poll_interval)),
    )
    timeout = max(float(wait_seconds), float(policy.boot_timeout_seconds))
    try:
        end = time.monotonic() + timeout
    except Exception:
        end = time.monotonic() + 300.0

    expected = _coerce_float(expected_hashrate_ghs)
    if expected is None or expected <= 0:
        # Preserve backwards compatibility for callers that supplied only the old
        # absolute minimum: make the policy ratio resolve to that threshold.
        ratio = max(policy.min_hashrate_ratio, 0.01)
        expected = (_coerce_float(min_hashrate_ghs) or 1000.0) / ratio
    recovery_frequency = _coerce_float(recovery_frequency) or 1.0
    recovery_voltage = _coerce_float(recovery_voltage) or 1.0
    healthy_since = None
    last_info = None
    last_reasons = ["miner did not return before the recovery timeout"]
    accepted_baseline = None
    accepted_progress = False

    while not (stop_event and stop_event.is_set()) and time.monotonic() < end:
        info = get_system_info(bitaxe_ip)
        problem = poll_check(info) if poll_check else None
        if isinstance(problem, CrashSignal):
            # A new hard fault must return directly to the sample loop,
            # without spending the boot timeout or another restart attempt.
            return False, info, [problem]
        if isinstance(info, dict):
            last_info = info
            accepted = _get_first_int(info, _ACCEPTED_KEYS)
            if accepted is not None:
                if accepted_baseline is None or accepted < accepted_baseline:
                    accepted_baseline = accepted
                elif accepted > accepted_baseline:
                    accepted_progress = True

            healthy, reasons = evaluate_recovery_health(
                info,
                expected_hashrate=expected,
                recovery_frequency=recovery_frequency,
                recovery_voltage=recovery_voltage,
                policy=policy,
                output_current_policy=output_current_policy,
            )
            if problem:
                healthy = False
                reasons = [*reasons, problem]
            last_reasons = reasons
            if healthy:
                if healthy_since is None:
                    healthy_since = time.monotonic()
                if time.monotonic() - healthy_since >= policy.verify_seconds:
                    # Accepted progress strengthens the evidence and is recorded by
                    # callers, but is not mandatory because pool share cadence can
                    # exceed the verification interval. Rejected progress alone is
                    # deliberately ignored.
                    return True, last_info, []
            else:
                healthy_since = None
        else:
            healthy_since = None
            last_reasons = ["telemetry unavailable during recovery verification"]

        if stop_event:
            stop_event.wait(policy.poll_seconds)
        else:
            time.sleep(policy.poll_seconds)
    if accepted_progress and last_reasons:
        last_reasons = list(last_reasons) + ["accepted shares progressed but health checks did not remain stable"]
    return False, last_info, last_reasons


def load_scaling_table():
    try:
        table_path = os.path.join(APP_DIR, "cpu_voltage_scaling_safeguards.csv")
        rows = []
        with open(table_path, "r", encoding="utf-8-sig", newline="") as table_file:
            reader = csv.DictReader(table_file)
            for source_row in reader:
                row = {}
                for key, value in source_row.items():
                    normalized_key = key.strip().lower().replace(" ", "_")
                    number = _coerce_float(value)
                    if number is None:
                        row[normalized_key] = value
                    elif number.is_integer():
                        row[normalized_key] = int(number)
                    else:
                        row[normalized_key] = number
                if "frequency_(mhz)" in row:
                    rows.append(row)
        return sorted(rows, key=lambda row: row["frequency_(mhz)"])
    except Exception as e:
        print(f"Failed to load CPU scaling table: {e}")
        return []

def get_target_hashrate_for_freq(freq, tier_list):
    """Return target hashrate (in GH/s) for a given frequency from tier list (CSV stores GH/s)."""
    if not tier_list:
        return None

    sorted_tiers = sorted(tier_list, key=lambda x: x["frequency_(mhz)"])
    for tier in reversed(sorted_tiers):
        if freq >= tier["frequency_(mhz)"]:
            return tier.get("target_hashrate", None)

    # If below the lowest tier, use the lowest tier's target
    return sorted_tiers[0].get("target_hashrate", None)


def get_system_info(bitaxe_ip):
    """Fetch system info from Bitaxe API."""
    try:
        bitaxe_ip = normalize_miner_host(bitaxe_ip)
        response = requests.get(
            f"http://{bitaxe_ip}/api/system/info",
            timeout=10,
            allow_redirects=False,
        )
        if response.is_redirect:
            return f"Error fetching system info from {bitaxe_ip}: redirects are not allowed"
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            return f"Error fetching system info from {bitaxe_ip}: response was not a JSON object"
        return data
    except (requests.exceptions.RequestException, ValueError) as e:
        return f"Error fetching system info from {bitaxe_ip}: {e}"


def get_asic_info(bitaxe_ip):
    """Fetch model defaults/options used to establish a conservative recovery pair."""
    try:
        bitaxe_ip = normalize_miner_host(bitaxe_ip)
        response = requests.get(
            f"http://{bitaxe_ip}/api/system/asic",
            timeout=10,
            allow_redirects=False,
        )
        if response.is_redirect:
            return f"Error fetching ASIC info from {bitaxe_ip}: redirects are not allowed"
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            return f"Error fetching ASIC info from {bitaxe_ip}: response was not a JSON object"
        return data
    except (requests.exceptions.RequestException, ValueError) as e:
        return f"Error fetching ASIC info from {bitaxe_ip}: {e}"

def _exploration_budget(info, configured, miner=None):
    """Honor higher budgets only when explicitly saved for this miner via live limits."""
    reported = _coerce_float(info.get("maxPower")) if isinstance(info, dict) else None
    if resolve_output_current_policy(info):
        reference = min(reported, GAMMA_REFERENCE_W) if reported and reported > 0 else GAMMA_REFERENCE_W
        if (miner and miner.get("mode") == "active" and supports_extended_limits(info)
                and configured and GAMMA_REFERENCE_W < float(configured) <= GAMMA_EXTENDED_W
                and miner.get("gamma601_live_budget_w") == float(configured)
                and _coerce_float(miner.get("max_watts")) == float(configured)):
            reference = GAMMA_EXTENDED_W
        return min(reference, float(configured)) if configured else reference
    return configured


def _upward_write_denial(info, core_voltage, frequency, current_policy=None, safety_limits=None,
                         *, verify_load=False):
    """Last-mile current/fault gate; a safe reduction must remain possible."""
    if not isinstance(info, dict):
        return "fresh device telemetry unavailable"
    live_frequency = _coerce_float(info.get("frequency"))
    live_voltage = _coerce_float(info.get("coreVoltage"))
    if not live_frequency or not live_voltage or live_frequency <= 0 or live_voltage <= 0:
        return "live requested frequency/voltage unavailable"
    if not verify_load and frequency <= live_frequency and core_voltage <= live_voltage:
        return None
    if any(_active_telemetry_flag(info.get(key)) for key in (
        "power_fault", "powerFault", "hardware_fault", "hardwareFault", "asicFault", "miningPaused", "overheat_mode"
    )):
        return "firmware fault or pause prohibits an upward setting change"
    actual_voltage = _coerce_float(info.get("coreVoltageActual"))
    live_hash = _coerce_float(info.get("hashRate"))
    if actual_voltage is None or actual_voltage < live_voltage * 0.75 or live_hash is None or live_hash <= 0:
        return "live voltage/hash does not establish an energized, mining ASIC"
    limits = safety_limits or {}
    for field, key in (("temp", "max_temp"), ("vrTemp", "max_vr_temp"), ("power", "hard_max_watts")):
        limit = _coerce_float(limits.get(key))
        value = _coerce_float(info.get(field))
        if limit is not None and (value is None or value < 0 or value >= limit):
            return f"fresh {field} telemetry is invalid or reaches the {limit:g} hard limit"
    minimum_input = _coerce_float(limits.get("min_input_voltage_mv"))
    if minimum_input is not None:
        value = input_voltage_mv(info)
        if value is None or value < minimum_input:
            return "fresh input voltage is invalid or below the safety floor"
    policy = current_policy or resolve_output_current_policy(info)
    if policy is not None:
        if (policy.warning_a > GAMMA_WARNING_A
                or (_coerce_float(limits.get("power_budget_w")) or 0) > GAMMA_REFERENCE_W
                or limits.get("extended_budget")) and not supports_extended_limits(info):
            return "fresh board telemetry no longer supports the extended limits"
        if pool_disconnected(info):
            return "pool is disconnected"
        if not verify_load and not _setting_matches(info, live_frequency, live_voltage, measured=True):
            return "live measured frequency or core voltage is missing or inconsistent"
        assessment = assess_output_current(info, policy)
        if not assessment.valid or assessment.pressure or assessment.hard_fault:
            return "; ".join(assessment.reasons)
        if frequency > live_frequency or core_voltage > live_voltage:
            forecast = limits.get("current_forecast") or CurrentForecast()
            estimate = forecast.predict(
                max(assessment.current_a, limits.get("window_peak_a") or 0),
                live_frequency, live_voltage, frequency, core_voltage, limits.get("current_slope"),
            )
            if estimate is None or estimate >= policy.warning_a:
                return "predicted regulator current lacks headroom below the exploration limit"
            power_budget = limits.get("power_budget_w")
            if power_budget is not None:
                watts = _coerce_float(info.get("power"))
                if watts is None or watts <= 0:
                    return "live board power is unavailable for the projected load"
                estimate_w = projected_power_w(
                    max(watts, limits.get("window_peak_w") or 0),
                    live_frequency, live_voltage, frequency, core_voltage, limits.get("power_slope"),
                )
                if estimate_w is None or estimate_w >= power_budget:
                    return "projected board power lacks headroom below the exploration budget"
        fine = limits.get("fine_step_mhz")
        if limits.get("staged_step") and (
                core_voltage - live_voltage > 5 or frequency - live_frequency > 5
                or (frequency != live_frequency and core_voltage != live_voltage)):
            return "sustained search requires a single 5 MHz or 5 mV step"
        if limits.get("saved_point") and (
                core_voltage - live_voltage > 5 or frequency - live_frequency > 25
                or (core_voltage > live_voltage and frequency != live_frequency)
                or (frequency > live_frequency and core_voltage != live_voltage)):
            return "saved point requires a guarded ramp through Active tuning"
        if fine and frequency - live_frequency > current_step_limit(
            assessment.current_a, policy.warning_a, fine
        ):
            return "fresh regulator current no longer supports the proposed frequency step"
    return None


def _hard_load_reason(info, policy, limits):
    """Use actual readings only. Missing data and a soft warning cannot trigger a pause."""
    for key, label, threshold in (
        ("temp", "ASIC temperature", limits["asic_c"]), ("vrTemp", "regulator temperature", limits["vr_c"]),
        ("power", "power", limits["hard_power_w"]),
    ):
        value = _coerce_float(info.get(key))
        if value is not None and threshold and value >= threshold:
            return label + " still at or above the hard limit"
    if policy and assess_output_current(info, policy).hard_fault:
        return "regulator output current still at or above the hard limit"
    return ""


def _request_emergency_pause(ip, mac, fingerprint, policy, limits):
    """Request firmware power-down only on a fresh, matching, still unsafe miner."""
    live = get_system_info(ip)
    if (not verified_mining_pause(live) or live["miningPaused"]
            or _normalize_mac(live.get("macAddr") or live.get("mac")) != mac
            or capability_context(live)["fingerprint"] != fingerprint
            or not _hard_load_reason(live, policy, limits)):
        return "Pause not dispatched. Fresh identity, firmware or hard limit could not be confirmed."
    try:
        response = requests.post(f"http://{normalize_miner_host(ip)}/api/system/pause",
                                 timeout=4, allow_redirects=False)
        if response.is_redirect:
            return "Pause request redirected and refused."
        response.raise_for_status()
        return "Firmware acknowledged pause. Waiting for ASIC power-down readback."
    except (requests.exceptions.RequestException, ValueError):
        return "Pause acknowledgement unavailable. Check local power and cooling immediately."


def _setting_reference(info):
    if not isinstance(info, dict):
        return {}
    return {k: _coerce_float(info.get(k)) for k in
            ("frequency", "coreVoltage", "actualFrequency", "coreVoltageActual")}


def _measured_motion(prior, measured_before, target, reading, minimum):
    """Require a directional response on each requested change."""
    if prior is None or measured_before is None or prior <= 0 or measured_before <= 0:
        return False
    movement = (reading - measured_before) * (1 if target > prior else -1)
    return target == prior or movement >= max(minimum, abs(target - prior) * 0.35)


def _setting_matches(info, frequency, voltage, *, measured=False, previous=None):
    """Check requested registers and optionally corroborate them with sensors."""
    if not isinstance(info, dict):
        return False
    for key, target, tolerance in (("frequency", frequency, 0.5), ("coreVoltage", voltage, 1.0)):
        value = _coerce_float(info.get(key))
        if value is None or value <= 0 or abs(value - target) >= tolerance:
            return False
    if measured:
        actual = _coerce_float(info.get("actualFrequency"))
        vcore = _coerce_float(info.get("coreVoltageActual"))
        if actual is None or vcore is None or abs(actual - frequency) > 5 or abs(vcore - voltage) > 30:
            return False
        if resolve_output_current_policy(info) and not clock_matches(frequency, actual, gamma601=True):
            return False
        if previous:
            for key, sensor, target, reading, minimum in (
                ("frequency", "actualFrequency", frequency, actual, 0.5),
                ("coreVoltage", "coreVoltageActual", voltage, vcore, 1.0),
            ):
                prior = _coerce_float(previous.get(key))
                measured_before = _coerce_float(previous.get(sensor))
                if not _measured_motion(prior, measured_before, target, reading, minimum):
                    return False
    return True


class _BootRollbackProof:
    """Requalify the exact safe pair after a Gamma startup-clock observation.

    ESP-Miner v2.15.4 initializes actualFrequency to 50 MHz even when
    frequency still holds the pre-boot request. A downshift from that
    transient reading cannot demonstrate reversal of the old request.
    Neither can a clock that had already left its own request: AxeOS winds
    it down for several seconds before it cuts VCORE after losing the pool.
    A reading taken with the regulator off cannot either, on any clock.
    Keep ordinary movement checks for all other references and axes.
    """

    def __init__(self):
        self.reset()

    def reset(self):
        self.start = self.last = None

    def observe(self, info, reference, target, *, safe_pair, policy, current_policy,
                expected_ghs, limits, now, poll_seconds):
        """Return None for an inapplicable/failed check, False while gathering proof."""
        f, v = target.frequency_mhz, target.voltage_mv
        ref = reference or {}
        prior_f = _coerce_float(ref.get("frequency"))
        prior_v = _coerce_float(ref.get("coreVoltage"))
        clock = _coerce_float(ref.get("actualFrequency"))
        measured_v = _coerce_float(ref.get("coreVoltageActual"))
        actual_v = _coerce_float(info.get("coreVoltageActual"))
        unpowered = core_unpowered(ref)
        drifting = bool(clock and prior_f and 50 <= clock < prior_f - 5)
        if (not current_policy or not policy.enabled or not supports_extended_limits(info)
                or (f, v) != safe_pair or not (unpowered or drifting)
                or not prior_f or not 50 < f <= prior_f or (f == prior_f and not unpowered)
                or not prior_v or prior_v < v
                or not _setting_matches(info, f, v, measured=True)
                or not (unpowered or _measured_motion(prior_v, measured_v, v, actual_v, 1.0))
                or _upward_write_denial(info, v, f, current_policy, limits, verify_load=True)
                or not evaluate_recovery_health(info, expected_ghs, f, v, policy, current_policy)[0]):
            self.reset()
            return None
        uptime, accepted, rejected = (info.get(k) for k in
                                      ("uptimeSeconds", "sharesAccepted", "sharesRejected"))
        if (not all(type(n) is int and n >= 0 for n in (uptime, accepted, rejected))
                or not uptime or (_coerce_float(info.get("power")) or 0) <= 0):
            self.reset()
            return None
        key = (f, v, prior_f, prior_v, clock, measured_v)
        if self.last is not None:
            last_at, last_up, last_accepted, last_rejected, old_key = self.last
            if (key != old_key or not 0 < now - last_at <= 1.75 * poll_seconds
                    or not 0 < uptime - last_up <= 2 * poll_seconds
                    or abs((uptime - last_up) - (now - last_at)) > 2
                    or accepted < last_accepted or rejected != last_rejected):
                self.reset()
        self.last = (now, uptime, accepted, rejected, key)
        if self.start is None:
            self.start = (now, uptime, accepted)
        since, first_up, first_accepted = self.start
        return (min(now - since, uptime - first_up) >= max(120, policy.verify_seconds)
                and accepted > first_accepted)


def _reopen_bridge_frontier(optimizer, timing_margin, observation, min_freq, now):
    """Resume a climb that stopped below the tuning range after repeated failures.

    Without this the stopping point is held as today's maximum until the worker
    restarts, even if a passing condition caused both failures.
    """
    adopted = optimizer.frontier_adoption
    if (not adopted or not optimizer.sustained_search or optimizer.phase != TunePhase.HOLD
            or optimizer.role != TrialRole.CHAMPION
            or observation.point.frequency_mhz >= int(min_freq)):
        return False
    blocked = OperatingPoint(**adopted["blocked_candidate"])
    if not timing_margin.release_bridge_frontier(observation, blocked, now=now):
        return False
    optimizer.reset(observation.point, f"Trying the climb past {blocked.frequency_mhz}MHz again")
    return True


def _confirmed_clock(optimizer, info):
    """Attribute time only at a qualified point with matching registers and sensors."""
    point = optimizer.champion
    if (point and point in (optimizer.maximum_champion, optimizer.efficiency_champion)
            and not optimizer.voltage_bridge_origin and not optimizer.frontier_adoption
            and _setting_matches(info, point.frequency_mhz, point.voltage_mv, measured=True)):
        return point.frequency_mhz
    return None


def _reduction_reference(previous, info, target):
    """When undoing an increase, prove reversal of any actual movement we saw."""
    before = dict(previous or {})
    observed = _setting_reference(info)
    for key, sensor, desired, minimum in (
        ("frequency", "actualFrequency", target.frequency_mhz, 0.5),
        ("coreVoltage", "coreVoltageActual", target.voltage_mv, 1.0),
    ):
        prior = _coerce_float(before.get(sensor))
        request, actual = observed.get(key), observed.get(sensor)
        if (request and request > desired and actual and prior
                and actual - prior >= max(minimum, (request - desired) * 0.35)):
            before[key], before[sensor] = request, actual
    return before


def _verify_saved_point(ip, point, mac, fingerprint, policy, limits, timeout, previous):
    """Require two consecutive healthy post-write polls before saving a startup point."""
    deadline = time.monotonic() + timeout
    consecutive = 0
    reason = "readback did not settle"
    while time.monotonic() < deadline:
        info = get_system_info(ip)
        if isinstance(info, dict):
            if (_normalize_mac(info.get("macAddr") or info.get("mac")) != mac
                    or capability_context(info).get("fingerprint") != fingerprint):
                return "device identity or firmware changed"
            reason = _upward_write_denial(
                info, point.voltage_mv, point.frequency_mhz, policy, limits, verify_load=True,
            )
            if reason:
                return reason
        if _setting_matches(info, point.frequency_mhz, point.voltage_mv, measured=True, previous=previous):
            consecutive += 1
            if consecutive >= 2 and time.monotonic() <= deadline:
                return None
        else:
            consecutive = 0
        time.sleep(min(2.0, max(0.0, deadline - time.monotonic())))
    return reason or "readback did not settle"


def _capture_regulator_fault_evidence(bitaxe_ip):
    """Best-effort bounded pre-restart evidence, never raw firmware log text.

    Logs can retain an older fault, so this is diagnostic evidence, not a live
    control input. Only recognized register values/fault labels are persisted.
    """
    evidence = {"source": "firmware_log", "historical_possible": True,
                "registers": [], "fault_labels": [], "available": False}
    response = None
    try:
        host = normalize_miner_host(bitaxe_ip)
        deadline = time.monotonic() + 2.0
        response = requests.get(
            f"http://{host}/api/system/logs", timeout=(0.5, 0.5),
            allow_redirects=False, stream=True,
        )
        if response.is_redirect:
            return evidence
        response.raise_for_status()
        chunks, size = [], 0
        for chunk in response.iter_content(chunk_size=8192):
            if time.monotonic() >= deadline or size >= 262144:
                evidence["truncated"] = True
                break
            if chunk:
                chunk = chunk[:262144 - size]
                chunks.append(chunk)
                size += len(chunk)
        body = b"".join(chunks).decode("utf-8", errors="replace")
        # Do not retain arbitrary lines: even regulator messages may contain
        # unexpected data on unreviewed firmware.
        labels = set()
        for line in body.splitlines():
            if "TPS546:" not in line:
                continue
            match = re.search(r"TPS546:\s+(?:TPS546\s+)?(IOUT\s+)?Status:\s*(?:0x)?([0-9A-Fa-f]{1,4})\b", line)
            if match:
                evidence["registers"].append({
                    "register": "STATUS_IOUT" if match.group(1) else "STATUS_WORD",
                    "value_hex": match.group(2).upper(),
                })
            lower = line.lower()
            for token, label in (("output overcurrent fault", "output_overcurrent_fault"),
                                 ("iout overcurrent fault", "output_overcurrent_fault"),
                                 ("iout overcurrent warning", "output_overcurrent_warning"),
                                 ("regulator is turned off", "regulator_off")):
                if token in lower:
                    labels.add(label)
        evidence["registers"] = evidence["registers"][-32:]
        evidence["fault_labels"] = sorted(labels)
        evidence["available"] = True
    except (requests.exceptions.RequestException, ValueError, TypeError):
        pass
    finally:
        if response is not None:
            response.close()
    return evidence


def _gamma602_trial_denial(info, core_voltage, frequency, limits):
    """Additional checks for Active 602 trials after the shared device checks."""
    live_frequency = _coerce_float(info.get("frequency"))
    live_voltage = _coerce_float(info.get("coreVoltage"))
    if not live_frequency or not live_voltage:
        return "602 requested settings missing"
    if frequency <= live_frequency and core_voltage <= live_voltage:
        return None
    # No verified regulator current units on the 602. Validate the actual
    # load and the single proposed step again from the pre-PATCH sample.
    if (frequency - live_frequency > 5 or core_voltage - live_voltage > 5
            or (frequency != live_frequency and core_voltage != live_voltage)):
        return "602 exploration requires a single 5 MHz or 5 mV step"
    if pool_disconnected(info) or not _setting_matches(info, live_frequency, live_voltage, measured=True):
        return "602 pool or measured setting is no longer valid"
    minimum_rpm = limits.get("minimum_fan_rpm")
    if minimum_rpm is not None and (_coerce_float(info.get("fanrpm")) or 0) < minimum_rpm:
        return "602 fan tachometer is below the configured minimum"
    error = _coerce_float(_get_first(info, ("errorPercentage", "error_percentage")))
    if error is None or not 0 <= error <= limits["error_limit"]:
        return "602 live hardware error rate is unavailable or above the limit"
    watts = _coerce_float(info.get("power"))
    peak = _coerce_float(limits.get("window_peak_w"))
    slope = _coerce_float(limits.get("power_slope"))
    if not watts or watts <= 0 or not peak or peak <= 0 or slope is None:
        return "602 power evidence is incomplete"
    projected = projected_power_w(max(watts, peak), live_frequency, live_voltage,
                                  frequency, core_voltage, slope)
    if projected is None or projected >= limits["power_budget_w"]:
        return "projected 602 board power lacks headroom below the trial budget"
    return None


def apply_system_settings(bitaxe_ip, core_voltage, frequency, *,
                          output_current_policy=None, expected_mac=None,
                          expected_context_fingerprint=None, safety_limits=None,
                          reduction_only=False, write_evidence=None, expected_before=None,
                          stop_event=None):
    """Set system parameters via Bitaxe API. Returns (success, message)."""
    settings = {"coreVoltage": core_voltage, "frequency": frequency}
    try:
        bitaxe_ip = normalize_miner_host(bitaxe_ip)
        # All callers (startup, optimizer, recovery, and apply-best) pass through
        # this fresh check; a last window's average is not write authorization.
        live_info = get_system_info(bitaxe_ip)
        if expected_mac and (
            not isinstance(live_info, dict)
            or _normalize_mac(live_info.get("macAddr") or live_info.get("mac")) != expected_mac
        ):
            return False, f"{bitaxe_ip} -> Error setting system settings: live identity changed"
        if expected_context_fingerprint and (
            not isinstance(live_info, dict)
            or capability_context(live_info).get("fingerprint") != expected_context_fingerprint
        ):
            return False, f"{bitaxe_ip} -> Error setting system settings: firmware context changed"
        if expected_before is not None and not _setting_matches(
                live_info, expected_before.frequency_mhz, expected_before.voltage_mv):
            return False, f"{bitaxe_ip} -> Device settings changed before the request"
        if reduction_only and (
            not isinstance(live_info, dict)
            or (_coerce_float(live_info.get("frequency")) or 0) < frequency
            or (_coerce_float(live_info.get("coreVoltage")) or 0) < core_voltage
        ):
            return False, f"{bitaxe_ip} -> Refusing to raise either setting during rollback"
        denied = _upward_write_denial(live_info, core_voltage, frequency, output_current_policy, safety_limits)
        prior = (safety_limits or {}).get("ramp_reference")
        if not denied and prior is not None:
            fresh = Reading.capture(time.time(), live_info, expected_before)
            if (not fresh or not 0 <= fresh.at - prior.at <= 5
                    or not 0 <= fresh.uptime - prior.uptime <= 6
                    or fresh.accepted < prior.accepted or fresh.rejected != prior.rejected
                    or fresh.error > safety_limits["error_limit"]
                    or fresh.ghs < expected_before.frequency_mhz * 2.04 * .5
                    or min(fresh.domains) < .4 * max(fresh.domains)):
                denied = "rapid ramp lost fresh work or counter continuity"
        if not denied and (safety_limits or {}).get("gamma602_trial"):
            denied = _gamma602_trial_denial(live_info, core_voltage, frequency, safety_limits)
        if denied:
            return False, f"{bitaxe_ip} -> Error setting system settings: {denied}"
        if stop_event is not None and stop_event.is_set():
            return False, f"{bitaxe_ip} -> Tuner stopped during readback. Settings request cancelled."
        if write_evidence is not None:
            write_evidence["previous"] = _setting_reference(live_info)
            write_evidence["in_flight"] = True
        response = requests.patch(
            f"http://{bitaxe_ip}/api/system",
            json=settings,
            timeout=10,
            allow_redirects=False,
        )
        if write_evidence is not None:
            write_evidence["in_flight"] = False
        if response.is_redirect:
            return False, f"{bitaxe_ip} -> Error setting system settings: redirects are not allowed"
        response.raise_for_status()
        return True, f"{bitaxe_ip} -> Settings acknowledged: Voltage = {core_voltage}mV, Frequency = {frequency}MHz"
    except (requests.exceptions.RequestException, ValueError) as e:
        return False, f"{bitaxe_ip} -> Error setting system settings: {e}"

def set_system_settings(bitaxe_ip, core_voltage, frequency):
    """Set system parameters via Bitaxe API dynamically (message-only wrapper)."""
    return apply_system_settings(bitaxe_ip, core_voltage, frequency)[1]

def apply_pool_settings(bitaxe_ip, pool):
    """Write a pool group's stratum settings to a miner. Returns (success, message).

    Blank fallback fields mirror the primary pool so the device is never left
    failing over to a stale previously-configured pool.  A reboot is required
    before the new stratum settings take effect. Detect the indexed pool API
    from telemetry and verify readback: newer firmware silently ignores legacy
    flat pool writes even while returning HTTP success.
    """
    primary_url = str(pool.get("stratumURL") or "").strip()
    primary_user = str(pool.get("stratumUser") or "").strip()
    try:
        primary_port = int(pool.get("stratumPort"))
    except (TypeError, ValueError):
        primary_port = 0
    if not primary_url or not primary_user or not 1 <= primary_port <= 65535:
        return False, (
            f"{bitaxe_ip} -> Pool group is incomplete; a primary stratum "
            "host, port, and user are required."
        )
    fallback_url = str(pool.get("fallbackStratumURL") or "").strip() or primary_url
    try:
        fallback_port = int(pool.get("fallbackStratumPort") or primary_port)
    except (TypeError, ValueError):
        fallback_port = primary_port
    fallback_user = str(pool.get("fallbackStratumUser") or "").strip() or primary_user
    settings = {
        "stratumURL": primary_url,
        "stratumPort": primary_port,
        "stratumUser": primary_user,
        "fallbackStratumURL": fallback_url,
        "fallbackStratumPort": fallback_port,
        "fallbackStratumUser": fallback_user,
    }
    primary_password = str(pool.get("stratumPassword") or "")
    if primary_password:
        settings["stratumPassword"] = primary_password
    fallback_password = str(pool.get("fallbackStratumPassword") or "") or primary_password
    if fallback_password:
        settings["fallbackStratumPassword"] = fallback_password
    try:
        bitaxe_ip = normalize_miner_host(bitaxe_ip)
        info = get_system_info(bitaxe_ip)
        if not isinstance(info, dict) or not info.get("stratumURL"):
            return False, f"{bitaxe_ip} -> Cannot read current pool settings; no pool changes sent."
        payload = settings
        indexed = "pools" in info
        if indexed:
            current_pools = info["pools"]
            primary_id = info.get("primaryPoolIndex")
            fallback_id = info.get("secondaryPoolIndex")
            if (
                not isinstance(current_pools, list)
                or type(primary_id) is not int or type(fallback_id) is not int
                or primary_id < 0 or fallback_id < 0 or primary_id == fallback_id
                or any(not isinstance(entry, dict) for entry in current_pools)
            ):
                return False, f"{bitaxe_ip} -> Invalid indexed pool configuration; no pool changes sent."
            updates = []
            for slot_id, prefix in ((primary_id, "stratum"), (fallback_id, "fallbackStratum")):
                matches = [entry for entry in current_pools if entry.get("id") == slot_id]
                if len(matches) != 1:
                    return False, f"{bitaxe_ip} -> Pool slot {slot_id} is missing or ambiguous; no pool changes sent."
                # Preserve protocol, TLS, difficulty, decoding, and masked-password
                # semantics. Update only the two selected slots, never extra pools.
                entry = dict(matches[0])
                for suffix in ("URL", "Port", "User", "Password"):
                    if prefix + suffix in settings:
                        entry["stratum" + suffix] = settings[prefix + suffix]
                updates.append(entry)
            payload = {"pools": updates}
        response = requests.patch(
            f"http://{bitaxe_ip}/api/system",
            json=payload,
            timeout=10,
            allow_redirects=False,
        )
        if response.is_redirect:
            return False, f"{bitaxe_ip} -> Error setting pool: redirects are not allowed"
        response.raise_for_status()
        readback = get_system_info(bitaxe_ip)
        verified = isinstance(readback, dict)
        if verified and indexed:
            actual_pools = readback.get("pools")
            verified = (
                isinstance(actual_pools, list)
                and all(isinstance(entry, dict) for entry in actual_pools)
                and readback.get("primaryPoolIndex") == primary_id
                and readback.get("secondaryPoolIndex") == fallback_id
            )
            if verified:
                for expected in updates:
                    matches = [entry for entry in actual_pools if entry.get("id") == expected["id"]]
                    verified = verified and len(matches) == 1 and all(
                        matches[0].get(key) == expected.get(key)
                        for key in ("stratumURL", "stratumPort", "stratumUser")
                    )
        elif verified:
            verified = all(readback.get(key) == value for key, value in settings.items()
                           if not key.endswith("Password"))
        if not verified:
            return False, (
                f"{bitaxe_ip} -> Pool update was not verified by readback; "
                "restart skipped. Check the miner's saved pool settings."
            )
        return True, (
            f"{bitaxe_ip} -> Applied pool '{pool.get('name') or primary_url}': "
            f"{primary_url}:{primary_port} (fallback {fallback_url}:{fallback_port}). "
            "A restart is required to connect to the new pool."
        )
    except (requests.exceptions.RequestException, ValueError) as e:
        return False, f"{bitaxe_ip} -> Error setting pool: {e}"

def test_pool_connection(pool, timeout_seconds=6.0):
    """Probe a pool group's stratum endpoint without touching any miner.

    Performs the same handshake a miner would — TCP connect, mining.subscribe,
    mining.authorize with the group's user — then briefly waits for a job
    notification.  Returns a JSON-safe result dict and never raises.
    """
    host = str(pool.get("stratumURL") or "").strip()
    user = str(pool.get("stratumUser") or "").strip()
    password = str(pool.get("stratumPassword") or "") or "x"
    try:
        port = int(pool.get("stratumPort"))
    except (TypeError, ValueError):
        port = 0
    result = {
        "host": host,
        "port": port,
        "ok": False,
        "connect_ok": False,
        "subscribe_ok": False,
        "authorize_ok": False,
        "job_received": False,
        "latency_ms": None,
        "message": "",
    }
    if not host or not 1 <= port <= 65535 or not user:
        result["message"] = "Pool group is missing a stratum host, port, or user."
        return result
    sock = None
    try:
        started = time.monotonic()
        sock = socket.create_connection((host, port), timeout=timeout_seconds)
        result["latency_ms"] = round((time.monotonic() - started) * 1000.0, 1)
        result["connect_ok"] = True
        sock.settimeout(timeout_seconds)
        reader = sock.makefile("r", encoding="utf-8", errors="replace")

        def send(payload):
            sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))

        def wait_for(pred, deadline):
            while time.monotonic() < deadline:
                try:
                    line = reader.readline()
                except socket.timeout:
                    return None
                if not line:
                    return None
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if message.get("method") == "mining.notify":
                    result["job_received"] = True
                if pred(message):
                    return message
            return None

        send({
            "id": 1,
            "method": "mining.subscribe",
            "params": ["bitaxe-temp-monitor-pooltest"],
        })
        reply = wait_for(
            lambda m: m.get("id") == 1, time.monotonic() + timeout_seconds
        )
        if not reply or reply.get("error"):
            result["message"] = "subscribe failed: " + (
                str(reply.get("error")) if reply else "no reply before timeout"
            )
            return result
        result["subscribe_ok"] = True

        send({"id": 2, "method": "mining.authorize", "params": [user, password]})
        reply = wait_for(
            lambda m: m.get("id") == 2, time.monotonic() + timeout_seconds
        )
        if not reply or reply.get("error") or reply.get("result") is not True:
            detail = (
                "no reply before timeout"
                if not reply
                else str(reply.get("error") or f"result={reply.get('result')!r}")
            )
            result["message"] = f"authorize failed for this stratum user: {detail}"
            return result
        result["authorize_ok"] = True

        if not result["job_received"]:
            wait_for(
                lambda m: m.get("method") == "mining.notify",
                time.monotonic() + min(3.0, timeout_seconds),
            )
        result["ok"] = True
        result["message"] = (
            f"{host}:{port} healthy — connect {result['latency_ms']:.0f} ms, "
            "subscribe OK, authorize OK"
            + (", job received" if result["job_received"] else ", no job seen yet")
        )
        return result
    except socket.timeout:
        result["message"] = f"timed out connecting to {host}:{port}"
        return result
    except OSError as exc:
        result["message"] = f"connection to {host}:{port} failed: {exc}"
        return result
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def select_and_apply_pool_for_coin(
    bitaxe_ip,
    coin,
    config,
    exclude_names=(),
    probe_hook=None,
    log_callback=None,
):
    """Live-test a coin's pool groups and apply the best healthy one.

    Candidates are evaluated one fee tier at a time (cheapest first); within a
    tier every candidate is stratum-tested and the healthy one with the lowest
    connect latency wins.  Returns (success, applied_group_name, message,
    tried) where tried lists 'name: reason' for every candidate skipped.
    """
    def _log(message, level="info"):
        if log_callback:
            log_callback(message, level)

    excluded = {str(name).lower() for name in exclude_names if name}
    candidates = [
        g for g in (config.get("pool_groups") or [])
        if isinstance(g, dict)
        and str(g.get("coin", "")).lower() == str(coin).lower()
        and str(g.get("name", "")).lower() not in excluded
    ]
    if not candidates:
        return False, None, f"no eligible pool groups are linked to coin '{coin}'", []

    tried = []
    tiers = {}
    for group in candidates:
        fee = group.get("fee_pct")
        key = float(fee) if isinstance(fee, (int, float)) else None
        tiers.setdefault(key, []).append(group)
    ordered_tiers = sorted(
        tiers.items(),
        key=lambda item: (item[0] is None, item[0] if item[0] is not None else 0.0),
    )
    for _fee, tier_groups in ordered_tiers:
        healthy = []
        for group in tier_groups:
            name = str(group.get("name"))
            resolved, resolve_error = resolve_pool_group_user(group, config)
            if resolve_error:
                if probe_hook:
                    probe_hook(name, {
                        "ok": False,
                        "primary": {
                            "ok": False,
                            "host": group.get("stratumURL"),
                            "port": group.get("stratumPort"),
                            "message": f"cannot test: {resolve_error}",
                        },
                        "fallback": None,
                    })
                tried.append(f"{name}: {resolve_error}")
                continue
            probe = test_pool_connection(resolved)
            if probe_hook:
                probe_hook(name, {"ok": probe["ok"], "primary": probe, "fallback": None})
            if probe["ok"]:
                latency = probe.get("latency_ms")
                healthy.append((
                    latency if isinstance(latency, (int, float)) else float("inf"),
                    name,
                    resolved,
                ))
            else:
                tried.append(f"{name}: {probe['message']}")
        if not healthy:
            continue
        healthy.sort(key=lambda item: (item[0], item[1].lower()))
        latency, name, resolved = healthy[0]
        for _, other_name, _ in healthy[1:]:
            tried.append(f"{other_name}: healthy, but higher latency than '{name}'")
        applied_ok, applied_msg = apply_pool_settings(bitaxe_ip, resolved)
        _log(applied_msg, "info" if applied_ok else "error")
        if not applied_ok:
            # The miner itself is unreachable; trying other pools cannot help.
            return False, None, applied_msg, tried
        restart_msg = restart_bitaxe(bitaxe_ip)
        restart_failed = "Error" in restart_msg
        _log(restart_msg, "error" if restart_failed else "warning")
        if restart_failed:
            return False, name, (
                f"{applied_msg} However, the restart failed: {restart_msg} "
                "Restart the miner manually to connect to the new pool."
            ), tried
        latency_text = f"{latency:.0f} ms" if latency != float("inf") else "n/a"
        return True, name, (
            f"Now mining {coin} on '{name}' "
            f"({resolved.get('stratumURL')}:{resolved.get('stratumPort')}, "
            f"connect {latency_text}). Restart initiated."
        ), tried
    detail = "; ".join(tried) if tried else "no candidates could be tested"
    return False, None, f"no healthy pool group is available for '{coin}': {detail}", tried


def restart_bitaxe(bitaxe_ip, planned=True, *, operator=False):
    """Restart the Bitaxe using the API."""
    try:
        bitaxe_ip = normalize_miner_host(bitaxe_ip)
        if planned:
            _register_planned_restart(bitaxe_ip, operator=operator)
        response = requests.post(
            f"http://{bitaxe_ip}/api/system/restart",
            timeout=10,
            allow_redirects=False,
        )
        if response.is_redirect:
            if planned:
                _clear_planned_restart(bitaxe_ip)
            return f"{bitaxe_ip} -> Error restarting system: redirects are not allowed"
        response.raise_for_status()
        return f"{bitaxe_ip} -> Restart initiated."
    except (requests.exceptions.RequestException, ValueError) as e:
        if planned:
            _clear_planned_restart(bitaxe_ip)
        return f"{bitaxe_ip} -> Error restarting system: {e}"


def _perform_crash_recovery(
    bitaxe_ip,
    tracker,
    signal,
    telemetry,
    failed_frequency,
    failed_voltage,
    recovery_expected_hashrate,
    log_callback,
    stop_event,
    apply_callback=None,
    restart_callback=None,
    event_callback=None,
    environment=None,
    poll_check=None,
):
    """Apply the safe pair, restart within budget, and verify sustained recovery."""
    tracker.record_crash(
        signal,
        failed_frequency=failed_frequency,
        failed_voltage=failed_voltage,
        telemetry=telemetry,
        environment=environment,
    )
    log_callback(
        f"{bitaxe_ip} -> CRASH RECOVERY [{signal.reason}]: {signal.message} "
        f"Quarantining {int(failed_frequency)}MHz/{int(failed_voltage)}mV; "
        f"runtime frequency cap is now {tracker.runtime_max_frequency}MHz.",
        "error",
    )
    if event_callback:
        event_callback(
            "crash_recovery_started",
            {
                "signal": signal.reason,
                "message": signal.message,
                "failed_frequency_mhz": failed_frequency,
                "failed_voltage_mv": failed_voltage,
                "manual_hold": signal.manual_hold,
                "runtime_max_frequency_mhz": tracker.runtime_max_frequency,
                "telemetry": safe_telemetry_snapshot(telemetry),
                "environment": environment or {},
            },
        )

    def apply_safe(reason):
        safe_frequency, safe_voltage = tracker.effective_safe_point()
        if apply_callback:
            return apply_callback(
                safe_voltage,
                safe_frequency,
                "crash_recovery",
                reason,
            )
        return apply_system_settings(
            bitaxe_ip,
            safe_voltage,
            safe_frequency,
        )

    if signal.manual_hold:
        applied_ok, applied_msg = apply_safe("manual recovery hold")
        log_callback(applied_msg, "warning" if applied_ok else "error")
        tracker.mark_manual_hold(signal.message, telemetry)
        return False, telemetry, signal.message

    safe_freq, safe_volt = tracker.effective_safe_point()
    last_info = telemetry
    last_reason = "recovery was not attempted"
    fault_evidence_captured = False

    while not stop_event.is_set() and tracker.restart_allowed():
        applied_ok, applied_msg = apply_safe("apply safe profile before recovery restart")
        log_callback(applied_msg, "warning" if applied_ok else "error")
        if not applied_ok:
            last_reason = "safe recovery profile could not be applied"
            break

        # Lower the load first. Read retained TPS evidence once, before the
        # restart can clear it; capture failure must never block containment.
        if (event_callback and not fault_evidence_captured
                and signal.reason in {"regulator_off", "output_overcurrent", "power_fault", "hardware_fault"}):
            fault_evidence_captured = True
            event_callback("regulator_fault_evidence", _capture_regulator_fault_evidence(bitaxe_ip))

        # Recovery-triggered resets are already accounted for by the recovery
        # state machine; do not register them as external planned restarts.
        restart_msg = (
            restart_callback(
                False,
                "crash_recovery",
                "restart after applying safe recovery profile",
            )
            if restart_callback
            else restart_bitaxe(bitaxe_ip, planned=False)
        )
        restart_ok = "Error" not in restart_msg
        log_callback(restart_msg, "warning" if restart_ok else "error")
        if not restart_ok:
            last_reason = restart_msg
            break
        tracker.record_restart()

        recovered, verified_info, reasons = _wait_for_hashrate_recovery(
            bitaxe_ip,
            wait_seconds=tracker.policy.boot_timeout_seconds,
            min_hashrate_ghs=max(1.0, recovery_expected_hashrate * tracker.policy.min_hashrate_ratio),
            poll_interval=tracker.policy.poll_seconds,
            stop_event=stop_event,
            expected_hashrate_ghs=recovery_expected_hashrate,
            recovery_frequency=safe_freq,
            recovery_voltage=safe_volt,
            policy=tracker.policy,
            output_current_policy=tracker.output_current_policy,
            poll_check=poll_check,
        )
        if verified_info:
            last_info = verified_info
        if recovered:
            tracker.mark_success(last_info)
            hold_text = f" {tracker.hold_reason}" if tracker.hold_reason else ""
            log_callback(
                f"{bitaxe_ip} -> Recovery verified at {safe_freq}MHz/{safe_volt}mV. "
                f"Optimization cooldown is active until "
                f"{datetime.fromtimestamp(tracker.cooldown_until).strftime('%Y-%m-%d %H:%M:%S')}."
                f"{hold_text}",
                "warning",
            )
            if event_callback:
                event_callback(
                    "crash_recovery_verified",
                    {
                        "frequency_mhz": safe_freq,
                        "voltage_mv": safe_volt,
                        "telemetry": safe_telemetry_snapshot(last_info),
                    },
                )
            return True, last_info, "recovery verified"

        if reasons and isinstance(reasons[0], CrashSignal):
            signal = reasons[0]
            tracker.mark_manual_hold(signal.message, last_info)
            log_callback(f"{bitaxe_ip} -> Recovery verification stopped. {signal.message}", "error")
            if event_callback:
                event_callback("recovery_verification_interrupted", {"reason": signal.reason, "manual_hold": True})
            return False, last_info, signal.message
        last_reason = "; ".join(reasons) if reasons else "recovery verification timed out"
        log_callback(
            f"{bitaxe_ip} -> Recovery restart did not verify: {last_reason}",
            "error",
        )

    if stop_event.is_set():
        last_reason = "recovery interrupted by stop request"
        append_recovery_event(
            tracker.event_path,
            {
                "event": "recovery_interrupted",
                "reason": last_reason,
                "telemetry": safe_telemetry_snapshot(last_info),
            },
        )
        log_callback(
            f"{bitaxe_ip} -> {last_reason}; the failed-profile cap and cooldown "
            "remain, but no persistent recovery-failure hold was added.",
            "warning",
        )
        return False, last_info, last_reason
    elif not tracker.restart_allowed():
        last_reason = (
            f"restart budget exhausted ({tracker.policy.max_restarts} restart(s) "
            f"per {tracker.policy.restart_window_seconds}s)"
        )
    if not (tracker.hold and not tracker.startup_release_allowed):
        tracker.mark_failed(last_reason, last_info)
    if event_callback:
        event_callback(
            "crash_recovery_failed",
            {
                "reason": last_reason,
                "telemetry": safe_telemetry_snapshot(last_info),
            },
        )
    log_callback(
        f"{bitaxe_ip} -> Automatic recovery failed; holding the safe profile and "
        f"requiring review. Reason: {last_reason}",
        "error",
    )
    return False, last_info, last_reason

def get_tier_voltage_for_freq(freq, tier_list):
    """Return voltage for the closest frequency in tier list."""
    sorted_tiers = sorted(tier_list, key=lambda x: x["frequency_(mhz)"])
    for tier in reversed(sorted_tiers):
        if freq >= tier["frequency_(mhz)"]:
            return tier["voltage"]
    return sorted_tiers[0]["voltage"]

# ---- Observation / Efficiency helpers ----
_ACCEPTED_KEYS = ["sharesAccepted", "acceptedShares", "accepted_shares", "shares_accepted", "accepted"]
_REJECTED_KEYS = ["sharesRejected", "rejectedShares", "rejected_shares", "shares_rejected", "rejected"]
_HWERROR_KEYS  = ["hwErrors", "HWErrors", "hw_errors", "hardwareErrors", "hardware_errors", "invalidShares", "invalid_shares"]
_ERROR_RATE_KEYS = ["errorRate", "error_rate", "hwErrorRate", "hw_error_rate", "invalidRate", "invalid_rate"]

def _coerce_float(value):
    try:
        if value is None or value == "":
            return None
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None

def _coerce_int(value):
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def _active_telemetry_flag(value) -> bool:
    """Interpret firmware boolean/fault fields without treating 'false' as true."""
    if value is None or value is False or value == 0:
        return False
    if isinstance(value, str) and value.strip().lower() in {
        "",
        "0",
        "false",
        "none",
        "null",
        "ok",
        "clear",
        "normal",
    }:
        return False
    return True

def _get_first(info, keys):
    if not isinstance(info, dict):
        return None
    for k in keys:
        if k in info and info.get(k) not in (None, ""):
            return info.get(k)
    return None

def _get_first_float(info, keys):
    return _coerce_float(_get_first(info, keys))

def _get_first_int(info, keys):
    return _coerce_int(_get_first(info, keys))

def _find_lower_tier_freq(freq, tier_list):
    """Return the next lower tier frequency (MHz) for the current freq."""
    if not tier_list:
        return None
    freqs = sorted({t["frequency_(mhz)"] for t in tier_list if "frequency_(mhz)" in t})
    if not freqs:
        return None
    lower = [f for f in freqs if f < freq]
    return max(lower) if lower else freqs[0]

def _find_upper_tier_freq(freq, tier_list):
    """Return the next higher tier frequency (MHz) for the current freq."""
    if not tier_list:
        return None
    freqs = sorted({t["frequency_(mhz)"] for t in tier_list if "frequency_(mhz)" in t})
    if not freqs:
        return None
    upper = [f for f in freqs if f > freq]
    return min(upper) if upper else freqs[-1]


def _percentile(values, fraction):
    usable = sorted(
        value
        for value in (_coerce_float(item) for item in values)
        if value is not None
    )
    if not usable:
        return None
    if len(usable) == 1:
        return usable[0]
    position = (len(usable) - 1) * max(0.0, min(1.0, float(fraction)))
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return usable[lower]
    weight = position - lower
    return usable[lower] + (usable[upper] - usable[lower]) * weight


def _linear_slope_per_min(samples, value_key):
    """Least-squares slope using sample timestamps, expressed per minute."""
    points = []
    for sample in samples:
        timestamp = _coerce_float(sample.get("ts"))
        value = _coerce_float(sample.get(value_key))
        if timestamp is not None and value is not None:
            points.append((timestamp, value))
    if len(points) < 2:
        return None
    origin = points[0][0]
    xs = [timestamp - origin for timestamp, _ in points]
    ys = [value for _, value in points]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    denominator = sum((x - mean_x) ** 2 for x in xs)
    if denominator <= 0:
        return None
    slope_per_second = sum(
        (x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)
    ) / denominator
    return slope_per_second * 60.0


# Longer than this, a stalled controller ends the comparison it was measuring.
MAX_STALL_GAP = 30


def _share_counters(info):
    """Only a complete, unambiguous AxeOS breakdown can identify a stale share."""
    accepted = info.get("sharesAccepted")
    rejected = info.get("sharesRejected")
    reasons = info.get("sharesRejectedReasons")
    if (type(accepted) is not int or accepted < 0 or type(rejected) is not int
            or rejected < 0 or not isinstance(reasons, list)):
        return None
    total = stale = 0
    for reason in reasons:
        if not isinstance(reason, dict):
            return None
        count = reason.get("count")
        message = reason.get("message")
        if type(count) is not int or count < 0 or not isinstance(message, str) or not message.strip():
            return None
        total += count
        if message.strip().casefold() == "stale":
            stale += count
    return ShareCounters(accepted, rejected, stale) if total == rejected else None


def _ran_through_stall(before, after, elapsed):
    """Prove from the miner's own counters that only the controller paused."""
    old, new = _share_counters(before), _share_counters(after)
    started, ended = (_coerce_float(info.get("uptimeSeconds")) for info in (before, after))
    return bool(old and new and new.follows(old) and new.rejected == old.rejected
                and started is not None and ended is not None
                and abs(ended - started - elapsed) <= MAX_POLL_GAP
                and all(after.get(k) and before.get(k) == after.get(k) for k in ("frequency", "coreVoltage")))


def _window_share_counters(samples):
    """Reject incomplete coverage and counter resets, including mid-window resets."""
    if len(samples) < 2:
        return None, None
    last = last_ts = None
    for sample in samples:
        counts = sample.get("share_counts")
        ts = _coerce_float(sample.get("ts"))
        if (ts is None or (last_ts is not None and not 0 < ts - last_ts <= MAX_POLL_GAP)
                or not isinstance(counts, ShareCounters) or counts.accepted != sample.get("shares_accepted")
                or counts.rejected != sample.get("shares_rejected")
                or (last is not None and not counts.follows(last))):
            return None, None
        last, last_ts = counts, ts
    return last.stale - samples[0]["share_counts"].stale, last


def _gamma602_window(samples, observation, policy):
    """Require uninterrupted measured evidence without assuming stale reason support."""
    last = last_ts = None
    for s in samples:
        ts = _coerce_float(s.get("ts"))
        totals = (s.get("shares_accepted"), s.get("shares_rejected"))
        if (ts is None or (last_ts is not None and not 0 < ts - last_ts <= MAX_POLL_GAP)
                or any(type(n) is not int or n < 0 for n in totals)
                or (last and (totals[0] < last[0] or totals[1] < last[1]))
                or any((_coerce_float(s.get(k)) or 0) <= 0 for k in (
                    "input_voltage_mv", "power", "asic_temp", "vr_temp", "expected_hashrate",
                    "frequency", "core_voltage"))
                or abs(s["frequency"] - observation.point.frequency_mhz) > 5
                or abs(s["core_voltage"] - observation.point.voltage_mv) > 30):
            return
        if policy.fan_telemetry_enabled:
            speed = _coerce_float(s.get("fan_speed"))
            rpm = _coerce_float(s.get("fan_rpm"))
            if (speed is None or not 0 <= speed <= 100 or rpm is None
                    or rpm <= 0 or rpm < policy.cooling_pressure_min_fan_rpm):
                return
        last, last_ts = totals, ts
    observation.work_totals = last


def _manual_full_fan_min_rpm(samples):
    """A majority vote or an average cannot prove continuous manual cooling."""
    previous = lowest = None
    for s in samples:
        timestamp = _coerce_float(s.get("ts"))
        rpm = _coerce_float(s.get("fan_rpm"))
        if (s.get("fan_auto") is not False or s.get("fan_speed") != 100
                or rpm is None or rpm <= 0 or timestamp is None
                or (previous is not None and not 0 < timestamp - previous <= MAX_POLL_GAP)):
            return None
        previous = timestamp
        lowest = rpm if lowest is None else min(lowest, rpm)
    return lowest if len(samples) >= 2 else None


def _summarize_observation(samples):
    """
    Summarize an observation window of samples.
    Returns dict with averages and derived metrics:
      - avg_temp, avg_vr_temp, avg_hash_rate, avg_power
      - avg_asic_temp, avg_board_temp
      - avg_j_per_th (J/TH)  [power in W, hashrate in GH/s]
      - err_rate (0..1) if available
    """
    if not samples:
        return {}

    # Averages
    n = len(samples)
    sum_temp = sum(s.get("temp", 0.0) for s in samples)
    sum_vr_temp = sum(s.get("vr_temp", 0.0) for s in samples)
    sum_hash = sum(s.get("hash_rate", 0.0) for s in samples)
    sum_power = sum(s.get("power", 0.0) for s in samples)

    fan_vals = [s.get("fan_speed") for s in samples if s.get("fan_speed") is not None]

    # Optional board / ASIC temps
    asic_vals = [s.get("asic_temp") for s in samples if s.get("asic_temp") is not None]
    vr_vals = [s.get("vr_temp") for s in samples if s.get("vr_temp") is not None]
    board_vals = [s.get("board_temp") for s in samples if s.get("board_temp") is not None]

    avg_temp = sum_temp / n
    avg_vr_temp = sum_vr_temp / n
    avg_hash_rate = sum_hash / n
    avg_power = sum_power / n

    # Missing current must remain inconclusive, never diluted to zero or hidden
    # by the healthy samples. Units are normalized only for registered hardware.
    current_values = [_coerce_float(s.get("output_current_a")) for s in samples]
    complete_current = all(v is not None and v > 0 for v in current_values)
    valid_currents = current_values if complete_current else []

    # Retain the raw window and the final minute separately. A whole-degree
    # regulator tick can steepen a three-minute fit after it has levelled off.
    last_ts = _coerce_float(samples[-1].get("ts"))
    tail = [s for s in samples if last_ts is not None
            and (ts := _coerce_float(s.get("ts"))) is not None and 0 <= last_ts - ts <= 60]
    if len(tail) < 10 or last_ts - float(tail[0]["ts"]) < 45:
        tail = []
    avg_asic_temp = (sum(asic_vals) / len(asic_vals)) if asic_vals else avg_temp
    avg_board_temp = (sum(board_vals) / len(board_vals)) if board_vals else None

    avg_fan_speed = (sum(fan_vals) / len(fan_vals)) if fan_vals else None
    fan_rpm_vals = [
        s.get("fan_rpm") for s in samples if s.get("fan_rpm") is not None
    ]
    avg_fan_rpm = (
        sum(fan_rpm_vals) / len(fan_rpm_vals) if fan_rpm_vals else None
    )
    fan_auto_vals = [
        bool(s.get("fan_auto")) for s in samples if s.get("fan_auto") is not None
    ]
    fan_auto = (
        sum(1 for value in fan_auto_vals if value) >= (len(fan_auto_vals) / 2)
        if fan_auto_vals
        else None
    )

    weather_valid_count = sum(1 for sample in samples if sample.get("weather_valid"))
    weather_valid_ratio = weather_valid_count / n

    def weather_average(key):
        values = [
            value
            for value in (_coerce_float(sample.get(key)) for sample in samples)
            if value is not None
        ]
        return sum(values) / len(values) if values else None

    outdoor_temperature = weather_average("outdoor_temperature_c")
    outdoor_humidity = weather_average("outdoor_humidity_pct")
    outdoor_dew_point = weather_average("outdoor_dew_point_c")
    outdoor_apparent = weather_average("outdoor_apparent_temperature_c")
    cloud_cover = weather_average("cloud_cover_pct")
    shortwave_radiation = weather_average("shortwave_radiation_w_m2")
    wind_speed = weather_average("wind_speed_kmh")
    outdoor_slope = _linear_slope_per_min(samples, "outdoor_temperature_c")
    if outdoor_slope is not None:
        outdoor_slope *= 60.0

    hash_vals = [
        s.get("hash_rate") for s in samples if s.get("hash_rate") is not None
    ]
    median_hash_rate = statistics.median(hash_vals) if hash_vals else avg_hash_rate
    p10_hash_rate = _percentile(hash_vals, 0.10)
    hashrate_mad = _mad(hash_vals) if hash_vals else 0.0

    # Per-domain hashrate health (best-effort, from
    # hashrateMonitor.asics[0].domains).  Retain the actual domain vector and
    # persistence of near-zero domains: a dead domain can make aggregate error
    # percentage look deceptively healthy.
    domains_lists = [
        s.get("domains")
        for s in samples
        if isinstance(s.get("domains"), list) and s.get("domains")
    ]
    # Partial vectors may still be useful for diagnosis. Only complete,
    # measured four-domain data can qualify a sustained Gamma comparison.
    domain_coverage = len(domains_lists) == len(samples) and all(
        len(values) == 4 and all(
            not isinstance(value, bool) and (number := _coerce_float(value)) is not None and number >= 0
            for value in values
        ) for values in domains_lists
    )
    avg_domains = None
    p10_domains = None
    domain_near_zero_ratios = None
    domain_spread_ratio = None
    domain_min_max_ratio = None
    domain_min_median_ratio = None
    collapsed_domain_indexes = []
    if domains_lists:
        max_len = max(len(d) for d in domains_lists)
        values_by_domain = [[] for _ in range(max_len)]
        near_zero_counts = [0] * max_len
        comparable_counts = [0] * max_len
        for d in domains_lists:
            sample_values = []
            for i, v in enumerate(d):
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(fv) or fv < 0:
                    continue
                values_by_domain[i].append(fv)
                sample_values.append((i, fv))
            positive_reference = [
                value for _, value in sample_values if value > 0
            ]
            if positive_reference:
                reference = statistics.median(positive_reference)
                near_zero_threshold = reference * 0.20
                for index, value in sample_values:
                    comparable_counts[index] += 1
                    if value <= near_zero_threshold:
                        near_zero_counts[index] += 1
        avg_domains = [
            (sum(values) / len(values)) if values else None
            for values in values_by_domain
        ]
        p10_domains = [
            _percentile(values, 0.10) if values else None
            for values in values_by_domain
        ]
        domain_near_zero_ratios = [
            (
                near_zero_counts[index] / comparable_counts[index]
                if comparable_counts[index]
                else None
            )
            for index in range(max_len)
        ]
        valid_domains = [value for value in avg_domains if value is not None]
        if valid_domains and max(valid_domains) > 0:
            domain_max = max(valid_domains)
            domain_min = min(valid_domains)
            domain_median = statistics.median(valid_domains)
            domain_spread_ratio = (
                domain_max - domain_min
            ) / domain_max
            domain_min_max_ratio = domain_min / domain_max
            if domain_median > 0:
                domain_min_median_ratio = domain_min / domain_median
            collapsed_domain_indexes = [
                index
                for index, ratio in enumerate(domain_near_zero_ratios)
                if ratio is not None and ratio >= 0.50
            ]
            if domain_min_max_ratio < 0.20:
                collapsed_domain_indexes.extend(
                    index
                    for index, value in enumerate(avg_domains)
                    if value is not None
                    and value / domain_max < 0.20
                    and index not in collapsed_domain_indexes
                )

    # Efficiency: Joules per TeraHash (J/TH)
    avg_j_per_th = None
    if sum_hash and sum_hash > 0:
        # Equivalent to (total_energy / total_hash) over the window with uniform dt:
        # J/TH = (sum(W) * dt) / (sum(TH/s) * dt) = (sum(W) * 1000) / sum(GH/s)
        avg_j_per_th = (sum_power * 1000.0) / sum_hash

    stale_delta, share_counts = _window_share_counters(samples)
    # Error rate over the window (best-effort):
    # Prefer share reject rate if counters exist; else use instantaneous errorRate if provided.
    err_rate = None
    if n >= 2:
        first = samples[0]
        last = samples[-1]

        acc0 = first.get("shares_accepted")
        acc1 = last.get("shares_accepted")
        rej0 = first.get("shares_rejected")
        rej1 = last.get("shares_rejected")
        hw0 = first.get("hw_errors")
        hw1 = last.get("hw_errors")

        delta_acc = (acc1 - acc0) if (acc0 is not None and acc1 is not None) else None
        delta_rej = (rej1 - rej0) if (rej0 is not None and rej1 is not None) else None
        delta_hw = (hw1 - hw0) if (hw0 is not None and hw1 is not None) else None

        # Sanity clamp (counters can reset on reboot)
        if delta_acc is not None and delta_acc < 0:
            delta_acc = None
        if delta_rej is not None and delta_rej < 0:
            delta_rej = None
        if delta_hw is not None and delta_hw < 0:
            delta_hw = None

        # Reject rate (rejected / total shares)
        if (delta_acc is not None and delta_rej is not None) and (delta_acc + delta_rej) > 0:
            err_rate = delta_rej / (delta_acc + delta_rej)
        # Otherwise, fall back to HW-error share of work (best-effort)
        elif (delta_hw is not None) and (delta_acc is not None or delta_rej is not None):
            denom = (delta_hw or 0) + (delta_acc or 0) + (delta_rej or 0)
            if denom > 0:
                err_rate = (delta_hw or 0) / denom

    if err_rate is None:
        inst = [s.get("error_rate_instant") for s in samples if s.get("error_rate_instant") is not None]
        if inst:
            avg_inst = sum(inst) / len(inst)
            # If the device returns percent (0..100), normalize to 0..1
            err_rate = (avg_inst / 100.0) if avg_inst > 1.0 else avg_inst

    # Every poll must contain real, finite, positive setting readback. Averaging
    # around absent measurements fabricates a fully verified window and can
    # incorrectly qualify a timing floor or hardened profile.
    def complete_readback_mean(key):
        values = [
            None if isinstance(sample.get(key), bool)
            else _coerce_float(sample.get(key))
            for sample in samples
        ]
        if any(value is None or value <= 0 for value in values):
            return None
        return sum(values) / len(values)

    avg_frequency = complete_readback_mean("frequency")
    avg_voltage = complete_readback_mean("core_voltage")
    expected_values = [
        s.get("expected_hashrate")
        for s in samples
        if s.get("expected_hashrate") is not None
    ]
    avg_expected_hashrate = (
        sum(expected_values) / len(expected_values) if expected_values else None
    )
    input_values = [
        s.get("input_voltage_mv")
        for s in samples
        if s.get("input_voltage_mv") is not None
    ]
    min_input_voltage = min(input_values) if input_values else None

    # Error percent for window (prefer miner-reported errorPercentage if present)
    err_pct_samples = [
        value for sample in samples
        if not isinstance(sample.get("error_pct"), bool)
        and (value := _coerce_float(sample.get("error_pct"))) is not None and 0 <= value <= 100
    ]
    if err_pct_samples:
        err_pct = sum(err_pct_samples) / len(err_pct_samples)
    elif err_rate is not None:
        err_pct = err_rate * 100.0
    else:
        err_pct = None

    return {
        "avg_temp": avg_temp,
        "avg_vr_temp": avg_vr_temp,
        "avg_asic_temp": avg_asic_temp,
        "avg_board_temp": avg_board_temp,
        "avg_hash_rate": avg_hash_rate,
        "median_hash_rate": median_hash_rate,
        "p10_hash_rate": p10_hash_rate if p10_hash_rate is not None else median_hash_rate,
        "hashrate_mad": hashrate_mad,
        "sample_count": len(samples),
        "avg_power": avg_power,
        "peak_power_w": max(s.get("power", 0.0) for s in samples),
        "peak_asic_temp_c": max(asic_vals, default=None),
        "peak_vr_temp_c": max(vr_vals, default=None),
        "vr_temp_range_c": max(vr_vals) - min(vr_vals) if vr_vals else None,
        "asic_tail_slope_c_per_min": _linear_slope_per_min(tail, "asic_temp"),
        "vr_tail_slope_c_per_min": _linear_slope_per_min(tail, "vr_temp"),
        "output_current_a": statistics.mean(valid_currents) if valid_currents else None,
        "output_current_p95_a": _percentile(valid_currents, 0.95) if valid_currents else None,
        "output_current_max_a": max(valid_currents) if valid_currents else None,
        "output_current_slope_a_per_min": (
            _linear_slope_per_min(samples, "output_current_a")
            if complete_current else None
        ),
        "avg_fan_speed": avg_fan_speed,
        "avg_fan_rpm": avg_fan_rpm,
        "fan_auto": fan_auto,
        "manual_full_fan_min_rpm": _manual_full_fan_min_rpm(samples),
        "avg_domains": avg_domains,
        "p10_domains": p10_domains,
        "domain_near_zero_ratios": domain_near_zero_ratios,
        "domain_spread_ratio": domain_spread_ratio,
        "domain_min_max_ratio": domain_min_max_ratio,
        "domain_min_median_ratio": domain_min_median_ratio,
        "collapsed_domain_indexes": collapsed_domain_indexes,
        "avg_j_per_th": avg_j_per_th,
        "err_rate": err_rate,
        "err_pct": err_pct,
        "asic_telemetry_complete": domain_coverage and len(err_pct_samples) == len(samples),
        "avg_frequency": avg_frequency,
        "avg_voltage": avg_voltage,
        "avg_expected_hashrate": avg_expected_hashrate,
        "min_input_voltage_mv": min_input_voltage,
        "accepted_delta": delta_acc if n >= 2 else None,
        "rejected_delta": delta_rej if n >= 2 else None,
        "stale_delta": stale_delta,
        "share_counts": share_counts,
        "asic_temp_slope_c_per_min": _linear_slope_per_min(samples, "asic_temp"),
        "vr_temp_slope_c_per_min": _linear_slope_per_min(samples, "vr_temp"),
        "power_slope_w_per_min": _linear_slope_per_min(samples, "power"),
        "weather_valid_ratio": weather_valid_ratio,
        "avg_outdoor_temperature_c": outdoor_temperature,
        "avg_outdoor_humidity_pct": outdoor_humidity,
        "avg_outdoor_dew_point_c": outdoor_dew_point,
        "avg_outdoor_apparent_temperature_c": outdoor_apparent,
        "outdoor_temperature_slope_c_per_hour": outdoor_slope,
        "asic_outdoor_delta_c": (
            avg_asic_temp - outdoor_temperature
            if outdoor_temperature is not None and avg_asic_temp is not None
            else None
        ),
        "vr_outdoor_delta_c": (
            avg_vr_temp - outdoor_temperature
            if outdoor_temperature is not None and avg_vr_temp is not None
            else None
        ),
        "avg_cloud_cover_pct": cloud_cover,
        "avg_shortwave_radiation_w_m2": shortwave_radiation,
        "avg_wind_speed_kmh": wind_speed,
    }


def _optimizer_criteria(settings, *, gamma602=False):
    """Keep fault and soak history separate from the power limits used to win."""
    fractions = power_fractions(settings)
    version = OPTIMIZER_CRITERIA_VERSION + ("/602-staged-v1" if gamma602 else "")
    if fractions == power_fractions({}):
        return version
    return (f"{version}/power="
            f"{fractions[PROBE_FRACTION]},{fractions[PRESSURE_FRACTION]}")


def _hardened_maximum_resumable(qualification, settings=None, *, gamma602=False) -> bool:
    """True when a durable maximum was qualified under the current criteria.

    A maximum stamped by an older optimizer (different win test or voltage
    search) is kept as soak evidence but must not park the optimizer after a
    restart; the frontier search re-runs under the current rules instead.
    """
    if not isinstance(qualification, dict):
        return False
    return (
        str(qualification.get("criteria_version") or "")
        == _optimizer_criteria(settings or {}, gamma602=gamma602)
    )


def _build_tuning_observation(stats, requested_frequency, requested_voltage):
    """Translate one completed telemetry window into optimizer evidence."""
    mean_hash = _coerce_float(stats.get("avg_hash_rate"))
    median_hash = _coerce_float(stats.get("median_hash_rate"))
    p10_hash = _coerce_float(stats.get("p10_hash_rate"))
    hash_mad = _coerce_float(stats.get("hashrate_mad"))
    actual_frequency = _coerce_float(stats.get("avg_frequency"))
    actual_voltage = _coerce_float(stats.get("avg_voltage"))
    valid = all(
        value is not None and value >= 0
        for value in (
            mean_hash,
            median_hash,
            p10_hash,
            hash_mad,
            actual_frequency,
            actual_voltage,
        )
    )
    return TuningObservation(
        point=OperatingPoint(int(requested_frequency), int(requested_voltage)),
        mean_hashrate_ghs=mean_hash or 0.0,
        median_hashrate_ghs=median_hash or 0.0,
        p10_hashrate_ghs=p10_hash or 0.0,
        hashrate_mad_ghs=hash_mad or 0.0,
        sample_count=_coerce_int(stats.get("sample_count")),
        asic_telemetry_complete=stats.get("asic_telemetry_complete") is True,
        actual_frequency_mhz=actual_frequency or 0.0,
        actual_voltage_mv=actual_voltage or 0.0,
        expected_hashrate_ghs=_coerce_float(stats.get("avg_expected_hashrate")),
        error_pct=_coerce_float(stats.get("err_pct")),
        power_w=_coerce_float(stats.get("avg_power")),
        peak_power_w=_coerce_float(stats.get("peak_power_w")),
        peak_asic_temp_c=_coerce_float(stats.get("peak_asic_temp_c")),
        peak_vr_temp_c=_coerce_float(stats.get("peak_vr_temp_c")),
        vr_temp_range_c=_coerce_float(stats.get("vr_temp_range_c")),
        asic_tail_slope_c_per_min=_coerce_float(stats.get("asic_tail_slope_c_per_min")),
        vr_tail_slope_c_per_min=_coerce_float(stats.get("vr_tail_slope_c_per_min")),
        thermal_horizon_seconds=_coerce_float(stats.get("thermal_horizon_seconds")),
        output_current_a=_coerce_float(stats.get("output_current_a")),
        output_current_p95_a=_coerce_float(stats.get("output_current_p95_a")),
        output_current_max_a=_coerce_float(stats.get("output_current_max_a")),
        output_current_slope_a_per_min=_coerce_float(stats.get("output_current_slope_a_per_min")),
        window_duration_seconds=_coerce_float(stats.get("window_duration_seconds")),
        window_kind=str(stats.get("window_kind") or "qualification"),
        joules_per_th=_coerce_float(stats.get("avg_j_per_th")),
        asic_temp_c=_coerce_float(stats.get("avg_asic_temp")),
        vr_temp_c=_coerce_float(stats.get("avg_vr_temp")),
        asic_temp_slope_c_per_min=_coerce_float(
            stats.get("asic_temp_slope_c_per_min")
        ),
        vr_temp_slope_c_per_min=_coerce_float(
            stats.get("vr_temp_slope_c_per_min")
        ),
        power_slope_w_per_min=_coerce_float(stats.get("power_slope_w_per_min")),
        min_input_voltage_mv=_coerce_float(stats.get("min_input_voltage_mv")),
        fan_speed_pct=_coerce_float(stats.get("avg_fan_speed")),
        fan_rpm=_coerce_float(stats.get("avg_fan_rpm")),
        fan_auto=stats.get("fan_auto"),
        manual_full_fan_min_rpm=stats.get("manual_full_fan_min_rpm"),
        domain_spread_ratio=_coerce_float(stats.get("domain_spread_ratio")),
        domain_hashrates_ghs=(
            tuple(
                float(value)
                for value in stats.get("avg_domains", ())
                if value is not None
            )
            if isinstance(stats.get("avg_domains"), list)
            else None
        ),
        domain_p10_hashrates_ghs=(
            tuple(
                float(value)
                for value in stats.get("p10_domains", ())
                if value is not None
            )
            if isinstance(stats.get("p10_domains"), list)
            else None
        ),
        domain_near_zero_ratios=(
            tuple(
                float(value) if value is not None else 0.0
                for value in stats.get("domain_near_zero_ratios", ())
            )
            if isinstance(stats.get("domain_near_zero_ratios"), list)
            else None
        ),
        domain_min_max_ratio=_coerce_float(
            stats.get("domain_min_max_ratio")
        ),
        domain_min_median_ratio=_coerce_float(
            stats.get("domain_min_median_ratio")
        ),
        collapsed_domain_indexes=tuple(
            int(value)
            for value in (stats.get("collapsed_domain_indexes") or ())
        ),
        accepted_delta=_coerce_int(stats.get("accepted_delta")),
        rejected_delta=_coerce_int(stats.get("rejected_delta")),
        stale_delta=stats.get("stale_delta"),
        share_counts=stats.get("share_counts"),
        valid=valid,
        outdoor_temperature_c=_coerce_float(
            stats.get("avg_outdoor_temperature_c")
        ),
        outdoor_humidity_pct=_coerce_float(stats.get("avg_outdoor_humidity_pct")),
        outdoor_dew_point_c=_coerce_float(stats.get("avg_outdoor_dew_point_c")),
        outdoor_apparent_temperature_c=_coerce_float(
            stats.get("avg_outdoor_apparent_temperature_c")
        ),
        outdoor_temperature_slope_c_per_hour=_coerce_float(
            stats.get("outdoor_temperature_slope_c_per_hour")
        ),
        weather_valid_ratio=_coerce_float(stats.get("weather_valid_ratio")),
        asic_outdoor_delta_c=_coerce_float(stats.get("asic_outdoor_delta_c")),
        vr_outdoor_delta_c=_coerce_float(stats.get("vr_outdoor_delta_c")),
    )

def _limiting_safety_measure(
    avg_temp: float,
    avg_power: float,
    avg_vr_temp: float,
    avg_hash_rate: float,
    target_hashrate: float,
    max_temp: float,
    max_watts: float,
    max_vr_temp: float,
    temp_tolerance: float,
    current_frequency: float,
    current_voltage: float,
    max_freq: float,
    max_volt: float,
) -> str:
    """Return a short label describing what's currently limiting further increases.

    This is used for UI/log clarity when the tuner decides to hold.
    """
    target_value = _coerce_float(target_hashrate)
    hash_value = _coerce_float(avg_hash_rate)
    if target_value and hash_value is not None and hash_value >= target_value:
        return "target"

    # Hard bounds
    at_max_freq = (current_frequency >= max_freq) if (max_freq not in (None, "")) else False
    at_max_volt = (current_voltage >= max_volt) if (max_volt not in (None, "")) else False
    if at_max_freq and at_max_volt:
        return "max_freq/max_volt"
    if at_max_freq:
        return "max_freq"
    if at_max_volt:
        return "max_volt"

    # Headroom ratios (closest to 1.0 is most limiting)
    ratios = []
    temp_limit_value = _coerce_float(max_temp)
    tolerance_value = _coerce_float(temp_tolerance)
    average_temp = _coerce_float(avg_temp)
    if None not in (temp_limit_value, tolerance_value, average_temp):
        temp_limit = temp_limit_value - tolerance_value
        if temp_limit > 0:
            ratios.append((average_temp / temp_limit, "temperature"))

    watts_limit = _coerce_float(max_watts)
    average_power = _coerce_float(avg_power)
    if watts_limit and average_power is not None:
        ratios.append((average_power / watts_limit, "power"))

    vr_limit = _coerce_float(max_vr_temp)
    average_vr_temp = _coerce_float(avg_vr_temp)
    if vr_limit and average_vr_temp is not None:
        ratios.append((average_vr_temp / vr_limit, "vr_temp"))

    if not ratios:
        return "unknown"

    ratios.sort(key=lambda x: x[0], reverse=True)
    return ratios[0][1]


def _format_exceeded_safety(power, temp, vr_temp, max_watts, max_temp, max_vr_temp) -> str:
    reasons = []
    power_value = _coerce_float(power)
    watts_limit = _coerce_float(max_watts)
    if power_value is not None and watts_limit is not None and power_value > watts_limit:
        reasons.append(f"power {power_value:.2f}W>{watts_limit:.2f}W")

    temp_value = _coerce_float(temp)
    temp_limit = _coerce_float(max_temp)
    if temp_value is not None and temp_limit is not None and temp_value > temp_limit:
        reasons.append(f"temp {temp_value:.2f}°C>{temp_limit:.2f}°C")

    vr_value = _coerce_float(vr_temp)
    vr_limit = _coerce_float(max_vr_temp)
    if vr_value is not None and vr_limit is not None and vr_value > vr_limit:
        reasons.append(f"vr {vr_value:.2f}°C>{vr_limit:.2f}°C")
    return "; ".join(reasons) if reasons else "unknown"


def monitor_and_adjust(bitaxe_ip, bitaxe_type, interval, log_callback,
                       min_freq, max_freq, min_volt, max_volt,
                       max_temp, max_watts, start_freq=None, start_volt=None, max_vr_temp=None,
                       bitaxe_mac=None, bitaxe_name=None, stop_event=None,
                       hard_max_watts=None):
    """
    Monitor and auto-adjust miner settings dynamically based on user-defined AutoTuner settings.

    Key behavior:
      - Takes a sample every 5 seconds (fixed sampling rate for the auto-tuner)
      - After applying a change, waits `autotune_settle_time` seconds (global config)
      - Then collects an observation window for `refresh_interval` seconds (Auto Update Interval)
        -> number of samples = refresh_interval / 5
      - Uses *averages* of the observation window to decide whether to adjust
      - Logs ONLY the final averaged observation for each window (not each 5-second sample)
      - Writes observation-window averages to CSV (frequency, voltage, hashrate, error, J/TH)

    Undervoltage recovery logic:
      - After 5 observation windows where frequency was increased (not necessarily consecutive),
        if the averaged hashrate drops below the last peak hashrate, treat it as undervoltage:
          * Increase voltage (up to max_volt) until hashrate >= last peak
          * If already at max_volt, reduce frequency until hashrate >= last peak OR until original start frequency
          * If we reach start frequency and still can't recover, choose the best historical settings
            from the metrics CSV (highest hashrate, then best efficiency) and stop autotuning.
    """
    stop_event = stop_event or threading.Event()

    try:
        bitaxe_ip = normalize_miner_host(bitaxe_ip)
        tuning = validate_tuning_settings({
            "ip": bitaxe_ip,
            "min_freq": min_freq,
            "max_freq": max_freq,
            "start_freq": start_freq,
            "min_volt": min_volt,
            "max_volt": max_volt,
            "start_volt": start_volt,
            "max_temp": max_temp,
            "max_watts": max_watts,
            "hard_max_watts": hard_max_watts,
            "max_vr_temp": max_vr_temp,
        })
    except ValueError as exc:
        log_callback(f"{bitaxe_ip} -> Invalid AutoTuner settings: {exc}", "error")
        return

    min_freq = tuning["min_freq"]
    max_freq = tuning["max_freq"]
    start_freq = tuning["start_freq"]
    min_volt = tuning["min_volt"]
    max_volt = tuning["max_volt"]
    start_volt = tuning["start_volt"]
    max_temp = tuning["max_temp"]
    if float(max_watts) > tuning["max_watts"]:
        log_callback(f"{bitaxe_ip} -> Power target limited to the {tuning['max_watts']:g}W hard trip.", "warning")
    max_watts = tuning["max_watts"]
    # max_watts is the optimizer's budget. Each probe fraction defaults to 95%.
    # hard_max_watts is the absolute trip used by the safety derates and
    # defaults to max_watts so existing configs behave exactly as before.
    hard_max_watts = _coerce_float(tuning.get("hard_max_watts")) or float(max_watts)
    max_vr_temp = tuning.get("max_vr_temp")
    if not _register_worker(stop_event):
        log_callback(
            f"{bitaxe_ip} -> A saved profile is being applied; tuner start cancelled.",
            "warning",
        )
        return

    # Resolve the durable device identity and its effective per-device policy
    # before constructing any persistent state or issuing any settings request.
    scaling_table = load_scaling_table()
    global_config = load_config()
    configure_weather(global_config)

    configured_miner = None
    normalized_mac = _normalize_mac(bitaxe_mac or "")
    for candidate in global_config.get("miners", []):
        if normalized_mac and _normalize_mac(candidate.get("mac")) == normalized_mac:
            configured_miner = candidate
            break
        if not normalized_mac and candidate.get("ip") == bitaxe_ip:
            configured_miner = candidate
            break
    configured_miner = configured_miner or {}
    normalized_mac = _normalize_mac(
        configured_miner.get("mac") or normalized_mac
    )
    try:
        device_id = canonical_device_id(normalized_mac, required=True)
        config = effective_config_for_miner(global_config, configured_miner)
    except ValueError as exc:
        log_callback(
            f"{bitaxe_ip} -> Stable device identity/policy validation failed: {exc}",
            "error",
        )
        _unregister_worker(stop_event)
        return

    hypertune_mode = str(
        config.get("hypertune_mode", "observe") or "observe"
    ).strip().lower()
    if not bool(config.get("hypertune_enabled", True)):
        hypertune_mode = "legacy"

    startup_system_info = get_system_info(bitaxe_ip)
    if stop_event.is_set():
        _unregister_worker(stop_event)
        return
    if not isinstance(startup_system_info, dict):
        log_callback(
            f"{bitaxe_ip} -> Cannot verify the physical device identity; "
            "tuner start cancelled without a settings write.",
            "error",
        )
        _unregister_worker(stop_event)
        return
    live_mac = _normalize_mac(
        startup_system_info.get("macAddr")
        or startup_system_info.get("mac")
        or ""
    )
    if not live_mac or live_mac != normalized_mac:
        log_callback(
            f"{bitaxe_ip} -> Device identity mismatch: configured "
            f"{normalized_mac or 'missing MAC'}, live "
            f"{live_mac or 'missing MAC'}. Tuner start cancelled without "
            "using another miner's state.",
            "error",
        )
        _unregister_worker(stop_event)
        return

    asic_info = get_asic_info(bitaxe_ip)
    capability_assessment = assess_capability(
        startup_system_info,
        asic_info,
        hypertune_mode if hypertune_mode != "legacy" else "active",
        fan_telemetry_enabled=config.get("fan_telemetry_enabled", True),
    )
    passive_capability_assessment = assess_capability(
        startup_system_info,
        asic_info,
        "active",
        fan_telemetry_enabled=config.get("fan_telemetry_enabled", True),
    )
    capability_control_authorized = bool(
        passive_capability_assessment.allowed
    )
    if not capability_assessment.allowed:
        log_callback(
            f"{bitaxe_ip} -> {hypertune_mode.title()} mode blocked by firmware "
            "capability registry: "
            + "; ".join(capability_assessment.reasons),
            "error",
        )
        _unregister_worker(stop_event)
        return
    for warning in capability_assessment.warnings:
        log_callback(
            f"{bitaxe_ip} -> Capability warning: {warning}",
            "warning",
        )

    enforce_tiers = bool(config.get("enforce_safe_pairing", False))
    capability = capability_assessment.capability
    if enforce_tiers and (
        capability is None
        or capability.safe_pairing_profile != "gamma-bm1370"
    ):
        log_callback(
            f"{bitaxe_ip} -> Safe-pairing table is not registered for "
            f"{capability.capability_id if capability else 'unknown hardware'}; "
            "table enforcement is disabled for this device.",
            "warning",
        )
        enforce_tiers = False
    tier_list = scaling_table if enforce_tiers else []

    # Flatline detection remains a slow secondary signal. Fast zero-hash and fault
    # detection is handled independently by RecoveryTracker on every telemetry poll.
    window_hashrate_history = []
    try:
        flatline_repeat_count = max(
            2, int(config.get("flatline_hashrate_repeat_count", 5) or 5)
        )
    except (TypeError, ValueError):
        flatline_repeat_count = 5
    flatline_enabled = bool(config.get("flatline_detection_enabled", True))

    # A recovery profile is separate from the optimization floor. Explicit
    # per-miner values win; otherwise use the firmware-reported ASIC defaults.
    device_default_frequency = (
        _coerce_int(asic_info.get("defaultFrequency"))
        if isinstance(asic_info, dict)
        else None
    )
    device_default_voltage = (
        _coerce_int(asic_info.get("defaultVoltage"))
        if isinstance(asic_info, dict)
        else None
    )
    recovery_policy = RecoveryPolicy.from_config(config)
    current_policy = resolve_output_current_policy(startup_system_info, config)
    family_budget = _exploration_budget(startup_system_info, max_watts, configured_miner)
    if family_budget < max_watts:
        log_callback(f"{bitaxe_ip} -> Gamma exploration budget limited to {family_budget:g}W "
                     f"by the family reference. Hard trip remains {hard_max_watts:g}W.", "info")
        max_watts = family_budget
    configured_recovery_frequency = _coerce_int(
        configured_miner.get("recovery_freq")
    )
    configured_recovery_voltage = _coerce_int(
        configured_miner.get("recovery_volt")
    )
    if recovery_policy.enabled and (
        not (configured_recovery_frequency or device_default_frequency)
        or not (configured_recovery_voltage or device_default_voltage)
    ):
        log_callback(
            f"{bitaxe_ip} -> Cannot establish a conservative recovery profile: "
            "the ASIC defaults endpoint was unavailable and no complete per-miner "
            "recovery override is configured. Tuner start cancelled.",
            "error",
        )
        _unregister_worker(stop_event)
        return
    recovery_frequency = (
        configured_recovery_frequency
        or device_default_frequency
        or min_freq
    )
    recovery_voltage = (
        configured_recovery_voltage
        or device_default_voltage
        or min_volt
    )
    logs_dir = global_config.get("logs_dir", DEFAULT_LOGS_DIR) or DEFAULT_LOGS_DIR
    identity_migrations = _migrate_mac_identity_state(
        logs_dir,
        normalized_mac,
    )
    configured_bounds = _commission_bounds(tuning)
    commission_receipt_path = _commission_receipt_path(
        bitaxe_name or configured_miner.get("nickname") or "miner",
        normalized_mac,
        logs_dir,
    )
    state_path, event_path = recovery_paths(
        logs_dir,
        bitaxe_name or "miner",
        normalized_mac,
    )
    recovery_tracker = RecoveryTracker(
        recovery_policy,
        configured_max_frequency=max_freq,
        safe_frequency=recovery_frequency,
        safe_voltage=recovery_voltage,
        state_path=state_path,
        event_path=event_path,
        output_current_policy=current_policy,
    )
    configured_recovery_point = (recovery_frequency, recovery_voltage)
    recovery_frequency, recovery_voltage = recovery_tracker.effective_safe_point()
    if recovery_voltage > max_volt:
        log_callback(
            f"{bitaxe_ip} -> Active recovery constraints require "
            f"{recovery_frequency}MHz/{recovery_voltage}mV, which exceeds the "
            f"configured {max_volt}mV maximum. Tuner start cancelled; review the "
            "persisted recovery incidents and voltage limit.",
            "error",
        )
        _unregister_worker(stop_event)
        return
    if configured_recovery_point != (recovery_frequency, recovery_voltage):
        log_callback(
            f"{bitaxe_ip} -> Adaptive recovery changed the startup profile from "
            f"{configured_recovery_point[0]}MHz/{configured_recovery_point[1]}mV "
            f"to {recovery_frequency}MHz/{recovery_voltage}mV because the original "
            "electrical pairing is quarantined.",
            "warning",
        )
    hardened_registry = HardenedProfileRegistry(
        _hardened_profile_state_path(
            bitaxe_name or configured_miner.get("nickname") or "miner",
            normalized_mac,
            logs_dir,
        ),
        device_id=device_id,
        device_context={**capability_assessment.context,
                        "supply_revision": config.get("hypertune_supply_revision", 1)},
        cooling_profile=config.get("hypertune_cooling_profile", "default"),
        policy=HardeningPolicy.from_config(config),
        output_current_policy=current_policy,
    )
    # A token created while no tuner was observing the miner cannot be matched to
    # an uptime transition and must not suppress a future genuine reset.
    _clear_planned_restart(bitaxe_ip)
    with _active_recovery_tracker_lock:
        _active_recovery_trackers[device_id] = recovery_tracker
    log_callback(
        f"{bitaxe_ip} -> Crash recovery profile: {recovery_frequency}MHz / "
        f"{recovery_voltage}mV "
        f"({'configured override' if configured_miner.get('recovery_freq') or configured_miner.get('recovery_volt') else 'device ASIC defaults'}).",
        "info",
    )
    log_callback(
        f"{bitaxe_ip} -> Hardened-profile accreditation is "
        f"{'enabled' if hardened_registry.policy.enabled else 'disabled'} for "
        f"firmware/cooling context {hardened_registry.context_id}; automatic "
        f"restart tests are "
        f"{'enabled' if hardened_registry.policy.auto_restart_tests_enabled else 'disabled'}.",
        "info",
    )

    run_logger = None
    if bool(config.get("hypertune_structured_logging_enabled", True)):
        try:
            run_logger = RunLogger(
                logs_dir,
                device_id,
                hypertune_mode,
                queue_size=config.get("hypertune_event_queue_size", 5000),
                rotate_mb=config.get("hypertune_log_rotate_mb", 25.0),
                retention_days=config.get("hypertune_log_retention_days", 30),
                incident_buffer_seconds=config.get("hypertune_incident_buffer_seconds", 1200),
                sample_interval_seconds=5.0,
                capture_samples=config.get("hypertune_capture_active_samples", False),
                incident_coalescing_enabled=config.get(
                    "hypertune_incident_coalescing_enabled", True
                ),
                incident_coalesce_seconds=config.get(
                    "hypertune_incident_coalesce_seconds", 3600
                ),
                incident_repeat_snapshot_every=config.get(
                    "hypertune_incident_repeat_snapshot_every", 12
                ),
                daily_summary_enabled=config.get(
                    "hypertune_daily_summary_enabled", True
                ),
                daily_summary_interval_seconds=config.get(
                    "hypertune_daily_summary_interval_seconds", 300
                ),
                base_dir=APP_DIR,
                private_values=[bitaxe_ip, normalized_mac],
                session_payload={
                    "controller_mode": hypertune_mode,
                    "device_id": device_id,
                    "capability": capability_assessment.as_dict(),
                    "identity_migrations": identity_migrations,
                    "asic_type": bitaxe_type,
                    "cooling_profile": config.get("hypertune_cooling_profile", "default"),
                    "output_current_policy": (
                        {"warning_a": current_policy.warning_a,
                         "hard_limit_a": current_policy.hard_limit_a,
                         "telemetry_field": current_policy.telemetry_field,
                         "scale_to_amps": current_policy.scale_to_amps,
                         "semantics": "regulator_output_current"}
                        if current_policy is not None else None
                    ),
                    "configured_bounds": {
                        "hard_max_power_w": hard_max_watts,
                        "min_frequency_mhz": min_freq,
                        "max_frequency_mhz": max_freq,
                        "min_voltage_mv": min_volt,
                        "max_voltage_mv": max_volt,
                        "max_asic_temperature_c": max_temp,
                        "max_power_w": max_watts,
                        "max_vr_temperature_c": max_vr_temp,
                    },
                    "recovery_profile": {
                        "frequency_mhz": recovery_frequency,
                        "voltage_mv": recovery_voltage,
                    },
                    "policy": {
                        key: config.get(key)
                        for key in (
                            "refresh_interval",
                            "autotune_settle_time",
                            "enforce_safe_pairing",
                            "hypertune_enabled",
                            "fan_telemetry_enabled",
                            "hypertune_efficiency_enabled",
                            "hypertune_sustained_search_enabled",
                            "hypertune_coarse_frequency_step_mhz",
                            "hypertune_voltage_step_mv",
                            "hypertune_max_voltage_climb_mv",
                            "hypertune_challenger_confirmations",
                            "hypertune_qualification_windows",
                            "hypertune_noise_floor_pct",
                            "hypertune_efficiency_hashrate_tolerance_pct",
                            "hypertune_efficiency_noninferiority_margin_pct",
                            "hypertune_maximum_soak_enabled",
                            "hypertune_maximum_soak_require_restart_qualification",
                            "hypertune_error_warning_pct",
                            "hypertune_temperature_guardband_c",
                            "hypertune_vr_temperature_guardband_c",
                            "hypertune_max_temperature_slope_c_per_min",
                            "hypertune_max_vr_temperature_slope_c_per_min",
                            "hypertune_commission_baseline_windows",
                            "hypertune_commission_frequency_step_mhz",
                            "hypertune_commission_confirmations",
                            "hypertune_commission_max_duration_seconds",
                            "hypertune_require_commission_for_active",
                            "hypertune_auto_recommission_after_crash",
                            "hypertune_auto_recommission_retry_seconds",
                            "hypertune_auto_recommission_max_retry_seconds",
                            "hypertune_commission_receipt_max_age_hours",
                            "hypertune_bridge_frequency_step_mhz",
                            "hypertune_cooling_pressure_enabled",
                            "hypertune_cooling_pressure_fan_pct",
                            "hypertune_cooling_pressure_frequency_step_mhz",
                            "hypertune_cooling_pressure_voltage_step_mv",
                            "hypertune_cooling_pressure_extra_confirmations",
                            "hypertune_cooling_pressure_temperature_guardband_c",
                            "hypertune_cooling_pressure_vr_temperature_guardband_c",
                            "hypertune_cooling_pressure_max_temperature_slope_c_per_min",
                            "hypertune_cooling_pressure_max_vr_temperature_slope_c_per_min",
                            "hypertune_cooling_pressure_max_power_fraction",
                            "hypertune_cooling_pressure_min_fan_rpm",
                            "hypertune_timing_margin_enabled",
                            "hypertune_timing_voltage_step_mv",
                            "hypertune_timing_max_voltage_boost_mv",
                            "hypertune_timing_domain_max_boost_mv",
                            "hypertune_timing_max_episode_seconds",
                            "hypertune_timing_max_episode_voltage_steps",
                            "hypertune_timing_diagnostic_window_seconds",
                            "hypertune_timing_qualification_window_seconds",
                            "hypertune_timing_min_recovery_domain_ratio",
                            "hypertune_timing_min_recovery_yield_ratio",
                            "hypertune_timing_domain_reapproach_enabled",
                            "regulator_current_warning_a",
                            "regulator_current_hard_limit_a",
                            "hypertune_timing_max_no_improvement_steps",
                            "hypertune_timing_confirmation_windows",
                            "hypertune_timing_error_trigger_windows",
                            "hypertune_timing_domain_trigger_windows",
                            "hypertune_timing_yield_trigger_windows",
                            "hypertune_timing_retry_cooldown_seconds",
                            "hypertune_timing_retry_max_cooldown_seconds",
                            "hypertune_timing_retry_backoff_multiplier",
                            "hypertune_bridge_frontier_handoff_failures",
                            "hypertune_timing_evidence_ttl_seconds",
                            "hypertune_timing_learned_floor_ttl_seconds",
                            "hypertune_timing_min_domain_ratio",
                            "hypertune_timing_collapse_domain_ratio",
                            "hypertune_timing_collapse_window_fraction",
                            "hypertune_timing_min_expected_yield_ratio",
                            "hypertune_timing_material_error_improvement_pct",
                            "hypertune_timing_material_domain_improvement",
                            "hypertune_timing_material_hashrate_improvement_pct",
                            "hypertune_timing_temperature_guardband_c",
                            "hypertune_timing_vr_temperature_guardband_c",
                            "hypertune_timing_max_power_fraction",
                            "hypertune_timing_max_fan_pct",
                            "hypertune_timing_min_actual_voltage_delta_mv",
                            "hypertune_timing_environment_retry_delta_c",
                            "hypertune_timing_settling_windows",
                            "hypertune_timing_settling_max_temperature_slope_c_per_min",
                            "hypertune_timing_settling_max_vr_temperature_slope_c_per_min",
                            "hypertune_timing_thermal_regression_windows",
                            "hypertune_timing_aba_verification_enabled",
                            "hardened_profiles_enabled",
                            "hardened_profile_min_eligible_windows",
                            "hardened_profile_min_recent_eligible_windows",
                            "hardened_profile_soak_hours",
                            "hardened_profile_required_distinct_days",
                            "hardened_profile_required_restart_tests",
                            "hardened_profile_post_restart_soak_seconds",
                            "hardened_profile_restart_reconnect_timeout_seconds",
                            "hardened_profile_auto_restart_tests_enabled",
                            "hardened_profile_restart_test_interval_seconds",
                            "hardened_profile_max_network_gap_seconds",
                            "hardened_profile_failure_probation_seconds",
                            "hardened_profile_recovery_soak_seconds",
                            "hardened_profile_weather_guardband_c",
                            "hardened_profile_min_weather_span_c",
                            "hardened_profile_require_weather_match",
                            "hardened_profile_max_age_days",
                            "hardened_profile_restore_enabled",
                            "hardened_profile_restore_step_mhz",
                            "hardened_profile_restore_voltage_step_mv",
                            "hardened_profile_restore_min_level",
                            "hardened_profile_min_expected_yield_ratio",
                            "hardened_profile_min_domain_ratio",
                            "crash_recovery_enabled",
                            "recovery_safe_start_enabled",
                            "recovery_startup_soak_seconds",
                            "recovery_zero_hash_seconds",
                            "recovery_api_failure_threshold",
                            "recovery_verify_seconds",
                            "recovery_cooldown_seconds",
                            "recovery_max_restarts",
                            "recovery_max_crashes",
                            "recovery_derate_step_mhz",
                            "recovery_min_input_voltage_mv",
                            "recovery_min_hashrate_ratio",
                            "recovery_policy_mode",
                            "recovery_probation_healthy_windows",
                            "recovery_probation_release_step_mhz",
                            "recovery_regulator_alternate_voltage_delta_mv",
                            "recovery_zero_hash_quarantine_seconds",
                            "recovery_unexpected_reset_quarantine_seconds",
                            "recovery_recurrence_window_seconds",
                            "recovery_escalation_containment_seconds",
                            "recovery_environment_cooler_margin_c",
                            "weather_tracking_enabled",
                            "weather_provider",
                            "weather_poll_seconds",
                            "weather_max_age_seconds",
                        )
                    },
                },
            )
        except Exception as error:
            # Constructor is already advisory, but retain a final isolation layer
            # so no future logger regression can prevent the recovery loop.
            log_callback(
                f"{bitaxe_ip} -> Structured logging unavailable: {type(error).__name__}: {error}",
                "warning",
            )
            run_logger = None

    def _event(event_name, payload=None, **correlation):
        if run_logger is not None:
            run_logger.emit(event_name, payload or {}, **correlation)

    _event(
        "device_identity_bound",
        {
            "device_id": device_id,
            "host": bitaxe_ip,
            "configured_mac_verified": True,
            "migrations": identity_migrations,
        },
    )
    _event(
        "firmware_capability_assessed",
        capability_assessment.as_dict(),
    )

    def _drain_recovery_constraint_events():
        for transition in recovery_tracker.consume_constraint_transitions():
            event_name = str(
                transition.get("event") or "recovery_constraint_transition"
            )
            _event(
                event_name,
                {
                    key: value
                    for key, value in transition.items()
                    if key != "event"
                },
            )

    _event(
        "recovery_profile_selected",
        {
            "frequency_mhz": recovery_frequency,
            "voltage_mv": recovery_voltage,
            "source": (
                "configured_override"
                if configured_miner.get("recovery_freq") or configured_miner.get("recovery_volt")
                else "device_asic_defaults"
            ),
            "runtime_max_frequency_mhz": recovery_tracker.runtime_max_frequency,
        },
    )

    if hypertune_mode == "commission":
        commission_started_at = time.time()
        pending_receipt = {
            "version": COMMISSION_RECEIPT_VERSION,
            "issued_at_epoch": commission_started_at,
            "issued_at_utc": datetime.fromtimestamp(
                commission_started_at, timezone.utc
            ).isoformat(timespec="milliseconds"),
            "outcome": "pending",
            "configured_bounds": configured_bounds,
            "recovery_point": OperatingPoint(
                int(recovery_frequency), int(recovery_voltage)
            ).as_dict(),
            "reason": "a new commissioning run must pass before Active mode",
        }
        pending_ok, pending_detail = _save_commission_receipt(
            commission_receipt_path, pending_receipt
        )
        _event(
            "commission_receipt_invalidated",
            {
                "success": pending_ok,
                "detail": (
                    os.path.basename(pending_detail)
                    if pending_ok
                    else pending_detail
                ),
            },
        )
        if not pending_ok:
            log_callback(
                f"{bitaxe_ip} -> Commissioning start blocked because the Active-mode "
                f"receipt could not be invalidated ({pending_detail}).",
                "error",
            )
            if run_logger is not None:
                run_logger.close("commission_receipt_invalidation_failed")
            with _active_recovery_tracker_lock:
                if _active_recovery_trackers.get(device_id) is recovery_tracker:
                    _active_recovery_trackers.pop(device_id, None)
            _unregister_worker(stop_event)
            return

    configured_start_frequency = start_freq if start_freq not in [None, ""] else min_freq
    configured_start_voltage = start_volt if start_volt not in [None, ""] else min_volt
    safe_start_enabled = bool(
        recovery_policy.enabled
        and config.get("recovery_safe_start_enabled", True)
    )
    startup_soak_seconds = max(
        0,
        _coerce_int(config.get("recovery_startup_soak_seconds")) or 0,
    )
    recent_recovery_state = (
        recovery_tracker.hold
        or recovery_tracker.runtime_max_frequency < max_freq
        or time.time() < recovery_tracker.cooldown_until
    )
    active_anchor = None
    active_system_info = None
    auto_recommission_enabled = bool(
        config.get("hypertune_auto_recommission_after_crash", True)
    )
    auto_recommission_pending = False
    auto_recommission_reason = ""
    auto_recommission_attempt = 0
    auto_recommission_attempt_announced = 0
    auto_recommission_retry_at = 0.0
    active_commission_authorization_required = bool(
        hypertune_mode == "active"
        and config.get("hypertune_require_commission_for_active", True)
    )
    active_commission_authorized = not active_commission_authorization_required
    if active_commission_authorization_required:
        active_system_info = get_system_info(bitaxe_ip)
        receipt, receipt_error = _load_commission_receipt(commission_receipt_path)
        receipt_reasons = [receipt_error] if receipt_error else []
        if not isinstance(active_system_info, dict):
            receipt_reasons.append(
                "live telemetry is unavailable for commissioning receipt validation"
            )
        else:
            active_anchor, validation_reasons = _validate_commission_receipt(
                receipt,
                configured_bounds=configured_bounds,
                recovery_point=OperatingPoint(
                    int(recovery_frequency), int(recovery_voltage)
                ),
                runtime_max_frequency=recovery_tracker.runtime_max_frequency,
                system_info=active_system_info,
                device_id=device_id,
                current_capability_context=capability_assessment.context,
                max_age_hours=config.get(
                    "hypertune_commission_receipt_max_age_hours", 168
                ),
                latest_recovery_failure_epoch=recovery_tracker.last_crash_at,
            )
            receipt_reasons.extend(validation_reasons)
        receipt_reasons = [reason for reason in receipt_reasons if reason]
        if active_anchor is None:
            auto_eligible, auto_reason = _auto_recommission_eligible(
                receipt,
                latest_recovery_failure_epoch=recovery_tracker.last_crash_at,
            )
            auto_recommission_pending = bool(
                auto_recommission_enabled
                and recovery_policy.enabled
                and isinstance(active_system_info, dict)
                and auto_eligible
            )
            auto_recommission_reason = auto_reason
            if auto_recommission_pending:
                auto_recommission_retry_at = max(
                    time.time(), recovery_tracker.cooldown_until
                )
                _event(
                    "active_auto_recommission_queued",
                    {
                        "reason": auto_reason,
                        "failed_receipt_gates": receipt_reasons,
                        "receipt": os.path.basename(commission_receipt_path),
                        "cooldown_until_epoch": recovery_tracker.cooldown_until,
                        "runtime_max_frequency_mhz": (
                            recovery_tracker.runtime_max_frequency
                        ),
                    },
                )
                log_callback(
                    f"{bitaxe_ip} -> Active authorization was invalidated by the "
                    "latest recorded crash. Automatic safe requalification is "
                    "queued and will begin after recovery cooldown and healthy "
                    "startup soak complete; no manual mode change is required.",
                    "warning",
                )
            else:
                _event(
                    "active_start_blocked",
                    {
                        "reason": "commissioning receipt is required",
                        "failed_gates": receipt_reasons,
                        "automatic_recommission": {
                            "enabled": auto_recommission_enabled,
                            "eligible": auto_eligible,
                            "reason": auto_reason,
                        },
                        "receipt": os.path.basename(commission_receipt_path),
                        "runtime_max_frequency_mhz": (
                            recovery_tracker.runtime_max_frequency
                        ),
                    },
                )
                log_callback(
                    f"{bitaxe_ip} -> Active mode start blocked: "
                    + "; ".join(
                        receipt_reasons or ["commissioning receipt is invalid"]
                    )
                    + f". Automatic post-crash requalification is unavailable "
                    f"({auto_reason}). Run Commission successfully before Active mode.",
                    "error",
                )
                if run_logger is not None:
                    run_logger.close(
                        "active_start_blocked",
                        {
                            "failed_gates": receipt_reasons,
                            "automatic_recommission_reason": auto_reason,
                        },
                    )
                with _active_recovery_tracker_lock:
                    if _active_recovery_trackers.get(device_id) is recovery_tracker:
                        _active_recovery_trackers.pop(device_id, None)
                _unregister_worker(stop_event)
                return
        else:
            if _coerce_int(receipt.get("version")) == 1:
                upgraded_receipt = {
                    **receipt,
                    "version": COMMISSION_RECEIPT_VERSION,
                    "device_id": device_id,
                    "device_context": dict(capability_assessment.context),
                }
                upgraded, upgrade_detail = _save_commission_receipt(
                    commission_receipt_path,
                    upgraded_receipt,
                )
                _event(
                    "commission_receipt_schema_upgraded"
                    if upgraded
                    else "commission_receipt_schema_upgrade_failed",
                    {
                        "success": upgraded,
                        "from_version": 1,
                        "to_version": COMMISSION_RECEIPT_VERSION,
                        "detail": (
                            os.path.basename(upgrade_detail)
                            if upgraded
                            else upgrade_detail
                        ),
                    },
                )
                if upgraded:
                    receipt = upgraded_receipt
                else:
                    log_callback(
                        f"{bitaxe_ip} -> Existing Commission authorization is valid, "
                        f"but its capability-binding upgrade could not be persisted: "
                        f"{upgrade_detail}",
                        "warning",
                    )
            active_commission_authorized = True
            _event(
                "commission_receipt_accepted",
                {
                    "anchor_point": active_anchor.as_dict(),
                    "receipt": os.path.basename(commission_receipt_path),
                    "runtime_max_frequency_mhz": (
                        recovery_tracker.runtime_max_frequency
                    ),
                },
            )

    # Automatic post-crash requalification must always begin from the recovery
    # profile, even when the failed-profile constraint has already expired or
    # generic safe-start was disabled by the operator.
    recent_recovery_state = recent_recovery_state or auto_recommission_pending

    recovery_enforcement_required = False
    attach_info = None
    initial_write_source = None
    active_resume_live = False
    if hypertune_mode in {"observe", "commission"}:
        attach_info = get_system_info(bitaxe_ip)
        attached_frequency = (
            _coerce_int((attach_info or {}).get("frequency"))
            or _coerce_int((attach_info or {}).get("actualFrequency"))
        )
        attached_voltage = (
            _coerce_int((attach_info or {}).get("coreVoltage"))
            or _coerce_int((attach_info or {}).get("coreVoltageActual"))
        )
        if not isinstance(attach_info, dict) or not attached_frequency or not attached_voltage:
            _event(
                "attachment_failed",
                {"reason": "requested frequency/voltage telemetry unavailable"},
            )
            if run_logger is not None:
                run_logger.close("attachment_failed")
            log_callback(
                f"{bitaxe_ip} -> {hypertune_mode.title()} mode could not read the live "
                "frequency and voltage. No settings were changed; tuner start cancelled.",
                "error",
            )
            with _active_recovery_tracker_lock:
                if _active_recovery_trackers.get(device_id) is recovery_tracker:
                    _active_recovery_trackers.pop(device_id, None)
            _unregister_worker(stop_event)
            return
        current_frequency = attached_frequency
        current_voltage = attached_voltage
        safe_start_enabled = False
        _event(
            "attached_to_live_point",
            {
                "point": {
                    "frequency_mhz": current_frequency,
                    "voltage_mv": current_voltage,
                },
                "no_initial_write": True,
                "telemetry": safe_telemetry_snapshot(attach_info),
            },
        )
        log_callback(
            f"{bitaxe_ip} -> {hypertune_mode.title()} mode attached at "
            f"{current_frequency}MHz/{current_voltage}mV without changing miner settings.",
            "info",
        )
        if recent_recovery_state and recovery_policy.enabled:
            recovery_enforcement_required = True
            current_frequency = recovery_frequency
            current_voltage = recovery_voltage
            _event(
                "persisted_recovery_state_requires_safe_profile",
                {
                    "attached_point": {
                        "frequency_mhz": attached_frequency,
                        "voltage_mv": attached_voltage,
                    },
                    "safe_point": {
                        "frequency_mhz": recovery_frequency,
                        "voltage_mv": recovery_voltage,
                    },
                    "hold": recovery_tracker.hold,
                    "runtime_max_frequency_mhz": recovery_tracker.runtime_max_frequency,
                    "cooldown_until_epoch": recovery_tracker.cooldown_until,
                },
            )
            log_callback(
                f"{bitaxe_ip} -> Persisted crash recovery state is active; the "
                f"recovery governor will enforce {recovery_frequency}MHz/"
                f"{recovery_voltage}mV before {hypertune_mode} monitoring begins.",
                "warning",
            )
    elif hypertune_mode == "active" and active_anchor is not None:
        startup_floor = _commissioned_602_floor(
            active_system_info, active_anchor, min_freq, recovery_frequency
        ) if not recent_recovery_state else None
        live_bridge_point, live_bridge_reasons = _validate_live_active_bridge_point(
            active_system_info,
            commissioned_anchor=active_anchor,
            configured_bounds=configured_bounds,
            runtime_max_frequency=recovery_tracker.runtime_max_frequency,
            recovery_policy=recovery_tracker.policy,
            max_temperature_c=max_temp,
            max_power_w=max_watts,
            max_vr_temperature_c=max_vr_temp,
        )
        if startup_floor is not None:
            current_frequency = startup_floor.frequency_mhz
            current_voltage = startup_floor.voltage_mv
            initial_write_source = "commissioned_floor"
            _event("commissioned_floor_start", {
                "point": startup_floor.as_dict(), "commissioned_anchor": active_anchor.as_dict(),
            })
            log_callback(
                f"{bitaxe_ip} -> Starting the 602 at its existing minimum clock "
                f"{current_frequency}MHz/{current_voltage}mV. Startup health checks required.",
                "info",
            )
        elif live_bridge_point is not None:
            current_frequency = live_bridge_point.frequency_mhz
            current_voltage = live_bridge_point.voltage_mv
            active_resume_live = True
            initial_write_source = "live_bridge_resume"
            _event(
                "active_live_bridge_resumed",
                {
                    "point": live_bridge_point.as_dict(),
                    "commissioned_anchor": active_anchor.as_dict(),
                    "runtime_max_frequency_mhz": recovery_tracker.runtime_max_frequency,
                    "no_initial_write": True,
                    "telemetry": safe_telemetry_snapshot(active_system_info),
                },
            )
            log_callback(
                f"{bitaxe_ip} -> Active mode safely reattached to the live bridge "
                f"point {current_frequency}MHz/{current_voltage}mV without changing "
                "miner settings. A healthy soak is required before bridge progress "
                "continues.",
                "info",
            )
        else:
            current_frequency = active_anchor.frequency_mhz
            current_voltage = active_anchor.voltage_mv
            initial_write_source = "commissioned_anchor"
            _event(
                "active_live_bridge_resume_rejected",
                {
                    "failed_gates": live_bridge_reasons,
                    "commissioned_anchor": active_anchor.as_dict(),
                    "telemetry": safe_telemetry_snapshot(active_system_info),
                },
            )
            log_callback(
                f"{bitaxe_ip} -> Active mode accepted commissioned anchor "
                f"{current_frequency}MHz/{current_voltage}mV. A healthy soak and "
                "bounded bridge are required before frontier optimization.",
                "info",
            )
    elif recent_recovery_state or safe_start_enabled:
        current_frequency = recovery_frequency
        current_voltage = recovery_voltage
        initial_write_source = "startup_recovery_profile"
        if recent_recovery_state:
            log_callback(
                f"{bitaxe_ip} -> Recent crash quarantine is active; starting from the "
                f"recovery profile instead of {configured_start_frequency}MHz/"
                f"{configured_start_voltage}mV.",
                "warning",
            )
        else:
            log_callback(
                f"{bitaxe_ip} -> Safe startup enabled: beginning at "
                f"{recovery_frequency}MHz/{recovery_voltage}mV for a "
                f"{startup_soak_seconds}s healthy soak before guarded ramp-up.",
                "info",
            )
    else:
        current_frequency = configured_start_frequency
        current_voltage = configured_start_voltage
        initial_write_source = "startup"

    # Remember original start settings for recovery bounds / defaults
    original_start_frequency = (
        current_frequency if hypertune_mode in {"observe", "commission"} else configured_start_frequency
    )
    original_start_voltage = (
        current_voltage if hypertune_mode in {"observe", "commission"} else configured_start_voltage
    )
    safety_min_frequency = min(min_freq, recovery_frequency)
    safety_min_voltage = min(min_volt, recovery_voltage)

    # Normalize optional VR temp limit (blank => no limit)
    try:
        max_vr_temp = float(max_vr_temp) if max_vr_temp not in (None, "") else float("inf")
    except (TypeError, ValueError):
        max_vr_temp = float("inf")

    try:
        configured_max_error_pct = float(
            configured_miner.get("max_error_pct", DEFAULT_MAX_ERROR_PCT)
        )
    except (TypeError, ValueError):
        configured_max_error_pct = DEFAULT_MAX_ERROR_PCT
    if not math.isfinite(configured_max_error_pct) or configured_max_error_pct < 0:
        configured_max_error_pct = DEFAULT_MAX_ERROR_PCT

    optimizer = HypertuneController(
        OptimizerPolicy.from_config(config),
        output_current_policy=current_policy,
        min_frequency=min_freq,
        max_frequency=max_freq,
        min_voltage=min_volt,
        max_voltage=max_volt,
        max_temperature=max_temp,
        max_power=max_watts,
        max_vr_temperature=(None if max_vr_temp == float("inf") else max_vr_temp),
        max_error_pct=configured_max_error_pct,
        initial_point=OperatingPoint(
            int(current_frequency), int(current_voltage)
        ),
        store_path=_hypertune_state_path(
            bitaxe_name or configured_miner.get("nickname") or "miner",
            normalized_mac,
            logs_dir,
        ),
        voltage_floor_by_frequency=[
            (tier["frequency_(mhz)"], tier["voltage"])
            for tier in tier_list
            if "frequency_(mhz)" in tier and "voltage" in tier
        ],
        context={
            **capability_assessment.context,
            "device_id": device_id,
            "cooling_profile": config.get("hypertune_cooling_profile", "default"),
            "asic_type": bitaxe_type,
        },
    )
    timing_margin = TimingMarginController(
        TimingMarginPolicy.from_config(config),
        output_current_policy=current_policy,
        sustained_search=optimizer.sustained_search,
        min_frequency=safety_min_frequency,
        max_frequency=max_freq,
        min_voltage=safety_min_voltage,
        max_voltage=max_volt,
        frequency_step_mhz=max(
            1, _coerce_int(config.get("frequency_step")) or FREQUENCY_STEP
        ),
        max_temperature_c=max_temp,
        max_power_w=max_watts,
        max_vr_temperature_c=(
            None if max_vr_temp == float("inf") else max_vr_temp
        ),
        max_error_pct=configured_max_error_pct,
        initial_point=OperatingPoint(
            int(current_frequency), int(current_voltage)
        ),
        store_path=_timing_margin_state_path(
            bitaxe_name or configured_miner.get("nickname") or "miner",
            normalized_mac,
            logs_dir,
        ),
        device_context={
            **capability_assessment.context,
            "device_id": device_id,
            "cooling_profile": config.get("hypertune_cooling_profile", "default"),
            "current_warning_a": current_policy.warning_a if current_policy else None,
            "current_hard_limit_a": current_policy.hard_limit_a if current_policy else None,
        },
    )

    def _new_commissioner(point: OperatingPoint) -> CommissioningController:
        return CommissioningController(
            optimizer,
            point,
            minimum_frequency=safety_min_frequency,
            maximum_frequency=min(
                int(max_freq), int(recovery_tracker.runtime_max_frequency)
            ),
            frequency_step_mhz=config.get("hypertune_commission_frequency_step_mhz", 5),
            baseline_windows=config.get("hypertune_commission_baseline_windows", 2),
            confirmations=config.get("hypertune_commission_confirmations", 2),
            max_duration_seconds=config.get("hypertune_commission_max_duration_seconds", 7200),
        )

    commissioner = None
    commission_receipt_saved = False
    controller = optimizer
    if hypertune_mode == "commission":
        commissioner = _new_commissioner(
            OperatingPoint(int(current_frequency), int(current_voltage))
        )
        controller = commissioner
    elif auto_recommission_pending:
        auto_recommission_attempt = 1
        commissioner = _new_commissioner(
            OperatingPoint(int(current_frequency), int(current_voltage))
        )
        controller = commissioner

    load_guard = LoadGuard()
    cooling_monitor = CoolingMonitor()
    emergency = EmergencyPause()
    timing_margin.current_forecast = optimizer.current_forecast
    limits = {
        "asic_c": max_temp, "vr_c": max_vr_temp if math.isfinite(max_vr_temp) else None,
        "power_w": max_watts, "hard_power_w": hard_max_watts,
        "current_a": current_policy.warning_a if current_policy else None,
        "hard_current_a": current_policy.hard_limit_a if current_policy else None,
        "error_pct": configured_max_error_pct, "frequency_mhz": max_freq, "voltage_mv": max_volt,
        "input_mv": recovery_tracker.policy.min_input_voltage_mv,
    }
    live_limits = None
    if hypertune_mode == "active" and current_policy and capability_control_authorized:
        live_limits = LiveLimits(
            device_id=device_id, host=bitaxe_ip, info=startup_system_info, miner=configured_miner,
            config=config, global_config=global_config, limits=limits, bounds=configured_bounds,
            stop_event=stop_event,
            power_ceiling=(GAMMA_EXTENDED_W if supports_extended_limits(startup_system_info)
                           else _exploration_budget(startup_system_info, None)),
            receipt_required=active_commission_authorization_required,
        )
    history_context = {
        "identity": device_id, "device": capability_assessment.context, "limits": limits,
        "bounds": configured_bounds, "criteria": MEASUREMENT_CRITERIA_VERSION,
        "cooling": config.get("hypertune_cooling_profile", "default"),
        "fan": config.get("fan_telemetry_enabled", True), "tiers": tier_list,
        "sustained_search": optimizer.sustained_search,
        "commission_required": active_commission_authorization_required,
        "recovery": [recovery_frequency, recovery_voltage],
    }
    def bind_history_settings():
        fractions = power_fractions(config)
        # Avoid changing existing checkpoint identities for the default settings.
        if fractions == power_fractions({}):
            history_context.pop("power_fractions", None)
        else:
            history_context["power_fractions"] = fractions
        revision = config.get("hypertune_supply_revision", 1)
        if revision != 1:
            history_context["supply_revision"] = revision
        else:
            history_context.pop("supply_revision", None)

    bind_history_settings()
    history = OperatingHistory(
        _history_path(logs_dir, normalized_mac), history_context, time.time(),
        learn_silicon=bool(current_policy and hypertune_mode in {"active", "observe"}
                           and capability_control_authorized),
    )
    history.event(time.time(), "controller_start")
    routes = RecoveryRoutes(history)
    rapid = RapidRamp(history, time.time())
    clean_climb = CleanClimb()
    pending_restore_id = None
    ramp_stage = "clock_recovery"
    metrics_context = _metrics_context(normalized_mac, capability_assessment.context, config, current_policy)
    resume_reason = "standard startup"
    restart_started_at = None
    if (history.checkpoint and hypertune_mode == "active" and active_commission_authorized
            and not recent_recovery_state and not active_resume_live and current_policy
            and limits["vr_c"] is not None and recovery_policy.enabled):
        live = active_system_info or startup_system_info
        if (_normalize_mac(live.get("macAddr") or live.get("mac")) == normalized_mac
                and capability_context(live)["fingerprint"] == capability_assessment.context["fingerprint"]):
            for attempt in range(1, CHECKPOINT_POLLS + 1):
                evidence = {}
                resume_point, resume_reason = _validated_checkpoint(
                    history.checkpoint, live, now=time.time(), tracker=recovery_tracker,
                    timing=timing_margin, bounds=configured_bounds, limits=limits,
                    policy=current_policy, weather=get_weather_snapshot(time.time()) or {},
                    evidence=evidence,
                )
                _event("checkpoint_evaluated", {
                    "attempt": attempt, "accepted": bool(resume_point),
                    "reason": resume_reason, "measurements": evidence,
                })
                if resume_point or attempt == CHECKPOINT_POLLS or not evidence.get("retry_sample"):
                    break
                log_callback(f"{bitaxe_ip} -> Checkpoint reading just outside its limit ({resume_reason}). "
                             "Checking one fresh poll before safe startup.", "info")
                if stop_event.wait(min(5, max(1, recovery_policy.poll_seconds))):
                    break
                fresh = get_system_info(bitaxe_ip)
                if (not isinstance(fresh, dict)
                        or _normalize_mac(fresh.get("macAddr") or fresh.get("mac")) != normalized_mac
                        or capability_context(fresh)["fingerprint"] != capability_assessment.context["fingerprint"]
                        or (_coerce_float(fresh.get("uptimeSeconds")) or 0) <= float(live["uptimeSeconds"])):
                    resume_reason = "checkpoint retry lacked fresh telemetry from the same miner"
                    _event("checkpoint_evaluated", {"attempt": attempt + 1, "accepted": False, "reason": resume_reason})
                    break
                live = fresh
            if resume_point:
                current_frequency, current_voltage = resume_point.frequency_mhz, resume_point.voltage_mv
                active_resume_live = True
                initial_write_source = "verified_checkpoint"
                optimizer.reset(resume_point, resume_reason, preserve_profiles=False)
                timing_margin.note_external_action(resume_point, resume_reason)
                history.event(time.time(), "reattached", resume_point)
                log_callback(f"{bitaxe_ip} -> Verified live checkpoint at {current_frequency}MHz/"
                             f"{current_voltage}mV. Repeating startup soak without a write.", "info")
            else:
                log_callback(f"{bitaxe_ip} -> Checkpoint rejected ({resume_reason}). Using safe startup.", "warning")
    window_peak_a = None
    window_slope_a = None
    window_peak_w = None
    window_slope_w = None
    window_status = {}
    last_adjustment = ""
    rollback_retry = RollbackRetry()
    boot_rollback = _BootRollbackProof()
    pending_setting_verification = None
    last_setting_info = _setting_reference(startup_system_info)
    setting_verify_timeout = max(
        5.0,
        float(config.get("hypertune_setting_verify_timeout_seconds", 30) or 30),
    )

    def _apply_settings_logged(core_voltage, frequency, source, reason=""):
        """Correlate request, HTTP acknowledgement, and later telemetry readback."""
        nonlocal pending_setting_verification, rollback_retry, ramp_stage
        if source != "rapid_ramp" and rapid.active:
            rapid.stop("Another controller took priority")
        optimizer.handoff.block("Settings change awaiting readback")
        if source == "maintenance_park" and not (optimizer.maintenance and optimizer.handoff.requested):
            return False, "Update preparation cancelled"
        if source == "power_off" and not (optimizer.maintenance and optimizer.power_off):
            return False, "Power-off preparation cancelled"
        if source != "power_off" and (plan := optimizer.power_off):
            plan.invalidate("Another setting change cancelled power-off readiness")
        if stop_event.is_set():
            return False, f"{bitaxe_ip} -> Tuner stopping. Settings request cancelled."
        if ((frequency > max_freq and frequency > current_frequency)
                or (core_voltage > max_volt and core_voltage > current_voltage)):
            return False, f"{bitaxe_ip} -> Increase exceeds the active clock or voltage ceiling"
        if (source not in {"crash_recovery", "persisted_recovery_state", "timing_episode_deadline"}
                and (load_guard.reason or timing_margin.pending_rollback)
                and (frequency > current_frequency or core_voltage > current_voltage)):
            return False, f"{bitaxe_ip} -> Increase blocked during load recovery"
        if not capability_control_authorized:
            message = (
                f"{bitaxe_ip} -> Firmware capability registry denied a settings "
                f"write for {device_id}: "
                + "; ".join(passive_capability_assessment.reasons)
            )
            _event(
                "capability_setting_denied",
                {
                    "source": source,
                    "candidate": {
                        "frequency_mhz": int(frequency),
                        "voltage_mv": int(core_voltage),
                    },
                    "assessment": passive_capability_assessment.as_dict(),
                },
            )
            log_callback(message, "error")
            return False, message
        authorization = recovery_tracker.authorize_candidate(
            int(frequency),
            int(core_voltage),
            current_frequency_mhz=int(current_frequency),
            current_voltage_mv=int(current_voltage),
            source=str(source),
        )
        authorization_payload = {
            "candidate": {
                "frequency_mhz": int(frequency),
                "voltage_mv": int(core_voltage),
            },
            "current": {
                "frequency_mhz": int(current_frequency),
                "voltage_mv": int(current_voltage),
            },
            "source": source,
            "authorization": authorization.as_dict(),
        }
        _event(
            "recovery_candidate_authorized"
            if authorization.allowed
            else "recovery_candidate_denied",
            authorization_payload,
        )
        if authorization.mode == "shadow" and (
            authorization.shadow_allowed is not None
            and authorization.shadow_allowed != authorization.allowed
        ):
            _event("recovery_shadow_policy_disagreement", authorization_payload)
        if not authorization.allowed:
            message = (
                f"{bitaxe_ip} -> Recovery policy denied {int(frequency)}MHz/"
                f"{int(core_voltage)}mV ({source}): {authorization.reason}."
            )
            log_callback(message, "warning")
            return False, message
        request_id = (
            run_logger.new_id("setting-request") if run_logger is not None else None
        )
        requested = {
            "frequency_mhz": int(frequency),
            "voltage_mv": int(core_voltage),
            "source": source,
            "reason": reason,
        }
        _event("setting_requested", requested, request_id=request_id)
        request_started = time.monotonic()
        exploring = hypertune_mode == "active" and source in {
            "active", "safety_recovery_or_legacy", "timing_margin", "hardened_recovery_restore", "rapid_ramp"}
        trial_602 = optimizer.gamma602_search and source == "active"
        asic_reserve, vr_reserve = temperature_guardbands(
            optimizer.policy, pressure=trial_602 and optimizer.policy.fan_telemetry_enabled
        ) if exploring else (0, 0)
        write_evidence = {}
        history.invalidate()
        track_crash = source == "crash_recovery" and current_policy and hypertune_mode in {"active", "commission"}
        if track_crash:
            # A regulator that is already off cannot supply a usable movement
            # reference. Require the exact safe pair once it is energized.
            reference = last_setting_info if _setting_matches(
                last_setting_info, last_setting_info.get("frequency"), last_setting_info.get("coreVoltage"),
                measured=True,
            ) else None
            timing_margin.require_reduction(OperatingPoint(int(frequency), int(core_voltage)), reference=reference)
            rollback_retry = RollbackRetry()
        decision_at = time.time()
        applied_ok, applied_msg = apply_system_settings(
            bitaxe_ip, int(core_voltage), int(frequency),
            stop_event=stop_event,
            output_current_policy=current_policy,
            write_evidence=write_evidence,
            expected_mac=normalized_mac,
            expected_context_fingerprint=capability_assessment.context.get("fingerprint"),
            expected_before=(OperatingPoint(int(current_frequency), int(current_voltage))
                             if trial_602 or source in {"hardened_recovery_restore", "maintenance_park",
                                                       "rapid_ramp", "commissioned_floor", "power_off"} else None),
            reduction_only=(
                source in {"timing_episode_deadline", "instantaneous_safety", "crash_recovery",
                           "maintenance_park", "commissioned_floor", "power_off"}
                or (source == "timing_margin" and frequency < current_frequency and core_voltage <= current_voltage)
            ),
            safety_limits={"max_temp": max_temp - asic_reserve,
                           "max_vr_temp": max_vr_temp - vr_reserve,
                           "fine_step_mhz": optimizer.policy.min_frequency_step_mhz if exploring else None,
                           "current_forecast": optimizer.current_forecast,
                           "window_peak_a": window_peak_a if exploring else None,
                           "current_slope": window_slope_a if exploring else None,
                           "gamma602_trial": trial_602,
                           "error_limit": optimizer.max_error_pct,
                           "ramp_reference": rapid.previous if source == "rapid_ramp" else None,
                           "saved_point": source == "rapid_ramp",
                           "minimum_fan_rpm": (max(1, optimizer.policy.cooling_pressure_min_fan_rpm)
                                               if trial_602 and optimizer.policy.fan_telemetry_enabled else None),
                           "power_budget_w": (optimizer.gamma602_trial_watts if trial_602
                                              else max_watts if optimizer.sustained_search else None),
                           "extended_budget": max_watts > GAMMA_REFERENCE_W,
                           "staged_step": exploring and optimizer.sustained_search and current_frequency >= min_freq,
                           "window_peak_w": window_peak_w if exploring else None,
                           "power_slope": window_slope_w if exploring else None,
                           "hard_max_watts": max_watts if exploring else hard_max_watts,
                           "min_input_voltage_mv": recovery_tracker.policy.min_input_voltage_mv},
        )
        latency_ms = round((time.monotonic() - request_started) * 1000.0, 3)
        routes.requested(decision_at, OperatingPoint(int(frequency), int(core_voltage)), bool(applied_ok))
        if applied_ok and frequency < min_freq:
            ramp_stage = ("voltage_preparation" if frequency == current_frequency and core_voltage > current_voltage
                          else "clock_recovery")
        history.decision(decision_at, OperatingPoint(int(frequency), int(core_voltage)),
                         dispatched=bool(applied_ok or write_evidence.get("in_flight")), source=source,
                         purpose=(timing_margin.phase.value if source == "timing_margin" else
                                  optimizer.challenger_kind or optimizer.role.value if source == "active"
                                  else "voltage_preparation" if frequency == current_frequency and core_voltage > current_voltage
                                  else "clock_recovery" if current_frequency < min_freq else source))
        if track_crash:
            rollback_retry.scheduled(time.monotonic(), applied_ok, setting_verify_timeout)
        _event(
            "setting_acknowledged" if applied_ok else "setting_failed",
            {
                **requested,
                "success": applied_ok,
                "latency_ms": latency_ms,
                "detail": str(applied_msg).replace(bitaxe_ip, "<miner>"),
            },
            request_id=request_id,
        )
        if applied_ok or write_evidence.get("in_flight"):
            if pending_setting_verification is not None:
                previous = pending_setting_verification
                _event(
                    "setting_verification_superseded",
                    {
                        "source": previous["source"],
                        "requested": {
                            "frequency_mhz": previous["frequency_mhz"],
                            "voltage_mv": previous["voltage_mv"],
                        },
                        "superseded_by_source": source,
                    },
                    request_id=previous["request_id"],
                )
            pending_setting_verification = {
                "request_id": request_id,
                "frequency_mhz": int(frequency),
                "voltage_mv": int(core_voltage),
                "source": source,
                "requested_monotonic": time.monotonic(),
                "previous": write_evidence.get("previous", last_setting_info),
            }
            if not applied_ok:
                # No response after dispatch is an unknown outcome. Keep the
                # worker alive, with all evidence and further increases blocked.
                if source == "rapid_ramp":
                    rapid.stop("Request outcome unknown")
                log_callback(f"{bitaxe_ip} -> Acknowledgement lost. Waiting for measured readback.", "warning")
                return source != "crash_recovery", applied_msg
        return applied_ok, applied_msg

    def _verify_pending_setting(info):
        nonlocal pending_setting_verification, rollback_retry, last_setting_info
        last_setting_info = _setting_reference(info)
        pending = pending_setting_verification
        if not pending or not isinstance(info, dict):
            return
        reported_frequency = _coerce_float(info.get("frequency"))
        reported_voltage = _coerce_float(info.get("coreVoltage"))
        actual_frequency = _coerce_float(info.get("actualFrequency"))
        actual_voltage = _coerce_float(info.get("coreVoltageActual"))
        previous = pending["previous"]
        verified = _setting_matches(
            info, pending["frequency_mhz"], pending["voltage_mv"],
            measured=True, previous=previous,
        )
        elapsed = time.monotonic() - pending["requested_monotonic"]
        if verified:
            if pending["source"] == "rapid_ramp":
                rapid.verified(OperatingPoint(pending["frequency_mhz"], pending["voltage_mv"]))
            routes.verified(OperatingPoint(pending["frequency_mhz"], pending["voltage_mv"]))
            history.note(now, "readback", OperatingPoint(pending["frequency_mhz"], pending["voltage_mv"]),
                         seconds=round(elapsed, 3), source=pending["source"])
            _event(
                "setting_verified",
                {
                    "source": pending["source"],
                    "verification_latency_seconds": round(elapsed, 6),
                    "requested": {
                        "frequency_mhz": pending["frequency_mhz"],
                        "voltage_mv": pending["voltage_mv"],
                    },
                    "reported": {
                        "frequency_mhz": reported_frequency,
                        "voltage_mv": reported_voltage,
                        "actual_frequency_mhz": actual_frequency,
                        "actual_voltage_mv": actual_voltage,
                    },
                },
                request_id=pending["request_id"],
            )
            pending_setting_verification = None

        elif elapsed >= setting_verify_timeout:
            if pending["source"] == "power_off" and (plan := optimizer.power_off):
                plan.invalidate("Recovery setting readback failed")
            rapid.stop("Readback timeout")
            routes.finish(now, False, "readback timeout")
            clean_climb.cancel("Readback timeout")
            optimizer.interrupted_target = None
            _event(
                "setting_verification_mismatch",
                {
                    "source": pending["source"],
                    "verification_latency_seconds": round(elapsed, 6),
                    "requested": {
                        "frequency_mhz": pending["frequency_mhz"],
                        "voltage_mv": pending["voltage_mv"],
                    },
                    "reported": {
                        "frequency_mhz": reported_frequency,
                        "voltage_mv": reported_voltage,
                        "actual_frequency_mhz": actual_frequency,
                        "actual_voltage_mv": actual_voltage,
                    },
                },
                request_id=pending["request_id"],
            )
            pending_setting_verification = None
            log_callback(f"{bitaxe_ip} -> Setting unverified after {elapsed:.0f}s. Discarding trial evidence.", "warning")
            if hypertune_mode not in {"active", "commission"} or timing_margin.pending_rollback:
                return
            # Leave a third-party change to the ordinary operator handoff.
            if ((reported_frequency and reported_frequency not in
                 (previous.get("frequency"), pending["frequency_mhz"]))
                    or (reported_voltage and reported_voltage not in
                        (previous.get("coreVoltage"), pending["voltage_mv"]))):
                return
            reason = "requested settings did not produce measured movement"
            load_guard.contain(now, reason)
            timing_margin.abort_for_safety(reason, now=now)
            failed = OperatingPoint(pending["frequency_mhz"], pending["voltage_mv"])
            hardened_registry.note_interruption(failed, reason, fail_pending_tests=True, now=now)
            # Revert a failed increase or complete a failed reduction. Never
            # restore voltage upward after an unverified undervolt.
            target = OperatingPoint(
                int(min(failed.frequency_mhz, previous.get("frequency") or failed.frequency_mhz)),
                int(min(failed.voltage_mv, previous.get("coreVoltage") or failed.voltage_mv)),
            )
            timing_margin.require_reduction(target, reference=_reduction_reference(previous, info, target))
            rollback_retry = RollbackRetry()

    def _recovery_poll_check(sample):
        """Account for recovery polls and require the exact attached device and safe point."""
        nonlocal restart_started_at
        when = time.time()
        valid = isinstance(sample, dict)
        if valid and (_normalize_mac(sample.get("macAddr") or sample.get("mac")) != normalized_mac
                      or capability_context(sample)["fingerprint"] != capability_assessment.context["fingerprint"]):
            history.invalidate()
            return CrashSignal("identity_changed", "Recovery device identity or firmware changed.",
                               restart_recommended=False, manual_hold=True)
        if valid and (_coerce_float(sample.get("hashRate")) or 0) > 1:
            restart_started_at = None
        history.record(when, sample if valid else None, output_current_amps(sample, current_policy) if valid else None,
                       recovery=True, restarting=restart_started_at is not None)
        if not valid:
            return "telemetry unavailable"
        hard_reason = _hard_load_reason(sample, current_policy, limits)
        if hard_reason:
            emergency.due(time.monotonic(), hard_reason)
            load_guard.contain(when, hard_reason)
            return CrashSignal("unsafe_recovery", hard_reason, restart_recommended=False, manual_hold=True)
        if any(_active_telemetry_flag(sample.get(k)) for k in (
                "power_fault", "powerFault", "hardware_fault", "hardwareFault", "asicFault",
                "miningPaused", "overheat_mode")):
            return CrashSignal("unsafe_recovery", "Fault or mining pause reported during recovery.",
                               restart_recommended=False, manual_hold=True)
        safe_f, safe_v = recovery_tracker.effective_safe_point()
        # This runs inside the full recovery soak. An unpowered reference
        # has no usable direction and would fail every healthy reading.
        reference = timing_margin.rollback_reference
        if not _setting_matches(sample, safe_f, safe_v, measured=True,
                                previous=None if core_unpowered(reference) else reference):
            return "recovery setting not corroborated by measured frequency and voltage"
        return _upward_write_denial(
            sample, safe_v, safe_f, current_policy,
            {"max_temp": max_temp, "max_vr_temp": max_vr_temp, "hard_max_watts": hard_max_watts,
             "min_input_voltage_mv": recovery_tracker.policy.min_input_voltage_mv}, verify_load=True,
        )

    def _restart_logged(planned, source, reason=""):
        nonlocal restart_started_at
        if not capability_control_authorized:
            message = (
                f"Error: {bitaxe_ip} -> Firmware capability registry denied restart "
                f"actuation for {device_id}."
            )
            _event(
                "capability_restart_denied",
                {
                    "planned": bool(planned),
                    "source": source,
                    "reason": reason,
                    "assessment": passive_capability_assessment.as_dict(),
                },
            )
            return message
        if source == "crash_recovery" and current_policy:
            confirmed = get_system_info(bitaxe_ip)
            safe_f, safe_v = recovery_tracker.effective_safe_point()
            if (not _setting_matches(confirmed, safe_f, safe_v)
                    or _normalize_mac(confirmed.get("macAddr") or confirmed.get("mac")) != normalized_mac
                    or capability_context(confirmed)["fingerprint"] != capability_assessment.context["fingerprint"]):
                return f"Error: {bitaxe_ip} -> Safe recovery setting was not confirmed before restart."
            if _hard_load_reason(confirmed, current_policy, limits) or any(
                    _active_telemetry_flag(confirmed.get(k)) for k in
                    ("hardware_fault", "hardwareFault", "asicFault", "miningPaused", "overheat_mode")):
                message = "Unsafe recovery conditions prohibit a restart."
                recovery_tracker.mark_manual_hold(message, confirmed)
                return f"Error: {bitaxe_ip} -> {message}"
        request_id = (
            run_logger.new_id("restart-request") if run_logger is not None else None
        )
        payload = {"planned": bool(planned), "source": source, "reason": reason}
        if stop_event.is_set():
            return f"Error: {bitaxe_ip} -> Tuner stopping. Restart request cancelled."
        _event("restart_requested", payload, request_id=request_id)
        history.invalidate()
        request_started = time.monotonic()
        message = restart_bitaxe(bitaxe_ip, planned=bool(planned))
        success = "Error" not in message
        if success:
            restart_started_at = time.time()
            history.event(restart_started_at, "planned_restart", OperatingPoint(current_frequency, current_voltage))
            if history.previous:
                history.previous["restarting"] = True
        _event(
            "restart_acknowledged" if success else "restart_failed",
            {
                **payload,
                "success": success,
                "latency_ms": round((time.monotonic() - request_started) * 1000.0, 3),
                "detail": str(message).replace(bitaxe_ip, "<miner>"),
            },
            request_id=request_id,
        )
        return message

    voltage_range = max_volt - min_volt

    applied_ok = True
    initial_write_required = bool(
        (
            hypertune_mode not in {"observe", "commission"}
            and not active_resume_live
        )
        or recovery_enforcement_required
    )
    if timing_margin.pending_rollback and hypertune_mode in {"active", "commission"}:
        # Recovery owns the next write. Do not apply a higher configured start
        # or exit the worker if the first rollback attempt fails.
        current_frequency = _coerce_int(startup_system_info.get("frequency")) or recovery_frequency
        current_voltage = _coerce_int(startup_system_info.get("coreVoltage")) or recovery_voltage
        if recent_recovery_state:
            timing_margin.require_reduction(
                OperatingPoint(min(recovery_frequency, current_frequency), min(recovery_voltage, current_voltage)),
                reference=last_setting_info,
            )
        initial_write_required = False
        initial_write_source = "resume_pending_rollback"
    if initial_write_required:
        write_source = (
            "persisted_recovery_state"
            if recovery_enforcement_required
            else (initial_write_source or "startup")
        )
        applied_ok, applied_settings = _apply_settings_logged(
            current_voltage,
            current_frequency,
            write_source,
            (
                "enforce persisted safe recovery profile"
                if recovery_enforcement_required
                else (
                    "initialize Active mode at the commissioned anchor"
                    if write_source == "commissioned_anchor"
                    else "initialize tuner operating point"
                )
            ),
        )
        log_callback(applied_settings, "info" if applied_ok else "error")
    if not applied_ok:
        log_callback(
            f"{bitaxe_ip} -> Initial settings could not be applied; stopping this tuner.",
            "error",
        )
        history.close()
        with _active_recovery_tracker_lock:
            if _active_recovery_trackers.get(device_id) is recovery_tracker:
                _active_recovery_trackers.pop(device_id, None)
        if run_logger is not None:
            run_logger.close("initial_setting_write_failed")
        _unregister_worker(stop_event)
        return
    with _active_hypertune_lock:
        _active_hypertune_controllers[device_id] = controller
        _active_timing_margin_controllers[device_id] = timing_margin
        _active_hardened_registries[device_id] = hardened_registry
        _active_histories[device_id] = history
        if live_limits:
            _active_limit_sessions[device_id] = live_limits
        _active_device_hosts[device_id] = bitaxe_ip
        _active_device_metadata[device_id] = {
            "mode": hypertune_mode,
            "limits": limits,
            "startup": {"source": initial_write_source, "reason": resume_reason,
                        "reattached": active_resume_live},
            "performance": history.status(),
            "current_point": {
                "frequency_mhz": int(current_frequency),
                "voltage_mv": int(current_voltage),
            },
            "policy_overrides": dict(
                config.get("device_policy_overrides") or {}
            ),
            "capability": capability_assessment.as_dict(),
            "active_authorization": {
                "required": active_commission_authorization_required,
                "authorized": active_commission_authorized,
                "auto_recommission_enabled": auto_recommission_enabled,
                "auto_recommission_pending": auto_recommission_pending,
                "auto_recommission_attempt": auto_recommission_attempt,
                "auto_recommission_retry_at_epoch": auto_recommission_retry_at,
                "reason": auto_recommission_reason,
            },
        }
        if run_logger is not None:
            _active_run_loggers[device_id] = run_logger

    def _publish_controller_state():
        """Keep the live API aligned when Active enters/leaves requalification."""
        with _active_hypertune_lock:
            _active_hypertune_controllers[device_id] = controller
            metadata = _active_device_metadata.get(device_id)
            if metadata is not None:
                metadata["load_guard"] = load_guard.status()
                metadata["quick_recovery"] = dict(routes.status)
                metadata["rapid_ramp"] = rapid.status
                metadata["clean_restart"] = dict(clean_climb.status)
                metadata["cooling"] = cooling_monitor.status()
                metadata["emergency_pause"] = {
                    "attempts": emergency.attempts, "confirmed": emergency.confirmed, "reason": emergency.reason,
                }
                metadata["performance"] = history.status()
                metadata["window"] = window_status
                metadata["adjustment"] = last_adjustment
                metadata["pending_readback"] = bool(pending_setting_verification)
                if current_policy is not None:
                    metadata["load_guard"].update(
                        peak_a=window_peak_a, warning_a=current_policy.warning_a,
                        hard_limit_a=current_policy.hard_limit_a,
                    )
                metadata["active_authorization"] = {
                    "required": active_commission_authorization_required,
                    "authorized": active_commission_authorized,
                    "auto_recommission_enabled": auto_recommission_enabled,
                    "auto_recommission_pending": auto_recommission_pending,
                    "auto_recommission_attempt": auto_recommission_attempt,
                    "auto_recommission_retry_at_epoch": auto_recommission_retry_at,
                    "reason": auto_recommission_reason,
                }
                metadata["current_point"] = {
                    "frequency_mhz": int(current_frequency),
                    "voltage_mv": int(current_voltage),
                }

    _event(
        "controller_ready",
        {
            "mode": hypertune_mode,
            "initial_point": OperatingPoint(int(current_frequency), int(current_voltage)).as_dict(),
            "initial_write_performed": initial_write_required,
            "initial_write_source": (
                "persisted_recovery_state"
                if recovery_enforcement_required
                else (
                    None
                    if active_resume_live
                    else initial_write_source or "startup"
                    if hypertune_mode not in {"observe", "commission"}
                    else None
                )
            ),
            "controller": controller.status(),
            "timing_margin": timing_margin.status(),
        },
    )

    # ---- Settling + observation window ----
    last_setting_change_time = time.time()
    startup_soak_required = (
        (safe_start_enabled or active_resume_live or initial_write_source == "commissioned_floor")
        and hypertune_mode not in {"observe", "commission"}
        and (
            hypertune_mode == "active"
            or not recent_recovery_state
        )
    )
    startup_soak_complete = not startup_soak_required
    startup_healthy_since = None
    # Active mode is authorized to begin at its freshly commissioned anchor.
    # The startup soak must qualify that exact point; otherwise the generic
    # governor branch below would silently pull the miner back to the recovery
    # floor before any bridge evidence could be collected.  A later recovery
    # cooldown still uses the recovery profile as its hold point.
    startup_hold_frequency = int(current_frequency)
    startup_hold_voltage = int(current_voltage)
    observation_samples = deque()
    observation_window_seconds = None
    observation_window_kind = "qualification"
    binding_cooling_profile = config.get("hypertune_cooling_profile", "default")
    search_policy = {"hypertune_sustained_search_enabled": optimizer.policy.sustained_search_enabled}
    if optimizer.policy.sustained_search_enabled or optimizer.gamma602_search:
        search_policy["frequency_step"] = optimizer.policy.min_frequency_step_mhz
        search_policy["hypertune_voltage_step_mv"] = optimizer.policy.voltage_step_mv
    search_change_logged = False

    # ---- Undervoltage tracking / recovery state ----
    peak_hash_rate = 0.0

    # Count consecutive observation windows where we applied a frequency increase
    # (used for hashrate-drop based undervoltage detection)
    freq_increase_consecutive_sets = 0

    undervolt_mode = False
    undervolt_target_hash = None  # last peak hashrate we are trying to recover to

    # ---- Error-rate recovery state ----
    error_recovery_mode = False
    error_recovery_target = None  # once triggered, aim for avg error <= max_error_pct/2
    error_recovery_frequency_steps = 0
    last_hold_log_time = 0.0
    last_pause_log_time = 0.0
    last_zero_hash_log_time = 0.0
    last_share_stall_log_time = 0.0
    block_level_alerted = False
    last_best_session_diff = 0.0
    last_startup_health_log_time = 0.0

    last_config_refresh = 0
    last_deferred_mode = None
    global_config = load_config()
    config = effective_config_for_miner(global_config, configured_miner)

    # Fixed auto-tuner sample interval (seconds)
    SAMPLE_INTERVAL = 5.0
    rapid_samples = []
    # Until when an interruption without a hardware fault may use proven settings
    # to return. Zero leaves the ordinary climb in charge.
    return_until = 0.0
    return_retries = 0
    return_after = None  # Wait until the ordinary climb has passed this failed step.
    return_quiet = 0.0   # Wait for steady contact, so a burst of gaps costs one retry.
    settled_check = 0.0  # When a settled search may next look for a better proven setting.
    park_check = initial_write_source == "verified_checkpoint"  # An update may have left a faster setting.
    power_boot = False

    def _ramp_supported():
        return bool(hypertune_mode == "active" and current_policy and optimizer.sustained_search
                    and active_commission_authorized and capability_control_authorized and not enforce_tiers
                    and supports_extended_limits(startup_system_info) and not optimizer.gamma602_search
                    and config.get("hypertune_recovery_resume_tuning", True))

    def _power_off_supported():
        f, v = recovery_tracker.effective_safe_point()
        return bool(_ramp_supported() and recovery_policy.enabled and normalized_mac
                    and 0 < f <= 525 and 0 < v <= 1150 and not tier_list
                    and recovery_tracker.runtime_max_frequency >= max_freq and not recovering
                    and not timing_margin.pending_rollback and not emergency.attempts
                    and not auto_recommission_pending and not load_guard.strikes
                    and startup_soak_complete and restart_started_at is None)

    def _ramp_bounds():
        safe_f, safe_v = recovery_tracker.effective_safe_point()
        return dict(safe=OperatingPoint(int(safe_f), int(safe_v)), boundary=min_freq, min_mv=min_volt,
                    coarse=min(config.get("hypertune_bridge_frequency_step_mhz", 5),
                               config.get("hypertune_coarse_frequency_step_mhz", 5)),
                    fine=optimizer.policy.min_frequency_step_mhz,
                    mv=min(config.get("voltage_step", 5), optimizer.policy.voltage_step_mv))

    if (initial_write_source in {"startup_recovery_profile", "resume_pending_rollback", "verified_checkpoint"}
            and startup_soak_required and startup_soak_seconds >= 120
            and not recent_recovery_state and not recovery_enforcement_required and _ramp_supported()):
        if initial_write_source == "startup_recovery_profile":
            rapid.arm(
                Path(history.path).with_suffix(".ramp.json"), now=time.time(), info=startup_system_info,
                profiles=hardened_registry.status, limits=limits,
                bounds=dict(_ramp_bounds(), safe=OperatingPoint(startup_hold_frequency, startup_hold_voltage)),
            )
        if not rapid.active:
            return_until = time.time() + 7200

    def _arm_return():
        """Plan once, after every hold from the interruption has cleared."""
        nonlocal rapid, return_until, return_after
        point = OperatingPoint(int(current_frequency), int(current_voltage))
        if now < return_quiet:
            return
        if return_after is not None and not (point.frequency_mhz > return_after.frequency_mhz
                                             or point.voltage_mv > return_after.voltage_mv):
            return
        bounds = _ramp_bounds()
        if (load_guard.reason or load_guard.strikes or timing_margin.pending_rollback or timing_margin.active_trial
                or timing_margin.derating or pending_setting_verification is not None or not can_optimize_now
                or cooling_monitor.warning
                or controller is not optimizer or optimizer.role != TrialRole.CHAMPION or optimizer.pending_candidate
                or not _setting_matches(info, current_frequency, current_voltage, measured=True)
                # A return would end at its first reading and count as a failed step.
                or not below_return_stops(output_current_amps(info, current_policy) or 0,
                                          power_consumption or 0, limits)):
            return
        deadline, return_until, return_after = return_until, 0.0, None

        def allowed(start, end):
            # The first voltage moves sit below the search floor. They are
            # checked again, one by one, immediately before each write.
            return start.voltage_mv < bounds["min_mv"] or interval_allowed(
                start, end, timing_margin, recovery_tracker, None, now)

        attempt = RapidRamp(history, now)
        attempt.arm_proven(point, now=now, info=info, profiles=hardened_registry.status(),
                           bounds=bounds, limits=limits, allowed=allowed)
        repeated = attempt.reason == rapid.reason
        rapid = attempt
        rapid_samples.clear()
        if rapid.active:
            target = rapid.path[-1].point
            log_callback(f"{bitaxe_ip} -> Returning to proven {target.frequency_mhz}MHz/{target.voltage_mv}mV "
                         f"in {len(rapid.path) - 1} checked steps.", "info")
        else:
            if rapid.reason == NO_ROUTE:
                # One blocked step can hide the whole route. Plan again once the
                # ordinary climb has moved past this point.
                return_until, return_after = deadline, point
            if not repeated:
                log_callback(f"{bitaxe_ip} -> Ordinary climb after interruption ({rapid.reason}).", "info")

    def _limit_edit_denial(point):
        if (recovering or not can_optimize_now or not recovery_tracker.can_optimize(now)
                or load_guard.reason or load_guard.strikes or emergency.attempts or error_recovery_mode or undervolt_mode
                or restart_started_at is not None or recovery_tracker.runtime_max_frequency < max_freq
                or hardened_registry.verification_active(point)):
            return "Wait until startup, load recovery and verification are complete."
        if (controller is not optimizer or optimizer.role != TrialRole.CHAMPION
                or optimizer.pending_candidate or optimizer.voltage_bridge_origin
                or timing_margin.active_trial or timing_margin.derating or timing_margin.pending_rollback
                or not timing_margin.resume_allowed(point, now)):
            return "Wait for the current trial or timing recovery to finish."
        if (not _setting_matches(info, current_frequency, current_voltage, measured=True)
                or not isinstance(domains, list) or len(domains) != 4
                or any((_coerce_float(value) or 0) <= 0 for value in domains)
                or error_pct is None or not 0 <= error_pct <= configured_max_error_pct):
            return "The tuner needs a healthy reading with four working domains and verified settings."
        return _upward_write_denial(
            info, current_voltage, current_frequency, current_policy,
            {"max_temp": max_temp, "max_vr_temp": max_vr_temp,
             "hard_max_watts": max_watts, "min_input_voltage_mv": limits["input_mv"]},
            verify_load=True,
        )

    def _window_sample():
        return {
            "ts": now,
            "temp": float(temp),
            "vr_temp": float(vr_temp),
            "asic_temp": float(temp),
            "board_temp": float(temp2) if temp2 is not None else None,
            "hash_rate": float(hash_rate),
            "power": float(power_consumption),
            "output_current_a": output_current_amps(info, current_policy),
            "fan_speed": float(fan_speed) if fan_speed is not None else None,
            "fan_rpm": float(fan_rpm_read) if fan_rpm_read is not None else None,
            "fan_auto": fan_auto_read,
            "domains": domains if isinstance(domains, list) else None,
            "shares_accepted": shares_accepted,
            "shares_rejected": shares_rejected,
            "share_counts": _share_counters(info),
            "hw_errors": hw_errors,
            "error_rate_instant": error_rate_instant,
            "frequency": float(freq_read) if freq_read is not None else None,
            "core_voltage": float(core_volt_read) if core_volt_read is not None else None,
            "error_pct": float(error_pct) if error_pct is not None else None,
            "expected_hashrate": _coerce_float(info.get("expectedHashrate")),
            "input_voltage_mv": input_voltage_read,
            "weather_valid": bool(current_environment.get("valid")),
            "outdoor_temperature_c": (
                current_environment.get("temperature_c")
                if current_environment.get("valid")
                else None
            ),
            "outdoor_humidity_pct": (
                current_environment.get("relative_humidity_pct")
                if current_environment.get("valid")
                else None
            ),
            "outdoor_dew_point_c": (
                current_environment.get("dew_point_c")
                if current_environment.get("valid")
                else None
            ),
            "outdoor_apparent_temperature_c": (
                current_environment.get("apparent_temperature_c")
                if current_environment.get("valid")
                else None
            ),
            "cloud_cover_pct": (
                current_environment.get("cloud_cover_pct")
                if current_environment.get("valid")
                else None
            ),
            "shortwave_radiation_w_m2": (
                current_environment.get("shortwave_radiation_w_m2")
                if current_environment.get("valid")
                else None
            ),
            "wind_speed_kmh": (
                current_environment.get("wind_speed_kmh")
                if current_environment.get("valid")
                else None
            ),
        }

    def _reset_observation():
        nonlocal observation_window_seconds, observation_window_kind
        if observation_samples and len(observation_samples) < required_samples:
            history.note(now, "interrupted_window", samples=len(observation_samples),
                         stage=controller.phase.value, window=observation_window_kind,
                         seconds=round(max(0, now - observation_samples[0]["ts"]), 3))
        observation_samples.clear()
        observation_window_seconds = None
        observation_window_kind = "qualification"

    def _rapid_poll():
        """The active worker remains the sole writer. Normal safety processing runs first."""
        nonlocal current_frequency, current_voltage, last_setting_change_time, last_adjustment
        nonlocal window_peak_a, window_slope_a, window_peak_w, window_slope_w
        point = OperatingPoint(int(current_frequency), int(current_voltage))
        _reset_observation()
        window_hashrate_history.clear()
        if (optimizer.maintenance or optimizer.handoff.requested
                or live_limits and live_limits.status()["pending"]):
            rapid.stop("Operator control took priority", failed=False)
        elif (not can_optimize_now or recovering or not recovery_tracker.can_optimize(now)
                or not active_commission_authorized or not capability_control_authorized
                or recovery_tracker.runtime_max_frequency < max_freq or recovery_tracker.hold
                or auto_recommission_pending or restart_started_at is not None or undervolt_mode
                or error_recovery_mode or emergency.attempts or load_guard.strikes or load_guard.reason
                or controller is not optimizer or not optimizer.sustained_search
                or optimizer.role != TrialRole.CHAMPION or optimizer.pending_candidate
                or optimizer.voltage_bridge_origin or routes.request_id or clean_climb.test_id
                or timing_margin.pending_rollback or timing_margin.active_trial or timing_margin.derating
                or cooling_monitor.warning or hardened_registry.last_error
                or hardened_registry.verification_active(point)
                or (hardened_registry.restore_request() or {}).get("status") not in (None, "completed", "cancelled")
                or not _setting_matches(info, current_frequency, current_voltage, measured=True)
                or not evaluate_recovery_health(info, expected_ghs_per_mhz * current_frequency,
                    current_frequency, current_voltage, recovery_tracker.policy, current_policy)[0]
                or _upward_write_denial(info, current_voltage, current_frequency, current_policy, {
                    "max_temp": max_temp, "max_vr_temp": max_vr_temp, "hard_max_watts": max_watts,
                    "min_input_voltage_mv": limits["input_mv"]}, verify_load=True)):
            rapid.stop("Active status, protective checks or measured health changed")
        if not rapid.active:
            _publish_controller_state()
            return False
        sample = Reading.capture(now, info, point)
        target = rapid.observe(sample, nominal=current_frequency * expected_ghs_per_mhz,
                               limits=limits, min_mv=min_volt)
        if not rapid.active:
            rapid_samples.clear()
            _publish_controller_state()
            return False
        rapid_samples.append(_window_sample())
        if target is None:
            _publish_controller_state()
            return True
        stats = _summarize_observation(rapid_samples)
        stats.update(window_kind="rapid_ramp", window_duration_seconds=now - rapid_samples[0]["ts"],
                     thermal_horizon_seconds=settle_time + max(refresh_interval, 180))
        observation = _build_tuning_observation(stats, current_frequency, current_voltage)
        denial = step_denial(observation, target, now=now, tracker=recovery_tracker, timing=timing_margin,
                             optimizer=optimizer, limits=limits, bounds=rapid.bounds)
        if denial or hardened_registry.verification_active(target):
            rapid.stop(denial or "Profile verification pending")
            _publish_controller_state()
            return False
        window_peak_a = observation.output_current_max_a
        window_slope_a = observation.output_current_slope_a_per_min
        window_peak_w = observation.peak_power_w
        window_slope_w = observation.power_slope_w_per_min
        rapid_samples.clear()
        applied, detail = _apply_settings_logged(target.voltage_mv, target.frequency_mhz,
                                                  "rapid_ramp", "Returning to a measured active baseline")
        if applied:
            last_setting_change_time = time.time()
            current_frequency, current_voltage = target.frequency_mhz, target.voltage_mv
            if rapid.active:
                rapid.sent(target, last_setting_change_time)
            last_adjustment = "Measured startup ramp"
            optimizer.reset(target, last_adjustment)
            timing_margin.note_external_action(target, last_adjustment)
            hardened_registry.note_interruption(point, last_adjustment, fail_pending_tests=True, now=now)
        else:
            rapid.stop("Ramp setting request denied")
            log_callback(detail, "warning")
        _publish_controller_state()
        return True

    def _prepare_power_off(plan):
        """Return True while parked. Ordinary comparisons must first return to baseline."""
        nonlocal current_frequency, current_voltage, last_setting_change_time, return_until
        point = OperatingPoint(int(current_frequency), int(current_voltage))
        target = OperatingPoint(*recovery_tracker.effective_safe_point())
        if plan.blocked:
            return plan.parked == point
        if (not _power_off_supported() or not optimizer.maintenance or cooling_monitor.warning
                or clean_climb.test_id or hardened_registry.last_error or not can_optimize_now
                or live_limits and live_limits.status()["pending"]):
            plan.invalidate("Worker conditions changed. Resume comparisons and check recovery.")
            return False
        if plan.parked is None:
            denied = _limit_edit_denial(point)
            if denied or point != optimizer.champion or now < settle_until:
                plan.clear(denied or "Waiting for a settled baseline")
                return False
            if target.frequency_mhz > point.frequency_mhz or target.voltage_mv > point.voltage_mv:
                plan.invalidate("The recovery setting would raise the clock or voltage")
                return False
            rapid.stop("Power-off preparation", failed=False)
            return_until = 0
            if point != target:
                reason = "Reducing to the recovery setting for physical maintenance"
                ok, detail = _apply_settings_logged(target.voltage_mv, target.frequency_mhz, "power_off", reason)
                if not ok:
                    plan.invalidate("Unable to confirm a reduction to the recovery setting")
                    log_callback(detail, "warning")
                    return False
                last_setting_change_time = time.time()
                current_frequency, current_voltage = target.frequency_mhz, target.voltage_mv
                optimizer.reset(target, reason)
                timing_margin.note_external_action(target, reason)
                hardened_registry.note_interruption(point, reason, fail_pending_tests=True, now=now)
                history.invalidate()
                _publish_controller_state()
            plan.parked = target
            plan.clear("Waiting for measured recovery settings to settle")
            return True
        if point != target or point != plan.parked:
            plan.invalidate("The recovery setting changed")
            return False
        healthy, _ = evaluate_recovery_health(info, current_frequency * expected_ghs_per_mhz,
                                              current_frequency, current_voltage, recovery_policy, current_policy)
        if (not healthy or now < settle_until or poll_seconds >= SAMPLE_INTERVAL
                or _limit_edit_denial(point) or not 0 < power_consumption < max_watts):
            plan.clear("Waiting for verified healthy mining at the recovery setting")
            return True
        plan.verify(Reading.capture(now, info, point))
        return True

    def _check_update_handoff():
        handoff = optimizer.handoff
        if not handoff.requested:
            return
        point = OperatingPoint(int(current_frequency), int(current_voltage))
        denied = _limit_edit_denial(point)
        if (denied or not optimizer.maintenance or not current_policy or not recovery_policy.enabled
                or not active_commission_authorized or not startup_soak_complete or auto_recommission_pending
                or pending_setting_verification or now < settle_until or optimizer.champion != point
                or clean_climb.test_id or cooling_monitor.warning or hardened_registry.last_error
                or _normalize_mac(info.get("macAddr") or info.get("mac")) != normalized_mac
                or capability_context(info)["fingerprint"] != capability_assessment.context["fingerprint"]):
            handoff.block(denied or "Worker or device is not ready to reconnect")
            return
        handoff.check(point, history.saved_checkpoint(), now, _coerce_float(info.get("uptimeSeconds")),
            lambda proof: _validated_checkpoint(
                proof, info, now=now, tracker=recovery_tracker, timing=timing_margin,
                bounds=configured_bounds, limits=limits, policy=current_policy, weather=current_environment))

    def _restart_limit_measurements(point):
        """Start a new window using the effective per-miner policy."""
        nonlocal metrics_context, window_peak_a, window_slope_a, window_peak_w, window_slope_w, window_status
        bind_history_settings()
        metrics_context = _metrics_context(normalized_mac, capability_assessment.context, config, current_policy)
        history.rebind_limits(history_context)
        history.event(now, "limits_updated", point)
        _reset_observation()
        window_hashrate_history.clear()
        window_peak_a = window_slope_a = window_peak_w = window_slope_w = None
        window_status = {}
        _publish_controller_state()

    def _queue_search_return(reason):
        """Use the existing verified, reduction-only path to undo a trial."""
        nonlocal rollback_retry
        anchor = optimizer.champion
        if (hypertune_mode != "active" or controller is not optimizer
                or timing_margin.active_trial or timing_margin.derating or timing_margin.pending_rollback
                or anchor.frequency_mhz > current_frequency or anchor.voltage_mv > current_voltage
                or anchor == OperatingPoint(current_frequency, current_voltage)):
            return
        timing_margin.require_reduction(anchor, reference=last_setting_info)
        rollback_retry = RollbackRetry()
        history.event(now, "rollback_pending", anchor)
        log_callback(f"{bitaxe_ip} -> {reason}. Verifying return to "
                     f"{anchor.frequency_mhz}MHz/{anchor.voltage_mv}mV.", "warning")

    def _comparison_open():
        return (hypertune_mode == "active" and controller is optimizer and optimizer.staged_search
                and bool(optimizer.role != TrialRole.CHAMPION or optimizer.pending_candidate
                         or optimizer.voltage_bridge_origin))

    def _interrupt_comparison(reason, *, failed_command=False):
        """Break the whole comparison, including earlier wins, across a gap."""
        if controller is optimizer and optimizer.staged_search:
            optimizer.interrupt_hold_wait()
        if not _comparison_open() and not (failed_command and hypertune_mode == "active"
                                           and controller is optimizer and optimizer.staged_search):
            return False
        optimizer.interrupt_search(reason, queue_retest=(
            not failed_command and reason in {"API unavailable during comparison",
                                               "Pool disconnected during comparison",
                                             "Polling gap during comparison",
                                               "Incomplete trial telemetry"}))
        _queue_search_return(reason)
        _publish_controller_state()
        return True

    def _record_search_events(when):
        while optimizer.audit:
            kind, point, data = optimizer.audit.popleft()
            history.note(when, kind, point, **data)

    def _rest():
        """Wait for the next reading. Time lost to a held-up step counts toward the wait.

        A busy disk pool can hold every write for 8 to 15 seconds. The full wait on top of
        that used to turn such a pause into a polling gap. The reading itself is not counted,
        so an unreachable miner is still asked at the usual pace.
        """
        spent = time.monotonic() - rest_from
        stop_event.wait(max(0.0, SAMPLE_INTERVAL - spent) if spent > 1 else SAMPLE_INTERVAL)

    last_monitor_poll = None
    previous_poll_end = None
    last_reading = None
    window_restarted = False
    while not stop_event.is_set():
        try:
            now = time.time()
            loop_started = rest_from = time.monotonic()
            stalled = None
            _record_search_events(now)
            optimizer.handoff.begin_poll()
            power_plan = optimizer.power_off
            if power_plan:
                power_plan.begin_poll(now)
            if last_monitor_poll is not None and not 0 < now - last_monitor_poll <= MAX_POLL_GAP:
                rapid.stop("Polling gap")
                clean_climb.cancel("Polling gap")
                # A busy disk can stall this loop while the miner works on. Ask the
                # miner before giving up the comparison. Allow one stall per window.
                if (last_reading and last_reading[0] == last_monitor_poll and _comparison_open()
                        and 0 < now - last_monitor_poll <= MAX_STALL_GAP
                        and pending_setting_verification is None and not window_restarted):
                    stalled = last_reading
                else:
                    _interrupt_comparison("Polling gap during comparison")
                _reset_observation()
            last_monitor_poll = now

            # Periodically reload config so UI changes take effect without restart
            if now - last_config_refresh > 5:
                global_config = load_config()
                refreshed_miner = next(
                    (
                        item
                        for item in global_config.get("miners", [])
                        if canonical_device_id(item.get("mac")) == device_id
                    ),
                    configured_miner,
                )
                config = effective_config_for_miner(
                    global_config,
                    refreshed_miner,
                )
                configured_miner = refreshed_miner
                power_changed = (power_fractions(config) !=
                                 history_context.get("power_fractions", power_fractions({})))
                supply_changed = (config.get("hypertune_supply_revision", 1)
                                  != history_context.get("supply_revision", 1))
                if live_limits:
                    live_limits.refresh_saved(configured_miner, config, global_config)
                # Do not switch comparison methods or step sizes midway through a
                # trial. Continue enforcing safety while waiting for a new session.
                if any(config.get(k, v) != v for k, v in search_policy.items()):
                    if not search_change_logged:
                        log_callback(f"{bitaxe_ip} -> Search mode or step size change pending a tuner restart.", "warning")
                        search_change_logged = True
                    config.update(search_policy)
                if (
                    resolve_output_current_policy(startup_system_info, config) != current_policy
                    or config.get("hypertune_cooling_profile", "default") != binding_cooling_profile
                ):
                    timing_margin.note_external_action(
                        OperatingPoint(int(current_frequency), int(current_voltage)),
                        "current limits or cooling context changed; restart to requalify",
                    )
                    log_callback(f"{bitaxe_ip} -> Current limits/cooling context changed; stopping for requalification.", "warning")
                    break
                refreshed_host = normalize_miner_host(
                    configured_miner.get("ip") or bitaxe_ip
                )
                if refreshed_host != bitaxe_ip:
                    _event(
                        "device_host_change_requires_restart",
                        {
                            "old_host": bitaxe_ip,
                            "new_host": refreshed_host,
                            "device_id": device_id,
                        },
                    )
                    log_callback(
                        f"{bitaxe_ip} -> Configured host for {device_id} changed "
                        f"to {refreshed_host}; stopping this worker so a new "
                        "session can verify the MAC at the new address.",
                        "warning",
                    )
                    break
                last_config_refresh = now
                recovery_tracker.update_policy(RecoveryPolicy.from_config(config))
                optimizer.update_policy(OptimizerPolicy.from_config(config))
                timing_margin.update_policy(TimingMarginPolicy.from_config(config))
                hardened_registry.update_policy(HardeningPolicy.from_config(config))
                if power_changed or supply_changed:
                    # Refresh after applying the session's pinned search mode.
                    # update_policy has already invalidated cross-limit wins.
                    point = OperatingPoint(int(current_frequency), int(current_voltage))
                    reason = "Power supply revision changed" if supply_changed else "Inherited trial power limits changed"
                    if supply_changed:
                        routes.finish(now, False, reason)
                        optimizer.interrupt_search(reason)
                        hardened_registry.rebind_supply(config.get("hypertune_supply_revision", 1))
                    clean_climb.cancel(reason)
                    if hypertune_mode == "active" and timing_margin.active_trial:
                        timing_margin.interrupt_trial(reason, point, now=now, reference=last_setting_info)
                        rollback_retry = RollbackRetry()
                    else:
                        _queue_search_return(reason)
                    hardened_registry.note_interruption(point, reason, now=now)
                    _restart_limit_measurements(point)
                    _event("supply_revision_updated" if supply_changed else "inherited_power_limits_updated",
                           {"limits": power_fractions(config),
                                                               "point": point.as_dict()})
                configure_weather(global_config)
                with _active_hypertune_lock:
                    metadata = _active_device_metadata.get(device_id)
                    if metadata is not None:
                        metadata["policy_overrides"] = dict(
                            config.get("device_policy_overrides") or {}
                        )
                requested_mode = str(
                    config.get("hypertune_mode", hypertune_mode) or hypertune_mode
                ).strip().lower()
                if requested_mode != hypertune_mode and requested_mode != last_deferred_mode:
                    _event(
                        "mode_change_deferred",
                        {
                            "running_mode": hypertune_mode,
                            "requested_mode": requested_mode,
                            "reason": "controller mode changes require a tuner restart",
                        },
                    )
                    log_callback(
                        f"{bitaxe_ip} -> Hypertune mode changed to {requested_mode}; "
                        "restart this tuner session to apply it.",
                        "warning",
                    )
                    last_deferred_mode = requested_mode
                elif requested_mode == hypertune_mode:
                    last_deferred_mode = None
            recovery_tracker.refresh(now)
            _drain_recovery_constraint_events()
            current_environment = get_weather_snapshot(now)
            can_optimize_now = (
                recovery_tracker.can_optimize(now)
                and startup_soak_complete
                and active_commission_authorized
            )

            effective_max_frequency = min(
                max_freq,
                recovery_tracker.runtime_max_frequency,
            )
            # A crash cap may deliberately be below the ordinary tuning floor.
            # Keep progress math well-defined while the safe profile/cooldown is
            # active; normal optimization cannot resume until the cap permits it.
            frequency_range = max(0, effective_max_frequency - min_freq)

            voltage_step = max(1, _coerce_int(config.get("voltage_step")) or 10)
            frequency_step = max(1, _coerce_int(config.get("frequency_step")) or 5)
            temp_tolerance = _coerce_float(config.get("temp_tolerance"))
            if temp_tolerance is None or temp_tolerance < 0:
                temp_tolerance = 2.0

            # Observation window length (seconds) - "Auto Update Interval"
            refresh_interval = config.get("refresh_interval", 60)
            try:
                refresh_interval = float(refresh_interval)
            except (TypeError, ValueError):
                refresh_interval = 60.0
            refresh_interval = max(5.0, refresh_interval)
            # A single poll cannot establish a temperature trend. Keep the
            # safety poll cadence unchanged even for the shortest windows.
            if hypertune_mode in {"active", "commission"}:
                refresh_interval = max(refresh_interval, 2 * SAMPLE_INTERVAL)
            if observation_window_seconds is None:
                observation_window_seconds = (
                    timing_margin.requested_window_seconds(refresh_interval)
                    if hypertune_mode == "active" and timing_margin.policy.enabled
                    else refresh_interval
                )
                observation_window_kind = (
                    timing_margin.requested_window_kind(refresh_interval)
                    if hypertune_mode == "active" and timing_margin.policy.enabled
                    else "qualification"
                )
            if not can_optimize_now or observation_window_kind != "qualification":
                _interrupt_comparison("Optimization interrupted by recovery or diagnostics")
            refresh_interval = observation_window_seconds

            # Settle time after applying changes
            settle_time = config.get("autotune_settle_time", 30)
            try:
                settle_time = float(settle_time)
            except (TypeError, ValueError):
                settle_time = 0.0
            settle_time = max(0.0, settle_time)

            settle_until = last_setting_change_time + settle_time

            # Required samples in one observation window
            required_samples = max(1, int(math.ceil(refresh_interval / SAMPLE_INTERVAL)))

            # Fetch system info
            poll_started = time.monotonic()
            if previous_poll_end is not None and poll_started - previous_poll_end > MAX_POLL_GAP:
                history.note(now, "delayed_poll", seconds=round(poll_started - previous_poll_end, 3),
                             stage=controller.phase.value, samples=len(observation_samples))
            info = get_system_info(bitaxe_ip)
            previous_poll_end = time.monotonic()
            poll_seconds = previous_poll_end - poll_started
            rest_from = loop_started + poll_seconds
            if poll_seconds >= SAMPLE_INTERVAL:
                history.note(now, "slow_poll", seconds=round(poll_seconds, 3),
                             stage=controller.phase.value, samples=len(observation_samples))
            if stop_event.is_set():
                break

            recovering = bool(load_guard.reason or timing_margin.pending_rollback or recovery_tracker.hold
                              or now < recovery_tracker.cooldown_until or auto_recommission_pending
                              or error_recovery_mode)
            if not isinstance(info, dict):
                if power_plan:
                    power_plan.lost_contact(now)
                boot_rollback.reset()
                history.record(now, None, None, recovery=recovering, restarting=restart_started_at is not None)
                routes.poll(now, None)
                rapid.stop("Connection lost")
                return_quiet = now + 180
                clean_climb.cancel("Connection lost")
                _interrupt_comparison("API unavailable during comparison")
                _reset_observation()
                cooling_monitor.reset()
                startup_healthy_since = None
                if not isinstance(info, str):
                    _event("invalid_telemetry_response", {"response_type": type(info).__name__})
                    info = f"{bitaxe_ip} -> Unexpected system info format ({type(info).__name__})"

            if isinstance(info, str):
                log_callback(info, "error")
                if run_logger is not None:
                    run_logger.record_sample(
                        {
                            "api_success": False,
                            "api_failure_count": recovery_tracker.api_failure_count + 1,
                            "requested_frequency_mhz": current_frequency,
                            "requested_voltage_mv": current_voltage,
                            "environment": current_environment,
                        },
                        pending_request_id=(pending_setting_verification or {}).get("request_id"),
                    )
                # A healthy soak must be continuous even when the outage is too
                # short to qualify as a crash-level API failure.
                startup_healthy_since = None
                if recovery_tracker.note_api_failure(now):
                    outage_reason = "API outage invalidated diagnostic evidence"
                    if hypertune_mode in {"active", "commission"} and timing_margin.active_trial:
                        rollback = timing_margin.interrupt_trial(
                            outage_reason, OperatingPoint(current_frequency, current_voltage),
                            now=now, reference=last_setting_info,
                        )
                        history.event(now, "rollback_pending", rollback)
                        load_guard.contain(now, outage_reason)
                        rollback_retry = RollbackRetry()
                    else:
                        timing_margin.abort_for_safety(outage_reason, now=now)
                    _reset_observation()
                    window_hashrate_history.clear()
                    peak_hash_rate = 0.0
                    undervolt_mode = False
                    undervolt_target_hash = None
                    error_recovery_mode = False
                    error_recovery_target = None
                    error_recovery_frequency_steps = 0
                    freq_increase_consecutive_sets = 0
                    if not timing_margin.pending_rollback:
                        optimizer.reset(
                            OperatingPoint(int(current_frequency), int(current_voltage)),
                            "API outage invalidated champion/challenger references",
                            keep_retest_target=True,
                        )
                    append_recovery_event(
                        recovery_tracker.event_path,
                        {
                            "event": "api_outage",
                            "consecutive_failures": recovery_tracker.api_failure_count,
                        },
                    )
                    _event(
                        "api_outage",
                        {
                            "consecutive_failures": recovery_tracker.api_failure_count,
                            "controller_state_invalidated": True,
                        },
                    )
                    if run_logger is not None:
                        run_logger.dump_incident(
                            "api_outage",
                            {"consecutive_failures": recovery_tracker.api_failure_count},
                        )
                    log_callback(
                        f"{bitaxe_ip} -> Crash recovery: API has failed "
                        f"{recovery_tracker.api_failure_count} consecutive polls. "
                        "Observation and optimization history were invalidated; "
                        "waiting for the miner to return.",
                        "error",
                    )
                    send_alert(
                        load_config(),
                        "miner_offline",
                        f"{bitaxe_ip}: API failed "
                        f"{recovery_tracker.api_failure_count} consecutive polls; "
                        "the miner appears offline.",
                        "error",
                        log_callback,
                    )
                _rest()
                continue

            observed_mac = _normalize_mac(
                info.get("macAddr") or info.get("mac") or ""
            )
            observed_context = capability_context(info)
            expected_fingerprint = capability_assessment.context.get("fingerprint")
            observed_fingerprint = observed_context.get("fingerprint")
            if (
                observed_mac != normalized_mac
                or observed_fingerprint != expected_fingerprint
            ):
                identity_reason = (
                    "live MAC changed or became unavailable"
                    if observed_mac != normalized_mac
                    else "firmware/capability context changed"
                )
                payload = {
                    "reason": identity_reason,
                    "device_id": device_id,
                    "configured_mac_verified": False,
                    "expected_capability_fingerprint": expected_fingerprint,
                    "observed_capability_fingerprint": observed_fingerprint,
                }
                _event("device_identity_lost", payload)
                history.invalidate()
                timing_margin.abort_for_safety(identity_reason, now=now)
                if run_logger is not None:
                    run_logger.dump_incident("device_identity_lost", payload)
                log_callback(
                    f"{bitaxe_ip} -> Stable device binding lost ({identity_reason}); "
                    "stopping this worker without another settings write. Restart "
                    "the session after verifying the configured device.",
                    "error",
                )
                break

            if stalled and _comparison_open():
                pause = now - stalled[0]
                if _ran_through_stall(stalled[1], info, pause):
                    window_restarted = True
                    history.note(now, "window_restarted", OperatingPoint(int(current_frequency), int(current_voltage)),
                                 seconds=round(pause, 3))
                    log_callback(f"{bitaxe_ip} -> Controller paused for {pause:.0f}s while the miner kept running. "
                                 "Restarting this measurement window, comparison kept.", "info")
                else:
                    _interrupt_comparison("Polling gap during comparison")
            last_reading = (now, info)

            if restart_started_at is not None and (
                    (now > restart_started_at and (_coerce_float(info.get("hashRate")) or 0) > 1
                     and (recovery_tracker.api_failure_count or now - restart_started_at >= 15))
                    or now - restart_started_at > 300):
                restart_started_at = None
            changing = pending_setting_verification is not None or now < settle_until
            confirmed_clock = None
            if (not changing and not recovering and startup_soak_complete
                    and hypertune_mode == "active" and controller is optimizer
                    and not timing_margin.active_trial):
                confirmed_clock = _confirmed_clock(optimizer, info)
            work_stage = ("startup_soak" if not startup_soak_complete else
                          "rapid_ramp" if rapid.active else
                          "error_recovery" if error_recovery_mode else
                          ramp_stage if current_frequency < min_freq else
                          "timing" if timing_margin.active_trial else
                          "comparison" if optimizer.role != TrialRole.CHAMPION else controller.phase.value)
            routes.poll(now, info)
            history.record(now, info, output_current_amps(info, current_policy),
                           recovery=recovering, restarting=restart_started_at is not None,
                           changing=changing, confirmed_clock=confirmed_clock, work_stage=work_stage)
            with _active_hypertune_lock:
                metadata = _active_device_metadata.get(device_id)
                if metadata is not None:
                    metadata["telemetry"] = {
                        "at": now, "asic_c": _coerce_float(info.get("temp")),
                        "vr_c": _coerce_float(info.get("vrTemp")), "watts": _coerce_float(info.get("power")),
                        "amps": output_current_amps(info, current_policy), "ghs": _coerce_float(info.get("hashRate")),
                        "actual_frequency_mhz": _coerce_float(info.get("actualFrequency")),
                        "actual_voltage_mv": _coerce_float(info.get("coreVoltageActual")),
                        "input_mv": input_voltage_mv(info),
                        "pool_disconnected": pool_disconnected(info), "recovery": recovering,
                        "startup_soak": not startup_soak_complete,
                        "checkpoint_supported": bool(current_policy),
                        "power_off_supported": _power_off_supported(),
                        "checkpoint_power_limit_w": (
                            _checkpoint_power_limit_w(info, limits, timing_margin.policy)
                            if current_policy else None),
                        "uptime_seconds": _coerce_float(info.get("uptimeSeconds")),
                        "startup_remaining_seconds": (0 if startup_soak_complete else max(
                            0, math.ceil(startup_soak_seconds - (now - (startup_healthy_since or now))))),
                        "error_recovery": error_recovery_mode,
                        "error_target_pct": error_recovery_target,
                        "readback_remaining_seconds": (max(0, math.ceil(setting_verify_timeout -
                            (time.monotonic() - pending_setting_verification["requested_monotonic"])))
                            if pending_setting_verification else None),
                        "samples": len(observation_samples), "required_samples": required_samples,
                        "window_kind": observation_window_kind,
                        "work_stage": work_stage,
                        "settling_seconds": max(0, math.ceil(settle_until - now)),
                    }
                    metadata["pending_readback"] = bool(pending_setting_verification)
            # Durable local evidence of block-level shares: the firmware keeps
            # no history, so the moment a session's best share reaches network
            # difficulty, log it, persist it, and alert — before any reboot or
            # pool response can erase the trail.
            best_session_diff = _coerce_float(info.get("bestSessionDiff"))
            network_difficulty = _coerce_float(info.get("networkDifficulty"))
            if best_session_diff is not None:
                if last_best_session_diff and best_session_diff < last_best_session_diff:
                    block_level_alerted = False  # session counters reset (reboot)
                last_best_session_diff = best_session_diff
                if (
                    not block_level_alerted
                    and network_difficulty
                    and best_session_diff >= network_difficulty
                ):
                    block_level_alerted = True
                    block_message = (
                        f"{bitaxe_ip} -> BLOCK-LEVEL SHARE: best session difficulty "
                        f"{best_session_diff:.0f} meets or exceeds network difficulty "
                        f"{network_difficulty:.0f}. If the pool accepted this share, "
                        "a block was found. Verify pool-side records immediately."
                    )
                    log_callback(block_message, "success")
                    block_payload = {
                        "best_session_diff": best_session_diff,
                        "network_difficulty": network_difficulty,
                        "best_diff_all_time": _coerce_float(info.get("bestDiff")),
                        "block_found_flag": info.get("blockFound"),
                        "stratum_host": info.get("stratumURL"),
                        "stratum_port": info.get("stratumPort"),
                        "telemetry": safe_telemetry_snapshot(info),
                    }
                    _event("block_level_share", block_payload)
                    append_recovery_event(
                        recovery_tracker.event_path,
                        {"event": "block_level_share", **block_payload},
                    )
                    if run_logger is not None:
                        run_logger.dump_incident("block_level_share", block_payload)
                    send_alert(
                        load_config(),
                        "block_found",
                        block_message,
                        "success",
                        log_callback,
                    )

            pre_reconnect_frequency = current_frequency
            pre_reconnect_voltage = current_voltage
            optimizer.update_context(
                firmware_version=info.get("version") or info.get("axeOSVersion"),
                board_version=info.get("boardVersion"),
                asic_model=info.get("ASICModel") or info.get("asicModel"),
            )
            _verify_pending_setting(info)
            if run_logger is not None:
                run_logger.record_sample(
                    {
                        **safe_telemetry_snapshot(info),
                        "output_current_a": output_current_amps(info, current_policy),
                        "api_success": True,
                        "requested_frequency_mhz": current_frequency,
                        "requested_voltage_mv": current_voltage,
                        "recovery_runtime_max_frequency_mhz": recovery_tracker.runtime_max_frequency,
                        "recovery_hold": recovery_tracker.hold,
                        "controller_phase": controller.status().get("phase"),
                        "controller_role": controller.status().get("role"),
                        "environment": current_environment,
                    },
                    pending_request_id=(pending_setting_verification or {}).get("request_id"),
                )
            reconnect_status = recovery_tracker.note_api_success(info, now)
            intent = _take_planned_restart(bitaxe_ip) if reconnect_status.rebooted else None
            if power_plan and (reconnect_status.had_outage or reconnect_status.rebooted):
                # Consume the intent even on a network-only gap. Identity and
                # firmware were checked above. A crash signal still takes
                # precedence below, including on a genuine power-on reset.
                safe = OperatingPoint(*recovery_tracker.effective_safe_point())
                boot_clock = _coerce_float(info.get("actualFrequency"))
                boot_core = _coerce_float(info.get("coreVoltageActual"))
                matches = (intent is None and reconnect_status.had_outage and reconnect_status.rebooted
                           and power_plan.matches_boot(now, _coerce_float(info.get("uptimeSeconds")),
                                                        info.get("resetReason"))
                           and power_plan.parked == safe == OperatingPoint(current_frequency, current_voltage)
                           and _setting_matches(info, safe.frequency_mhz, safe.voltage_mv)
                           and boot_clock is not None and 0 <= boot_clock <= safe.frequency_mhz + 5
                           and boot_core is not None and 0 <= boot_core <= safe.voltage_mv + 30
                           and _power_off_supported() and not pending_setting_verification
                           and not _hard_load_reason(info, current_policy, limits)
                           and not any(_active_telemetry_flag(info.get(k)) for k in (
                               "power_fault", "powerFault", "hardware_fault", "hardwareFault", "asicFault",
                               "overheat_mode", "miningPaused")))
                with _active_hypertune_lock:
                    if optimizer.power_off is power_plan:
                        if reconnect_status.rebooted:
                            optimizer.power_off = None
                            optimizer.maintenance = False
                            if matches:
                                intent = "power_off"
                        else:
                            power_plan.invalidate("Contact returned without a reboot. Resume before preparing again.")
            planned_reboot = intent is not None
            unexpected_reboot = reconnect_status.rebooted and not planned_reboot
            if reconnect_status.rebooted:
                power_boot = False
                boot_rollback.reset()
                clean_climb.cancel("A new miner boot replaced the previous recovery")
                rapid.stop("Miner rebooted")
                history.invalidate()
                if unexpected_reboot:
                    history.event(now, "unexpected_reboot", OperatingPoint(current_frequency, current_voltage))
            # A fast operator reboot can finish between two successful API polls.
            if reconnect_status.had_outage or intent == "operator":
                _reset_observation()
                window_hashrate_history.clear()
                peak_hash_rate = 0.0
                undervolt_mode = False
                undervolt_target_hash = None
                error_recovery_mode = False
                error_recovery_target = None
                error_recovery_frequency_steps = 0
                freq_increase_consecutive_sets = 0
                if not timing_margin.pending_rollback:
                    optimizer.reset(
                        OperatingPoint(int(current_frequency), int(current_voltage)),
                        "reconnect invalidated champion/challenger references",
                        keep_retest_target=not reconnect_status.rebooted and _setting_matches(
                            info, current_frequency, current_voltage, measured=True),
                    )
                last_setting_change_time = now

                reported_frequency = _coerce_int(info.get("frequency"))
                reported_voltage = _coerce_int(info.get("coreVoltage"))
                if reported_frequency and reported_voltage:
                    current_frequency = reported_frequency
                    current_voltage = reported_voltage
                    _publish_controller_state()
                if commissioner is not None:
                    commissioner.note_external_action(
                        "API reconnect invalidated commissioning; holding reconciled point",
                        OperatingPoint(int(current_frequency), int(current_voltage)),
                    )
                append_recovery_event(
                    recovery_tracker.event_path,
                    {
                        "event": "api_reconnected",
                        "outage_seconds": reconnect_status.outage_seconds,
                        "rebooted": reconnect_status.rebooted,
                        "telemetry": safe_telemetry_snapshot(info),
                    },
                )
                _event(
                    "api_reconnected",
                    {
                        "outage_seconds": reconnect_status.outage_seconds,
                        "rebooted": reconnect_status.rebooted,
                        "planned_reboot": planned_reboot,
                        "telemetry": safe_telemetry_snapshot(info),
                    },
                )
                log_callback(
                    f"{bitaxe_ip} -> API reconnected after approximately "
                    f"{reconnect_status.outage_seconds:.0f}s. "
                    f"State reconciled to {current_frequency}MHz/{current_voltage}mV; "
                    "starting a fresh settle/observation period.",
                    "warning",
                )
                if intent == "power_off":
                    # This is not a qualification restart. Require the safe
                    # boot soak and leave every prior constraint intact.
                    power_boot = True
                    boot_sample = None
                    startup_hold_frequency, startup_hold_voltage = current_frequency, current_voltage
                    startup_soak_complete = can_optimize_now = False
                    startup_healthy_since = None
                    startup_soak_seconds = max(120, startup_soak_seconds, recovery_policy.verify_seconds)
                    return_until, return_quiet = now + 7200, now + 600
                    return_after, return_retries = None, 0
                    history.event(now, "planned_restart", safe)
                    _event("planned_power_on", {"point": safe.as_dict()})
                    log_callback(f"{bitaxe_ip} -> Planned power-on at recovery settings. "
                                 "Checking healthy mining before the guarded climb.", "info")
                elif planned_reboot:
                    hardened_restart = hardened_registry.note_planned_reconnect(
                        OperatingPoint(
                            int(pre_reconnect_frequency),
                            int(pre_reconnect_voltage),
                        ),
                        OperatingPoint(
                            int(current_frequency), int(current_voltage)
                        ),
                        telemetry=safe_telemetry_snapshot(info),
                        environment=current_environment,
                        session_id=(
                            run_logger.session_id if run_logger is not None else ""
                        ),
                        now=now,
                    )
                    if intent == "operator" and hypertune_mode == "active" and controller is optimizer:
                        clean_climb.arm(hardened_restart, hardened_registry.context_id)
                    _event(
                        "hardened_profile_restart_reconnected",
                        {"profile": hardened_restart},
                    )
                    log_callback(
                        f"{bitaxe_ip} -> Planned restart detected; crash budget "
                        "and failed-profile quarantine were not changed. The "
                        "profile must now pass its configured post-restart soak "
                        "before the restart test is credited.",
                        "info",
                    )
                elif not reconnect_status.rebooted:
                    network_streak_preserved = (
                        hardened_registry.note_network_reconnect(
                            OperatingPoint(
                                int(pre_reconnect_frequency),
                                int(pre_reconnect_voltage),
                            ),
                            OperatingPoint(
                                int(current_frequency),
                                int(current_voltage),
                            ),
                            outage_seconds=reconnect_status.outage_seconds,
                            now=now,
                        )
                    )
                    _event(
                        "hardened_profile_network_gap_reconciled",
                        {
                            "outage_seconds": reconnect_status.outage_seconds,
                            "continuous_soak_preserved": (
                                network_streak_preserved
                            ),
                            "point": {
                                "frequency_mhz": int(current_frequency),
                                "voltage_mv": int(current_voltage),
                            },
                        },
                    )

            # Reconcile writes made by firmware or another operator/tool. This is
            # especially important in observe mode: evidence must describe the
            # live requested point, not the point seen only at initial attachment.
            reported_frequency = _coerce_int(info.get("frequency"))
            reported_voltage = _coerce_int(info.get("coreVoltage"))
            if (
                pending_setting_verification is None
                and not (hypertune_mode in {"active", "commission"} and timing_margin.pending_rollback)
                and reported_frequency
                and reported_voltage
                and (
                    reported_frequency != int(current_frequency)
                    or reported_voltage != int(current_voltage)
                )
            ):
                previous_point = OperatingPoint(
                    int(current_frequency), int(current_voltage)
                )
                current_frequency = reported_frequency
                current_voltage = reported_voltage
                reconciled_point = OperatingPoint(
                    int(current_frequency), int(current_voltage)
                )
                _event(
                    "external_setting_change_detected",
                    {
                        "previous_point": previous_point.as_dict(),
                        "reported_point": reconciled_point.as_dict(),
                    },
                )
                history.invalidate()
                clean_climb.cancel("External settings change")
                rapid.stop("External settings change")
                log_callback(
                    f"{bitaxe_ip} -> External settings change detected; reconciled "
                    f"monitoring to {current_frequency}MHz/{current_voltage}mV.",
                    "warning",
                )
                optimizer.reset(
                    reconciled_point,
                    "external settings change invalidated optimizer evidence",
                )
                timing_margin.note_external_action(
                    reconciled_point, "external settings change ended timing diagnosis"
                )
                hardened_registry.note_interruption(
                    previous_point,
                    "external settings change ended profile verification",
                    fail_pending_tests=True,
                    now=now,
                )
                if commissioner is not None:
                    commissioner.note_external_action(
                        "external settings change ended commissioning",
                        reconciled_point,
                    )
                _publish_controller_state()
                _reset_observation()
                window_hashrate_history.clear()
                last_setting_change_time = now
                settle_until = last_setting_change_time + settle_time
                if hypertune_mode != "observe":
                    log_callback(f"{bitaxe_ip} -> Operator/firmware settings changed; yielding control without another write.", "warning")
                    break

            # Target hashrate priority:
            #  1) miners[].target_hashrate in config.json (if set)
            #  2) CSV tier target (when enforce_safe_pairing is enabled)
            #  3) expected_hashrate fallback (best-effort; may be 0)
            expected_hashrate, expected_ghs_per_mhz = _hashrate_basis(info, current_frequency)

            # ---- Identify miner by MAC (preferred) ----
            runtime_mac = _normalize_mac(bitaxe_mac or info.get("macAddr") or info.get("mac") or "")
            if runtime_mac:
                bitaxe_mac = runtime_mac

            miner_cfg = None
            if runtime_mac:
                for m in config.get("miners", []):
                    if _normalize_mac(m.get("mac")) == runtime_mac:
                        miner_cfg = m
                        break
            if miner_cfg is None:
                # Legacy fallback: match by IP
                miner_cfg = next((m for m in config.get("miners", []) if m.get("ip") == bitaxe_ip), {})

            runtime_name = bitaxe_name or miner_cfg.get("nickname") or info.get("hostname") or f"Miner-{bitaxe_ip}"

            # If we discovered missing metadata, persist it so both GUI and Web UI stay in sync
            try:
                metadata_updates = {}
                metadata_id = (
                    _normalize_mac(miner_cfg.get("mac")) or miner_cfg.get("ip") or bitaxe_ip
                    if isinstance(miner_cfg, dict)
                    else bitaxe_ip
                )
                if isinstance(miner_cfg, dict) and miner_cfg is not None:
                    if runtime_mac and _normalize_mac(miner_cfg.get("mac")) != runtime_mac:
                        miner_cfg["mac"] = runtime_mac
                        metadata_updates["mac"] = runtime_mac
                    if miner_cfg.get("ip") != bitaxe_ip:
                        miner_cfg["ip"] = bitaxe_ip
                        metadata_updates["ip"] = bitaxe_ip
                    if str(miner_cfg.get("type", "Unknown")).strip().lower() == "unknown":
                        miner_cfg["type"] = _derive_type_from_info(info)
                        metadata_updates["type"] = miner_cfg["type"]
                    if not miner_cfg.get("nickname") and runtime_name:
                        miner_cfg["nickname"] = runtime_name
                        metadata_updates["nickname"] = runtime_name
                if metadata_updates:
                    update_miner(metadata_id, metadata_updates)
            except (OSError, TypeError, ValueError) as exc:
                log_callback(
                    f"{bitaxe_ip} -> Could not persist discovered miner metadata: {exc}",
                    "warning",
                )

            if live_limits:
                # A disk-only edit is not a worker-approved change.
                miner_cfg = {**miner_cfg, "target_hashrate": live_limits.active["target_hashrate"],
                             "max_error_pct": configured_max_error_pct}
            user_target = miner_cfg.get("target_hashrate", None)
            try:
                user_target = float(user_target) if user_target not in (None, "") else None
            except (TypeError, ValueError):
                user_target = None

            if user_target is not None and user_target > 0:
                target_hashrate = user_target
            else:
                target_hashrate = get_target_hashrate_for_freq(current_frequency, tier_list) if tier_list else None

            if target_hashrate is None or target_hashrate == 0:
                target_hashrate = expected_hashrate

            startup_expected_hashrate = max(1.0, startup_hold_frequency * expected_ghs_per_mhz)
            recovery_expected_hashrate = max(1.0, recovery_frequency * expected_ghs_per_mhz)

            if not startup_soak_complete:
                startup_healthy, startup_reasons = evaluate_recovery_health(
                    info,
                    expected_hashrate=startup_expected_hashrate,
                    recovery_frequency=startup_hold_frequency,
                    recovery_voltage=startup_hold_voltage,
                    policy=recovery_tracker.policy,
                    output_current_policy=current_policy,
                )
                if power_boot:
                    boot_point = OperatingPoint(startup_hold_frequency, startup_hold_voltage)
                    sample = Reading.capture(now, info, boot_point)
                    if (not startup_healthy or not sample or not sample.accepted
                            or sample.error > configured_max_error_pct or sample.watts >= max_watts
                            or not _setting_matches(info, startup_hold_frequency, startup_hold_voltage, measured=True)
                            or poll_seconds >= SAMPLE_INTERVAL or pending_setting_verification
                            or boot_sample and not sample.follows(boot_sample)):
                        startup_healthy = False
                        startup_reasons.append("awaiting measured low settings and continuous accepted work")
                    if startup_healthy:
                        if startup_healthy_since is None:
                            boot_accepted = sample.accepted
                        elif (now - startup_healthy_since >= startup_soak_seconds
                              and sample.accepted <= boot_accepted):
                            startup_healthy = False
                            startup_reasons.append("no new accepted shares during startup")
                    boot_sample = sample if startup_healthy else None
                if startup_healthy:
                    if startup_healthy_since is None:
                        startup_healthy_since = now
                    healthy_elapsed = now - startup_healthy_since
                    if healthy_elapsed >= startup_soak_seconds:
                        startup_soak_complete = True
                        power_boot = False
                        log_callback(
                            f"{bitaxe_ip} -> Safe startup health soak verified; "
                            "guarded ramp-up is now allowed.",
                            "info",
                        )
                else:
                    startup_healthy_since = None
                    if now - last_startup_health_log_time >= 60.0:
                        log_callback(
                            f"{bitaxe_ip} -> Safe startup is not yet healthy; "
                            f"holding {startup_hold_frequency}MHz/"
                            f"{startup_hold_voltage}mV ({'; '.join(startup_reasons)}).",
                            "warning",
                        )
                        last_startup_health_log_time = now
                can_optimize_now = (
                    recovery_tracker.can_optimize(now)
                    and startup_soak_complete
                    and active_commission_authorized
                )

            pool_offline = pool_disconnected(info)
            live_core = _coerce_float(info.get("coreVoltageActual"))
            if pool_offline and live_core is not None and 0 <= live_core < 100:
                # Firmware cuts VCORE while no pools are available. The
                # subsequent cold start is not heating at a settled load.
                last_setting_change_time = now
                rapid.stop("Pool lost")
                if _ramp_supported():
                    return_until, return_retries, return_after = now + 7200, 0, None
                cooling_monitor.reset()
            detection_grace_until = last_setting_change_time + max(settle_time, 60.0)
            crash_signal = recovery_tracker.inspect(
                info,
                expected_hashrate=expected_hashrate,
                configured_voltage=current_voltage,
                detection_allowed=now >= detection_grace_until and not pool_offline,
                now=now,
            )
            if (hypertune_mode in {"active", "commission"} and capability_control_authorized
                    and current_policy and verified_mining_pause(info)):
                hard_reason = _hard_load_reason(info, current_policy, limits)
                actual_core = _coerce_float(info.get("coreVoltageActual"))
                raw_current = _coerce_float(info.get("current"))
                powered_down = bool(info["miningPaused"] and actual_core is not None and 0 <= actual_core < 100
                                    and raw_current is not None and 0 <= raw_current < 1000)
                if emergency.attempts and powered_down and not emergency.confirmed:
                    emergency.confirmed = True
                    history.event(now, "pause_verified")
                    log_callback(f"{bitaxe_ip} -> Emergency pause verified by VCORE and regulator current. "
                                 "Inspect cooling and power before manually resuming.", "warning")
                    _publish_controller_state()
                if emergency.confirmed and not powered_down:
                    emergency.confirmed = False
                    _publish_controller_state()
                exhausted = bool(load_guard.reason and reported_frequency and reported_voltage
                                 and reported_frequency <= recovery_frequency and reported_voltage <= recovery_voltage
                                 and _setting_matches(info, reported_frequency, reported_voltage, measured=True))
                if emergency.due(time.monotonic(), "" if powered_down else hard_reason,
                                 recovery_exhausted=exhausted):
                    # A second breach, or a breach after a verified retreat
                    # to recovery load, calls for power-down, never a reboot.
                    detail = _request_emergency_pause(
                        bitaxe_ip, normalized_mac, capability_assessment.context["fingerprint"],
                        current_policy, limits,
                    )
                    message = f"Emergency mining pause: {hard_reason}. Check power and cooling before resuming."
                    if emergency.attempts == 1:
                        recovery_tracker.mark_manual_hold(message, info, now=now)
                        history.event(now, "emergency_pause", OperatingPoint(current_frequency, current_voltage))
                        history.invalidate()
                        timing_margin.abort_for_safety(message, now=now)
                        send_alert(config, "emergency_pause", f"{bitaxe_ip} -> {message} {detail}", "error", log_callback)
                    log_callback(f"{bitaxe_ip} -> {message} {detail}", "error")
                    _event("emergency_mining_pause", {"reason": hard_reason, "detail": detail,
                                                      "attempt": emergency.attempts})
                    _publish_controller_state()
                    _reset_observation()
                    _rest()
                    continue
                if emergency.attempts or (recovery_tracker.hold_reason or "").startswith("Emergency mining pause"):
                    if info["miningPaused"]:
                        _reset_observation()
                        _rest()
                        continue
                    if recovery_tracker.hold:
                        # Do not reboot or count repeated samples as new
                        # crashes when a pause request was ignored or lost.
                        # Continue through the immediate derate/retry path.
                        crash_signal = None
            for transition in recovery_tracker.consume_zero_hash_transitions():
                transition_name = transition.get("transition")
                if transition_name == "started":
                    starts_last_hour = int(transition.get("starts_last_hour") or 1)
                    _event("transient_zero_hash_started", transition)
                    repeat_text = (
                        f" This is occurrence {starts_last_hour} in the last hour."
                        if starts_last_hour > 1
                        else ""
                    )
                    log_callback(
                        f"{bitaxe_ip} -> Instantaneous hashrate reported zero; "
                        "tuning evidence is paused while mining liveness is "
                        f"corroborated for up to "
                        f"{recovery_tracker.policy.zero_hash_seconds}s. The miner "
                        f"is not classified as crashed.{repeat_text}",
                        "warning" if starts_last_hour >= 3 else "info",
                    )
                    last_zero_hash_log_time = now
                elif transition_name == "cleared":
                    _event("transient_zero_hash_cleared", transition)
                    reason = str(transition.get("reason") or "telemetry recovered")
                    duration = float(transition.get("duration_seconds") or 0.0)
                    accepted_delta = transition.get("accepted_share_delta")
                    liveness_text = (
                        f"; accepted shares advanced by {accepted_delta:g}"
                        if isinstance(accepted_delta, (int, float))
                        and accepted_delta > 0
                        else ""
                    )
                    log_callback(
                        f"{bitaxe_ip} -> Transient zero-hash reading cleared after "
                        f"{duration:.1f}s ({reason.replace('_', ' ')}"
                        f"{liveness_text}); no crash recovery or settings change "
                        "was performed.",
                        "info",
                    )
                    last_zero_hash_log_time = 0.0

            if crash_signal is not None and crash_signal.reason == "share_stall":
                # The miner is hashing but the pool has stopped crediting its
                # shares (stratum desync / dead session).  The operating point
                # is not at fault, so bypass crash recovery entirely: restart
                # the miner at its current settings to re-establish the
                # connection, paced by the shared restart budget.
                _event(
                    "pool_share_stall_detected",
                    {"message": crash_signal.message, **crash_signal.details},
                )
                append_recovery_event(
                    recovery_tracker.event_path,
                    {"event": "pool_share_stall", **crash_signal.details},
                )
                if run_logger is not None:
                    run_logger.dump_incident(
                        "pool_share_stall",
                        {"message": crash_signal.message, **crash_signal.details},
                    )
                stall_config = load_config()
                consecutive_stalls = int(
                    crash_signal.details.get("consecutive_stalls") or 1
                )
                send_alert(
                    stall_config,
                    "share_stall",
                    f"{bitaxe_ip}: {crash_signal.message} "
                    f"(occurrence {consecutive_stalls})",
                    "error",
                    log_callback,
                )
                failover_done = False
                failover_enabled = bool(
                    stall_config.get("recovery_share_stall_failover_enabled", True)
                )
                failover_after = max(
                    1,
                    int(stall_config.get("recovery_share_stall_failover_after", 2) or 2),
                )
                if failover_enabled and consecutive_stalls >= failover_after:
                    # Rebooting has not restored share flow; the pool itself is
                    # at fault.  Switch to the best healthy pool group for the
                    # miner's current coin instead of rebooting into the same
                    # broken pool again.
                    current_host = str(info.get("stratumURL") or "").strip().lower()
                    current_port = _coerce_int(info.get("stratumPort"))
                    current_group = next(
                        (
                            g for g in stall_config.get("pool_groups", [])
                            if isinstance(g, dict)
                            and str(g.get("stratumURL", "")).lower() == current_host
                            and _coerce_int(g.get("stratumPort")) == current_port
                        ),
                        None,
                    )
                    stall_coin = str((current_group or {}).get("coin") or "").strip()
                    if current_group is None or not stall_coin:
                        log_callback(
                            f"{bitaxe_ip} -> Share stall persists, but the current "
                            f"pool ({info.get('stratumURL')}:{info.get('stratumPort')}) "
                            "does not match a coin-linked pool group; falling back "
                            "to a plain restart.",
                            "warning",
                        )
                    else:
                        log_callback(
                            f"{bitaxe_ip} -> POOL FAILOVER: {consecutive_stalls} "
                            f"consecutive share stalls on "
                            f"'{current_group.get('name')}'; live-testing the other "
                            f"{stall_coin} pool groups (lowest fee first, latency "
                            "tiebreak).",
                            "error",
                        )
                        failover_ok, applied_group, failover_msg, skipped = (
                            select_and_apply_pool_for_coin(
                                bitaxe_ip,
                                stall_coin,
                                stall_config,
                                exclude_names=[current_group.get("name")],
                                log_callback=log_callback,
                            )
                        )
                        failover_payload = {
                            "success": failover_ok,
                            "applied_group": applied_group,
                            "from_group": current_group.get("name"),
                            "coin": stall_coin,
                            "message": failover_msg,
                            "skipped": skipped,
                            "consecutive_stalls": consecutive_stalls,
                        }
                        _event("pool_share_stall_failover", failover_payload)
                        append_recovery_event(
                            recovery_tracker.event_path,
                            {"event": "pool_failover", **failover_payload},
                        )
                        log_callback(
                            failover_msg, "warning" if failover_ok else "error"
                        )
                        send_alert(
                            stall_config,
                            "pool_failover",
                            f"{bitaxe_ip}: {failover_msg}",
                            "success" if failover_ok else "error",
                            log_callback,
                        )
                        if failover_ok:
                            history.invalidate()
                            history.event(now, "planned_restart")
                            restart_started_at = now
                            recovery_tracker.record_restart(now)
                            last_setting_change_time = now
                            _reset_observation()
                            window_hashrate_history.clear()
                            failover_done = True
                if failover_done:
                    pass
                elif recovery_tracker.restart_allowed(now):
                    log_callback(
                        f"{bitaxe_ip} -> POOL SHARE STALL: {crash_signal.message} "
                        "Restarting the miner to re-establish the stratum "
                        "connection; voltage/frequency settings are unchanged.",
                        "error",
                    )
                    restart_msg = _restart_logged(True, "pool_stall", "reconnect to the pool")
                    restart_ok = "Error" not in restart_msg
                    log_callback(restart_msg, "warning" if restart_ok else "error")
                    if restart_ok:
                        recovery_tracker.record_restart(now)
                        last_setting_change_time = now
                        _reset_observation()
                        window_hashrate_history.clear()
                elif now - last_share_stall_log_time >= 600.0:
                    log_callback(
                        f"{bitaxe_ip} -> POOL SHARE STALL persists but the "
                        f"restart budget is exhausted "
                        f"({recovery_tracker.policy.max_restarts} restart(s) per "
                        f"{recovery_tracker.policy.restart_window_seconds}s); the "
                        "watch will retry once the budget frees. Check the pool "
                        "and stratum settings if this continues.",
                        "warning",
                    )
                    last_share_stall_log_time = now
                _rest()
                continue

            if unexpected_reboot and crash_signal is None and recovery_tracker.policy.enabled:
                crash_signal = CrashSignal(
                    "unexpected_reset",
                    f"Miner uptime reset after an unplanned API outage "
                    f"({info.get('resetReason') or 'unknown reset reason'}).",
                )

            if crash_signal is not None and crash_signal.manual_hold:
                repeat_state = recovery_tracker.classify_repeat_fault(
                    crash_signal, current_frequency, current_voltage, now
                )
                if repeat_state != "new":
                    if timing_margin.pending_rollback and not _setting_matches(
                            info, *recovery_tracker.effective_safe_point()):
                        # The controller requested containment, but the board
                        # may still be running at the failed setting.
                        if reported_frequency and reported_voltage and time.monotonic() >= rollback_retry.next_attempt:
                            target = timing_margin.pending_rollback
                            ack, detail = _apply_settings_logged(
                                min(reported_voltage, target.voltage_mv), min(reported_frequency, target.frequency_mhz),
                                "timing_episode_deadline", "retry unverified crash containment",
                            )
                            rollback_retry.scheduled(time.monotonic(), ack, setting_verify_timeout)
                            log_callback(detail, "warning" if ack else "error")
                        _rest()
                        continue
                    # The same fault is still being reported at the safe
                    # profile.  That is one incident, not a new crash per poll,
                    # so it is never re-recorded.  Regulator faults latch until
                    # the board reboots: issue exactly one clearing restart,
                    # registered as planned so the reconnect does not count as
                    # an unexpected reset.  The manual-review hold remains.
                    if repeat_state == "latched" and crash_signal.reason == "power_fault":
                        recovery_tracker.note_latched_fault_restart(now)
                        if recovery_tracker.restart_allowed(now):
                            restart_msg = _restart_logged(
                                True,
                                "crash_recovery",
                                f"clear latched {crash_signal.reason} at the safe profile",
                            )
                            restart_ok = "Error" not in restart_msg
                            if restart_ok:
                                recovery_tracker.record_restart(now)
                                last_setting_change_time = time.time()
                                _reset_observation()
                                window_hashrate_history.clear()
                            log_callback(
                                f"{bitaxe_ip} -> {crash_signal.message} The fault is "
                                f"still reported at the safe profile "
                                f"{int(current_frequency)}MHz/{int(current_voltage)}mV; "
                                "rebooting the miner once to clear the regulator "
                                "latch. The safe hold stays until it is cleared "
                                f"manually. {restart_msg}",
                                "warning" if restart_ok else "error",
                            )
                            _event(
                                "latched_fault_restart",
                                {
                                    "signal": crash_signal.reason,
                                    "message": crash_signal.message,
                                    "restart_ok": restart_ok,
                                    "detail": str(restart_msg).replace(bitaxe_ip, "<miner>"),
                                },
                            )
                        else:
                            log_callback(
                                f"{bitaxe_ip} -> {crash_signal.message} The fault is "
                                "still reported at the safe profile, but the restart "
                                "budget is exhausted; holding without rebooting.",
                                "error",
                            )
                    _rest()
                    continue

            if crash_signal is not None:
                history.invalidate()
                if (crash_signal.reason == "mining_paused" and hypertune_mode in {"active", "commission"}
                        and timing_margin.active_trial):
                    timing_margin.interrupt_trial(
                        "mining paused during diagnosis", OperatingPoint(current_frequency, current_voltage),
                        now=now, reference=last_setting_info,
                    )
                    rollback_retry = RollbackRetry()
                timing_margin.abort_for_safety(crash_signal.reason, now=now)
                if crash_signal.reason == "mining_paused":
                    if now - last_pause_log_time >= 60.0:
                        log_callback(
                            f"{bitaxe_ip} -> {crash_signal.message} The tuner will "
                            "hold all adjustments until mining resumes.",
                            "warning",
                        )
                        last_pause_log_time = now
                    _reset_observation()
                    window_hashrate_history.clear()
                    _rest()
                    continue

                if unexpected_reboot:
                    # The post-boot response may already show firmware defaults.
                    # Quarantine the profile requested immediately before the
                    # outage, which is the profile that plausibly caused it.
                    failed_frequency = pre_reconnect_frequency
                    failed_voltage = pre_reconnect_voltage
                    failed_actual = {
                        "frequency_mhz": _coerce_float(info.get("actualFrequency")),
                        "voltage_mv": _coerce_float(info.get("coreVoltageActual")),
                    }
                else:
                    # A regulator-off/zero-hash collapse often reports an actual
                    # PLL value near 50 MHz.  Quarantining that collapsed symptom
                    # incorrectly caps the miner at its factory floor.  Attribute
                    # the failure to the requested point that was operating when
                    # the collapse began, and retain actual telemetry separately.
                    (
                        failed_frequency,
                        failed_voltage,
                        failed_actual,
                    ) = _failed_requested_point(
                        info,
                        current_frequency,
                        current_voltage,
                    )
                if active_commission_authorization_required:
                    # A crash revokes the current worker's authorization too;
                    # gating only the next process start would let this same
                    # Active session resume exploration after its cooldown.
                    active_commission_authorized = False
                    invalidated_at = time.time()
                    invalidation_payload = {
                        "version": COMMISSION_RECEIPT_VERSION,
                        "issued_at_epoch": invalidated_at,
                        "issued_at_utc": datetime.fromtimestamp(
                            invalidated_at, timezone.utc
                        ).isoformat(timespec="milliseconds"),
                        "outcome": "invalidated",
                        "reason": "Active authorization revoked after a crash",
                        "crash_reason": crash_signal.reason,
                        "device_id": device_id,
                        "device_context": dict(capability_assessment.context),
                        "automatic_recommission_eligible": (
                            auto_recommission_enabled
                        ),
                        "failed_point": {
                            "frequency_mhz": failed_frequency,
                            "voltage_mv": failed_voltage,
                        },
                        "configured_bounds": configured_bounds,
                    }
                    invalidated_ok, invalidated_detail = _save_commission_receipt(
                        commission_receipt_path, invalidation_payload
                    )
                    _event(
                        "commission_receipt_invalidated_after_crash",
                        {
                            "success": invalidated_ok,
                            "detail": (
                                os.path.basename(invalidated_detail)
                                if invalidated_ok
                                else invalidated_detail
                            ),
                            "failed_point": invalidation_payload["failed_point"],
                            "automatic_recommission_enabled": (
                                auto_recommission_enabled
                            ),
                        },
                    )
                    if auto_recommission_enabled:
                        log_callback(
                            f"{bitaxe_ip} -> Active authorization revoked after "
                            f"{crash_signal.reason}. After recovery verifies and the "
                            "cooldown ends, Active will automatically run bounded "
                            "safe requalification before tuning resumes.",
                            "warning",
                        )
                    else:
                        log_callback(
                            f"{bitaxe_ip} -> Active authorization revoked after "
                            f"{crash_signal.reason}; recovery remains enabled, but no "
                            "further tuning is allowed until Commission passes again.",
                            "warning",
                        )
                hardened_failure = hardened_registry.record_failure(
                    OperatingPoint(
                        int(failed_frequency),
                        int(failed_voltage),
                    ),
                    crash_signal.reason,
                    telemetry=safe_telemetry_snapshot(info),
                    environment=current_environment,
                    source="unexpected_reset"
                    if unexpected_reboot
                    else "crash_recovery",
                    now=now,
                )
                clean_climb.cancel("Fault recovery took priority")
                rapid.stop("Fault recovery took priority")
                restore_request = hardened_registry.request_recovery_restore(
                    OperatingPoint(
                        int(failed_frequency),
                        int(failed_voltage),
                    ),
                    crash_signal.reason,
                    environment=current_environment,
                    now=now,
                )
                if hypertune_mode == "active" and hardened_registry.policy.restore_enabled:
                    pending_restore_id = restore_request["request_id"]
                    routes.arm(restore_request, "unexpected_reset" if unexpected_reboot else "crash", now)
                _event(
                    "hardened_profile_failure_recorded",
                    {
                        "profile": hardened_failure,
                        "restore_request": restore_request,
                    },
                )
                if run_logger is not None:
                    run_logger.dump_incident(
                        crash_signal.reason,
                        {
                            "message": crash_signal.message,
                            "failed_frequency_mhz": failed_frequency,
                            "failed_voltage_mv": failed_voltage,
                            "collapsed_actual_point": failed_actual,
                            "environment": current_environment,
                        },
                    )
                history.event(now, "recovery", OperatingPoint(int(failed_frequency), int(failed_voltage)))
                if crash_signal.reason == "output_overcurrent":
                    history.event(now, "current_trip", OperatingPoint(int(failed_frequency), int(failed_voltage)))
                if history.previous:
                    history.previous["recovering"] = True
                recovered, recovered_info, _ = _perform_crash_recovery(
                    bitaxe_ip,
                    recovery_tracker,
                    crash_signal,
                    info,
                    failed_frequency,
                    failed_voltage,
                    recovery_expected_hashrate,
                    log_callback,
                    stop_event,
                    apply_callback=_apply_settings_logged,
                    restart_callback=_restart_logged,
                    event_callback=_event,
                    environment=current_environment,
                    poll_check=_recovery_poll_check if current_policy else None,
                )
                recovery_frequency, recovery_voltage = recovery_tracker.effective_safe_point()
                current_frequency, current_voltage = recovery_frequency, recovery_voltage
                last_setting_change_time = time.time()
                _reset_observation()
                window_hashrate_history.clear()
                peak_hash_rate = 0.0
                undervolt_mode = False
                undervolt_target_hash = None
                error_recovery_mode = False
                error_recovery_target = None
                error_recovery_frequency_steps = 0
                freq_increase_consecutive_sets = 0
                optimizer.reset(
                    OperatingPoint(int(current_frequency), int(current_voltage)),
                    "crash recovery returned the miner to its safe profile",
                    preserve_profiles=False,
                )
                if commissioner is not None:
                    commissioner.note_external_action(
                        "crash recovery superseded commissioning",
                        OperatingPoint(int(current_frequency), int(current_voltage)),
                    )
                if (
                    recovered
                    and active_commission_authorization_required
                    and auto_recommission_enabled
                    and not recovery_tracker.hold
                ):
                    auto_recommission_pending = True
                    auto_recommission_reason = (
                        f"automatic requalification queued after "
                        f"{crash_signal.reason}"
                    )
                    auto_recommission_attempt = 1
                    auto_recommission_attempt_announced = 0
                    auto_recommission_retry_at = max(
                        time.time(), recovery_tracker.cooldown_until
                    )
                    commission_receipt_saved = False
                    commissioner = _new_commissioner(
                        OperatingPoint(
                            int(recovery_frequency), int(recovery_voltage)
                        )
                    )
                    controller = commissioner
                    _event(
                        "active_auto_recommission_queued",
                        {
                            "reason": auto_recommission_reason,
                            "attempt": auto_recommission_attempt,
                            "cooldown_until_epoch": (
                                recovery_tracker.cooldown_until
                            ),
                            "runtime_max_frequency_mhz": (
                                recovery_tracker.runtime_max_frequency
                            ),
                        },
                    )
                    log_callback(
                        f"{bitaxe_ip} -> Recovery verified. Automatic safe "
                        "requalification is queued for the end of the cooldown; "
                        "Active will resume without an operator mode change.",
                        "warning",
                    )
                elif hypertune_mode == "active":
                    auto_recommission_pending = False
                    commissioner = None
                    controller = optimizer
                _publish_controller_state()
                if recovered_info:
                    recovery_tracker.note_api_success(recovered_info)
                _rest()
                continue

            # Instantaneous readings. A missing/unparseable ASIC temp is a sensor
            # fault, NOT "cold" - it must trigger the safety step-down below.
            temp = _coerce_float(info.get("temp", None))
            temp_sensor_fault = temp is None or temp < 0
            if temp_sensor_fault:
                temp = 0.0
            vr_temp_value = _coerce_float(info.get("vrTemp", None))
            vr_sensor_fault = (
                max_vr_temp != float("inf")
                and (vr_temp_value is None or vr_temp_value < 0)
            )
            vr_temp = vr_temp_value if vr_temp_value is not None else 0.0
            # Optional second temperature sensor (often board temp). Some firmware reports -1 when unavailable.
            temp2 = _coerce_float(info.get("temp2", None))
            if temp2 is None:
                temp2 = _coerce_float(info.get("boardTemp", None))
            if temp2 is not None:
                try:
                    if float(temp2) < -20.0:
                        temp2 = None
                except Exception:
                    temp2 = None

            hash_rate_value = _coerce_float(info.get("hashRate", None))
            hash_rate = hash_rate_value

            power_value = _coerce_float(info.get("power", None))
            power_sensor_fault = power_value is None or power_value < 0
            power_consumption = power_value if power_value is not None else 0.0

            # Read frequency/voltage/error for observation stats
            freq_read = _coerce_float(info.get("actualFrequency", None))

            core_volt_read = _coerce_float(info.get("coreVoltageActual", None))

            error_reading = _get_first(info, ("errorPercentage", "error_percentage"))
            error_pct = None if isinstance(error_reading, bool) else _coerce_float(error_reading)

            # Fan speed (0..100) for noise tuning (averaged over observation window)
            fan_speed = _coerce_float(info.get("fanspeed", None))
            if fan_speed is None:
                fan_speed = _coerce_float(info.get("fanSpeed", None))

            # Per-domain hashrate (best-effort)
            domains = None
            try:
                hm = info.get("hashrateMonitor", {})
                asics = hm.get("asics", []) if isinstance(hm, dict) else []
                if asics and isinstance(asics, list) and isinstance(asics[0], dict):
                    domains = asics[0].get("domains")
            except Exception:
                domains = None

            # Counters for best-effort error-rate calc (may not exist on all firmware)
            shares_accepted = _get_first_int(info, _ACCEPTED_KEYS)
            shares_rejected = _get_first_int(info, _REJECTED_KEYS)
            hw_errors = _get_first_int(info, _HWERROR_KEYS)
            error_rate_instant = _get_first_float(info, _ERROR_RATE_KEYS)

            # NOTE: Flatline detection is handled once per observation window (based on averaged samples),
            # not on individual 5-second samples.

            # ---- Immediate safety guard (instantaneous) ----
            input_voltage_read = input_voltage_mv(info)
            input_undervoltage = (
                input_voltage_read is not None
                and input_voltage_read < recovery_tracker.policy.min_input_voltage_mv
            )
            fan_rpm_read = _coerce_float(info.get("fanrpm"))
            fan_command_read = _coerce_float(info.get("fanspeed"))
            fan_auto_raw = info.get("autofanspeed")
            fan_auto_read = None
            if fan_auto_raw not in (None, ""):
                if isinstance(fan_auto_raw, bool):
                    fan_auto_read = fan_auto_raw
                else:
                    fan_auto_number = _coerce_float(fan_auto_raw)
                    if fan_auto_number in (0, 1):
                        fan_auto_read = bool(fan_auto_number)
            fan_stall_warning = (
                config.get("fan_telemetry_enabled", True)
                and fan_rpm_read is not None
                and fan_rpm_read <= 0
                and fan_command_read is not None
                and fan_command_read >= 20.0
                and temp >= 40.0
            )
            current_assessment = (
                assess_output_current(info, current_policy)
                if current_policy is not None else None
            )
            current_hard_fault = bool(current_assessment and current_assessment.hard_fault)
            soft_reason = heating = None
            if hypertune_mode == "active" and not timing_margin.pending_rollback:
                soft_reason = load_guard.sample(
                    now, current=None if pool_offline and current_assessment and not current_assessment.valid
                    else current_assessment, temp=temp, vr_temp=vr_temp,
                    max_temp=max_temp, max_vr_temp=max_vr_temp,
                    power=power_value, power_budget=max_watts if optimizer.staged_search else None,
                )
                heating = cooling_monitor.sample(
                    now, (reported_frequency, reported_voltage), temp, vr_temp_value, power_value,
                    max_temp=max_temp, max_vr=max_vr_temp,
                    settled=now >= last_setting_change_time + max(120, settle_time),
                )
                if heating:
                    soft_reason = heating
                    load_guard.contain(now, heating)
                    send_alert(config, "rapid_heating", f"{bitaxe_ip} -> {heating}. Check external cooling.",
                               "warning", log_callback)
            hard_limit = (
                temp_sensor_fault or power_sensor_fault or vr_sensor_fault or input_undervoltage
                or fan_stall_warning or current_hard_fault or power_consumption >= hard_max_watts
                or temp >= max_temp or vr_temp >= max_vr_temp
            )
            if hard_limit or soft_reason:
                history.invalidate()
                blind_current = soft_reason == "regulator current telemetry unavailable"
                if blind_current:
                    history.event(now, "current_unavailable", OperatingPoint(current_frequency, current_voltage))
                elif soft_reason and "current" in soft_reason:
                    history.event(now, "current_warning", OperatingPoint(current_frequency, current_voltage))
                if soft_reason and "heating" in soft_reason:
                    history.event(now, "cooling_warning", OperatingPoint(current_frequency, current_voltage))
                new_voltage, new_frequency = current_voltage, current_frequency

                reason_text = _format_exceeded_safety(power_consumption, temp, vr_temp, hard_max_watts, max_temp, max_vr_temp)
                sensor_faults = []
                if temp_sensor_fault:
                    sensor_faults.append("temp sensor unavailable")
                if power_sensor_fault:
                    sensor_faults.append("power sensor unavailable")
                if vr_sensor_fault:
                    sensor_faults.append("VR temp sensor unavailable")
                if input_undervoltage:
                    sensor_faults.append(
                        f"input voltage {input_voltage_read:.0f}mV below "
                        f"{recovery_tracker.policy.min_input_voltage_mv:.0f}mV"
                    )
                if fan_stall_warning:
                    sensor_faults.append("fan command active but RPM is zero")
                if current_hard_fault:
                    sensor_faults.extend(current_assessment.reasons)
                if sensor_faults:
                    fault_text = "; ".join(sensor_faults)
                    reason_text = (
                        f"{fault_text}; {reason_text}"
                        if reason_text != "unknown"
                        else fault_text
                    )
                if not hard_limit:
                    reason_text = soft_reason
                elif hypertune_mode == "active":
                    load_guard.contain(now, reason_text)
                timing_margin.abort_for_safety(reason_text, now=now)
                _reset_observation()
                window_hashrate_history.clear()

                urgent = bool(blind_current or heating or fan_stall_warning or current_hard_fault
                              or temp >= max_temp or vr_temp >= max_vr_temp
                              or temp_sensor_fault or vr_sensor_fault or power_sensor_fault
                              or power_consumption >= hard_max_watts or input_undervoltage)
                if urgent:
                    boot_rollback.reset()
                    # A fast thermal event can outrun multiple small clock
                    # steps. Request the recovery load now, without raising
                    # either axis or waiting for another window.
                    new_frequency = min(current_frequency, reported_frequency or current_frequency,
                                        recovery_frequency)
                    new_voltage = min(current_voltage, reported_voltage or current_voltage, recovery_voltage)
                    log_callback(f"{bitaxe_ip} -> Safety limit exceeded ({reason_text}). "
                                 f"Requesting {new_frequency}MHz/{new_voltage}mV.", "warning")
                    if ((new_frequency, new_voltage) == (current_frequency, current_voltage)
                            and not load_guard.floor_alerted):
                        load_guard.floor_alerted = True
                        send_alert(config, "recovery_load_unsafe",
                                   f"{bitaxe_ip} still unsafe at recovery load. Check power and cooling immediately.",
                                   "error", log_callback)
                elif not hard_limit and not tier_list:
                    # Small clock-only retreat. Never turn a warning into a
                    # voltage increase or jump straight to a crash profile.
                    step = min(25, max(frequency_step, math.ceil(current_frequency / 250) * 5))
                    new_frequency = min(current_frequency, max(safety_min_frequency, current_frequency - step))
                    log_callback(f"{bitaxe_ip} -> {reason_text}. Reducing load to {new_frequency}MHz.", "warning")
                elif tier_list:
                    lower_freq = _find_lower_tier_freq(current_frequency, tier_list)
                    if (
                        lower_freq is not None
                        and min_freq <= lower_freq < current_frequency
                    ):
                        new_frequency = lower_freq
                        tier_voltage = get_tier_voltage_for_freq(new_frequency, tier_list)
                        new_voltage = min(current_voltage, max_volt, max(min_volt, tier_voltage))
                        log_callback(f"{bitaxe_ip} -> Safety limit exceeded ({reason_text}). Dropping to tier: {new_frequency} MHz / {new_voltage} mV", "warning")
                    else:
                        if current_frequency > safety_min_frequency:
                            safety_step = (
                                max(frequency_step, recovery_tracker.policy.derate_step_mhz)
                                if input_undervoltage or fan_stall_warning or current_hard_fault
                                else frequency_step
                            )
                            new_frequency = max(
                                safety_min_frequency,
                                current_frequency - safety_step,
                            )
                        elif current_voltage > safety_min_voltage:
                            new_voltage = max(
                                safety_min_voltage,
                                current_voltage - voltage_step,
                            )
                        log_callback(
                            f"{bitaxe_ip} -> Safety limit exceeded ({reason_text}) "
                            f"at the minimum tuning tier. Derating below the tuning "
                            f"floor to {new_frequency} MHz / {new_voltage} mV.",
                            "warning",
                        )
                else:
                    if current_frequency > safety_min_frequency:
                        safety_step = (
                            max(frequency_step, recovery_tracker.policy.derate_step_mhz)
                            if input_undervoltage or fan_stall_warning or current_hard_fault
                            else frequency_step
                        )
                        new_frequency = max(
                            safety_min_frequency,
                            current_frequency - safety_step,
                        )
                    elif current_voltage > safety_min_voltage:
                        new_voltage = max(
                            safety_min_voltage,
                            current_voltage - voltage_step,
                        )
                    log_callback(
                        f"{bitaxe_ip} -> Safety limit exceeded ({reason_text}). "
                        f"Stepping down to {new_frequency} MHz / {new_voltage} mV "
                        "(frequency-first derating).",
                        "warning",
                    )

                if (new_voltage != current_voltage or new_frequency != current_frequency or
                        (urgent and timing_margin.pending_rollback
                         and time.monotonic() >= rollback_retry.next_attempt
                         and not _setting_matches(info, new_frequency, new_voltage, measured=True,
                                                  previous=timing_margin.rollback_reference))):
                    history.event(now, "derate", OperatingPoint(new_frequency, new_voltage))
                    if run_logger is not None:
                        run_logger.dump_incident(
                            "instantaneous_safety_derate",
                            {
                                "reason": reason_text,
                                "from": {
                                    "frequency_mhz": current_frequency,
                                    "voltage_mv": current_voltage,
                                },
                                "to": {
                                    "frequency_mhz": new_frequency,
                                    "voltage_mv": new_voltage,
                                },
                            },
                        )
                    if hypertune_mode == "active":
                        timing_margin.require_reduction(OperatingPoint(int(new_frequency), int(new_voltage)),
                                                        reference=last_setting_info)
                        rollback_retry = RollbackRetry()
                        hardened_registry.note_interruption(
                            OperatingPoint(int(current_frequency), int(current_voltage)),
                            reason_text, fail_pending_tests=True, now=now,
                        )
                    applied_ok, applied_settings = _apply_settings_logged(
                        new_voltage,
                        new_frequency,
                        "instantaneous_safety",
                        reason_text,
                    )
                    if hypertune_mode == "active":
                        rollback_retry.scheduled(time.monotonic(), applied_ok, setting_verify_timeout)
                    log_callback(applied_settings, "info" if applied_ok else "error")
                    if applied_ok:
                        current_voltage, current_frequency = new_voltage, new_frequency
                        optimizer.reset(
                            OperatingPoint(
                                int(current_frequency), int(current_voltage)
                            ),
                            "instantaneous safety governor changed the operating point",
                        )
                        if commissioner is not None:
                            commissioner.note_external_action(
                                "instantaneous safety governor superseded commissioning",
                                OperatingPoint(int(current_frequency), int(current_voltage)),
                            )
                    last_setting_change_time = time.time()

                _publish_controller_state()
                undervolt_mode = False
                undervolt_target_hash = None
                _rest()
                continue

            deadline_decision = timing_margin.poll_deadline(
                now=now, point=OperatingPoint(int(current_frequency), int(current_voltage))
            ) if hypertune_mode == "active" else None
            if deadline_decision is not None:
                _event("timing_episode_deadline", deadline_decision.as_dict())
                rollback_retry = RollbackRetry()
                hardened_registry.note_interruption(
                    OperatingPoint(int(current_frequency), int(current_voltage)),
                    "timing rollback pending", fail_pending_tests=True, now=now,
                )

            rollback = timing_margin.pending_rollback if hypertune_mode in {"active", "commission"} else None
            if rollback is not None:
                _reset_observation()
                window_hashrate_history.clear()
                # A stronger safety action or a lost acknowledgement may
                # already have lowered the load. Never undo that reduction.
                valid_point = (reported_frequency and reported_frequency > 0
                               and reported_voltage and reported_voltage > 0)
                if valid_point:
                    current_frequency, current_voltage = reported_frequency, reported_voltage
                reached = (valid_point and current_frequency <= rollback.frequency_mhz
                           and current_voltage <= rollback.voltage_mv)
                if not reached and valid_point and not timing_margin.rollback_reference:
                    timing_margin.require_reduction(rollback, reference=last_setting_info)
                verified = reached and _setting_matches(
                    info, current_frequency, current_voltage, measured=True,
                    previous=timing_margin.rollback_reference)
                boot_verified = None
                if (not verified and reached and not recovery_tracker.hold and not emergency.attempts
                        and (current_frequency, current_voltage) == (recovery_frequency, recovery_voltage)):
                    boot_verified = boot_rollback.observe(
                        info, timing_margin.rollback_reference, rollback,
                        safe_pair=recovery_tracker.effective_safe_point(), policy=recovery_tracker.policy,
                        current_policy=current_policy, expected_ghs=recovery_expected_hashrate,
                        limits={"max_temp": max_temp, "max_vr_temp": max_vr_temp,
                                "hard_max_watts": min(max_watts, hard_max_watts),
                                "min_input_voltage_mv": recovery_tracker.policy.min_input_voltage_mv},
                        now=time.monotonic(), poll_seconds=SAMPLE_INTERVAL)
                else:
                    boot_rollback.reset()
                if verified or boot_verified:
                    point = OperatingPoint(current_frequency, current_voltage)
                    if boot_verified:
                        since, _, first_accepted = boot_rollback.start
                        _event("boot_rollback_requalified", {
                            **point.as_dict(), "measured": _setting_reference(info),
                            "seconds": round(time.monotonic() - since, 3),
                            "accepted": info["sharesAccepted"] - first_accepted,
                        })
                        boot_rollback.reset()
                    timing_margin.confirm_rollback(point)
                    pending_setting_verification = None
                    optimizer.reset(point, "verified protective rollback", preserve_profiles=False,
                                    keep_retest_target=not load_guard.reason and point == rollback)
                    if commissioner is not None:
                        commissioner.note_external_action("verified protective rollback", point)
                    if not startup_soak_complete:
                        startup_hold_frequency, startup_hold_voltage = current_frequency, current_voltage
                        startup_healthy_since = None
                    last_setting_change_time = now
                    _event("protective_rollback_verified", point.as_dict())
                    history.event(now, "rollback_verified", point)
                    log_callback(f"{bitaxe_ip} -> Rollback verified at {current_frequency}MHz/{current_voltage}mV.", "info")
                elif boot_verified is None and time.monotonic() >= rollback_retry.next_attempt:
                    acknowledged = False
                    detail = "waiting for valid setting and sensor readback"
                    if valid_point and (not reached or not _setting_matches(
                            info, current_frequency, current_voltage, measured=True,
                            previous=timing_margin.rollback_reference)):
                        acknowledged, detail = _apply_settings_logged(
                            min(current_voltage, rollback.voltage_mv),
                            min(current_frequency, rollback.frequency_mhz),
                            "timing_episode_deadline", "pending protective rollback",
                        )
                    rollback_retry.scheduled(time.monotonic(), acknowledged, setting_verify_timeout)
                    _event("protective_rollback_pending", {
                        "target": rollback.as_dict(), "attempt": rollback_retry.attempts,
                        "acknowledged": acknowledged,
                    })
                    log_callback(f"{bitaxe_ip} -> Rollback pending, monitoring continues. {detail}", "warning")
                    if not rollback_retry.alerted and (not acknowledged or rollback_retry.attempts > 1):
                        rollback_retry.alerted = True
                        history.event(now, "rollback_pending", rollback)
                        send_alert(config, "rollback_pending",
                                   f"{bitaxe_ip} rollback unverified, optimization paused.",
                                   "error", log_callback)
                _publish_controller_state()
                _rest()
                continue

            # Inconclusive liveness and recovery holds govern optimization only;
            # they must never mask independent temperature/power/current derating.
            if hash_rate_value is None or hash_rate_value < 0:
                _interrupt_comparison("Missing hashrate during comparison")
                log_callback(
                    f"{bitaxe_ip} -> Hashrate telemetry unavailable; discarding the observation window.",
                    "error",
                )
                _reset_observation()
                window_hashrate_history.clear()
                _rest()
                continue

            zero_hash_observed = bool(expected_hashrate > 0 and hash_rate_value <= 1.0)
            if recovery_tracker.zero_hash_since is not None or zero_hash_observed:
                _interrupt_comparison("Zero hashrate during comparison")
                # The persistence timer is part of crash classification, not
                # tuning evidence. Zero hash is never spare tuning headroom.
                if (
                    recovery_tracker.zero_hash_since is not None
                    and now - last_zero_hash_log_time >= 15.0
                ):
                    elapsed = max(0, int(now - recovery_tracker.zero_hash_since))
                    remaining = max(0, recovery_tracker.policy.zero_hash_seconds - elapsed)
                    pending_payload = {
                        "elapsed_seconds": elapsed,
                        "remaining_seconds": remaining,
                        "baseline_accepted_shares": recovery_tracker.zero_hash_started_accepted,
                        "telemetry": safe_telemetry_snapshot(info),
                    }
                    _event("transient_zero_hash_pending", pending_payload)
                    log_callback(
                        f"{bitaxe_ip} -> Instantaneous zero-hash telemetry has "
                        f"persisted for {elapsed}s without accepted-share progress. "
                        f"Adjustments remain paused; it will be classified as a "
                        f"crash in {remaining}s if liveness does not return.",
                        "warning",
                    )
                    last_zero_hash_log_time = now
                _reset_observation()
                window_hashrate_history.clear()
                _rest()
                continue

            if recovery_tracker.hold:
                if now - last_hold_log_time >= 60.0:
                    log_callback(
                        f"{bitaxe_ip} -> Recovery safe hold is active at "
                        f"{recovery_frequency}MHz/{recovery_voltage}mV. "
                        f"{recovery_tracker.hold_reason}",
                        "error",
                    )
                    last_hold_log_time = now
                _reset_observation()
                _rest()
                continue

            if current_assessment is not None and not current_assessment.valid:
                # Inconclusive current cannot suppress another hard safety limit.
                # It also cannot qualify a point or authorize an increase.
                _interrupt_comparison("Missing regulator current during comparison")
                _reset_observation()
                if now - last_hold_log_time >= 60:
                    log_callback(f"{bitaxe_ip} -> Holding: regulator output current is unavailable/invalid.", "warning")
                    last_hold_log_time = now
                _rest()
                continue

            if pool_offline:
                _interrupt_comparison("Pool disconnected during comparison")
                _reset_observation()
                if now - last_hold_log_time >= 60:
                    log_callback(f"{bitaxe_ip} -> Pool disconnected. Pausing tuning while monitoring safety.", "warning")
                    last_hold_log_time = now
                _rest()
                continue

            # ---- Settling period after applying new settings ----
            if pending_setting_verification is not None:
                _reset_observation()
                _rest()
                continue
            if power_plan and optimizer.power_off is power_plan and _prepare_power_off(power_plan):
                _reset_observation()
                _rest()
                continue
            if rapid.interrupted or rapid.failed_step is not None:
                # A short sample can fail by chance. A failed step stays barred. Once the
                # ordinary climb has measured its way past it, plan the rest again.
                return_after = rapid.failed_step
                rapid.interrupted, rapid.failed_step = False, None
                if return_retries < 5:
                    return_until, return_retries = now + 7200, return_retries + 1
            if (optimizer.phase == TunePhase.MAX_CONFIRM and now >= settled_check and startup_soak_complete
                    and not rapid.active and _ramp_supported()):
                # Short comparisons are noisy, so the search can settle below a
                # setting this board has already proven. Look for one every two hours.
                settled_check, return_until, return_after = now + 7200, max(return_until, now + 600), None
            if now < return_until and not rapid.active and startup_soak_complete:
                _arm_return()
            if rapid.active and startup_soak_complete:
                if _rapid_poll():
                    stop_event.wait(3.0)
                    continue
            if now < settle_until:
                # Don't collect samples during settle time; let the miner stabilize
                _rest()
                continue

            # A proposal never owns a hardware write. All existing hard guards,
            # recovery, setting readback and settling run first under the OLD limits.
            if live_limits and live_limits.ready(poll_started):
                point = OperatingPoint(int(current_frequency), int(current_voltage))
                update = live_limits.commit(poll_started, info, _limit_edit_denial(point))
                if update is None:
                    message = live_limits.status()["message"]
                    _event("live_limits_rejected", {"reason": message})
                    log_callback(f"{bitaxe_ip} -> Live limits unchanged. {message}", "warning")
                else:
                    before = live_limits.active
                    values, configured_miner, config, current_policy = update
                    config.update(search_policy)
                    max_freq, max_volt = values["max_freq"], values["max_volt"]
                    max_temp, max_vr_temp = values["max_temp"], values["max_vr_temp"]
                    max_watts, hard_max_watts = values["max_watts"], values["hard_max_watts"]
                    configured_max_error_pct = values["max_error_pct"]
                    voltage_range = max_volt - min_volt
                    configured_bounds.update(max_frequency_mhz=max_freq, max_voltage_mv=max_volt)
                    limits.update({name: values[key] for key, name in LIMIT_KEYS.items()})
                    recovery_policy = RecoveryPolicy.from_config(config)
                    recovery_tracker.configured_max_frequency = max_freq
                    recovery_tracker.output_current_policy = current_policy
                    recovery_tracker.current_assessment = assess_output_current(info, current_policy)
                    recovery_tracker.update_policy(recovery_policy)
                    recovery_tracker.refresh(now)
                    last_adjustment = "Live limits applied. Rechecking the current operating point."
                    optimizer.update_policy(OptimizerPolicy.from_config(config))
                    timing_margin.update_policy(TimingMarginPolicy.from_config(config))
                    optimizer.apply_limits(limits, current_policy, point, last_adjustment)
                    timing_margin.apply_limits(limits, current_policy, point, last_adjustment)
                    hardened_registry.note_interruption(point, last_adjustment, now=now)
                    hardened_registry.rebind_current(current_policy)
                    _restart_limit_measurements(point)
                    with _active_hypertune_lock:
                        metadata = _active_device_metadata.get(device_id)
                        if metadata is not None:
                            metadata["policy_overrides"] = dict(config["device_policy_overrides"])
                            metadata["telemetry"]["samples"] = 0
                    live_limits.applied(values)
                    _event("live_limits_updated", {"before": before, "after": values, "point": point.as_dict()})
                    changed = ", ".join(f"{k}={v}" for k, v in values.items() if v != before[k])
                    log_callback(f"{bitaxe_ip} -> {last_adjustment} {changed}", "info")
                    _rest()
                    continue

            # Collect a sample for the observation window
            _check_update_handoff()
            observation_samples.append(_window_sample())

            if len(observation_samples) < required_samples:
                _rest()
                continue

            # Observation window complete -> compute window averages
            samples_list = list(observation_samples)
            window_restarted = False

            stats = _summarize_observation(samples_list)
            stats["window_duration_seconds"] = min(
                refresh_interval,
                max(0.0, samples_list[-1]["ts"] - samples_list[0]["ts"] + SAMPLE_INTERVAL),
            )
            stats["window_kind"] = observation_window_kind
            # Include the settling delay after a write, even during shorter
            # diagnostic windows that can lead to a full qualification window.
            stats["thermal_horizon_seconds"] = settle_time + max(
                refresh_interval, _coerce_float(config.get("refresh_interval")) or refresh_interval,
                timing_margin.policy.qualification_window_seconds if observation_window_kind == "diagnostic" else 0,
            )
            avg_temp = stats.get("avg_temp", temp)
            avg_vr_temp = stats.get("avg_vr_temp", vr_temp)
            avg_asic_temp = stats.get("avg_asic_temp", avg_temp)
            avg_board_temp = stats.get("avg_board_temp", None)
            avg_hash_rate = stats.get("avg_hash_rate", hash_rate)
            avg_power = stats.get("avg_power", power_consumption)
            avg_fan_speed = stats.get("avg_fan_speed", None)
            avg_domains = stats.get("avg_domains", None)
            avg_j_per_th = stats.get("avg_j_per_th", None)
            err_pct_win = stats.get("err_pct", None)
            avg_frequency = stats.get("avg_frequency", None) or current_frequency
            avg_voltage = stats.get("avg_voltage", None) or current_voltage
            tuning_observation = _build_tuning_observation(
                stats, current_frequency, current_voltage
            )
            if optimizer.gamma602_search and controller is optimizer and hypertune_mode == "active":
                _gamma602_window(samples_list, tuning_observation, optimizer.policy)
            if optimizer.sustained_search and not tuning_observation.asic_telemetry_complete:
                tuning_observation.valid = False
            tuning_observation.mining_paused = _active_telemetry_flag(
                info.get("miningPaused")
            )
            tuning_observation.fault_active = any(
                _active_telemetry_flag(info.get(key))
                for key in ("power_fault", "powerFault", "hardware_fault", "hardwareFault", "asicFault", "overheat_mode")
            )
            cooling = optimizer._cooling_pressure(tuning_observation)
            cooling_pressure_active = cooling["active"]
            high_duty = cooling["high_duty"]
            pressure_frequency_step = max(
                1,
                _coerce_int(
                    config.get(
                        "hypertune_cooling_pressure_frequency_step_mhz",
                        5,
                    )
                )
                or 5,
            )
            pressure_voltage_step = max(
                1,
                _coerce_int(
                    config.get(
                        "hypertune_cooling_pressure_voltage_step_mv",
                        5,
                    )
                )
                or 5,
            )
            adaptive_frequency_step = (
                min(frequency_step, pressure_frequency_step)
                if high_duty
                else frequency_step
            )
            adaptive_voltage_step = (
                min(voltage_step, pressure_voltage_step)
                if high_duty
                else voltage_step
            )
            fractions = power_fractions(config)
            pressure_power_fraction = fractions[PRESSURE_FRACTION]
            timing_power_fraction = fractions[PROBE_FRACTION]
            voltage_power_fraction = (
                pressure_power_fraction
                if high_duty
                else timing_power_fraction
            )
            window_id = (
                run_logger.new_id("window") if run_logger is not None else ""
            )
            if (
                observation_window_kind == "qualification"
                and int(current_frequency) == int(recovery_frequency)
                and int(current_voltage) == int(recovery_voltage)
            ):
                optimizer.note_environment_baseline(tuning_observation)
            controller_status = controller.status()
            active_trial_id = controller_status.get("active_trial_id")
            preflight = optimizer.preflight(tuning_observation)
            # Legacy and bridge moves must use the same peak, forecast and
            # fan checks as comparisons, even at 100% manual duty.
            cooling_pressure_direct_headroom = not high_duty or not {
                "asic_temperature_guardband", "vr_temperature_guardband",
                "asic_temperature_trend", "vr_temperature_trend",
                "power_guardband", "fan_physical_health",
            }.intersection(preflight["failed_gates"])
            window_peak_a = tuning_observation.output_current_max_a
            window_slope_a = tuning_observation.output_current_slope_a_per_min
            window_peak_w = tuning_observation.peak_power_w
            window_slope_w = tuning_observation.power_slope_w_per_min
            load_retreat = None
            if load_guard.reason:
                load_retreat = load_guard.qualify(
                    now, tuning_observation, eligible=preflight["eligible"],
                    current_policy=current_policy, max_error_pct=configured_max_error_pct,
                    min_yield=timing_margin.policy.min_expected_yield_ratio,
                    min_domain_ratio=timing_margin.policy.min_domain_ratio,
                    failed_gates=preflight["failed_gates"],
                )
                if not load_guard.reason:
                    log_callback(f"{bitaxe_ip} -> Load recovery verified. Resuming guarded exploration.", "info")
            measured = bool(
                preflight["eligible"] and not load_guard.reason and current_policy
                and timing_margin.active_trial is None and not timing_margin.pending_rollback
                and not timing_margin.derating and startup_soak_complete
                and tuning_observation.error_pct is not None
                and window_peak_a
                and timing_margin.resume_allowed(tuning_observation.point, now)
            )
            steady = measured and tuning_observation.error_pct <= configured_max_error_pct * 0.5
            stable = steady and window_peak_a < current_policy.warning_a * 0.98
            baseline = history.qualify(
                now, tuning_observation, eligible=stable, uptime=info.get("uptimeSeconds"),
                high_load=bool(
                    steady and not stable and window_peak_a < current_policy.warning_a
                    and window_peak_w and window_peak_w < max_watts
                    and controller is optimizer and optimizer.sustained_search
                    and hypertune_mode == "active" and active_commission_authorized
                    and recovery_tracker.can_optimize(now) and not recovery_tracker.hold
                    and not recovering and not cooling_monitor.warning
                    and not pending_setting_verification and not pool_disconnected(info)
                ),
                allow_checkpoint=bool(
                    hypertune_mode == "active" and active_commission_authorized
                    and recovery_tracker.can_optimize(now) and not recovery_tracker.hold
                    and recovery_tracker.runtime_max_frequency >= max_freq
                    and controller is optimizer and optimizer.role == TrialRole.CHAMPION
                    and optimizer.champion == tuning_observation.point
                    and not optimizer.pending_candidate and not optimizer.voltage_bridge_origin
                    and min_freq <= current_frequency <= max_freq and min_volt <= current_voltage <= max_volt
                ),
            )
            optimizer.current_forecast.fit(history.points)
            prior_warning = cooling_monitor.warning
            cooling_monitor.compare(tuning_observation, baseline, now=now, warmth=history.warmth(now))
            if cooling_monitor.warning and not prior_warning:
                history.event(now, "cooling_warning", tuning_observation.point)
                log_callback(f"{bitaxe_ip} -> {cooling_monitor.warning}", "warning")
                send_alert(config, "cooling_degradation", f"{bitaxe_ip} -> {cooling_monitor.warning}",
                           "warning", log_callback)
            window_status = {
                "at": now, "ghs": tuning_observation.median_hashrate_ghs,
                "p10_ghs": tuning_observation.p10_hashrate_ghs,
                "rejected_delta": tuning_observation.rejected_delta,
                "stale_delta": tuning_observation.stale_delta,
                "error_pct": tuning_observation.error_pct, "failed_gates": preflight["failed_gates"],
                "peak_power_w": window_peak_w,
                "mean_power_w": tuning_observation.power_w,
                "trial_power_limit_w": max_watts * preflight["effective_limits"]["max_power_fraction"],
                "asic_slope_c_per_min": tuning_observation.asic_temp_slope_c_per_min,
                "vr_slope_c_per_min": tuning_observation.vr_temp_slope_c_per_min,
                "temperature_limits": {
                    key: preflight["effective_limits"][key] for key in (
                        "asic_temperature_band", "vr_temperature_band",
                        "max_asic_slope_c_per_min", "max_vr_slope_c_per_min",
                    )
                },
                "yield_ratio": tuning_observation.expected_yield_ratio,
                "domains": tuning_observation.domain_hashrates_ghs,
                "collapsed": tuning_observation.collapsed_domain_indexes,
                "domain_ratio": tuning_observation.domain_min_max_ratio, "current_slope": window_slope_a,
                "next_step_mhz": optimizer.policy.min_frequency_step_mhz,
                "forecast_mhz": current_frequency + optimizer.policy.min_frequency_step_mhz,
                "forecast_a": optimizer.current_forecast.for_window(
                    tuning_observation, current_frequency + optimizer.policy.min_frequency_step_mhz, current_voltage,
                ) if current_policy else None,
            }
            _publish_controller_state()
            qualified_environment = {
                "valid": bool(
                    tuning_observation.weather_valid_ratio is not None
                    and tuning_observation.weather_valid_ratio >= 0.5
                    and tuning_observation.outdoor_temperature_c is not None
                ),
                "temperature_c": tuning_observation.outdoor_temperature_c,
                "relative_humidity_pct": tuning_observation.outdoor_humidity_pct,
                "dew_point_c": tuning_observation.outdoor_dew_point_c,
                "apparent_temperature_c": (
                    tuning_observation.outdoor_apparent_temperature_c
                ),
                "weather_valid_ratio": tuning_observation.weather_valid_ratio,
            }
            boundary_probe = bool(
                stable and controller is optimizer and optimizer.sustained_search
                and optimizer.sweep and optimizer.role == TrialRole.CHALLENGER
                and current_frequency == recovery_tracker.runtime_max_frequency < max_freq
                and not (cooling_monitor.warning or pending_setting_verification or tier_list
                         or pool_disconnected(info))
                and _setting_matches(info, current_frequency, current_voltage, measured=True)
            )
            recovery_eligible = bool(preflight.get("eligible") and not load_guard.reason)
            if optimizer.sweep and optimizer.sweep.probation_remaining:
                # Recovery consumes this window before observe() can reject it.
                # The final extra window must pass the same checks as the first.
                recovery_eligible = boundary_probe and optimizer.probation_window_ready(tuning_observation)
            recovery_tracker.note_qualified_window(
                int(current_frequency),
                int(current_voltage),
                eligible=recovery_eligible,
                environment=qualified_environment,
                now=now,
            )
            _drain_recovery_constraint_events()
            effective_max_frequency = min(
                max_freq,
                recovery_tracker.runtime_max_frequency,
            )
            can_optimize_now = (
                recovery_tracker.can_optimize(now)
                and startup_soak_complete
                and active_commission_authorized
            )
            optimizer.confirmed_points = ()
            optimizer.intake_points = ()
            optimizer.retreat_points = set()
            if history.silicon:
                optimizer.chip_caution = history.silicon.observe(
                    history.db, history.context, now, tuning_observation,
                    eligible=bool(
                        can_optimize_now and controller is optimizer and not recovering
                        and not recovery_tracker.hold and not cooling_monitor.warning
                        and not load_guard.reason and not timing_margin.pending_rollback
                        and not timing_margin.active_trial
                        and not pool_disconnected(info) and not pending_setting_verification
                        and window_peak_a and window_peak_a < current_policy.warning_a
                        and window_peak_w and window_peak_w < max_watts
                    ),
                    qualified=history.last_qualified, failed_gates=preflight["failed_gates"],
                    error_limit=configured_max_error_pct,
                )
                if (optimizer.sustained_search and controller is optimizer and can_optimize_now
                        and not recovering and not recovery_tracker.hold and not load_guard.reason
                        and not cooling_monitor.warning and not timing_margin.pending_rollback
                        and not timing_margin.active_trial
                        and not timing_margin.derating and not pending_setting_verification
                        and not pool_disconnected(info) and not optimizer.chip_caution
                        and history.last_qualified):
                    optimizer.confirmed_points = history.silicon.retest_points(
                        history.db, now, tuning_observation, max_mhz=effective_max_frequency,
                        max_mv=max_volt, max_watts=window_status["trial_power_limit_w"],
                        warning_a=current_policy.warning_a,
                    )
                    optimizer.rank_intake(history.intake_matches, history.load_matches)
            _event(
                "preflight_completed",
                {
                    "result": preflight,
                    "point": tuning_observation.point.as_dict(),
                },
                window_id=window_id or None,
                trial_id=active_trial_id,
            )
            _event(
                "window_completed",
                {
                    "sample_count": len(samples_list),
                    "requested_duration_seconds": refresh_interval,
                    "observation": tuning_observation.as_dict(),
                    "recovery": {
                        "can_optimize": can_optimize_now,
                        "hold": recovery_tracker.hold,
                        "runtime_max_frequency_mhz": recovery_tracker.runtime_max_frequency,
                    },
                    "controller_before": controller_status,
                },
                window_id=window_id or None,
                trial_id=active_trial_id,
            )

            # Track peak hashrate seen so far (window averages)
            if observation_window_kind == "qualification" and avg_hash_rate > peak_hash_rate:
                peak_hash_rate = float(avg_hash_rate)

            # CSV logging (observation-window averages) -> per-miner file keyed by MAC
            logs_dir = config.get("logs_dir", DEFAULT_LOGS_DIR) or DEFAULT_LOGS_DIR
            csv_path = _metrics_csv_path(runtime_name, runtime_mac or "", logs_dir=logs_dir)
            metrics_row = {
                    "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                    "window_end_epoch": now,
                    "profile_context": metrics_context,
                    "profile_eligible": int(history.last_qualified and (not optimizer.sustained_search or (
                        controller is optimizer and optimizer.role == TrialRole.CHAMPION
                        and optimizer.champion == tuning_observation.point
                        and not optimizer.pending_candidate and not optimizer.voltage_bridge_origin
                    ))),
                    "session_id": run_logger.session_id if run_logger is not None else "",
                    "window_id": window_id,
                    "trial_id": active_trial_id or "",
                    "hypertune_mode": hypertune_mode,
                    "name": runtime_name,
                    "mac": runtime_mac,
                    "ip": bitaxe_ip,
                    "frequency_mhz": round(float(avg_frequency), 3) if avg_frequency is not None else "",
                    "voltage_mv": round(float(avg_voltage), 3) if avg_voltage is not None else "",
                    "hashrate_ghs": round(float(avg_hash_rate), 6),
                    "error_pct": round(float(err_pct_win), 6) if err_pct_win is not None else "",
                    "joules_per_th": round(float(avg_j_per_th), 6) if avg_j_per_th is not None else "",
                    "fan_speed_pct": round(float(avg_fan_speed), 3) if avg_fan_speed is not None else "",
                    "vr_temp_c": round(float(avg_vr_temp), 3) if avg_vr_temp is not None else "",
                    "asic_temp_c": round(float(avg_asic_temp), 3) if avg_asic_temp is not None else "",
                    "board_temp_c": round(float(avg_board_temp), 3) if avg_board_temp is not None else "",
                    "requested_frequency_mhz": int(current_frequency),
                    "requested_voltage_mv": int(current_voltage),
                    "hashrate_median_ghs": round(tuning_observation.median_hashrate_ghs, 6),
                    "hashrate_p10_ghs": round(tuning_observation.p10_hashrate_ghs, 6),
                    "hashrate_mad_ghs": round(tuning_observation.hashrate_mad_ghs, 6),
                    "power_w": round(float(avg_power), 6) if avg_power is not None else "",
                    "output_current_a": tuning_observation.output_current_a if tuning_observation.output_current_a is not None else "",
                    "output_current_p95_a": tuning_observation.output_current_p95_a if tuning_observation.output_current_p95_a is not None else "",
                    "output_current_max_a": tuning_observation.output_current_max_a if tuning_observation.output_current_max_a is not None else "",
                    "output_current_slope_a_per_min": tuning_observation.output_current_slope_a_per_min if tuning_observation.output_current_slope_a_per_min is not None else "",
                    "window_duration_seconds": tuning_observation.window_duration_seconds,
                    "window_kind": tuning_observation.window_kind,
                    "actual_frequency_mhz": round(tuning_observation.actual_frequency_mhz, 6),
                    "actual_voltage_mv": round(tuning_observation.actual_voltage_mv, 6),
                    "expected_hashrate_ghs": round(tuning_observation.expected_hashrate_ghs, 6) if tuning_observation.expected_hashrate_ghs is not None else "",
                    "hash_yield_per_mhz": round(tuning_observation.hash_yield_per_mhz, 9) if tuning_observation.hash_yield_per_mhz is not None else "",
                    "asic_temp_slope_c_per_min": round(tuning_observation.asic_temp_slope_c_per_min, 6) if tuning_observation.asic_temp_slope_c_per_min is not None else "",
                    "vr_temp_slope_c_per_min": round(tuning_observation.vr_temp_slope_c_per_min, 6) if tuning_observation.vr_temp_slope_c_per_min is not None else "",
                    "power_slope_w_per_min": round(tuning_observation.power_slope_w_per_min, 6) if tuning_observation.power_slope_w_per_min is not None else "",
                    "min_input_voltage_mv": round(tuning_observation.min_input_voltage_mv, 3) if tuning_observation.min_input_voltage_mv is not None else "",
                    "fan_rpm": round(tuning_observation.fan_rpm, 3) if tuning_observation.fan_rpm is not None else "",
                    "domain_spread_ratio": round(tuning_observation.domain_spread_ratio, 6) if tuning_observation.domain_spread_ratio is not None else "",
                    "domain_min_max_ratio": round(tuning_observation.domain_min_max_ratio, 6) if tuning_observation.domain_min_max_ratio is not None else "",
                    "domain_min_median_ratio": round(tuning_observation.domain_min_median_ratio, 6) if tuning_observation.domain_min_median_ratio is not None else "",
                    "domain_hashrates_ghs": json.dumps(
                        list(tuning_observation.domain_hashrates_ghs),
                        separators=(",", ":"),
                    ) if tuning_observation.domain_hashrates_ghs is not None else "",
                    "domain_p10_hashrates_ghs": json.dumps(
                        list(tuning_observation.domain_p10_hashrates_ghs),
                        separators=(",", ":"),
                    ) if tuning_observation.domain_p10_hashrates_ghs is not None else "",
                    "domain_near_zero_ratios": json.dumps(
                        list(tuning_observation.domain_near_zero_ratios),
                        separators=(",", ":"),
                    ) if tuning_observation.domain_near_zero_ratios is not None else "",
                    "collapsed_domain_indexes": json.dumps(
                        list(tuning_observation.collapsed_domain_indexes),
                        separators=(",", ":"),
                    ),
                    "accepted_delta": tuning_observation.accepted_delta if tuning_observation.accepted_delta is not None else "",
                    "rejected_delta": tuning_observation.rejected_delta if tuning_observation.rejected_delta is not None else "",
                    "optimizer_phase": controller_status["phase"],
                    "optimizer_role": controller_status["role"],
                    "timing_margin_phase": timing_margin.status()["phase"],
                    "environment_bucket": controller_status["environment_bucket"],
                    "weather_valid_ratio": round(tuning_observation.weather_valid_ratio, 6) if tuning_observation.weather_valid_ratio is not None else "",
                    "outdoor_temperature_c": round(tuning_observation.outdoor_temperature_c, 3) if tuning_observation.outdoor_temperature_c is not None else "",
                    "outdoor_humidity_pct": round(tuning_observation.outdoor_humidity_pct, 3) if tuning_observation.outdoor_humidity_pct is not None else "",
                    "outdoor_dew_point_c": round(tuning_observation.outdoor_dew_point_c, 3) if tuning_observation.outdoor_dew_point_c is not None else "",
                    "outdoor_apparent_temperature_c": round(tuning_observation.outdoor_apparent_temperature_c, 3) if tuning_observation.outdoor_apparent_temperature_c is not None else "",
                    "outdoor_temperature_slope_c_per_hour": round(tuning_observation.outdoor_temperature_slope_c_per_hour, 6) if tuning_observation.outdoor_temperature_slope_c_per_hour is not None else "",
                    "asic_outdoor_delta_c": round(tuning_observation.asic_outdoor_delta_c, 3) if tuning_observation.asic_outdoor_delta_c is not None else "",
                    "vr_outdoor_delta_c": round(tuning_observation.vr_outdoor_delta_c, 3) if tuning_observation.vr_outdoor_delta_c is not None else "",
                    "cloud_cover_pct": round(float(stats["avg_cloud_cover_pct"]), 3) if stats.get("avg_cloud_cover_pct") is not None else "",
                    "shortwave_radiation_w_m2": round(float(stats["avg_shortwave_radiation_w_m2"]), 3) if stats.get("avg_shortwave_radiation_w_m2") is not None else "",
                    "wind_speed_kmh": round(float(stats["avg_wind_speed_kmh"]), 3) if stats.get("avg_wind_speed_kmh") is not None else "",
                }
            metrics_written = (
                run_logger.record_csv(csv_path, CSV_FIELDS, metrics_row)
                if run_logger is not None
                else _append_metrics_to_csv(csv_path, metrics_row)
            )
            if not metrics_written:
                _event(
                    "legacy_metrics_write_failed",
                    {"file": os.path.basename(csv_path)},
                    window_id=window_id or None,
                    trial_id=active_trial_id,
                )

            hardening_observation = hardened_registry.observe(
                OperatingPoint(
                    int(current_frequency), int(current_voltage)
                ),
                tuning_observation,
                window_seconds=refresh_interval,
                session_id=(
                    run_logger.session_id if run_logger is not None else ""
                ),
                window_id=window_id,
                environment_bucket=controller_status.get(
                    "environment_bucket", ""
                ),
                max_asic_temp_c=max_temp,
                max_vr_temp_c=(
                    max_vr_temp
                    if max_vr_temp is not None
                    and math.isfinite(float(max_vr_temp))
                    else None
                ),
                max_power_w=max_watts,
                max_error_pct=(
                    _coerce_float(
                        miner_cfg.get(
                            "max_error_pct", DEFAULT_MAX_ERROR_PCT
                        )
                    )
                    or DEFAULT_MAX_ERROR_PCT
                ),
                min_input_voltage_mv=(
                    recovery_tracker.policy.min_input_voltage_mv
                ),
                now=now,
            )
            _event(
                "hardened_profile_evidence",
                {
                    "eligible": hardening_observation.get("eligible"),
                    "eligibility_reasons": hardening_observation.get(
                        "reasons", []
                    ),
                    "profile": hardening_observation.get("profile"),
                    "persisted": hardening_observation.get("persisted"),
                },
                window_id=window_id or None,
            )
            hardened_current = hardening_observation.get("profile") or {}
            if hypertune_mode == "active" and load_retreat:
                # A collapsed domain can never pass the clearance gates. Keep
                # recovery live without using a voltage trial under pressure.
                step = min(25, max(frequency_step, recovery_tracker.policy.derate_step_mhz))
                lower = max(safety_min_frequency, current_frequency - step)
                if lower < current_frequency:
                    reason = f"load recovery: {load_retreat}"
                    timing_margin.abort_for_safety(reason, now=now)
                    timing_margin.require_reduction(
                        OperatingPoint(int(lower), int(current_voltage)), reference=last_setting_info,
                    )
                    rollback_retry = RollbackRetry()
                    load_guard.contain(now, reason)
                    hardened_registry.note_interruption(
                        tuning_observation.point, reason, fail_pending_tests=True, now=now,
                    )
                    log_callback(f"{bitaxe_ip} -> {reason}. Reducing frequency to {lower}MHz.", "warning")
                elif not load_guard.floor_alerted:
                    load_guard.floor_alerted = True
                    reason = f"{bitaxe_ip} -> {load_retreat} at the safety floor. Inspect the miner and cooling."
                    log_callback(reason, "error")
                    send_alert(config, "load_recovery_floor", reason, "error", log_callback)
                _publish_controller_state()
                _reset_observation()
                _rest()
                continue
            if (hypertune_mode == "active" and startup_soak_complete
                    and active_commission_authorized and now >= recovery_tracker.cooldown_until
                    and (load_guard.reason or (current_assessment and current_assessment.pressure))):
                _interrupt_comparison("Load warning during comparison")
                # A transient warning is not a crash. Do not turn a single
                # last-sample current spike into a return to the startup clock.
                log_callback(
                    f"{bitaxe_ip} -> Holding after {load_guard.reason or 'regulator current warning'}. "
                    f"Clear windows: {load_guard.clear_windows}/2, minimum wait "
                    f"{max(0, math.ceil(load_guard.hold_until - now))}s.", "warning",
                )
                _reset_observation()
                _rest()
                continue
            # Timing diagnostics consume invalid windows before the optimizer
            # sees them. Never carry a prior win or pending retest across one.
            if not tuning_observation.valid and _interrupt_comparison("Incomplete trial telemetry"):
                _reset_observation()
                _rest()
                continue
            hardened_accreditation = (
                hardened_current.get("accreditation") or {}
            )
            hardened_qualifications = (
                hardened_current.get("optimizer_qualifications") or {}
            )
            if (
                hypertune_mode == "active"
                and controller is optimizer
                and optimizer.phase == TunePhase.BASELINE
                and optimizer.policy.maximum_soak_enabled
                and timing_margin.active_trial is None
                and timing_margin.derating is None
                and can_optimize_now
                and hardening_observation.get("eligible")
                and hardened_accreditation.get("optimizer_current")
                and _hardened_maximum_resumable(
                    hardened_qualifications.get("maximum"), config, gamma602=optimizer.gamma602_search
                )
            ):
                resumed = optimizer.resume_hardened_maximum(
                    tuning_observation,
                    reason=(
                        "the durable hardening registry contains a current "
                        "maximum qualification for this exact point"
                    ),
                )
                _event(
                    "maximum_soak_resumed" if optimizer.phase == TunePhase.MAXIMUM_SOAK
                    else "maximum_soak_resume_denied",
                    {
                        "point": tuning_observation.point.as_dict(),
                        "reason": resumed.reason,
                        "qualification": hardened_qualifications["maximum"],
                        "accreditation": hardened_accreditation,
                    },
                    window_id=window_id or None,
                )

            # Log ONLY the averaged observation (one line per observation window)
            jth_text = f"{avg_j_per_th:.2f} J/TH" if isinstance(avg_j_per_th, (int, float)) and avg_j_per_th is not None else "N/A"
            err_text = f"{err_pct_win:.3f}%" if isinstance(err_pct_win, (int, float)) and err_pct_win is not None else "N/A"
            outdoor_text = (
                f"{tuning_observation.outdoor_temperature_c:.1f}°C/"
                f"{tuning_observation.outdoor_humidity_pct:.0f}%RH"
                if tuning_observation.outdoor_temperature_c is not None
                and tuning_observation.outdoor_humidity_pct is not None
                else "N/A"
            )

            log_callback(
                f"{bitaxe_ip} -> Observation ({int(refresh_interval)}s, {required_samples} samples): "
                f"AvgFreq {avg_frequency:.0f}MHz | AvgVolt {avg_voltage:.0f}mV | "
                f"AvgTemp {avg_temp:.2f}°C | AvgVR {avg_vr_temp:.2f}°C | "
                f"AvgHash {avg_hash_rate:.0f}/{target_hashrate:.0f} GH/s | "
                f"AvgPower {avg_power:.2f}W | AvgEff {jth_text} | AvgErr {err_text} | "
                + (f"Peak IOUT {window_peak_a:.2f}A | " if window_peak_a is not None else "")
                + f"Outdoor {outdoor_text}",
                "info"
            )

            restart_test_ready, restart_test_reason = (
                hardened_registry.should_start_restart_test(
                    OperatingPoint(
                        int(current_frequency), int(current_voltage)
                    ),
                    now=now,
                )
            )
            restart_restore_state = hardened_registry.restore_request()
            if (
                restart_test_ready
                and hardening_observation.get("eligible")
                and hypertune_mode == "active"
                and controller is optimizer
                and timing_margin.active_trial is None
                and timing_margin.derating is None
                and optimizer.phase
                in {TunePhase.MAXIMUM_SOAK, TunePhase.HOLD}
                and can_optimize_now
                and pending_setting_verification is None
                and (
                    not isinstance(restart_restore_state, dict)
                    or restart_restore_state.get("status")
                    in {
                        "waiting_for_candidate",
                        "completed",
                        "cancelled",
                    }
                )
            ):
                restart_test_id = hardened_registry.begin_restart_test(
                    OperatingPoint(
                        int(current_frequency), int(current_voltage)
                    ),
                    source="automatic_hardening",
                    telemetry=safe_telemetry_snapshot(info),
                    environment=current_environment,
                    session_id=(
                        run_logger.session_id if run_logger is not None else ""
                    ),
                    now=now,
                )
                restart_message = _restart_logged(
                    True,
                    "hardened_profile_test",
                    restart_test_reason,
                )
                restart_started = "Error" not in restart_message
                _event(
                    "hardened_profile_restart_test_started"
                    if restart_started
                    else "hardened_profile_restart_test_failed_to_start",
                    {
                        "test_id": restart_test_id,
                        "point": {
                            "frequency_mhz": int(current_frequency),
                            "voltage_mv": int(current_voltage),
                        },
                        "reason": restart_test_reason,
                        "detail": str(restart_message).replace(
                            bitaxe_ip, "<miner>"
                        ),
                    },
                    window_id=window_id or None,
                )
                if restart_started:
                    log_callback(
                        f"{bitaxe_ip} -> Hardened-profile planned restart test "
                        f"{restart_test_id} started at {current_frequency}MHz/"
                        f"{current_voltage}mV. The profile will only receive "
                        f"credit after the miner reconnects at the same settings "
                        f"and completes a "
                        f"{hardened_registry.policy.post_restart_soak_seconds:.0f}s "
                        "healthy soak.",
                        "warning",
                    )
                    _reset_observation()
                    window_hashrate_history.clear()
                    _rest()
                    continue
                hardened_registry.fail_restart_test(
                    OperatingPoint(
                        int(current_frequency), int(current_voltage)
                    ),
                    "restart API request failed",
                    details={"detail": restart_message},
                    now=now,
                )
                log_callback(restart_message, "error")

            # ---- Legacy flatline recovery ----
            # Fault-aware recovery supersedes this historical-profile strategy. It
            # remains available only when crash_recovery_enabled is explicitly off.
            # Staged recovery (autotuning continues; no automatic stop):
            #   1) Pick best-known settings from log (highest hashrate, then best efficiency),
            #      reduce frequency by 25 MHz, reboot, and wait up to 60 seconds for hashing to resume.
            #   2) If still not recovered: reduce frequency by another 25 MHz AND reduce voltage by 10 mV,
            #      reboot, and wait up to 60 seconds.
            #   3) If still flatlined: pick a profile roughly 10% below the best hashrate with best efficiency,
            #      apply + reboot, and continue autotuning.
            if (flatline_enabled and not recovery_tracker.policy.enabled
                    and observation_window_kind == "qualification"):
                window_hashrate_history.append(float(avg_hash_rate))
                if len(window_hashrate_history) > flatline_repeat_count:
                    window_hashrate_history.pop(0)

                if len(window_hashrate_history) == flatline_repeat_count:
                    # Treat as flatline if the window-average hashrate is effectively unchanged
                    if (max(window_hashrate_history) - min(window_hashrate_history)) <= 1.0:
                        at_max = (current_frequency >= max_freq) or (current_voltage >= max_volt)
                        if at_max:
                            logs_dir = config.get("logs_dir", DEFAULT_LOGS_DIR) or DEFAULT_LOGS_DIR
                            existing_csv = _find_metrics_csv_for_mac(runtime_mac, logs_dir=logs_dir)

                            # Recovery threshold scaled to this miner (half its
                            # target hashrate) instead of a fixed 1000 GH/s that
                            # smaller ASICs can never reach.
                            try:
                                recovery_min_hash = 0.5 * float(target_hashrate) if (target_hashrate and float(target_hashrate) > 0) else 1000.0
                            except (TypeError, ValueError):
                                recovery_min_hash = 1000.0

                            def _apply_and_reboot(freq_mhz: int, volt_mv: int, label: str):
                                nonlocal current_frequency, current_voltage, last_setting_change_time
                                nonlocal peak_hash_rate, undervolt_mode, undervolt_target_hash
                                nonlocal error_recovery_mode, error_recovery_target, freq_increase_consecutive_sets
                                log_callback(
                                    f"{bitaxe_ip} -> {label}: applying {freq_mhz} MHz / {volt_mv} mV and rebooting.",
                                    "error",
                                )
                                applied_ok, applied_msg = _apply_settings_logged(
                                    int(volt_mv),
                                    int(freq_mhz),
                                    "legacy_flatline_recovery",
                                    label,
                                )
                                log_callback(applied_msg, "info" if applied_ok else "error")
                                if not applied_ok:
                                    return False
                                current_voltage, current_frequency = int(volt_mv), int(freq_mhz)
                                last_setting_change_time = time.time()
                                _reset_observation()
                                window_hashrate_history.clear()
                                # The reboot invalidates all accumulated recovery state.
                                peak_hash_rate = 0.0
                                undervolt_mode = False
                                undervolt_target_hash = None
                                error_recovery_mode = False
                                error_recovery_target = None
                                freq_increase_consecutive_sets = 0
                                optimizer.reset(
                                    OperatingPoint(
                                        int(current_frequency), int(current_voltage)
                                    ),
                                    "legacy flatline recovery changed the operating profile",
                                    preserve_profiles=False,
                                )
                                restart_msg = _restart_logged(
                                    True,
                                    "legacy_flatline_recovery",
                                    label,
                                )
                                restart_ok = "Error" not in restart_msg
                                log_callback(restart_msg, "warning" if restart_ok else "error")
                                return restart_ok

                            # If we don't have a logfile, fall back to original start settings (but keep autotuning on)
                            if not existing_csv or not os.path.exists(existing_csv):
                                recovery_started = _apply_and_reboot(
                                    int(original_start_frequency),
                                    int(original_start_voltage),
                                    f"Flatline detected at max settings but no logfile found. Using default start settings {original_start_frequency}MHz / {original_start_voltage}mV",
                                )
                                if recovery_started:
                                    _wait_for_hashrate_recovery(
                                    bitaxe_ip,
                                    wait_seconds=60,
                                    min_hashrate_ghs=recovery_min_hash,
                                    stop_event=stop_event,
                                    recovery_frequency=current_frequency,
                                    recovery_voltage=current_voltage,
                                    policy=recovery_policy,
                                    output_current_policy=current_policy,
                                    )
                                _rest()
                                continue

                            # Best-known profile (highest hashrate, then best efficiency)
                            best = _select_best_settings_from_metrics_csv(
                                existing_csv,
                                goal="best_hashrate",
                                min_freq=min_freq,
                                max_freq=max_freq,
                                min_volt=min_volt,
                                max_volt=max_volt,
                                max_temp=max_temp,
                                max_watts=max_watts,
                                max_vr_temp=max_vr_temp,
                                max_error_pct=miner_cfg.get(
                                    "max_error_pct", DEFAULT_MAX_ERROR_PCT
                                ),
                            )
                            if not best:
                                recovery_started = _apply_and_reboot(
                                    int(original_start_frequency),
                                    int(original_start_voltage),
                                    f"Flatline detected at max settings but logfile had no usable rows. Using default start settings {original_start_frequency}MHz / {original_start_voltage}mV",
                                )
                                if recovery_started:
                                    _wait_for_hashrate_recovery(
                                    bitaxe_ip,
                                    wait_seconds=60,
                                    min_hashrate_ghs=recovery_min_hash,
                                    stop_event=stop_event,
                                    recovery_frequency=current_frequency,
                                    recovery_voltage=current_voltage,
                                    policy=recovery_policy,
                                    output_current_policy=current_policy,
                                    )
                                _rest()
                                continue

                            base_freq = int(best["frequency_mhz"])
                            base_volt = int(best["voltage_mv"])
                            base_hash = float(best.get("hashrate_ghs", 0.0) or 0.0)

                            # Attempt 1: best -25 MHz, same voltage
                            freq1 = max(int(min_freq), base_freq - 25)
                            volt1 = base_volt
                            if not _apply_and_reboot(
                                freq1,
                                volt1,
                                f"Flatline recovery attempt 1 (best {base_freq}MHz/{base_volt}mV -> {freq1}MHz/{volt1}mV)",
                            ):
                                _rest()
                                continue

                            if _wait_for_hashrate_recovery(
                                bitaxe_ip,
                                wait_seconds=60,
                                min_hashrate_ghs=recovery_min_hash,
                                stop_event=stop_event,
                                recovery_frequency=current_frequency,
                                recovery_voltage=current_voltage,
                                policy=recovery_policy,
                                output_current_policy=current_policy,
                            )[0]:
                                log_callback(f"{bitaxe_ip} -> Flatline recovery attempt 1 succeeded. Continuing autotuning.", "warning")
                                _rest()
                                continue

                            # Respect a stop request between reboot attempts
                            if stop_event.is_set():
                                continue

                            # Attempt 2: -25 MHz again and -10 mV
                            freq2 = max(int(min_freq), freq1 - 25)
                            volt2 = max(int(min_volt), volt1 - 10)
                            if not _apply_and_reboot(
                                freq2,
                                volt2,
                                f"Flatline recovery attempt 2 ({freq2}MHz/{volt2}mV)",
                            ):
                                _rest()
                                continue

                            if _wait_for_hashrate_recovery(
                                bitaxe_ip,
                                wait_seconds=60,
                                min_hashrate_ghs=recovery_min_hash,
                                stop_event=stop_event,
                                recovery_frequency=current_frequency,
                                recovery_voltage=current_voltage,
                                policy=recovery_policy,
                                output_current_policy=current_policy,
                            )[0]:
                                log_callback(f"{bitaxe_ip} -> Flatline recovery attempt 2 succeeded. Continuing autotuning.", "warning")
                                _rest()
                                continue

                            # Respect a stop request between reboot attempts
                            if stop_event.is_set():
                                continue

                            # Attempt 3: choose ~10% below best hashrate with best efficiency
                            safer = None
                            target_hash = None
                            if base_hash > 0:
                                target_hash = base_hash * 0.90
                                safer = _select_settings_near_target_hashrate_from_metrics_csv(
                                    existing_csv,
                                    target_hashrate_ghs=target_hash,
                                    tolerance_pct=3.0,
                                    min_freq=min_freq,
                                    max_freq=max_freq,
                                    min_volt=min_volt,
                                    max_volt=max_volt,
                                    max_temp=max_temp,
                                    max_watts=max_watts,
                                    max_vr_temp=max_vr_temp,
                                    max_error_pct=miner_cfg.get(
                                        "max_error_pct", DEFAULT_MAX_ERROR_PCT
                                    ),
                                )

                            if safer:
                                sf = int(safer["frequency_mhz"])
                                sv = int(safer["voltage_mv"])
                                recovery_started = _apply_and_reboot(
                                    sf,
                                    sv,
                                    f"Flatline persists after attempt 2. Applying safer profile (~10% below best, target ~{target_hash:.0f} GH/s) {sf}MHz/{sv}mV",
                                )
                                if recovery_started:
                                    _wait_for_hashrate_recovery(
                                        bitaxe_ip,
                                        wait_seconds=60,
                                        min_hashrate_ghs=recovery_min_hash,
                                        stop_event=stop_event,
                                        recovery_frequency=current_frequency,
                                        recovery_voltage=current_voltage,
                                        policy=recovery_policy,
                                        output_current_policy=current_policy,
                                    )
                            else:
                                log_callback(
                                    f"{bitaxe_ip} -> Flatline persists after attempt 2, but no suitable ~10% lower profile found in logfile. "
                                    f"Continuing autotuning at {current_frequency}MHz / {current_voltage}mV.",
                                    "error",
                                )

                            _rest()
                            continue

            # Domain-aware timing-margin diagnosis owns error/domain/yield
            # recovery in Active mode.  It is deliberately evaluated before the
            # legacy frequency-first ladder so a domain which disappears and
            # stops contributing errors cannot masquerade as a healthy recovery.
            timing_policy_active = bool(
                timing_margin.policy.enabled and hypertune_mode == "active"
            )
            retreat_frequency = None
            if (timing_policy_active and can_optimize_now and optimizer.sustained_search and history.silicon
                    and timing_margin.derating and not timing_margin.pending_rollback and not tier_list
                    and current_frequency <= effective_max_frequency and not load_guard.reason):
                retreat_frequency = history.silicon.recent_retreat(
                    history.db, history.context, now, tuning_observation,
                )
            timing_decision = timing_margin.observe(
                tuning_observation,
                active_mode=(hypertune_mode == "active"),
                can_adjust=can_optimize_now,
                now=now,
                window_seconds=tuning_observation.window_duration_seconds,
                retreat_frequency=retreat_frequency,
            )
            optimizer.learned_voltage_floors = tuple(timing_margin.learned_floor_entries()) if timing_policy_active else ()
            optimizer.verified_voltage_floors = (
                tuple(timing_margin.learned_floor_entries(verified_only=True))
                if timing_policy_active and optimizer.sustained_search else ()
            )
            if observation_window_kind != "qualification" and not timing_decision.handled:
                timing_decision = TimingMarginDecision(
                    handled=True, action="hold", point=None,
                    reason="Diagnostic evidence cannot authorize ordinary optimization; collecting a qualification window.",
                )
            _event(
                "timing_margin_decision",
                timing_decision.as_dict(),
                window_id=window_id or None,
                trial_id=timing_decision.details.get("trial_id"),
            )

            # ---- Error-rate based recovery (legacy fallback) ----
            try:
                max_error_pct = float(miner_cfg.get("max_error_pct", DEFAULT_MAX_ERROR_PCT))
            except (TypeError, ValueError):
                max_error_pct = DEFAULT_MAX_ERROR_PCT
            if not max_error_pct or max_error_pct <= 0:
                max_error_pct = DEFAULT_MAX_ERROR_PCT

            # Enter error-recovery mode if average error exceeds the configured maximum.
            if (
                not timing_policy_active
                and err_pct_win is not None
                and (not error_recovery_mode)
                and err_pct_win > max_error_pct
            ):
                error_recovery_mode = True
                error_recovery_target = max_error_pct / 2.0
                error_recovery_frequency_steps = 0
                # Prioritize stability; clear other recovery modes/counters.
                undervolt_mode = False
                undervolt_target_hash = None
                freq_increase_consecutive_sets = 0
                log_callback(
                    f"{bitaxe_ip} -> AvgErr {err_pct_win:.3f}% > MaxErr {max_error_pct:.3f}%. Entering error-recovery mode (target <= {error_recovery_target:.3f}%).",
                    "warning",
                )

            # Exit error-recovery mode once average error is at/below the target.
            if (
                error_recovery_mode
                and err_pct_win is not None
                and error_recovery_target is not None
                and err_pct_win <= error_recovery_target
            ):
                log_callback(
                    f"{bitaxe_ip} -> AvgErr {err_pct_win:.3f}% <= target {error_recovery_target:.3f}%. Exiting error-recovery mode.",
                    "info",
                )
                error_recovery_mode = False
                error_recovery_target = None
                error_recovery_frequency_steps = 0

            window_status.update(error_recovery=error_recovery_mode,
                                 error_target_pct=error_recovery_target)
            if error_recovery_mode and commissioner is not None and controller is commissioner:
                commissioner.pause_for_errors(err_pct_win, error_recovery_target)
            _publish_controller_state()
            # ---- Hashrate drop / domain imbalance detection ----
            # 1) After N consecutive sample sets where we increased frequency, if average hashrate drops by
            #    more than the configured percent, enter voltage-recovery mode.
            # 2) Additional trigger: min(domain) < 50% of max(domain)
            #    (based on observation-window averages; relative so it works on any ASIC size).

            try:
                drop_pct = float(config.get("hashrate_drop_threshold_pct", 1.0))
            except (TypeError, ValueError):
                drop_pct = 1.0
            drop_pct = max(0.0, drop_pct)

            try:
                drop_sets_required = int(config.get("hashrate_drop_consecutive_sample_sets", 5) or 5)
            except (TypeError, ValueError):
                drop_sets_required = 5
            drop_sets_required = max(1, drop_sets_required)

            domains_undervolt = False
            if isinstance(avg_domains, list) and avg_domains:
                valid = [d for d in avg_domains if isinstance(d, (int, float)) and d is not None]
                if valid:
                    dmax = max(valid)
                    dmin = min(valid)
                    if dmax > 0 and dmin < (0.5 * dmax):
                        domains_undervolt = True

            if (
                can_optimize_now
                and (not optimizer.policy.enabled)
                and (not undervolt_mode)
                and (not error_recovery_mode)
                and peak_hash_rate > 0
            ):
                dropped = avg_hash_rate < (peak_hash_rate * (1.0 - (drop_pct / 100.0)))
                should_trigger = domains_undervolt or (
                    freq_increase_consecutive_sets >= drop_sets_required and dropped
                )
                if should_trigger:
                    undervolt_mode = True
                    undervolt_target_hash = peak_hash_rate
                    reason = "domain imbalance" if domains_undervolt else "hashrate drop"
                    log_callback(
                        f"{bitaxe_ip} -> Stability margin degraded ({reason}): avg hashrate "
                        f"{avg_hash_rate:.0f} GH/s below peak {peak_hash_rate:.0f} GH/s. "
                        f"Entering frequency-first recovery (target {undervolt_target_hash:.0f} GH/s).",
                        "warning",
                    )
                    # Reset counters when entering recovery
                    freq_increase_consecutive_sets = 0

            # ---- Decide next adjustment (based on observation averages) ----
            active_bridge_frontier = (
                timing_margin.active_bridge_frontier(tuning_observation)
                if hypertune_mode == "active"
                else None
            )
            if (hypertune_mode == "active" and controller is optimizer and can_optimize_now
                    and not error_recovery_mode
                    and _reopen_bridge_frontier(optimizer, timing_margin, tuning_observation, min_freq, now)):
                active_bridge_frontier = None
                log_callback(f"{bitaxe_ip} -> {optimizer.last_reason}. The earlier failures have cooled down.",
                             "info")
            if (park_check and hypertune_mode == "active" and can_optimize_now and controller is optimizer
                    and optimizer.sustained_search and not optimizer.maintenance
                    and optimizer.role == TrialRole.CHAMPION):
                left = history.parked_from(
                    now, tuning_observation.point, _coerce_float(info.get("uptimeSeconds")), limits)
                park_check = history.park_waiting  # An unanswered warm-room warning may hide a faster one.
                if left and (not optimizer.eased_from
                             or left.frequency_mhz > optimizer.eased_from.frequency_mhz):
                    optimizer.eased_from = left
                    log_callback(f"{bitaxe_ip} -> Update finished. Returning toward the tested "
                                 f"{left.frequency_mhz}MHz/{left.voltage_mv}mV in checked steps.", "info")
            if (
                controller is optimizer
                and optimizer.phase == TunePhase.MAXIMUM_SOAK
            ):
                accreditation = (
                    (
                        hardening_observation.get("profile") or {}
                    ).get("accreditation", {})
                    if isinstance(hardening_observation, dict)
                    else {}
                )
                soak_ready = bool(accreditation.get("soak_ready"))
                restart_ready = bool(accreditation.get("restart_ready"))
                release_ready = (
                    restart_ready
                    if optimizer.policy.maximum_soak_require_restart_qualification
                    else soak_ready
                )
                if release_ready:
                    release_reason = (
                        "hardened maximum completed soak and restart qualification"
                        if restart_ready
                        else "hardened maximum completed soak qualification"
                    )
                    optimizer.release_maximum_soak(release_reason)
                    _event(
                        "maximum_soak_released",
                        {
                            "point": {
                                "frequency_mhz": int(current_frequency),
                                "voltage_mv": int(current_voltage),
                            },
                            "reason": release_reason,
                            "accreditation": accreditation,
                            "next_phase": optimizer.phase.value,
                        },
                        window_id=window_id or None,
                    )
            new_voltage, new_frequency = current_voltage, current_frequency
            decision_note = None
            optimizer_managed_change = False
            timing_managed_change = False
            hardened_restore_managed_change = False
            maintenance_park = False
            optimizer_decision = None
            pending_restart_verification = (
                (
                    hardening_observation.get("profile") or {}
                ).get("restart_tests", {}).get("pending")
            )
            restore_request_state = hardened_registry.restore_request()
            hardened_restore_target = None
            route_plan = None
            clean_target = None
            if (routes.request_id or clean_climb.test_id) and controller is optimizer:
                route_ready = bool(
                    hypertune_mode == "active" and can_optimize_now and preflight["eligible"]
                    and not (error_recovery_mode or pending_setting_verification or pending_restart_verification
                             or timing_decision.handled or timing_margin.active_trial or timing_margin.derating
                             or timing_margin.pending_rollback or load_guard.reason or cooling_monitor.warning
                             or tier_list or optimizer.maintenance or recovery_tracker.hold)
                    and (tuning_observation.sample_count or 0) >= 35
                    and (tuning_observation.window_duration_seconds or 0) >= 175
                    and (tuning_observation.accepted_delta or 0) > 0 and tuning_observation.rejected_delta == 0
                    and (tuning_observation.expected_yield_ratio or 0) >= .95
                    and tuning_observation.error_pct is not None
                    and 0 <= tuning_observation.error_pct <= configured_max_error_pct * .5
                    and (tuning_observation.domain_min_max_ratio or 0) >= .8
                    and not tuning_observation.collapsed_domain_indexes
                    and window_peak_w and 0 < window_peak_w < window_status["trial_power_limit_w"]
                    and _setting_matches(info, current_frequency, current_voltage, measured=True)
                    and timing_margin.resume_allowed(tuning_observation.point, now))
                if clean_climb.test_id and not pending_restart_verification:
                    clean_target = clean_climb.observe(tuning_observation, hardening_observation,
                        registry=hardened_registry, ready=route_ready and not routes.request_id
                        and not (user_target is not None and 0 < user_target <= avg_hash_rate),
                        outdoor=_coerce_float(current_environment.get("temperature_c")) if current_environment.get("valid") else None,
                        cap=effective_max_frequency, max_mv=max_volt, now=now, minimum=(min_freq, min_volt))
                route_step = adaptive_frequency_step
                if current_policy and not high_duty and current_frequency < min_freq and route_ready:
                    route_step = measured_step(tuning_observation, fine=adaptive_frequency_step,
                        coarse=min(optimizer.policy.coarse_frequency_step_mhz,
                                   _coerce_int(config.get("hypertune_bridge_frequency_step_mhz")) or frequency_step),
                        current_policy=current_policy, max_temp=max_temp, max_vr_temp=max_vr_temp,
                        max_power=max_watts, max_error_pct=configured_max_error_pct,
                        adaptive_thermal=optimizer.sustained_search, forecast=optimizer.current_forecast)
                route_plan = routes.window(now, info, tuning_observation, restore_request_state,
                    ready=route_ready, registry=hardened_registry, tracker=recovery_tracker, timing=timing_margin,
                    settings=config, step_mhz=route_step, step_mv=adaptive_voltage_step, max_mv=max_volt,
                    trial_w=window_status["trial_power_limit_w"],
                    outdoor=_coerce_float(current_environment.get("temperature_c")) if current_environment.get("valid") else None,
                    cap=effective_max_frequency, forecast=optimizer.current_forecast,
                    confirmed_anchor=history.streak >= 3 and optimizer.champion == tuning_observation.point)
                _publish_controller_state()
            if pending_restore_id and (restore_request_state or {}).get("request_id") == pending_restore_id:
                if restore_request_state["status"] == "cancelled":
                    pending_restore_id = None
                elif restore_request_state["status"] == "completed":
                    pending_restore_id = None
                    if (controller is optimizer and can_optimize_now and preflight["eligible"]
                            and hardening_observation.get("eligible") and not timing_decision.handled
                            and not (pending_setting_verification or error_recovery_mode or load_guard.reason)
                            and (restore_request_state.get("target") or {}).get("point") == tuning_observation.point.as_dict()
                            and _setting_matches(info, current_frequency, current_voltage, measured=True)):
                        optimizer.reset(tuning_observation.point, "Verified recovery. Starting a fresh baseline.",
                                        preserve_profiles=False)
                        if not config.get("hypertune_recovery_resume_tuning", True):
                            optimizer.maintenance = True
            if (
                hypertune_mode == "active"
                and can_optimize_now
                and isinstance(restore_request_state, dict)
                and restore_request_state.get("status")
                not in {"completed", "cancelled"}
            ):
                previous_restore_target = restore_request_state.get("target")
                hardened_restore_target = (
                    hardened_registry.choose_restore_target(
                        preferred_point=routes.target.as_dict() if routes.target else None,
                        outdoor_temperature_c=_coerce_float(
                            current_environment.get("temperature_c")
                        ),
                        runtime_max_frequency_mhz=int(
                            effective_max_frequency
                        ),
                        max_voltage_mv=int(max_volt),
                        now=now,
                    )
                )
                if (
                    hardened_restore_target is not None
                    and not previous_restore_target
                ):
                    _event(
                        "hardened_profile_restore_target_selected",
                        hardened_restore_target,
                        window_id=window_id or None,
                    )
                    log_callback(
                        f"{bitaxe_ip} -> Selected hardened post-crash target "
                        f"{hardened_restore_target['point']['frequency_mhz']}MHz/"
                        f"{hardened_restore_target['point']['voltage_mv']}mV "
                        f"({hardened_restore_target.get('level')}). The miner "
                        "will approach it in guarded voltage/clock steps.",
                        "warning",
                    )
            # True when the undervolt-recovery ladder itself lowers frequency, so
            # the "reduced frequency -> exit undervolt mode" rule below doesn't
            # cancel the ladder after its first step.
            undervolt_freq_step = False

            # 1) Active-mode timing-margin diagnosis has already separated
            # instability evidence from hard voltage safety.  Its hold/change
            # decision supersedes legacy error and domain recovery for this
            # evidence window.
            if timing_decision.handled:
                decision_note = (
                    f"{bitaxe_ip} -> Timing margin "
                    f"[{timing_margin.phase.value}/{timing_decision.action}]: "
                    f"{timing_decision.reason}"
                )
                if timing_decision.point is not None:
                    new_frequency = timing_decision.point.frequency_mhz
                    new_voltage = timing_decision.point.voltage_mv
                    timing_managed_change = True
                error_recovery_mode = False
                error_recovery_target = None
                error_recovery_frequency_steps = 0
                undervolt_mode = False
                undervolt_target_hash = None

            # 2) Legacy fallback for configurations which explicitly disable the
            # domain-aware timing-margin controller.
            elif undervolt_mode and undervolt_target_hash is not None:
                if avg_hash_rate >= undervolt_target_hash:
                    undervolt_mode = False
                    undervolt_target_hash = None
                    decision_note = f"{bitaxe_ip} -> Hashrate recovered to peak. Exiting stability recovery."
                else:
                    if current_frequency > safety_min_frequency:
                        new_frequency = max(
                            safety_min_frequency,
                            current_frequency - frequency_step,
                        )
                        undervolt_freq_step = True
                        decision_note = (
                            f"{bitaxe_ip} -> Stability recovery: lowering frequency to "
                            f"{new_frequency}MHz while holding {new_voltage}mV "
                            f"(target {peak_hash_rate:.0f} GH/s)."
                        )
                    else:
                        decision_note = (
                            f"{bitaxe_ip} -> Stability recovery reached the safety floor "
                            f"{safety_min_frequency}MHz without recovering the prior peak. "
                            "Holding; no voltage increase is justified by this symptom alone."
                        )
                        undervolt_mode = False
                        undervolt_target_hash = None

            # 3) Normal tuning logic (only if no stability controller handled
            # the window).
            if (
                not stop_event.is_set()
                and (not undervolt_mode)
                and not timing_decision.handled
            ):
                # A cool plateau may support a longer clock step. No bridge
                # step can bypass a failed temperature forecast.
                bridge_limit = max(1, _coerce_int(config.get(
                    "hypertune_bridge_frequency_step_mhz")) or frequency_step)
                ramp_step = min(adaptive_frequency_step, bridge_limit)
                settled_tick = False
                if (hypertune_mode == "active" and current_frequency < min_freq
                        and can_optimize_now and not error_recovery_mode and not tier_list
                        and not high_duty and current_voltage >= min_volt
                        and effective_max_frequency >= max_freq
                        and timing_margin.bridge_clear(tuning_observation.point, bridge_limit, now)
                        and timing_margin.active_trial is None and timing_margin.derating is None):
                    cool_evidence = (not cooling_monitor.warning and not load_guard.reason
                                     and not timing_margin.pending_rollback)
                    ramp_step = measured_step(
                        tuning_observation, fine=ramp_step,
                        coarse=min(bridge_limit, optimizer.policy.coarse_frequency_step_mhz),
                        current_policy=current_policy, max_temp=max_temp, max_vr_temp=max_vr_temp,
                        max_power=max_watts, max_error_pct=configured_max_error_pct,
                        bridge_samples=samples_list if cool_evidence else (),
                        adaptive_thermal=optimizer.sustained_search and cool_evidence and preflight["eligible"],
                        forecast=optimizer.current_forecast,
                    )
                    ramp_step = optimizer.chip_step(tuning_observation.point, ramp_step)
                    settled_tick = (
                        not optimizer.sustained_search and cool_evidence
                        and ramp_step > adaptive_frequency_step
                        and tuning_observation.vr_temp_slope_c_per_min is not None
                        and tuning_observation.vr_temp_slope_c_per_min > 0.15
                    )
                if avg_power > hard_max_watts or avg_temp > max_temp or avg_vr_temp > max_vr_temp:
                    # Average limits exceeded -> step down
                    reason_text = _format_exceeded_safety(avg_power, avg_temp, avg_vr_temp, hard_max_watts, max_temp, max_vr_temp)
                    if tier_list:
                        lower_freq = _find_lower_tier_freq(current_frequency, tier_list)
                        if (
                            lower_freq is not None
                            and min_freq <= lower_freq < current_frequency
                        ):
                            new_frequency = lower_freq
                            tier_voltage = get_tier_voltage_for_freq(new_frequency, tier_list)
                            new_voltage = min(max_volt, max(min_volt, tier_voltage))
                            decision_note = f"{bitaxe_ip} -> Avg safety limits exceeded ({reason_text}). Dropping to tier: {new_frequency} MHz / {new_voltage} mV"
                        else:
                            if current_frequency > safety_min_frequency:
                                new_frequency = max(
                                    safety_min_frequency,
                                    current_frequency - frequency_step,
                                )
                            elif current_voltage > safety_min_voltage:
                                new_voltage = max(
                                    safety_min_voltage,
                                    current_voltage - voltage_step,
                                )
                            decision_note = (
                                f"{bitaxe_ip} -> Avg safety limits exceeded "
                                f"({reason_text}) at the minimum tuning tier. "
                                f"Derating below the tuning floor to "
                                f"{new_frequency} MHz / {new_voltage} mV."
                            )
                    else:
                        if current_frequency > safety_min_frequency:
                            new_frequency = max(
                                safety_min_frequency,
                                current_frequency - frequency_step,
                            )
                        elif current_voltage > safety_min_voltage:
                            new_voltage = max(
                                safety_min_voltage,
                                current_voltage - voltage_step,
                            )
                        decision_note = (
                            f"{bitaxe_ip} -> Avg safety limits exceeded ({reason_text}). "
                            f"Stepping down to {new_frequency} MHz / {new_voltage} mV "
                            "(frequency-first derating)."
                        )

                elif hypertune_mode == "observe" and not error_recovery_mode:
                    optimizer_decision = optimizer.observe_only(tuning_observation)
                    decision_note = (
                        f"{bitaxe_ip} -> Hypertune [observe/champion]: "
                        f"{optimizer_decision.reason}. No optimizer setting write is permitted."
                    )

                elif (
                    hypertune_mode == "commission"
                    and can_optimize_now
                    and not error_recovery_mode
                ):
                    optimizer_decision = commissioner.observe(
                        tuning_observation,
                        can_optimize=True,
                    )
                    decision_note = (
                        f"{bitaxe_ip} -> Hypertune commissioning "
                        f"[{optimizer_decision.phase.value}/"
                        f"{optimizer_decision.role.value}]: "
                        f"{optimizer_decision.reason}"
                    )
                    if optimizer_decision.point is not None:
                        new_frequency = optimizer_decision.point.frequency_mhz
                        new_voltage = optimizer_decision.point.voltage_mv
                        optimizer_managed_change = True

                elif (
                    hypertune_mode == "active"
                    and auto_recommission_pending
                    and not error_recovery_mode
                ):
                    requalification_wait_reason = None
                    requalification_remaining = 0
                    if not startup_soak_complete:
                        healthy_elapsed = (
                            now - startup_healthy_since
                            if startup_healthy_since is not None
                            else 0.0
                        )
                        requalification_remaining = max(
                            0,
                            int(
                                math.ceil(
                                    startup_soak_seconds - healthy_elapsed
                                )
                            ),
                        )
                        requalification_wait_reason = "healthy startup soak"
                    elif not recovery_tracker.can_optimize(now):
                        requalification_remaining = max(
                            0,
                            int(
                                math.ceil(
                                    recovery_tracker.cooldown_until - now
                                )
                            ),
                        )
                        requalification_wait_reason = "recovery cooldown"
                    elif now < auto_recommission_retry_at:
                        requalification_remaining = max(
                            0,
                            int(math.ceil(auto_recommission_retry_at - now)),
                        )
                        requalification_wait_reason = "retry backoff"
                    elif pending_setting_verification is not None:
                        requalification_wait_reason = (
                            "previous settings verification"
                        )

                    if requalification_wait_reason is not None:
                        decision_note = (
                            f"{bitaxe_ip} -> Automatic post-crash requalification "
                            f"is waiting for {requalification_wait_reason}"
                            + (
                                f" ({requalification_remaining}s remaining)."
                                if requalification_remaining > 0
                                else "."
                            )
                            + " Holding the verified safe recovery profile."
                        )
                    else:
                        safe_point = OperatingPoint(
                            int(recovery_frequency), int(recovery_voltage)
                        )
                        if (
                            int(current_frequency) != safe_point.frequency_mhz
                            or int(current_voltage) != safe_point.voltage_mv
                        ) and commissioner is None:
                            new_frequency = safe_point.frequency_mhz
                            new_voltage = safe_point.voltage_mv
                            decision_note = (
                                f"{bitaxe_ip} -> Automatic post-crash "
                                "requalification is returning to the exact safe "
                                f"origin {new_frequency}MHz/{new_voltage}mV before "
                                "starting a bounded reversible check."
                            )
                        else:
                            if commissioner is None:
                                auto_recommission_attempt += 1
                                commissioner = _new_commissioner(safe_point)
                                controller = commissioner
                                commission_receipt_saved = False
                                _publish_controller_state()
                            if (
                                auto_recommission_attempt_announced
                                != auto_recommission_attempt
                            ):
                                auto_recommission_attempt_announced = (
                                    auto_recommission_attempt
                                )
                                _event(
                                    "active_auto_recommission_started",
                                    {
                                        "attempt": auto_recommission_attempt,
                                        "origin": safe_point.as_dict(),
                                        "runtime_max_frequency_mhz": (
                                            recovery_tracker.runtime_max_frequency
                                        ),
                                    },
                                    window_id=window_id or None,
                                )
                                log_callback(
                                    f"{bitaxe_ip} -> Automatic post-crash safe "
                                    f"requalification attempt "
                                    f"{auto_recommission_attempt} started.",
                                    "warning",
                                )
                            optimizer_decision = commissioner.observe(
                                tuning_observation,
                                can_optimize=True,
                            )
                            decision_note = (
                                f"{bitaxe_ip} -> Automatic post-crash "
                                f"requalification "
                                f"[{optimizer_decision.phase.value}/"
                                f"{optimizer_decision.role.value}]: "
                                f"{optimizer_decision.reason}"
                            )
                            if optimizer_decision.point is not None:
                                new_frequency = (
                                    optimizer_decision.point.frequency_mhz
                                )
                                new_voltage = optimizer_decision.point.voltage_mv
                                optimizer_managed_change = True

                            automatic_status = commissioner.status()
                            if automatic_status.get("outcome") in {
                                "failed",
                                "inconclusive",
                            }:
                                retry_base = _coerce_int(
                                    config.get(
                                        "hypertune_auto_recommission_retry_seconds",
                                        1800,
                                    )
                                ) or 1800
                                retry_maximum = _coerce_int(
                                    config.get(
                                        "hypertune_auto_recommission_max_retry_seconds",
                                        21600,
                                    )
                                ) or 21600
                                retry_delay = _auto_recommission_retry_delay(
                                    auto_recommission_attempt,
                                    base_seconds=retry_base,
                                    maximum_seconds=retry_maximum,
                                )
                                auto_recommission_retry_at = now + retry_delay
                                auto_recommission_reason = str(
                                    automatic_status.get("last_reason")
                                    or "automatic requalification did not pass"
                                )
                                _event(
                                    "active_auto_recommission_retry_scheduled",
                                    {
                                        "attempt": auto_recommission_attempt,
                                        "outcome": automatic_status.get(
                                            "outcome"
                                        ),
                                        "reason": auto_recommission_reason,
                                        "retry_delay_seconds": retry_delay,
                                        "retry_at_epoch": (
                                            auto_recommission_retry_at
                                        ),
                                    },
                                    window_id=window_id or None,
                                )
                                decision_note += (
                                    f" Automatic retry scheduled in "
                                    f"{retry_delay}s; the safe profile remains "
                                    "authoritative."
                                )
                                commissioner = None
                                controller = optimizer
                                optimizer.reset(
                                    safe_point,
                                    "automatic post-crash requalification "
                                    "scheduled a bounded retry",
                                    preserve_profiles=False,
                                )
                                _publish_controller_state()

                elif not can_optimize_now:
                    if not startup_soak_complete:
                        healthy_elapsed = (
                            now - startup_healthy_since
                            if startup_healthy_since is not None
                            else 0.0
                        )
                        remaining = max(
                            0,
                            int(math.ceil(startup_soak_seconds - healthy_elapsed)),
                        )
                        lock_name = "safe startup soak"
                    elif not active_commission_authorized:
                        remaining = 0
                        lock_name = "manual Commission authorization"
                    else:
                        remaining = max(
                            0,
                            int(math.ceil(recovery_tracker.cooldown_until - now)),
                        )
                        lock_name = "recovery cooldown"
                    # A verified restart is deliberately followed by a quiet
                    # soak.  Do not immediately climb back toward the profile
                    # which just failed.
                    if (
                        current_frequency
                        != (
                            startup_hold_frequency
                            if not startup_soak_complete
                            else recovery_frequency
                        )
                        or current_voltage
                        != (
                            startup_hold_voltage
                            if not startup_soak_complete
                            else recovery_voltage
                        )
                    ):
                        if not startup_soak_complete:
                            new_frequency = startup_hold_frequency
                            new_voltage = startup_hold_voltage
                            hold_description = "commissioned startup anchor"
                        else:
                            new_frequency = recovery_frequency
                            new_voltage = recovery_voltage
                            hold_description = "safe recovery profile"
                        decision_note = (
                            f"{bitaxe_ip} -> {lock_name.capitalize()} is required. "
                            f"Returning to the {hold_description} "
                            f"{new_frequency}MHz/{new_voltage}mV."
                            if not active_commission_authorized
                            else
                            f"{bitaxe_ip} -> {lock_name.capitalize()} active for another "
                            f"{remaining}s. Returning to the {hold_description} "
                            f"{new_frequency}MHz/{new_voltage}mV."
                        )
                    else:
                        hold_description = (
                            "commissioned startup anchor"
                            if not startup_soak_complete
                            else "verified safe recovery profile"
                        )
                        decision_note = (
                            f"{bitaxe_ip} -> {lock_name.capitalize()} is required. "
                            f"Holding the {hold_description}."
                            if not active_commission_authorized
                            else
                            f"{bitaxe_ip} -> {lock_name.capitalize()} active for another "
                            f"{remaining}s. Holding the {hold_description}."
                        )

                elif (
                    active_bridge_frontier is not None
                    and optimizer.policy.enabled
                    and optimizer.phase == TunePhase.BASELINE
                    and can_optimize_now
                    and (not error_recovery_mode)
                ):
                    blocked = active_bridge_frontier.get(
                        "blocked_candidate"
                    ) or {}
                    blocked_point = OperatingPoint(
                        int(blocked.get("frequency_mhz", current_frequency)),
                        int(blocked.get("voltage_mv", current_voltage)),
                    )
                    optimizer_decision = optimizer.adopt_reachable_frontier(
                        tuning_observation,
                        blocked_candidate=blocked_point,
                        reason=str(
                            active_bridge_frontier.get("reason")
                            or "persisted bridge frontier"
                        ),
                        failure_count=int(
                            active_bridge_frontier.get("failures") or 1
                        ),
                    )
                    decision_note = (
                        f"{bitaxe_ip} -> Hypertune reachable-frontier handoff: "
                        f"{optimizer_decision.reason}"
                    )

                elif (
                    optimizer.policy.enabled
                    and optimizer.role == TrialRole.CHALLENGER
                    and can_optimize_now
                    and (
                        current_frequency >= min_freq
                        or optimizer.frontier_adoption is not None
                    )
                ):
                    # A-B-A already has a safer response for a bad challenger:
                    # return directly to the known champion. Do that before the
                    # generic error ladder can walk through unqualified intermediate
                    # clocks and discard the trial's useful rejection evidence.
                    probation_remaining = 0
                    if boundary_probe and not (error_recovery_mode or pending_restart_verification):
                        probation_remaining = recovery_tracker.probation_windows_remaining(
                            int(current_frequency), int(current_voltage), now=now,
                        )
                    optimizer_decision = optimizer.observe(
                        tuning_observation,
                        can_optimize=True,
                        runtime_max_frequency=effective_max_frequency,
                        target_hashrate_cap=user_target,
                        probation_remaining=probation_remaining,
                    )
                    decision_note = (
                        f"{bitaxe_ip} -> Hypertune "
                        f"[{optimizer_decision.phase.value}/"
                        f"{optimizer_decision.role.value}]: "
                        f"{optimizer_decision.reason}"
                    )
                    if optimizer_decision.point is not None:
                        new_frequency = optimizer_decision.point.frequency_mhz
                        new_voltage = optimizer_decision.point.voltage_mv
                        optimizer_managed_change = True

                elif error_recovery_mode and err_pct_win is not None and error_recovery_target is not None and err_pct_win > error_recovery_target:
                    # High errors have several possible causes. Back off clock
                    # first. Add VCORE only after at least one clock rollback and
                    # only when every available electrical/thermal signal shows
                    # strong headroom.
                    target_err = float(error_recovery_target)
                    input_mv = input_voltage_mv(info)
                    vr_headroom_known = (
                        _coerce_float(info.get("vrTemp")) is not None
                        and _coerce_float(info.get("vrTemp")) >= 0
                    )
                    electrical_headroom = (
                        avg_temp < (
                            max_temp - max(3.0, temp_tolerance * 2.0)
                        )
                        and avg_power
                        < (max_watts * voltage_power_fraction)
                        and vr_headroom_known
                        and (
                            max_vr_temp == float("inf")
                            or avg_vr_temp < (
                                max_vr_temp
                                - max(3.0, temp_tolerance * 2.0)
                            )
                        )
                        and input_mv is not None
                        and input_mv >= recovery_tracker.policy.min_input_voltage_mv
                        and (
                            not config.get("fan_telemetry_enabled", True)
                            or (avg_fan_speed is not None and avg_fan_speed < 90.0)
                        )
                    )

                    if current_frequency > safety_min_frequency:
                        new_frequency = max(
                            safety_min_frequency,
                            current_frequency - frequency_step,
                        )
                        decision_note = (
                            f"{bitaxe_ip} -> AvgErr {err_pct_win:.3f}% > MaxErr "
                            f"{max_error_pct:.3f}%. Lowering frequency to "
                            f"{new_frequency}MHz while holding {new_voltage}mV "
                            f"(target <= {target_err:.3f}%)."
                        )
                    elif (
                        error_recovery_frequency_steps > 0
                        and electrical_headroom
                        and current_voltage < max_volt
                        and hypertune_mode not in {"observe", "commission"}
                    ):
                        new_voltage = min(current_voltage + voltage_step, max_volt)
                        decision_note = (
                            f"{bitaxe_ip} -> Error rate remains high after frequency "
                            f"rollback and electrical headroom is strong. Carefully "
                            f"increasing VCORE to {new_voltage}mV "
                            f"(target <= {target_err:.3f}%)."
                        )
                    else:
                        constraints = []
                        if not electrical_headroom:
                            constraints.append("insufficient thermal/electrical headroom")
                        if current_voltage >= max_volt:
                            constraints.append("maximum voltage reached")
                        if error_recovery_frequency_steps <= 0:
                            constraints.append("frequency rollback not yet verified")
                        decision_note = (
                            f"{bitaxe_ip} -> AvgErr {err_pct_win:.3f}% remains above "
                            f"{target_err:.3f}% at the safety frequency. Holding; "
                            f"{', '.join(constraints) or 'no safe adjustment remains'}."
                        )

                elif (
                    pending_restart_verification is not None
                    and hardening_observation.get("eligible")
                    and (not error_recovery_mode)
                ):
                    decision_note = (
                        f"{bitaxe_ip} -> Hardened-profile restart verification "
                        f"{pending_restart_verification.get('test_id')} is holding "
                        f"the exact {current_frequency}MHz/{current_voltage}mV "
                        f"profile while healthy soak evidence accumulates "
                        f"({float(pending_restart_verification.get('healthy_seconds') or 0):.0f}/"
                        f"{hardened_registry.policy.post_restart_soak_seconds:.0f}s)."
                    )

                elif clean_target is not None and hardened_restore_target is None:
                    # This is intentionally distinct from a post-fault recovery soak.
                    target = OperatingPoint(**clean_target["point"])
                    if target == tuning_observation.point:
                        decision_note = f"{bitaxe_ip} -> Verifying clean restart destination."
                        if clean_climb.status["action"] == "completed":
                            optimizer.reset(target, "Clean restart verification complete", preserve_profiles=False)
                            if not config.get("hypertune_recovery_resume_tuning", True):
                                optimizer.maintenance = True
                    else:
                        step = hardened_registry.next_restore_point(tuning_observation.point, target,
                            runtime_max_frequency_mhz=int(effective_max_frequency), max_voltage_mv=int(max_volt))
                        proposed = OperatingPoint(
                            min(step["frequency_mhz"], current_frequency + adaptive_frequency_step),
                            min(step["voltage_mv"], current_voltage + adaptive_voltage_step))
                        if restore_step_allowed(tuning_observation, proposed, timing=timing_margin,
                                tracker=recovery_tracker, failed=None, now=now,
                                trial_w=window_status["trial_power_limit_w"], forecast=optimizer.current_forecast):
                            new_frequency, new_voltage = proposed.frequency_mhz, proposed.voltage_mv
                            hardened_restore_managed_change = True
                            decision_note = f"{bitaxe_ip} -> Guarded climb to {clean_target['tier']['name']} after a clean restart."
                        else:
                            clean_climb.cancel("No safe step to the selected setting")
                            decision_note = f"{bitaxe_ip} -> Clean restart climb blocked by current limits."
                elif (
                    hardened_restore_target is not None
                    and (not preflight["eligible"] or (route_plan and route_plan.action == "hold"))
                    and not error_recovery_mode
                ):
                    decision_note = f"{bitaxe_ip} -> Waiting for a healthy recovery window."
                elif (
                    hardened_restore_target is not None
                    and (not error_recovery_mode)
                    and can_optimize_now
                ):
                    target_point = hardened_restore_target["point"]
                    current_point = {
                        "frequency_mhz": int(current_frequency),
                        "voltage_mv": int(current_voltage),
                    }
                    if current_point == target_point:
                        recovery_test_id = (
                            hardened_registry.begin_recovery_soak(
                                current_point,
                                session_id=(
                                    run_logger.session_id
                                    if run_logger is not None
                                    else ""
                                ),
                                now=now,
                            )
                        )
                        decision_note = (
                            f"{bitaxe_ip} -> Hardened recovery target reached at "
                            f"{current_frequency}MHz/{current_voltage}mV. Holding "
                            f"for the configured "
                            f"{hardened_registry.policy.recovery_soak_seconds:.0f}s "
                            f"post-recovery verification"
                            + (
                                f" ({recovery_test_id})."
                                if recovery_test_id
                                else "."
                            )
                        )
                    else:
                        restore_step = hardened_registry.next_restore_point(
                            current_point,
                            target_point,
                            runtime_max_frequency_mhz=int(
                                effective_max_frequency
                            ),
                            max_voltage_mv=int(max_volt),
                        )
                        if (route_plan and route_plan.action == "compare" and len(route_plan.route) >= 2
                                and route_plan.route[-1].as_dict() == target_point
                                and route_plan.route[0].as_dict() == current_point):
                            restore_step = route_plan.route[1].as_dict()
                            history.note(now, "measured_route", route_plan.route[1],
                                         boots=route_plan.boots, ramp_seconds=route_plan.ramp_seconds)
                        else:
                            fallback = OperatingPoint(
                                min(restore_step["frequency_mhz"], current_frequency + adaptive_frequency_step),
                                min(restore_step["voltage_mv"], current_voltage + adaptive_voltage_step))
                            failed = (restore_request_state or {}).get("failed_point")
                            if restore_step_allowed(tuning_observation, fallback, timing=timing_margin,
                                    tracker=recovery_tracker, failed=OperatingPoint(**failed) if failed else None,
                                    now=now, trial_w=window_status["trial_power_limit_w"],
                                    forecast=optimizer.current_forecast):
                                restore_step = fallback.as_dict()
                            else:
                                restore_step = current_point
                        new_frequency = int(
                            restore_step["frequency_mhz"]
                        )
                        new_voltage = int(restore_step["voltage_mv"])
                        hardened_restore_managed_change = restore_step != current_point
                        decision_note = (
                            f"{bitaxe_ip} -> Hardened post-crash restoration: "
                            f"stepping from {current_frequency}MHz/"
                            f"{current_voltage}mV to {new_frequency}MHz/"
                            f"{new_voltage}mV toward certified target "
                            f"{target_point['frequency_mhz']}MHz/"
                            f"{target_point['voltage_mv']}mV."
                        )
                        if not hardened_restore_managed_change:
                            decision_note = f"{bitaxe_ip} -> Holding. No safe step to the recovery target."

                elif (
                    optimizer.policy.enabled
                    and (not error_recovery_mode)
                    and can_optimize_now
                    and (
                        current_frequency >= min_freq
                        or optimizer.frontier_adoption is not None
                    )
                ):
                    optimizer_decision = optimizer.observe(
                        tuning_observation,
                        can_optimize=True,
                        runtime_max_frequency=effective_max_frequency,
                        # A configured target is an optional ceiling. Firmware or
                        # tier estimates are diagnostics, never a demand that keeps
                        # pushing after marginal hashrate turns negative.
                        target_hashrate_cap=user_target,
                    )
                    decision_note = (
                        f"{bitaxe_ip} -> Hypertune "
                        f"[{optimizer_decision.phase.value}/"
                        f"{optimizer_decision.role.value}]: "
                        f"{optimizer_decision.reason}"
                    )
                    if optimizer_decision.point is not None:
                        new_frequency = optimizer_decision.point.frequency_mhz
                        new_voltage = optimizer_decision.point.voltage_mv
                        optimizer_managed_change = True
                    elif optimizer.maintenance and optimizer.handoff.requested:
                        point = tuning_observation.point
                        denied = _limit_edit_denial(point)

                        def park_allowed(p):
                            return (timing_margin.resume_allowed(p, now)
                                    and recovery_tracker.authorize_candidate(
                                        p.frequency_mhz, p.voltage_mv, now=now,
                                        source="warm_resume").allowed)

                        # A replacement worker refuses this load or error rate, and waiting
                        # cannot lower it. A lower clock reduces both.
                        loaded = measured and (not stable or (window_peak_w or 0) >= _checkpoint_power_limit_w(
                            info, limits, timing_margin.policy))
                        if (denied or not measured or tier_list or cooling_monitor.warning
                                or point != optimizer.champion or not _setting_matches(
                                    info, current_frequency, current_voltage, measured=True)
                                or not loaded and not (history.last_qualified
                                                       and hardening_observation.get("eligible"))):
                            optimizer.handoff.block(denied or "Waiting for a clean baseline window")
                        elif loaded:
                            park_step = optimizer.handoff.lighten(
                                point, allowed=park_allowed, mhz=adaptive_frequency_step, floor=min_freq)
                            if park_step:
                                new_frequency, new_voltage = park_step.frequency_mhz, park_step.voltage_mv
                                maintenance_park = park_check = True
                                decision_note = (f"{bitaxe_ip} -> Moving down one verified step so the "
                                                 f"{'load is' if steady else 'errors are'} low enough to reconnect.")
                        else:
                            parked = optimizer.handoff.target
                            candidate = hardened_registry.tier_target(point, purpose="park",
                                outdoor=None, cap=effective_max_frequency, max_mv=max_volt, now=now,
                                exact=parked.as_dict() if parked else None, minimum=(min_freq, min_volt))
                            park_step = optimizer.handoff.plan(point, candidate, now=now, allowed=park_allowed,
                                mhz=adaptive_frequency_step, mv=adaptive_voltage_step)
                            if park_step:
                                new_frequency, new_voltage = park_step.frequency_mhz, park_step.voltage_mv
                                maintenance_park = park_check = True
                                decision_note = f"{bitaxe_ip} -> Moving down one verified step for controller maintenance."
                            elif not history.saved_checkpoint():
                                optimizer.handoff.block("Collecting three consecutive checkpoint windows")

                elif (hypertune_mode == "active" and current_frequency < min_freq
                      and user_target is not None and 0 < user_target <= avg_hash_rate):
                    decision_note = (
                        f"{bitaxe_ip} -> User hashrate target {user_target:g} GH/s reached. "
                        "Holding at the current bridge point."
                    )

                elif (
                    (not error_recovery_mode)
                    and can_optimize_now
                    and (hypertune_mode != "active" or preflight["eligible"])
                    and avg_temp < (max_temp - max(2.0, temp_tolerance))
                    and avg_power < (max_watts * (voltage_power_fraction if hypertune_mode == "active" else 0.95))
                    and (
                        max_vr_temp == float("inf")
                        or avg_vr_temp < (
                            max_vr_temp - max(2.0, temp_tolerance)
                        )
                    )
                    and _coerce_float(info.get("vrTemp")) is not None
                    and _coerce_float(info.get("vrTemp")) >= 0
                    and input_voltage_mv(info) is not None
                    and input_voltage_mv(info) >= recovery_tracker.policy.min_input_voltage_mv
                    and (
                        not config.get("fan_telemetry_enabled", True)
                        or avg_fan_speed is not None
                    )
                    and cooling_pressure_direct_headroom
                    and (
                        current_frequency < min_freq
                        or avg_hash_rate < target_hashrate
                    )
                ):
                    # Headroom -> push upward until we hit configured bounds
                    can_increase_freq = current_frequency < effective_max_frequency
                    quarantine_active = effective_max_frequency < max_freq
                    # Once a failed profile has imposed a frequency cap, adding
                    # voltage at that cap only recreates stress without allowing
                    # useful clock progress.
                    can_increase_volt = (
                        current_voltage < max_volt
                        and avg_power
                        < (max_watts * voltage_power_fraction)
                        and avg_temp < (
                            max_temp - max(3.0, temp_tolerance * 2.0)
                        )
                        and (
                            max_vr_temp == float("inf")
                            or avg_vr_temp
                            < (max_vr_temp - max(3.0, temp_tolerance * 2.0))
                        )
                        and cooling_pressure_direct_headroom
                        and (
                            not quarantine_active
                            or current_frequency < effective_max_frequency
                        )
                    )

                    if current_frequency < min_freq:
                        # Safe startup/recovery profiles may deliberately sit
                        # below the optimization floor. Re-enter that range in
                        # bounded steps while maintaining an appropriate voltage.
                        if hypertune_mode == "active" and not tier_list:
                            ramp_step = optimizer.current_forecast.safe_step(
                                tuning_observation, ramp_step, min(frequency_step, ramp_step), current_policy,
                            )
                        candidate_frequency = _next_bridge_frequency(
                            current_frequency,
                            min_freq,
                            effective_max_frequency,
                            ramp_step,
                        ) if ramp_step else current_frequency
                        if tier_list:
                            candidate_voltage = get_tier_voltage_for_freq(
                                candidate_frequency,
                                tier_list,
                            )
                            if candidate_voltage is None:
                                decision_note = (
                                    f"{bitaxe_ip} -> Safe-start ramp has no tier for "
                                    f"{candidate_frequency}MHz. Holding."
                                )
                            else:
                                candidate_voltage = min(
                                    max_volt,
                                    max(safety_min_voltage, candidate_voltage),
                                )
                                if (
                                    high_duty
                                    and candidate_voltage
                                    > current_voltage + adaptive_voltage_step
                                ):
                                    new_voltage = min(
                                        candidate_voltage,
                                        current_voltage
                                        + adaptive_voltage_step,
                                    )
                                    decision_note = (
                                        f"{bitaxe_ip} -> Adaptive cooling pressure "
                                        f"({avg_fan_speed:.1f}% fan): preparing the "
                                        f"next tier in a {adaptive_voltage_step}mV "
                                        f"VCORE step at {current_frequency}MHz "
                                        f"({new_voltage}mV)."
                                    )
                                elif (
                                    candidate_voltage > current_voltage
                                    and not can_increase_volt
                                ):
                                    decision_note = (
                                        f"{bitaxe_ip} -> Safe-start ramp needs "
                                        f"{candidate_voltage}mV for the next tier, "
                                        "but voltage headroom is insufficient. Holding."
                                    )
                                else:
                                    new_frequency = candidate_frequency
                                    new_voltage = candidate_voltage
                                    if (
                                        new_frequency == current_frequency
                                        and new_voltage == current_voltage
                                    ):
                                        decision_note = _bridge_cap_hold_note(
                                            bitaxe_ip,
                                            effective_max_frequency,
                                            min_freq,
                                        )
                                    else:
                                        decision_note = (
                                            f"{bitaxe_ip} -> Safe-start ramp: stepping to "
                                            f"{new_frequency}MHz/{new_voltage}mV."
                                        )
                        elif current_voltage < min_volt:
                            if can_increase_volt:
                                new_voltage = min(
                                    min_volt,
                                    current_voltage + adaptive_voltage_step,
                                )
                                decision_note = (
                                    f"{bitaxe_ip} -> Safe-start ramp: preparing voltage "
                                    f"margin at {new_voltage}mV before raising frequency"
                                    + (
                                        f" under adaptive cooling pressure "
                                        f"({avg_fan_speed:.1f}% fan)."
                                        if cooling_pressure_active
                                        else "."
                                    )
                                )
                            else:
                                decision_note = (
                                    f"{bitaxe_ip} -> Safe-start ramp requires more "
                                    "voltage margin, but thermal/electrical headroom "
                                    "is insufficient. Holding."
                                )
                        else:
                            new_frequency = candidate_frequency
                            window_status["settled_vr_tick"] = settled_tick and new_frequency > current_frequency
                            if new_frequency > current_frequency and current_policy:
                                window_status["next_step_mhz"] = new_frequency - current_frequency
                                window_status["forecast_mhz"] = new_frequency
                                window_status["forecast_a"] = optimizer.current_forecast.for_window(
                                    tuning_observation, new_frequency, current_voltage)
                            if not ramp_step and current_policy:
                                projected = window_status.get("forecast_a")
                                detail = f"{projected:.2f} A" if projected is not None else "unknown"
                                decision_note = (
                                    f"{bitaxe_ip} -> Holding {current_frequency}MHz. The next fine step "
                                    f"lacks regulator headroom (estimated {detail}, "
                                    f"warning {current_policy.warning_a:g} A)."
                                )
                            elif new_frequency == current_frequency:
                                decision_note = _bridge_cap_hold_note(
                                    bitaxe_ip,
                                    effective_max_frequency,
                                    min_freq,
                                )
                            else:
                                decision_note = (
                                    f"{bitaxe_ip} -> Safe-start ramp: increasing frequency "
                                    f"to {new_frequency}MHz."
                                )
                                if settled_tick:
                                    decision_note += " One regulator temperature step settled for a minute."

                    elif tier_list:
                        # With safe pairing enforced, step up along the tier table so
                        # voltage stays paired to frequency (mirrors the step-down path).
                        upper_freq = _find_upper_tier_freq(current_frequency, tier_list)
                        if upper_freq is not None and upper_freq > current_frequency and upper_freq <= effective_max_frequency:
                            tier_volt = get_tier_voltage_for_freq(upper_freq, tier_list)
                            if (
                                tier_volt is not None
                                and min_volt <= tier_volt <= max_volt
                                and (
                                    tier_volt <= current_voltage
                                    or can_increase_volt
                                )
                            ):
                                new_frequency = upper_freq
                                new_voltage = tier_volt
                                decision_note = f"{bitaxe_ip} -> Headroom available. Stepping up to tier: {new_frequency} MHz / {new_voltage} mV."
                            else:
                                tier_reasons = []
                                if (
                                    tier_volt is None
                                    or not min_volt <= tier_volt <= max_volt
                                ):
                                    tier_reasons.append(
                                        f"voltage is outside {min_volt}-{max_volt}mV"
                                    )
                                if (
                                    tier_volt is not None
                                    and tier_volt > current_voltage
                                    and not can_increase_volt
                                ):
                                    tier_reasons.append(
                                        "voltage headroom is insufficient"
                                    )
                                decision_note = (
                                    f"{bitaxe_ip} -> Cannot use the next tier "
                                    f"({tier_volt}mV): "
                                    f"{'; '.join(tier_reasons) or 'not permitted'}. "
                                    "Holding."
                                )
                        else:
                            decision_note = f"{bitaxe_ip} -> Headroom available but already at the highest allowed tier. Holding."

                    elif can_increase_freq and can_increase_volt:
                        # Keep them roughly balanced based on progress through min->max range
                        freq_progress = (current_frequency - min_freq) / frequency_range if frequency_range else 1.0
                        volt_progress = (current_voltage - min_volt) / voltage_range if voltage_range else 1.0

                        if freq_progress <= volt_progress:
                            new_frequency = min(current_frequency + frequency_step, effective_max_frequency)
                            decision_note = f"{bitaxe_ip} -> Headroom available. Increasing frequency to {new_frequency}MHz."
                        else:
                            new_voltage = min(current_voltage + voltage_step, max_volt)
                            decision_note = f"{bitaxe_ip} -> Headroom available. Increasing voltage to {new_voltage}mV."

                    elif can_increase_freq:
                        new_frequency = min(
                            current_frequency + adaptive_frequency_step,
                            effective_max_frequency,
                        )
                        decision_note = (
                            f"{bitaxe_ip} -> Headroom available. Increasing frequency "
                            f"to {new_frequency}MHz"
                            + (
                                f" in an adaptive cooling-pressure "
                                f"{adaptive_frequency_step}MHz step."
                                if cooling_pressure_active
                                else "."
                            )
                        )

                    elif can_increase_volt:
                        new_voltage = min(
                            current_voltage + adaptive_voltage_step,
                            max_volt,
                        )
                        decision_note = (
                            f"{bitaxe_ip} -> Headroom available. Increasing voltage "
                            f"to {new_voltage}mV"
                            + (
                                f" in an adaptive cooling-pressure "
                                f"{adaptive_voltage_step}mV step."
                                if cooling_pressure_active
                                else "."
                            )
                        )

                    else:
                        limit = _limiting_safety_measure(avg_temp, avg_power, avg_vr_temp, avg_hash_rate, target_hashrate, max_temp, max_watts, max_vr_temp, temp_tolerance, current_frequency, current_voltage, effective_max_frequency, max_volt)
                        cap_text = (
                            f"recovery cap ({effective_max_frequency}MHz)"
                            if quarantine_active
                            else f"configured max_freq ({max_freq}MHz)"
                        )
                        decision_note = f"{bitaxe_ip} -> Already at {cap_text} and the allowed voltage limit. Holding. Limiting: {limit}."

                else:
                    limit = _limiting_safety_measure(avg_temp, avg_power, avg_vr_temp, avg_hash_rate, target_hashrate, max_temp, max_watts, max_vr_temp, temp_tolerance, current_frequency, current_voltage, max_freq, max_volt)
                    decision_note = f"{bitaxe_ip} -> No adjustment needed based on observation averages. Limiting: {limit}."

            # Apply learned timing floors and exact-pair cooldowns to every
            # non-diagnostic candidate, including safe-start and optimizer
            # requests.  A required floor is prepared at the current frequency
            # first so frequency and VCORE are not changed simultaneously.
            timing_candidate_review = None
            proposed_change = (
                int(new_voltage) != int(current_voltage)
                or int(new_frequency) != int(current_frequency)
            )
            if (
                proposed_change
                and timing_policy_active
                and not timing_managed_change
            ):
                reviewed_candidate = OperatingPoint(
                    int(new_frequency), int(new_voltage)
                )
                timing_candidate_review = timing_margin.review_candidate(
                    tuning_observation,
                    reviewed_candidate,
                    now=now,
                )
                if not timing_candidate_review["allowed"]:
                    window_status["settled_vr_tick"] = False
                    optimizer_was_managing = optimizer_managed_change
                    new_frequency = current_frequency
                    new_voltage = current_voltage
                    optimizer_managed_change = False
                    locked_frontier = None
                    if (
                        hypertune_mode == "active"
                        and int(current_frequency) < int(min_freq)
                        and reviewed_candidate.frequency_mhz
                        > int(current_frequency)
                        and isinstance(
                            timing_candidate_review.get("rejection"), dict
                        )
                    ):
                        locked_frontier = timing_margin.lock_bridge_frontier(
                            OperatingPoint(
                                int(current_frequency), int(current_voltage)
                            ),
                            reviewed_candidate,
                            tuning_observation,
                            str(timing_candidate_review["reason"]),
                            now=now,
                        )
                    if locked_frontier is not None:
                        optimizer_decision = (
                            optimizer.adopt_reachable_frontier(
                                tuning_observation,
                                blocked_candidate=reviewed_candidate,
                                reason=str(locked_frontier["reason"]),
                                failure_count=int(
                                    locked_frontier.get("failures") or 1
                                ),
                            )
                        )
                        decision_note = (
                            f"{bitaxe_ip} -> Reachable frontier locked: "
                            f"{optimizer_decision.reason}"
                        )
                        _event(
                            "bridge_frontier_handed_to_optimizer",
                            {
                                "frontier": locked_frontier,
                                "optimizer": optimizer_decision.as_dict(),
                            },
                            window_id=window_id or None,
                        )
                    else:
                        decision_note = (
                            f"{bitaxe_ip} -> Timing-margin candidate guard: "
                            f"{timing_candidate_review['reason']} "
                            "Holding current point."
                        )
                    if (optimizer_was_managing and locked_frontier is None
                            and not _interrupt_comparison("Timing guard vetoed the next step", failed_command=True)):
                        optimizer.reset(
                            OperatingPoint(
                                int(current_frequency), int(current_voltage)
                            ),
                            "timing-margin evidence rejected the proposed candidate",
                        )
                elif timing_candidate_review.get("redirected") and (maintenance_park or clean_target):
                    new_frequency, new_voltage = current_frequency, current_voltage
                    optimizer.handoff.block("Timing guard requires a different setting")
                    clean_climb.cancel("Timing guard redirected the selected step")
                    decision_note = f"{bitaxe_ip} -> Timing guard vetoed the selected step."
                elif timing_candidate_review.get("redirected") and window_status.get("settled_vr_tick"):
                    # Never repurpose a frequency-only plateau as voltage headroom.
                    new_frequency, new_voltage = current_frequency, current_voltage
                    window_status["settled_vr_tick"] = False
                    decision_note = f"{bitaxe_ip} -> Holding for a fully qualified voltage window."
                elif timing_candidate_review.get("redirected"):
                    redirected = timing_candidate_review["point"]
                    new_frequency = redirected.frequency_mhz
                    new_voltage = redirected.voltage_mv
                    optimizer_managed_change = False
                    timing_managed_change = True
                    decision_note = (
                        f"{bitaxe_ip} -> Timing-margin candidate guard: "
                        f"{timing_candidate_review['reason']}"
                    )

            # Apply changes (if any)
            if clean_climb.target and clean_climb.status["action"] == "climbing" and (
                    not hardened_restore_managed_change or timing_managed_change
                    or (current_frequency, current_voltage) == (new_frequency, new_voltage)):
                clean_climb.cancel("Another guard interrupted the climb")
            old_freq = current_frequency
            changed = (int(new_voltage) != int(current_voltage)) or (int(new_frequency) != int(current_frequency))

            if commissioner is not None and not commission_receipt_saved:
                receipt_status = commissioner.status()
                if (
                    receipt_status.get("phase") == TunePhase.COMMISSION_COMPLETE.value
                    and receipt_status.get("outcome") == "passed"
                    and pending_setting_verification is None
                ):
                    receipt_payload = _build_commission_receipt(
                        receipt_status,
                        configured_bounds=configured_bounds,
                        recovery_point=OperatingPoint(
                            int(recovery_frequency), int(recovery_voltage)
                        ),
                        system_info=info,
                        device_id=device_id,
                        current_capability_context=capability_assessment.context,
                        session_id=(
                            run_logger.session_id if run_logger is not None else ""
                        ),
                        observation=tuning_observation,
                    )
                    receipt_ok, receipt_detail = _save_commission_receipt(
                        commission_receipt_path, receipt_payload
                    )
                    _event(
                        "commission_receipt_saved"
                        if receipt_ok
                        else "commission_receipt_failed",
                        {
                            "success": receipt_ok,
                            "detail": (
                                os.path.basename(receipt_detail)
                                if receipt_ok
                                else receipt_detail
                            ),
                            "anchor_point": receipt_status.get("anchor_point"),
                        },
                        window_id=window_id or None,
                    )
                    if receipt_ok:
                        commission_receipt_saved = True
                        if hypertune_mode == "active" and auto_recommission_pending:
                            completed_attempt = auto_recommission_attempt
                            anchor_payload = receipt_status.get("anchor_point") or {}
                            active_anchor = OperatingPoint(
                                int(anchor_payload["frequency_mhz"]),
                                int(anchor_payload["voltage_mv"]),
                            )
                            active_commission_authorized = True
                            auto_recommission_pending = False
                            auto_recommission_reason = (
                                "automatic post-crash requalification passed"
                            )
                            auto_recommission_retry_at = 0.0
                            optimizer.reset(
                                active_anchor,
                                auto_recommission_reason,
                                preserve_profiles=False,
                            )
                            commissioner = None
                            controller = optimizer
                            _publish_controller_state()
                            _event(
                                "active_auto_recommission_completed",
                                {
                                    "attempt": completed_attempt,
                                    "anchor_point": active_anchor.as_dict(),
                                    "receipt": os.path.basename(
                                        commission_receipt_path
                                    ),
                                    "runtime_max_frequency_mhz": (
                                        recovery_tracker.runtime_max_frequency
                                    ),
                                },
                                window_id=window_id or None,
                            )
                            decision_note = (
                                f"{bitaxe_ip} -> Automatic post-crash safe "
                                f"requalification passed at "
                                f"{active_anchor.frequency_mhz}MHz/"
                                f"{active_anchor.voltage_mv}mV. Active authorization "
                                "was restored; the guarded recovery bridge will "
                                "resume on the next qualified window."
                            )
                        else:
                            log_callback(
                                f"{bitaxe_ip} -> Commissioning receipt saved for "
                                f"{receipt_status.get('anchor_point')}.",
                                "success",
                            )
                    else:
                        commissioner.note_external_action(
                            "commissioning evidence passed but its Active-mode "
                            "receipt could not be persisted",
                            OperatingPoint(
                                int(current_frequency), int(current_voltage)
                            ),
                        )
                        decision_note = (
                            f"{bitaxe_ip} -> Commissioning receipt persistence "
                            f"failed ({receipt_detail}); Active mode remains blocked."
                        )
                        if hypertune_mode == "active" and auto_recommission_pending:
                            retry_base = _coerce_int(
                                config.get(
                                    "hypertune_auto_recommission_retry_seconds",
                                    1800,
                                )
                            ) or 1800
                            retry_maximum = _coerce_int(
                                config.get(
                                    "hypertune_auto_recommission_max_retry_seconds",
                                    21600,
                                )
                            ) or 21600
                            retry_delay = _auto_recommission_retry_delay(
                                auto_recommission_attempt,
                                base_seconds=retry_base,
                                maximum_seconds=retry_maximum,
                            )
                            auto_recommission_retry_at = now + retry_delay
                            auto_recommission_reason = (
                                "passed evidence could not be persisted: "
                                f"{receipt_detail}"
                            )
                            _event(
                                "active_auto_recommission_retry_scheduled",
                                {
                                    "attempt": auto_recommission_attempt,
                                    "reason": auto_recommission_reason,
                                    "retry_delay_seconds": retry_delay,
                                    "retry_at_epoch": auto_recommission_retry_at,
                                },
                                window_id=window_id or None,
                            )
                            commissioner = None
                            controller = optimizer
                            optimizer.reset(
                                OperatingPoint(
                                    int(recovery_frequency),
                                    int(recovery_voltage),
                                ),
                                "automatic requalification receipt persistence "
                                "failed; retry scheduled",
                                preserve_profiles=False,
                            )
                            _publish_controller_state()

            controller_after = controller.status()
            if controller is optimizer:
                for qualification_kind, status_key in (
                    ("maximum", "maximum_champion"),
                    ("efficient", "efficiency_champion"),
                ):
                    qualified_point = controller_after.get(status_key)
                    if not qualified_point:
                        continue
                    qualified_summary = (
                        controller_after.get("champion_stats")
                        if qualified_point == controller_after.get("champion")
                        else None
                    )
                    hardened_registry.mark_optimizer_qualified(
                        qualified_point,
                        qualification_kind,
                        summary=qualified_summary,
                        environment_bucket=controller_after.get(
                            "environment_bucket", ""
                        ),
                        session_id=(
                            run_logger.session_id
                            if run_logger is not None
                            else ""
                        ),
                        criteria_version=_optimizer_criteria(config, gamma602=optimizer.gamma602_search),
                        now=now,
                    )
            decision_details = (
                dict(optimizer_decision.details) if optimizer_decision is not None else {}
            )
            _record_search_events(now)
            if decision_details.get("promoted"):
                history.note(now, "promotion", optimizer.champion)
            if decision_details.get("discarded"):
                history.note(now, "discarded", tuning_observation.point, gates=preflight["failed_gates"])
            decision_trial_id = (
                decision_details.get("trial_id")
                or decision_details.get("completed_trial_id")
                or controller_after.get("active_trial_id")
                or active_trial_id
            )
            _event(
                "decision",
                {
                    "reason": decision_note or "no decision note",
                    "changed": changed,
                    "from": {
                        "frequency_mhz": current_frequency,
                        "voltage_mv": current_voltage,
                    },
                    "to": {
                        "frequency_mhz": int(new_frequency),
                        "voltage_mv": int(new_voltage),
                    },
                    "optimizer_decision": (
                        optimizer_decision.as_dict() if optimizer_decision is not None else None
                    ),
                    "timing_margin_decision": timing_decision.as_dict(),
                    "timing_candidate_review": timing_candidate_review,
                    "controller_after": controller_after,
                    "timing_margin_after": timing_margin.status(),
                },
                window_id=window_id or None,
                trial_id=decision_trial_id,
            )
            if optimizer_decision is not None and decision_details.get("trial_id"):
                _event(
                    "trial_started",
                    decision_details,
                    window_id=window_id or None,
                    trial_id=decision_details["trial_id"],
                )
            if optimizer_decision is not None and decision_details.get("comparison"):
                _event(
                    "trial_completed",
                    decision_details,
                    window_id=window_id or None,
                    trial_id=(
                        decision_details.get("completed_trial_id")
                        or decision_details.get("trial_id")
                    ),
                )
            if decision_details.get("promoted"):
                _event(
                    "champion_promoted",
                    decision_details,
                    window_id=window_id or None,
                    trial_id=decision_trial_id,
                )
            if timing_decision.action == "voltage_probe":
                _event(
                    "timing_margin_probe_requested",
                    timing_decision.as_dict(),
                    window_id=window_id or None,
                    trial_id=timing_decision.details.get("trial_id"),
                )
            elif timing_decision.action == "qualified":
                _event(
                    "timing_margin_floor_qualified",
                    timing_decision.as_dict(),
                    window_id=window_id or None,
                    trial_id=timing_decision.details.get("trial_id"),
                )
            elif timing_decision.action == "aba_inconclusive":
                _event(
                    "timing_margin_aba_inconclusive",
                    timing_decision.as_dict(),
                    window_id=window_id or None,
                    trial_id=timing_decision.details.get("trial_id"),
                )
            elif timing_decision.action in {
                "frequency_derate",
                "rollback_derate",
            }:
                _event(
                    "timing_margin_derate",
                    timing_decision.as_dict(),
                    window_id=window_id or None,
                    trial_id=timing_decision.details.get("trial_id"),
                )
            if controller_status.get("phase") != controller_after.get("phase"):
                _event(
                    "phase_changed",
                    {
                        "from": controller_status.get("phase"),
                        "to": controller_after.get("phase"),
                        "reason": decision_note,
                    },
                    window_id=window_id or None,
                    trial_id=decision_trial_id,
                )

            if decision_note:
                # Log the decision note (once per window)
                last_adjustment = decision_note
                _publish_controller_state()
                log_callback(decision_note, "info" if "Holding" in decision_note or "No adjustment" in decision_note else "warning" if "Dropping" in decision_note or "Stepping down" in decision_note else "info")

            if changed:
                if (
                    run_logger is not None
                    and not optimizer_managed_change
                    and (
                        "safety limit" in (decision_note or "").lower()
                        or error_recovery_mode
                        or timing_managed_change
                    )
                ):
                    run_logger.dump_incident(
                        (
                            "timing_margin_adjustment"
                            if timing_managed_change
                            else "averaged_safety_derate"
                            if not error_recovery_mode
                            else "error_recovery_adjustment"
                        ),
                        {
                            "reason": decision_note,
                            "window_id": window_id,
                            "from": {
                                "frequency_mhz": current_frequency,
                                "voltage_mv": current_voltage,
                            },
                            "to": {
                                "frequency_mhz": new_frequency,
                                "voltage_mv": new_voltage,
                            },
                        },
                    )
                apply_source = (
                    "timing_margin"
                    if timing_managed_change
                    else "maintenance_park"
                    if maintenance_park
                    else "hardened_recovery_restore"
                    if hardened_restore_managed_change
                    else hypertune_mode
                    if optimizer_managed_change
                    else "safety_recovery_or_legacy"
                )
                candidate_authorization = recovery_tracker.authorize_candidate(
                    int(new_frequency),
                    int(new_voltage),
                    current_frequency_mhz=int(current_frequency),
                    current_voltage_mv=int(current_voltage),
                    source=apply_source,
                )
                required_alternate_voltage = (
                    candidate_authorization.required_min_voltage_mv
                )
                if (
                    not candidate_authorization.allowed
                    and optimizer_managed_change
                    and required_alternate_voltage is not None
                    and int(new_voltage) < int(required_alternate_voltage) <= int(max_volt)
                ):
                    alternate_authorization = recovery_tracker.authorize_candidate(
                        int(new_frequency),
                        int(required_alternate_voltage),
                        current_frequency_mhz=int(current_frequency),
                        current_voltage_mv=int(current_voltage),
                        source=apply_source,
                    )
                    if alternate_authorization.allowed:
                        _event(
                            "recovery_candidate_redirected",
                            {
                                "from": {
                                    "frequency_mhz": int(new_frequency),
                                    "voltage_mv": int(new_voltage),
                                },
                                "to": {
                                    "frequency_mhz": int(new_frequency),
                                    "voltage_mv": int(required_alternate_voltage),
                                },
                                "reason": candidate_authorization.reason,
                                "constraint_ids": list(
                                    candidate_authorization.constraint_ids
                                ),
                            },
                        )
                        new_voltage = int(required_alternate_voltage)
                        decision_note = (
                            f"{decision_note} Recovery policy substituted an "
                            f"alternate {new_voltage}mV pairing for the quarantined "
                            "failed voltage."
                        ).strip()
                        # The controller proposed a different point; after the
                        # successful write it must restart evidence collection at
                        # the actual recovery-directed point.
                        optimizer_managed_change = False
                applied_ok, applied_settings = _apply_settings_logged(
                    int(new_voltage),
                    int(new_frequency),
                    apply_source,
                    decision_note,
                )
                log_callback(applied_settings, "info" if applied_ok else "error")
                if not applied_ok:
                    clean_climb.cancel("Setting request was not acknowledged")
                if applied_ok:
                    if (
                        int(new_frequency) != int(current_frequency)
                        or int(new_voltage) != int(current_voltage)
                    ):
                        hardened_registry.note_interruption(
                            OperatingPoint(
                                int(current_frequency),
                                int(current_voltage),
                            ),
                            "operating-point change ended profile verification",
                            fail_pending_tests=True,
                            now=now,
                        )
                    current_voltage, current_frequency = int(new_voltage), int(new_frequency)
                    _publish_controller_state()
                    last_setting_change_time = time.time()
                    applied_point = OperatingPoint(
                        int(current_frequency), int(current_voltage)
                    )
                    if timing_managed_change:
                        timing_margin.note_timing_action_applied(applied_point)
                    else:
                        timing_margin.note_external_action(
                            applied_point,
                            "non-timing controller changed the operating point",
                        )
                    if not optimizer_managed_change:
                        optimizer.reset(
                            applied_point,
                            "safety/recovery/startup logic changed the operating point",
                        )
                        if commissioner is not None:
                            commissioner.note_external_action(
                                "safety/recovery logic superseded commissioning",
                                OperatingPoint(int(current_frequency), int(current_voltage)),
                            )
                    if error_recovery_mode and current_frequency < old_freq:
                        error_recovery_frequency_steps += 1
                else:
                    failed_point = OperatingPoint(
                        int(new_frequency), int(new_voltage)
                    )
                    if timing_managed_change:
                        timing_margin.note_write_failed(
                            failed_point, str(applied_settings)
                        )
                    if optimizer_managed_change:
                        if not _interrupt_comparison("Optimizer write failed", failed_command=True):
                            optimizer.reset(
                                OperatingPoint(
                                    int(current_frequency), int(current_voltage)
                                ),
                                "optimizer setting write failed; trial evidence discarded",
                            )
                        if commissioner is not None:
                            commissioner.note_external_action(
                                "commissioning setting write failed; holding current point",
                                OperatingPoint(int(current_frequency), int(current_voltage)),
                            )

                # Track consecutive frequency increases for hashrate-drop detection
                if current_frequency > old_freq:
                    freq_increase_consecutive_sets += 1
                else:
                    freq_increase_consecutive_sets = 0

                # If a NON-recovery decision reduced frequency, exit undervolt mode
                # (we're already backing off). The recovery ladder's own frequency
                # steps must NOT cancel the ladder.
                if current_frequency < old_freq and not undervolt_freq_step:
                    undervolt_mode = False
                    undervolt_target_hash = None
            else:
                # No change applied -> not a consecutive "frequency increase" sample set
                freq_increase_consecutive_sets = 0

            # Reset observation for next window
            _reset_observation()

            # Sleep until the next sample
            _rest()

        except Exception as e:
            log_callback(f"{bitaxe_ip} -> UNCAUGHT ERROR: {str(e)}", "error")
            _event(
                "control_loop_exception",
                {"exception_type": type(e).__name__, "message": str(e)},
            )
            if run_logger is not None:
                run_logger.dump_incident(
                    "control_loop_exception",
                    {"exception_type": type(e).__name__, "message": str(e)},
                )
            _rest()

    _record_search_events(time.time())
    rapid.stop("Worker stopped", failed=False)
    routes.finish(time.time(), False, "worker stopped")
    history.event(time.time(), "controller_stop", OperatingPoint(current_frequency, current_voltage))
    history.close()
    with _active_recovery_tracker_lock:
        if _active_recovery_trackers.get(device_id) is recovery_tracker:
            _active_recovery_trackers.pop(device_id, None)
    with _active_hypertune_lock:
        if _active_limit_sessions.get(device_id) is live_limits:
            _active_limit_sessions.pop(device_id, None)
        if _active_histories.get(device_id) is history:
            _active_histories.pop(device_id, None)
        if _active_hypertune_controllers.get(device_id) is controller:
            _active_hypertune_controllers.pop(device_id, None)
        if _active_timing_margin_controllers.get(device_id) is timing_margin:
            _active_timing_margin_controllers.pop(device_id, None)
        if _active_hardened_registries.get(device_id) is hardened_registry:
            _active_hardened_registries.pop(device_id, None)
        if _active_run_loggers.get(device_id) is run_logger:
            _active_run_loggers.pop(device_id, None)
        _active_device_hosts.pop(device_id, None)
        _active_device_metadata.pop(device_id, None)
    if run_logger is not None:
        run_logger.close(
            "operator_stop" if stop_event.is_set() else "control_loop_exit",
            {
                "final_requested_point": OperatingPoint(
                    int(current_frequency), int(current_voltage)
                ).as_dict(),
                "controller": controller.status(),
                "device_context": dict(optimizer.context),
                "recovery": {
                    "hold": recovery_tracker.hold,
                    "hold_reason": recovery_tracker.hold_reason,
                    "runtime_max_frequency_mhz": recovery_tracker.runtime_max_frequency,
                },
            },
        )
    _unregister_worker(stop_event)
    log_callback(f"{bitaxe_ip} -> Autotuning stopped.", "warning")

def stop_autotuning():
    """Stops autotuning miners globally."""
    with _active_worker_lock:
        _prune_inactive_workers_locked()
        events = list(_active_worker_events)
    for event in events:
        event.set()

def _apply_best_settings_for_all(log_callback=None):
    """Apply best settings to each configured miner based on the current autotune goal and log files.

    - Chooses best settings from the per-miner metrics CSV (keyed by MAC)
    - Automatically ignores outlier telemetry rows
    - Applies settings via the miner API
    - Updates each miner's start_freq/start_volt in config.json so future runs start there

    Returns a dict with lists of applied and skipped miners.
    """
    cfg = load_config()
    goal = (cfg.get("autotune_goal") or "best_hashrate")
    logs_dir = cfg.get("logs_dir", DEFAULT_LOGS_DIR) or DEFAULT_LOGS_DIR

    applied = []
    skipped = []

    miners = cfg.get("miners", [])
    for m in miners:
        name = m.get("nickname") or m.get("type") or m.get("ip") or "miner"
        ip = (m.get("ip") or "").strip()
        mac = _normalize_mac(m.get("mac") or "")

        if not ip:
            skipped.append({"name": name, "mac": mac, "ip": ip, "reason": "missing ip"})
            continue
        if not mac:
            skipped.append(
                {
                    "name": name,
                    "mac": mac,
                    "ip": ip,
                    "reason": "stable MAC identity is required",
                }
            )
            continue
        try:
            device_cfg = effective_config_for_miner(cfg, m)
        except ValueError as exc:
            skipped.append(
                {
                    "name": name,
                    "mac": mac,
                    "ip": ip,
                    "reason": f"invalid per-device policy: {exc}",
                }
            )
            continue

        if goal == "sound" and not device_cfg.get("fan_telemetry_enabled", True):
            skipped.append({
                "name": name, "mac": mac, "ip": ip,
                "reason": "sound optimization requires fan telemetry; choose best_hashrate or efficiency",
            })
            continue

        csv_path = _find_metrics_csv_for_mac(mac, logs_dir=logs_dir)
        if not csv_path or not os.path.exists(csv_path):
            skipped.append({"name": name, "mac": mac, "ip": ip, "reason": "no logfile"})
            continue

        live_info = get_system_info(ip)
        live_mac = (
            _normalize_mac(
                live_info.get("macAddr") or live_info.get("mac") or ""
            )
            if isinstance(live_info, dict)
            else ""
        )
        if not isinstance(live_info, dict) or live_mac != mac:
            skipped.append(
                {
                    "name": name,
                    "mac": mac,
                    "ip": ip,
                    "reason": (
                        "live MAC identity could not be verified"
                        if not isinstance(live_info, dict)
                        else "live MAC does not match the configured device"
                    ),
                }
            )
            continue
        capability = assess_capability(
            live_info, get_asic_info(ip), "active",
            fan_telemetry_enabled=device_cfg.get("fan_telemetry_enabled", True),
        )
        if not capability.allowed:
            skipped.append(
                {
                    "name": name,
                    "mac": mac,
                    "ip": ip,
                    "reason": (
                        "firmware capability registry: "
                        + "; ".join(capability.reasons)
                    ),
                }
            )
            continue

        current_policy = resolve_output_current_policy(live_info, device_cfg)
        try:
            with open(_timing_margin_state_path(name, mac, logs_dir), encoding="utf-8") as handle:
                timing_state = json.load(handle)
        except FileNotFoundError:
            timing_state = {}
        except (OSError, ValueError):
            timing_state = None
        if not isinstance(timing_state, dict) or any(timing_state.get(key) for key in (
                "pending_rollback", "active_trial", "derating")):
            skipped.append({"name": name, "mac": mac, "ip": ip,
                            "reason": "pending rollback, active diagnosis, derating, or unreadable timing state"})
            continue
        best = _select_best_settings_from_metrics_csv(
            csv_path,
            goal=goal,
            current_policy=current_policy,
            profile_context=(_metrics_context(mac, capability.context, device_cfg, current_policy)
                             if current_policy else None),
            min_freq=m.get("min_freq"),
            max_freq=m.get("max_freq"),
            min_volt=m.get("min_volt"),
            max_volt=m.get("max_volt"),
            max_temp=m.get("max_temp"),
            max_watts=_exploration_budget(live_info, exploration_power_limit(m), m),
            max_vr_temp=m.get("max_vr_temp"),
            max_error_pct=m.get("max_error_pct", DEFAULT_MAX_ERROR_PCT),
            efficiency_hashrate_tolerance_pct=device_cfg.get(
                "hypertune_efficiency_hashrate_tolerance_pct", 0.0
            ),
            min_profile_visits=device_cfg.get(
                "hypertune_challenger_confirmations", 2
            ),
        )

        if not best:
            skipped.append({"name": name, "mac": mac, "ip": ip, "reason":
                            "no usable rows with recent matching qualification" if current_policy else "no usable rows"})
            continue

        point = OperatingPoint(int(best["frequency_mhz"]), int(best["voltage_mv"]))
        if not TimingMarginController.saved_point_allowed(timing_state, point, time.time()):
            skipped.append({"name": name, "mac": mac, "ip": ip,
                            "reason": "timing cooldown, learned voltage floor or invalid timing state"})
            continue

        recovery_state_path, recovery_event_path = recovery_paths(
            logs_dir,
            name,
            mac,
        )
        persisted_safe_frequency = None
        persisted_safe_voltage = None
        try:
            with open(recovery_state_path, "r", encoding="utf-8") as handle:
                persisted_recovery = json.load(handle)
            if isinstance(persisted_recovery, dict):
                persisted_safe_frequency = _coerce_int(
                    persisted_recovery.get("safe_frequency_mhz")
                )
                persisted_safe_voltage = _coerce_int(
                    persisted_recovery.get("safe_voltage_mv")
                )
        except (OSError, ValueError, TypeError):
            pass
        safe_frequency = (
            _coerce_int(m.get("recovery_freq"))
            or persisted_safe_frequency
            or _coerce_int(m.get("min_freq"))
            or 1
        )
        safe_voltage = (
            _coerce_int(m.get("recovery_volt"))
            or persisted_safe_voltage
            or _coerce_int(m.get("min_volt"))
            or 1
        )
        recovery_tracker = RecoveryTracker(
            RecoveryPolicy.from_config(device_cfg),
            configured_max_frequency=(
                _coerce_int(m.get("max_freq")) or safe_frequency
            ),
            safe_frequency=safe_frequency,
            safe_voltage=safe_voltage,
            state_path=recovery_state_path,
            event_path=recovery_event_path,
        )
        authorization = recovery_tracker.authorize_candidate(
            int(best["frequency_mhz"]),
            int(best["voltage_mv"]),
            source="apply_best",
        )
        if not authorization.allowed:
            append_recovery_event(
                recovery_event_path,
                {
                    "event": "apply_best_candidate_denied",
                    "candidate": {
                        "frequency_mhz": int(best["frequency_mhz"]),
                        "voltage_mv": int(best["voltage_mv"]),
                    },
                    "authorization": authorization.as_dict(),
                },
            )
            skipped.append(
                {
                    "name": name,
                    "mac": mac,
                    "ip": ip,
                    "reason": f"recovery policy: {authorization.reason}",
                }
            )
            continue

        safety_limits = {
            "max_temp": m.get("max_temp"),
            "max_vr_temp": m.get("max_vr_temp"),
            "hard_max_watts": _exploration_budget(live_info, exploration_power_limit(m), m),
            "power_budget_w": (_exploration_budget(live_info, exploration_power_limit(m), m)
                               if device_cfg.get("hypertune_sustained_search_enabled") else None),
            "staged_step": device_cfg.get("hypertune_sustained_search_enabled", False),
            "min_input_voltage_mv": recovery_tracker.policy.min_input_voltage_mv,
            "saved_point": True,
            "fine_step_mhz": 5,
        }
        denied = _upward_write_denial(
            live_info, int(best["voltage_mv"]), int(best["frequency_mhz"]),
            current_policy, safety_limits,
        )
        if denied:
            skipped.append({"name": name, "mac": mac, "ip": ip,
                            "reason": f"live safety check: {denied}"})
            continue

        # Apply. Re-read telemetry in the common write path to close the gap
        # between profile selection and the hardware request.
        if callable(log_callback):
            log_callback(
                f"{ip} -> Applying best settings ({goal}) from {os.path.basename(csv_path)}: "
                f"{best['frequency_mhz']} MHz / {best['voltage_mv']} mV "
                f"(rounded hash {best['rounded_hash']} GH/s, rounded eff {best['rounded_eff']:.2f} J/TH)",
                "info",
            )

        evidence = {}
        applied_ok, msg = apply_system_settings(
            ip,
            int(best["voltage_mv"]),
            int(best["frequency_mhz"]),
            output_current_policy=current_policy,
            expected_mac=mac,
            expected_context_fingerprint=capability.context.get("fingerprint"),
            safety_limits=safety_limits,
            write_evidence=evidence,
            expected_before=OperatingPoint(int(live_info["frequency"]), int(live_info["coreVoltage"])),
        )
        if callable(log_callback):
            log_callback(msg, "info" if applied_ok else "error")

        if not applied_ok and not evidence.get("in_flight"):
            skipped.append({
                "name": name,
                "mac": mac,
                "ip": ip,
                "reason": "settings update failed",
            })
            continue

        previous = evidence.get("previous") or _setting_reference(live_info)
        verify_timeout = float(device_cfg.get("hypertune_setting_verify_timeout_seconds", 30))
        problem = _verify_saved_point(
            ip, point, mac, capability.context.get("fingerprint"), current_policy, safety_limits,
            verify_timeout, previous,
        )
        if problem:
            # Only undo our own upward change, never raise either axis, and
            # leave an operator's intervening change alone.
            previous_freq = _coerce_int(previous.get("frequency"))
            previous_volt = _coerce_int(previous.get("coreVoltage"))
            latest = get_system_info(ip)
            if (previous_freq and previous_volt and previous_freq <= point.frequency_mhz
                    and previous_volt <= point.voltage_mv
                    and (previous_freq, previous_volt) != (point.frequency_mhz, point.voltage_mv)
                    and _setting_matches(latest, point.frequency_mhz, point.voltage_mv)):
                rollback = OperatingPoint(previous_freq, previous_volt)
                rollback_evidence = {}
                acknowledged, _ = apply_system_settings(
                    ip, previous_volt, previous_freq, expected_mac=mac, reduction_only=True,
                    expected_context_fingerprint=capability.context.get("fingerprint"),
                    expected_before=point, write_evidence=rollback_evidence,
                )
                if acknowledged or rollback_evidence.get("in_flight"):
                    failure = _verify_saved_point(
                        ip, rollback, mac, capability.context.get("fingerprint"), current_policy, safety_limits,
                        verify_timeout, _reduction_reference(previous, rollback_evidence.get("previous", latest), rollback),
                    )
                    problem += f" (rollback unverified: {failure})" if failure else " (rollback verified)"
                else:
                    problem += " (rollback failed)"
            elif not isinstance(latest, dict):
                problem += " (device unreachable, check settings locally)"
            skipped.append({"name": name, "mac": mac, "ip": ip,
                            "reason": f"settings unverified: {problem}"})
            continue

        # Persist as start settings for next run
        persisted = update_miner(
            mac or ip,
            {
                "start_freq": int(best["frequency_mhz"]),
                "start_volt": int(best["voltage_mv"]),
            },
        )
        if not persisted:
            skipped.append({
                "name": name,
                "mac": mac,
                "ip": ip,
                "reason": "settings applied but config entry disappeared",
            })
            continue

        applied.append({"name": name, "mac": mac, "ip": ip, "frequency": int(best["frequency_mhz"]), "voltage": int(best["voltage_mv"])})

    # Log skips (limited)
    if callable(log_callback) and skipped:
        for s in skipped[:10]:
            ident = s.get("mac") or s.get("ip") or "unknown"
            log_callback(f"Apply-best skipped {s.get('name')} ({ident}): {s.get('reason')}", "warning")
        if len(skipped) > 10:
            log_callback(f"Apply-best skipped {len(skipped) - 10} additional miner(s).", "warning")

    return {"applied": applied, "skipped": skipped}


def apply_best_settings_for_all(log_callback=None):
    """Run apply-best exclusively with respect to other apply/tuning sessions."""
    if not _begin_apply_best():
        raise RuntimeError("Autotuning or another saved-profile operation is already active.")
    try:
        return _apply_best_settings_for_all(log_callback)
    finally:
        _end_apply_best()


def start_autotuning_all(log_callback):
    """Starts autotuning for all configured miners."""

    # Note: network scanning requires an explicit IP range (handled in GUI/Web UI).

    current_config = load_config()
    miners = [
        miner
        for miner in current_config.get("miners", [])
        if miner.get("enabled", False)
    ]
    if not miners:
        log_callback("No miners are enabled for autotuning.", "error")
        return []

    try:
        normalized_miners = [
            miner
            for miner in validate_miners(current_config.get("miners", []))
            if miner.get("enabled")
        ]
    except ValueError as exc:
        log_callback(f"Invalid miner configuration: {exc}", "error")
        return []

    threads = []
    stop_event = threading.Event()
    monitor_interval = current_config.get("monitor_interval", MONITOR_INTERVAL)
    for miner in normalized_miners:
        thread = threading.Thread(target=monitor_and_adjust, args=(
            miner["ip"], miner.get("type", "Unknown"), monitor_interval, log_callback,
            miner.get("min_freq"), miner.get("max_freq"),
            miner.get("min_volt"), miner.get("max_volt"),
            miner.get("max_temp"), miner.get("max_watts"),
            miner.get("start_freq"), miner.get("start_volt"),
            miner.get("max_vr_temp"), miner.get("mac"), miner.get("nickname"),
            stop_event,
        ), kwargs={"hard_max_watts": miner.get("hard_max_watts")}, daemon=True)

        thread.start()
        threads.append(thread)

    return threads  # Return thread references to manage later
