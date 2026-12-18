"""Per-miner wall-clock accounting and qualified operating history.

Polls are integrated into bounded, one-minute records. Missing observations
never extend the last good hashrate. Only small numerical summaries reach disk.
"""

from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import statistics

from capabilities import clock_matches, verified_mining_pause
from silicon import SiliconProfile, silicon_report


PERIODS = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800}
RETENTION = PERIODS["7d"]
SENSORS = ("asic_c", "vr_c", "amps", "watts")
EVENTS = {
    "outage", "reconnected", "planned_restart", "unexpected_reboot", "controller_start",
    "controller_stop", "reattached", "recovery", "derate", "rollback_verified",
    "rollback_pending", "pool_disconnected", "pool_reconnected", "cooling_warning",
    "share_counter_reset", "current_warning", "current_trip", "clock_discontinuity",
    "emergency_pause", "pause_verified", "current_unavailable", "limits_updated",
}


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
    }


def _integrate(row, sample, seconds, valid):
    row["seconds"] += seconds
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
        if rate > 1:
            row["hashing"] += seconds
            row["gh"] += rate * seconds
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
        elif key not in {"start", "end"}:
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
    rows, events = {}, []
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
            try:
                silicon = silicon_report(db, device, now, profile)
            except (sqlite3.Error, ValueError, TypeError, OverflowError):
                silicon = {"warning": "Chip profile temporarily unavailable."}
    if live and live.get("end", 0) > now - RETENTION:
        rows[int(live["start"] // 60) * 60] = live
    result = _rollup([rows[k] for k in sorted(rows)], events, now, period)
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
        self._saved = False
        try:
            Path(path).parent.mkdir(exist_ok=True, parents=True)
            self.db = sqlite3.connect(path, timeout=0.05, isolation_level=None)
            self.db.executescript("""
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;
                CREATE TABLE IF NOT EXISTS minutes (minute INTEGER PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (at REAL, kind TEXT, freq INTEGER, volt INTEGER);
                CREATE INDEX IF NOT EXISTS event_time ON events(at);
                CREATE TABLE IF NOT EXISTS checkpoint (id INTEGER PRIMARY KEY, payload TEXT);
                CREATE TABLE IF NOT EXISTS windows (
                    at REAL PRIMARY KEY, context TEXT, freq INTEGER, volt INTEGER,
                    asic REAL, vr REAL, watts REAL, amps REAL, peak REAL,
                    ghs REAL, tail REAL, outdoor REAL, streak INTEGER);
                CREATE INDEX IF NOT EXISTS window_context ON windows(context, at);
            """)
            self._prune(now)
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
        if self.db:
            self.db.close()
            self.db = None

    def _prune(self, now):
        for table, key in (("minutes", "minute"), ("events", "at"), ("windows", "at")):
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

    def record(self, now, info, amps, *, recovery=False, restarting=False):
        if self.db is None:
            return
        sample = _reading(now, info, amps, recovery, restarting)
        prior, self.previous = self.previous, sample
        if prior is None:
            return
        gap = now - prior["at"]
        if sample["online"] != prior["online"]:
            self.event(now, "reconnected" if sample["online"] else "outage")
        if prior["online"] and sample["online"] and sample["pool_down"] != prior["pool_down"]:
            self.event(now, "pool_disconnected" if sample["pool_down"] else "pool_reconnected")
        if not sample["online"] or sample["pool_down"] or gap > 12 or gap <= 0 or not sample["ghs"]:
            self.invalidate()
        if gap <= 0 or gap > 300:
            self.event(now, "clock_discontinuity")
            return
        if self.db is None:
            return
        try:
            if now - self.last_prune >= 3600:
                self._prune(now)
            start = prior["at"]
            while start < now:
                slot = int(start // 60) * 60
                end = min(now, slot + 60)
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
                _integrate(row, prior, end - start, gap <= 12)
                if gap <= 12:
                    event = _shares(row, prior, sample, end - start, include_counts=end == now)
                    if event and end == now:
                        self.event(now, event)
                        self.invalidate()
                        if self.db is None:
                            return
                self.live = dict(row)
                start = end
        except (sqlite3.Error, ValueError, TypeError, OverflowError) as exc:
            self._disable(exc)

    def rebind_limits(self, context):
        """Keep accounting, retire the checkpoint and use only matching new evidence."""
        self.invalidate()
        self.context = hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()
        self.last_qualified = False
        self.points, self.bands, self.best = [], [], None

    def invalidate(self):
        if self.silicon:
            self.silicon.reset()
        self._clear_checkpoint()

    def _clear_checkpoint(self):
        self.streak = 0
        self.last_window = None
        self.checkpoint = None
        if self.db and self._saved:
            try:
                self.db.execute("DELETE FROM checkpoint")
                self._saved = False
            except sqlite3.Error as exc:
                self._disable(exc)

    def qualify(self, now, o, *, eligible, uptime=None, allow_checkpoint=False):
        """Learn only full, stable, balanced windows. Return a matched thermal baseline."""
        self.last_qualified = False
        if self.db is None:
            return
        point = o.point
        f, v = point.frequency_mhz, point.voltage_mv
        weather = number(o.outdoor_temperature_c) if (o.weather_valid_ratio or 0) >= 0.5 else None
        observed = (o.asic_temp_c, o.vr_temp_c, o.power_w, o.output_current_a,
                    o.output_current_max_a, o.median_hashrate_ghs, o.p10_hashrate_ghs)
        qualified = (
            eligible and o.valid and o.window_kind == "qualification"
            and (o.window_duration_seconds or 0) >= 175 and (o.sample_count or 0) >= 35
            and all(number(x) is not None and x > 0 for x in observed)
            and not (o.mining_paused or o.fault_active or o.collapsed_domain_indexes)
            and (o.domain_min_max_ratio or 0) >= 0.8 and len(o.domain_hashrates_ghs or ()) == 4
            and (o.expected_yield_ratio or 0) >= 0.95 and (o.rejected_delta or 0) == 0
            and o.error_pct is not None and o.error_pct >= 0
            and clock_matches(f, o.actual_frequency_mhz, gamma601=True) and abs(o.actual_voltage_mv - v) <= 30
        )
        try:
            if not qualified:
                self.invalidate()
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
            """, (self.context, now - RETENTION, now - 3600, f, v, o.power_w, o.power_w * 0.05,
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
                    verified_best=self.best, temperature_bands=self.bands,
                    curve=sorted(self.points, key=lambda p: (p["frequency_mhz"], p["voltage_mv"])),
                    checkpoint_ready=self._saved, consecutive_windows=self.streak)

    def close(self):
        if self.db is None:
            return
        try:
            self._flush()
        except (sqlite3.Error, ValueError, TypeError) as exc:
            self._disable(exc)
        if self.db is not None:
            self.db.close()
            self.db = None
