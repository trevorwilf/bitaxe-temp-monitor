"""Additional recovery uses for an exact operating point, separate from crash accreditation."""
from math import isfinite

RANK = {"unrated": 0, "bronze": 1, "silver": 2, "gold": 3, "platinum": 4}


def _value(n):
    return n if type(n) in (int, float) and isfinite(n) and n >= 0 else 0


def tier_status(profile, policy, now):
    """Derive tiers from existing evidence. Never modify the hardening ledger."""
    e = profile.get("evidence", {})
    a = profile.get("accreditation", {})
    longest = _value(e.get("since_failure_longest_streak_seconds"))
    streak = _value(e.get("current_streak_seconds"))
    last = _value(e.get("last_eligible_at_epoch"))
    failed = _value(profile.get("failures", {}).get("last_at_epoch"))
    history = profile.get("restart_tests", {}).get("history", [])
    latest_failed_test = max((_value(t.get("completed_at_epoch"))
                              for name in ("restart_tests", "recovery_tests")
                              for t in profile.get(name, {}).get("history", [])
                              if t.get("outcome") == "failed"), default=0)
    # Count distinct completed restart verifications at this exact pair.
    passed = {t["test_id"] for t in history if t.get("test_id") and t.get("outcome") == "passed"
              and t.get("point") == profile["point"]
              and max(failed, latest_failed_test) < _value(t.get("completed_at_epoch")) <= now}
    restarts = len(passed)
    requirements = (("bronze", 1800, 0), ("silver", 7200, 1), ("gold", 28800, 2),
                    ("platinum", max(86400, policy.soak_seconds), max(2, policy.required_restart_tests)))
    level, reason = "unrated", ""
    if not policy.enabled or not a.get("optimizer_current"):
        reason = "A current optimizer qualification is required"
    elif failed and now - failed < policy.failure_probation_seconds:
        reason = "Failure probation is active"
    elif not last or not 0 <= now - last <= policy.max_profile_age_seconds or last <= failed:
        reason = "Fresh evidence is required"
    elif latest_failed_test and last <= latest_failed_test:
        reason = "A verification failed. Awaiting fresh evidence"
    else:
        for name, seconds, tests in requirements:
            if longest < seconds or restarts < tests:
                duration = "30 continuous minutes" if name == "bronze" else f"{seconds / 3600:g} continuous hours"
                reason = f"{name.title()} requires {duration}"
                if tests:
                    reason += f" and {tests} verified restart" + ("s" if tests != 1 else "")
                break
            if name == "platinum" and (not a.get("restart_ready")
                    or _value(e.get("since_failure_windows")) < max(120, policy.min_eligible_windows)
                    or len(set(e.get("since_failure_days", []))) < max(2, policy.required_distinct_days)):
                reason = "Platinum requires the full window, date and restart evidence"
                break
            level = name
    return {"name": level, "reason": reason, "verified_restarts": restarts,
            "best_seconds": longest, "streak_seconds": streak}


class CleanClimb:
    """One volatile opportunity after a verified operator-planned restart.

    It never creates a crash restore request, contributes a crash recovery
    test, or schedules another restart. A worker restart drops the intent.
    """
    def __init__(self):
        self.test_id = self.target = self.context = None
        self.healthy_seconds = 0
        self.status = {"action": "idle"}

    def arm(self, profile, context):
        pending = (profile.get("restart_tests") or {}).get("pending") or {}
        if (pending.get("stage") == "post_restart_soak"
                and pending.get("source") == "external_planned_restart" and pending.get("test_id")):
            self.test_id, self.context = pending["test_id"], context
            self.target, self.healthy_seconds = None, 0
            self.status = {"action": "awaiting_restart_verification"}

    def cancel(self, reason):
        if self.test_id:
            self.test_id = self.target = None
            self.status = {"action": "cancelled", "reason": reason}

    def observe(self, observation, hardening, *, registry, ready, outdoor, cap, max_mv, now, minimum=None):
        if not self.test_id:
            return None
        profile = hardening.get("profile") or {}
        tests = profile.get("restart_tests") or {}
        if self.context != registry.context_id or not ready or not hardening.get("eligible") or not hardening.get("persisted"):
            self.cancel("Interrupted verification or changed operating conditions")
            return None
        if self.target is None:
            if (tests.get("pending") or {}).get("test_id") == self.test_id:
                return None
            if not any(t.get("test_id") == self.test_id and t.get("outcome") == "passed"
                       and t.get("point") == observation.point.as_dict()
                       and t.get("completed_at_epoch") == now for t in tests.get("recent", [])):
                self.cancel("No matching successful planned restart")
                return None
        if registry.verification_active(observation.point):
            self.cancel("Another recovery or verification owns this miner")
            return None
        target = registry.tier_target(observation.point, purpose="clean", outdoor=outdoor,
                                      cap=cap, max_mv=max_mv, now=now, exact=self.target, minimum=minimum)
        if not target:
            self.cancel("No eligible clean restart destination")
            return None
        self.target = target["point"]
        at_target = self.target == observation.point.as_dict()
        self.status = {"action": "verifying" if at_target else "climbing",
                       "target": self.target, "tier": target["tier"]["name"]}
        if at_target:
            self.healthy_seconds += min(180, _value(observation.window_duration_seconds))
            self.status.update(healthy_seconds=self.healthy_seconds,
                               required_seconds=registry.policy.recovery_soak_seconds)
            if self.healthy_seconds >= registry.policy.recovery_soak_seconds:
                self.status["action"] = "completed"
                self.test_id = self.target = None
        elif self.healthy_seconds:
            self.cancel("Destination changed during verification")
            return None
        return target
