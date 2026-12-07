"""Durable execution, error recovery, progress, streaming and observability (SPEC 9, 13, 14, 17D)."""
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.fakes import ScriptedAdapter  # noqa: E402

from harness import progress as prog  # noqa: E402
from harness import telemetry as tel  # noqa: E402
from harness.adapters import BackendError, Capabilities  # noqa: E402
from harness.config import Config  # noqa: E402
from harness.durable import SNAPSHOT_FIELDS, FailureGuard  # noqa: E402
from harness.jobs import JobRunner  # noqa: E402
from harness.orchestrator import Harness  # noqa: E402
from harness.permissions import ApprovalQueue, deny_all  # noqa: E402
from harness.server import HarnessServer  # noqa: E402
from harness.state import TaskState  # noqa: E402
from harness.store import Store  # noqa: E402
from harness.streaming import EventHub, Subscriber  # noqa: E402

FAST = {"backend_wait": {"initial_s": 0.02, "max_s": 0.05, "resource_initial_s": 0.02, "resource_retries": 4},
        "streaming": {"flush_ms": 20, "heartbeat_s": 0.5, "write_timeout_s": 1.0}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = Config(workspace=str(self.tmp / "ws"), data_dir=str(self.tmp / "d"), num_ctx=65536, reserve_output=4096,
                          reviewer=False)
        self.cfg.durability = json.loads(json.dumps(FAST))
        self.cfg.policy.update(overwrite="allow")
        self.cfg.taint_escalation = False        # reading a file must not turn later writes into approval prompts here
        self.cfg.jobs = {"workers": 1, "lease_s": 300, "poll_s": 0.05}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def H(self, ad=None, cfg=None):
        h = Harness(cfg or self.cfg, adapter=ad or ScriptedAdapter(cfg or self.cfg), approver=deny_all)
        self.addCleanup(h.close)
        return h

    def wait_for(self, fn, timeout=20, what="condition"):
        t0 = time.time()
        while time.time() - t0 < timeout:
            v = fn()
            if v:
                return v
            time.sleep(0.03)
        self.fail(f"timed out waiting for {what}")

    def events(self, h, kind, task=None):
        return [e for e in h.store.events_since(0, task, 100000) if e["kind"] == kind]


def write(path, content, mode="create"):
    return {"tool_calls": [("fs_write", {"path": path, "content": content, "mode": mode})]}


# =========================================================================== 9.1 durable state
class TestDurableState(Base):
    def test_checkpoint_contains_every_91_field(self):
        ad = ScriptedAdapter(self.cfg, solve=[write("a.txt", "one"), "I created a.txt."])
        h = self.H(ad)
        out = h.ask(h.store.new_session(), "/mode tools write a.txt containing one", mode="tools")
        cp = h.store.latest_checkpoint(out.task_id)
        d = cp["state"]["durable"]
        for k in SNAPSHOT_FIELDS:
            self.assertIn(k, d, k)
        self.assertEqual(d["objective"]["text"], h.store.task(out.task_id)["request"])
        self.assertEqual(d["objective"]["sha256"], hashlib.sha256(d["objective"]["text"].encode()).hexdigest())
        self.assertTrue(any(c["tool"] == "fs_write" for c in d["tool_history"]))
        self.assertEqual(len(d["completed_work"]["tool_calls"]), 1)
        self.assertTrue(any(a["kind"] == "file" for a in d["artifacts"]))
        self.assertGreaterEqual(d["resource_usage"]["generations"], 1)
        self.assertIn("budget", d["resource_usage"])
        self.assertIn("plan", d)
        self.assertIn("phase", d["plan"])
        self.assertIn("nodes", d["dependencies"])
        self.assertIsInstance(d["blockers"], list)
        self.assertIn("rejected", d["failed_approaches"])
        self.assertIsInstance(d["verification_results"], list)
        # the model-visible state view must not carry this operator-side record
        from harness.tools import t_context_read
        r = t_context_read(SimpleNamespace(store=h.store, task_id=out.task_id), {"id": "state"})
        self.assertNotIn('"durable"', r.output)

    def test_checkpoint_is_checksummed_and_corrupt_latest_falls_back(self):
        st = Store(self.tmp / "s")
        self.addCleanup(st.close)
        for i in range(3):
            st.checkpoint("t", {"i": i, "objective": "keep me"})
        with st.lock:
            st.db.execute("UPDATE checkpoints SET state=replace(state,'\"i\": 2','\"i\": 9') WHERE task_id='t' AND seq=3")
        cp = st.latest_checkpoint("t")
        self.assertEqual((cp["seq"], cp["state"]["i"]), (2, 1))                 # checksum mismatch -> previous checkpoint
        ev = [e for e in st.events_since(0, "t") if e["kind"] == "checkpoint_corrupt"]
        self.assertEqual(ev[0]["data"]["skipped_seq"], [3])
        self.assertEqual([c["valid"] for c in st.checkpoint_list("t")], [True, True, False])
        with st.lock:   # structurally broken JSON is also skipped
            st.db.execute("UPDATE checkpoints SET state='{not json', sha=NULL WHERE task_id='t' AND seq=2")
        self.assertEqual(st.latest_checkpoint("t")["seq"], 1)
        with st.lock:
            st.db.execute("UPDATE checkpoints SET state='x', sha='bad' WHERE task_id='t' AND seq=1")
        self.assertIsNone(st.latest_checkpoint("t"))

    def test_checkpoint_write_is_atomic(self):
        st = Store(self.tmp / "s")
        self.addCleanup(st.close)
        st.checkpoint("t", {"v": 1})
        real = st.db

        class Boom:
            def __getattr__(self, n):
                return getattr(real, n)

            def execute(self, sql, *a):
                if sql.startswith("DELETE FROM checkpoints"):
                    raise sqlite3.OperationalError("disk full")
                return real.execute(sql, *a)
        st.db = Boom()
        with self.assertRaises(sqlite3.OperationalError):
            st.checkpoint("t", {"v": 2})
        st.db = real
        self.assertEqual([c["seq"] for c in st.checkpoint_list("t")], [1])         # the half-written row rolled back
        self.assertEqual(st.latest_checkpoint("t")["state"], {"v": 1})
        self.assertEqual(st.checkpoint("t", {"v": 3}), 2)

    def test_resume_survives_corrupt_latest_checkpoint(self):
        cancel = threading.Event()

        def write_then_cancel(messages, kw):
            cancel.set()
            return write("a.txt", "one")
        ad = ScriptedAdapter(self.cfg, solve=[write_then_cancel])
        h = self.H(ad)
        out = h.ask(h.store.new_session(), "/mode tools write a.txt", cancel=cancel, mode="tools")
        tid = out.task_id
        seqs = [c["seq"] for c in h.store.checkpoint_list(tid)]
        with h.store.lock:
            h.store.db.execute("UPDATE checkpoints SET state=substr(state,1,40) WHERE task_id=? AND seq=?", (tid, seqs[-1]))
        ad.queues["solve"] = [write("a.txt", "one"), "done a.txt"]
        out2 = h.resume(tid)
        self.assertIn(out2.status, ("completed", "completed_unverified"), out2.render())
        self.assertTrue(self.events(h, "checkpoint_corrupt", tid))
        self.assertEqual(len([r for r in h.store.task_tool_calls(tid) if r["tool"] == "fs_write"]), 1)


# =========================================================================== 9 survive: backend / resources / pause
class FlakyAdapter(ScriptedAdapter):
    """Model server that 'crashes' on the first chat call and is unreachable until the test brings it back."""

    def __init__(self, cfg, fail_kind="connection", fails=1, **kw):
        super().__init__(cfg, **kw)
        self.down = False
        self.fail_kind, self.fails = fail_kind, fails
        self.probes = 0

    def probe(self):
        self.probes += 1
        self.caps = Capabilities(reachable=not self.down, backend="flaky", model="m", model_present=not self.down, tools=True,
                                 thinking=True)
        return self.caps

    def chat(self, messages, **kw):
        sys_text = messages[0]["content"] if messages and messages[0]["role"] == "system" else ""
        if self.fails > 0 and "Classify the user's request" not in sys_text:       # the router's classifier call is exempt
            self.fails -= 1
            if self.fail_kind == "connection":
                self.down = True
            raise BackendError(self.fail_kind, "simulated outage")
        return super().chat(messages, **kw)


class TestSurvival(Base):
    def test_backend_crash_job_waits_then_resumes_automatically(self):
        ad = FlakyAdapter(self.cfg, solve=["all good after outage"])
        h = self.H(ad)
        jr = JobRunner(h)
        jid = jr.submit("say something")
        jr.start(1)
        self.addCleanup(jr.stop)
        self.wait_for(lambda: jr.job(jid)["status"] == "waiting_backend", what="job waiting_backend")
        tid = h.store.job_tasks(jid)[0]["id"]
        self.assertEqual(h.store.task(tid)["status"], "waiting_backend")
        time.sleep(0.2)
        self.assertEqual(jr.job(jid)["status"], "waiting_backend")                 # still waiting, not failed/retried
        self.assertGreaterEqual(ad.probes, 2)                                       # backoff health polling
        ad.down = False                                                            # backend returns
        j = self.wait_for(lambda: jr.job(jid)["status"] == "succeeded" and jr.job(jid), what="job success")
        self.assertEqual(j["attempts"], 0)
        self.assertIn("all good", json.loads(j["result"])["answer"])
        kinds = [e["kind"] for e in h.store.events_since(0, tid, 1000)]
        self.assertIn("backend_waiting", kinds)
        self.assertIn("backend_poll", kinds)
        self.assertIn("backend_restored", kinds)
        self.assertEqual(len(h.store.job_tasks(jid)), 1)

    def test_oom_is_backoff_not_failure_and_bounded(self):
        ad = FlakyAdapter(self.cfg, fail_kind="oom", fails=2, solve=["fits now"])
        h = self.H(ad)
        jr = JobRunner(h)
        jid = jr.submit("hi")
        jr.run_job(jr.claim())
        j = jr.job(jid)
        self.assertEqual(j["status"], "succeeded")
        w = self.events(h, "backend_waiting")
        self.assertEqual(w[0]["data"]["mode"], "resource")
        # permanent exhaustion is bounded: the error surfaces after resource_retries
        ad2 = FlakyAdapter(self.cfg, fail_kind="oom", fails=99)
        self.cfg.durability["backend_wait"]["resource_retries"] = 2
        h2 = Harness(self.cfg, adapter=ad2, approver=deny_all)
        self.addCleanup(h2.close)
        jr2 = JobRunner(h2)
        jid2 = jr2.submit("hi", max_attempts=1)
        jr2.run_job(jr2.claim())
        self.assertEqual(jr2.job(jid2)["status"], "failed")

    def test_interactive_requests_do_not_wait(self):
        ad = FlakyAdapter(self.cfg, fails=99)
        h = self.H(ad)
        t0 = time.time()
        out = h.ask(h.store.new_session(), "hello")
        self.assertEqual(out.status, "error")
        self.assertLess(time.time() - t0, 5)

    def test_cancel_during_backend_wait_is_prompt(self):
        ad = FlakyAdapter(self.cfg, fails=99)
        h = self.H(ad)
        cancel = threading.Event()
        res = {}
        t = threading.Thread(target=lambda: res.setdefault("o", h.ask(h.store.new_session(), "hello", cancel=cancel, job_id="Jx")))
        t.start()
        self.wait_for(lambda: self.events(h, "backend_waiting"), what="waiting")
        cancel.set()
        t.join(10)
        self.assertFalse(t.is_alive())
        self.assertIn(res["o"].status, ("cancelled", "error"))

    def test_restart_recovery_resumes_same_task_without_reexecuting_tools(self):
        class Crash(BaseException):
            pass

        def crash(messages, kw):
            raise Crash()                                   # the process "dies" here: no handlers run
        ad = ScriptedAdapter(self.cfg, solve=[write("a.txt", "one"), crash])
        h = Harness(self.cfg, adapter=ad, approver=deny_all)
        jr = JobRunner(h)
        jid = jr.submit("/mode tools create a.txt", mode="tools", profile="high")
        with self.assertRaises(Crash):
            jr.run_job(jr.claim())
        tid = h.store.job_tasks(jid)[0]["id"]
        with h.store.lock:   # the dead process's lease: a pid that no longer exists
            h.store.db.execute("UPDATE jobs SET lease_owner='worker-99999999-dead' WHERE id=?", (jid,))
        before = [dict(r) for r in h.store.task_tool_calls(tid)]
        req = h.store.task(tid)["request"]
        h.store.close()                                     # simulates process death (no job requeue, task left 'running')
        self.assertEqual(len(before), 1)

        ad2 = ScriptedAdapter(self.cfg, solve=[write("a.txt", "one"), write("b.txt", "two"), "both files exist"])
        h2 = Harness(self.cfg, adapter=ad2, approver=deny_all)
        self.addCleanup(h2.close)
        self.assertEqual(h2.store.task(tid)["status"], "interrupted")
        jr2 = JobRunner(h2)
        jr2.start(1)
        self.addCleanup(jr2.stop)
        j = self.wait_for(lambda: jr2.job(jid)["status"] == "succeeded" and jr2.job(jid), what="resumed job")
        self.assertEqual([t["id"] for t in h2.store.job_tasks(jid)], [tid])         # same task, objective intact
        self.assertEqual(h2.store.task(tid)["request"], req)
        calls = [dict(r) for r in h2.store.task_tool_calls(tid) if r["tool"] == "fs_write"]
        self.assertEqual(len(calls), 2)                                              # a.txt once (dedup), b.txt new
        self.assertEqual({c["id"]: c["ended"] for c in calls}[before[0]["id"]], before[0]["ended"])
        self.assertEqual((self.tmp / "ws" / "b.txt").read_text(), "two")
        self.assertTrue(self.events(h2, "job_recovered"))
        self.assertTrue(any(e["kind"] == "resumed" for e in h2.store.events_since(0, tid, 1000)))
        self.assertIn("both files", json.loads(j["result"])["answer"])

    def test_recover_skips_live_worker_and_requeues_dead_one(self):
        h = self.H()
        jr = JobRunner(h)
        a, b = jr.submit("x"), jr.submit("y")
        with h.store.lock:
            h.store.db.execute("UPDATE jobs SET status='running', lease_owner=?, lease_expires=? WHERE id=?",
                               (f"worker-{os.getpid()}-other", time.time() + 100, a))
            h.store.db.execute("UPDATE jobs SET status='running', lease_owner='worker-99999999-x', lease_expires=? WHERE id=?",
                               (time.time() + 100, b))
        r = jr.recover()
        self.assertEqual((r["requeued"], r["skipped_alive"]), ([b], [a]))
        self.assertEqual(jr.job(b)["status"], "queued")
        self.assertEqual(jr.recover(force=True)["requeued"], [a])

    def test_pause_parks_at_safe_point_and_resume_continues_in_place(self):
        started, go = threading.Event(), threading.Event()

        def first(messages, kw):
            started.set()
            go.wait(10)
            return write("a.txt", "one")
        ad = ScriptedAdapter(self.cfg, solve=[first, write("b.txt", "two"), "done"])
        h = self.H(ad)
        jr = JobRunner(h)
        jid = jr.submit("write files", mode="tools", profile="high")
        jr.start(1)
        self.addCleanup(jr.stop)
        self.assertTrue(started.wait(10))
        self.assertTrue(jr.pause(jid))                                  # requested mid-generation: not killed, parks at next checkpoint
        go.set()
        tid = self.wait_for(lambda: (h.store.job_tasks(jid) or [None])[0] and h.store.job_tasks(jid)[0]["id"])
        self.wait_for(lambda: h.store.task(tid)["status"] == "paused", what="task parked")
        self.assertTrue((self.tmp / "ws" / "a.txt").exists())          # completed work persisted
        n = len([c for c in ad.calls if c["purpose"] == "solve"])
        time.sleep(0.4)
        self.assertEqual(len([c for c in ad.calls if c["purpose"] == "solve"]), n)       # no further inference while paused
        self.assertEqual(jr.job(jid)["status"], "paused")
        self.assertTrue(h.store.latest_checkpoint(tid)["state"]["durable"]["completed_work"]["tool_calls"])
        self.assertTrue(jr.resume(jid))
        self.wait_for(lambda: jr.job(jid)["status"] == "succeeded", what="job done after resume")
        self.assertEqual(len(h.store.job_tasks(jid)), 1)
        self.assertEqual(len([r for r in h.store.task_tool_calls(tid) if r["tool"] == "fs_write"]), 2)
        kinds = [e["kind"] for e in h.store.events_since(0, tid, 1000)]
        self.assertIn("task_paused", kinds)
        self.assertIn("task_resumed", kinds)

    def test_paused_job_after_restart_resumes_from_checkpoint(self):
        ad = ScriptedAdapter(self.cfg, solve=[write("a.txt", "one"), "done"])
        h = self.H(ad)
        jr = JobRunner(h)
        jid = jr.submit("w", mode="tools", profile="high")
        self.assertTrue(jr.pause(jid))
        self.assertIsNone(jr.claim())
        self.assertTrue(jr.resume(jid))
        jr.run_job(jr.claim())
        self.assertEqual(jr.job(jid)["status"], "succeeded")

    def test_windows_task_scheduler_command_is_printed_not_executed(self):
        import contextlib
        import io
        from harness.cli import print_startup_registration
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), unittest.mock.patch("subprocess.run") as run, \
                unittest.mock.patch("subprocess.Popen") as popen:
            print_startup_registration(SimpleNamespace(config="harness.json"))
        run.assert_not_called()
        popen.assert_not_called()
        text = buf.getvalue()
        self.assertIn("jobs worker", text)
        self.assertTrue("schtasks /Create" in text or "systemd" in text)


