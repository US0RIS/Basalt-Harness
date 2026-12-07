"""Deterministic benchmark fixtures, grading and capability handling."""
import base64
import unittest
from harness.bench import build_items, run_items, summarize
from harness.imgcore import decode_png


class WorkloadTests(unittest.TestCase):
    def test_math_uses_independent_grade(self):
        from harness.bench_workloads import grade_item
        items = build_items(which=["mathematics"])
        self.assertGreaterEqual(len(items), 3)
        self.assertTrue(all(x["task"]["grader"]["type"] in ("numeric", "exact") for x in items))
        self.assertFalse(grade_item(items[0], "Answer: -1000000000", None)[0])
        self.assertNotIn("grader", items[0]["messages"][0])

    def test_grid_is_reproducible_real_image(self):
        items = build_items(seed=7, which=["multimodal"])
        self.assertEqual(items[0]["messages"], build_items(seed=7, which=["multimodal"])[0]["messages"])
        image = base64.b64decode(items[0]["messages"][0]["images"][0])
        w, h, rgb = decode_png(image, force_pure=True)
        self.assertEqual((w, h, len(rgb)), (192, 192, 192*192*3))
        answers = ["red", "blue", "green", "yellow", "purple", "orange"]
        self.assertEqual(sum(items[0]["check"](a, None) for a in answers), 1)

    def test_unavailable_vision_not_counted_as_wrong_or_success(self):
        class TextOnly:
            def supports_vision(self):
                return False
        rows = run_items(TextOnly(), build_items(which=["multimodal"]))
        self.assertEqual(rows[0]["grading_status"], "unavailable")
        self.assertIsNone(rows[0]["correct"])
        result = summarize(rows)["overall"]
        self.assertIsNone(result["accuracy"])
        self.assertEqual(result["unavailable"], 1)
