"""Small, per-device evidence summaries. Never synthesize outcomes of skipped trials."""

from collections import Counter, defaultdict
import json
import statistics


def matched_hours(hours):
    """Pair disjoint complete hours at similar mean ASIC and regulator temperatures."""
    groups = defaultdict(list)
    for h in hours:
        generation = h.get("generation", h["controller"])
        if (h["complete"] and generation in {"earlier", "current"}
                and h.get("asic_c") is not None and h.get("vr_c") is not None):
            groups[generation].append(h)
    earlier = groups["earlier"].copy()
    pairs = []
    for new in groups["current"]:
        candidates = [h for h in earlier if h["end"] <= new["start"]
                      and abs(h["asic_c"] - new["asic_c"]) <= 5 and abs(h["vr_c"] - new["vr_c"]) <= 7]
        if candidates:
            old = min(candidates, key=lambda h: abs(h["asic_c"] - new["asic_c"]) +
                      abs(h["vr_c"] - new["vr_c"]))
            earlier.remove(old)
            pairs.append({"before": old, "after": new, "delta_ghs": new["useful_ghs"] - old["useful_ghs"]})
    return {"pairs": len(pairs), "median_delta_ghs": (
        round(statistics.median(p["delta_ghs"] for p in pairs), 2) if pairs else None),
        "last": pairs[-1] if pairs else None}


def read_notes(db, since, now):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tuning_notes'").fetchone():
        return []
    return [dict(at=t, kind=k, frequency_mhz=f, voltage_mv=v, **json.loads(details))
            for t, k, f, v, details in db.execute(
                "SELECT at, kind, freq, volt, details FROM tuning_notes WHERE at BETWEEN ? AND ? ORDER BY at,rowid",
                (since, now))]


def summarize(notes, events):
    counts = Counter()
    deferred = defaultdict(lambda: {"visits": 0, "later_wins": 0, "deferred_window_seconds": 0})
    trials, stale = defaultdict(Counter), defaultdict(Counter)
    pending = set()
    waiting, failures, errors = {}, Counter(), defaultdict(list)
    outage = None
    paired_seconds = 0
    for event in events:
        if event["kind"] in {"rollback_verified", "rollback_pending", "recovery"}:
            counts[event["kind"]] += 1
        if event["kind"] == "outage":
            outage = event["at"]
        elif event["kind"] == "reconnected" and outage is not None:
            paired_seconds += max(0, event["at"] - outage)
            outage = None
    for note in notes:
        k = note["kind"]
        counts[k] += 1
        key = f"{note['frequency_mhz']}/{note['voltage_mv']}"
        if k == "deferred":
            deferred[key]["visits"] += 1
            deferred[key]["deferred_window_seconds"] += note.get("window_seconds") or 0
            deferred[key]["reason"] = note.get("reason")
            pending.add(key)
        if k in {"comparison", "promotion", "verification", "retest_queued", "retest_restarted",
                 "interrupted", "retest_baseline", "sweep_stopped"}:
            outcome = note.get("outcome") or k
            trials[key][outcome] += 1
            if k == "comparison" and outcome == "win" and key in pending:
                deferred[key]["later_wins"] += 1
                pending.discard(key)
        if k == "comparison" and note.get("error_pct") is not None:
            errors[key].append(note["error_pct"])
        if k == "discarded" or (k == "comparison" and note.get("outcome") == "reject"):
            failures.update(set(note.get("gates") or [note.get("failed_metric") or "other"]))
        if k in {"stale_replaced", "replacement_failed", "replacement_clean"}:
            name = note["scope"]
            scope = stale[name]
            scope[k] += 1
            if k == "stale_replaced":
                waiting[name] = note
            else:
                attempt = waiting.pop(name, {})
                if k == "replacement_clean":
                    scope["wins_preserved"] += attempt.get("wins", 0)
                    scope["windows_preserved"] += attempt.get("windows", 0)
            if k == "replacement_failed":
                scope[note.get("cause") or ("repeated_reject" if note.get("rejects") else "unknown")] += 1
        if k in {"interrupted", "sweep_stopped", "comparison_discarded"}:
            counts["discarded_wins"] += note.get("wins", 0)
            counts["stopped_" + note.get("cause", "unknown")] += 1
            for name in tuple(waiting):
                stale[name]["interruption"] += 1
                stale[name]["replacement_failed"] += 1
                waiting.pop(name)
    variation = {key: {"windows": len(values), "min_pct": min(values), "max_pct": max(values),
                       "stdev_pct": round(statistics.stdev(values), 4)}
                 for key, values in errors.items() if len(values) >= 2}
    return {"counts": dict(counts), "deferred": dict(deferred), "trials": dict(trials),
            "failed_checks": dict(failures), "error_variation": variation,
            "online_gap_seconds": round(sum(n["seconds"] for n in notes
                                            if n["kind"] == "poll_gap" and n.get("both_online")), 2),
            "stale": dict(stale), "paired_outage_seconds": round(paired_seconds, 2),
            "gap_seconds": round(sum(n["seconds"] for n in notes if n["kind"] == "poll_gap"), 2),
            "recent": [n for n in notes if n["kind"] != "request"][-30:][::-1]}