# =========================================================================== 9.3 error recovery
class TestErrorRecovery(Base):
    def test_deterministic_failure_stops_retrying(self):
        bad = {"tool_calls": [("fs_read", {"path": "missing.txt"})]}
        ad = ScriptedAdapter(self.cfg, solve=[bad] * 8 + ["gave up"])
        h = self.H(ad)
        out = h.ask(h.store.new_session(), "/mode tools read missing.txt", mode="tools", profile="max")
        reads = [r for r in h.store.task_tool_calls(out.task_id) if r["tool"] == "fs_read"]
        self.assertEqual(len(reads), 2)                       # third+ identical call is blocked, not executed
        self.assertEqual(out.status, "partial")
        self.assertTrue(any("deterministic" in n for n in out.notes), out.notes)
        self.assertTrue(self.events(h, "recovery", out.task_id))

    def test_transient_errors_are_not_fingerprinted_and_success_clears(self):
        from harness.config import Config as C
        g = FailureGuard(C())
        s = TaskState("t", "s", "r", "tools", "balanced")
        for _ in range(4):
            self.assertIsNone(g.after(s, "web_fetch", {"u": 1}, "error", "HTTP 503 service unavailable, connection reset"))
        self.assertEqual(s.error_fingerprints, {})
        self.assertIsNone(g.after(s, "fs_read", {"p": 1}, "error", "no such file 123456"))
        self.assertIn("deterministic", g.after(s, "fs_read", {"p": 1}, "error", "no such file 987654"))   # numbers normalised
        self.assertIsNotNone(g.before(s, "fs_read", {"p": 1})[0])
        self.assertIsNone(g.before(s, "fs_read", {"p": 2})[0])                                          # different args allowed
        g.after(s, "fs_read", {"p": 1}, "ok", "")
        self.assertIsNone(g.before(s, "fs_read", {"p": 1})[0])

    def test_invalid_model_output_is_reasked_once_then_falls_back(self):
        ad = ScriptedAdapter(self.cfg, contract=["not json at all", json.dumps(
            {"objective": "o", "deliverables": ["d"], "hard_constraints": [], "acceptance_tests": [], "assumptions": [],
             "task_kind": "math", "complexity": "standard", "output_format": "text"})], solve=["ok"])
        h = self.H(ad)
        out = h.ask(h.store.new_session(), "do a thing", mode="verify_first", flags={"plan": False, "reviewer": False})
        self.assertEqual(out.contract["compiled_by"], "model")                       # the re-ask repaired it
        self.assertEqual(len([c for c in ad.calls if c["purpose"] == "contract"]), 2)
        ad2 = ScriptedAdapter(self.cfg, contract=["junk", "junk again", "junk 3"], solve=["ok"])
        h2 = self.H(ad2, cfg=self._cfg2())
        out2 = h2.ask(h2.store.new_session(), "do a thing", mode="verify_first", flags={"plan": False, "reviewer": False})
        self.assertEqual(out2.contract["compiled_by"], "fallback")
        self.assertEqual(len([c for c in ad2.calls if c["purpose"] == "contract"]), 2)    # bounded: 1 re-ask only

    def _cfg2(self):
        c = Config(workspace=str(self.tmp / "ws2"), data_dir=str(self.tmp / "d2"), num_ctx=65536, reserve_output=4096, reviewer=False)
        return c

    def test_malformed_tool_calls_are_bounded(self):
        from harness.adapters import ToolCall
        h = self.H()
        s = TaskState("t", "s", "r", "tools", "balanced")
        stops = [h.durable.guard.malformed(s, "{bad") for _ in range(5)]
        self.assertEqual(stops[:4], [None] * 4)
        self.assertIn("invalid tool calls", stops[4])
        self.assertIsNotNone(ToolCall)

    def test_rollback_restores_files_and_makes_calls_rerunnable(self):
        ad = ScriptedAdapter(self.cfg, solve=[
            write("a.txt", "v1"), {"tool_calls": [("fs_read", {"path": "a.txt"})]}, write("a.txt", "v2", "overwrite"),
            write("b.txt", "new"), "all done"])
        h = self.H(ad)
        out = h.ask(h.store.new_session(), "/mode tools make files", mode="tools", profile="high")
        tid = out.task_id
        ws = self.tmp / "ws"
        self.assertEqual((ws / "a.txt").read_text(), "v2")
        with h.store.lock:
            snaps = [dict(r) for r in h.store.db.execute("SELECT * FROM file_snapshots WHERE task_id=? ORDER BY id", (tid,))]
        self.assertEqual([(s["path"], s["existed"]) for s in snaps], [("a.txt", 0), ("a.txt", 1), ("b.txt", 0)])
        to = snaps[1]["checkpoint_seq"]                       # the checkpoint taken before the overwrite
        res = h.durable.rollback(tid, to)
        self.assertEqual(sorted(res["restored"] + res["deleted"]), ["a.txt", "b.txt"])
        self.assertEqual((ws / "a.txt").read_text(), "v1")
        self.assertFalse((ws / "b.txt").exists())
        self.assertEqual(h.store.latest_checkpoint(tid)["seq"], to)
        self.assertEqual(h.store.task(tid)["status"], "interrupted")
        statuses = {r["status"] for r in h.store.task_tool_calls(tid)}
        self.assertIn("rolled_back", statuses)
        # the reverted overwrite is no longer deduplicated: the agent can redo it after resuming
        ad.queues["solve"] = [{"tool_calls": [("fs_read", {"path": "a.txt"})]}, write("a.txt", "v3", "overwrite"), "redone"]
        out2 = h.resume(tid)
        self.assertIn(out2.status, ("completed", "completed_unverified"), out2.render())
        self.assertEqual((ws / "a.txt").read_text(), "v3")
        self.assertTrue(self.events(h, "rollback", tid))
        with self.assertRaises(ValueError):
            h.durable.rollback(tid, 9999)

    def test_shell_style_tree_snapshot_rolls_back_created_and_modified_files(self):
        h = self.H()
        ws = self.tmp / "ws"
        ws.mkdir(exist_ok=True)
        (ws / "keep.txt").write_text("orig")
        (ws / "sub").mkdir()
        (ws / "sub" / "x.txt").write_text("x0")
        sid = h.store.new_session()
        tid = h.store.create_task(sid, "r", "agentic", {})
        h.store.checkpoint(tid, {"phase": "solving"})
        h.store.set_task_status(tid, "interrupted")
        st = SimpleNamespace(task_id=tid)
        n = h.durable.snapshot_before(st, "call1", "shell", {"command": "do things"})
        self.assertGreaterEqual(n, 3)
        time.sleep(0.05)
        (ws / "keep.txt").write_text("CHANGED")
        (ws / "sub" / "x.txt").unlink()
        (ws / "new.txt").write_text("created by shell")
        res = h.durable.rollback(tid, 1)
        self.assertEqual((ws / "keep.txt").read_text(), "orig")
        self.assertEqual((ws / "sub" / "x.txt").read_text(), "x0")
        self.assertFalse((ws / "new.txt").exists())
        self.assertIn("new.txt", res["deleted"])

    def test_corrupted_artifact_is_rederived_or_marked(self):
        h = self.H()
        tid = h.store.create_task(h.store.new_session(), "r", "agentic", {})
        text = "tool output that was stored as an artifact " * 5
        cid = h.store.tool_start(tid, "shell", {}, None, "shell", "allow")
        h.store.tool_end(cid, tid, "ok", 0, text, [], {})
        a1 = h.store.save_artifact_text(tid, text, "tool_output")
        a2 = h.store.save_artifact_text(tid, "orphan content nobody else has", "tool_output")
        for aid in (a1, a2):
            Path(h.store.artifact(aid)["path"]).write_bytes(b"CORRUPTED")
        rep = h.durable.verify_artifacts(tid)
        self.assertEqual(rep["rederived"], [a1])
        self.assertEqual(rep["marked_corrupt"], [a2])
        self.assertEqual(Path(h.store.artifact(a1)["path"]).read_text(), text)
        self.assertEqual(h.store.artifact(a2)["kind"], "corrupt")


