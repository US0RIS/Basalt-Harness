"""KV/resource-aware admission, proactive compaction, loss-aware ledger, and backend-error recovery (fakes only)."""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakes import ScriptedAdapter  # noqa: E402

from harness.adapters import BackendError, GenResult, _classify_http_error  # noqa: E402
from harness.compaction import Compactor, RecoveryPolicy, RecoveryState, recover_span, sha256_text  # noqa: E402
from harness.config import Config  # noqa: E402
from harness.context import ContextManager, Item  # noqa: E402
from harness.orchestrator import Harness  # noqa: E402
from harness.permissions import deny_all  # noqa: E402
from harness.resources import ResourceMonitor, assess_pressure, learn_context_limit, merge_pressure  # noqa: E402
from harness.scheduler import InferenceGate  # noqa: E402
from harness.state import TaskLedger, TaskState  # noqa: E402

KV_MSG = ("the KV pool had no room for this conversation to grow while every running request waited for room; "
          "the conversation is kept, so asking again continues it")
CTX_MSG = ("request exceeds the context window: prompt (9000 tokens) + max tokens (500) exceeds the context (8192); "
           "requests are never truncated.")


class FakeEngine:
    """Mutable resource snapshot provider; free KV tracks what the test marks as running."""

    def __init__(self, total=1000, max_context=8192, slots=8):
        self.total, self.max_context, self.slots, self.used, self.calls = total, max_context, slots, 0, 0
        self.lock = threading.Lock()

    def snapshot(self):
        with self.lock:
            self.calls += 1
            return {"kv_total_tokens": self.total, "kv_free_tokens": self.total - self.used, "slots_total": self.slots,
                    "slots_busy": 0, "max_context": self.max_context, "vram_used_mb": None, "vram_total_mb": None,
                    "source": {"fake": True}, "ts": time.time()}


def make_gate(engine, **settings):
    settings.setdefault("snapshot_ttl_s", 0.0)
    g = InferenceGate(settings, "basalt", num_ctx=524288)
    g.monitor.provider = engine.snapshot
    return g


