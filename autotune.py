import requests
import time
import threading
import math
import os
import csv
import glob
import re
import statistics
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime
from collections import deque
from config import (
    load_config,
    update_miner,
    _normalize_mac,
    _derive_type_from_info,
    normalize_miner_host,
    validate_tuning_settings,
    DEFAULT_MAX_ERROR_PCT,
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
from hypertune import (
    HypertuneController,
    OperatingPoint,
    OptimizerPolicy,
    TrialRole,
    TuningObservation,
)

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
_active_hypertune_lock = threading.Lock()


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


def get_hypertune_status():
    """Return privacy-limited optimizer state for active miners."""
    with _active_hypertune_lock:
        return {
            host: controller.status()
            for host, controller in _active_hypertune_controllers.items()
        }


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


def _register_planned_restart(bitaxe_ip, ttl_seconds=300.0):
    """Remember a UI/scheduled restart so it is not classified as a crash."""
    try:
        host = normalize_miner_host(bitaxe_ip)
    except ValueError:
        return
    now = time.monotonic()
    with _planned_restart_lock:
        for key, deadline in list(_planned_restart_deadlines.items()):
            if deadline <= now:
                _planned_restart_deadlines.pop(key, None)
        _planned_restart_deadlines[host] = now + max(30.0, float(ttl_seconds))


def _clear_planned_restart(bitaxe_ip):
    try:
        host = normalize_miner_host(bitaxe_ip)
    except ValueError:
        return
    with _planned_restart_lock:
        _planned_restart_deadlines.pop(host, None)


def _consume_planned_restart(bitaxe_ip):
    try:
        host = normalize_miner_host(bitaxe_ip)
    except ValueError:
        return False
    now = time.monotonic()
    with _planned_restart_lock:
        deadline = _planned_restart_deadlines.pop(host, None)
    return deadline is not None and deadline > now


def clear_recovery_state(bitaxe_ip):
    """Clear a miner's crash lockout/quarantine after explicit operator review."""
    host = normalize_miner_host(bitaxe_ip)
    with _active_recovery_tracker_lock:
        tracker = _active_recovery_trackers.get(host)

    if tracker is not None:
        raise RuntimeError(
            "Stop autotuning for this miner and wait for its worker to exit before "
            "clearing recovery state."
        )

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
        RecoveryPolicy.from_config(current_config),
        configured_max_frequency=_coerce_int(miner.get("max_freq")) or safe_frequency,
        safe_frequency=safe_frequency,
        safe_voltage=safe_voltage,
        state_path=state_path,
        event_path=event_path,
    )

    if not tracker.clear("operator reset from control interface"):
        raise OSError("Recovery state could not be persisted; lockout was not cleared on disk.")
    return f"{host} -> Recovery lockout, cooldown, and failed-profile quarantine cleared."

# ---- CSV metrics logging (observation-window averages) ----
# Per-miner CSV file: logs/autotune_metrics-{name}-{mac}.csv (MAC sanitized for Windows)
CSV_FIELDS = [
    "timestamp",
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
    "accepted_delta",
    "rejected_delta",
    "optimizer_phase",
    "optimizer_role",
    "environment_bucket",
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

def _append_metrics_to_csv(csv_path: str, row: dict) -> None:
    """Append a single metrics row to CSV (thread-safe)."""
    if not csv_path:
        return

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
            writer.writerow(row)
        _verified_csv_paths.add(csv_path)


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
    safe_name = _sanitize_name_for_filename(miner_name)
    safe_mac = _sanitize_mac_for_filename(miner_mac) if miner_mac else "unknown-mac"
    return os.path.join(logs_dir, f"autotune_metrics-{safe_name}-{safe_mac}.csv")


def _hypertune_state_path(
    miner_name: str, miner_mac: str, logs_dir: str = DEFAULT_LOGS_DIR
) -> str:
    safe_name = _sanitize_name_for_filename(miner_name)
    safe_mac = _sanitize_mac_for_filename(miner_mac) if miner_mac else "unknown-mac"
    return os.path.join(logs_dir, f"hypertune-state-{safe_name}-{safe_mac}.json")


def _find_metrics_csv_for_mac(miner_mac: str, logs_dir: str = DEFAULT_LOGS_DIR):
    """Find the current metrics CSV for a miner by MAC (handles nickname changes).

    Prefers the most recently written file so a nickname rename doesn't leave
    recovery reading a stale, alphabetically-first log.
    """
    norm_mac = _sanitize_mac_for_filename(miner_mac)
    if not norm_mac:
        return None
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
    with open(csv_path, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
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
            estimated_power = (j * h / 1000.0) if j is not None else None

            # Efficiency sanity (ignore obviously broken values)
            if j is not None and (j < MIN_REASONABLE_J_PER_TH or j > MAX_REASONABLE_J_PER_TH):
                continue

            # Never re-apply a recorded profile known to exceed this miner's
            # configured safety/error limits. Missing legacy columns remain
            # eligible so older log files are still usable.
            if (
                max_temp not in (None, "")
                and asic_temp is not None
                and asic_temp > float(max_temp)
            ):
                continue
            if (
                max_watts not in (None, "")
                and estimated_power is not None
                and estimated_power > float(max_watts)
            ):
                continue
            if (
                max_vr_temp not in (None, "")
                and vr_temp is not None
                and vr_temp > float(max_vr_temp)
            ):
                continue
            if (
                max_error_pct not in (None, "")
                and err is not None
                and err > float(max_error_pct)
            ):
                continue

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
        )
        candidates = _aggregate_metrics_candidates(candidates)
        if not candidates:
            return None
        try:
            required_visits = max(1, int(min_profile_visits))
        except (TypeError, ValueError):
            required_visits = 2
        repeated = [
            candidate
            for candidate in candidates
            if candidate.get("visits", 0) >= required_visits
        ]
        if repeated:
            candidates = repeated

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
            )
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

