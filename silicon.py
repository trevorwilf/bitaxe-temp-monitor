"""Private, per-601 measurements for guarded retests and conservative retreats."""

import hashlib
import json
import math
import sqlite3

from capabilities import clock_matches


DAY = 86400
MEMORY_DAYS = 365
CAUTION_DAYS = 7
RECENT_DAYS = 30
MAX_ROWS = 96


def _finite(value):
    return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)


def _classify(o, qualified, failed_gates, error_limit):
    """Ignore incomplete windows, unrelated safety events and ambiguous results."""
    domains = o.domain_hashrates_ghs or ()
    measurements = (o.asic_temp_c, o.vr_temp_c, o.power_w, o.output_current_max_a,
                    o.actual_voltage_mv, o.median_hashrate_ghs)
    if (not o.valid or o.window_kind != "qualification"
            or (o.window_duration_seconds or 0) < 175 or (o.sample_count or 0) < 35
            or o.fault_active or o.mining_paused or (o.accepted_delta or 0) <= 0
            or o.rejected_delta != 0 or len(domains) != 4
            or not all(_finite(n) and n > 0 for n in measurements)
            or not all(_finite(n) and n >= 0 for n in domains) or max(domains) <= 0
            or not _finite(o.error_pct) or not 0 <= o.error_pct <= 100
            or not clock_matches(o.point.frequency_mhz, o.actual_frequency_mhz, gamma601=True)
            or abs(o.actual_voltage_mv - o.point.voltage_mv) > 30
            or set(failed_gates) - {"error_limit", "domain_balance",
                                    "asic_temperature_trend", "vr_temperature_trend"}):
        return None
    weak = sum(1 << i for i, rate in enumerate(domains)
               if rate < 0.8 * max(domains) or i in (o.collapsed_domain_indexes or ()))
    if weak or o.error_pct > error_limit:
        return weak, int(o.error_pct > error_limit)
    if qualified and not failed_gates and o.error_pct <= error_limit * 0.5:
        return 0, 0
    return None


