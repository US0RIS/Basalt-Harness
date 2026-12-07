import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakes import ScriptedAdapter  # noqa: E402

from harness.adapters import BackendError, OllamaAdapter  # noqa: E402
from harness.budget import AdaptiveBudget, StagnationDetector  # noqa: E402
from harness.config import Config  # noqa: E402
from harness.jobs import CycleError, JobRunner, next_run, validate_dag  # noqa: E402
from harness.orchestrator import Harness  # noqa: E402
from harness.permissions import deny_all  # noqa: E402
from harness.routing import HybridRouter, heuristic, parse_override  # noqa: E402
from harness.store import SCHEMA_V1, SCHEMA_VERSION, Store  # noqa: E402
from harness.verification import base as vb  # noqa: E402

EXACT49 = {"solution_schema": {"type": "object", "required": ["answer"]}, "solution_instructions": "Submit {answer}.",
           "checks": [{"provider": "exact_answer", "spec": {"expected_code": "def expected():\n    return pow(7, 222, 1000)"},
                       "covers_objective": True}], "positive_examples": [{"answer": 49}], "negative_examples": [{"answer": 48}]}


def wrong(n=48):
    return [{"tool_calls": [("submit_solution", {"solution": {"answer": n}})]}, f"The answer is {n}."]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = Config(workspace=str(self.tmp / "ws"), data_dir=str(self.tmp / "d"), num_ctx=65536, reserve_output=4096,
                          reviewer=False)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def H(self, ad, approver=deny_all):
        h = Harness(self.cfg, adapter=ad, approver=approver)
        self.addCleanup(h.close)
        return h


class TestRouting(unittest.TestCase):
    def test_short_hard_and_long_easy(self):
        self.assertEqual(heuristic("12 coins, 3 weighings: find the counterfeit and whether it is heavy or light. Prove "
                                   "every case.", []).mode, "verify_first")
        long_easy = "Please rewrite this email to sound warmer and more professional:\n\n" + "We got your note. " * 60
        self.assertEqual(heuristic(long_easy, []).mode, "standard")
        self.assertEqual(heuristic("hey!", []).mode, "chat")
        self.assertEqual(heuristic("what is 17*23?", []).mode, "tools")
        self.assertEqual(heuristic("refactor the auth module and fix the failing tests in the repo", []).mode, "software")
        self.assertEqual(heuristic("what are the latest sources and news on solid-state batteries? cite them", []).mode,
                         "research")
        self.assertEqual(heuristic("monitor this folder every day and summarize changes", []).mode, "autonomous")

    def test_followup_and_risk(self):
        d = heuristic("now do it for 15 coins", [{"role": "user", "content": "x"}], prev_mode="verify_first")
        self.assertEqual(d.mode, "verify_first")
        self.assertEqual(heuristic("delete the production database and send the email", []).risk, "high")

    def test_overrides(self):
        self.assertEqual(parse_override("/mode research /profile max find x"), ("research", "max", "find x"))
        self.assertEqual(parse_override("/direct hi")[0], "chat")
        self.assertEqual(parse_override("/software fix bug")[0], "software")

    def test_model_classifier_only_when_inconclusive(self):
        calls = []

        def clf(text, hist):
            calls.append(text)
            return {"mode": "verify_first", "difficulty": 0.9, "needs_tools": True, "verifiable": True, "ambiguous": False,
                    "risk": "low", "reason": "subtle"}
        r = HybridRouter(clf, threshold=0.6)
        self.assertEqual(r.decide("hello", []).mode, "chat")
        self.assertEqual(calls, [])
        d = r.decide("Which is larger, the number of ways to tile a 2x10 board with dominoes or 90?", [])
        self.assertEqual(d.source, "model")
        self.assertEqual(d.mode, "verify_first")
        self.assertGreaterEqual(d.difficulty, 0.9)
        broken = HybridRouter(lambda t, h: (_ for _ in ()).throw(RuntimeError("down")), threshold=0.99)
        self.assertIn("classifier failed", broken.decide("tell me about rocks", []).reason)


