import unittest
from harness.measurement import distribution,tool_timings,workload_throughput
from harness.bench import summarize


class MeasurementTests(unittest.TestCase):
    def test_tool_missing_execution_is_not_zero(self):
        r=tool_timings([{"tool":"read","status":"ok","duration_s":2},
                        {"tool":"read","status":"ok","duration_s":3,"execution_duration_s":1,"queue_s":.5},
                        {"tool":"write","status":"not_executed","duration_s":1,"queue_s":.25}])
        self.assertEqual(r["overall"]["calls"],3)
        self.assertEqual(r["overall"]["execution"]["samples"],1)
        self.assertEqual(r["overall"]["execution"]["total_s"],1)
        self.assertIsNone(r["by_tool"]["write"]["execution"]["total_s"])
        self.assertEqual(r["overall"]["queue"]["total_s"],.75)
        self.assertEqual(r["overall"]["journal_wall"]["total_s"],6)
    def test_token_weighted_decode_and_end_to_end_metrics_are_distinct(self):
        rs=[{"kind":"coding","id":"a","rep":0,"correct":True,"seconds":3,"grading_seconds":1,
             "completion_tokens":100,"decode_tps":100},
            {"kind":"coding","id":"b","rep":0,"correct":True,"seconds":10,
             "completion_tokens":200,"decode_tps":25},
            {"kind":"coding","id":"c","rep":0,"correct":None,"seconds":2,"error":"timeout"},
            {"kind":"coding","id":"d","rep":0,"correct":None,"grading_status":"unavailable"}]
        r=summarize(rs)["overall"]["throughput"]
        self.assertEqual(r["peak_observed_call_decode_tps"],100)
        self.assertAlmostEqual(r["sustained_decode_tps"],300/9)
        self.assertEqual(r["serial_task_elapsed_s"],16)
        self.assertEqual(r["serial_tasks_per_s"],3/16)
        self.assertEqual(r["serial_successful_tasks_per_s"],2/16)
    def test_missing_rates_and_timings_are_unavailable(self):
        r=workload_throughput([{"correct":None,"grading_status":"unavailable"}])
        self.assertIsNone(r["sustained_decode_tps"])
        self.assertIsNone(r["serial_tasks_per_s"])
        self.assertEqual(distribution([None,float("nan"),-1])["samples"],0)