class SiliconProfile:
    """Daily summaries in the device's existing database. No settings or commands."""

    def __init__(self, db, context, now):
        self.identity = context["identity"]
        self.key = hashlib.sha256(json.dumps({
            k: context.get(k) for k in ("identity", "device", "criteria", "fan", "cooling")
        }, sort_keys=True).encode()).hexdigest()
        self.day = None
        self.warning = None
        self.reset()
        try:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS silicon_daily (
                    device TEXT, profile TEXT, context TEXT, day INTEGER,
                    freq INTEGER, volt INTEGER, band INTEGER,
                    good INTEGER, issues INTEGER, errors INTEGER, weak INTEGER,
                    total_ghs REAL, total_watts REAL, peak_a REAL,
                    last_issue REAL, issue_asic REAL, issue_vr REAL,
                    confirmed REAL, updated REAL,
                    PRIMARY KEY(profile, context, day, freq, volt, band)
                ) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS silicon_recent ON silicon_daily(context, volt, freq, day);
            """)
            self._prune(db, now)
        except sqlite3.Error as exc:
            self._disable(exc)

    def reset(self):
        self.streak = 0
        self.last = None
        self.caution = None

    def _disable(self, exc):
        self.warning = f"Chip profile unavailable ({type(exc).__name__})"
        self.reset()

    def _prune(self, db, now):
        day = int(now // DAY)
        if day != self.day:
            db.execute("DELETE FROM silicon_daily WHERE day <= ?", (day - MEMORY_DAYS,))
            self.day = day

    def observe(self, db, context, now, o, *, eligible, qualified, failed_gates, error_limit):
        if not eligible or db is None or self.warning:
            self.reset()
            return
        try:
            outcome = _classify(o, qualified, failed_gates, error_limit)
            if outcome is None:
                self.reset()
                return
            self._prune(db, now)
            weak, errors = outcome
            issue = int(bool(weak or errors))
            f, v, band = o.point.frequency_mhz, o.point.voltage_mv, int(o.asic_temp_c // 5) * 5
            key = (context, f, v, band)
            contiguous = (self.last and self.last[0] == key
                          and o.window_duration_seconds - 10 <= now - self.last[1] <= o.window_duration_seconds + 20)
            self.streak = 0 if issue else self.streak + 1 if contiguous else 1
            self.last = (key, now)
            good = 1 - issue
            db.execute("""
                INSERT INTO silicon_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT DO UPDATE SET
                    good=good+excluded.good, issues=issues+excluded.issues,
                    errors=errors+excluded.errors, weak=weak|excluded.weak,
                    total_ghs=total_ghs+excluded.total_ghs, total_watts=total_watts+excluded.total_watts,
                    peak_a=MAX(peak_a,excluded.peak_a),
                    last_issue=MAX(last_issue,excluded.last_issue),
                    issue_asic=COALESCE(excluded.issue_asic,issue_asic),
                    issue_vr=COALESCE(excluded.issue_vr,issue_vr),
                    confirmed=MAX(confirmed,excluded.confirmed), updated=excluded.updated
                WHERE updated < excluded.updated
            """, (self.identity, self.key, context, self.day, f, v, band,
                  good, issue, errors, weak, good * o.median_hashrate_ghs, good * o.power_w,
                  o.output_current_max_a, now if issue else 0, o.asic_temp_c if issue else None,
                  o.vr_temp_c if issue else None, now if self.streak >= 3 else 0, now))
            self.caution = self._nearby_issue(db, context, now, o)
            return self.caution
        except (sqlite3.Error, TypeError, ValueError, OverflowError) as exc:
            self._disable(exc)

    def _nearby_issue(self, db, context, now, o):
        """Only shorten the approach to a recent problem at this same VCORE.

        A new run of clean windows in the affected temperature band supersedes
        the issue. Cooling both sensors by 5 C permits ordinary guarded retests.
        """
        f, v = o.point.frequency_mhz, o.point.voltage_mv
        records = db.execute("""
            SELECT freq, band, issue_asic, issue_vr, last_issue, confirmed, weak
            FROM silicon_daily WHERE device=? AND profile=? AND context=? AND volt=?
                AND freq>? AND freq<=? AND updated BETWEEN ? AND ?
            ORDER BY freq, band, updated DESC
        """, (self.identity, self.key, context, v, f, f + 25, now - CAUTION_DAYS * DAY, now))
        seen = set()
        for freq, band, asic, vr, issue, proof, weak in records:
            if (freq, band) in seen or not (proof or issue):
                continue
            seen.add((freq, band))
            if (now - CAUTION_DAYS * DAY <= issue <= now and issue > proof
                    and not (o.asic_temp_c <= asic - 5 and o.vr_temp_c <= vr - 5)):
                # Prefer finishing just below the issue at a known steady
                # clock. This can only shorten a comparison already proposed.
                prior = db.execute("""
                    SELECT freq FROM silicon_daily WHERE device=? AND profile=? AND context=?
                        AND volt=? AND freq>? AND freq<? AND band=? AND updated<=?
                    GROUP BY freq HAVING MAX(confirmed)>MAX(last_issue) AND MAX(confirmed)>=?
                    ORDER BY freq DESC LIMIT 1
                """, (self.identity, self.key, context, v, f, freq, int(o.asic_temp_c // 5) * 5,
                      now, now - CAUTION_DAYS * DAY)).fetchone()
                return dict(frequency_mhz=freq, voltage_mv=v, at=issue,
                            confirmed_below_mhz=prior[0] if prior else None,
                            reason="weak domain" if weak else "high errors")

    def retest_points(self, db, now, o, *, max_mhz, max_mv, max_watts, warning_a):
        """Suggest destinations only. Never supply a baseline, a floor or a win.

        A limit edit changes the checkpoint context. The chip, firmware, criteria
        and cooling profile still have to match. Keep only recent confirmations
        in this or a neighboring 5 C band with no superseding fault in any band.
        """
        if db is None or self.warning or not _finite(o.asic_temp_c):
            return ()
        band = int(o.asic_temp_c // 5) * 5
        try:
            rows = db.execute("""
                SELECT s.freq, s.volt
                FROM silicon_daily s
                WHERE s.device=? AND s.profile=? AND s.updated BETWEEN ? AND ?
                  AND s.freq>? AND s.freq<=? AND s.volt<=? AND s.band BETWEEN ? AND ?
                GROUP BY s.freq, s.volt
                HAVING SUM(s.good)>=3 AND MAX(s.confirmed) BETWEEN ? AND ?
                  AND MAX(s.peak_a)>0 AND MAX(s.peak_a)<?
                  AND SUM(s.total_watts)>0 AND SUM(s.total_watts)<SUM(s.good)*?
                  AND MAX(s.confirmed) > (
                      SELECT COALESCE(MAX(b.last_issue),0) FROM silicon_daily b
                      WHERE b.device=s.device AND b.profile=s.profile
                        AND b.freq=s.freq AND b.volt=s.volt
                  )
                ORDER BY s.freq DESC, s.volt ASC LIMIT 64
            """, (self.identity, self.key, now - CAUTION_DAYS * DAY, now,
                  o.point.frequency_mhz, max_mhz, max_mv, band - 5, band + 5,
                  max(1, now - CAUTION_DAYS * DAY), now, warning_a, max_watts))
            return tuple((f, v) for f, v in rows if type(f) is int and type(v) is int and v > 0)
        except (sqlite3.Error, ValueError, OverflowError, TypeError):
            # A missing suggestion must not disable the separate issue history.
            return ()

    def recent_retreat(self, db, context, now, o):
        """Find a nearby lower clock from this miner's last hour of clean work.

        Match the exact qualified window as well as its daily summary. A single
        window is useful only for reducing load, never for an upward command.
        """
        if (not db or self.warning or not o.collapsed_domain_indexes
                or len(o.domain_hashrates_ghs or ()) != 4 or o.window_kind != "qualification"
                or (o.sample_count or 0) < 35 or (o.window_duration_seconds or 0) < 175
                or not all(_finite(x) for x in (o.asic_temp_c, o.vr_temp_c))):
            return
        try:
            f, v = o.point.frequency_mhz, o.point.voltage_mv
            row = db.execute("""
                SELECT w.freq FROM windows w JOIN silicon_daily s
                  ON w.at=s.updated AND w.context=s.context AND w.freq=s.freq AND w.volt=s.volt
                WHERE s.profile=? AND s.device=? AND s.context=? AND s.volt=?
                  AND s.freq BETWEEN ? AND ? AND s.good>0 AND w.at BETWEEN ? AND ?
                  AND ABS(w.asic-?)<=5 AND ABS(w.vr-?)<=7
                  AND NOT EXISTS (SELECT 1 FROM silicon_daily bad
                      WHERE bad.context=s.context AND bad.freq=s.freq AND bad.volt=s.volt
                        AND bad.last_issue>=w.at)
                ORDER BY w.freq DESC LIMIT 1
            """, (self.key, self.identity, context, v, f-25, f-5, now-3600, now,
                  o.asic_temp_c, o.vr_temp_c)).fetchone()
            return row[0] if row else None
        except sqlite3.Error as exc:
            self._disable(exc)


def silicon_report(db, device, now, profile=None):
    """Read-only UI summary. Older databases stay readable without a migration."""
    if not device or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='silicon_daily'").fetchone():
        return
    if profile is None:
        latest = db.execute("SELECT profile FROM silicon_daily WHERE device=? AND updated<=? "
                            "ORDER BY updated DESC LIMIT 1", (device, now)).fetchone()
        if not latest:
            return
        profile = latest[0]
    # Report comparable history across limit edits. A retest suggestion is
    # advisory only. Older results cannot authorize a settings write.
    rows = db.execute("""
        SELECT freq, volt, band, SUM(good), SUM(issues), SUM(errors),
               SUM(total_ghs), SUM(total_watts), MAX(peak_a), MAX(last_issue),
               MAX(confirmed), MAX(updated),
               SUM(CASE WHEN day>=? THEN total_ghs ELSE 0 END),
               SUM(CASE WHEN day>=? THEN good ELSE 0 END),
               MAX(weak&1)+MAX(weak&2)+MAX(weak&4)+MAX(weak&8)
        FROM silicon_daily WHERE device=? AND profile=? AND day>? AND updated<=?
        GROUP BY freq, volt, band ORDER BY MAX(updated) DESC
    """, (int(now // DAY)-6, int(now // DAY)-6, device, profile, int(now // DAY)-MEMORY_DAYS, now))
    points = []
    for f, v, band, good, issues, errors, gh, watts, peak, issue, proof, at, recent, n, weak in rows:
        state = ("recheck" if issue > proof else "observed" if not proof else
                 "confirmed" if proof >= now - RECENT_DAYS * DAY else "historical")
        drift = None
        if n >= 3 and good - n >= 3 and gh > recent:
            drift = round(100 * ((recent / n) / ((gh - recent) / (good - n)) - 1), 2)
        points.append(dict(frequency_mhz=f, voltage_mv=v, band_c=band, state=state,
                           good=good, issues=issues, errors=errors,
                           clean_pct=round(100 * good / max(1, good + issues), 1),
                           weak_domains=[i+1 for i in range(4) if weak & (1 << i)],
                           ghs=round(gh/good, 1) if good else None, watts=round(watts/good, 2) if good else None,
                           peak_a=round(peak, 2), confirmed_at=proof or None, last_issue=issue or None,
                           last_at=at, change_pct=drift))
    confirmed = [p for p in points if p["state"] == "confirmed"]
    lowest = {}
    for p in confirmed:
        key = (p["frequency_mhz"], p["band_c"])
        lowest[key] = min(p["voltage_mv"], lowest.get(key, math.inf))
    for p in points:
        p["lowest_confirmed"] = lowest.get((p["frequency_mhz"], p["band_c"])) == p["voltage_mv"]
    return dict(days=MEMORY_DAYS, count=len(points), points=points[:MAX_ROWS],
                best=max(confirmed, key=lambda p: p["ghs"], default=None))
