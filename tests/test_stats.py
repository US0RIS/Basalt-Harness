"""Statistics correctness against known values (infrastructure tests, not model evidence)."""
import math
import unittest

from harness import stats


class TestStats(unittest.TestCase):
    def test_wilson_known_values(self):
        lo, hi = stats.wilson(5, 10)
        self.assertAlmostEqual(lo, 0.2366, 3)
        self.assertAlmostEqual(hi, 0.7634, 3)
        lo, hi = stats.wilson(0, 20)
        self.assertEqual(lo, 0.0)
        self.assertAlmostEqual(hi, 0.1611, 3)
        lo, hi = stats.wilson(20, 20)
        self.assertAlmostEqual(lo, 0.8389, 3)
        self.assertEqual(hi, 1.0)
        self.assertEqual(stats.wilson(0, 0), (0.0, 0.0))

    def test_mcnemar_exact(self):
        self.assertAlmostEqual(stats.mcnemar_exact(0, 6), 0.03125)
        self.assertAlmostEqual(stats.mcnemar_exact(1, 5), 7 / 32)
        self.assertEqual(stats.mcnemar_exact(0, 0), 1.0)
        self.assertEqual(stats.mcnemar_exact(5, 5), 1.0)
        self.assertAlmostEqual(stats.mcnemar_exact(2, 9), 2 * sum(math.comb(11, i) for i in range(3)) / 2 ** 11)

    def test_paired_binary_counts(self):
        a = [True, True, False, False, True, False]
        b = [True, False, True, True, True, False]
        r = stats.paired_binary(a, b)
        self.assertEqual((r["better"], r["worse"], r["both_right"], r["both_wrong"], r["pairs"]), (2, 1, 2, 1, 6))
        self.assertAlmostEqual(r["p"], stats.mcnemar_exact(1, 2))
        with self.assertRaises(ValueError):
            stats.paired_binary([True], [True, False])

    def test_quantile_matches_numpy_convention(self):
        self.assertEqual(stats.quantile([1, 2, 3, 4], 0.5), 2.5)
        self.assertEqual(stats.quantile([1, 2, 3, 4], 0.0), 1)
        self.assertAlmostEqual(stats.quantile([1, 2, 3, 4], 0.25), 1.75)

    def test_bootstrap_ci_is_seeded_and_brackets_the_mean(self):
        xs = [1, 0, 1, 1, 0, 1, 1, 1, 0, 1, 1, 0]
        ci = stats.bootstrap_ci(xs, seed=1)
        self.assertEqual(ci, stats.bootstrap_ci(xs, seed=1))
        ys = [0.13, 0.9, 0.41, 0.77, 0.05, 0.62, 0.33, 0.88, 0.5, 0.21]
        self.assertNotEqual(stats.bootstrap_ci(ys, seed=1), stats.bootstrap_ci(ys, seed=2))
        m = sum(xs) / len(xs)
        self.assertLess(ci[0], m)
        self.assertGreater(ci[1], m)
        self.assertEqual(stats.bootstrap_ci([0.7]), (0.7, 0.7))
        self.assertIsNone(stats.bootstrap_ci([]))
        # a constant sample has a degenerate interval
        self.assertEqual(stats.bootstrap_ci([2.0] * 8), (2.0, 2.0))

    def test_bootstrap_interval_width_shrinks_with_n(self):
        small = [0, 1] * 5
        large = [0, 1] * 200
        w = lambda c: c[1] - c[0]  # noqa: E731
        self.assertGreater(w(stats.bootstrap_ci(small)), w(stats.bootstrap_ci(large)))

    def test_paired_bootstrap_diff(self):
        a = [0.0, 0.0, 1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
        b = [1.0, 1.0, 1.0, 1.0, 0.0, 1.0, 1.0, 0.0]
        r = stats.paired_bootstrap_diff(a, b, seed=3)
        self.assertAlmostEqual(r["mean_diff"], 0.5)
        self.assertGreater(r["ci"][0], 0.0)           # every pair is weakly better: interval excludes zero
        with self.assertRaises(ValueError):
            stats.paired_bootstrap_diff([1], [1, 2])
        same = stats.paired_bootstrap_diff([1.0, 0.0, 1.0], [1.0, 0.0, 1.0])
        self.assertEqual(same["ci"], (0.0, 0.0))

    def test_unpaired_bootstrap_diff(self):
        r = stats.unpaired_bootstrap_diff([1, 1, 1, 1], [3, 3, 3, 3])
        self.assertEqual(r["mean_diff"], 2.0)
        self.assertEqual(r["ci"], (2.0, 2.0))
        self.assertIsNone(stats.unpaired_bootstrap_diff([], [1]))


if __name__ == "__main__":
    unittest.main()
