import unittest
from harness.tuning_search import filter_space, search, _quality


def entry(speed, correct=True, **extra):
    return {"rows":[{"kind":"conversation","id":"one","rep":0,"correct":correct,"seconds":speed,"finish_reason":"stop"}],**extra}


class TuningSearchTests(unittest.TestCase):
    def test_bounded_matched_search_and_fresh_confirmation(self):
        calls=[]
        def evaluate(options, seed, repeats):
            calls.append((options,seed,repeats))
            return entry(10/(options.get("max-running",1)*options.get("prompt-cache",1)))
        r=search({"max-running":1,"prompt-cache":1},{"max-running":[2,4],"prompt-cache":[2,4]},
                 evaluate,max_trials=12,rounds=2,confirmation_runs=2)
        self.assertEqual(r["status"],"confirmed_screening_improvement")
        self.assertEqual(r["recommendation"],{"max-running":4,"prompt-cache":4})
        self.assertLessEqual(len(calls),12)
        self.assertEqual(len(r["comparisons"]),2)
        self.assertEqual(calls[-4][1],calls[-3][1])
        self.assertEqual(calls[-2][1],calls[-1][1])

    def test_candidate_that_regresses_or_fails_confirmation_not_recommended(self):
        def evaluate(options, seed, repeats):
            return entry(1 if options.get("spec") else 2,
                         correct=not (options.get("spec") and seed >= 102026))
        r=search({"spec":0},{"spec":[8]},evaluate,max_trials=6)
        self.assertEqual(r["status"],"confirmation_failed")
        self.assertIsNone(r["recommendation"])

    def test_missing_failed_or_incomplete_rows_do_not_win(self):
        for bad in (entry(1, None),entry(1, False),entry(1, startup_failures=["oom"]),
                    {"rows":[]}, {"rows":[{"kind":"conversation","id":"other","rep":0,"correct":True,"seconds":1}]}):
            self.assertFalse(_quality(bad,entry(2))[0])

    def test_only_advertised_and_authorized_coordinates(self):
        space={"spec":[0,8],"kv":["int8"],"imaginary":[1],"pool-workers":[4]}
        good,skipped=filter_space(space,{"--spec","--kv","--imaginary"})
        self.assertEqual(good,{"spec":[0,8]})
        self.assertEqual(len(skipped),3)
        good,_=filter_space(space,{"--spec","--kv"},allow_behavior_changes=True)
        self.assertIn("kv",good)
        with self.assertRaises(ValueError): filter_space({"port":[9999]},{"--port"})

    def test_unavailable_baseline_stops_without_recommendation(self):
        r=search({},{"spec":[8]},lambda *a:entry(1,None),max_trials=5)
        self.assertEqual(r["status"],"baseline_unavailable")
        self.assertEqual(len(r["trials"]),1)
