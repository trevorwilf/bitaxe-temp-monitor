"""Per-miner wall-clock accounting and qualified operating history.

Polls are integrated into bounded, one-minute records. Missing observations
never extend the last good hashrate. Only small numerical summaries reach disk.
"""

from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import heapq
import json
import math
from pathlib import Path
import sqlite3
import statistics

from capabilities import CHIP_C_PER_W, ROOM_A_PER_C, ROOM_W_PER_C, clock_matches, verified_mining_pause
from silicon import SiliconProfile, silicon_report
from tuning_report import matched_hours, read_notes, summarize


PERIODS = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800}
RETENTION = PERIODS["7d"]
HOUR = PERIODS["1h"]
MAX_POLL_GAP = 12
HOUR_FIELDS = ("observed", "counter_seconds", "accepted", "rejected", "gh", "pool_gh",
               "tracked", "generation_seconds", "changing", "hashing", "recovering", "offline", "pool_down",
               "asic_c", "asic_c_seconds", "vr_c", "vr_c_seconds")
SENSORS = ("asic_c", "vr_c", "amps", "watts")
EVENTS = {
    "outage", "reconnected", "planned_restart", "unexpected_reboot", "controller_start",
    "controller_stop", "reattached", "recovery", "derate", "rollback_verified",
    "rollback_pending", "pool_disconnected", "pool_reconnected", "cooling_warning",
    "share_counter_reset", "current_warning", "current_trip", "clock_discontinuity",
    "emergency_pause", "pause_verified", "current_unavailable", "limits_updated",
}
# A setting left for an update stays worth returning to for this long, unless
# anything but a controller change or a gap in contact happened since.
PARK_MEMORY = 6 * HOUR
PARK_NEUTRAL = {"controller_start", "controller_stop", "reattached", "outage", "reconnected",
                "pool_disconnected", "pool_reconnected", "cooling_warning"}  # The warning has its own check.


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError, OverflowError):
        return None


def pool_disconnected(info):
    """Absent firmware fields mean unknown, not a disconnected pool."""
    # AxeOS can idle the ASIC after exhausting pool retries, leaving the
    # previous connection label in place. Only trust the full stop signature.
    if (not info.get("miningPaused") and not info.get("hardware_fault")
            and number(info.get("expectedHashrate")) == 0
            and 0 < (number(info.get("actualFrequency")) or 0) <= 55
            and (number(info.get("frequency")) or 0) > 100
            and number(info.get("coreVoltageActual")) is not None
            and 0 <= number(info.get("coreVoltageActual")) < 100
            and verified_mining_pause(info)):
        return True
    for key in ("stratumConnected", "isStratumConnected", "poolConnected"):
        if key in info and str(info[key]).lower() in {"false", "0", "disconnected"}:
            return True
    connection = str(info.get("poolConnectionInfo", "")).lower()
    return (str(info.get("stratumStatus", "")).lower() in {"disconnected", "offline"}
            or any(msg in connection for msg in (
                "unreachable", "auth required", "auth failed", "connection lost",
                "not responding", "rejected config", "rejected miner", "internal error",
                "disconnected", "not connected")))


def _reading(now, info, amps, recovery, restarting):
    online = isinstance(info, dict)
    info = info if online else {}
    rate = number(info.get("hashRate"))
    paused = str(info.get("miningPaused")).lower() in {"true", "1"}
    return {
        "at": now, "online": online, "paused": paused,
        "pool_down": pool_disconnected(info), "recovering": recovery,
        "restarting": restarting, "ghs": 0 if paused else rate,
        "accepted": number(info.get("sharesAccepted")), "rejected": number(info.get("sharesRejected")),
        "difficulty": number(info.get("poolDifficulty")), "uptime": number(info.get("uptimeSeconds")),
        "fallback": info.get("isUsingFallbackStratum", info.get("useFallbackStratum")),
        "asic_c": number(info.get("temp")), "vr_c": number(info.get("vrTemp")),
        "amps": number(amps), "watts": number(info.get("power")),
        # A paused miner can repeat old averages and report an idle clock.
        # Keep elapsed time, share counters and board power in the record.
        "error": None if paused else number(info.get("errorPercentage")),
        "os_hour": None if paused else number(info.get("hashRate_1h")),
        "frequency": None if paused else number(info.get("actualFrequency")),
        "voltage": number(info.get("coreVoltage")),
    }