# =========================================================================== 9.2 progress
class TestProgress(Base):
    def _state(self, h, cov=None, status="partially_verified"):
        tid = h.store.create_task(h.store.new_session(), "r", "agentic", {})
        s = TaskState(tid, "s", "r", "verify_first", "balanced")
        s.contract = {"requirements": {"r1": "first", "r2": "second", "r3": "third"}}
        s.contract_version = 1
        s.candidates = [{"version": 1, "status": status, "coverage": cov or {}}]
        return s

    def test_progress_is_evidence_not_tokens_or_time(self):
        h = self.H()
        s = self._state(h, {"r1": "pass", "r2": "fail", "r3": "unverified"})
        p = prog.compute(h.store, s)
        self.assertEqual(p["requirements"], {"done": 1, "total": 3, "coverage": 0.3333})
        self.assertEqual(sorted(u["id"] for u in p["units"] if u["done"] and u["kind"] == "requirement"), ["r:r1"])
        self.assertEqual(sorted(p["pending"])[-2:], ["r:r2", "r:r3"])
        # burning tokens / time / tool calls changes nothing
        h.store.add_run(s.task_id, "solve", SimpleNamespace(model="m", prompt_tokens=10**6, completion_tokens=10**6, ttft_s=1, total_s=999,
                                                            prefill_tps=1, decode_tps=1, finish_reason="stop", thinking=""),
                        "b", {}, 1, "v", "p")
        self.assertEqual(prog.compute(h.store, s)["fraction"], p["fraction"])
        s.candidates[0]["coverage"] = {"r1": "pass", "r2": "pass", "r3": "pass"}
        self.assertGreater(prog.compute(h.store, s)["fraction"], p["fraction"])

    def test_stagnation_detection_and_escalation(self):
        h = self.H()
        s = self._state(h)
        tid = s.task_id
        for i in range(5):
            prog.record(h.store, s, {"units_done": 1, "units_total": 4, "evidence": 3, "fraction": .25, "pending": []}, i + 1)
        self.assertFalse(prog.stagnation(h.store, tid, 8)["stagnant"])
        self.assertTrue(prog.stagnation(h.store, tid, 4)["stagnant"])
        prog.record(h.store, s, {"units_done": 2, "units_total": 4, "evidence": 4, "fraction": .5, "pending": []}, 6)
        self.assertFalse(prog.stagnation(h.store, tid, 4)["stagnant"])
        # escalation: level 1 injects a strategy-change prompt; level 2 stops with a reason
        self.cfg.durability["progress"] = {"stagnation_checkpoints": 3, "stop_after_checkpoints": 5}
        for i in range(7):
            prog.record(h.store, s, {"units_done": 2, "units_total": 4, "evidence": 4, "fraction": .5, "pending": []}, 7 + i)
        loop = []
        budget = SimpleNamespace(force_stop=None)
        h.durable._escalate(s, loop, budget)
        self.assertEqual(s.progress["escalation"], 1)
        self.assertEqual(len(loop), 1)
        self.assertIn("No new evidence", loop[0].message["content"])
        self.assertIsNone(budget.force_stop)
        h.durable._escalate(s, loop, budget)
        self.assertEqual(s.progress["escalation"], 2)
        self.assertIn("stagnation", budget.force_stop)
        self.assertTrue(self.events(h, "progress_stagnation", tid))

    def test_remaining_work_estimate_is_labelled(self):
        h = self.H()
        s = self._state(h)
        for i, d in enumerate([0, 1, 2]):
            prog.record(h.store, s, {"units_done": d, "units_total": 6, "evidence": d, "fraction": d / 6, "pending": ["x"] * (6 - d)}, i + 1)
        p = {"units_total": 6, "units_done": 2, "pending": ["a"] * 4}
        r = prog.remaining(h.store, s.task_id, p)
        self.assertEqual(r["units_remaining"], 4)
        self.assertEqual(r["checkpoints_estimate"], 4.0)
        self.assertIn("estimated", r["estimate_basis"])
        h2 = prog.remaining(h.store, "none", {"units_total": 3, "units_done": 0, "pending": ["a"]})
        self.assertIsNone(h2["checkpoints_estimate"])
        self.assertIn("unknown", h2["estimate_basis"])

    def test_job_progress_over_task_graph(self):
        h = self.H()
        jr = JobRunner(h)
        jid = jr.create_dag_job("obj", [{"id": "a", "request": "A", "deps": []}, {"id": "b", "request": "B", "deps": ["a"]}], None)
        self.assertEqual(jr.progress(jid)["fraction"], 0.0)
        jr._node(jid, "a", status="succeeded")
        p = jr.progress(jid)
        self.assertEqual((p["fraction"], p["units_done"], p["units_total"]), (0.5, 1, 2))
        self.assertIn("not tokens", p["basis"])

    def test_checkpointing_records_progress_for_a_real_task(self):
        ad = ScriptedAdapter(self.cfg, solve=[write("a.txt", "one"), "done"])
        h = self.H(ad)
        out = h.ask(h.store.new_session(), "/mode tools write a.txt", mode="tools")
        hist = prog.history(h.store, out.task_id)
        self.assertGreaterEqual(len(hist), 2)
        self.assertEqual(hist[-1]["checkpoint_seq"], h.store.latest_checkpoint(out.task_id)["seq"])
        p = prog.task_progress(h.store, out.task_id)
        self.assertGreater(p["evidence"], 0)
        self.assertIn("units", p)


