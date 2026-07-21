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
    save_config,
    get_miners,
    get_miner_defaults,
    detect_miners,
    _normalize_mac,
    _derive_type_from_info,
    DEFAULT_MAX_ERROR_PCT,
)
import pandas as pd

# Load global configuration
config = load_config()
VOLTAGE_STEP = config["voltage_step"]
FREQUENCY_STEP = config["frequency_step"]
MONITOR_INTERVAL = config["monitor_interval"]
TEMP_TOLERANCE = config["temp_tolerance"]

# Global Running Flag
running = True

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
]
# ---- Outlier filtering for metrics CSV selection ----
# These protect against bad telemetry rows (e.g., impossible PH/s readings).
# Values are in GH/s and J/TH.
MAX_REASONABLE_HASHRATE_GHS = 20000  # 20 TH/s cap (Bitaxe is far below this)
MIN_REASONABLE_J_PER_TH = 1.0        # below this is almost certainly bad telemetry
MAX_REASONABLE_J_PER_TH = 500.0      # absurdly inefficient rows are ignored

DEFAULT_LOGS_DIR = "logs"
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
            try:
                _migrate_metrics_csv(csv_path)
            except Exception:
                # If migration fails, continue appending; the file will still be readable.
                pass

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


def _load_metrics_candidates(csv_path, min_freq=None, max_freq=None, min_volt=None, max_volt=None):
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
            freq = _coerce_float(row.get("frequency_mhz"))
            volt = _coerce_float(row.get("voltage_mv"))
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

            # Efficiency sanity (ignore obviously broken values)
            if j is not None and (j < MIN_REASONABLE_J_PER_TH or j > MAX_REASONABLE_J_PER_TH):
                continue

            raw.append({
                "freq": freq,
                "volt": volt,
                "hash": h,
                "joules": j if j is not None else float("inf"),
                "error": err if err is not None else float("inf"),
                "fan": fan if fan is not None else float("inf"),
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
        h_hi = (h_med + 10 * h_mad) if (h_med is not None and h_mad > 0) else None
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
    }


def _select_best_settings_from_metrics_csv(
    csv_path: str,
    goal: str = "best_hashrate",
    min_freq=None,
    max_freq=None,
    min_volt=None,
    max_volt=None,
):
    """Select best historical settings from a miner's metrics CSV.

    Goal options:
      - best_hashrate (default): max rounded hashrate, then min rounded J/TH, then min error
      - efficiency: min rounded J/TH, then max rounded hashrate, then min error
      - sound: min average fan speed, then max rounded hashrate, then min rounded J/TH, then min error
    """
    try:
        candidates = _load_metrics_candidates(csv_path, min_freq, max_freq, min_volt, max_volt)
        if not candidates:
            return None

        goal = (goal or "best_hashrate").strip().lower()
        if goal not in ("best_hashrate", "efficiency", "sound"):
            goal = "best_hashrate"

        if goal == "efficiency":
            candidates.sort(key=lambda r: (r["rounded_eff"], -r["rounded_hash"], r["error"]))
        elif goal == "sound":
            candidates.sort(key=lambda r: (r["fan"], -r["rounded_hash"], r["rounded_eff"], r["error"]))
        else:
            candidates.sort(key=lambda r: (-r["rounded_hash"], r["rounded_eff"], r["error"]))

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
            for c in _load_metrics_candidates(csv_path, min_freq, max_freq, min_volt, max_volt)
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

        # If still nothing, pick the closest point overall (but still prioritize efficiency)
        if not chosen:
            chosen = candidates_all

        # Sort: best efficiency, then closest to target, then lowest error, then highest rounded hash
        chosen.sort(key=lambda c: (c["rounded_eff"], c["abs_diff"], c["error"], -c["rounded_hash"]))
        best = chosen[0]

        result = _metrics_result(best)
        result["abs_diff"] = float(best["abs_diff"])
        return result
    except Exception:
        return None


def _wait_for_hashrate_recovery(
    bitaxe_ip: str,
    wait_seconds: float = 60.0,
    min_hashrate_ghs: float = 1000.0,
    poll_interval: float = 5.0,
) -> bool:
    """Wait up to wait_seconds for the miner to recover after a reboot.

    Recovery criteria (per your spec):
      - hashrate >= min_hashrate_ghs (default 1000 GH/s)
        OR
      - shares are increasing (accepted + rejected increases across polls)

    This is used during flatline recovery after a reboot.
    """
    try:
        end = time.monotonic() + float(wait_seconds)
    except Exception:
        end = time.monotonic() + 60.0

    prev_total_shares = None

    while running and time.monotonic() < end:
        info = get_system_info(bitaxe_ip)
        if isinstance(info, dict):
            # 1) Hashrate threshold
            try:
                h = info.get("hashRate")
                if h is None:
                    h = info.get("hashRate_1m")
                h = float(h or 0.0)
                if h >= float(min_hashrate_ghs):
                    return True
            except Exception:
                pass

            # 2) Shares increasing (accepted+rejected)
            try:
                acc = None
                rej = None
                try:
                    # Prefer the shared key lists used elsewhere in the script when available.
                    acc = _get_first_int(info, _ACCEPTED_KEYS)
                    rej = _get_first_int(info, _REJECTED_KEYS)
                except Exception:
                    acc = info.get("sharesAccepted")
                    rej = info.get("sharesRejected")

                acc_i = int(acc) if acc not in (None, "") else None
                rej_i = int(rej) if rej not in (None, "") else None
                if acc_i is not None or rej_i is not None:
                    total = (acc_i or 0) + (rej_i or 0)
                    if prev_total_shares is None:
                        prev_total_shares = total
                    else:
                        # Counters can reset on reboot; treat a drop as "new baseline"
                        if total < prev_total_shares:
                            prev_total_shares = total
                        elif total > prev_total_shares:
                            return True
                        else:
                            prev_total_shares = total
            except Exception:
                pass

        time.sleep(poll_interval)
    return False

def load_scaling_table():
    try:
        df = pd.read_csv("cpu_voltage_scaling_safeguards.csv")
        df = df.rename(columns=lambda x: x.strip().lower().replace(" ", "_"))
        df = df.sort_values(by="frequency_(mhz)").reset_index(drop=True)
        return df.to_dict(orient="records")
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
        response = requests.get(f"http://{bitaxe_ip}/api/system/info", timeout=10)
        response.raise_for_status()
        return response.json()
    except requests.exceptions.RequestException as e:
        return f"Error fetching system info from {bitaxe_ip}: {e}"

def apply_system_settings(bitaxe_ip, core_voltage, frequency):
    """Set system parameters via Bitaxe API. Returns (success, message)."""
    settings = {"coreVoltage": core_voltage, "frequency": frequency}
    try:
        response = requests.patch(f"http://{bitaxe_ip}/api/system", json=settings, timeout=10)
        response.raise_for_status()
        return True, f"{bitaxe_ip} -> Applied settings: Voltage = {core_voltage}mV, Frequency = {frequency}MHz"
    except requests.exceptions.RequestException as e:
        return False, f"{bitaxe_ip} -> Error setting system settings: {e}"

def set_system_settings(bitaxe_ip, core_voltage, frequency):
    """Set system parameters via Bitaxe API dynamically (message-only wrapper)."""
    return apply_system_settings(bitaxe_ip, core_voltage, frequency)[1]

def restart_bitaxe(bitaxe_ip):
    """Restart the Bitaxe using the API."""
    try:
        response = requests.post(f"http://{bitaxe_ip}/api/system/restart", timeout=10)
        response.raise_for_status()
        return f"{bitaxe_ip} -> Restart initiated."
    except requests.exceptions.RequestException as e:
        return f"{bitaxe_ip} -> Error restarting system: {e}"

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
        return float(value)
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

    # Average per-domain hashrate (best-effort, from hashrateMonitor.asics[0].domains)
    domains_lists = [s.get("domains") for s in samples if isinstance(s.get("domains"), list) and s.get("domains")]
    avg_domains = None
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
        "avg_power": avg_power,
        "avg_fan_speed": avg_fan_speed,
        "avg_domains": avg_domains,
        "avg_j_per_th": avg_j_per_th,
        "err_rate": err_rate,
        "err_pct": err_pct,
        "avg_frequency": avg_frequency,
        "avg_voltage": avg_voltage,

    }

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
    try:
        if target_hashrate and target_hashrate > 0 and avg_hash_rate >= target_hashrate:
            return "target"
    except Exception:
        pass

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
    try:
        temp_limit = float(max_temp) - float(temp_tolerance)
        if temp_limit > 0:
            ratios.append((avg_temp / temp_limit, "temperature"))
    except Exception:
        pass
    try:
        if float(max_watts) > 0:
            ratios.append((avg_power / float(max_watts), "power"))
    except Exception:
        pass
    try:
        if max_vr_temp not in (None, "", float("inf")) and float(max_vr_temp) > 0:
            ratios.append((avg_vr_temp / float(max_vr_temp), "vr_temp"))
    except Exception:
        pass

    if not ratios:
        return "unknown"

    ratios.sort(key=lambda x: x[0], reverse=True)
    return ratios[0][1]