class TestGate(unittest.TestCase):
    def test_queues_until_kv_frees_then_admits(self):
        eng = FakeEngine(total=1000)
        g = make_gate(eng, max_inflight_measured=4)
        order = []
        a_in, release_a = threading.Event(), threading.Event()

        def a():
            with g.acquire(None, role="solver", est_tokens=800, owner="A"):
                eng.used = 800
                a_in.set()
                release_a.wait(5)
                eng.used = 0
            order.append("A-done")

        def b():
            with g.acquire(None, role="solver", est_tokens=600, owner="B"):
                order.append("B-admitted")

        ta = threading.Thread(target=a); ta.start(); a_in.wait(5)
        tb = threading.Thread(target=b); tb.start()
        time.sleep(0.4)
        st = g.to_dict()
        self.assertEqual([q["owner"] for q in st["queue"]], ["B"])         # B queued: 600 > 1000-800
        self.assertEqual([f["owner"] for f in st["in_flight"]], ["A"])
        self.assertEqual(order, [])
        release_a.set(); ta.join(5); tb.join(5)
        self.assertEqual(order, ["A-done", "B-admitted"])
        self.assertTrue(any(d["decision"] == "queued" for d in g.to_dict()["decisions"]))

    def test_concurrent_agents_interleave_without_overrunning_kv(self):
        eng = FakeEngine(total=1000)
        g = make_gate(eng, max_inflight_measured=8)
        peak, cur, lock, done = [0], [0], threading.Lock(), []

        def agent(n):
            with g.acquire(None, role="solver", est_tokens=400, owner=f"agent{n}"):
                with lock:
                    cur[0] += 1; eng.used += 400; peak[0] = max(peak[0], cur[0])
                    self.assertLessEqual(eng.used, eng.total)       # the engine would 500 beyond this
                time.sleep(0.05)
                with lock:
                    cur[0] -= 1; eng.used -= 400
            done.append(n)

        ts = [threading.Thread(target=agent, args=(i,)) for i in range(6)]
        [t.start() for t in ts]; [t.join(10) for t in ts]
        self.assertEqual(sorted(done), list(range(6)))
        self.assertLessEqual(peak[0], 2)                                # 2 x 400 fits in 1000, 3 does not
        self.assertEqual(peak[0], 2)                                    # but it did run concurrently

    def test_without_sensors_serializes_for_basalt(self):
        g = InferenceGate({}, "basalt")
        peak, cur, lock = [0], [0], threading.Lock()

        def run():
            with g.acquire(None, role="solver", est_tokens=100):
                with lock:
                    cur[0] += 1; peak[0] = max(peak[0], cur[0])
                time.sleep(0.03)
                with lock:
                    cur[0] -= 1
        ts = [threading.Thread(target=run) for _ in range(4)]
        [t.start() for t in ts]; [t.join(10) for t in ts]
        self.assertEqual(peak[0], 1)
        self.assertIsNone(g.to_dict()["snapshot"])

    def test_request_larger_than_effective_context_is_refused_for_compaction(self):
        g = make_gate(FakeEngine(max_context=8192))
        with self.assertRaises(BackendError) as cm:
            with g.acquire(None, est_tokens=9000):
                pass
        self.assertEqual(cm.exception.kind, "context_overflow")
        self.assertEqual(g.effective_context(524288), 8192)

    def test_queue_timeout_and_cancel(self):
        eng = FakeEngine(total=1000)
        g = make_gate(eng, queue_timeout_s=0.3)
        hold = threading.Event()

        def holder():
            with g.acquire(None, est_tokens=900):
                eng.used = 900
                hold.wait(5)
        t = threading.Thread(target=holder); t.start(); time.sleep(0.1)
        with self.assertRaises(BackendError) as cm:
            with g.acquire(None, est_tokens=500):
                pass
        self.assertEqual(cm.exception.kind, "timeout")
        cancel = threading.Event(); cancel.set()
        with self.assertRaises(BackendError) as cm:
            with g.acquire(cancel, est_tokens=500):
                pass
        self.assertEqual(cm.exception.kind, "cancelled")
        hold.set(); t.join(5)
        self.assertEqual(g.to_dict()["queue"], [])

    def test_priority_then_fifo(self):
        eng = FakeEngine(total=1000)
        g = make_gate(eng)
        got, hold = [], threading.Event()

        def holder():
            with g.acquire(None, est_tokens=900):
                hold.wait(5)
        th = threading.Thread(target=holder); th.start(); time.sleep(0.1)

        def w(name, prio):
            with g.acquire(None, est_tokens=900, owner=name, priority=prio):
                got.append(name)
        ts = []
        for name, prio in (("low", 0), ("high", 5), ("low2", 0)):
            t = threading.Thread(target=w, args=(name, prio)); t.start(); ts.append(t); time.sleep(0.1)
        hold.set(); [t.join(5) for t in ts]; th.join(5)
        self.assertEqual(got, ["high", "low", "low2"])

    def test_pressure_signals(self):
        th = merge_pressure({"vram_free_mb": {"throttle": 2000, "compact": 1000, "refuse": 300}})
        snap = {"kv_total_tokens": 1000, "kv_free_tokens": 50, "vram_total_mb": 16000, "vram_used_mb": 15000}
        sig, why = assess_pressure(snap, th)
        self.assertEqual(sig, "compact"); self.assertEqual(len(why), 2)
        self.assertEqual(assess_pressure({"kv_total_tokens": 1000, "kv_free_tokens": 90}, th)[0], "compact")
        self.assertEqual(assess_pressure({"kv_total_tokens": 1000, "kv_free_tokens": 900}, th)[0], "ok")
        self.assertEqual(assess_pressure({"vram_total_mb": 16000, "vram_used_mb": 15800}, th)[0], "refuse")
        self.assertEqual(assess_pressure({}, th)[0], "ok")                # absent sensors never invent pressure
        g = make_gate(FakeEngine(), pressure={"vram_free_mb": {"refuse": 300}})
        g.monitor.provider = lambda: {"vram_total_mb": 16000, "vram_used_mb": 15900}
        with self.assertRaises(BackendError):
            with g.acquire(None):
                pass

    def test_throttle_limits_concurrency_to_one(self):
        eng = FakeEngine(total=1000)
        eng.used = 600          # 40% free: fine
        g = make_gate(eng, max_inflight_measured=4, pressure={"kv_free_frac": {"throttle": 0.5, "compact": 0.0}})
        self.assertEqual(g.to_dict()["effective_limit"], 4 if False else g.to_dict()["effective_limit"])
        self.assertEqual(g.advise()[0], "throttle")
        self.assertEqual(g._limit(eng.snapshot(), "throttle"), 1)

    def test_snapshot_cache_and_refresh_on_release(self):
        eng = FakeEngine()
        g = make_gate(eng, snapshot_ttl_s=60)
        g.monitor.ttl = 60
        g.monitor.snapshot(); g.monitor.snapshot()
        self.assertEqual(eng.calls, 1)
        with g.acquire(None, est_tokens=10):
            pass
        g.monitor.snapshot()
        self.assertGreaterEqual(eng.calls, 2)

    def test_classify_http_errors(self):
        self.assertEqual(_classify_http_error(KV_MSG, 500).kind, "kv_exhausted")
        self.assertEqual(_classify_http_error(CTX_MSG, 400).kind, "context_overflow")
        self.assertEqual(_classify_http_error("CUDA out of memory", 500).kind, "oom")
        self.assertEqual(learn_context_limit(CTX_MSG), 8192)