def apply_system_settings(bitaxe_ip, core_voltage, frequency):
    """Set system parameters via Bitaxe API. Returns (success, message)."""
    settings = {"coreVoltage": core_voltage, "frequency": frequency}
    try:
        bitaxe_ip = normalize_miner_host(bitaxe_ip)
        response = requests.patch(
            f"http://{bitaxe_ip}/api/system",
            json=settings,
            timeout=10,
            allow_redirects=False,
        )
        if response.is_redirect:
            return False, f"{bitaxe_ip} -> Error setting system settings: redirects are not allowed"
        response.raise_for_status()
        return True, f"{bitaxe_ip} -> Applied settings: Voltage = {core_voltage}mV, Frequency = {frequency}MHz"
    except (requests.exceptions.RequestException, ValueError) as e:
        return False, f"{bitaxe_ip} -> Error setting system settings: {e}"

def set_system_settings(bitaxe_ip, core_voltage, frequency):
    """Set system parameters via Bitaxe API dynamically (message-only wrapper)."""
    return apply_system_settings(bitaxe_ip, core_voltage, frequency)[1]

def restart_bitaxe(bitaxe_ip, planned=True):
    """Restart the Bitaxe using the API."""
    try:
        bitaxe_ip = normalize_miner_host(bitaxe_ip)
        if planned:
            _register_planned_restart(bitaxe_ip)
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
):
    """Apply the safe pair, restart within budget, and verify sustained recovery."""
    tracker.record_crash(
        signal,
        failed_frequency=failed_frequency,
        failed_voltage=failed_voltage,
        telemetry=telemetry,
    )
    log_callback(
        f"{bitaxe_ip} -> CRASH RECOVERY [{signal.reason}]: {signal.message} "
        f"Quarantining {int(failed_frequency)}MHz/{int(failed_voltage)}mV; "
        f"runtime frequency cap is now {tracker.runtime_max_frequency}MHz.",
        "error",
    )

    if signal.manual_hold:
        applied_ok, applied_msg = apply_system_settings(
            bitaxe_ip,
            tracker.safe_voltage,
            tracker.safe_frequency,
        )
        log_callback(applied_msg, "warning" if applied_ok else "error")
        tracker.mark_manual_hold(signal.message, telemetry)
        return False, telemetry, signal.message

    safe_freq = tracker.safe_frequency
    safe_volt = tracker.safe_voltage
    last_info = telemetry
    last_reason = "recovery was not attempted"

    while not stop_event.is_set() and tracker.restart_allowed():
        applied_ok, applied_msg = apply_system_settings(bitaxe_ip, safe_volt, safe_freq)
        log_callback(applied_msg, "warning" if applied_ok else "error")
        if not applied_ok:
            last_reason = "safe recovery profile could not be applied"
            break

        # Recovery-triggered resets are already accounted for by the recovery
        # state machine; do not register them as external planned restarts.
        restart_msg = restart_bitaxe(bitaxe_ip, planned=False)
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
            return True, last_info, "recovery verified"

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
    tracker.mark_failed(last_reason, last_info)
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
    board_vals = [s.get("board_temp") for s in samples if s.get("board_temp") is not None]

    avg_temp = sum_temp / n
    avg_vr_temp = sum_vr_temp / n
    avg_hash_rate = sum_hash / n
    avg_power = sum_power / n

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

    hash_vals = [
        s.get("hash_rate") for s in samples if s.get("hash_rate") is not None
    ]
    median_hash_rate = statistics.median(hash_vals) if hash_vals else avg_hash_rate
    p10_hash_rate = _percentile(hash_vals, 0.10)
    hashrate_mad = _mad(hash_vals) if hash_vals else 0.0

    # Average per-domain hashrate (best-effort, from hashrateMonitor.asics[0].domains)
    domains_lists = [s.get("domains") for s in samples if isinstance(s.get("domains"), list) and s.get("domains")]
    avg_domains = None
    domain_spread_ratio = None
    if domains_lists:
        max_len = max(len(d) for d in domains_lists)
        sums = [0.0] * max_len
        counts = [0] * max_len
        for d in domains_lists:
            for i, v in enumerate(d):
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    continue
                sums[i] += fv
                counts[i] += 1
        avg_domains = [(sums[i] / counts[i]) if counts[i] else None for i in range(max_len)]
        valid_domains = [value for value in avg_domains if value is not None]
        if valid_domains and max(valid_domains) > 0:
            domain_spread_ratio = (
                max(valid_domains) - min(valid_domains)
            ) / max(valid_domains)

    # Efficiency: Joules per TeraHash (J/TH)
    avg_j_per_th = None
    if sum_hash and sum_hash > 0:
        # Equivalent to (total_energy / total_hash) over the window with uniform dt:
        # J/TH = (sum(W) * dt) / (sum(TH/s) * dt) = (sum(W) * 1000) / sum(GH/s)
        avg_j_per_th = (sum_power * 1000.0) / sum_hash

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

    # Average frequency/voltage over window (best-effort)
    freqs = [s.get("frequency") for s in samples if s.get("frequency") is not None]
    volts = [s.get("core_voltage") for s in samples if s.get("core_voltage") is not None]
    avg_frequency = (sum(freqs) / len(freqs)) if freqs else None
    avg_voltage = (sum(volts) / len(volts)) if volts else None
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
    err_pct_samples = [s.get("error_pct") for s in samples if s.get("error_pct") is not None]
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
        "avg_power": avg_power,
        "avg_fan_speed": avg_fan_speed,
        "avg_fan_rpm": avg_fan_rpm,
        "fan_auto": fan_auto,
        "avg_domains": avg_domains,
        "domain_spread_ratio": domain_spread_ratio,
        "avg_j_per_th": avg_j_per_th,
        "err_rate": err_rate,
        "err_pct": err_pct,
        "avg_frequency": avg_frequency,
        "avg_voltage": avg_voltage,
        "avg_expected_hashrate": avg_expected_hashrate,
        "min_input_voltage_mv": min_input_voltage,
        "accepted_delta": delta_acc if n >= 2 else None,
        "rejected_delta": delta_rej if n >= 2 else None,
        "asic_temp_slope_c_per_min": _linear_slope_per_min(samples, "asic_temp"),
        "vr_temp_slope_c_per_min": _linear_slope_per_min(samples, "vr_temp"),
        "power_slope_w_per_min": _linear_slope_per_min(samples, "power"),

    }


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
        actual_frequency_mhz=actual_frequency or 0.0,
        actual_voltage_mv=actual_voltage or 0.0,
        expected_hashrate_ghs=_coerce_float(stats.get("avg_expected_hashrate")),
        error_pct=_coerce_float(stats.get("err_pct")),
        power_w=_coerce_float(stats.get("avg_power")),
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
        domain_spread_ratio=_coerce_float(stats.get("domain_spread_ratio")),
        accepted_delta=_coerce_int(stats.get("accepted_delta")),
        rejected_delta=_coerce_int(stats.get("rejected_delta")),
        valid=valid,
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
                       bitaxe_mac=None, bitaxe_name=None, stop_event=None):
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
    max_watts = tuning["max_watts"]
    max_vr_temp = tuning.get("max_vr_temp")
    if not _register_worker(stop_event):
        log_callback(
            f"{bitaxe_ip} -> A saved profile is being applied; tuner start cancelled.",
            "warning",
        )
        return

    # Load scaling table and config
    scaling_table = load_scaling_table()
    config = load_config()
    enforce_tiers = config.get("enforce_safe_pairing", False)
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

    configured_miner = None
    normalized_mac = _normalize_mac(bitaxe_mac or "")
    for candidate in config.get("miners", []):
        if normalized_mac and _normalize_mac(candidate.get("mac")) == normalized_mac:
            configured_miner = candidate
            break
        if not normalized_mac and candidate.get("ip") == bitaxe_ip:
            configured_miner = candidate
            break
    configured_miner = configured_miner or {}

    # A recovery profile is separate from the optimization floor. Explicit
    # per-miner values win; otherwise use the firmware-reported ASIC defaults.
    asic_info = get_asic_info(bitaxe_ip)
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
    logs_dir = config.get("logs_dir", DEFAULT_LOGS_DIR) or DEFAULT_LOGS_DIR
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
    )
    # A token created while no tuner was observing the miner cannot be matched to
    # an uptime transition and must not suppress a future genuine reset.
    _clear_planned_restart(bitaxe_ip)
    with _active_recovery_tracker_lock:
        _active_recovery_trackers[bitaxe_ip] = recovery_tracker
    log_callback(
        f"{bitaxe_ip} -> Crash recovery profile: {recovery_frequency}MHz / "
        f"{recovery_voltage}mV "
        f"({'configured override' if configured_miner.get('recovery_freq') or configured_miner.get('recovery_volt') else 'device ASIC defaults'}).",
        "info",
    )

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
    if recent_recovery_state or safe_start_enabled:
        current_frequency = recovery_frequency
        current_voltage = recovery_voltage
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

    # Remember original start settings for recovery bounds / defaults
    original_start_frequency = configured_start_frequency
    original_start_voltage = configured_start_voltage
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
            "cooling_profile": config.get("hypertune_cooling_profile", "default"),
            "asic_type": bitaxe_type,
        },
    )

    voltage_range = max_volt - min_volt

    applied_ok, applied_settings = apply_system_settings(bitaxe_ip, current_voltage, current_frequency)
    log_callback(applied_settings, "info" if applied_ok else "error")
    if not applied_ok:
        log_callback(
            f"{bitaxe_ip} -> Initial settings could not be applied; stopping this tuner.",
            "error",
        )
        with _active_recovery_tracker_lock:
            if _active_recovery_trackers.get(bitaxe_ip) is recovery_tracker:
                _active_recovery_trackers.pop(bitaxe_ip, None)
        _unregister_worker(stop_event)
        return
    with _active_hypertune_lock:
        _active_hypertune_controllers[bitaxe_ip] = optimizer

    # ---- Settling + observation window ----
    last_setting_change_time = time.time()
    startup_soak_required = safe_start_enabled and not recent_recovery_state
    startup_soak_complete = not startup_soak_required
    startup_healthy_since = None
    observation_samples = deque()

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
    last_startup_health_log_time = 0.0

    last_config_refresh = 0
    config = load_config()

    # Fixed auto-tuner sample interval (seconds)
    SAMPLE_INTERVAL = 5.0

    def _reset_observation():
        observation_samples.clear()

    while not stop_event.is_set():
        try:
            now = time.time()

            # Periodically reload config so UI changes take effect without restart
            if now - last_config_refresh > 5:
                config = load_config()
                last_config_refresh = now
                recovery_tracker.update_policy(RecoveryPolicy.from_config(config))
                optimizer.update_policy(OptimizerPolicy.from_config(config))
            recovery_tracker.refresh(now)
            can_optimize_now = (
                recovery_tracker.can_optimize(now)
                and startup_soak_complete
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
            info = get_system_info(bitaxe_ip)
            if stop_event.is_set():
                break

            if isinstance(info, str):
                log_callback(info, "error")
                # A healthy soak must be continuous even when the outage is too
                # short to qualify as a crash-level API failure.
                startup_healthy_since = None
                if recovery_tracker.note_api_failure(now):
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
                        "API outage invalidated champion/challenger references",
                    )
                    append_recovery_event(
                        recovery_tracker.event_path,
                        {
                            "event": "api_outage",
                            "consecutive_failures": recovery_tracker.api_failure_count,
                        },
                    )
                    log_callback(
                        f"{bitaxe_ip} -> Crash recovery: API has failed "
                        f"{recovery_tracker.api_failure_count} consecutive polls. "
                        "Observation and optimization history were invalidated; "
                        "waiting for the miner to return.",
                        "error",
                    )
                stop_event.wait(SAMPLE_INTERVAL)
                continue

            if not isinstance(info, dict):
                log_callback(f"{bitaxe_ip} -> Unexpected system info format: {info}", "error")
                recovery_tracker.note_api_failure(now)
                stop_event.wait(SAMPLE_INTERVAL)
                continue

            pre_reconnect_frequency = current_frequency
            pre_reconnect_voltage = current_voltage
            optimizer.update_context(
                firmware_version=info.get("version") or info.get("axeOSVersion"),
                board_version=info.get("boardVersion"),
                asic_model=info.get("ASICModel") or info.get("asicModel"),
            )
            reconnect_status = recovery_tracker.note_api_success(info, now)
            planned_reboot = (
                reconnect_status.rebooted
                and _consume_planned_restart(bitaxe_ip)
            )
            unexpected_reboot = reconnect_status.rebooted and not planned_reboot
            if reconnect_status.had_outage:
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
                    "reconnect invalidated champion/challenger references",
                )
                last_setting_change_time = now

                reported_frequency = _coerce_int(info.get("frequency"))
                reported_voltage = _coerce_int(info.get("coreVoltage"))
                if reported_frequency and reported_voltage:
                    current_frequency = reported_frequency
                    current_voltage = reported_voltage
                append_recovery_event(
                    recovery_tracker.event_path,
                    {
                        "event": "api_reconnected",
                        "outage_seconds": reconnect_status.outage_seconds,
                        "rebooted": reconnect_status.rebooted,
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
                if planned_reboot:
                    log_callback(
                        f"{bitaxe_ip} -> Planned restart detected; crash budget "
                        "and failed-profile quarantine were not changed.",
                        "info",
                    )

            # Target hashrate priority:
            #  1) miners[].target_hashrate in config.json (if set)
            #  2) CSV tier target (when enforce_safe_pairing is enabled)
            #  3) expected_hashrate fallback (best-effort; may be 0)
            small_core_count = info.get("smallCoreCount", 0)
            asic_count = info.get("asicCount", 0)
            expected_hashrate = int(current_frequency * ((small_core_count * asic_count) / 1000)) if (small_core_count and asic_count) else 0
            if not expected_hashrate:
                # Some firmware (e.g. v2.12.x) omits asicCount; fall back to the
                # device-reported expected hashrate so the tuner still has a target.
                expected_hashrate = int(_coerce_float(info.get("expectedHashrate", 0)) or 0)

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

            expected_reference_frequency = (
                _coerce_float(info.get("actualFrequency"))
                or _coerce_float(info.get("frequency"))
                or float(current_frequency)
            )
            recovery_expected_hashrate = (
                float(expected_hashrate) * (float(recovery_frequency) / expected_reference_frequency)
                if expected_hashrate and expected_reference_frequency > 0
                else max(1.0, float(recovery_frequency) * 2.04)
            )

            if not startup_soak_complete:
                startup_healthy, startup_reasons = evaluate_recovery_health(
                    info,
                    expected_hashrate=recovery_expected_hashrate,
                    recovery_frequency=recovery_frequency,
                    recovery_voltage=recovery_voltage,
                    policy=recovery_tracker.policy,
                )
                if startup_healthy:
                    if startup_healthy_since is None:
                        startup_healthy_since = now
                    healthy_elapsed = now - startup_healthy_since
                    if healthy_elapsed >= startup_soak_seconds:
                        startup_soak_complete = True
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
                            f"holding the recovery profile ({'; '.join(startup_reasons)}).",
                            "warning",
                        )
                        last_startup_health_log_time = now
                can_optimize_now = (
                    recovery_tracker.can_optimize(now)
                    and startup_soak_complete
                )

            detection_grace_until = last_setting_change_time + max(settle_time, 60.0)
            crash_signal = recovery_tracker.inspect(
                info,
                expected_hashrate=expected_hashrate,
                configured_voltage=current_voltage,
                detection_allowed=now >= detection_grace_until,
                now=now,
            )
            if unexpected_reboot and crash_signal is None and recovery_tracker.policy.enabled:
                crash_signal = CrashSignal(
                    "unexpected_reset",
                    f"Miner uptime reset after an unplanned API outage "
                    f"({info.get('resetReason') or 'unknown reset reason'}).",
                )

            if crash_signal is not None:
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
                    stop_event.wait(SAMPLE_INTERVAL)
                    continue

                if unexpected_reboot:
                    # The post-boot response may already show firmware defaults.
                    # Quarantine the profile requested immediately before the
                    # outage, which is the profile that plausibly caused it.
                    failed_frequency = pre_reconnect_frequency
                    failed_voltage = pre_reconnect_voltage
                else:
                    failed_frequency = (
                        _coerce_float(info.get("actualFrequency"))
                        or _coerce_float(info.get("frequency"))
                        or current_frequency
                    )
                    failed_voltage = (
                        _coerce_float(info.get("coreVoltage"))
                        or current_voltage
                    )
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
                )
                current_frequency = recovery_frequency
                current_voltage = recovery_voltage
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
                if recovered_info:
                    recovery_tracker.note_api_success(recovered_info)
                stop_event.wait(SAMPLE_INTERVAL)
                continue

            observed_hash_for_hold = _coerce_float(info.get("hashRate"))
            zero_hash_observed = bool(
                expected_hashrate > 0
                and observed_hash_for_hold is not None
                and observed_hash_for_hold <= 1.0
            )
            if recovery_tracker.zero_hash_since is not None or zero_hash_observed:
                # The persistence timer is part of crash classification, not
                # tuning evidence. In particular, zero hash must never be read as
                # spare headroom during the grace period before recovery fires.
                if now - last_zero_hash_log_time >= 15.0:
                    elapsed = (
                        max(0, int(now - recovery_tracker.zero_hash_since))
                        if recovery_tracker.zero_hash_since is not None
                        else 0
                    )
                    remaining = max(
                        0,
                        recovery_tracker.policy.zero_hash_seconds - elapsed,
                    )
                    log_callback(
                        f"{bitaxe_ip} -> Zero hashrate observed; holding all "
                        f"adjustments while crash detection confirms persistence "
                        f"({remaining}s remaining).",
                        "warning",
                    )
                    last_zero_hash_log_time = now
                _reset_observation()
                window_hashrate_history.clear()
                stop_event.wait(SAMPLE_INTERVAL)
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
                stop_event.wait(SAMPLE_INTERVAL)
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
            if hash_rate_value is None or hash_rate_value < 0:
                log_callback(
                    f"{bitaxe_ip} -> Hashrate telemetry unavailable; skipping this sample.",
                    "error",
                )
                stop_event.wait(SAMPLE_INTERVAL)
                continue
            hash_rate = hash_rate_value

            power_value = _coerce_float(info.get("power", None))
            power_sensor_fault = power_value is None or power_value < 0
            power_consumption = power_value if power_value is not None else 0.0

            # Read frequency/voltage/error for observation stats
            freq_read = _coerce_float(info.get("actualFrequency", None))
            if freq_read is None:
                freq_read = _coerce_float(info.get("frequency", None))

            core_volt_read = _coerce_float(info.get("coreVoltageActual", None))
            if core_volt_read is None:
                core_volt_read = _coerce_float(info.get("coreVoltage", None))

            error_pct = _coerce_float(info.get("errorPercentage", None))
            if error_pct is None:
                error_pct = _coerce_float(info.get("error_percentage", None))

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
                    fan_auto_number = _coerce_int(fan_auto_raw)
                    if fan_auto_number is not None:
                        fan_auto_read = bool(fan_auto_number)
            fan_stall_warning = (
                fan_rpm_read is not None
                and fan_rpm_read <= 0
                and fan_command_read is not None
                and fan_command_read >= 20.0
                and temp >= 40.0
            )
            if (
                temp_sensor_fault
                or power_sensor_fault
                or vr_sensor_fault
                or input_undervoltage
                or fan_stall_warning
                or power_consumption > max_watts
                or temp > max_temp
                or vr_temp > max_vr_temp
            ):
                new_voltage, new_frequency = current_voltage, current_frequency

                reason_text = _format_exceeded_safety(power_consumption, temp, vr_temp, max_watts, max_temp, max_vr_temp)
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
                if sensor_faults:
                    fault_text = "; ".join(sensor_faults)
                    reason_text = (
                        f"{fault_text}; {reason_text}"
                        if reason_text != "unknown"
                        else fault_text
                    )

                if tier_list:
                    lower_freq = _find_lower_tier_freq(current_frequency, tier_list)
                    if (
                        lower_freq is not None
                        and min_freq <= lower_freq < current_frequency
                    ):
                        new_frequency = lower_freq
                        tier_voltage = get_tier_voltage_for_freq(new_frequency, tier_list)
                        new_voltage = min(max_volt, max(min_volt, tier_voltage))
                        log_callback(f"{bitaxe_ip} -> Safety limit exceeded ({reason_text}). Dropping to tier: {new_frequency} MHz / {new_voltage} mV", "warning")
                    else:
                        if current_frequency > safety_min_frequency:
                            safety_step = (
                                max(frequency_step, recovery_tracker.policy.derate_step_mhz)
                                if input_undervoltage or fan_stall_warning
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
                            if input_undervoltage or fan_stall_warning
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

                if new_voltage != current_voltage or new_frequency != current_frequency:
                    applied_ok, applied_settings = apply_system_settings(bitaxe_ip, new_voltage, new_frequency)
                    log_callback(applied_settings, "info" if applied_ok else "error")
                    if applied_ok:
                        current_voltage, current_frequency = new_voltage, new_frequency
                        optimizer.reset(
                            OperatingPoint(
                                int(current_frequency), int(current_voltage)
                            ),
                            "instantaneous safety governor changed the operating point",
                        )
                    # Reset settle/observation only when something actually changed;
                    # holding at the minimum must not starve the observation window.
                    last_setting_change_time = time.time()
                    _reset_observation()

                undervolt_mode = False
                undervolt_target_hash = None
                stop_event.wait(SAMPLE_INTERVAL)
                continue

            # ---- Settling period after applying new settings ----
            if now < settle_until:
                # Don't collect samples during settle time; let the miner stabilize
                stop_event.wait(SAMPLE_INTERVAL)
                continue

            # Collect a sample for the observation window
            observation_samples.append({
                "ts": now,
                "temp": float(temp),
                "vr_temp": float(vr_temp),
                "asic_temp": float(temp),
                "board_temp": float(temp2) if temp2 is not None else None,
                "hash_rate": float(hash_rate),
                "power": float(power_consumption),
                "fan_speed": float(fan_speed) if fan_speed is not None else None,
                "fan_rpm": float(fan_rpm_read) if fan_rpm_read is not None else None,
                "fan_auto": fan_auto_read,
                "domains": domains if isinstance(domains, list) else None,
                "shares_accepted": shares_accepted,
                "shares_rejected": shares_rejected,
                "hw_errors": hw_errors,
                "error_rate_instant": error_rate_instant,
                "frequency": float(freq_read) if freq_read is not None else None,
                "core_voltage": float(core_volt_read) if core_volt_read is not None else None,
                "error_pct": float(error_pct) if error_pct is not None else None,
                "expected_hashrate": _coerce_float(info.get("expectedHashrate")),
                "input_voltage_mv": input_voltage_read,
            })

            if len(observation_samples) < required_samples:
                stop_event.wait(SAMPLE_INTERVAL)
                continue

            # Observation window complete -> compute window averages
            samples_list = list(observation_samples)

            stats = _summarize_observation(samples_list)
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
            if (
                int(current_frequency) == int(recovery_frequency)
                and int(current_voltage) == int(recovery_voltage)
            ):
                optimizer.note_environment_baseline(tuning_observation)
            optimizer_status = optimizer.status()

            # Track peak hashrate seen so far (window averages)
            if avg_hash_rate > peak_hash_rate:
                peak_hash_rate = float(avg_hash_rate)

            # CSV logging (observation-window averages) -> per-miner file keyed by MAC
            logs_dir = config.get("logs_dir", DEFAULT_LOGS_DIR) or DEFAULT_LOGS_DIR
            csv_path = _metrics_csv_path(runtime_name, runtime_mac or "", logs_dir=logs_dir)
            _append_metrics_to_csv(
                csv_path,
                {
                    "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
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
                    "accepted_delta": tuning_observation.accepted_delta if tuning_observation.accepted_delta is not None else "",
                    "rejected_delta": tuning_observation.rejected_delta if tuning_observation.rejected_delta is not None else "",
                    "optimizer_phase": optimizer_status["phase"],
                    "optimizer_role": optimizer_status["role"],
                    "environment_bucket": optimizer_status["environment_bucket"],
                },
            )

            # Log ONLY the averaged observation (one line per observation window)
            jth_text = f"{avg_j_per_th:.2f} J/TH" if isinstance(avg_j_per_th, (int, float)) and avg_j_per_th is not None else "N/A"
            err_text = f"{err_pct_win:.3f}%" if isinstance(err_pct_win, (int, float)) and err_pct_win is not None else "N/A"

            log_callback(
                f"{bitaxe_ip} -> Observation ({int(refresh_interval)}s, {required_samples} samples): "
                f"AvgFreq {avg_frequency:.0f}MHz | AvgVolt {avg_voltage:.0f}mV | "
                f"AvgTemp {avg_temp:.2f}°C | AvgVR {avg_vr_temp:.2f}°C | "
                f"AvgHash {avg_hash_rate:.0f}/{target_hashrate:.0f} GH/s | "
                f"AvgPower {avg_power:.2f}W | AvgEff {jth_text} | AvgErr {err_text}",
                "info"
            )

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
            if flatline_enabled and not recovery_tracker.policy.enabled:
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
                                applied_ok, applied_msg = apply_system_settings(bitaxe_ip, int(volt_mv), int(freq_mhz))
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
                                restart_msg = restart_bitaxe(bitaxe_ip)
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
                                    )
                                stop_event.wait(SAMPLE_INTERVAL)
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
                                    )
                                stop_event.wait(SAMPLE_INTERVAL)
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
                                stop_event.wait(SAMPLE_INTERVAL)
                                continue

                            if _wait_for_hashrate_recovery(
                                bitaxe_ip,
                                wait_seconds=60,
                                min_hashrate_ghs=recovery_min_hash,
                                stop_event=stop_event,
                            )[0]:
                                log_callback(f"{bitaxe_ip} -> Flatline recovery attempt 1 succeeded. Continuing autotuning.", "warning")
                                stop_event.wait(SAMPLE_INTERVAL)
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
                                stop_event.wait(SAMPLE_INTERVAL)
                                continue

                            if _wait_for_hashrate_recovery(
                                bitaxe_ip,
                                wait_seconds=60,
                                min_hashrate_ghs=recovery_min_hash,
                                stop_event=stop_event,
                            )[0]:
                                log_callback(f"{bitaxe_ip} -> Flatline recovery attempt 2 succeeded. Continuing autotuning.", "warning")
                                stop_event.wait(SAMPLE_INTERVAL)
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
                                    )
                            else:
                                log_callback(
                                    f"{bitaxe_ip} -> Flatline persists after attempt 2, but no suitable ~10% lower profile found in logfile. "
                                    f"Continuing autotuning at {current_frequency}MHz / {current_voltage}mV.",
                                    "error",
                                )

                            stop_event.wait(SAMPLE_INTERVAL)
                            continue

            # ---- Error-rate based recovery (stability) ----
            try:
                max_error_pct = float(miner_cfg.get("max_error_pct", DEFAULT_MAX_ERROR_PCT))
            except (TypeError, ValueError):
                max_error_pct = DEFAULT_MAX_ERROR_PCT
            if not max_error_pct or max_error_pct <= 0:
                max_error_pct = DEFAULT_MAX_ERROR_PCT

            # Enter error-recovery mode if average error exceeds the configured maximum.
            if err_pct_win is not None and (not error_recovery_mode) and err_pct_win > max_error_pct:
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
            if error_recovery_mode and err_pct_win is not None and error_recovery_target is not None and err_pct_win <= error_recovery_target:
                log_callback(
                    f"{bitaxe_ip} -> AvgErr {err_pct_win:.3f}% <= target {error_recovery_target:.3f}%. Exiting error-recovery mode.",
                    "info",
                )
                error_recovery_mode = False
                error_recovery_target = None
                error_recovery_frequency_steps = 0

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
            new_voltage, new_frequency = current_voltage, current_frequency
            decision_note = None
            optimizer_managed_change = False
            # True when the undervolt-recovery ladder itself lowers frequency, so
            # the "reduced frequency -> exit undervolt mode" rule below doesn't
            # cancel the ladder after its first step.
            undervolt_freq_step = False

            # 1) Hashrate/domain recovery is frequency-first. A drop is not unique
            # evidence of undervoltage, so voltage is never added blindly here.
            if undervolt_mode and undervolt_target_hash is not None:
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

            # 2) Normal tuning logic (only if not in undervoltage mode)
            if not stop_event.is_set() and (not undervolt_mode):
                if avg_power > max_watts or avg_temp > max_temp or avg_vr_temp > max_vr_temp:
                    # Average limits exceeded -> step down
                    reason_text = _format_exceeded_safety(avg_power, avg_temp, avg_vr_temp, max_watts, max_temp, max_vr_temp)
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
                        current_frequency != recovery_frequency
                        or current_voltage != recovery_voltage
                    ):
                        new_frequency = recovery_frequency
                        new_voltage = recovery_voltage
                        decision_note = (
                            f"{bitaxe_ip} -> {lock_name.capitalize()} active for another "
                            f"{remaining}s. Returning to the safe profile "
                            f"{new_frequency}MHz/{new_voltage}mV."
                        )
                    else:
                        decision_note = (
                            f"{bitaxe_ip} -> {lock_name.capitalize()} active for another "
                            f"{remaining}s. Holding the verified safe profile."
                        )

                elif (
                    optimizer.policy.enabled
                    and optimizer.role == TrialRole.CHALLENGER
                    and can_optimize_now
                    and current_frequency >= min_freq
                ):
                    # A-B-A already has a safer response for a bad challenger:
                    # return directly to the known champion. Do that before the
                    # generic error ladder can walk through unqualified intermediate
                    # clocks and discard the trial's useful rejection evidence.
                    optimizer_decision = optimizer.observe(
                        tuning_observation,
                        can_optimize=True,
                        runtime_max_frequency=effective_max_frequency,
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
                        and avg_power < (max_watts * 0.90)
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
                        and avg_fan_speed is not None
                        and avg_fan_speed < 90.0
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
                    elif error_recovery_frequency_steps > 0 and electrical_headroom and current_voltage < max_volt:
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
                    optimizer.policy.enabled
                    and (not error_recovery_mode)
                    and can_optimize_now
                    and current_frequency >= min_freq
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

                elif (
                    (not error_recovery_mode)
                    and can_optimize_now
                    and avg_temp < (max_temp - max(2.0, temp_tolerance))
                    and avg_power < (max_watts * 0.95)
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
                    and avg_fan_speed is not None
                    and (
                        current_frequency < min_freq
                        or avg_fan_speed < 90.0
                    )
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
                        and avg_power < (max_watts * 0.90)
                        and avg_temp < (
                            max_temp - max(3.0, temp_tolerance * 2.0)
                        )
                        and (
                            max_vr_temp == float("inf")
                            or avg_vr_temp
                            < (max_vr_temp - max(3.0, temp_tolerance * 2.0))
                        )
                        and avg_fan_speed < 90.0
                        and (
                            not quarantine_active
                            or current_frequency < effective_max_frequency
                        )
                    )

                    if current_frequency < min_freq:
                        # Safe startup/recovery profiles may deliberately sit
                        # below the optimization floor. Re-enter that range in
                        # bounded steps while maintaining an appropriate voltage.
                        ramp_step = max(
                            frequency_step,
                            recovery_tracker.policy.derate_step_mhz,
                        )
                        candidate_frequency = min(
                            min_freq,
                            current_frequency + ramp_step,
                            effective_max_frequency,
                        )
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
                                    decision_note = (
                                        f"{bitaxe_ip} -> Safe-start ramp: stepping to "
                                        f"{new_frequency}MHz/{new_voltage}mV."
                                    )
                        elif current_voltage < min_volt:
                            if can_increase_volt:
                                new_voltage = min(
                                    min_volt,
                                    current_voltage + voltage_step,
                                )
                                decision_note = (
                                    f"{bitaxe_ip} -> Safe-start ramp: preparing voltage "
                                    f"margin at {new_voltage}mV before raising frequency."
                                )
                            else:
                                decision_note = (
                                    f"{bitaxe_ip} -> Safe-start ramp requires more "
                                    "voltage margin, but thermal/electrical headroom "
                                    "is insufficient. Holding."
                                )
                        else:
                            new_frequency = candidate_frequency
                            decision_note = (
                                f"{bitaxe_ip} -> Safe-start ramp: increasing frequency "
                                f"to {new_frequency}MHz."
                            )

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
                        new_frequency = min(current_frequency + frequency_step, effective_max_frequency)
                        decision_note = f"{bitaxe_ip} -> Headroom available. Increasing frequency to {new_frequency}MHz."

                    elif can_increase_volt:
                        new_voltage = min(current_voltage + voltage_step, max_volt)
                        decision_note = f"{bitaxe_ip} -> Headroom available. Increasing voltage to {new_voltage}mV."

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

            # Apply changes (if any)
            old_freq = current_frequency
            changed = (int(new_voltage) != int(current_voltage)) or (int(new_frequency) != int(current_frequency))

            if decision_note:
                # Log the decision note (once per window)
                log_callback(decision_note, "info" if "Holding" in decision_note or "No adjustment" in decision_note else "warning" if "Dropping" in decision_note or "Stepping down" in decision_note else "info")

            if changed:
                applied_ok, applied_settings = apply_system_settings(bitaxe_ip, int(new_voltage), int(new_frequency))
                log_callback(applied_settings, "info" if applied_ok else "error")
                if applied_ok:
                    current_voltage, current_frequency = int(new_voltage), int(new_frequency)
                    last_setting_change_time = time.time()
                    if not optimizer_managed_change:
                        optimizer.reset(
                            OperatingPoint(
                                int(current_frequency), int(current_voltage)
                            ),
                            "safety/recovery/startup logic changed the operating point",
                        )
                    if error_recovery_mode and current_frequency < old_freq:
                        error_recovery_frequency_steps += 1
                elif optimizer_managed_change:
                    optimizer.reset(
                        OperatingPoint(
                            int(current_frequency), int(current_voltage)
                        ),
                        "optimizer setting write failed; trial evidence discarded",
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
            stop_event.wait(SAMPLE_INTERVAL)

        except Exception as e:
            log_callback(f"{bitaxe_ip} -> UNCAUGHT ERROR: {str(e)}", "error")
            stop_event.wait(SAMPLE_INTERVAL)

    with _active_recovery_tracker_lock:
        if _active_recovery_trackers.get(bitaxe_ip) is recovery_tracker:
            _active_recovery_trackers.pop(bitaxe_ip, None)
    with _active_hypertune_lock:
        if _active_hypertune_controllers.get(bitaxe_ip) is optimizer:
            _active_hypertune_controllers.pop(bitaxe_ip, None)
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

        csv_path = _find_metrics_csv_for_mac(mac, logs_dir=logs_dir)
        if not csv_path or not os.path.exists(csv_path):
            skipped.append({"name": name, "mac": mac, "ip": ip, "reason": "no logfile"})
            continue

        best = _select_best_settings_from_metrics_csv(
            csv_path,
            goal=goal,
            min_freq=m.get("min_freq"),
            max_freq=m.get("max_freq"),
            min_volt=m.get("min_volt"),
            max_volt=m.get("max_volt"),
            max_temp=m.get("max_temp"),
            max_watts=m.get("max_watts"),
            max_vr_temp=m.get("max_vr_temp"),
            max_error_pct=m.get("max_error_pct", DEFAULT_MAX_ERROR_PCT),
            efficiency_hashrate_tolerance_pct=cfg.get(
                "hypertune_efficiency_hashrate_tolerance_pct", 0.0
            ),
            min_profile_visits=cfg.get("hypertune_challenger_confirmations", 2),
        )

        if not best:
            skipped.append({"name": name, "mac": mac, "ip": ip, "reason": "no usable rows"})
            continue

        # Apply
        if callable(log_callback):
            log_callback(
                f"{ip} -> Applying best settings ({goal}) from {os.path.basename(csv_path)}: "
                f"{best['frequency_mhz']} MHz / {best['voltage_mv']} mV "
                f"(rounded hash {best['rounded_hash']} GH/s, rounded eff {best['rounded_eff']:.2f} J/TH)",
                "success",
            )

        applied_ok, msg = apply_system_settings(
            ip,
            int(best["voltage_mv"]),
            int(best["frequency_mhz"]),
        )
        if callable(log_callback):
            log_callback(msg, "info" if applied_ok else "error")

        if not applied_ok:
            skipped.append({
                "name": name,
                "mac": mac,
                "ip": ip,
                "reason": "settings update failed",
            })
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

    normalized_miners = []
    for miner in miners:
        try:
            normalized_miners.append(validate_tuning_settings(miner))
        except ValueError as exc:
            name = miner.get("nickname") or miner.get("ip") or "unknown miner"
            log_callback(f"Invalid settings for {name}: {exc}", "error")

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
        ), daemon=True)

        thread.start()
        threads.append(thread)

    return threads  # Return thread references to manage later
