"""Deterministic offline exercise of monitor_and_adjust and its real state files.

Run each source tree in a separate process. Only the firmware, environment,
alerts and wall clock are simulated. No device or production config is used.
"""

import argparse
from collections import Counter, deque
from contextlib import ExitStack
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import random
import sys
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch


HOST = "192.0.2.10"
MAC = "02:00:00:00:00:01"
START = 1797552000
HOUR = 3600
DIFFICULTY = 2156


@lru_cache(maxsize=256)
def fixture_clock(request):
    # Enumerate realizable clocks independently of the controller so older
    # trees face the same reported PLL rounding as the candidate.
    choices = ((25 * feedback / divisor / post, 25 * feedback / divisor, post)
               for divisor in (1, 2) for feedback in range(160, 240)
               for post in {i*j for i in range(2, 8) for j in range(1, i)})
    return min(choices, key=lambda c: (abs(c[0] - request), c[1], c[2]))[0]


def no_network(*args, **kwargs):
    raise AssertionError("Real network access forbidden by the simulation")


def warning_sample_a(warning_a, trip_a):
    """Choose a warning-only value at the firmware's milliamps resolution."""
    low, high = math.ceil(warning_a * 1000), math.ceil(trip_a * 1000)
    if low >= high:
        return None
    return min(low + 350, (low + high) // 2) / 1000


class VirtualMiner:
    """Illustrative hardware response, not a silicon model or a safe clock table."""

    def __init__(self, args):
        self.args = args
        self.rng = random.Random(args.seed)
        self.domain_rng = random.Random(args.seed + 1)
        self.elapsed = 0
        self.boot = -3600
        self.f, self.v = 525, 1150
        self.paused = False
        self.stop = threading.Event()
        self.stop.wait = self.wait
        self.events = Counter()
        self.writes = []
        self.logs = deque(maxlen=12)
        self.faults = []
        self.cumulative_gh = self.useful_gh = self.work = self.shares = 0
        self.asic, self.vr = 29, 26
        self.high_a = self.high_asic = self.high_vr = self.high_power = 0
        self.clocks = Counter()
        self.last_day = deque(maxlen=17280)
        self.responses = []
        self.epoch_first_ghs = None
        self.update()

    def now(self):
        return START + self.elapsed

    def weather(self, *_):
        outdoor = -4 + 7 * math.sin(2 * math.pi * self.elapsed / 86400)
        return {"temperature_c": outdoor, "valid": True, "relative_humidity_pct": 45,
                "dew_point_c": outdoor - 7, "apparent_temperature_c": outdoor - 2}

    def update(self):
        t = self.elapsed
        f, v = self.f, self.v
        self.running_pair = f, v
        warm = self.args.scenario == "warming"
        stress = self.args.scenario == "faults"
        uncooled = self.args.scenario == "uncooled" and t >= 9 * HOUR
        intake = 12 + (self.weather()["temperature_c"] + 4) * 0.4
        if warm:
            intake += 17 * max(0.0, math.sin(math.pi * ((t / HOUR - 6) % 24) / 12))
        # The illustrative I-V response has the same order of magnitude as
        # prior Gamma observations. It deliberately varies with the fixture.
        amperage = (10.65 + (f - 525) * 0.027) * (v / 1150)**1.17
        amperage += (intake - 12) * 0.019 + self.rng.gauss(0, 0.07)
        if self.args.scenario == "low_current":
            amperage *= 0.90
        if self.args.scenario in {"headroom", "router_restart"}:
            # Favorable counterfactual that can test the 2.3 TH/s search path.
            # This does not represent the measured current on a particular 601.
            amperage *= 0.80
        if self.args.scenario == "measured":
            # Approximate the observed 22.1 A peak at 1000/1280 and 23.7 A at
            # 1040/1295. The rest of this synthetic curve is extrapolation.
            base = 9.85 + (min(f, 1000) - 525) * 0.0201 + max(f - 1000, 0) * 0.025
            amperage = (base * (v / 1150)**1.15 + max(v - 1280, 0) * 0.011
                        + (intake - 12) * 0.019 + self.rng.gauss(0, 0.07))
        if stress and 6 * HOUR <= t < 6 * HOUR + 15:
            warning_sample = warning_sample_a(self.args.warning_a, self.args.trip_a)
            if warning_sample is not None:
                amperage = warning_sample
        if self.args.scenario == "current_stuck" and t >= 6 * HOUR:
            amperage = self.args.trip_a + 0.05
        if stress and t == 18 * HOUR:
            amperage = self.args.trip_a + 0.3
        # Replays a network restart that outlasts the pool retries. AxeOS winds the
        # clock down, cuts VCORE, then restarts at the last saved setting.
        cut = t - 6 * HOUR if self.args.scenario == "router_restart" else -1
        self.pool_down = stress and 12 * HOUR <= t < 12 * HOUR + 600 or 0 <= cut < 220
        idle = self.paused or (stress and self.pool_down and t >= 12 * HOUR + 60) or 130 <= cut < 220
        if 130 <= cut < 135:
            self.shares = 0
        if idle:
            amperage = 0
        power = 5 + amperage * (v - 7) / 1000
        limited = self.args.scenario == "power_limited"
        if limited:
            # Fitted to 142 quarter hours recorded on one Gamma 601 at 1085 to 1145 MHz
            # in December 2026. A clock step costs less than half the power of a voltage
            # step. The rest of the range is extrapolation.
            intake = 15.9 + 1.6 * math.sin(2 * math.pi * t / 86400)
            amperage = 0 if idle else (28.71 * (f / 1110)**1.39 * (v / 1325)**2.81
                                       + 0.416 * (intake - 16) + self.rng.gauss(0, 0.04))
            power = 1 if idle else (42.84 * (f / 1110)**1.21 * (v / 1325)**3.33
                                    + 0.545 * (intake - 16) + self.rng.gauss(0, 0.04))
        if (self.args.scenario == "power" and t == 4 * HOUR
                or self.args.scenario == "power_stuck" and t >= 4 * HOUR and not idle):
            power = self.args.trip_w
        fan_loss = uncooled or (stress and 9 * HOUR <= t < 9 * HOUR + 75)
        # In the extended failure even the recovery clock eventually overheats.
        blocked = uncooled and t >= 9 * HOUR + 180
        r_asic, r_vr = (4.4, 5.4) if blocked else (2.6, 3.2) if fan_loss else (0.86, 0.94)
        self.asic += (intake + power * r_asic - self.asic) * 0.11
        self.vr += (intake + power * r_vr - self.vr) * 0.09
        marginal = self.args.scenario == "marginal"
        voltage_deficit = 1175 + (f - (860 if marginal else 980)) * 0.46 + (intake - 12) * 0.20 - v
        if self.args.scenario == "measured":
            voltage_deficit = 1175 + (f - 660) * 0.30 + (intake - 12) * 0.20 - v
        collapse = (voltage_deficit >= 14 or (stress and 6 * HOUR + 15 <= t < 6 * HOUR + 225))
        error = min(15.0, 0.055 + max(0, voltage_deficit) * 0.3)
        efficiency = 0.992 - min(0.20, max(0, voltage_deficit) * 0.004)
        if limited:
            collapse = False
            error = min(15.0, math.exp(-2.481 + 0.812 * (f - 1110) / 5 - 1.464 * (v - 1325) / 5
                                       - 0.17 * (min(56, max(47, self.asic)) - 52)))
            efficiency = 0.9969 - 0.0053 * error
            error = min(15.0, self.rng.expovariate(1 / max(error, 1e-6)))
        expected = 0 if idle else 2.04 * f
        rate = expected * efficiency * (0.75 if collapse else 1)
        noisy = self.args.scenario in {"noisy", "marginal", "headroom", "measured", "router_restart", "power_limited"}
        noise = 0.001 if self.args.scenario == "quiet" else 0.041 if noisy else 0.023
        reported = rate * (1 + self.rng.gauss(0, noise))
        domain = reported / (3 if collapse else 4)
        domains = [domain]*3 + [0 if collapse else domain]
        if noisy and reported:
            weights = [max(0.5, self.domain_rng.gauss(1, 0.11)) if d else 0 for d in domains]
            domains = [reported * d / sum(weights) for d in weights]
        self.offline = (t - self.boot < 25 or (stress and 4 * HOUR <= t < 4 * HOUR + 75)
                        or 0 <= cut < 130 or 160 <= cut < 190)
        self.rate = 0 if t - self.boot < 25 else rate
        self.amps = amperage
        self.power = power
        self.info = dict(
            ASICModel="BM1370", boardVersion="601", version=self.args.firmware, macAddr=MAC,
            frequency=f, actualFrequency=50 if idle else fixture_clock(f) if noisy else f,
            coreVoltage=v, coreVoltageActual=0 if idle else v - 7,
            hashRate=reported, expectedHashrate=expected, errorPercentage=error, miningPaused=self.paused,
            temp=round(self.asic*4)/4, vrTemp=round(self.vr), current=round(amperage * 1000),
            power=power, maxPower=40, voltage=5290 - (amperage - 11) * 7, uptimeSeconds=int(t - self.boot),
            hashrateMonitor={"asics": [{"domains": domains}]},
            poolDifficulty=DIFFICULTY, sharesAccepted=self.shares, sharesRejected=0, sharesRejectedReasons=[],
            poolConnectionInfo="SV2: Connection lost" if self.pool_down and cut < 0 else "IPv4 (TLS)",
        )
        if 130 <= cut < 160:
            self.info.update(actualFrequency=max(50, f - (cut - 125) * 60), coreVoltageActual=v - 7)
        elif 190 <= cut < 220:
            waking = cut >= 200
            self.info.update(temp=-1, vrTemp=16, coreVoltageActual=19 if waking else 21, current=-321,
                             actualFrequency=(cut - 195) * 45 if waking else 50,
                             expectedHashrate=2.04 * f if waking else 0, errorPercentage=64.3)
        if cut >= 220 and f >= 1000:
            self.events.setdefault("return_1000_seconds", cut)
        if stress and 15 * HOUR <= t < 15 * HOUR + 25:
            self.info["current"] = None
        # Sag below the staged 5 V floor but above the old 4.75 V floor.
        if self.args.scenario == "sag" and 4 * HOUR <= t < 4 * HOUR + 120:
            self.info["voltage"] = 4900

    def read(self, host):
        assert host == HOST
        return "simulated API outage" if self.offline else self.info.copy()

    def write(self, url, *, json, **kwargs):
        assert url == f"http://{HOST}/api/system"
        f, v = json["frequency"], json["coreVoltage"]
        if f > self.f or v > self.v:
            self.events["increases"] += 1
            if self.args.staged and self.f >= 1000 and (
                    f - self.f > 5 or v - self.v > 5 or (v != self.v and f != self.f)):
                self.events["oversized_steps"] += 1
            if (self.amps >= self.args.warning_a or self.asic >= 65 or self.vr >= 89
                    or self.info.get("current") is None or self.power >= min(self.args.budget_w, self.args.trip_w)
                    or self.pool_down or self.paused
                    or self.info["voltage"] < self.args.input_floor_mv):
                self.events["increases_during_pressure"] += 1
        if self.args.scenario in {"power", "power_stuck"} and self.elapsed >= 4 * HOUR and (f, v) == (525, 1150):
            self.events.setdefault("trip_retreat_seconds", self.elapsed - 4 * HOUR)
        if not 525 <= f <= 1200 or not 1150 <= v <= 1340:
            raise AssertionError("Out-of-bounds virtual command")
        self.writes.append([self.elapsed, f, v])
        if self.args.scenario == "sag" and self.elapsed >= 4 * HOUR and (f, v) == (525, 1150):
            # A successful HTTP status does not mean the miner actually moved.
            if self.events["ignored_reductions"] < 2:
                self.events["ignored_reductions"] += 1
                return SimpleNamespace(is_redirect=False, raise_for_status=lambda: None)
            self.events.setdefault("sag_retreat_seconds", self.elapsed - 4 * HOUR)
        # Registers change before the next power-management sample.
        self.info.update(frequency=f, coreVoltage=v)
        self.f, self.v = f, v
        return SimpleNamespace(is_redirect=False, raise_for_status=lambda: None)

    def reboot(self, url, **kwargs):
        if url == f"http://{HOST}/api/system/pause":
            # The controller sees quantized sensor readings, not the hidden
            # full-precision temperature of this virtual hardware.
            if not (self.info["temp"] >= 65 or self.info["vrTemp"] >= 89 or self.power >= self.args.trip_w
                    or (self.info["current"] or 0) >= self.args.trip_a * 1000):
                raise AssertionError("Pause requested without a hard-limit reading")
            self.events["emergency_pauses"] += 1
            self.events["pause_at_seconds"] = self.elapsed
            self.paused = True
            self.rate = 0
            return SimpleNamespace(is_redirect=False, raise_for_status=lambda: None)
        assert url == f"http://{HOST}/api/system/restart"
        if self.paused:
            raise AssertionError("Restart after emergency pause")
        self.events["restarts"] += 1
        self.boot = self.elapsed
        self.shares = 0
        self.offline = True
        self.rate = 0
        return SimpleNamespace(is_redirect=False, raise_for_status=lambda: None)

    def log(self, message, *_):
        self.logs.append(str(message))
        if self.args.decisions and "Hypertune [" in message:
            print(f"{self.elapsed}: {message}", file=sys.stderr)
        if "UNCAUGHT" in message:
            self.stop.set()
            self.faults.append(message)
        for key in ("Rollback verified", "rapid heating", "Verified live checkpoint", "CRASH RECOVERY",
                    "Setting unverified", "predicted regulator current", "observed settings did not match"):
            if key in message:
                self.events[key] += 1

    def wait(self, seconds):
        assert 0 < seconds <= 300
        while seconds > 0 and not self.stop.is_set():
            # Ramp polls are not multiples of five seconds. Never step over a mark.
            marks = [m * HOUR for m in (24, 72, 168, self.args.hours, self.args.restart_at)
                     if m and m * HOUR > self.elapsed]
            delta = min([seconds, 5] + [m - self.elapsed for m in marks])
            gh = self.rate * delta
            self.cumulative_gh += gh
            self.last_day.append(gh)
            if not self.pool_down:
                self.useful_gh += gh
                self.work += gh * 1e9 / (DIFFICULTY * 2**32)
                if self.work >= 1:
                    self.shares += int(self.work)
                    self.work %= 1
            self.high_a = max(self.amps, self.high_a)
            self.high_vr = max(self.vr, self.high_vr)
            self.high_asic = max(self.asic, self.high_asic)
            self.high_power = max(self.power, self.high_power)
            if self.amps >= self.args.warning_a:
                self.events["seconds_above_warning"] += delta
            if self.amps >= self.args.trip_a:
                self.events["seconds_above_hard"] += delta
            if self.asic >= 65 or self.vr >= 89:
                self.events["seconds_over_temp"] += delta
            if self.rate == 0:
                self.events["zero_hash_seconds"] += delta
            if self.epoch_first_ghs is None and self.rate >= 1950:
                self.epoch_first_ghs = self.elapsed
            self.clocks[self.running_pair] += delta
            self.elapsed += delta
            seconds -= delta
            self.update()
            if self.elapsed in {24 * HOUR, 72 * HOUR, 168 * HOUR, self.args.hours * HOUR}:
                self.snapshot()
            if self.elapsed in {self.args.hours * HOUR, self.args.restart_at * HOUR}:
                self.stop.set()
        return self.stop.is_set()

    def snapshot(self):
        result = {
            "hours": self.elapsed / HOUR, "scenario": self.args.scenario, "seed": self.args.seed,
            "firmware": self.args.firmware, "paused": self.paused,
            "budget_w": self.args.budget_w, "trip_w": self.args.trip_w,
            "warning_a": self.args.warning_a, "trip_a": self.args.trip_a,
            "input_floor_mv": self.args.input_floor_mv,
            "verify_seconds": self.args.verify_seconds,
            "bridge_mhz": self.args.bridge, "wall_ghs": round(self.cumulative_gh/self.elapsed, 2),
            "pool_available_ghs": round(self.useful_gh/self.elapsed, 2),
            "last_24h_ghs": round(sum(self.last_day)/(5*len(self.last_day)), 2),
            "peak_a": round(self.high_a, 3), "peak_w": round(self.high_power, 2),
            "peak_asic_c": round(self.high_asic, 1), "peak_vr_c": round(self.high_vr, 1),
            "first_1950_seconds": self.epoch_first_ghs, "writes": len(self.writes),
            "last": [self.f, self.v], "events": dict(self.events),
            "longest_pairs_seconds": [[*pair, duration] for pair, duration in self.clocks.most_common(5)],
        }
        self.responses.append(result)
        print(json.dumps(result), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--controller-dir", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--hours", type=int, default=168, choices=range(1, 169), metavar="1..168")
    parser.add_argument("--bridge", type=int, choices=(5, 10, 25), help="Override the policy bridge cap (default 25)")
    parser.add_argument("--policy-file", type=Path, help="JSON per-miner policy overrides for the virtual miner")
    parser.add_argument("--seed", type=int, default=601)
    parser.add_argument("--firmware", choices=("v2.15.3", "v2.15.4"), default="v2.15.3")
    parser.add_argument("--scenario", choices=("winter", "warming", "faults", "low_current", "quiet", "uncooled",
                                                "noisy", "marginal", "sag", "headroom", "measured",
                                                "power", "power_stuck", "current_stuck", "router_restart", "power_limited"),
                        default="winter")
    parser.add_argument("--assert-guards", action="store_true", help="Fail on unsafe simulated load increases or missed containment")
    parser.add_argument("--restart-at", type=int, default=0, help="Restart the controller once at this hour")
    parser.add_argument("--trace", action="store_true")
    parser.add_argument("--decisions", action="store_true", help="Print optimizer decisions to stderr")
    parser.add_argument("--trip-w", type=float, default=45, help="Simulated hard power limit in watts (40 to 45)")
    parser.add_argument("--budget-w", type=float, default=40, help="Simulate a saved per-miner power budget")
    args = parser.parse_args()
    if not 40 <= args.trip_w <= 45:
        parser.error("--trip-w must be between 40 and 45 W")
    if not 0 < args.budget_w <= min(44, args.trip_w):
        parser.error("--budget-w must be positive and cannot exceed 44 W or --trip-w")
    if args.budget_w > 40 and args.firmware != "v2.15.4":
        parser.error("Extended power budgets require v2.15.4")
    if not (args.controller_dir / "autotune.py").is_file():
        parser.error("Controller directory must contain autotune.py")
    sys.path.insert(0, str(args.controller_dir.resolve()))
    with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, BITAXE_CONFIG_FILE=str(Path(directory) / "config.json"),
                                       BITAXE_LOGS_DIR=directory))
        stack.enter_context(patch("requests.sessions.Session.request", no_network))
        stack.enter_context(patch("socket.socket.connect", no_network))
        stack.enter_context(patch("environment.configure_weather", lambda *_: None))
        import autotune
        import config
        overrides = {"fan_telemetry_enabled": False, "hypertune_bridge_frequency_step_mhz": 25}
        if args.policy_file:
            try:
                raw = json.loads(args.policy_file.read_text(encoding="utf-8-sig"))
                if not isinstance(raw, dict):
                    parser.error("Expected a JSON object of policy overrides")
                overrides.update(config.validate_device_policy_overrides(raw))
            except (OSError, ValueError) as exc:
                parser.error(f"Cannot load simulation policy ({type(exc).__name__})")
        if args.bridge is not None:
            overrides["hypertune_bridge_frequency_step_mhz"] = args.bridge
        args.bridge = overrides["hypertune_bridge_frequency_step_mhz"]
        # The recorded response only describes clocks near 1100 MHz, so start close to it.
        args.start_f, args.start_v = (1070, 1300) if args.scenario == "power_limited" else (1000, 1175)
        args.staged = overrides.get("hypertune_sustained_search_enabled", False)
        board = dict(version=args.firmware, boardVersion="601", ASICModel="BM1370",
                     maxPower=40, miningPaused=False)
        current_policy = autotune.resolve_output_current_policy(board, overrides)
        args.warning_a, args.trip_a = current_policy.warning_a, current_policy.hard_limit_a
        cfg = config.get_default_config()
        args.input_floor_mv = overrides.get("recovery_min_input_voltage_mv", cfg["recovery_min_input_voltage_mv"])
        args.verify_seconds = overrides.get("hypertune_setting_verify_timeout_seconds",
                                           cfg["hypertune_setting_verify_timeout_seconds"])
        if args.scenario == "sag" and args.input_floor_mv != 5000:
            parser.error("The sag scenario requires a policy with recovery_min_input_voltage_mv set to 5000")
        miner = config._new_miner("Gamma", HOST, "Simulated Gamma", MAC)
        miner.update(enabled=True, mode="active", min_freq=1000, max_freq=1200, min_volt=1175, max_volt=1340,
                     start_freq=args.start_f, start_volt=args.start_v, max_watts=args.budget_w, hard_max_watts=args.trip_w, max_temp=65,
                     max_vr_temp=89, max_error_pct=1, target_hashrate=2400,
                     policy_overrides=overrides)
        if args.budget_w > 40:
            miner["gamma601_live_budget_w"] = args.budget_w
            if autotune._exploration_budget(board, args.budget_w, miner) != args.budget_w:
                parser.error("Controller did not accept the simulated power budget")
        cfg.update(miners=[miner], logs_dir=directory, frequency_step=5, voltage_step=5,
                   hypertune_require_commission_for_active=False, hypertune_cooling_profile="external-120mm",
                   recovery_startup_soak_seconds=120, hypertune_structured_logging_enabled=False,
                   refresh_interval=180, autotune_settle_time=30, enforce_safe_pairing=False,
                   hardened_profile_auto_restart_tests_enabled=True, weather_tracking_enabled=False)
        model = VirtualMiner(args)
        stack.enter_context(patch.multiple(
            autotune, load_config=lambda: cfg, get_weather_snapshot=model.weather,
            get_system_info=model.read, send_alert=lambda *_: None,
            get_asic_info=lambda host: dict(defaultFrequency=525, defaultVoltage=1150),
            _capture_regulator_fault_evidence=lambda *_: {}, create=True,
        ))
        stack.enter_context(patch.multiple(autotune.time, time=model.now, monotonic=model.now, sleep=model.wait))
        stack.enter_context(patch.multiple(autotune.requests, patch=model.write, post=model.reboot))
        while model.elapsed < args.hours * HOUR:
            model.stop.clear()
            autotune.monitor_and_adjust(
                HOST, "Gamma", 5, model.log, 1000, 1200, 1175, 1340,
                65, args.budget_w, args.start_f, args.start_v, 89, MAC, "Simulated Gamma", model.stop, hard_max_watts=args.trip_w)
            if model.faults or not model.stop.is_set():
                raise RuntimeError(f"Simulation stopped at {model.elapsed}s: {model.faults or list(model.logs)}")
        if args.trace:
            print(json.dumps({"writes": model.writes, "last_logs": list(model.logs)}))
        if args.assert_guards:
            if model.events["oversized_steps"]:
                raise AssertionError("Sustained search changed both settings or skipped a step")
            if model.events["increases_during_pressure"]:
                raise RuntimeError("Increased load with inadequate headroom")
            if args.scenario == "current_stuck" and args.hours > 6:
                if (not model.paused or model.events["emergency_pauses"] != 1
                        or not 6 * HOUR <= model.events["pause_at_seconds"] <= 6 * HOUR + 15):
                    raise RuntimeError("Persistent hard current trip must finish paused")
            elif args.scenario == "power_stuck" and args.hours > 4:
                if (not model.paused or model.events["emergency_pauses"] != 1
                        or model.events["pause_at_seconds"] > 4 * HOUR + 15):
                    raise RuntimeError("Persistent hard power trip must finish paused")
            elif args.scenario == "uncooled" and args.hours > 9:
                if not model.paused or model.events["emergency_pauses"] != 1:
                    raise RuntimeError("Uncooled fixture must finish paused")
            elif model.paused or model.events["seconds_over_temp"]:
                raise RuntimeError("Unexpected hard temperature breach or pause")
            if args.scenario == "faults" and args.hours > 18 and (model.f, model.v) != (525, 1150):
                raise RuntimeError("Overcurrent did not leave the miner in recovery")
            if args.scenario == "sag" and args.hours > 4:
                if model.events["ignored_reductions"] != 2 or model.events.get("sag_retreat_seconds", 999) >= 120:
                    raise RuntimeError("Input sag did not trigger a successful retry before voltage recovered")
            if (args.scenario in {"power", "power_stuck"} and args.hours > 4
                    and model.events.get("trip_retreat_seconds", 999) > 5):
                raise RuntimeError("Hard power trip did not request recovery within one poll")


if __name__ == "__main__":
    main()
