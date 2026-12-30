import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import report as R

C = {"name": "c", "treatment": ["t"], "control": ["c"]}


def runs(pairs, case="k", ok=True):
    return [{"case": case, "run": i, "variant": v, "agent": {"cost_usd": x, "wall_minutes": x},
             "outcome": {"class": "success" if ok else "agent_failure"}}
            for i, (t, c) in enumerate(pairs) for v, x in (("t", t), ("c", c))]


def cost(rs, n=1):
    return R.compare(C, rs, "cost", R.MARGINS, n)


class Verdicts(unittest.TestCase):
    def test_t_quantiles_match_tables(self):
        for p, df, t in ((.975, 1, 12.706), (.975, 5, 2.571), (.995, 10, 3.169)):
            self.assertAlmostEqual(R.t_quantile(p, df), t, places=2)

    def test_clear_saving(self):
        r = cost(runs([(5, 10), (5.2, 10), (4.9, 10), (5.1, 10)]))
        self.assertEqual(r["verdict"], "better")
        self.assertAlmostEqual(r["effect"], -49.5, delta=1)

    def test_noise_is_inconclusive_not_equal(self):
        self.assertEqual(cost(runs([(5, 10), (12, 8), (10, 6)]))["verdict"], "inconclusive")

    def test_tight_and_near_zero_is_no_meaningful_difference(self):
        self.assertEqual(cost(runs([(10.1, 10), (9.9, 10), (10, 10), (10.05, 10)]))["verdict"], "no meaningful difference")

    def test_correction_downgrades_to_suggestive(self):
        rs = runs([(7, 10), (8.5, 10), (6, 10), (8.8, 10)])
        self.assertEqual((cost(rs)["verdict"], cost(rs, 9)["verdict"]), ("better", "suggestive: better"))

    def test_too_few_blocks(self):
        self.assertEqual(cost(runs([(1, 10), (1, 10)]))["verdict"], "inconclusive")

    def test_perfect_scores_prove_nothing_about_quality(self):
        r = R.compare(C, runs([(1, 1)] * 6), "success", R.MARGINS, 1)
        self.assertEqual(r["verdict"], "inconclusive")
        self.assertIn("39%", r["why"])

    def test_incomplete_blocks_are_dropped(self):
        self.assertEqual(cost(runs([(5, 10)] * 4)[:-1])["blocks"], 3)

    def test_factorial_main_effect_averages_both_arms(self):
        rs = [{"case": "k", "run": i, "variant": v, "agent": {"cost_usd": x + i * .01}, "outcome": {"class": "success"}}
              for i in range(4) for v, x in (("a0b0", 8), ("a1b0", 4), ("a0b1", 2), ("a1b1", 1))]
        r = R.compare({"treatment": ["a1b0", "a1b1"], "control": ["a0b0", "a0b1"]}, rs, "cost", R.MARGINS, 1)
        self.assertAlmostEqual(r["effect"], -50, delta=1)

    def success(self, treatment, control, n=1):
        rs = [{"case": "k", "run": i, "variant": v, "agent": {}, "outcome": {"class": "success" if x else "agent_failure"}}
              for v, xs in (("t", treatment), ("c", control)) for i, x in enumerate(xs)]
        return R.compare(C, rs, "success", R.MARGINS, n)

    def test_failing_alike_is_not_called_unseen_failure(self):
        r = self.success([0] * 5, [0] * 5)
        self.assertEqual(r["verdict"], "inconclusive")
        self.assertNotIn("exclude", r["why"])
        self.assertIn("0 of 5", r["why"])
        self.assertIn("4 of 5", self.success([1, 1, 1, 1, 0], [1, 1, 1, 1, 0])["why"])

    def test_identical_success_differences_need_enough_blocks(self):
        # Every block says the same, so the evidence is a coin landing on one side n times: p = 2 / 2^n.
        for blocks, verdicts, verdict in ((3, 1, "inconclusive"), (5, 1, "inconclusive"), (6, 1, "worse"), (6, 9, "suggestive: worse"), (9, 9, "worse")):
            r = self.success([0] * blocks, [1] * blocks, verdicts)
            self.assertEqual((r["verdict"], "ci" in r), (verdict, False), (blocks, verdicts))
        self.assertEqual(self.success([1] * 6, [0] * 6)["verdict"], "better")

    def test_blocks_without_a_known_cost_are_named(self):
        rs = runs([(8, 10), (8.1, 10), (7.9, 10), (8, 10), (8, 10)])
        next(r for r in rs if r["run"] == 4 and r["variant"] == "t")["agent"]["cost_usd"] = None
        r = cost(rs)
        self.assertEqual(r["blocks"], 4)
        self.assertIn("1 block left out", r["why"])
        self.assertNotIn("left out", cost(rs[:-2])["why"])


class Reviews(unittest.TestCase):
    def reviewed(self, status):
        grade = lambda st: {"passed_required": st == "pass", "details": {"g": {"required": True, "status": st}}}
        return {"variant": "v", "pre_review_grade": grade(status), "grade": grade("pass")}

    def test_a_grader_that_could_not_run_before_review_shows_no_rescue(self):
        self.assertEqual(R.review_value({"v": [self.reviewed("error")]}, ["v"]), [])
        text = "\n".join(R.review_value({"v": [self.reviewed(s) for s in ("error", "fail", "pass")]}, ["v"]))
        self.assertIn("| v | 2 | 1 | 0 | 1 | 0 |", text)
        self.assertEqual([R.rescued(self.reviewed(s)) for s in ("error", "fail", "pass")], [False, True, False])


if __name__ == "__main__":
    unittest.main()