def _integrate(row, sample, seconds, valid):
    row["seconds"] += seconds
    row["tracked"] += seconds
    # Older databases already tracked the previous search controller.
    # Keep this release boundary distinct, including through partial minutes.
    row["generation_seconds"] += seconds
    for key in ("recovering", "restarting"):
        if sample[key]:
            row[key] += seconds
    if not valid:
        return
    if not sample["online"]:
        row["offline"] += seconds
        return
    for key in ("pool_down", "paused"):
        if sample[key]:
            row[key] += seconds
    rate = sample["ghs"]
    if rate is not None and 0 <= rate <= 100000:
        row["observed"] += seconds
        phase = "transition" if sample.get("changing") else "settled"
        row[phase + "_seconds"] += seconds
        row[phase + "_gh"] += rate * seconds
        if sample.get("error") is not None:
            row[phase + "_error"] += sample["error"] * seconds
            row[phase + "_error_seconds"] += seconds
        if sample.get("watts") is not None:
            row[phase + "_wh"] += sample["watts"] * seconds / 3600
        if sample.get("voltage") and sample.get("frequency") and not sample.get("changing"):
            row[f"point_{round(sample['frequency'])}/{round(sample['voltage'])}"] += seconds
        if sample.get("work_stage"):
            row["stage_" + sample["work_stage"]] += seconds
        if sample.get("changing"):
            row["changing"] += seconds
        if rate > 1:
            row["hashing"] += seconds
            row["gh"] += rate * seconds
            if (sample.get("confirmed_clock") and not sample.get("changing")
                    and not sample["recovering"] and not sample["restarting"]):
                row[f"clock_{sample['confirmed_clock']}"] += seconds
            if not sample["pool_down"]:
                row["pool_gh"] += rate * seconds
    for key in SENSORS:
        value = sample[key]
        if value is not None and value >= 0:
            row[key] += value * seconds
            row[key + "_seconds"] += seconds
            row["max_" + key] = max(row["max_" + key], value)


def _shares(row, before, after, seconds, *, include_counts):
    if not (before["online"] and after["online"]):
        return
    if (after["uptime"] is not None and before["uptime"] is not None
            and after["uptime"] < before["uptime"]):
        return "share_counter_reset"
    for k in ("accepted", "rejected"):
        if any(s[k] is None or s[k] < 0 or not s[k].is_integer() for s in (before, after)):
            return
        if after[k] < before[k]:
            return "share_counter_reset"
    # Attribute a counter change only to the end of the poll. Split the
    # coverage interval itself when the two samples straddle a minute.
    accepted = (after["accepted"] - before["accepted"]) if include_counts else 0
    row["accepted"] += accepted
    if include_counts:
        row["rejected"] += after["rejected"] - before["rejected"]
        phase = "transition" if before.get("changing") else "settled"
        row[phase + "_accepted"] += accepted
        row[phase + "_rejected"] += after["rejected"] - before["rejected"]
    row["counter_seconds"] += seconds
    if (before["difficulty"] == after["difficulty"] and 0 < (after["difficulty"] or 0) <= 2**64
            and before["fallback"] == after["fallback"]):
        row["diff_seconds"] += seconds
        row["rated"] += accepted
        row["work_gh"] += accepted * after["difficulty"] * (2**32 / 1e9)


def _combine(total, row, fraction=1.0):
    for key, value in row.items():
        if key.startswith("max_"):
            total[key] = max(total[key], value)
        elif key not in {"start", "end", "os_hour", "os_at"}:
            total[key] += value * fraction


def _summary(row, elapsed):
    elapsed = max(1, elapsed)
    accepted, rejected = row["accepted"], row["rejected"]
    share_total = accepted + rejected
    result = {
        "seconds": round(elapsed), "coverage_pct": round(100 * row["observed"] / elapsed, 2),
        "wall_ghs": round(row["gh"] / elapsed, 2),
        "hashing_ghs": round(row["gh"] / row["hashing"], 2) if row["hashing"] else None,
        "useful_ghs": (round(row["pool_gh"] * accepted / share_total / elapsed, 2)
                       if share_total else None),
        "accepted_work_ghs": round(row["work_gh"] / elapsed, 2) if row["diff_seconds"] else None,
        "accepted": round(accepted), "rejected": round(rejected), "rated": round(row["rated"]),
        "reject_pct": round(rejected * 100 / share_total, 3) if share_total else None,
        "difficulty_coverage_pct": round(row["diff_seconds"] * 100 / elapsed, 2),
        "counter_coverage_pct": round(row["counter_seconds"] * 100 / elapsed, 2),
        "unknown_seconds": round(max(0, elapsed - row["observed"] - row["offline"])),
        "zero_hash_seconds": round(max(0, row["observed"] - row["hashing"])),
    }
    for key in ("recovering", "restarting", "offline", "paused", "pool_down", "hashing"):
        result[key + "_seconds"] = round(row[key])
    for key in SENSORS:
        duration = row[key + "_seconds"]
        result[key] = round(row[key] / duration, 3) if duration else None
        result["max_" + key] = round(row["max_" + key], 3) if duration else None
    return result


def _hour_values(row):
    return {k: v for k, v in row.items() if k in HOUR_FIELDS or k.startswith(
        ("clock_", "settled_", "transition_", "stage_", "point_"))}