# =========================================================================== 13 streaming
class SSE:
    """Minimal real HTTP client for text/event-stream over a raw socket (so a mid-stream disconnect is a real one)."""

    def __init__(self, port, path, key, last_id=None, timeout=5):
        self.s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        hdr = f"GET {path} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {key}\r\n" + (f"Last-Event-ID: {last_id}\r\n" if last_id is not None else "") + "\r\n"
        self.s.sendall(hdr.encode())
        self.f = self.s.makefile("rb")
        self.status = self.f.readline().decode().strip()
        while self.f.readline().strip():
            pass

    def event(self, deadline_s=8):
        ev = {"id": None, "event": "message", "data": ""}
        got = False
        t_end = time.time() + deadline_s
        while True:
            if time.time() > t_end:
                raise AssertionError("no SSE event within deadline")
            line = self.f.readline()
            if not line:
                return None
            line = line.decode().rstrip("\r\n")
            if line == "":
                if got:
                    return ev
                continue
            if line.startswith(":") or line.startswith("retry:"):
                continue
            k, _, v = line.partition(": ")
            ev[k] = v
            got = True

    def events(self, n):
        out = []
        while len(out) < n:
            e = self.event()
            if e is None:
                break
            out.append(e)
        return out

    def fixtures(self, n):
        """Next n `fixture` events (other events such as task_created are skipped)."""
        out = []
        while len(out) < n:
            e = self.event()
            if e is None:
                break
            if e["event"] == "fixture":
                out.append(e)
        return out

    def close(self):
        try:
            self.f.close()
        finally:
            self.s.close()


