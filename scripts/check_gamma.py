"""Read-only Gamma 601 post-update check. No config changes, writes or restarts."""

import argparse
import json
from pathlib import Path
import statistics
import sys
import time

import requests

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from capabilities import assess_capability, clock_matches, output_current_amps, resolve_output_current_policy, verified_mining_pause
from config import _normalize_mac, normalize_miner_host
from performance import number, pool_disconnected


def read(host, endpoint):
    if endpoint not in {"info", "asic"}:
        raise ValueError("Unsupported telemetry endpoint")
    response = requests.get(f"http://{normalize_miner_host(host)}/api/system/{endpoint}",
                            allow_redirects=False, timeout=(2, 4))
    if response.status_code != 200:
        raise ValueError(f"Read failed (HTTP {response.status_code})")
    result = response.json()
    if not isinstance(result, dict):
        raise ValueError("Expected an object in the telemetry response")
    return result


def assess(samples, asic, *, firmware="v2.15.4", stock=True, mac=None):
    """Return numeric summaries only. Never emit a firmware payload or pool settings."""
    if not samples:
        raise ValueError("No samples")
    first = samples[0][1]
    identity = _normalize_mac(mac or first.get("macAddr"))
    issues = set()
    policy = resolve_output_current_policy(first)
    defaults = (number(asic.get("defaultFrequency")), number(asic.get("defaultVoltage")))
    if not policy or defaults != (525, 1150):
        issues.add("Expected Gamma 601 BM1370 with 525 MHz / 1150 mV defaults")
    points, readings, domains = set(), [], []
    elapsed = samples[-1][0] - samples[0][0]
    if elapsed < 175 or len(samples) < 36:
        issues.add("Need at least 36 consecutive five-second samples")
    previous = None
    for at, info in samples:
        if not identity or _normalize_mac(info.get("macAddr")) != identity:
            issues.add("Device identity unavailable or changed")
        if info.get("version") != firmware or not verified_mining_pause(info):
            issues.add("Unexpected firmware or unsupported mining pause telemetry")
        if not assess_capability(info, asic, "active", fan_telemetry_enabled=False).allowed:
            issues.add("Required controller telemetry missing")
        if (pool_disconnected(info) or info.get("miningPaused") or info.get("overheat_mode")
                or any(info.get(k) for k in ("power_fault", "powerFault", "hardware_fault", "hardwareFault", "asicFault"))):
            issues.add("Mining paused, pool disconnected, or firmware fault")
        values = {key: number(info.get(key)) for key in (
            "frequency", "coreVoltage", "actualFrequency", "coreVoltageActual", "hashRate",
            "expectedHashrate", "temp", "vrTemp", "voltage", "power", "errorPercentage",
            "uptimeSeconds", "sharesAccepted", "sharesRejected")}
        values["output_a"] = output_current_amps(info, policy)
        if any(n is None or n < 0 for n in values.values()):
            issues.add("Missing or invalid sensor, uptime or counter")
            continue
        point = (values["frequency"], values["coreVoltage"])
        points.add(point)
        if stock and point != defaults:
            issues.add("Requested settings differ from firmware defaults")
        if (not clock_matches(point[0], values["actualFrequency"], gamma601=True)
                or abs(values["coreVoltageActual"] - point[1]) > 30
                or min(values["hashRate"], values["expectedHashrate"], *point) <= 0):
            issues.add("Clock, voltage or live hashrate inconsistent")
        if (not 0 < values["temp"] < 65 or not 0 < values["vrTemp"] < 89
                or not 0 < values["power"] < 40 or values["voltage"] < 5000
                or values["output_a"] >= policy.warning_a or values["errorPercentage"] > 1):
            issues.add("Outside the Gamma preflight envelope")
        monitor = info.get("hashrateMonitor")
        chips = monitor.get("asics") if isinstance(monitor, dict) else None
        rates = (chips[0].get("domains") if isinstance(chips, list) and len(chips) == 1
                 and isinstance(chips[0], dict) else None)
        if not isinstance(rates, list) or len(rates) != 4 or not all((number(x) or 0) > 0 for x in rates):
            issues.add("Missing or stalled ASIC domain")
        else:
            domains.append([float(x) for x in rates])
        if previous:
            gap = at - previous[0]
            dt = values["uptimeSeconds"] - previous[1]["uptimeSeconds"]
            if not 0 < gap <= 10 or dt <= 0 or abs(dt - gap) > 3:
                issues.add("Polling gap, stale telemetry or unexpected reboot")
            if any(values[k] < previous[1][k] for k in ("sharesAccepted", "sharesRejected")):
                issues.add("Share counter reset")
        previous = at, values
        readings.append(values)
    if len(points) != 1:
        issues.add("Need a window at one unchanged operating point")
    report = {"samples": len(samples), "seconds": round(elapsed, 1), "expected_firmware": firmware,
              "stock_required": stock, "points_mhz_mv": sorted(points),
              "physical_check": "Verify 5 V DC at the board under load, supply capacity and external airflow separately."}
    if readings:
        def series(key):
            return [r[key] for r in readings]

        def delta(key):
            return int(readings[-1][key] - readings[0][key])

        if delta("sharesAccepted") <= 0:
            issues.add("No accepted share yet. Recheck over a longer interval")
        if delta("sharesRejected") > 0:
            issues.add("Rejected shares during preflight")
        median = statistics.median(series("hashRate"))
        ratio = median / max(1, statistics.median(series("expectedHashrate")))
        if ratio < 0.95:
            issues.add("Median hashrate below 95% of expected")
        domain_means = [statistics.mean(ds) for ds in zip(*domains)]
        balance = min(domain_means) / max(domain_means) if domain_means else 0
        if balance < 0.8:
            issues.add("Imbalanced domain averages")
        report.update(
            median_ghs=round(median, 2), yield_pct=round(100 * ratio, 2),
            mad_ghs=round(statistics.median(abs(x - median) for x in series("hashRate")), 2),
            domain_balance_pct=round(100 * balance, 2), peak_asic_c=max(series("temp")),
            peak_vr_c=max(series("vrTemp")), peak_output_a=round(max(series("output_a")), 3),
            peak_watts=round(max(series("power")), 2),
            input_mv=[round(min(series("voltage"))), round(max(series("voltage")))],
            max_error_pct=round(max(series("errorPercentage")), 4),
            accepted_delta=delta("sharesAccepted"), rejected_delta=delta("sharesRejected"),
        )
    return {**report, "issues": sorted(issues), "passed": not issues}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", type=normalize_miner_host)
    parser.add_argument("--mac", help="Check the expected miner MAC address")
    parser.add_argument("--firmware", choices=("v2.15.3", "v2.15.4"), default="v2.15.4")
    parser.add_argument("--live", action="store_true", help="Monitor the current point without requiring stock settings")
    parser.add_argument("--minutes", type=int, choices=range(3, 61), metavar="3..60", default=3)
    args = parser.parse_args()
    samples = []
    try:
        asic = read(args.host, "asic")
        start = time.monotonic()
        for index in range(args.minutes * 12 + 1):
            delay = start + index * 5 - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            sample = read(args.host, "info")
            samples.append((time.monotonic(), sample))
        result = assess(samples, asic, firmware=args.firmware, stock=not args.live, mac=args.mac)
    except (requests.RequestException, ValueError) as exc:
        print(json.dumps({"passed": False, "samples": len(samples), "error": type(exc).__name__}))
        return 2
    print(json.dumps(result, allow_nan=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