def _hour_result(total, end):
    """Reject gaps before rounding. Wall time always includes zeros and reversals."""
    full = total["observed"] >= HOUR - 1e-6
    shares = total["accepted"] + total["rejected"]
    counters = total["counter_seconds"] >= HOUR - 1e-6
    tracked = total["tracked"]
    source = "earlier" if tracked < 1e-6 else "current" if tracked >= HOUR - 1e-6 else "mixed"
    generation = total["generation_seconds"]
    return {
        "start": end - HOUR, "end": end, "controller": source,
        "generation": "earlier" if generation < 1e-6 else "current" if generation >= HOUR - 1e-6 else "mixed",
        "asic_c": round(total["asic_c"] / total["asic_c_seconds"], 2) if total["asic_c_seconds"] >= HOUR - 1e-6 else None,
        "vr_c": round(total["vr_c"] / total["vr_c_seconds"], 2) if total["vr_c_seconds"] >= HOUR - 1e-6 else None,
        "point_seconds": {k[6:]: round(v, 2) for k, v in total.items() if k.startswith("point_") and v > 0.01},
        "stage_seconds": {k[6:]: round(v, 2) for k, v in total.items() if k.startswith("stage_") and v > 0.01},
        "phases": {p: {
            **{k: round(total[p + "_" + k], 3) for k in ("seconds", "gh", "wh", "accepted", "rejected")},
            "error_pct": (round(total[p + "_error"] / total[p + "_error_seconds"], 4)
                          if total[p + "_error_seconds"] > 0.01 else None)
        } for p in ("transition", "settled") if total[p + "_seconds"] > 0.01},
        "complete": bool(full and counters and shares),
        "coverage_pct": round(total["observed"] * 100 / HOUR, 3),
        "counter_coverage_pct": round(total["counter_seconds"] * 100 / HOUR, 3),
        "wall_ghs": round(total["gh"] / HOUR, 2),
        "useful_ghs": (round(total["pool_gh"] * total["accepted"] / shares / HOUR, 2)
                       if full and counters and shares else None),
        "accepted": round(total["accepted"]), "rejected": round(total["rejected"]),
        "changing_seconds": round(total["changing"], 2) if tracked else None,
        "confirmed_seconds": {key[6:]: round(value, 2) for key, value in total.items()
                              if key.startswith("clock_") and value > 1e-6} if tracked else None,
        "zero_hash_seconds": round(total["observed"] - total["hashing"], 2),
        "recovery_seconds": round(total["recovering"], 2),
        "offline_seconds": round(total["offline"], 2),
        "pool_down_seconds": round(total["pool_down"], 2),
    }


