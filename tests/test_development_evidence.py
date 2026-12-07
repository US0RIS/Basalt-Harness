import unittest
from harness.development_evidence import test_summary,browser_observation,compare_profiles


class DevelopmentEvidenceTests(unittest.TestCase):
    def test_unittest_counts_and_exit_are_independent(self):
        s=test_summary("","Ran 12 tests in 1.25s\n\nFAILED (failures=2, errors=1, skipped=3)", "error",1)
        self.assertEqual((s["total"],s["passed"],s["failed"],s["errors"],s["skipped"]),(12,6,2,1,3))
        self.assertTrue(s["summary_consistent"])
        s=test_summary("Ran 2 tests in 0.1s\nOK","", "error",1)
        self.assertFalse(s["summary_consistent"])
    def test_pytest_and_unrecognized(self):
        s=test_summary("=== 2 failed, 8 passed, 1 skipped in 0.22s ===","", "error",1)
        self.assertEqual((s["total"],s["failed"],s["passed"],s["skipped"]),(11,2,8,1))
        self.assertIsNone(test_summary("all fine","", "ok",0)["passed"])
    def test_matched_profile_comparison(self):
        args=dict(viewport=(1280,720),duration_ms=1000,scenario="same workload")
        a=browser_observation("host",["logged"],["error"],{"page":{"fps":30,"frame_ms":{"p95":30}}},**args)
        b=browser_observation("host",[],[],{"page":{"fps":60,"frame_ms":{"p95":15}}},**args)
        self.assertEqual(compare_profiles(a,b,"fps",50)["improvement_pct"],100)
        self.assertTrue(compare_profiles(a,b,"frame_p95_ms",50)["passed"])
        with self.assertRaises(ValueError): compare_profiles(a,{**b,"viewport":[640,480]},"fps")
        self.assertIsNone(compare_profiles(a,b,"js_heap_bytes")["passed"])
