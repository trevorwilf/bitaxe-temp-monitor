import unittest

from replay_tuning import covered_work, replay


def point(f=1105, v=1335):
    return dict(frequency_mhz=f, voltage_mv=v)


def window(t, role="challenger", *, events=(), target=None, tail=2200, errors=.1):
    return dict(at=t, role=role, events=events, champion=point(), requested=point(1110),
                kind="max_frequency", search=dict(shorter_target=target), comparison=None,
                window=dict(error_pct=errors, p10_ghs=tail, rejected_delta=0))


class ReplayTests(unittest.TestCase):
    def test_shorter_retest_measures_one_complete_return_and_a_separate_tail_loss(self):
        p = point(1125)
        rows = [window(0, events=["shorter_retest"], target=p),
                window(210, target=p), window(420, target=p), window(630, target=p),
                window(840, "return_to_champion", target=p, tail=2171),
                dict(window(1050, "champion"), kind=None, comparison=dict(
                    kind="max_frequency", outcome="reject", delta_ghs=12.97, noise_requirement_ghs=23.75))]
        data = {t: dict(observed=60, counter_seconds=60, accepted=15,
                        pool_gh=60 * (2260 if t < 1050 else 2250)) for t in range(0, 2100, 60)}
        hour = dict(complete=True, start=2, end=3602, useful_ghs=2246.62, accepted=993, rejected=0)
        request = dict(point(1110), at=2, result=hour)
        out = replay(rows, data, reports=[dict(hours=dict(decisions=[request]))])
        self.assertEqual(len(out["shorter_comparisons"]), 1)
        result = out["shorter_comparisons"][0]
        self.assertEqual(result["decision_hour"], hour)
        self.assertFalse(result["tail_passed"])
        self.assertEqual(result["extra_attempt_seconds_if_repeated"], 1050)
        self.assertEqual(result["modeled_delta_gh_if_same_rate"], 10500)
        request["voltage_mv"] = 1325
        result = replay(rows, data, reports=[dict(hours=dict(decisions=[request]))])
        self.assertIsNone(result["shorter_comparisons"][0]["decision_hour"])

    def test_censored_return_and_partial_minutes_do_not_count(self):
        rows = [window(0, events=["shorter_retest"], target=point(1125)), window(360)]
        self.assertEqual(replay(rows)["shorter_comparisons"][0]["outcome"], "censored")
        self.assertIsNone(covered_work({0: dict(observed=59, counter_seconds=60)}, 0, 60))
        self.assertIsNone(covered_work({}, 1, 59))
        with self.assertRaises(ValueError):
            replay(rows[::-1])

    def test_followup_qualification_is_distinct_from_a_clock_promotion(self):
        rows = [window(0, events=["return"], errors=.7), dict(window(200), kind="max_voltage",
                requested=point(v=1340)), dict(window(400), champion=point(v=1340)),
                dict(window(600), champion=point(v=1330))]
        group = replay(rows)["voltage_followups"]["1105/1335 to 1340"]
        self.assertEqual((group["returns"], group["qualified"], group["promotions"]), (1, 1, 0))
        self.assertEqual(group["typical_qualification_seconds"], 200)
        rows[-1].update(champion=point(1120, 1340), events=["promotion"])
        self.assertEqual(replay(rows)["voltage_followups"]["1105/1335 to 1340"]["promotions"], 1)