def _rolling_hours(rows, now):
    """One pass through closed minutes, with missing minutes left empty."""
    end = int(now // 60) * 60
    # A refresh can precede the first poll across the minute boundary.
    # Keep the last closed minute only while that next poll is still due.
    last_sample = rows[max(rows)].get("end", now) if rows else now
    if last_sample < end and now - last_sample <= MAX_POLL_GAP:
        end -= 60
    start = max(end - RETENTION, min(min(rows, default=end), end - HOUR))
    total, window = Counter(), {}
    independent = []
    result = {"latest": None, "previous": None, "best": None, "earlier": None, "current": None}
    if not rows:
        return dict(result, change_ghs=None)
    for slot in range(start, end, 60):
        old = window.pop(slot - HOUR, None)
        if old:
            total.subtract(old)
            # Dynamic keys would otherwise include every historical setting
            # in every subsequent hour, long after it left the window.
            for key in old:
                if key.startswith(("point_", "clock_", "stage_")) and abs(total[key]) < 1e-8:
                    del total[key]
        if slot in rows:
            window[slot] = _hour_values(rows[slot])
            total.update(window[slot])
        until = slot + 60
        if until - start < HOUR:
            continue
        if until not in (end, end - HOUR) and total["observed"] < HOUR - 1e-6:
            continue
        hour = _hour_result(total, until)
        last = rows.get(slot, {})
        if until <= last.get("os_at", 0) <= until + MAX_POLL_GAP:
            hour.update(axeos_ghs=last["os_hour"], axeos_at=last["os_at"])
            if hour["complete"] and round(last["os_hour"] / 1000, 2) >= 2.27:
                result.setdefault("first_display_227", hour)
        if until == end:
            result["latest"] = hour
        if until == end - HOUR:
            result["previous"] = hour
        if not hour["complete"] or hour["controller"] == "mixed":
            continue
        if until % HOUR == 0:
            independent.append(hour)
        if hour["generation"] != "mixed":
            result.setdefault("release", {})[hour["generation"]] = hour
        result[hour["controller"]] = hour
        if result["best"] is None or hour["useful_ghs"] >= result["best"]["useful_ghs"]:
            result["best"] = hour
    earlier, current = result["earlier"], result["current"]
    result["matched"] = matched_hours(independent)
    result["change_ghs"] = (round(current["useful_ghs"] - earlier["useful_ghs"], 2)
                            if earlier and current else None)
    return result


def _rollup(rows, events, now, period):
    if not rows:
        return {"period": period, "summaries": {}, "series": [], "events": []}
    origin = rows[0]["start"]
    span = PERIODS[period]
    bucket = max(60, span // 180)
    totals = {name: Counter() for name in PERIODS}
    chart = defaultdict(Counter)
    for row in rows:
        start, end = row["start"], min(row["end"], now)
        if end <= start:
            continue
        for name, seconds in PERIODS.items():
            left = max(start, now - seconds)
            if end > left:
                _combine(totals[name], row, (end - left) / (row["end"] - start))
        left = max(start, now - span)
        if end > left:
            _combine(chart[int(start // bucket) * bucket], row, (end - left) / (row["end"] - start))
    summaries = {}
    for name, total in totals.items():
        seconds = PERIODS[name]
        summary = _summary(total, min(seconds, now - origin))
        summary["events"] = dict(Counter(e["kind"] for e in events if e["at"] > now - seconds))
        summaries[name] = summary
    first = max(origin, now - span)
    series = []
    for slot in range(int(first // bucket) * bucket, math.ceil(now), bucket):
        total = chart.get(slot)
        data = {"at": slot}
        if total:
            t = min(now, slot + bucket) - max(first, slot)
            result = _summary(total, t)
            for k in ("wall_ghs", "max_amps", "max_watts", "max_asic_c", "max_vr_c", "coverage_pct"):
                data[k] = result[k]
        series.append(data)
    return {"period": period, "summaries": summaries, "series": series,
            "events": [e for e in events if e["at"] > now - span][-40:][::-1]}


def history_report(path, now, period="24h", live=None, *, device=None, profile=None):
    """Read via a separate handle so web clients cannot interrupt the worker."""
    if period not in PERIODS:
        raise ValueError("Choose 1h, 6h, 24h or 7d.")
    rows, events, decisions, notes = {}, [], [], []
    silicon = None
    if Path(path).is_file():
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
            rows = {k: json.loads(data) for k, data in db.execute(
                "SELECT minute, payload FROM minutes WHERE minute BETWEEN ? AND ?",
                (now - RETENTION - 60, now))}
            events = [dict(at=t, kind=kind, frequency_mhz=f, voltage_mv=v) for t, kind, f, v in db.execute(
                "SELECT at, kind, freq, volt FROM events WHERE at BETWEEN ? AND ? ORDER BY at",
                (now - RETENTION, now))]
            notes = read_notes(db, now - RETENTION, now)
            requests = {n["at"]: n for n in notes if n["kind"] == "request"}
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='decision_hours'").fetchone():
                for t, f, v, payload in db.execute(
                        "SELECT at, freq, volt, payload FROM decision_hours WHERE at BETWEEN ? AND ? "
                        "ORDER BY at DESC LIMIT 40", (now - RETENTION, now)):
                    decisions.append(dict(at=t, frequency_mhz=f, voltage_mv=v,
                                          source=requests.get(t, {}).get("source"), purpose=requests.get(t, {}).get("purpose"),
                                          pending=payload is None and now <= t + HOUR + MAX_POLL_GAP,
                                          result=json.loads(payload) if payload else None))
            try:
                silicon = silicon_report(db, device, now, profile)
            except (sqlite3.Error, ValueError, TypeError, OverflowError):
                silicon = {"warning": "Chip profile temporarily unavailable."}
    if live and live.get("end", 0) > now - RETENTION:
        rows[int(live["start"] // 60) * 60] = live
    result = _rollup([rows[k] for k in sorted(rows)], events, now, period)
    result["hours"] = _rolling_hours(rows, now)
    result["hours"]["decisions"] = decisions
    since = now - PERIODS[period]
    result["observations"] = summarize([n for n in notes if n["at"] >= since],
                                       [e for e in events if e["at"] >= since])
    if silicon:
        result["silicon"] = silicon
    return result


class OperatingHistory:
    """One writer per physical device. History failure must not interrupt protection."""

    def __init__(self, path, context, now, *, learn_silicon=False):
        self.path = path
        self.context = hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()
        self.db = None
        self.silicon = None
        self.previous = None
        self.live = None
        self.last_prune = now
        self.error = None
        self.checkpoint = None
        self.last_qualified = False
        self.streak = 0
        self.last_window = None
        self.points = []
        self.best = None
        self.bands = []
        self.intake_matches = []
        self.load_matches = {}
        self._saved = False
        self._live_proof = None
        self._boundaries = []
        self._work = Counter()
        try:
            Path(path).parent.mkdir(exist_ok=True, parents=True)
            self.db = sqlite3.connect(path, timeout=0.05, isolation_level=None)
            self.db.executescript("""
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;
                CREATE TABLE IF NOT EXISTS minutes (minute INTEGER PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (at REAL, kind TEXT, freq INTEGER, volt INTEGER);
                CREATE INDEX IF NOT EXISTS event_time ON events(at);
                CREATE TABLE IF NOT EXISTS decision_hours (
                    at REAL, freq INTEGER, volt INTEGER, payload TEXT);
                CREATE INDEX IF NOT EXISTS decision_time ON decision_hours(at);
                CREATE TABLE IF NOT EXISTS tuning_notes (
                    at REAL, kind TEXT, freq INTEGER, volt INTEGER, details TEXT);
                CREATE INDEX IF NOT EXISTS tuning_time ON tuning_notes(at);
                CREATE TABLE IF NOT EXISTS checkpoint (id INTEGER PRIMARY KEY, payload TEXT);
                CREATE TABLE IF NOT EXISTS windows (
                    at REAL PRIMARY KEY, context TEXT, freq INTEGER, volt INTEGER,
                    asic REAL, vr REAL, watts REAL, amps REAL, peak REAL,
                    ghs REAL, tail REAL, outdoor REAL, streak INTEGER);
                CREATE INDEX IF NOT EXISTS window_context ON windows(context, at);
                CREATE TABLE IF NOT EXISTS load_observations (
                    at REAL PRIMARY KEY, context TEXT, freq INTEGER, volt INTEGER,
                    intake REAL, vr REAL, peak_a REAL, peak_w REAL, ghs REAL, tail REAL);
                CREATE INDEX IF NOT EXISTS load_context ON load_observations(context, at);
            """)
            self._prune(now)
            self._interrupt_decisions()
            if learn_silicon:
                self.silicon = SiliconProfile(self.db, context, now)
            # Single-use proof. Any later reattachment needs fresh continuous evidence.
            saved = self.db.execute("DELETE FROM checkpoint WHERE id=1 RETURNING payload").fetchone()
            if saved:
                record = json.loads(saved[0])
                if isinstance(record, dict) and record.get("context") == self.context:
                    self.checkpoint = record
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            self._disable(exc)

    def _disable(self, exc):
        self.error = f"History unavailable ({type(exc).__name__})"
        self.checkpoint = None
        self.points = []
        self.intake_matches = []
        self.load_matches = {}
        if self.db:
            self.db.close()
            self.db = None

    def _prune(self, now):
        for table, key in (("minutes", "minute"), ("events", "at"), ("windows", "at"),
                           ("decision_hours", "at"), ("tuning_notes", "at"), ("load_observations", "at")):
            self.db.execute(f"DELETE FROM {table} WHERE {key} < ?", (now - RETENTION - 60,))
        self.last_prune = now

    def event(self, now, kind, point=None):
        if self.db is None or kind not in EVENTS:
            return
        try:
            self.db.execute("INSERT INTO events VALUES (?, ?, ?, ?)",
                            (now, kind, getattr(point, "frequency_mhz", None), getattr(point, "voltage_mv", None)))
        except sqlite3.Error as exc:
            self._disable(exc)

    def _flush(self):
        if self.live and self.db is not None:
            slot = int(self.live["start"] // 60) * 60
            self.db.execute("INSERT OR REPLACE INTO minutes VALUES (?, ?)",
                            (slot, json.dumps(self.live, allow_nan=False, separators=(",", ":"))))
            self.live = None

    def note(self, now, kind, point=None, **data):
        """Use only bounded numeric values and internal labels, never raw API messages."""
        if self.db is not None:
            try:
                self.db.execute("INSERT INTO tuning_notes VALUES (?, ?, ?, ?, ?)",
                    (now, kind, getattr(point, "frequency_mhz", None), getattr(point, "voltage_mv", None),
                     json.dumps(data, allow_nan=False, separators=(",", ":"))))
            except (sqlite3.Error, ValueError, TypeError) as exc:
                self.error = type(exc).__name__

    def decision(self, now, point, *, dispatched, source=None, purpose=None):
        """Start an independent hour at the request, including unsuccessful attempts."""
        if self.db is None:
            return
        try:
            record = self.db.execute("INSERT INTO decision_hours VALUES (?, ?, ?, NULL)",
                                     (now, point.frequency_mhz, point.voltage_mv))
            heapq.heappush(self._boundaries, (now, record.lastrowid, None, dispatched))
            self.note(now, "request", point, source=source, purpose=purpose, dispatched=dispatched)
        except sqlite3.Error as exc:
            self._disable(exc)

    def warmth(self, now):
        """Chip temperature its load does not explain, now and two hours ago. Works across restarts."""
        if self.db is None:
            return None
        found = []
        try:
            for start, end in ((now - 360, now), (now - 7800, now - 6600)):
                values = []
                for (payload,) in self.db.execute("SELECT payload FROM minutes WHERE minute>=? AND minute<?",
                                                  (start, end)):
                    m = json.loads(payload)
                    if min(m.get("settled_seconds", 0), m.get("asic_c_seconds", 0), m.get("watts_seconds", 0)) >= 55:
                        watts = m["watts"] / m["watts_seconds"]
                        values.append((m["asic_c"] / m["asic_c_seconds"] - CHIP_C_PER_W * watts, watts))
                if len(values) < 3:
                    return None
                found.append((statistics.mean(v[0] for v in values), statistics.mean(v[1] for v in values)))
        except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            self.error = type(exc).__name__
            return None
        # The slope is only good enough for similar loads.
        (current, watts), (earlier, before) = found
        return (current, earlier) if abs(watts - before) <= 5 else None

    def unanswered_cooling_warning(self, since, now, limits):
        """A warmer room raises this warning too. Three full windows at a similar load or more, still well
        below both limits, answer it. A clock test or an early step for load can leave the miner one or two
        steps lower for hours, so a similar load allows 10 MHz and 10 mV (about 1.5 W).
        Rapid heating also derates the miner, which callers check themselves."""
        return self.db.execute("""
            SELECT 1 FROM events e WHERE at >= ? AND kind='cooling_warning' AND
            (SELECT COUNT(*) FROM windows w WHERE w.context=? AND w.at > e.at AND w.at <= ?
             AND w.freq >= e.freq - 10 AND w.volt >= e.volt - 10 AND w.asic < ? AND w.vr < ?) < 3 LIMIT 1
        """, (since, self.context, now, limits["asic_c"] - 6, limits["vr_c"] - 10)).fetchone() is not None

    def parked_from(self, now, current, uptime, limits):
        """The tested setting left behind when a worker parked for an update."""
        self.park_waiting = False
        if self.db is None or uptime is None:
            return None
        try:
            notes = self.db.execute(
                "SELECT at,kind,freq,volt,details FROM tuning_notes WHERE at>=? "
                "AND kind IN ('request','readback') ORDER BY at,rowid", (now - PARK_MEMORY,)).fetchall()
            events = self.db.execute("SELECT at,kind FROM events WHERE at>=?", (now - PARK_MEMORY,)).fetchall()
            reached = None
            for index, (at, kind, freq, volt, details) in enumerate(notes):
                if kind == "readback":
                    reached = (freq, volt)
                    continue
                if (json.loads(details).get("purpose") != "maintenance_park" or reached is None
                        or uptime <= now - at
                        # Without a faster clock there is nothing to regain.
                        or reached[0] <= current.frequency_mhz or reached[1] < current.voltage_mv
                        or any(when >= at and event not in PARK_NEUTRAL for when, event in events)
                        or any(row[1] == "readback" and row[2] >= reached[0] for row in notes[index:])):
                    continue
                if self.unanswered_cooling_warning(at, now, limits):
                    self.park_waiting = True  # A few more windows can still answer it.
                    continue
                return type(current)(*reached)
        except (sqlite3.Error, ValueError, TypeError, AttributeError) as exc:
            self.error = type(exc).__name__
        return None

    def _interrupt_decisions(self):
        # SQL NULL means in progress. JSON null means the writer stopped
        # before the hour finished. Never resume across an observation gap.
        self.db.execute("UPDATE decision_hours SET payload='null' WHERE payload IS NULL")
        self._boundaries.clear()
        self._work.clear()

    def _advance_decisions(self, at, sample):
        # Split only at the two edges of each decision. Overlapping hours
        # share one cumulative counter, with no polling or work per open hour.
        while self._boundaries and self._boundaries[0][0] <= at:
            when, key, before, dispatched = heapq.heappop(self._boundaries)
            if before is None:
                if dispatched:
                    sample["changing"] = True
                heapq.heappush(self._boundaries, (when + HOUR, key, self._work.copy(), False))
            else:
                result = _hour_result(self._work - before, when)
                self.db.execute("UPDATE decision_hours SET payload=? WHERE rowid=?",
                                (json.dumps(result, allow_nan=False, separators=(',', ':')), key))
        if not self._boundaries:
            self._work.clear()

    def record(self, now, info, amps, *, recovery=False, restarting=False,
               changing=False, confirmed_clock=None, work_stage=None):
        if self.db is None:
            return
        sample = _reading(now, info, amps, recovery, restarting)
        sample.update(changing=changing, confirmed_clock=confirmed_clock, work_stage=work_stage)
        prior, self.previous = self.previous, sample
        if prior is None:
            return
        gap = now - prior["at"]
        if gap > MAX_POLL_GAP:
            self.note(now, "poll_gap", seconds=round(gap, 3), stage=prior.get("work_stage"),
                      both_online=bool(prior["online"] and sample["online"]))
        if sample["online"] != prior["online"]:
            self.event(now, "reconnected" if sample["online"] else "outage")
        if prior["online"] and sample["online"] and sample["pool_down"] != prior["pool_down"]:
            self.event(now, "pool_disconnected" if sample["pool_down"] else "pool_reconnected")
        if not sample["online"] or sample["pool_down"] or gap > MAX_POLL_GAP or gap <= 0 or not sample["ghs"]:
            self.invalidate()
        if self.db is None:
            return
        try:
            if gap <= 0 or gap > 300:
                self._interrupt_decisions()
                self.event(now, "clock_discontinuity")
                return
            if now - self.last_prune >= 3600:
                self._prune(now)
            start = prior["at"]
            self._advance_decisions(start, prior)
            while start < now:
                slot = int(start // 60) * 60
                end = min(now, slot + 60)
                if self._boundaries:
                    end = min(end, self._boundaries[0][0])
                if self.live and self.live["start"] < slot:
                    self._flush()
                if not self.live:
                    saved = self.db.execute("SELECT payload FROM minutes WHERE minute=?", (slot,)).fetchone()
                    self.live = json.loads(saved[0]) if saved else {"start": start}
                row = Counter(self.live)
                if row.get("end", 0) > start:
                    # Never double count after the system clock moved backward.
                    return
                row["end"] = end
                delta = Counter()
                _integrate(delta, prior, end - start, gap <= MAX_POLL_GAP)
                if gap <= MAX_POLL_GAP:
                    event = _shares(delta, prior, sample, end - start, include_counts=end == now)
                    if event and end == now:
                        self.event(now, event)
                        self.invalidate()
                        if self.db is None:
                            return
                _combine(row, delta)
                if (end == slot + 60 and now - end <= MAX_POLL_GAP
                        and sample["os_hour"] is not None and sample["os_hour"] >= 0):
                    row["os_hour"], row["os_at"] = sample["os_hour"], now
                self.live = dict(row)
                if self._boundaries:
                    self._work.update(_hour_values(delta))
                    self._advance_decisions(end, prior)
                start = end
        except (sqlite3.Error, ValueError, TypeError, OverflowError) as exc:
            self._disable(exc)

    def rebind_limits(self, context):
        """Keep accounting, retire the checkpoint and use only matching new evidence."""
        self.invalidate()
        self.context = hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()
        self.last_qualified = False
        self.points, self.bands, self.best = [], [], None
        self.intake_matches = []
        self.load_matches = {}

    def invalidate(self):
        if self.silicon:
            self.silicon.reset()
        self._clear_checkpoint()

    def _clear_checkpoint(self):
        self.streak = 0
        self._live_proof = None
        self.last_window = None
        self.checkpoint = None
        if self.db and self._saved:
            try:
                self.db.execute("DELETE FROM checkpoint")
                self._saved = False
            except sqlite3.Error as exc:
                self._disable(exc)

    def saved_checkpoint(self):
        """Only return a checkpoint produced by this live writer."""
        if self.db is not None and self._saved and self._live_proof and not self.error:
            return self._live_proof.copy()

    def qualify(self, now, o, *, eligible, uptime=None, allow_checkpoint=False, high_load=False):
        """Learn only full, stable, balanced windows. Return a matched thermal baseline."""
        self.last_qualified = False
        if self.db is None:
            return
        point = o.point
        f, v = point.frequency_mhz, point.voltage_mv
        weather = number(o.outdoor_temperature_c) if (o.weather_valid_ratio or 0) >= 0.5 else None
        observed = (o.asic_temp_c, o.vr_temp_c, o.power_w, o.output_current_a,
                    o.output_current_max_a, o.median_hashrate_ghs, o.p10_hashrate_ghs)
        complete = (
            (eligible or high_load) and o.valid and o.window_kind == "qualification"
            and (o.window_duration_seconds or 0) >= 175 and (o.sample_count or 0) >= 35
            and all(number(x) is not None and x > 0 for x in observed)
            and not (o.mining_paused or o.fault_active or o.collapsed_domain_indexes)
            and (o.domain_min_max_ratio or 0) >= 0.8 and len(o.domain_hashrates_ghs or ()) == 4
            and (o.expected_yield_ratio or 0) >= 0.95 and (o.rejected_delta or 0) == 0
            and o.error_pct is not None and o.error_pct >= 0
            and clock_matches(f, o.actual_frequency_mhz, gamma601=True) and abs(o.actual_voltage_mv - v) <= 30
        )
        qualified = eligible and not high_load and complete
        try:
            if not qualified:
                self.invalidate()
                # Full observations outside the learning reserve may only
                # discount trial rankings. Never put them in windows, even
                # with a zero streak: ramps and safety checks read that table.
                if (high_load and complete and (o.accepted_delta or 0) > 0
                        and (number(o.peak_power_w) or 0) >= o.power_w
                        and o.output_current_max_a >= o.output_current_a):
                    self.db.execute("INSERT OR REPLACE INTO load_observations VALUES (?,?,?,?,?,?,?,?,?,?)",
                                    (now, self.context, f, v, o.asic_temp_c - CHIP_C_PER_W * o.power_w,
                                     o.vr_temp_c, o.output_current_max_a, o.peak_power_w,
                                     o.median_hashrate_ghs, o.p10_hashrate_ghs))
            elif not allow_checkpoint:
                # Good Observe and below-floor windows can describe this ASIC.
                # They must never produce a restart or live-reattachment proof.
                self._clear_checkpoint()
            if qualified:
                if allow_checkpoint:
                    contiguous = (self.last_window and self.last_window[0] == point
                                  and 0 < now - self.last_window[1] <= o.window_duration_seconds + 20)
                    self.streak = self.streak + 1 if contiguous else 1
                    self.last_window = (point, now)
                    if self.streak >= 3 and (number(uptime) or 0) >= 525:
                        proof = dict(context=self.context, at=now, uptime=number(uptime), freq=f, volt=v,
                                     asic=o.asic_temp_c, vr=o.vr_temp_c, weather=weather, streak=self.streak)
                        self.db.execute("INSERT OR REPLACE INTO checkpoint VALUES (1, ?)",
                                        (json.dumps(proof, allow_nan=False),))
                        self._saved = True
                        self._live_proof = proof
                self.db.execute("INSERT OR REPLACE INTO windows VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (now, self.context, f, v, *observed, weather, self.streak))
                self.last_qualified = True
            self._refresh_curve(now, o, weather)
            # Ignore the most recent hour, so a slow warming trend doesn't
            # immediately erase the baseline. An outdoor reading only narrows it.
            if not all(number(x) is not None for x in (o.asic_temp_c, o.vr_temp_c, o.power_w)):
                return
            baseline = self.db.execute("""
                SELECT AVG(asic), AVG(vr), AVG(watts), COUNT(*) FROM windows
                WHERE context=? AND at BETWEEN ? AND ? AND freq=? AND volt=?
                AND ABS(watts-?) <= ? AND (? IS NULL OR ABS(outdoor-?) <= 4)
            """, (self.context, now - RETENTION, now - 3600, f, v, o.power_w, o.power_w * 0.12,
                  weather, weather)).fetchone()
            if baseline[3] >= 3:
                return dict(asic_c=baseline[0], vr_c=baseline[1], watts=baseline[2])
        except (sqlite3.Error, ValueError, TypeError, OverflowError) as exc:
            self._disable(exc)

    def _refresh_curve(self, now, o, weather):
        # Positive history is deliberately short-lived. Never extrapolate a
        # winter optimum to warmer board conditions or authorize a direct jump.
        self.points = []
        self.bands = []
        self.intake_matches = []
        self.load_matches = {}
        self.best = None
        if number(o.asic_temp_c) is None or number(o.vr_temp_c) is None:
            return
        rows = self.db.execute("""
            SELECT freq, volt, MAX(peak), AVG(ghs), AVG(watts), COUNT(*), MAX(at) FROM windows
            WHERE context=? AND at BETWEEN ? AND ?
            AND ABS(asic-?) <= 5 AND ABS(vr-?) <= 7 AND (? IS NULL OR ABS(outdoor-?) <= 6)
            GROUP BY freq,volt HAVING COUNT(*) >= 2 ORDER BY MAX(at) DESC LIMIT 64
        """, (self.context, now - 86400, now, o.asic_temp_c, o.vr_temp_c, weather, weather))
        self.points = [dict(frequency_mhz=f, voltage_mv=v, peak_a=round(a, 3), ghs=round(h, 1),
                            watts=round(p, 2), windows=n, last_at=t) for f, v, a, h, p, n, t in rows]
        # Compare like cooling conditions across loads. These rankings never
        # supply a voltage floor, power forecast or restart proof.
        if number(o.power_w) and o.power_w > 0 and o.asic_temp_c > 0 and o.vr_temp_c > 0:
            matched = defaultdict(list)
            air = o.asic_temp_c - CHIP_C_PER_W * o.power_w
            for f, v, h, tail, watts in self.db.execute("""
                SELECT freq, volt, ghs, tail, watts FROM windows
                WHERE context=? AND at BETWEEN ? AND ? AND ABS(vr-?) <= 7
                AND ABS(asic - watts * ? - ?) <= 1 AND asic>0 AND vr>0
            """, (self.context, now - RETENTION, now, o.vr_temp_c, CHIP_C_PER_W, air)):
                if all(number(x) is not None and x > 0 for x in (f, v, h, tail, watts)):
                    matched[f, v].append((h, tail, watts))
            for (f, v), samples in matched.items():
                if len(samples) >= 3:
                    h, tail, watts = map(statistics.median, zip(*samples))
                    self.intake_matches.append(dict(frequency_mhz=f, voltage_mv=v, windows=len(samples),
                                                    ghs=h, p10_ghs=tail, watts=watts))
            self.intake_matches.sort(key=lambda p: (-(2 * p["ghs"] + p["p10_ghs"]), p["watts"],
                                                    p["voltage_mv"], p["frequency_mhz"]))
            self.intake_matches = self.intake_matches[:64]
            loaded = defaultdict(list)
            for f, v, intake, amps, watts, h, tail in self.db.execute("""
                SELECT freq, volt, intake, peak_a, peak_w, ghs, tail FROM load_observations
                WHERE context=? AND at BETWEEN ? AND ? AND ABS(vr-?) <= 7
                AND ABS(intake-?) <= 1
            """, (self.context, now - RETENTION, now, o.vr_temp_c, air)):
                if number(intake) is not None and all((number(x) or 0) > 0 for x in (f, v, amps, watts, h, tail)):
                    # Project only the load to today's intake, never the work.
                    change = air - intake
                    loaded[f, v].append((amps + ROOM_A_PER_C * change,
                                         watts + ROOM_W_PER_C * change, h, tail))
            self.load_matches = {
                pair: tuple(map(statistics.median, zip(*samples)))
                for pair, samples in loaded.items() if len(samples) >= 3
            }
        # A record needs three consecutive qualified windows, including the
        # preceding two windows of that run. A lucky single window never wins.
        groups = defaultdict(list)
        sequence = []
        for f, v, band, h, tail, watts, peak, t, streak in self.db.execute("""
            SELECT freq, volt, CAST(asic/5 AS INTEGER)*5, ghs, tail, watts, peak, at, streak
            FROM windows WHERE context=? AND at BETWEEN ? AND ? AND streak>0 ORDER BY at
        """, (self.context, now - RETENTION, now)):
            if streak == 1:
                sequence = []
            if streak <= 3:
                sequence.append((f, v, band, h, tail, watts, peak, t))
                if streak == 3 and len(sequence) == 3:
                    for item in sequence:
                        groups[item[:3]].append(item[3:])
            else:
                groups[(f, v, band)].append((h, tail, watts, peak, t))
        by_band = {}
        for (f, v, band), samples in groups.items():
            if len(samples) < 3:
                continue
            h, tail, watts, peak, times = zip(*samples)
            record = dict(frequency_mhz=f, voltage_mv=v, band_c=band,
                          ghs=round(statistics.median(h), 1), p10_ghs=round(statistics.median(tail), 1),
                          watts=round(statistics.median(watts), 2), peak_a=round(max(peak), 3),
                          windows=len(samples), last_at=max(times))
            if band not in by_band or record["ghs"] > by_band[band]["ghs"]:
                by_band[band] = record
        self.bands = [by_band[k] for k in sorted(by_band)]
        self.best = max(self.bands, key=lambda r: r["ghs"], default=None)

    def status(self):
        return dict(warning=self.error or (self.silicon and self.silicon.warning),
                    verified_best=self.best, temperature_bands=self.bands, intake_matches=self.intake_matches,
                    curve=sorted(self.points, key=lambda p: (p["frequency_mhz"], p["voltage_mv"])),
                    checkpoint_ready=self._saved, consecutive_windows=self.streak)

    def close(self):
        if self.db is None:
            return
        try:
            self._flush()
            if self._boundaries:
                self._interrupt_decisions()
        except (sqlite3.Error, ValueError, TypeError) as exc:
            self._disable(exc)
        if self.db is not None:
            self.db.close()
            self.db = None
