"""Gate a controller-only rollout on verified same-boot handoffs.

Run from the candidate checkout. The optional final command is supplied
locally by the operator and is never taken from an API response.
"""
import argparse
import subprocess
import sys
import time
from urllib.parse import quote, urlsplit

import requests

from handoff import validator_id


class Blocked(Exception):
    pass


def checked(state, now, checker):
    h = state.get("handoff") or {}
    m = state.get("telemetry") or {}
    return bool(h.get("ready") and h.get("requested") and h.get("worker") and h.get("point")
                and m.get("checkpoint_supported")
                and h.get("validator") == checker and h.get("point") == state.get("current_point")
                and state.get("maintenance_requested") and state.get("mode") == "active"
                and not state.get("pending_readback") and not m.get("recovery")
                and not m.get("startup_soak") and not m.get("pool_disconnected")
                and (state.get("performance") or {}).get("checkpoint_ready")
                and h.get("uptime") and h["checked_at"] <= now < h["valid_until"]
                and now - h["checked_at"] <= 12 and m.get("uptime_seconds") == h["uptime"]
                and 0 <= now - m.get("at", 0) <= 12)


def reattached(state, before, now):
    h, m = state.get("handoff") or {}, state.get("telemetry") or {}
    startup = state.get("startup") or {}
    if not h.get("worker") or h["worker"] == before["worker"] or not m.get("at"):
        return False
    uptime = m.get("uptime_seconds")
    if (h.get("validator") != before["validator"]
            or startup.get("source") != "verified_checkpoint" or not startup.get("reattached")
            or state.get("current_point") != before["point"] or not uptime
            or uptime <= before["uptime"]
            or abs((uptime - before["uptime"]) - (m["at"] - before["checked_at"])) > 10):
        raise Blocked("Replacement worker did not confirm the same boot and operating point. Inspect startup status.")
    return (state.get("mode") == "active" and 0 <= now - m["at"] <= 12
            and m.get("checkpoint_supported") and not m.get("error_recovery")
            and not state.get("pending_readback") and not m.get("recovery") and not m.get("pool_disconnected"))


def prepare(url, devices, *, wait_seconds=1800, rollout=None, session=None, sleep=time.sleep):
    """No stop or restart API is called. Worker safety stays active during the wait."""
    parsed = urlsplit(url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.query or parsed.fragment
            or parsed.username is not None or not devices or len(set(devices)) != len(devices)):
        raise Blocked("Use one monitor URL and distinct configured device IDs.")
    root = url.rstrip("/") + "/api/autotune"
    checker = validator_id()
    if session is None:
        with requests.Session() as client:
            client.trust_env = False
            return prepare(url, devices, wait_seconds=wait_seconds, rollout=rollout, session=client, sleep=sleep)

    def request(method, path, **kwargs):
        result = session.request(method, root + path, allow_redirects=False, timeout=8, **kwargs)
        if result.status_code not in (200, 202):
            raise Blocked("The running controller refused the request. Inspect its worker status.")
        return result.json()

    def snapshot():
        raw = request("GET", "/status")
        states = {s.get("device_id"): s for s in raw["miners"].values()}
        return {key: states[key] for key in devices
                if key in states and raw["workers"].get(key) == "running"}

    original = snapshot()
    if any(key not in original or original[key].get("mode") != "active"
           or not (original[key].get("telemetry") or {}).get("checkpoint_supported")
           or not (original[key].get("handoff") or {}).get("worker") for key in devices):
        raise Blocked("One or more workers lack update preparation or same-boot checkpoint support.")
    if any(s["handoff"].get("validator") != checker for s in original.values()):
        raise Blocked("The replacement reconnect checks differ. No maintenance was requested.")
    owners = {k: s["handoff"]["worker"] for k, s in original.items()}
    for key in devices:
        request("PATCH", "/maintenance/" + quote(key, safe=""),
                json={"enabled": True, "prepare_update": True})
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            states, now = snapshot(), time.time()
        except requests.RequestException:
            # Nothing has been replaced yet. One dropped request must not end the wait.
            if time.monotonic() >= deadline:
                raise
            sleep(2)
            continue
        for key in devices:
            h = states.get(key, {}).get("handoff") or {}
            if not h.get("requested") or h.get("worker") != owners[key]:
                raise Blocked("Preparation was cancelled or the original worker changed.")
            if h.get("validator") != checker:
                raise Blocked("The replacement reconnect checks differ. Review compatibility before updating.")
        if all(checked(states[k], now, checker) for k in devices):
            before = {k: states[k]["handoff"] for k in devices}
            break
        if time.monotonic() >= deadline:
            raise Blocked("Readiness timed out. Workers remain online. Review the handoff panel.")
        sleep(2)
    if rollout is None:
        return "Ready now. Maintenance remains active. Recheck immediately before the rollout."
    # No wait or operator prompt between the fresh result and the controller command.
    rollout()
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        try:
            states, now = snapshot(), time.time()
        except (requests.RequestException, ValueError, Blocked):
            sleep(2)
            continue
        if all(k in states and reattached(states[k], before[k], now) for k in devices):
            return "Replacement verified on the original miner boots and settings. Startup health checks still apply."
        sleep(2)
    raise Blocked("Rollout ran, but checkpoint reattachment could not be verified within ten minutes.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--monitor", required=True)
    parser.add_argument("--device", action="append", required=True)
    parser.add_argument("--wait-seconds", type=int, default=1800)
    parser.add_argument("--deploy", nargs=argparse.REMAINDER, help="trusted controller-only deployment command, last")
    args = parser.parse_args()
    if args.wait_seconds <= 0 or args.deploy == []:
        parser.error("Choose a positive wait and a nonempty command when using --deploy.")
    try:
        launch = (lambda: subprocess.run(args.deploy, check=True, shell=False)) if args.deploy else None
        print(prepare(args.monitor, args.device, wait_seconds=args.wait_seconds, rollout=launch))
        return 0
    except Blocked as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, requests.RequestException, subprocess.CalledProcessError):
        print("Could not verify the controller update. Inspect worker status before retrying.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