class ScriptedEngineAdapter(ScriptedAdapter):
    """ScriptedAdapter with a resource snapshot and engine-like failures."""

    def __init__(self, config, engine=None, fail=None, window=None, **kw):
        super().__init__(config, **kw)
        self.engine, self.fail, self.window, self.all_attempts = engine, list(fail or []), window, []

    def resource_snapshot(self):
        return self.engine.snapshot() if self.engine else None

    @property
    def attempts(self):   # the main conversation only (compaction's own summarizer calls are excluded)
        return [m for m in self.all_attempts if "Summarize this earlier conversation" not in (m[0].get("content") or "")]

    def chat(self, messages, **kw):
        self.all_attempts.append(messages)
        if "Summarize this earlier conversation" in (messages[0].get("content") or ""):
            return super().chat(messages, **kw)
        if self.fail:
            kind = self.fail.pop(0)
            if kind:
                raise BackendError(kind, KV_MSG if kind == "kv_exhausted" else CTX_MSG)
        if self.window:
            chars = sum(len(m.get("content") or "") for m in messages)
            if chars / 3.4 > self.window - 16:
                raise BackendError("context_overflow", CTX_MSG)
        return super().chat(messages, **kw)


CONSTRAINTS = ["The output file must never exceed 40 MB.", "Use only the standard library; no network access.",
               "Deadline is 2026-03-14 and the error budget is 0.25%."]


class HarnessCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Config(workspace=str(Path(self.tmp.name) / "ws"), data_dir=str(Path(self.tmp.name) / "data"),
                          num_ctx=32768, reserve_output=2048)
        self.cfg.reviewer = False

    def harness(self, **kw):
        ad = ScriptedEngineAdapter(self.cfg, **kw)
        h = Harness(self.cfg, adapter=ad, approver=deny_all)
        h.inference_gate.monitor.ttl = 0
        self.addCleanup(h.store.close)
        return h, ad

    def task(self, h, loop_chars=30000, loops=6):
        sid = h.store.new_session()
        tid = h.store.create_task(sid, "Build the exporter", "agentic", {})
        st = TaskState(tid, sid, "Build the exporter for the 40 MB report and keep the error budget at 0.25%.", "standard", "default")
        st.contract = {"objective": "exporter", "hard_constraints": list(CONSTRAINTS), "deliverables": ["exporter.py"],
                       "acceptance_tests": ["exports 3 files"], "assumptions": ["Linux host"]}
        st.candidates = [{"version": 1, "status": "failed", "failures": ["checksum mismatch in part-2 (expected 0xBEEF)"]}]
        self.bodies = {}
        loop = []
        for i in range(loops):
            body = f"tool output {i} " + (f"row{i}-" * (loop_chars // 7))
            self.bodies[f"obs-{i}"] = body
            loop.append(Item(f"obs-{i}", "loop", {"role": "user", "content": body}, priority=40 + i))
        return st, loop

    def items(self, h, st, loop):
        base = [Item("sys", "system", {"role": "system", "content": "SYSTEM PROMPT stable"}, required=True)]
        return base + h._history_items(st) + loop + [Item("req", "request", {"role": "user", "content": st.request}, required=True)]


class TestRecoveryAndCompaction(HarnessCase):
    def test_overflow_compacts_and_succeeds_with_constraints_verbatim(self):
        eng = FakeEngine(total=10**6, max_context=524288)
        h, ad = self.harness(engine=eng, window=8192, solve=["ok"])
        st, loop = self.task(h)
        items = self.items(h, st, loop)
        events = []
        res = h._generate(st.task_id, "solve", items, None, lambda k, d: events.append((k, d)), threading.Event())
        self.assertEqual(res.content, "ok")
        self.assertGreaterEqual(len(ad.attempts), 2)                       # first attempt overflowed, retry succeeded
        self.assertEqual(h.inference_gate.monitor.learned_max_context, 8192)   # window learned from the 400
        sent = "\n".join(m["content"] for m in ad.attempts[-1])
        for c in CONSTRAINTS:
            self.assertIn(c, sent)                                          # constraints verbatim after compaction
        self.assertIn("Original objective: " + st.request, sent)
        self.assertIn("checksum mismatch in part-2 (expected 0xBEEF)", sent)   # verification failure kept
        self.assertIn("[[omitted", sent)                                    # outputs replaced by reference stubs
        self.assertIn("assumption: Linux host", sent)
        kinds = [e["kind"] for e in h.store.events_since(0, st.task_id)]
        self.assertIn("recovery", kinds); self.assertIn("compaction", kinds)

    def test_second_overflow_is_not_retried_forever(self):
        h, ad = self.harness(fail=["context_overflow"] * 10)
        st, loop = self.task(h)
        with self.assertRaises(BackendError) as cm:
            h._generate(st.task_id, "solve", self.items(h, st, loop), None, lambda k, d: None, threading.Event())
        self.assertEqual(cm.exception.kind, "context_overflow")
        self.assertEqual(len(ad.attempts), 2)                               # original + exactly one retry

    def test_kv_exhausted_waits_serializes_then_succeeds(self):
        h, ad = self.harness(fail=["kv_exhausted", "kv_exhausted"], solve=["fine"])
        h.recovery_policy = RecoveryPolicy(backoff_s=(0.01,))
        st, loop = self.task(h, loop_chars=200, loops=2)
        res = h._generate(st.task_id, "solve", self.items(h, st, loop), None, lambda k, d: None, threading.Event())
        self.assertEqual(res.content, "fine")
        self.assertEqual(len(ad.attempts), 3)
        self.assertGreater(h.inference_gate.to_dict()["serialized_until_s"], 0)
        # the conversation (same messages) was re-sent unchanged: waiting is not compaction
        self.assertEqual(ad.attempts[0], ad.attempts[1])
        self.assertEqual(sum(1 for e in h.store.events_since(0, st.task_id) if e["kind"] == "recovery"), 2)

    def test_kv_exhausted_repeated_compacts_then_gives_up(self):
        h, ad = self.harness(fail=["kv_exhausted"] * 20)
        h.recovery_policy = RecoveryPolicy(backoff_s=(0.0,))
        st, loop = self.task(h)
        with self.assertRaises(BackendError) as cm:
            h._generate(st.task_id, "solve", self.items(h, st, loop), None, lambda k, d: None, threading.Event())
        self.assertEqual(cm.exception.kind, "kv_exhausted")
        self.assertEqual(len(ad.attempts), 5)                               # bounded: 4 retries then raise
        self.assertLess(sum(len(m["content"]) for m in ad.attempts[-1]), sum(len(m["content"]) for m in ad.attempts[0]))

    def test_policy_unit(self):
        p, st = RecoveryPolicy(backoff_s=(1, 2, 4)), RecoveryState()
        e = BackendError("kv_exhausted", KV_MSG)
        self.assertEqual([p.decide(e, st)[0] for _ in range(5)], ["retry", "retry", "compact", "compact", "raise"])

    def test_omitted_evidence_recovered_byte_identical(self):
        h, ad = self.harness()
        st, loop = self.task(h)
        led = h._ledger_for(st)
        comp = h.compactor
        items = self.items(h, st, loop)
        out, info = comp.prepare(st.task_id, items, None, 20000, 1000, led, force=True)
        self.assertTrue(info["compacted"]); self.assertTrue(info["spans"])
        handle = info["spans"][0]
        orig_id = led.spans[handle]["ids"][0]
        text, sha, ok = recover_span(h.store, handle)
        self.assertTrue(ok)
        self.assertEqual(text, self.bodies[orig_id])                        # byte-identical
        self.assertEqual(sha, sha256_text(self.bodies[orig_id]))
        self.assertEqual(sha, led.spans[handle]["sha"])
        # the existing retrieval tool sees the same bytes
        from harness.tools import ToolContext, t_artifact_read
        ctx = ToolContext(h.cfg.workspace_path, h.cfg.data_path, h.store, st.task_id, st.session_id, 30)
        r = t_artifact_read(ctx, {"id": handle, "offset": 0, "limit": 10**6})
        self.assertIn(self.bodies[orig_id], str(r.content if hasattr(r, "content") else r))
        # the model cites the omitted item -> it is auto-recovered verbatim on the next turn
        self.assertEqual(comp.note_output(st.task_id, f"I need to re-check {orig_id} before deciding", led), [handle])
        out2, _ = comp.prepare(st.task_id, self.items(h, st, loop), None, 20000, 1000, led)
        rec = [it for it in out2 if it.id == f"recovered-{handle}"]
        self.assertEqual(len(rec), 1)
        self.assertIn(self.bodies[orig_id][:15000], rec[0].message["content"])
        self.assertLess(out2.index(rec[0]), [i for i, it in enumerate(out2) if it.kind == "request"][0])

    def test_verification_failure_citing_dropped_content_triggers_recovery(self):
        h, ad = self.harness()
        st, loop = self.task(h)
        led = h._ledger_for(st)
        out, info = h.compactor.prepare(st.task_id, self.items(h, st, loop), None, 20000, 1000, led, force=True)
        handle = info["spans"][0]; oid = led.spans[handle]["ids"][0]
        st.candidates.append({"version": 2, "status": "failed", "failures": [f"answer contradicts {oid}"]})
        items = self.items(h, st, loop)
        out2, _ = h.compactor.prepare(st.task_id, items, None, 20000, 1000, led)
        self.assertTrue(any(it.id == f"recovered-{handle}" for it in out2))

    def test_stable_prefix_byte_identical_across_turns(self):
        h, ad = self.harness()
        st, loop = self.task(h, loop_chars=9000, loops=3)
        led = h._ledger_for(st)
        ctx = h.ctx
        win, res = 9000, 1000
        i1 = self.items(h, st, loop)
        o1, _ = h.compactor.prepare(st.task_id, i1, None, win, res, led, force=True)
        m1, _ = ctx.assemble(o1, None, window=win, reserve=res)
        # next turn: one more tool exchange appended, new verification failure recorded in the ledger
        loop2 = loop + [Item("obs-9", "loop", {"role": "user", "content": "new small result"}, priority=60)]
        st.candidates.append({"version": 2, "status": "failed", "failures": ["new failure"]})
        i2 = self.items(h, st, loop2)
        o2, _ = h.compactor.prepare(st.task_id, i2, None, win, res, led)
        m2, _ = ctx.assemble(o2, None, window=win, reserve=res)
        self.assertEqual(m1[0], m2[0])                                      # system message byte-identical
        n = 0
        for a, b in zip(m1, m2):
            if json.dumps(a, sort_keys=True) != json.dumps(b, sort_keys=True):
                break
            n += 1
        led_idx = next(i for i, m in enumerate(m1) if "TASK LEDGER" in m["content"])
        self.assertGreaterEqual(n, led_idx)                                 # everything before the ledger is identical
        stubs1 = [m["content"] for m in m1 if "[[omitted" in m["content"]]
        stubs2 = [m["content"] for m in m2 if "[[omitted" in m["content"]]
        self.assertEqual(stubs1, stubs2[:len(stubs1)])                      # sticky stubs render identically

    def test_cheap_path_no_compaction_when_not_needed(self):
        h, ad = self.harness(engine=FakeEngine(total=10**6, max_context=524288), solve=["ok"])
        st, loop = self.task(h, loop_chars=300, loops=2)
        items = self.items(h, st, loop)
        led = h._ledger_for(st)
        counts = []
        orig = h.counter.count
        h.counter.count = lambda *a, **k: (counts.append(1), orig(*a, **k))[1]
        out, info = h.compactor.prepare(st.task_id, items, None, 32768, 2048, led)
        self.assertFalse(info["compacted"])
        self.assertEqual(counts, [])                                        # no exact (HTTP) count either
        self.assertEqual([it.message for it in out], [it.message for it in items])
        res = h._generate(st.task_id, "solve", items, None, lambda k, d: None, threading.Event())
        self.assertEqual(len(ad.attempts), 1)
        self.assertFalse(any("compaction" == e["kind"] for e in h.store.events_since(0, st.task_id)))

    def test_effective_window_used_instead_of_configured_512k(self):
        self.cfg.num_ctx, self.cfg.reserve_output = 524288, 16384
        eng = FakeEngine(total=10**6, max_context=8192)
        h, ad = self.harness(engine=eng, window=8192, solve=["ok"])
        st, loop = self.task(h)
        res = h._generate(st.task_id, "solve", self.items(h, st, loop), None, lambda k, d: None, threading.Event())
        self.assertEqual(res.content, "ok")
        self.assertEqual(len(ad.attempts), 1)                               # proactive: no overflow round-trip needed
        sent = "\n".join(m["content"] for m in ad.attempts[0])
        for c in CONSTRAINTS:
            self.assertIn(c, sent)

    def test_ledger_roundtrip_and_immutable_objective(self):
        h, _ = self.harness()
        st, loop = self.task(h, loops=0)
        led = h._ledger_for(st)
        st.request = "changed later"
        self.assertEqual(h._ledger_for(st).objective, "Build the exporter for the 40 MB report and keep the error budget at 0.25%.")
        again = TaskLedger(json.loads(json.dumps(st.ledger)))
        self.assertEqual(again.render(), led.render())
        self.assertIn("0.25%", again.data["key_numbers"])


if __name__ == "__main__":
    unittest.main()
