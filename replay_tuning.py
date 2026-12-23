"""Offline opportunity costs from one miner's chronological tuning trace.

Use a closed, per-device JSONL export of controller decisions. Optional minute
history supplies measured work. Events are decision timestamps, not readbacks.
There is no client or control path here.
"""
import argparse
import json
import math
import sqlite3
from contextlib import closing
from pathlib import Path
from statistics import median


def covered_work(minutes, start, end):
    """Use only whole minutes inside the interval, with full counter coverage."""
    first = math.ceil(start / 60) * 60
    last = math.floor(end / 60) * 60
    if first >= last:
        return None
    work = accepted = rejected = 0.0
    for t in range(first, last, 60):
        m = minutes.get(t, {})
        if min(m.get("observed", 0), m.get("counter_seconds", 0)) < 60 - 1e-6:
            return None
        work += m.get("pool_gh", 0)
        accepted += m.get("accepted", 0)
        rejected += m.get("rejected", 0)
    if not accepted + rejected:
        return None
    useful = work * accepted / (accepted + rejected)
    return {"start": first, "end": last, "seconds": last - first, "useful_gh": round(useful, 2),
            "useful_ghs": round(useful / (last - first), 3), "accepted": accepted, "rejected": rejected}


def _sequence(rows, index):
    # A missed controller window or a new deployment censors the episode.
    last = rows[index]
    for row in rows[index + 1:]:
        if (not 0 < row["at"] - last["at"] <= 300 or row["at"] - rows[index]["at"] > 7200
                or row.get("revised") != last.get("revised")):
            break
        yield row
        last = row


def _voltage_followup(rows, index, minutes):
    stop = rows[index]
    anchor = stop["champion"]
    f, v = anchor["frequency_mhz"], anchor["voltage_mv"]
    result = {"at": stop["at"], "anchor": anchor, "error_pct": stop["window"]["error_pct"],
              "outcome": "censored"}
    for row in _sequence(rows, index):
        p, a = row["requested"], row["champion"]
        if ("experiment_at" not in result and row.get("kind") == "max_voltage"
                and p["frequency_mhz"] == f and p["voltage_mv"] > v):
            result.update(experiment_at=row["at"], experiment_mv=p["voltage_mv"])
        if "experiment_at" in result and a["voltage_mv"] == result["experiment_mv"] and a["frequency_mhz"] == f:
            result.setdefault("qualification_seconds", round(row["at"] - result["experiment_at"], 1))
        if "promotion" in row["events"] and a["frequency_mhz"] > f:
            result["outcome"] = "promotion"
        elif a["voltage_mv"] < v or a["frequency_mhz"] < f:
            result["outcome"] = "return"
        else:
            continue
        result.update(seconds_until_decision=round(row["at"] - stop["at"], 1),
                      work=covered_work(minutes, stop["at"], row["at"]))
        break
    return result


def _shorter(rows, index, minutes):
    start = rows[index]
    point = start["search"]["shorter_target"]
    result = {"at": start["at"], "target": point, "outcome": "censored"}
    # A stored comparison often persists for many polls. Count only the
    # completed return from the target, never a step on the outward leg.
    returning = None
    for row in _sequence(rows, index):
        after = row.get("comparison") or {}
        if returning and after.get("kind") == "max_frequency" and (
                row.get("wins") or row.get("kind") != "max_frequency"
                or row.get("role") == "challenger" or "promotion" in row["events"]):
            elapsed = row["at"] - start["at"]
            result.update(outcome=after["outcome"], delta_ghs=after.get("delta_ghs"),
                          noise_ghs=after.get("noise_requirement_ghs"), seconds=round(elapsed, 1),
                          work=covered_work(minutes, start["at"], row["at"]))
            tails = [x["window"].get("p10_ghs") for x in (start, returning, row)]
            if None not in tails and result["noise_ghs"] is not None:
                tail = tails[1] - (tails[0] + tails[2]) / 2
                result.update(tail_delta_ghs=round(tail, 3), tail_passed=tail >= -result["noise_ghs"])
            if (after["outcome"] == "reject" and 0 < (after.get("delta_ghs") or 0)
                    <= (after.get("noise_requirement_ghs") or 0)):
                # Model exactly one more comparison at the measured duration.
                # Unknown share/health checks cannot be inferred from medians.
                result["extra_attempt_seconds_if_repeated"] = round(elapsed, 1)
                baseline = covered_work(minutes, row["at"], row["at"] + elapsed)
                result["following_work"] = baseline
                if result["work"] and baseline:
                    result["modeled_delta_gh_if_same_rate"] = round(elapsed * (
                        result["work"]["useful_ghs"] - baseline["useful_ghs"]), 2)
            break
        if row["search"].get("shorter_target") != point:
            break
        returning = row if row["role"] == "return_to_champion" else None
    return result