class TestBudget(unittest.TestCase):
    def test_profiles_scale(self):
        easy, hard = AdaptiveBudget("balanced", 0.0), AdaptiveBudget("balanced", 1.0)
        self.assertLess(easy.max_iterations, hard.max_iterations)
        self.assertLess(AdaptiveBudget("speed", 0.5).max_iterations, AdaptiveBudget("max", 0.5).max_iterations)
        b = AdaptiveBudget("balanced", 0.5)
        r = b.max_repairs
        b.reward_progress("x")
        self.assertEqual(b.max_repairs, r + 1)
        for _ in range(10):
            b.reward_progress("x")
        self.assertEqual(b.max_repairs, b.repair_cap)

    def test_stagnation_signals(self):
        s = StagnationDetector()
        for _ in range(3):
            sig = s.tool_call("calculator", {"expression": "1+1"}, "ok")
        self.assertEqual(sig[0].kind, "repeated_call")
        for i in range(3):
            sig = s.tool_call("fs_read", {"path": str(i)}, "error")
        self.assertEqual(sig[0].kind, "failing_tool")
        s.candidate({"a", "b"})
        sig, prog = s.candidate({"a", "b"})
        self.assertEqual(sig[0].kind, "no_progress")
        _, prog = s.candidate({"a"})
        self.assertTrue(prog)
        s.variables({"x": 1})
        s.variables({"x": 2})
        self.assertEqual(s.variables({"x": 1})[0].kind, "oscillation")
        rep = ("Let me reconsider the second weighing carefully again now.\n" * 200)
        self.assertTrue(any(x.kind == "repetitive_reasoning" for x in s.generation("a", rep)))
        self.assertTrue(any(x.kind == "circular" for x in (s.generation("same", ""), s.generation("same", ""))[1]))


class TestStrategies(Base):
    def test_strategy_escalation_and_best_of_n(self):
        solve = []
        for _ in range(4):
            solve += wrong()
        solve += wrong()                      # diverse attempt 1: still wrong
        for _ in range(4):
            solve += [{"tool_calls": [("submit_solution", {"solution": {"answer": 49}})]}, "The answer is 49."]
        ad = ScriptedAdapter(self.cfg, plan=[json.dumps(EXACT49)], solve=solve)
        from tests.fakes import TrustedFixtureHarness
        h = TrustedFixtureHarness(self.cfg, adapter=ad, approver=deny_all)
        self.addCleanup(h.close)
        events = []
        out = h.ask(h.store.new_session(), "/mode verify_first /profile max 7^222 mod 1000",
                    on_event=lambda k, d: events.append((k, d)))
        strategies = [d["strategy"] for k, d in events if k == "strategy" and not d.get("immediate")]
        self.assertEqual(strategies[:3], ["reframe", "fresh_restart", "diverse_candidates"])
        temps = [c["sampling"].temperature for c in ad.calls if c["purpose"] == "solve" and c["sampling"] is not None]
        self.assertTrue(any(t > 0.6 for t in temps))                     # reframe raised diversity
        self.assertTrue(any("START OVER" in (m.get("content") or "") for c in ad.calls for m in c["messages"]))
        cand = [d for k, d in events if k == "candidates"]
        self.assertTrue(cand)
        self.assertEqual(out.verification_status, vb.DETERMINISTIC, out.render())
        self.assertIn("49", out.answer)


class TestReviewer(Base):
    def test_blind_review_finds_defect_and_drives_repair(self):
        contract = json.dumps({"objective": "multiply", "deliverables": [], "hard_constraints": ["show the product"],
                               "acceptance_tests": ["the product of 6 and 7 is stated correctly"], "assumptions": [],
                               "task_kind": "math", "complexity": "standard", "output_format": "text"})
        review_bad = json.dumps({"criteria": [{"criterion": "product stated", "status": "fail",
                                               "reason": "the answer never states the numeric product"}],
                                 "defects": [{"description": "missing result", "counterexample": "no number given",
                                              "violated_criterion": "product stated", "severity": "major"}]})
        review_ok = json.dumps({"criteria": [{"criterion": "product stated", "status": "pass", "reason": "states 42"}],
                                "defects": []})
        ad = ScriptedAdapter(self.cfg, contract=[contract], review=[review_bad, review_ok], solve=[
            {"content": "SECRET_SOLVER_REASONING", "tool_calls": [("calculator", {"expression": "6*7"})]},
            "I computed it.", "6 * 7 = 42"])
        self.cfg.reviewer = True
        h = self.H(ad)
        out = h.ask(h.store.new_session(), "/mode tools /profile balanced multiply 6 by 7")
        reviews = [c for c in ad.calls if c["purpose"] == "review"]
        self.assertEqual(len(reviews), 2)
        payload = " ".join(m["content"] for m in reviews[0]["messages"])
        self.assertNotIn("SECRET_SOLVER_REASONING", payload)            # blind: no solver reasoning
        self.assertIn("same model as solver", out.render() + json.dumps(out.report.to_dict()))
        self.assertNotEqual(out.verification_status, vb.FAILED)
        self.assertEqual(out.metrics["budget"]["repairs"], 1)

    def test_roles_can_use_separate_backends(self):
        self.cfg.roles = {"reviewer": {"backend": "ollama", "base_url": "http://127.0.0.1:1", "model": "other-model"},
                          "planner": {"model": "planner-model", "sampling": {"temperature": 0.1}}}
        ad = ScriptedAdapter(self.cfg)
        h = self.H(ad)
        self.assertIsInstance(h.roles["reviewer"].adapter, OllamaAdapter)
        self.assertEqual(h.roles["reviewer"].model, "other-model")
        self.assertIs(h.roles["planner"].adapter, ad)
        self.assertEqual(h.roles["planner"].sampling.temperature, 0.1)
        self.assertTrue(h.roles["reviewer"].independent_model)


