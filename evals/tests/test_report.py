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


if __name__ == "__main__":
    unittest.main()