def _decision_hour(row, requests):
    """Only the same first step, requested within one poll of the decision."""
    point = row["requested"]
    matches = [d for d in requests.values() if 0 <= d["at"] - row["at"] <= 5
               and all(d.get(k) == point[k] for k in ("frequency_mhz", "voltage_mv"))]
    if len(matches) != 1:
        return None
    d = matches[0]
    h = d["result"]
    if not h.get("complete") or h["start"] != d["at"] or h["end"] - h["start"] != 3600:
        return None
    return {k: h[k] for k in ("complete", "start", "end", "useful_ghs", "accepted", "rejected")}


def replay(rows, minutes=None, warning_pct=.5, reports=()):
    minutes = minutes or {}
    requests = {d["at"]: d for report in reports for d in report["hours"].get("decisions", [])
                if d.get("result")}
    sequences, tests, replacements = [], [], []
    for i, row in enumerate(rows):
        if not math.isfinite(row["at"]) or (i and row["at"] <= rows[i - 1]["at"]):
            raise ValueError("Use a chronological export for a single miner.")
        w = row["window"]
        if "return" in row["events"] and (w.get("error_pct") or 0) > warning_pct:
            sequences.append(_voltage_followup(rows, i, minutes))
        if "shorter_retest" in row["events"] and row["search"].get("shorter_target"):
            test = _shorter(rows, i, minutes)
            test["decision_hour"] = _decision_hour(row, requests)
            tests.append(test)
        if (i and rows[i - 1]["search"].get("retest_mhz") and w.get("stale_delta") == 1
                and w.get("rejected_delta") == 1 and row["champion"] == rows[i - 1]["champion"]
                and row["at"] - rows[i - 1]["at"] <= 300):
            following = next(_sequence(rows, i), None)
            replacements.append({"at": row["at"], "target_mhz": rows[i - 1]["search"]["retest_mhz"],
                                 "extra_window_seconds": round(following["at"] - row["at"], 1)
                                 if following else None})
    groups = {}
    for r in sequences:
        if "experiment_at" not in r:
            continue
        p = r["anchor"]
        key = f"{p['frequency_mhz']}/{p['voltage_mv']} to {r['experiment_mv']}"
        groups.setdefault(key, []).append(r)
    summaries = {}
    for k, group in groups.items():
        durations = [r["qualification_seconds"] for r in group if "qualification_seconds" in r]
        summaries[k] = {"attempts": len(group), "qualified": len(durations),
                        "typical_qualification_seconds": median(durations) if durations else None,
                        "promotions": sum(r["outcome"] == "promotion" for r in group),
                        "returns": sum(r["outcome"] == "return" for r in group),
                        "censored": sum(r["outcome"] == "censored" for r in group)}
    return {"voltage_followups": summaries, "sequences": sequences, "shorter_comparisons": tests,
            "possible_stale_replacements": replacements}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("--history", type=Path, help="closed per-miner SQLite history snapshot")
    parser.add_argument("--hours", type=Path, help="saved per-miner dashboard reports in JSONL")
    parser.add_argument("--warning-pct", type=float, default=.5)
    args = parser.parse_args()
    with args.trace.open(encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if line.strip()]
    minutes = {}
    if args.history:
        with closing(sqlite3.connect(args.history.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            minutes = {t: json.loads(data) for t, data in db.execute("SELECT minute,payload FROM minutes")}
    reports = []
    if args.hours:
        with args.hours.open(encoding="utf-8") as f:
            reports = [json.loads(line) for line in f if line.strip()]
    print(json.dumps(replay(rows, minutes, args.warning_pct, reports), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