class TestCheckpointResume(Base):
    def test_cancel_then_resume_without_repeating_side_effects(self):
        cancel = threading.Event()

        def after_write(kind, data):
            if kind == "tool_end" and data.get("name") == "fs_write" and data.get("status") == "ok":
                cancel.set()
        ad = ScriptedAdapter(self.cfg, solve=[{"tool_calls": [("fs_write", {"path": "a.txt", "content": "one"})]}])
        h = self.H(ad)
        sid = h.store.new_session()
        out = h.ask(sid, "/mode tools write a.txt", cancel=cancel, on_event=after_write)
        self.assertEqual(out.status, "cancelled")
        tid = out.task_id
        self.assertTrue((self.tmp / "ws" / "a.txt").exists())
        cp = h.store.latest_checkpoint(tid)
        self.assertIsNotNone(cp)
        ad.queues["solve"] = [{"tool_calls": [("fs_write", {"path": "a.txt", "content": "one"})]},
                              "I've created the file a.txt."]
        out2 = h.resume(tid)
        self.assertIn(out2.status, ("completed", "completed_unverified"), out2.render())
        writes = [r for r in h.store.task_tool_calls(tid) if r["tool"] == "fs_write"]
        self.assertEqual(len(writes), 1)                                  # deduplicated, not re-executed
        self.assertTrue(any("deduplicated" in (m.get("content") or "") for c in ad.calls for m in c["messages"]))
        self.assertTrue(any("RESUMED" in n for n in out2.notes))

    def test_cancellation_before_admission_does_not_reserve_idempotency(self):
        cancel = threading.Event()
        def cancel_before_tool(messages, kw):
            cancel.set()
            return {"tool_calls": [("fs_write", {"path": "not-yet.txt", "content": "later"})]}
        ad = ScriptedAdapter(self.cfg, solve=[cancel_before_tool])
        h = self.H(ad)
        out = h.ask(h.store.new_session(), "/mode tools write not-yet.txt", cancel=cancel)
        self.assertEqual(out.status, "cancelled")
        self.assertFalse((self.tmp / "ws" / "not-yet.txt").exists())
        self.assertEqual(len(h.store.task_tool_calls(out.task_id)), 0)
        self.assertTrue(any(e["kind"] == "tool_admission_rejected" for e in h.store.events_since(0, out.task_id)))
        ad.queues["solve"] = [{"tool_calls": [("fs_write", {"path": "not-yet.txt", "content": "later"})]}, "File created."]
        resumed = h.resume(out.task_id)
        self.assertIn(resumed.status, ("completed", "completed_unverified"))
        self.assertEqual((self.tmp / "ws" / "not-yet.txt").read_text(), "later")
        self.assertEqual(len(h.store.task_tool_calls(out.task_id)), 1)

    def test_crash_recovery_and_stale_state(self):
        cancel = threading.Event()

        def after_write(kind, data):
            if kind == "tool_end" and data.get("name") == "fs_write" and data.get("status") == "ok":
                cancel.set()
        ad = ScriptedAdapter(self.cfg, solve=[{"tool_calls": [("fs_write", {"path": "b.txt", "content": "v1"})]}])
        h = Harness(self.cfg, adapter=ad, approver=deny_all)
        out = h.ask(h.store.new_session(), "/mode tools write b.txt", cancel=cancel, on_event=after_write)
        tid = out.task_id
        h.store.set_task_status(tid, "running")       # simulate a process killed mid-task
        h.close()
        (self.tmp / "ws" / "b.txt").write_text("changed by someone else")
        ad2 = ScriptedAdapter(self.cfg, solve=["Done; the file was changed externally so I left it."])
        h2 = self.H(ad2)
        self.assertEqual(h2.store.task(tid)["status"], "interrupted")
        out2 = h2.resume(tid)
        self.assertTrue(any("changed since they were written" in n for n in out2.notes))
        # The deliverable on disk no longer matches what the agent wrote: reported, not hidden.
        self.assertEqual(out2.status, "failed_verification")
        self.assertIn("hash mismatch", out2.render())