class TestStreaming(Base):
    def server(self):
        h = self.H()
        srv = HarnessServer(h, ApprovalQueue(1))
        http = srv.serve("127.0.0.1", 0)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (http.shutdown(), http.server_close()))
        return h, srv, http.server_address[1], srv.keys.create("r", ["read", "admin"])

    def test_sse_ids_and_reconnect_replays_exactly_the_missed_events(self):
        h, srv, port, key = self.server()
        tid = h.store.create_task(h.store.new_session(), "r", "agentic", {})
        c1 = SSE(port, f"/v1/events?task={tid}", key)
        self.assertIn("200", c1.status)
        for i in range(5):
            h.store.event(None, tid, "fixture", {"n": i})
        evs = c1.fixtures(5)
        self.assertEqual([json.loads(e["data"])["data"]["n"] for e in evs], list(range(5)))
        ids = [int(e["id"]) for e in evs]
        self.assertEqual(ids, sorted(ids))
        last = ids[-1]
        c1.close()                                                         # connection lost mid-stream
        for i in range(5, 12):
            h.store.event(None, tid, "fixture", {"n": i})
        c2 = SSE(port, f"/v1/events?task={tid}", key, last_id=last)         # EventSource semantics: Last-Event-ID header
        got = c2.fixtures(7)
        self.assertEqual([json.loads(e["data"])["data"]["n"] for e in got], list(range(5, 12)))   # no gaps, no duplicates
        h.store.event(None, tid, "fixture", {"n": 99})                       # and live events continue on the new connection
        live = c2.fixtures(1)[0]
        self.assertEqual(json.loads(live["data"])["data"]["n"], 99)
        self.assertGreater(int(live["id"]), int(got[-1]["id"]))
        c2.close()
        c3 = SSE(port, f"/v1/events?task={tid}&after={last}", key)           # explicit ?after= works the same
        self.assertEqual(len(c3.fixtures(8)), 8)
        c3.close()

    def test_token_deltas_are_batched_and_ordered_before_state_events(self):
        h, srv, port, key = self.server()
        tid = h.store.create_task(h.store.new_session(), "r", "agentic", {})
        c = SSE(port, f"/v1/events?task={tid}", key)
        time.sleep(0.2)
        for i in range(300):
            h.stream_hub.delta(tid, "token", f"t{i} ")
        h.store.event(None, tid, "fixture", {"after": "tokens"})
        evs = []
        while True:
            e = c.event()
            evs.append(e)
            if e["event"] == "fixture":
                break
        deltas = [e for e in evs if e["event"] == "delta"]
        self.assertTrue(all(e["id"] is None for e in deltas))                # deltas carry no id: they never move the resume cursor
        text = "".join(json.loads(e["data"])["text"] for e in deltas)
        self.assertEqual(text, "".join(f"t{i} " for i in range(300)))        # nothing lost, order kept
        self.assertLess(len(deltas), 300)                                    # server-side batching reduced the event count
        self.assertEqual(evs[-1]["event"], "fixture")                        # all deltas precede the state event that followed them
        c.close()

    def test_backpressure_never_drops_state_and_coalesces_or_drops_deltas(self):
        s = Subscriber(None, 5)
        for i in range(1, 4):
            s.push_state({"id": i, "task": "t", "kind": "k"})
        for i in range(50):
            s.push_delta({"task": "t", "kind": "token", "text": "x", "chunks": 1})
        kinds = [k for k, _ in s.q]
        self.assertEqual(kinds.count("state"), 3)
        self.assertLessEqual(len(s.q), 5)
        self.assertEqual(sum(r["text"].count("x") for k, r in s.q if k == "delta"), 50)     # coalesced, not lost, while it fits
        # a full queue of states: further deltas are dropped (and counted), states trigger slow-client
        s2 = Subscriber(None, 3)
        for i in range(1, 4):
            s2.push_state({"id": i, "task": "t", "kind": "k"})
        s2.push_delta({"task": "t", "kind": "token", "text": "x", "chunks": 1})
        self.assertEqual(s2.dropped_deltas, 1)
        s2.push_state({"id": 4, "task": "t", "kind": "k"})
        self.assertTrue(s2.slow)
        delivered = []
        while True:
            item = s2.get(0.01)
            if item[0] == "slow":
                break
            delivered.append(item[1]["id"])
        self.assertEqual(delivered, [1, 2, 3])                               # contiguous prefix: client can resume from id 3
        # state events displace queued deltas rather than being refused
        s3 = Subscriber(None, 2)
        s3.push_state({"id": 1, "task": "t", "kind": "k"})
        s3.push_delta({"task": "t", "kind": "token", "text": "a", "chunks": 1})
        s3.push_state({"id": 2, "task": "t", "kind": "k"})
        self.assertFalse(s3.slow)
        self.assertEqual([k for k, _ in s3.q], ["state", "state"])
        self.assertEqual(s3.dropped_deltas, 1)

    def test_slow_client_is_disconnected_with_a_resumable_cursor(self):
        h, srv, port, key = self.server()
        h.stream_hub.s["max_queue"] = 8
        h.stream_hub.s["write_timeout_s"] = 0.4
        tid = h.store.create_task(h.store.new_session(), "r", "agentic", {})
        c = SSE(port, f"/v1/events?task={tid}", key)
        c.s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        blob = "z" * 200_000
        total = 60
        for i in range(total):                                               # the client never reads while this is produced
            h.store.event(None, tid, "big", {"n": i, "blob": blob})
        self.wait_for(lambda: not srv.h.stream_hub.subs, timeout=15, what="slow client disconnected")
        seen = []
        while True:
            e = c.event()
            if e is None or e["event"] == "slow_client":
                break
            if e["event"] == "big":
                seen.append(int(e["id"]))
        c.close()
        last = seen[-1] if seen else 0
        c2 = SSE(port, f"/v1/events?task={tid}", key, last_id=last)
        rest = []
        while len(seen) + len(rest) < total:
            e = c2.event()
            self.assertIsNotNone(e)
            if e["event"] == "big":
                rest.append(int(e["id"]))
        c2.close()
        allids = seen + rest
        self.assertEqual(len(allids), total)
        self.assertEqual(allids, sorted(set(allids)))                        # nothing lost, nothing duplicated across the reconnect

    def test_progress_checkpoint_manifest_and_rollback_endpoints(self):
        h, srv, port, key = self.server()
        ad = h.adapter
        ad.queues["solve"] = [write("a.txt", "one"), "done"]
        out = h.ask(h.store.new_session(), "/mode tools write a.txt", mode="tools")
        import urllib.request

        def call(path, method="GET", body=None):
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, data=json.dumps(body).encode() if body is not None else None,
                                         headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as r:
                return json.loads(r.read())
        p = call(f"/v1/tasks/{out.task_id}/progress")
        self.assertIn("fraction", p)
        self.assertIn("remaining", p)
        self.assertIn("stagnation", p)
        cps = call(f"/v1/tasks/{out.task_id}/checkpoints")
        self.assertTrue(cps["checkpoints"][-1]["valid"])
        self.assertIn("tool_history", cps["latest"]["durable"])
        man = call(f"/v1/tasks/{out.task_id}/manifest")
        self.assertEqual(man["task_id"], out.task_id)
        with h.store.lock:
            seq = h.store.db.execute("SELECT checkpoint_seq FROM file_snapshots WHERE task_id=?", (out.task_id,)).fetchone()[0]
        r = call(f"/v1/tasks/{out.task_id}/rollback", "POST", {"to_checkpoint": seq})
        self.assertEqual(r["deleted"], ["a.txt"])
        self.assertFalse((self.tmp / "ws" / "a.txt").exists())