def _format_exceeded_safety(power, temp, vr_temp, max_watts, max_temp, max_vr_temp) -> str:
    reasons = []
    try:
        if power is not None and max_watts not in (None, "") and float(power) > float(max_watts):
            reasons.append(f"power {float(power):.2f}W>{float(max_watts):.2f}W")
    except Exception:
        pass
    try:
        if temp is not None and max_temp not in (None, "") and float(temp) > float(max_temp):
            reasons.append(f"temp {float(temp):.2f}°C>{float(max_temp):.2f}°C")
    except Exception:
        pass
    try:
        if max_vr_temp not in (None, "", float("inf")) and vr_temp is not None and float(vr_temp) > float(max_vr_temp):
            reasons.append(f"vr {float(vr_temp):.2f}°C>{float(max_vr_temp):.2f}°C")
    except Exception:
        pass
    return "; ".join(reasons) if reasons else "unknown"


def monitor_and_adjust(bitaxe_ip, bitaxe_type, interval, log_callback,
                       min_freq, max_freq, min_volt, max_volt,
                       max_temp, max_watts, start_freq=None, start_volt=None, max_vr_temp=None,
                       bitaxe_mac=None, bitaxe_name=None):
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
    global running

    running = True

    # Load scaling table and config
    scaling_table = load_scaling_table()
    config = load_config()
    enforce_tiers = config.get("enforce_safe_pairing", False)
    tier_list = scaling_table if enforce_tiers else []

    # Flatline detection (window-average based)
    # We only execute the "search log, apply best, reboot, stop" procedure when
    # flatline is detected while at max frequency OR max voltage.
    # A window of at least 2 is required for the spread check to be meaningful.
    window_hashrate_history = []
    flatline_repeat_count = max(2, int(config.get("flatline_hashrate_repeat_count", 5) or 5))
    flatline_enabled = bool(config.get("flatline_detection_enabled", True))

    required_fields = [min_freq, max_freq, min_volt, max_volt, max_temp, max_watts]
    if any(value is None or value == "" for value in required_fields):
        log_callback(f"{bitaxe_ip} -> Missing AutoTuner settings. Skipping tuning.", "error")
        running = False
        return

    # Starting settings for this autotune run
    current_frequency = start_freq if start_freq not in [None, ""] else min_freq
    current_voltage = start_volt if start_volt not in [None, ""] else min_volt

    # Remember original start settings for recovery bounds / defaults
    original_start_frequency = current_frequency
    original_start_voltage = current_voltage

    # Normalize optional VR temp limit (blank => no limit)
    try:
        max_vr_temp = float(max_vr_temp) if max_vr_temp not in (None, "") else float("inf")
    except (TypeError, ValueError):
        max_vr_temp = float("inf")

    frequency_range = max_freq - min_freq
    voltage_range = max_volt - min_volt

    applied_ok, applied_settings = apply_system_settings(bitaxe_ip, current_voltage, current_frequency)
    log_callback(applied_settings, "info" if applied_ok else "error")

    # ---- Settling + observation window ----
    last_setting_change_time = time.time()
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

    last_config_refresh = 0
    config = load_config()

    # Fixed auto-tuner sample interval (seconds)
    SAMPLE_INTERVAL = 5.0

    def _reset_observation():
        observation_samples.clear()

    while running:
        try:
            now = time.time()

            # Periodically reload config so UI changes take effect without restart
            if now - last_config_refresh > 5:
                config = load_config()
                last_config_refresh = now

            voltage_step = config.get("voltage_step", 10)
            frequency_step = config.get("frequency_step", 5)
            temp_tolerance = config.get("temp_tolerance", 2)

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
            if not running:
                break

            if isinstance(info, str):
                log_callback(info, "error")
                time.sleep(SAMPLE_INTERVAL)
                continue

            if not isinstance(info, dict):
                log_callback(f"{bitaxe_ip} -> Unexpected system info format: {info}", "error")
                time.sleep(SAMPLE_INTERVAL)
                continue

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
                changed = False
                if isinstance(miner_cfg, dict) and miner_cfg is not None:
                    if runtime_mac and _normalize_mac(miner_cfg.get("mac")) != runtime_mac:
                        miner_cfg["mac"] = runtime_mac
                        changed = True
                    if miner_cfg.get("ip") != bitaxe_ip:
                        miner_cfg["ip"] = bitaxe_ip
                        changed = True
                    if str(miner_cfg.get("type", "Unknown")).strip().lower() == "unknown":
                        miner_cfg["type"] = _derive_type_from_info(info)
                        changed = True
                    if not miner_cfg.get("nickname") and runtime_name:
                        miner_cfg["nickname"] = runtime_name
                        changed = True
                if changed:
                    save_config(config)
            except Exception:
                pass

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

            # Instantaneous readings. A missing/unparseable ASIC temp is a sensor
            # fault, NOT "cold" - it must trigger the safety step-down below.
            temp = _coerce_float(info.get("temp", None))
            temp_sensor_fault = temp is None
            if temp_sensor_fault:
                temp = 0.0
            vr_temp = _coerce_float(info.get("vrTemp", 0)) or 0.0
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

            hash_rate = _coerce_float(info.get("hashRate", 0)) or 0.0
            power_consumption = _coerce_float(info.get("power", 0)) or 0.0

            # Read frequency/voltage/error for observation stats
            freq_read = _coerce_float(info.get("frequency", None))
            if freq_read is None:
                freq_read = float(current_frequency)

            core_volt_read = _coerce_float(info.get("coreVoltageActual", None))
            if core_volt_read is None:
                core_volt_read = _coerce_float(info.get("coreVoltage", None))
            if core_volt_read is None:
                core_volt_read = float(current_voltage)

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
            if temp_sensor_fault or power_consumption > max_watts or temp > max_temp or vr_temp > max_vr_temp:
                new_voltage, new_frequency = current_voltage, current_frequency

                reason_text = _format_exceeded_safety(power_consumption, temp, vr_temp, max_watts, max_temp, max_vr_temp)
                if temp_sensor_fault:
                    reason_text = f"temp sensor unavailable; {reason_text}" if reason_text != "unknown" else "temp sensor unavailable"

                if tier_list:
                    lower_freq = _find_lower_tier_freq(current_frequency, tier_list)
                    if lower_freq is not None and lower_freq < current_frequency:
                        new_frequency = lower_freq
                        new_voltage = get_tier_voltage_for_freq(new_frequency, tier_list)
                        log_callback(f"{bitaxe_ip} -> Safety limit exceeded ({reason_text}). Dropping to tier: {new_frequency} MHz / {new_voltage} mV", "warning")
                    else:
                        log_callback(f"{bitaxe_ip} -> Safety limit exceeded ({reason_text}) but already at minimum tier. Holding.", "warning")
                else:
                    new_frequency = max(min_freq, current_frequency - frequency_step)
                    new_voltage = max(min_volt, current_voltage - voltage_step)
                    log_callback(f"{bitaxe_ip} -> Safety limit exceeded ({reason_text}). Stepping down to {new_frequency} MHz / {new_voltage} mV", "warning")

                if new_voltage != current_voltage or new_frequency != current_frequency:
                    applied_ok, applied_settings = apply_system_settings(bitaxe_ip, new_voltage, new_frequency)
                    log_callback(applied_settings, "info" if applied_ok else "error")
                    if applied_ok:
                        current_voltage, current_frequency = new_voltage, new_frequency
                    # Reset settle/observation only when something actually changed;
                    # holding at the minimum must not starve the observation window.
                    last_setting_change_time = time.time()
                    _reset_observation()

                undervolt_mode = False
                undervolt_target_hash = None
                time.sleep(SAMPLE_INTERVAL)
                continue

            # ---- Settling period after applying new settings ----
            if now < settle_until:
                # Don't collect samples during settle time; let the miner stabilize
                time.sleep(SAMPLE_INTERVAL)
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
                "domains": domains if isinstance(domains, list) else None,
                "shares_accepted": shares_accepted,
                "shares_rejected": shares_rejected,
                "hw_errors": hw_errors,
                "error_rate_instant": error_rate_instant,
                "frequency": float(freq_read) if freq_read is not None else None,
                "core_voltage": float(core_volt_read) if core_volt_read is not None else None,
                "error_pct": float(error_pct) if error_pct is not None else None,
            })

            if len(observation_samples) < required_samples:
                time.sleep(SAMPLE_INTERVAL)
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

            # ---- Flatline recovery (only when at max freq OR max volt) ----
            # Staged recovery (autotuning continues; no automatic stop):
            #   1) Pick best-known settings from log (highest hashrate, then best efficiency),
            #      reduce frequency by 25 MHz, reboot, and wait up to 60 seconds for hashing to resume.
            #   2) If still not recovered: reduce frequency by another 25 MHz AND reduce voltage by 10 mV,
            #      reboot, and wait up to 60 seconds.
            #   3) If still flatlined: pick a profile roughly 10% below the best hashrate with best efficiency,
            #      apply + reboot, and continue autotuning.
            if flatline_enabled:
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
                                if applied_ok:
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
                                log_callback(restart_bitaxe(bitaxe_ip), "warning")

                            # If we don't have a logfile, fall back to original start settings (but keep autotuning on)
                            if not existing_csv or not os.path.exists(existing_csv):
                                _apply_and_reboot(
                                    int(original_start_frequency),
                                    int(original_start_voltage),
                                    f"Flatline detected at max settings but no logfile found. Using default start settings {original_start_frequency}MHz / {original_start_voltage}mV",
                                )
                                _wait_for_hashrate_recovery(bitaxe_ip, wait_seconds=60, min_hashrate_ghs=recovery_min_hash)
                                time.sleep(SAMPLE_INTERVAL)
                                continue

                            # Best-known profile (highest hashrate, then best efficiency)
                            best = _select_best_settings_from_metrics_csv(
                                existing_csv,
                                goal="best_hashrate",
                                min_freq=min_freq,
                                max_freq=max_freq,
                                min_volt=min_volt,
                                max_volt=max_volt,
                            )
                            if not best:
                                _apply_and_reboot(
                                    int(original_start_frequency),
                                    int(original_start_voltage),
                                    f"Flatline detected at max settings but logfile had no usable rows. Using default start settings {original_start_frequency}MHz / {original_start_voltage}mV",
                                )
                                _wait_for_hashrate_recovery(bitaxe_ip, wait_seconds=60, min_hashrate_ghs=recovery_min_hash)
                                time.sleep(SAMPLE_INTERVAL)
                                continue

                            base_freq = int(best["frequency_mhz"])
                            base_volt = int(best["voltage_mv"])
                            base_hash = float(best.get("hashrate_ghs", 0.0) or 0.0)

                            # Attempt 1: best -25 MHz, same voltage
                            freq1 = max(int(min_freq), base_freq - 25)
                            volt1 = base_volt
                            _apply_and_reboot(
                                freq1,
                                volt1,
                                f"Flatline recovery attempt 1 (best {base_freq}MHz/{base_volt}mV -> {freq1}MHz/{volt1}mV)",
                            )

                            if _wait_for_hashrate_recovery(bitaxe_ip, wait_seconds=60, min_hashrate_ghs=recovery_min_hash):
                                log_callback(f"{bitaxe_ip} -> Flatline recovery attempt 1 succeeded. Continuing autotuning.", "warning")
                                time.sleep(SAMPLE_INTERVAL)
                                continue

                            # Respect a stop request between reboot attempts
                            if not running:
                                continue

                            # Attempt 2: -25 MHz again and -10 mV
                            freq2 = max(int(min_freq), freq1 - 25)
                            volt2 = max(int(min_volt), volt1 - 10)
                            _apply_and_reboot(
                                freq2,
                                volt2,
                                f"Flatline recovery attempt 2 ({freq2}MHz/{volt2}mV)",
                            )

                            if _wait_for_hashrate_recovery(bitaxe_ip, wait_seconds=60, min_hashrate_ghs=recovery_min_hash):
                                log_callback(f"{bitaxe_ip} -> Flatline recovery attempt 2 succeeded. Continuing autotuning.", "warning")
                                time.sleep(SAMPLE_INTERVAL)
                                continue

                            # Respect a stop request between reboot attempts
                            if not running:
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
                                )

                            if safer:
                                sf = int(safer["frequency_mhz"])
                                sv = int(safer["voltage_mv"])
                                _apply_and_reboot(
                                    sf,
                                    sv,
                                    f"Flatline persists after attempt 2. Applying safer profile (~10% below best, target ~{target_hash:.0f} GH/s) {sf}MHz/{sv}mV",
                                )
                                _wait_for_hashrate_recovery(bitaxe_ip, wait_seconds=60, min_hashrate_ghs=recovery_min_hash)
                            else:
                                log_callback(
                                    f"{bitaxe_ip} -> Flatline persists after attempt 2, but no suitable ~10% lower profile found in logfile. "
                                    f"Continuing autotuning at {current_frequency}MHz / {current_voltage}mV.",
                                    "error",
                                )

                            time.sleep(SAMPLE_INTERVAL)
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

            # ---- Hashrate drop / domain imbalance detection ("undervoltage" symptoms) ----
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

            if (not undervolt_mode) and (not error_recovery_mode) and peak_hash_rate > 0:
                dropped = avg_hash_rate < (peak_hash_rate * (1.0 - (drop_pct / 100.0)))
                should_trigger = domains_undervolt or (
                    freq_increase_consecutive_sets >= drop_sets_required and dropped
                )
                if should_trigger:
                    undervolt_mode = True
                    undervolt_target_hash = peak_hash_rate
                    reason = "domain imbalance" if domains_undervolt else "hashrate drop"
                    log_callback(
                        f"{bitaxe_ip} -> Undervoltage suspected ({reason}): avg hashrate {avg_hash_rate:.0f} GH/s "
                        f"below peak {peak_hash_rate:.0f} GH/s. Entering voltage-recovery mode (target {undervolt_target_hash:.0f} GH/s).",
                        "warning",
                    )
                    # Reset counters when entering recovery
                    freq_increase_consecutive_sets = 0

            # ---- Decide next adjustment (based on observation averages) ----
            new_voltage, new_frequency = current_voltage, current_frequency
            decision_note = None
            # True when the undervolt-recovery ladder itself lowers frequency, so
            # the "reduced frequency -> exit undervolt mode" rule below doesn't
            # cancel the ladder after its first step.
            undervolt_freq_step = False

            # 1) If we're in undervoltage recovery, handle that first
            if undervolt_mode and undervolt_target_hash is not None:
                if avg_hash_rate >= undervolt_target_hash:
                    undervolt_mode = False
                    undervolt_target_hash = None
                    decision_note = f"{bitaxe_ip} -> Hashrate recovered to peak. Exiting undervoltage recovery."
                else:
                    if current_voltage < max_volt:
                        new_voltage = min(current_voltage + voltage_step, max_volt)
                        decision_note = (
                            f"{bitaxe_ip} -> Undervoltage recovery: increasing voltage to {new_voltage}mV "
                            f"(target {peak_hash_rate:.0f} GH/s)."
                        )
                    else:
                        # At max voltage, lower frequency until we recover or reach original start frequency
                        if current_frequency > original_start_frequency:
                            new_frequency = max(original_start_frequency, current_frequency - frequency_step)
                            undervolt_freq_step = True
                            decision_note = (
                                f"{bitaxe_ip} -> Undervoltage recovery: at max voltage {max_volt}mV. "
                                f"Lowering frequency to {new_frequency}MHz to recover hashrate."
                            )
                        else:
                            # We are back at the original start frequency and still can't recover.
                            # Pick best historical settings from the miner's metrics CSV (keyed by MAC) and stop autotuning.
                            logs_dir = config.get("logs_dir", DEFAULT_LOGS_DIR) or DEFAULT_LOGS_DIR
                            existing_csv = _find_metrics_csv_for_mac(runtime_mac, logs_dir=logs_dir) or (csv_path if os.path.exists(csv_path) else None)
                            goal = config.get("autotune_goal", "best_hashrate")
                            best = _select_best_settings_from_metrics_csv(
                                existing_csv,
                                goal=goal,
                                min_freq=min_freq,
                                max_freq=max_freq,
                                min_volt=min_volt,
                                max_volt=max_volt,
                            )
                            if best:
                                new_frequency = best["frequency_mhz"]
                                new_voltage = best["voltage_mv"]
                                decision_note = (
                                    f"{bitaxe_ip} -> Undervoltage recovery failed even at start frequency. "
                                    f"Applying best-known settings from CSV: {new_frequency}MHz / {new_voltage}mV "
                                    f"(rounded hash {best['rounded_hash']} GH/s, rounded eff {best['rounded_eff']:.2f} J/TH, err {best.get('error_pct', float('nan')):.3f}%) "
                                    f"and stopping autotuning for this miner."
                                )
                            else:
                                decision_note = (
                                    f"{bitaxe_ip} -> Undervoltage recovery failed and no CSV metrics found. "
                                    f"Stopping autotuning for this miner."
                                )
                                log_callback(decision_note, "error")
                                # Exit only THIS miner's loop; other miners keep tuning.
                                break

                            log_callback(decision_note, "warning")
                            applied_ok, applied_settings = apply_system_settings(bitaxe_ip, int(new_voltage), int(new_frequency))
                            log_callback(applied_settings, "info" if applied_ok else "error")
                            # Exit only THIS miner's loop; other miners keep tuning.
                            break

            # 2) Normal tuning logic (only if not in undervoltage mode)
            if running and (not undervolt_mode):
                if avg_power > max_watts or avg_temp > max_temp or avg_vr_temp > max_vr_temp:
                    # Average limits exceeded -> step down
                    reason_text = _format_exceeded_safety(avg_power, avg_temp, avg_vr_temp, max_watts, max_temp, max_vr_temp)
                    if tier_list:
                        lower_freq = _find_lower_tier_freq(current_frequency, tier_list)
                        if lower_freq is not None and lower_freq < current_frequency:
                            new_frequency = lower_freq
                            new_voltage = get_tier_voltage_for_freq(new_frequency, tier_list)
                            decision_note = f"{bitaxe_ip} -> Avg safety limits exceeded ({reason_text}). Dropping to tier: {new_frequency} MHz / {new_voltage} mV"
                        else:
                            decision_note = f"{bitaxe_ip} -> Avg safety limits exceeded ({reason_text}) but already at minimum tier. Holding."
                    else:
                        new_frequency = max(min_freq, current_frequency - frequency_step)
                        new_voltage = max(min_volt, current_voltage - voltage_step)
                        decision_note = f"{bitaxe_ip} -> Avg safety limits exceeded ({reason_text}). Stepping down to {new_frequency} MHz / {new_voltage} mV"

                elif error_recovery_mode and err_pct_win is not None and error_recovery_target is not None and err_pct_win > error_recovery_target:
                    # High error rate -> stabilize: either lower frequency (if thermally constrained) or raise voltage.
                    asic_hot = False
                    vr_hot = False
                    try:
                        asic_hot = (avg_asic_temp is not None) and (float(avg_asic_temp) >= (float(max_temp) - 2.0))
                    except Exception:
                        asic_hot = False
                    try:
                        if max_vr_temp not in (None, "", float("inf")) and float(max_vr_temp) != float("inf"):
                            vr_hot = (avg_vr_temp is not None) and (float(avg_vr_temp) >= (float(max_vr_temp) - 2.0))
                    except Exception:
                        vr_hot = False

                    target_err = float(error_recovery_target)

                    if asic_hot or vr_hot:
                        if current_frequency > min_freq:
                            new_frequency = max(min_freq, current_frequency - frequency_step)
                            decision_note = (
                                f"{bitaxe_ip} -> AvgErr {err_pct_win:.3f}% > MaxErr {max_error_pct:.3f}%. "
                                f"ASIC/VR near temp limit; lowering frequency to {new_frequency}MHz until AvgErr <= {target_err:.3f}%."
                            )
                        else:
                            decision_note = (
                                f"{bitaxe_ip} -> AvgErr {err_pct_win:.3f}% > MaxErr {max_error_pct:.3f}% "
                                f"but already at min_freq ({min_freq}MHz) while thermally constrained. Holding."
                            )
                    else:
                        if current_voltage < max_volt:
                            new_voltage = min(current_voltage + voltage_step, max_volt)
                            decision_note = (
                                f"{bitaxe_ip} -> AvgErr {err_pct_win:.3f}% > MaxErr {max_error_pct:.3f}%. "
                                f"Increasing voltage to {new_voltage}mV until AvgErr <= {target_err:.3f}%."
                            )
                        elif current_frequency > min_freq:
                            new_frequency = max(min_freq, current_frequency - frequency_step)
                            decision_note = (
                                f"{bitaxe_ip} -> AvgErr {err_pct_win:.3f}% > MaxErr {max_error_pct:.3f}% and already at max_volt ({max_volt}mV). "
                                f"Lowering frequency to {new_frequency}MHz until AvgErr <= {target_err:.3f}%."
                            )
                        else:
                            decision_note = (
                                f"{bitaxe_ip} -> AvgErr {err_pct_win:.3f}% > MaxErr {max_error_pct:.3f}% but cannot adjust (min_freq/max_volt). Holding."
                            )

                elif (not error_recovery_mode) and avg_temp < (max_temp - temp_tolerance) and avg_power < max_watts and avg_hash_rate < target_hashrate:
                    # Headroom -> push upward until we hit configured bounds
                    can_increase_freq = current_frequency < max_freq
                    can_increase_volt = current_voltage < max_volt

                    if tier_list:
                        # With safe pairing enforced, step up along the tier table so
                        # voltage stays paired to frequency (mirrors the step-down path).
                        upper_freq = _find_upper_tier_freq(current_frequency, tier_list)
                        if upper_freq is not None and upper_freq > current_frequency and upper_freq <= max_freq:
                            tier_volt = get_tier_voltage_for_freq(upper_freq, tier_list)
                            if tier_volt is not None and tier_volt <= max_volt:
                                new_frequency = upper_freq
                                new_voltage = tier_volt
                                decision_note = f"{bitaxe_ip} -> Headroom available. Stepping up to tier: {new_frequency} MHz / {new_voltage} mV."
                            else:
                                decision_note = f"{bitaxe_ip} -> Headroom available but next tier needs {tier_volt} mV > max_volt ({max_volt} mV). Holding."
                        else:
                            decision_note = f"{bitaxe_ip} -> Headroom available but already at the highest allowed tier. Holding."

                    elif can_increase_freq and can_increase_volt:
                        # Keep them roughly balanced based on progress through min->max range
                        freq_progress = (current_frequency - min_freq) / frequency_range if frequency_range else 1.0
                        volt_progress = (current_voltage - min_volt) / voltage_range if voltage_range else 1.0

                        if freq_progress <= volt_progress:
                            new_frequency = min(current_frequency + frequency_step, max_freq)
                            decision_note = f"{bitaxe_ip} -> Headroom available. Increasing frequency to {new_frequency}MHz."
                        else:
                            new_voltage = min(current_voltage + voltage_step, max_volt)
                            decision_note = f"{bitaxe_ip} -> Headroom available. Increasing voltage to {new_voltage}mV."

                    elif can_increase_freq:
                        new_frequency = min(current_frequency + frequency_step, max_freq)
                        decision_note = f"{bitaxe_ip} -> Headroom available. Increasing frequency to {new_frequency}MHz."

                    elif can_increase_volt:
                        new_voltage = min(current_voltage + voltage_step, max_volt)
                        decision_note = f"{bitaxe_ip} -> Headroom available. Increasing voltage to {new_voltage}mV."

                    else:
                        limit = _limiting_safety_measure(avg_temp, avg_power, avg_vr_temp, avg_hash_rate, target_hashrate, max_temp, max_watts, max_vr_temp, temp_tolerance, current_frequency, current_voltage, max_freq, max_volt)
                        decision_note = f"{bitaxe_ip} -> Already at configured max_freq ({max_freq}MHz) and max_volt ({max_volt}mV). Holding. Limiting: {limit}."

                else:
                    limit = _limiting_safety_measure(avg_temp, avg_power, avg_vr_temp, avg_hash_rate, target_hashrate, max_temp, max_watts, max_vr_temp, temp_tolerance, current_frequency, current_voltage, max_freq, max_volt)
                    decision_note = f"{bitaxe_ip} -> No adjustment needed based on observation averages. Limiting: {limit}."

            # Apply changes (if any)
            old_freq = current_frequency
            old_volt = current_voltage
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
            time.sleep(SAMPLE_INTERVAL)

        except Exception as e:
            log_callback(f"{bitaxe_ip} -> UNCAUGHT ERROR: {str(e)}", "error")
            time.sleep(SAMPLE_INTERVAL)

    log_callback(f"{bitaxe_ip} -> Autotuning stopped.", "warning")