class TestJobs(Base):
    def wait(self, jr, jid, statuses, timeout=20):
        t0 = time.time()
        while time.time() - t0 < timeout:
            j = jr.job(jid)
            if j["status"] in statuses:
                return j
            time.sleep(0.1)
        self.fail(f"job {jid} stuck in {jr.job(jid)['status']}")

    def test_worker_runs_job_and_schedule_requeues(self):
        ad = ScriptedAdapter(self.cfg, solve=["hello there"] * 5)
        h = self.H(ad)
        jr = JobRunner(h)
        jid = jr.submit("hi", schedule={"every_s": 60})
        jr.start(1)
        try:
            t0 = time.time()
            while jr.job(jid)["result"] is None and time.time() - t0 < 20:
                time.sleep(0.1)
            j = jr.job(jid)
            self.assertEqual(j["status"], "queued")
            self.assertGreater(j["next_run_at"], time.time() + 50)
            self.assertIn("hello", json.loads(j["result"])["answer"])
        finally:
            jr.stop()

    def test_retry_backoff_then_fail(self):
        class Boom(ScriptedAdapter):
            def chat(self, *a, **k):
                raise BackendError("connection", "backend down")
        # Durable tasks normally WAIT for a crashed backend (waiting_backend); this test covers the job retry path itself.
        self.cfg.durability = {"backend_wait": {"enabled": False}}
        h = self.H(Boom(self.cfg))
        jr = JobRunner(h)
        jid = jr.submit("hi", max_attempts=2)
        jr.run_job(jr.claim())
        j = jr.job(jid)
        self.assertEqual((j["status"], j["attempts"]), ("queued", 1))
        self.assertGreater(j["next_run_at"], time.time() + 3)
        self.assertIn("job finished without success", j["error"])
        with h.store.lock:
            h.store.db.execute("UPDATE jobs SET next_run_at=0 WHERE id=?", (jid,))
        jr.run_job(jr.claim())
        self.assertEqual(jr.job(jid)["status"], "failed")

    def test_pause_resume_cancel_restart(self):
        h = self.H(ScriptedAdapter(self.cfg))
        jr = JobRunner(h)
        jid = jr.submit("x")
        self.assertTrue(jr.pause(jid))
        self.assertIsNone(jr.claim())
        self.assertTrue(jr.resume(jid))
        self.assertEqual(jr.claim(), jid)
        self.assertTrue(jr.cancel(jid))
        self.assertEqual(jr.job(jid)["status"], "cancelled")
        self.assertTrue(jr.restart(jid))
        self.assertEqual(jr.job(jid)["status"], "queued")

    def test_expired_lease_is_recovered(self):
        h = self.H(ScriptedAdapter(self.cfg))
        jr = JobRunner(h)
        jid = jr.submit("x")
        self.assertEqual(jr.claim(), jid)
        with h.store.lock:
            h.store.db.execute("UPDATE jobs SET lease_expires=? WHERE id=?", (time.time() - 1, jid))
        h.store._mark_interrupted()
        self.assertEqual(jr.job(jid)["status"], "queued")

    def test_dag_cycle_detection(self):
        with self.assertRaises(CycleError):
            validate_dag([{"id": "a", "deps": ["b"]}, {"id": "b", "deps": ["a"]}])
        with self.assertRaises(ValueError):
            validate_dag([{"id": "a", "deps": ["zz"]}])
        self.assertEqual(validate_dag([{"id": "b", "deps": ["a"]}, {"id": "a", "deps": []}]), ["a", "b"])
        with self.assertRaises(ValueError):
            next_run({"weird": 1}, time.time())

    def test_dag_parallel_dynamic_and_integration(self):
        def by_node(messages, kw):
            req = messages[-1]["content"]
            if "SUBTASK 'a'" in req:
                return 'Part A done.\n```json\n{"new_subtasks": [{"id": "a2", "request": "polish A"}]}\n```'
            if "SUBTASK 'a2'" in req:
                return "A polished."
            if "SUBTASK 'b'" in req:
                return "Part B done."
            if "SUBTASK 'final'" in req:
                assert "A polished." in req and "Part B done." in req
                return "FINAL REPORT combining A and B."
            return "?"
        self.cfg.jobs["workers"] = 2
        ad = ScriptedAdapter(self.cfg, solve=[by_node] * 10)
        h = self.H(ad)
        jr = JobRunner(h)
        nodes = [{"id": "a", "request": "do A", "deps": []}, {"id": "b", "request": "do B", "deps": []},
                 {"id": "final", "request": "integrate", "deps": ["a", "b"]}]
        jid = jr.create_dag_job("write a report", nodes, None)
        res = jr.run_dag(jid, threading.Event(), None)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["answer"], "FINAL REPORT combining A and B.")
        j = jr.job(jid)
        ids = {n["node_id"]: n for n in j["nodes"]}
        self.assertIn("a2", ids)
        self.assertEqual(ids["a2"]["origin"], "dynamic:a")
        self.assertIn("a2", ids["final"]["deps"])

    def test_dag_failure_blocks_dependents(self):
        def fail_a(messages, kw):
            raise BackendError("http", "HTTP 500 permanent")   # (oom/connection are waited out by durable tasks)
        ad = ScriptedAdapter(self.cfg, solve=[fail_a, fail_a, "B ok"])
        h = self.H(ad)
        jr = JobRunner(h)
        jid = jr.create_dag_job("x", [{"id": "a", "request": "A", "deps": []}, {"id": "c", "request": "C", "deps": ["a"]}],
                                None)
        res = jr.run_dag(jid, threading.Event(), None)
        self.assertFalse(res["ok"])
        st = {n["node_id"]: n["status"] for n in jr.job(jid)["nodes"]}
        self.assertEqual(st, {"a": "failed", "c": "blocked"})