# =========================================================================== 14 observability
class TestObservability(Base):
    def test_per_call_resource_attribution_is_labelled(self):
        ad = ScriptedAdapter(self.cfg, solve=["hi there"])
        h = self.H(ad)
        h.ask(h.store.new_session(), "hello")
        run = h.store.last_runs(1)[0]
        res = json.loads(run["settings"])["native_metrics"]["harness_resources"]
        self.assertIn(res["cpu_pct"]["basis"], ("measured", "estimated"))
        self.assertIn(res["ram_rss_mb"]["basis"], ("measured", "unavailable"))
        self.assertIn(res["gpu"]["basis"], ("measured", "estimated", "unavailable"))
        if res["ram_rss_mb"]["basis"] == "measured":
            self.assertGreater(res["ram_rss_mb"]["value"], 1)
        t = tel.ProcessTelemetry(gpu=False)
        tok = t.begin()
        e = t.end(tok)
        self.assertEqual(e["gpu"]["basis"], "unavailable")
        # overlapping calls make the CPU attribution an estimate, and it says so
        a, b = t.begin(), t.begin()
        self.assertEqual(t.end(a)["cpu_pct"]["basis"], "estimated")
        t.end(b)

    def test_reproducibility_manifest(self):
        ad = ScriptedAdapter(self.cfg, solve=["hi"])
        h = self.H(ad)
        out = h.ask(h.store.new_session(), "hello")
        m = tel.get_manifest(h.store, out.task_id)
        for k in ("harness_version", "prompt_version", "config_sha256", "model_id", "seeds", "backend", "roles", "tool_registry_sha256",
                  "python", "platform", "schema_version", "request_sha256", "determinism_note"):
            self.assertIn(k, m, k)
        self.assertEqual(m["request_sha256"], hashlib.sha256(b"hello").hexdigest())
        self.assertIn("solver", m["roles"])
        self.assertNotIn("api_key_value", json.dumps(m))
        # same config -> same hash; changed config -> different hash
        h2 = self.H(ScriptedAdapter(self.cfg, solve=["hi"]))
        self.assertEqual(tel.build_manifest(h2, "x")["config_sha256"], m["config_sha256"])
        cfg3 = Config(workspace=str(self.tmp / "ws"), data_dir=str(self.tmp / "d3"), num_ctx=65536, reserve_output=4096,
                      reviewer=False, model="other-model")
        h3 = self.H(ScriptedAdapter(cfg3), cfg=cfg3)
        self.assertNotEqual(tel.build_manifest(h3, "x")["config_sha256"], m["config_sha256"])
        with h.store.lock:   # tamper evident
            h.store.db.execute("UPDATE repro_manifests SET manifest=replace(manifest,'hello','HELLO')")
        # (the request hash is a digest, so tamper the stored text instead)
        with h.store.lock:
            h.store.db.execute("UPDATE repro_manifests SET manifest=substr(manifest,1,20)||'X'||substr(manifest,22)")
        with self.assertRaises(ValueError):
            tel.get_manifest(h.store, out.task_id)

    def test_trace_export_includes_manifest_and_hash_chain_detects_tampering(self):
        from harness.trace import export_trace, replay_trace
        ad = ScriptedAdapter(self.cfg, solve=[write("a.txt", "one"), "done"])
        h = self.H(ad)
        out = h.ask(h.store.new_session(), "/mode tools write a.txt", mode="tools")
        dst = self.tmp / "t.jsonl"
        r = export_trace(h.cfg.data_path / "harness.db", out.task_id, dst)
        rep = replay_trace(dst)
        self.assertEqual(rep["executed_tools"], 0)
        self.assertEqual(rep["sha256_chain_tip"], r["sha256_chain_tip"])
        self.assertEqual(rep["counts"]["repro_manifests"], 1)
        self.assertIn("file_snapshots", rep["counts"])
        raw = dst.read_bytes()
        i = raw.index(b"fs_write")
        dst2 = self.tmp / "t2.jsonl"
        dst2.write_bytes(raw[:i] + b"fs_wrote" + raw[i + 8:])
        with self.assertRaises(ValueError):
            replay_trace(dst2)

    def test_structured_log_is_jsonl_leveled_and_redacted(self):
        self.cfg.api_key = "sk-SECRET-TOKEN-123456"
        h = self.H()
        tid = h.store.create_task(h.store.new_session(), "r", "agentic", {})
        h.store.event(None, tid, "note", {"auth": "sk-SECRET-TOKEN-123456"})
        h.store.event(None, tid, "task_interrupted", {"reason": "x"})
        h.store.event(None, tid, "backend_waiting", {"kind": "connection"})
        lines = [json.loads(x) for x in (self.cfg.data_path / "logs" / "harness.jsonl").read_text().splitlines()]
        by = {x["msg"]: x for x in lines}
        self.assertEqual(by["task_interrupted"]["level"], "error")
        self.assertEqual(by["backend_waiting"]["level"], "warning")
        self.assertEqual(by["note"]["level"], "info")
        self.assertEqual(by["note"]["task"], tid)
        self.assertNotIn("SECRET-TOKEN", json.dumps(lines))
        small = tel.StructuredLog(self.tmp / "l" / "x.jsonl", None, max_bytes=300, keep=2)
        for i in range(30):
            small.log("info", "t", "m" * 30, i=i)
        self.assertTrue((self.tmp / "l" / "x.jsonl.1").exists())

    def test_retention_age_content_size_and_log_rotation(self):
        h = self.H()
        now = time.time()
        ws = self.tmp / "ws"

        def mk(status, age_days, big=0):
            tid = h.store.create_task(h.store.new_session(), "req " + status, "agentic", {})
            cid = h.store.tool_start(tid, "shell", {"command": "secret-ish"}, None, "shell", "allow")
            h.store.tool_end(cid, tid, "ok", 0, "output body", [], {})
            h.store.checkpoint(tid, {"x": 1})
            if big:
                h.store.save_artifact_text(tid, "A" * big, "tool_output")
            with h.store.lock:
                h.store.db.execute("UPDATE tasks SET status=?, finished=?, created=? WHERE id=?",
                                   (status, now - age_days * 86400, now - age_days * 86400, tid))
            return tid
        old, fresh = mk("completed", 40), mk("completed", 1)
        live = mk("interrupted", 400)           # resumable work is never deleted by age
        art = h.store.artifact(h.store.save_artifact_text(old, "keep?", "tool_output"))["path"]
        pol = {"max_age_days": 30}
        dry = tel.enforce_retention(h.store, h.cfg.data_path, pol, dry_run=True)
        self.assertEqual(dry["deleted_tasks"], [old])
        self.assertIsNotNone(h.store.task(old))                                     # dry run changed nothing
        res = tel.enforce_retention(h.store, h.cfg.data_path, pol)
        self.assertEqual(res["deleted_tasks"], [old])
        self.assertIsNone(h.store.task(old))
        self.assertEqual(h.store.task_tool_calls(old), [])
        self.assertFalse(Path(art).exists())
        self.assertIsNotNone(h.store.task(fresh))
        self.assertIsNotNone(h.store.task(live))
        self.assertIsNotNone(h.store.latest_checkpoint(live))
        # content scrubbing keeps metadata
        mid = mk("completed", 10)
        tel.enforce_retention(h.store, h.cfg.data_path, {"content_max_age_days": 5})
        self.assertEqual(h.store.task_tool_calls(mid)[0]["output"], "[expired by retention]")
        self.assertEqual(h.store.task_tool_calls(mid)[0]["tool"], "shell")
        self.assertIsNone(h.store.latest_checkpoint(mid))
        self.assertEqual(h.store.task_tool_calls(fresh)[0]["output"], "output body")      # newer than the content window
        # size cap removes the oldest finished tasks first
        b1, b2, b3 = mk("completed", 9, 400_000), mk("completed", 8, 400_000), mk("completed", 7, 400_000)
        cap_mb = (tel._dir_size(h.cfg.data_path) - 300_000) / 2**20        # must shed ~300KB: the single oldest big task is enough
        res = tel.enforce_retention(h.store, h.cfg.data_path, {"max_total_mb": cap_mb})
        self.assertIn(b1, res["deleted_tasks"])
        self.assertNotIn(b2, res["deleted_tasks"])
        self.assertNotIn(b3, res["deleted_tasks"])
        self.assertIsNone(h.store.task(b1))
        self.assertIsNotNone(h.store.task(b2))
        self.assertIsNotNone(h.store.task(b3))
        self.assertIsNotNone(h.store.task(live))
        self.assertTrue(h.store.audit_log(5))
        # log rotation
        for i in range(200):
            h.store.event(None, None, "pad", {"i": i, "pad": "p" * 200})
        self.assertTrue(tel.enforce_retention(h.store, h.cfg.data_path, {"max_log_mb": 0.01})["log_rotated"])
        self.assertTrue((h.cfg.data_path / "events.jsonl.1").exists())
        h.store.event(None, None, "after_rotate", {})                                  # still writable
        self.assertIn("after_rotate", (h.cfg.data_path / "events.jsonl").read_text())
        self.assertTrue(ws.exists())

    def test_retention_runs_from_job_runner(self):
        self.cfg.durability["retention"] = {"max_age_days": 1, "interval_s": 0}
        h = self.H()
        tid = h.store.create_task(h.store.new_session(), "r", "agentic", {})
        with h.store.lock:
            h.store.db.execute("UPDATE tasks SET status='completed', finished=?, created=? WHERE id=?", (time.time() - 5 * 86400,) * 2 + (tid,))
        jr = JobRunner(h)
        jr._last_retention = 0
        jr._maybe_retention(time.time())
        self.assertIsNone(h.store.task(tid))


# =========================================================================== 17D acceptance
class TestAcceptanceD(unittest.TestCase):
    def test_crash_recovery_acceptance_with_fake_backend(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(__file__).resolve().parents[1]
            p = subprocess.run([sys.executable, "-m", "acceptance.crash_recovery", "--out", d + "/run", "--timeout", "90",
                                "--kill-wait", "60"], cwd=root, capture_output=True, text=True, timeout=240)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            rep = json.loads((Path(d) / "run" / "crash-recovery.json").read_text())
            self.assertEqual(rep["result"], "pass")
            self.assertTrue(all(c["ok"] for c in rep["checks"]))
            self.assertGreaterEqual(len(rep["checks"]), 10)


if __name__ == "__main__":
    import unittest.mock  # noqa: F401
    unittest.main()
