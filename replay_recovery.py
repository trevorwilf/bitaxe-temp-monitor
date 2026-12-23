"""Measure a completed recovery from one exported, self-contained performance database."""

import argparse
import json
import math
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path

from performance import HOUR, RETENTION, _hour_result, _hour_values


def _epoch(value):
    dt = datetime.fromisoformat(value)
    if dt.utcoffset() is None:
        raise ValueError("Specify a timezone offset.")
    return dt.timestamp()


def recovery_report(path, *, prior_end, start, until):
    """Use only closed minutes and stop at a subsequent boot or controller change."""
    if not (prior_end % 60 == 0 and prior_end <= start < until
            and until - prior_end + HOUR <= RETENTION):
        raise ValueError("Choose a prior minute boundary and ordered times within retention.")
    first = math.ceil(start / 60) * 60
    # Never instantiate OperatingHistory here. Opening it consumes the checkpoint.
    uri = Path(path).resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        event = db.execute(
            "SELECT at, kind FROM events WHERE at >= ? AND at < ? "
            "AND kind IN ('unexpected_reboot','planned_restart','controller_start','controller_stop') "
            "ORDER BY at LIMIT 1", (math.floor(start) + 1, until),
        ).fetchone()
        stop = math.floor((event[0] if event else until) / 60) * 60
        rows = {t: _hour_values(json.loads(body)) for t, body in db.execute(
            "SELECT minute, payload FROM minutes WHERE minute >= ? AND minute < ?",
            (prior_end - HOUR, stop),
        )}
    prior = Counter()
    for t in range(int(prior_end) - HOUR, int(prior_end), 60):
        prior.update(rows.get(t, {}))
    baseline = _hour_result(prior, prior_end)
    if (not baseline["complete"] or baseline["controller"] == "mixed"
            or not (baseline["useful_ghs"] or 0) > 0):
        raise ValueError("The pre-event hour must be complete, unmixed and productive.")
    reference = baseline["useful_ghs"]
    report = {
        "prior_useful_ghs": reference,
        "next_event": event[1] if event else None,
        "first_complete_hour": {pct: None for pct in (90, 95, 100)},
    }
    rolling = Counter()
    covered = Counter()
    for t in range(first, stop, 60):
        minute = rows.get(t, {})
        if t >= first + HOUR:
            rolling.subtract(rows.get(t - HOUR, {}))
        rolling.update(minute)
        if (minute.get("observed", 0) >= 60 - 1e-6
                and minute.get("counter_seconds", 0) >= 60 - 1e-6):
            covered.update(minute)
        end = t + 60
        if end - first < HOUR:
            continue
        hour = _hour_result(rolling, end)
        if not hour["complete"] or hour["controller"] == "mixed":
            continue
        for pct, reached in report["first_complete_hour"].items():
            if reached is not None or hour["useful_ghs"] < reference * pct / 100:
                continue
            # Exclude partial minutes from the work comparison, never from elapsed time.
            shares = covered["accepted"] + covered["rejected"]
            useful = covered["pool_gh"] * covered["accepted"] / shares
            report["first_complete_hour"][pct] = {
                "end_epoch": end,
                "elapsed_seconds": round(end - start, 2),
                "useful_ghs": hour["useful_ghs"],
                "unscored_seconds": round(max(0, end - start - covered["observed"]), 2),
                "covered_shortfall_gh": round(reference * covered["observed"] - useful, 2),
            }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--prior-end", required=True, type=_epoch, help="End of the reference hour")
    parser.add_argument("--start", required=True, type=_epoch, help="Interruption time")
    parser.add_argument("--until", required=True, type=_epoch, help="End of the observation period")
    args = parser.parse_args()
    print(json.dumps(recovery_report(args.database, prior_end=args.prior_end,
                                     start=args.start, until=args.until), indent=2))


if __name__ == "__main__":
    main()