class TestStoreIntegrity(Base):
    def test_concurrent_tasks(self):
        ad = ScriptedAdapter(self.cfg, solve=["ok"] * 40)
        h = self.H(ad)
        errs = []

        def run(i):
            try:
                h.ask(h.store.new_session(), "hi")
            except Exception as e:
                errs.append(e)
        ts = [threading.Thread(target=run, args=(i,)) for i in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        self.assertEqual(errs, [])
        n = h.store.db.execute("SELECT COUNT(*) FROM tasks WHERE status IN ('completed','completed_unverified')").fetchone()[0]
        self.assertEqual(n, 8)
        self.assertEqual(h.store.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_corrupted_database_is_quarantined(self):
        d = self.tmp / "corrupt"
        d.mkdir()
        (d / "harness.db").write_bytes(b"this is not a sqlite database" * 100)
        st = Store(d)
        try:
            self.assertIsNotNone(st.recovered_from)
            self.assertTrue(list(d.glob("harness.db.corrupt-*")))
            sid = st.new_session()
            self.assertTrue(sid)
        finally:
            st.close()

    def test_migration_from_v1(self):
        d = self.tmp / "v1"
        d.mkdir()
        db = sqlite3.connect(d / "harness.db")
        db.executescript(SCHEMA_V1)
        db.execute("INSERT INTO memory(scope,content,kind,provenance,status,confidence,sensitivity,created,updated) "
                   "VALUES('global','likes tea','preference','{}','active',1,'normal',0,0)")
        db.commit()
        db.close()
        st = Store(d)
        try:
            self.assertEqual(st.schema_version(), SCHEMA_VERSION)   # 3 = agent tables, 4 = durability/observability tables
            r = st.db.execute("SELECT store, content FROM memory").fetchone()
            self.assertEqual((r["store"], r["content"]), ("semantic", "likes tea"))
            st.checkpoint("t1", {"x": 1})
            self.assertEqual(st.latest_checkpoint("t1")["state"], {"x": 1})
        finally:
            st.close()


if __name__ == "__main__":
    unittest.main()