def stop_autotuning():
    """Stops autotuning miners globally."""
    global running
    running = False

def apply_best_settings_for_all(log_callback=None):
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

        msg = set_system_settings(ip, int(best["voltage_mv"]), int(best["frequency_mhz"]))
        if callable(log_callback):
            log_callback(msg, "info")

        # Persist as start settings for next run
        m["start_freq"] = int(best["frequency_mhz"])
        m["start_volt"] = int(best["voltage_mv"])

        applied.append({"name": name, "mac": mac, "ip": ip, "frequency": int(best["frequency_mhz"]), "voltage": int(best["voltage_mv"])})

    # Save config if we changed anything
    if applied:
        save_config(cfg)

    # Log skips (limited)
    if callable(log_callback) and skipped:
        for s in skipped[:10]:
            ident = s.get("mac") or s.get("ip") or "unknown"
            log_callback(f"Apply-best skipped {s.get('name')} ({ident}): {s.get('reason')}", "warning")
        if len(skipped) > 10:
            log_callback(f"Apply-best skipped {len(skipped) - 10} additional miner(s).", "warning")

    return {"applied": applied, "skipped": skipped}


def start_autotuning_all(log_callback):
    """Starts autotuning for all configured miners."""

    # Note: network scanning requires an explicit IP range (handled in GUI/Web UI).

    miners = get_miners()
    if not miners:
        log_callback("No miners configured. Please add miners in the GUI.", "error")
        return

    threads = []
    for miner in miners:
        thread = threading.Thread(target=monitor_and_adjust, args=(
            miner["ip"], miner["type"], MONITOR_INTERVAL, log_callback,
            miner.get("min_freq"), miner.get("max_freq"),
            miner.get("min_volt"), miner.get("max_volt"),
            miner.get("max_temp"), miner.get("max_watts"),
            miner.get("start_freq"), miner.get("start_volt"),
            miner.get("max_vr_temp")
        ))

        thread.start()
        threads.append(thread)

    return threads  # Return thread references to manage later

