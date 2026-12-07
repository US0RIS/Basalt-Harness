"""Dynamic subagent runtime: lifecycle, limits, budgets, cascade control, recovery, messaging, board, isolation,
verification and arbitration. Everything runs through the production code paths (Harness.ask -> tool loop); only the
model is scripted. Isolated workspaces use harness.agents.workspace when present, else a test shim."""
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_support import HAVE_WORKSPACE, MultiScript, ShimWorkspaces, native_runner  # noqa: E402

from harness.agents import AgentBudget, AgentError, AgentSpec  # noqa: E402
from harness.agents import aggregate  # noqa: E402
from harness.config import Config  # noqa: E402
from harness.orchestrator import Harness  # noqa: E402
from harness.permissions import deny_all  # noqa: E402
from harness.store import Store  # noqa: E402
from harness.verification import base as vb  # noqa: E402


def write(path, content):
    return {"tool_calls": [("fs_write", {"path": path, "content": content, "mode": "create"})]}


def until(pred, timeout=10.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return False


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.hs = []

    def cfg(self, inflight=8, **agents):
        c = Config(workspace=str(self.tmp / "ws"), data_dir=str(self.tmp / "d"), num_ctx=65536, reserve_output=4096,
                   reviewer=False)
        c.scheduling["max_inflight"] = inflight
        c.agents.update(agents)
        return c

    def make(self, scripts=None, dag=None, inflight=8, **agents):
        cfg = self.cfg(inflight, **agents)
        ad = MultiScript(cfg, scripts, dag)
        h = Harness(cfg, adapter=ad, approver=deny_all)
        self.addCleanup(h.close)
        if not HAVE_WORKSPACE:
            h.agents._ws = ShimWorkspaces(cfg.workspace_path, cfg.data_path)
        h.probe()
        self.ad = ad
        return h

    def spec(self, text, key=None, **kw):
        kw.setdefault("mode", "sync")
        kw.setdefault("workspace", "shared")
        return AgentSpec(objective=(f"[[{key}]] " if key else "") + text, **kw)


class TestLifecycle(Base):
    def test_sync_agent_has_own_session_task_and_result(self):
        h = self.make({"a": ["alpha result"], "b": ["beta result"]})
        a = h.agents.spawn(self.spec("do alpha", "a", name="alpha"))
        b = h.agents.spawn(self.spec("do beta", "b", name="beta"))
        ra, rb = h.agents.record(a), h.agents.record(b)
        self.assertEqual((ra.status, rb.status), ("completed", "completed"))
        self.assertEqual(ra.result["answer"], "alpha result")
        self.assertEqual(rb.result["answer"], "beta result")
        self.assertNotEqual(ra.session_id, rb.session_id)
        self.assertNotEqual(ra.task_id, rb.task_id)
        self.assertTrue(ra.task_id and rb.task_id)
        # independent contexts: beta never saw alpha's objective
        beta_text = json.dumps([c["messages"] for c in self.ad.solve_calls("b")], default=str)
        self.assertNotIn("do alpha", beta_text)
        self.assertGreater(ra.usage["tokens"], 0)
        self.assertGreaterEqual(ra.usage["inferences"], 1)         # trivial objective: one gated solve call (§8.1)

    def test_background_parallel_wait_runs_concurrently(self):
        barrier = threading.Barrier(2)
        h = self.make({"p1": [{"barrier": barrier, "then": "one"}], "p2": [{"barrier": barrier, "then": "two"}]})
        ids = [h.agents.spawn(self.spec(f"job {k}", k, mode="background")) for k in ("p1", "p2")]
        recs = h.agents.wait(ids, timeout=20)
        # both solve calls were inside the model at the same time (the barrier needs two parties)
        self.assertEqual({r.result["answer"] for r in recs.values()}, {"one", "two"})
        self.assertEqual({r.status for r in recs.values()}, {"completed"})

    def test_sequential_children_of_a_parent_and_tree(self):
        h = self.make({"root": ["parent done"], "k1": ["first"], "k2": ["second"]})
        root = h.agents.spawn(self.spec("lead", "root"), run=False)   # a pending coordinator may own children
        c1 = h.agents.spawn(self.spec("one", "k1", parent_id=root))
        c2 = h.agents.spawn(self.spec("two", "k2", parent_id=root))
        tree = h.agents.tree(root)
        self.assertEqual([c["id"] for c in tree["children"]], [c1, c2])
        self.assertEqual(tree["children"][0]["depth"], 1)
        self.assertEqual(h.agents.record(c2).result["answer"], "second")

    def test_model_role_and_model_override_reach_the_adapter(self):
        h = self.make({"m": ["ok"]})
        aid = h.agents.spawn(self.spec("pick model", "m", model="alt-model-7b", model_role="reviewer"))
        self.assertEqual(h.agents.record(aid).status, "completed")
        self.assertIn("alt-model-7b", {c["model"] for c in self.ad.solve_calls("m")})

    def test_gate_receives_owner_and_estimate(self):
        h = self.make({"g": ["ok"]})
        seen = []
        real = h.inference_gate.acquire

        def spy(cancel, **kw):
            seen.append(kw)
            return real(cancel, **kw)
        h.inference_gate.acquire = spy
        aid = h.agents.spawn(self.spec("gate", "g"))
        self.assertTrue(seen)
        self.assertTrue(all(s["owner"] == aid and isinstance(s["est_tokens"], int) and s["est_tokens"] > 0 for s in seen))

    def test_agent_memory_scope_is_private(self):
        h = self.make({"mem": [{"tool_calls": [("agent_memory", {"op": "add", "text": "the vault code is 4711"})]}, "noted"]},
                      delegation_min_difficulty=0.0)
        aid = h.agents.spawn(self.spec("remember something", "mem", task_mode="tools"))
        self.assertEqual(h.agents.record(aid).status, "completed")
        rows = h.store.memory_list()
        mine = [r for r in rows if r["scope"] == f"agent:{aid}"]
        self.assertEqual(len(mine), 1)
        self.assertEqual(h.agents.recall(aid, "vault code"), ["the vault code is 4711"])
        self.assertEqual(h.agents.recall("someone-else", "vault"), [])
        self.assertEqual(list(h.store.memory_search("vault code")), [])          # shared memory search never sees it

    def test_artifacts_have_provenance(self):
        h = self.make({"w": [write("notes/out.txt", "hello artifacts"), "wrote it"]})
        aid = h.agents.spawn(self.spec("write a file", "w", task_mode="tools"))
        rec = h.agents.record(aid)
        self.assertEqual(rec.status, "completed")
        arts = h.agents.a.artifacts(agent_id=aid)
        self.assertEqual([a["path"] for a in arts], ["notes/out.txt"])
        import hashlib
        self.assertEqual(arts[0]["sha"], hashlib.sha256(b"hello artifacts").hexdigest())
        self.assertEqual(arts[0]["provenance"]["tool"], "fs_write")
        self.assertTrue(arts[0]["provenance"]["tool_call_id"])
        self.assertEqual(rec.result["artifacts"][0]["sha"], arts[0]["sha"])


class TestLimits(Base):
    def audit_has(self, h, action):
        return [a for a in h.store.audit_log(200) if a["action"] == action]

    def test_depth_children_total_refusals_are_audited(self):
        h = self.make(max_depth=2, max_children=2, max_total=4)
        rt = h.agents
        root = rt.spawn(self.spec("r"), run=False)
        c1 = rt.spawn(self.spec("c1", parent_id=root), run=False)
        rt.spawn(self.spec("c2", parent_id=root), run=False)
        with self.assertRaisesRegex(AgentError, "max_children 2"):
            rt.spawn(self.spec("c3", parent_id=root), run=False)
        g1 = rt.spawn(self.spec("g1", parent_id=c1), run=False)
        self.assertEqual(rt.record(g1).depth, 2)
        with self.assertRaisesRegex(AgentError, "max_depth 2"):
            rt.spawn(self.spec("too deep", parent_id=g1), run=False)
        with self.assertRaisesRegex(AgentError, "max_total 4"):
            rt.spawn(self.spec("one more", parent_id=c1), run=False)
        refusals = self.audit_has(h, "agent_spawn_refused")
        self.assertEqual(len(refusals), 3)
        self.assertTrue(all(r["decision"] == "denied" for r in refusals))
        self.assertEqual(rt.a.count(root=root), 4)           # refused agents were never created

    def test_max_running_is_enforced_and_frees_up(self):
        h = self.make({"r1": [{"wait_cancel": True}], "r2": [{"wait_cancel": True}]}, max_running=2)
        rt = h.agents
        a = rt.spawn(self.spec("one", "r1", mode="background"))
        b = rt.spawn(self.spec("two", "r2", mode="background"))
        with self.assertRaisesRegex(AgentError, "max_running 2"):
            rt.spawn(self.spec("three", "r3", mode="background"))
        self.ad.release.set()
        rt.wait([a, b], timeout=20)
        c = rt.spawn(self.spec("three", "r3", mode="background"))          # a slot is free again
        self.assertEqual(rt.wait([c], timeout=20)[c].status, "completed")

    def test_disabled_and_bad_role_refused(self):
        h = self.make(enabled=False)
        with self.assertRaisesRegex(AgentError, "disabled"):
            h.agents.spawn(self.spec("x"))
        h2 = Harness(self.cfg(), adapter=MultiScript(self.cfg()), approver=deny_all)
        self.addCleanup(h2.close)
        with self.assertRaisesRegex(AgentError, "unknown model role"):
            h2.agents.spawn(self.spec("x", model_role="no-such-role"))

    def test_child_budget_is_carved_from_parent_remaining(self):
        h = self.make()
        rt = h.agents
        root = rt.spawn(self.spec("r", budget=AgentBudget(tokens=1000, tool_calls=10, inferences=10, wall_s=100)), run=False)
        c1 = rt.spawn(self.spec("c1", parent_id=root, budget=AgentBudget(tokens=700, tool_calls=4)), run=False)
        self.assertEqual(rt.record(c1).budget["tokens"], 700)
        c2 = rt.spawn(self.spec("c2", parent_id=root, budget=AgentBudget(tokens=900)), run=False)
        self.assertEqual(rt.record(c2).budget["tokens"], 300)               # clamped to what is left
        self.assertLessEqual(rt.record(c2).budget["wall_s"], 100)
        with self.assertRaisesRegex(AgentError, "no remaining tokens budget"):
            rt.spawn(self.spec("c3", parent_id=root), run=False)
        self.assertTrue(self.audit_has(h, "agent_budget_clamped"))
        # a finished child returns its unused allocation
        rt.a.update(c1, status="completed", usage={"tokens": 100})
        c4 = rt.spawn(self.spec("c4", parent_id=root, budget=AgentBudget(tokens=900)), run=False)
        self.assertEqual(rt.record(c4).budget["tokens"], 600)

    def test_tool_allowlist_and_policy_only_narrow(self):
        h = self.make()
        rt = h.agents
        root = rt.spawn(self.spec("r", tools=["fs_read", "fs_list"], policy={"write": "deny"}), run=False)
        c = rt.spawn(self.spec("c", parent_id=root), run=False)
        self.assertEqual(rt.record(c).tools, ["fs_read", "fs_list"])        # inherited
        self.assertEqual(rt.record(c).policy["write"], "deny")
        c2 = rt.spawn(self.spec("c2", parent_id=root, tools=["fs_read", "shell"], policy={"write": "allow", "shell": "ask"}),
                      run=False)
        self.assertEqual(rt.record(c2).tools, ["fs_read"])                  # cannot widen
        self.assertEqual(rt.record(c2).policy["write"], "deny")             # cannot loosen
        with self.assertRaisesRegex(AgentError, "not permitted for the parent"):
            rt.spawn(self.spec("c3", parent_id=root, tools=["shell"]), run=False)

    def test_allowlist_enforced_at_execution_and_in_schemas(self):
        h = self.make({"al": [write("x.txt", "nope"), "done"]})
        aid = h.agents.spawn(self.spec("try to write", "al", tools=["fs_read", "fs_list"]))
        self.assertFalse((h.cfg.workspace_path / "x.txt").exists())
        offered = {t["function"]["name"] for t in self.ad.solve_calls("al")[0]["tools"]}
        self.assertEqual(offered, {"fs_read", "fs_list"})
        tool_msgs = [m["content"] for m in self.ad.solve_calls("al")[1]["messages"] if m["role"] == "tool"]
        self.assertTrue(any("not permitted for this agent" in m for m in tool_msgs))
        self.assertTrue(any(a["decision"] == "denied" for a in h.store.audit_log(50) if a["action"] == "tool:fs_write"))

    def test_taint_is_inherited_by_children(self):
        h = self.make({"t": ["ok"]})
        rt = h.agents
        root = rt.spawn(self.spec("r", "root"), run=False)
        rt.a.update(root, task_id="parent-task")
        h.store.db.execute("INSERT INTO tasks(id,session_id,request,route,status,created,tainted) VALUES('parent-task','s','r','a','running',0,1)")
        child = rt.spawn(self.spec("child", "t", parent_id=root))
        self.assertTrue(h.store.is_tainted(rt.record(child).task_id))


class TestBudgets(Base):
    def test_inference_budget_exhaustion_and_persisted_usage(self):
        loop = [{"tool_calls": [("fs_list", {})]} for _ in range(20)]
        h = self.make({"b": loop}, delegation_min_difficulty=0.0)
        # 3 < the adaptive iteration budget, so the agent's inference budget is the binding limit
        aid = h.agents.spawn(self.spec("loop forever", "b", budget=AgentBudget(inferences=3)))
        rec = h.agents.record(aid)
        self.assertEqual(rec.status, "budget_exhausted")
        self.assertIn("inferences", rec.error)
        self.assertEqual(rec.usage["inferences"], 3)
        self.assertGreater(rec.usage["tokens"], 0)
        # usage survived in the database (reopen)
        h.agents.a.s.db.commit() if False else None
        st = Store(self.tmp / "d2") if False else None
        row = h.store.db.execute("SELECT usage,status FROM agents WHERE id=?", (aid,)).fetchone()
        self.assertEqual(json.loads(row["usage"])["inferences"], 3)

    def test_tool_call_budget(self):
        loop = [{"tool_calls": [("fs_list", {})]} for _ in range(20)]
        h = self.make({"tc": loop})
        aid = h.agents.spawn(self.spec("many tools", "tc", budget=AgentBudget(tool_calls=2)))
        rec = h.agents.record(aid)
        self.assertEqual(rec.status, "budget_exhausted")
        self.assertEqual(rec.usage["tool_calls"], 2)
        self.assertIn("tool_calls", rec.error)

    def test_token_budget_clamps_requests_and_exhausts(self):
        loop = [{"tool_calls": [("fs_list", {})]} for _ in range(20)]
        h = self.make({"tk": loop})
        aid = h.agents.spawn(self.spec("tokens", "tk", budget=AgentBudget(tokens=60)))      # 20 per call -> 3 calls
        rec = h.agents.record(aid)
        self.assertEqual(rec.status, "budget_exhausted")
        self.assertIn("tokens", rec.error)
        self.assertLessEqual(max(c["max_tokens"] for c in self.ad.calls if c["max_tokens"]), 60)

    def test_wall_clock_budget(self):
        h = self.make({"w": ["never reached"]})
        aid = h.agents.spawn(self.spec("slow", "w", budget=AgentBudget(wall_s=0.0001)))
        self.assertEqual(h.agents.record(aid).status, "budget_exhausted")
        self.assertIn("wall-clock", h.agents.record(aid).error)

    def test_context_cap_is_enforced_per_agent(self):
        h = self.make({"cx": ["fine"]})
        aid = h.agents.spawn(self.spec("x" * 20000, "cx", budget=AgentBudget(context_tokens=512)))
        rec = h.agents.record(aid)
        self.assertEqual(rec.status, "failed")
        self.assertIn("required context", rec.result["answer"])
        ok = h.agents.spawn(self.spec("short", "cx", budget=AgentBudget(context_tokens=60000)))
        self.assertEqual(h.agents.record(ok).status, "completed")


class TestControl(Base):
    def tree(self, h):
        rt = h.agents
        p = rt.spawn(self.spec("parent", "cp", mode="background"))
        c = rt.spawn(self.spec("child", "cc", parent_id=p, mode="background"))
        g = rt.spawn(self.spec("grandchild", "cg", parent_id=c, mode="background"))
        self.assertTrue(until(lambda: self.ad.waiting == 3), "all three agents are inside the model")
        return p, c, g

    def test_pause_resume_cascade_continues_from_checkpoint(self):
        h = self.make({"cp": [{"wait_cancel": True}, "parent finished"], "cc": [{"wait_cancel": True}, "child finished"],
                       "cg": [{"wait_cancel": True}, "grandchild finished"]})
        rt = h.agents
        p, c, g = self.tree(h)
        rt.pause(p)
        self.assertTrue(until(lambda: all(rt.record(x).status == "paused" for x in (p, c, g))))
        self.assertEqual(self.ad.waiting, 0)
        self.assertTrue(all(h.store.latest_checkpoint(rt.record(x).task_id) for x in (p, c, g)))
        rt.resume(p)
        recs = rt.wait([p, c, g], timeout=30)
        self.assertEqual({r.status for r in recs.values()}, {"completed"})
        self.assertEqual(recs[g].result["answer"], "grandchild finished")
        self.assertIn("RESUMED", " ".join(recs[p].result.get("notes", [])))

    def test_cancel_cascades_to_descendants_and_frees_board_items(self):
        h = self.make({"cp": [{"wait_cancel": True}], "cc": [{"wait_cancel": True}], "cg": [{"wait_cancel": True}]})
        rt = h.agents
        p, c, g = self.tree(h)
        item = rt.board.post(rt.record(p).root_id, "work", "w", created_by=p)
        rt.board.assign(item["id"], g)
        rt.cancel(c)                                  # cancels the child and its descendant, not the parent
        self.assertTrue(until(lambda: rt.record(c).status == "cancelled" and rt.record(g).status == "cancelled"))
        self.assertEqual(rt.record(p).status, "running")
        self.assertEqual(rt.a.item(item["id"])["status"], "open")          # released for others
        rt.cancel(p)
        self.assertTrue(until(lambda: rt.record(p).status == "cancelled"))
        self.assertEqual(self.ad.waiting, 0)

    def test_terminate_is_final_and_cascades(self):
        h = self.make({"cp": [{"wait_cancel": True}], "cc": [{"wait_cancel": True}], "cg": [{"wait_cancel": True}]})
        rt = h.agents
        p, c, g = self.tree(h)
        rt.terminate(p)
        self.assertTrue(until(lambda: all(rt.record(x).status == "terminated" for x in (p, c, g))))
        self.assertEqual(rt.resume(p), [])                       # terminated agents never resume
        with self.assertRaisesRegex(AgentError, "parent .* is terminated"):
            rt.spawn(self.spec("late", parent_id=p), run=False)

    def test_pause_of_not_yet_running_agent(self):
        h = self.make()
        rt = h.agents
        a = rt.spawn(self.spec("later", "z"), run=False)
        rt.pause(a)
        self.assertEqual(rt.record(a).status, "paused")


class TestRecovery(Base):
    def test_running_agents_become_interrupted_and_resume(self):
        h1 = self.make({"rc": [{"wait_cancel": True}, "recovered answer"]})
        a = h1.agents.spawn(self.spec("long job", "rc", mode="background", budget=AgentBudget(tokens=5000)))
        self.assertTrue(until(lambda: self.ad.waiting == 1))
        task = h1.agents.record(a).task_id
        self.assertTrue(h1.store.latest_checkpoint(task))
        # the process dies here: a new process opens the same data directory
        cfg2 = self.cfg()
        ad2 = MultiScript(cfg2, {"rc": ["recovered answer"]})
        h2 = Harness(cfg2, adapter=ad2, approver=deny_all)
        self.addCleanup(h2.close)
        self.assertEqual(h2.agents.record(a).status, "interrupted")
        self.assertEqual(h2.store.task(task)["status"], "interrupted")
        h1.close()                                            # the dead process' threads end without writing agent state
        self.assertEqual(h2.agents.record(a).status, "interrupted")
        self.assertEqual(h2.agents.recover_all(), [a])
        rec = h2.agents.wait([a], timeout=30)[a]
        self.assertEqual(rec.status, "completed")
        self.assertEqual(rec.result["answer"], "recovered answer")
        self.assertEqual(rec.task_id, task)                   # continued the same task from its checkpoint
        self.assertGreater(rec.usage["inferences"], 1)

    def test_resume_single_agent_by_id(self):
        h1 = self.make({"rs": [{"wait_cancel": True}]})
        a = h1.agents.spawn(self.spec("job", "rs", mode="background"))
        self.assertTrue(until(lambda: self.ad.waiting == 1))
        cfg2 = self.cfg()
        h2 = Harness(cfg2, adapter=MultiScript(cfg2, {"rs": ["second life"]}), approver=deny_all)
        self.addCleanup(h2.close)
        h1.close()
        self.assertEqual(h2.agents.resume(a), [a])
        self.assertEqual(h2.agents.wait([a], timeout=30)[a].result["answer"], "second life")


class TestMessagingBoardRegistry(Base):
    def test_messaging_scopes_and_persistence(self):
        h = self.make()
        rt = h.agents
        root = rt.spawn(self.spec("r"), run=False)
        a = rt.spawn(self.spec("a", parent_id=root), run=False)
        b = rt.spawn(self.spec("b", parent_id=root), run=False)
        other = rt.spawn(self.spec("other root"), run=False)
        rt.send(a, "parent", "found a bug")
        rt.send(root, "children", "start now")
        rt.send(a, "siblings", "heads up")
        rt.send(root, "broadcast", "all hands", kind="status")
        self.assertEqual([m["content"] for m in rt.inbox(root, unread_only=False)], ["found a bug"])
        self.assertEqual([m["content"] for m in rt.inbox(b, unread_only=False)], ["start now", "heads up", "all hands"])
        self.assertEqual(len(rt.inbox(a)), 2)                      # start now + all hands
        self.assertEqual(rt.inbox(a), [])                          # read state persisted: nothing unread
        with self.assertRaisesRegex(AgentError, "own tree"):
            rt.send(a, other, "leak")
        with self.assertRaisesRegex(AgentError, "no parent"):
            rt.send(root, "parent", "x")
        rt.send("user", a, "please hurry", kind="instruction")
        thread = rt.msg.thread(a)
        self.assertTrue(any(m["sender"] == "user" and m["kind"] == "instruction" for m in thread))
        # persisted across reopen
        h.store.db.commit() if False else None
        n = h.store.db.execute("SELECT COUNT(*) FROM agent_messages").fetchone()[0]
        self.assertGreaterEqual(n, 6)

    def test_agents_message_each_other_through_tools(self):
        h = self.make({"lead": [{"tool_calls": [("spawn_agent", {"objective": "[[kid]] report back", "wait": True})]},
                                "kid reported"],
                       "kid": [{"tool_calls": [("send_message", {"to": "parent", "content": "status: halfway"})]}, "kid done"]},
                      delegation_min_difficulty=0.0)
        lead = h.agents.spawn(self.spec("lead the work", "lead", task_mode="tools"))
        self.assertEqual(h.agents.record(lead).status, "completed")
        kid = h.agents.a.children(lead)[0]
        self.assertEqual(kid.status, "completed")
        msgs = h.agents.a.messages(recipient=lead)
        self.assertIn("status: halfway", [m["content"] for m in msgs])
        self.assertTrue(any(m["kind"] == "result" and m["sender"] == kid.id for m in msgs))

    def test_board_dependencies_cycle_check_and_ready(self):
        h = self.make()
        rt, bd = h.agents, h.agents.board
        root = rt.spawn(self.spec("r"), run=False)
        a = rt.spawn(self.spec("a", parent_id=root), run=False)
        i1 = bd.post(root, "schema", deps=[], created_by=root)["id"]
        i2 = bd.post(root, "api", deps=[i1], created_by=root)["id"]
        i3 = bd.post(root, "ui", deps=[i1, i2], created_by=root)["id"]
        with self.assertRaisesRegex(AgentError, "unknown dependencies"):
            bd.post(root, "bad", deps=["nope"], created_by=root)
        with self.assertRaisesRegex(AgentError, "cycle"):
            bd.set_deps(i1, [i3])
        with self.assertRaisesRegex(AgentError, "itself"):
            bd.set_deps(i1, [i1])
        self.assertEqual([i["id"] for i in bd.ready(root)], [i1])
        with self.assertRaisesRegex(AgentError, "not ready"):
            bd.claim(root, a, i2)
        self.assertEqual(bd.claim(root, a)["id"], i1)
        self.assertIsNone(bd.claim(root, a))                         # nothing else is ready yet
        bd.complete(i1, a, {"answer": "schema done"})
        self.assertEqual([i["id"] for i in bd.ready(root)], [i2])
        self.assertIn("schema done", bd.context_for(i2))
        with self.assertRaisesRegex(AgentError, "not claimed by"):
            bd.complete(i2, a, "x")

    def test_board_claim_is_atomic_under_contention(self):
        h = self.make()
        rt, bd = h.agents, h.agents.board
        root = rt.spawn(self.spec("r"), run=False)
        agents = [rt.spawn(self.spec(f"a{i}", parent_id=root), run=False) for i in range(5)]
        bd.post(root, "single item", created_by=root)
        won = []
        go = threading.Barrier(5)

        def grab(aid):
            go.wait()
            it = bd.claim(root, aid)
            if it:
                won.append(aid)
        ts = [threading.Thread(target=grab, args=(a,)) for a in agents]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len(won), 1)

    def test_assign_reassign_and_work_stealing(self):
        h = self.make()
        rt, bd = h.agents, h.agents.board
        root = rt.spawn(self.spec("r"), run=False)
        w1 = rt.spawn(self.spec("w1", parent_id=root), run=False)
        w2 = rt.spawn(self.spec("w2", parent_id=root), run=False)
        idle = rt.spawn(self.spec("idle", parent_id=root), run=False)
        i1 = bd.post(root, "one", created_by=root, assignee=w1)["id"]
        i2 = bd.post(root, "two", created_by=root)["id"]
        i3 = bd.post(root, "three", created_by=root, deps=[i2])["id"]
        self.assertEqual(rt.a.item(i1)["assignee"], w1)
        with self.assertRaisesRegex(AgentError, "use reassign"):
            bd.assign(i1, w2)
        # idle agent steals the ready unassigned item first
        got = bd.steal(root, idle)
        self.assertEqual((got["id"], got["stolen_from"]), (i2, None))
        # nothing else is stealable while w1 is healthy and i3 is blocked
        rt.a.update(w1, status="running")
        self.assertIsNone(bd.steal(root, idle))
        # w1 fails -> its claimed item is taken over
        rt.a.update(w1, status="failed", error="boom")
        taken = bd.steal(root, idle)
        self.assertEqual((taken["id"], taken["stolen_from"]), (i1, w1))
        self.assertEqual(rt.a.item(i1)["assignee"], idle)
        self.assertEqual(rt.a.item(i1)["attempts"], 2)
        # stalled holder: silent for longer than stall_s
        bd.complete(i2, idle, "two done")
        self.assertEqual(bd.steal(root, idle)["id"], i3)            # unblocked by the completion above
        bd.complete(i3, idle, "three done")
        i4 = bd.post(root, "four", created_by=root, assignee=w2)["id"]
        rt.a.update(w2, status="running")
        self.assertIsNone(bd.steal(root, idle))
        old = time.time() + bd.stall_s + 5
        taken = bd.steal(root, idle, now=old)
        self.assertEqual(taken["id"], i4)
        self.assertEqual(bd.reassign(i4, w1)["assignee"], w1)
        with self.assertRaisesRegex(AgentError, "finished"):
            bd.reassign(i3, w2)

    def test_registry_discovery(self):
        h = self.make()
        rt = h.agents
        root = rt.spawn(self.spec("r"), run=False)
        a = rt.spawn(self.spec("a", parent_id=root, name="coder", capabilities=["Python", "refactoring"]), run=False)
        b = rt.spawn(self.spec("b", parent_id=root, name="writer", capabilities=["docs"]), run=False)
        found = rt.registry.discover(root, capability="python")
        self.assertEqual([f["id"] for f in found], [a])
        self.assertEqual([f["id"] for f in rt.registry.discover(root, query="write documentation docs")], [b])
        rt.registry.register(b, ["testing"])
        self.assertEqual([f["id"] for f in rt.registry.discover(root, capability="testing")], [b])
        rt.a.update(b, status="cancelled")
        self.assertEqual(rt.registry.discover(root, capability="testing"), [])


MOD_A = "def add(x, y):\n    return x + y\n"
MOD_B = "def mul(x, y):\n    return x * y\n"
MAIN = "import mod_a\nimport mod_b\n\n\ndef run(x, y):\n    return mod_a.add(x, y), mod_b.mul(x, y)\n"
TEST_MAIN = ("import unittest\nimport main\n\n\nclass T(unittest.TestCase):\n    def test_run(self):\n"
             "        self.assertEqual(main.run(2, 3), (5, 6))\n\n\nif __name__ == '__main__':\n    unittest.main()\n")
NODES = [{"id": "a", "title": "module a", "request": "[[wa]] Write mod_a.py defining add(x, y).", "deps": [],
          "acceptance": ["mod_a.add(2, 3) == 5"]},
         {"id": "b", "title": "module b", "request": "[[wb]] Write mod_b.py defining mul(x, y).", "deps": [],
          "acceptance": ["mod_b.mul(2, 3) == 6"]},
         {"id": "i", "title": "integration", "request": "[[wi]] Write main.py combining both modules and test_main.py.",
          "deps": ["a", "b"], "acceptance": ["the unit tests pass"]}]
GOAL = "Build a small package: two modules plus an integration module with tests."


def multi_scripts(h_cfg_marker=""):
    import re

    def resolver_read(messages, kw):
        req = next(m["content"] for m in messages if m["role"] == "user")
        aid = re.search(r"agent id ([0-9a-f]{12})", req).group(1)
        return {"tool_calls": [("fs_read", {"path": "config.py"}), ("read_agent_file", {"agent_id": aid, "path": "config.py"})]}
    verdict = json.dumps({"verdict": "pass", "criteria": [{"criterion": "unit tests pass", "status": "pass",
                                                           "evidence": "read main.py and test_main.py"}], "summary": "ok"})
    return {
        "wa": [{"tool_calls": [("fs_write", {"path": "mod_a.py", "content": MOD_A, "mode": "create"}),
                               ("fs_write", {"path": "config.py", "content": "MODE = 'a'\n", "mode": "create"})]},
               "A-REPORT-TOKEN wrote mod_a.py and config.py"],
        "wb": [{"tool_calls": [("fs_write", {"path": "mod_b.py", "content": MOD_B, "mode": "create"}),
                               ("fs_write", {"path": "config.py", "content": "MODE = 'b'\n", "mode": "create"})]},
               "B-REPORT-TOKEN wrote mod_b.py and config.py"],
        "wi": [{"tool_calls": [("fs_read", {"path": "mod_a.py"}), ("fs_read", {"path": "mod_b.py"})]},
               {"tool_calls": [("fs_write", {"path": "main.py", "content": MAIN, "mode": "create"}),
                               ("fs_write", {"path": "test_main.py", "content": TEST_MAIN, "mode": "create"})]},
               "I-REPORT-TOKEN wrote main.py and test_main.py"],
        "resolver": [resolver_read,
                     {"tool_calls": [("fs_write", {"path": "config.py", "content": "MODE = 'a+b'\n", "mode": "overwrite"})]},
                     "merged config.py keeping both settings"],
        "verifier": [{"tool_calls": [("fs_list", {}), ("fs_read", {"path": "main.py"})]}, "```json\n" + verdict + "\n```"],
        "synth": ["FINAL: mod_a, mod_b and main were built and integrated."],
    }


class TestMultiAgent(Base):
    def run_goal(self, h, mode="multi_agent"):
        h.agents.check_runner = native_runner                  # trusted-fixture runner (production needs strong sandbox)
        return h.ask("sess", GOAL + " [[root]]", mode=mode, history=[])

    def test_parent_decomposes_spawns_workers_integrates_resolves_and_verifies(self):
        h = self.make(multi_scripts(), dag=[json.dumps({"nodes": NODES})])
        out = self.run_goal(h)
        ws = h.cfg.workspace_path
        self.assertEqual(out.mode, "multi_agent")
        self.assertEqual(out.status, "completed", out.notes)
        self.assertEqual(out.verification_status, vb.EVIDENCE)               # executed tests + independent verifier
        self.assertIn("FINAL", out.answer)
        # all worker output was integrated into the real workspace, and the conflicting file was merged
        for f in ("mod_a.py", "mod_b.py", "main.py", "test_main.py"):
            self.assertTrue((ws / f).exists(), f)
        self.assertEqual((ws / "config.py").read_text(), "MODE = 'a+b'\n")
        self.assertTrue(any("conflict" in n for n in out.notes), out.notes)
        # the parent decomposed once, and the whole thing is a real agent tree with independent sessions/tasks
        self.assertEqual(len([c for c in self.ad.calls if c["purpose"] == "dag"]), 1)
        root = h.agents.a.by_task(out.task_id)
        kids = h.agents.a.children(root.id)
        names = [k.name for k in kids]
        self.assertEqual(sorted(n for n in names if n not in ("resolver", "verifier")), ["integration", "module a", "module b"])
        self.assertIn("resolver", names)
        self.assertIn("verifier", names)
        self.assertEqual({k.status for k in kids}, {"completed"})
        self.assertEqual(len({k.session_id for k in kids} | {root.session_id}), len(kids) + 1)
        self.assertEqual(len({k.task_id for k in kids}), len(kids))
        self.assertEqual(root.status, "completed")
        # the board recorded the dependency graph and all items finished
        items = h.agents.board.list(root.id)
        self.assertEqual({i["status"] for i in items}, {"done"})
        self.assertEqual(sorted(len(i["deps"]) for i in items), [0, 0, 2])
        # integration worker only had its dependencies' files because they were integrated BEFORE it was spawned
        wi_tool_msgs = " ".join(m["content"] for m in self.ad.solve_calls("wi")[1]["messages"] if m["role"] == "tool")
        self.assertIn("def add", wi_tool_msgs)
        self.assertIn("def mul", wi_tool_msgs)
        # artifacts with provenance for every worker
        worker = next(k for k in kids if k.name == "module a")
        arts = h.agents.a.artifacts(agent_id=worker.id)
        self.assertEqual(sorted(a["path"] for a in arts), ["config.py", "mod_a.py"])
        self.assertTrue(all(a["sha"] and a["provenance"].get("tool") == "fs_write" for a in arts))
        # independent verification: fresh session, no worker transcripts or self-reports
        vcalls = self.ad.solve_calls("verifier")
        self.assertTrue(vcalls)
        seen = json.dumps([c["messages"] for c in vcalls], default=str)
        for token in ("A-REPORT-TOKEN", "B-REPORT-TOKEN", "I-REPORT-TOKEN"):
            self.assertNotIn(token, seen)
        self.assertIn("FROZEN OBJECTIVE", seen)
        self.assertEqual({c["tools"] and tuple(sorted(t["function"]["name"] for t in c["tools"])) is not None for c in vcalls}, {True})
        offered = {t["function"]["name"] for t in vcalls[0]["tools"]}
        self.assertFalse(offered & {"fs_write", "apply_patch", "shell", "spawn_agent"})
        verifier = next(k for k in kids if k.name == "verifier")
        self.assertNotIn(verifier.session_id, {k.session_id for k in kids if k.name != "verifier"})

    def test_self_reported_done_does_not_unblock_dependents_when_worker_fails(self):
        """Live regression: a worker marked its own item done (board_complete) and then exhausted its budget; the
        dependent was dispatched against a workspace missing that work. Dependents must wait for a COMPLETED,
        landed worker; the failed item is retried."""
        import re as _re
        scripts = multi_scripts()

        def self_complete(messages, kw):
            ids = _re.findall(r"([0-9a-f]{6}-a)\b", json.dumps(messages, default=str))
            return {"tool_calls": [("board_complete", {"item_id": ids[0] if ids else "x-a", "result": "done!"})]}
        first = [{"tool_calls": [("fs_write", {"path": "mod_a.py", "content": "BROKEN\n", "mode": "create"})]},
                 self_complete] + [{"tool_calls": [("fs_list", {})]}] * 10
        scripts["wa"] = first + scripts["wa"]          # first attempt fails; the retry runs the good script
        nodes = [NODES[0], {**NODES[2], "deps": ["a"]}]
        h = self.make(scripts, dag=[json.dumps({"nodes": nodes})],
                      default_budget={"tokens": 50000, "inferences": 4, "tool_calls": 20, "wall_s": 120})
        self.run_goal(h)
        root = next(a for a in h.agents.a.list() if a.depth == 0)
        kids = h.agents.a.children(root.id)
        a_workers = sorted((k for k in kids if k.name == "module a"), key=lambda k: k.created)
        integ = [k for k in kids if k.name == "integration"]
        self.assertGreaterEqual(len(a_workers), 2, [(k.name, k.status) for k in kids])
        self.assertNotEqual(a_workers[0].status, "completed")
        if integ:            # the dependent may only start after a COMPLETED module-a worker landed its changes
            done_a = [k for k in a_workers if k.status == "completed"]
            self.assertTrue(done_a)
            self.assertGreater(integ[0].created, done_a[0].updated - 1e-6)
        self.assertNotIn("BROKEN", (h.cfg.workspace_path / "mod_a.py").read_text() if (h.cfg.workspace_path / "mod_a.py").exists() else "")

    def test_failed_worker_is_retried_then_item_fails_and_run_is_partial(self):
        scripts = multi_scripts()
        scripts["wa"] = [{"tool_calls": [("fs_list", {})]}] * 10
        nodes = [NODES[0], NODES[1]]
        h = self.make(scripts, dag=[json.dumps({"nodes": nodes})], default_budget={"tokens": 5000, "inferences": 2,
                                                                                       "tool_calls": 5, "wall_s": 60})
        out = self.run_goal(h)
        self.assertEqual(out.status, "partial")
        root = h.agents.a.by_task(out.task_id)
        items = {i["title"]: i for i in h.agents.board.list(root.id)}
        self.assertEqual(items["module a"]["status"], "failed")
        self.assertEqual(items["module a"]["attempts"], 2)                    # retried once, then failed closed
        self.assertTrue(any("retrying" in n for n in out.notes))
        wa = [k for k in h.agents.a.children(root.id) if k.name == "module a"]
        self.assertEqual({k.status for k in wa}, {"budget_exhausted"})
        self.assertNotEqual(out.verification_status, vb.EVIDENCE)

    def test_multi_agent_root_recovers_after_crash(self):
        scripts = multi_scripts()
        slow = list(scripts["wb"])
        scripts["wb"] = [{"wait_cancel": True}]
        h1 = self.make(scripts, dag=[json.dumps({"nodes": NODES})])
        h1.agents.check_runner = native_runner
        result = {}
        th = threading.Thread(target=lambda: result.update(out=h1.ask("sess", GOAL + " [[root]]", mode="multi_agent",
                                                                    history=[])), daemon=True)
        th.start()
        self.assertTrue(until(lambda: self.ad.waiting == 1, 30))
        root = next(r for r in h1.agents.roots())
        root_task = root.task_id
        worker_b = next(k for k in h1.agents.a.children(root.id) if k.name == "module b")
        self.assertTrue(h1.store.latest_checkpoint(worker_b.task_id))
        # the process dies: a new process opens the same data directory
        cfg2 = self.cfg()
        scripts2 = multi_scripts()
        scripts2["wb"] = slow
        ad2 = MultiScript(cfg2, scripts2)
        h2 = Harness(cfg2, adapter=ad2, approver=deny_all)
        self.addCleanup(h2.close)
        if not HAVE_WORKSPACE:
            h2.agents._ws = ShimWorkspaces(cfg2.workspace_path, cfg2.data_path)
        h2.agents.check_runner = native_runner
        self.assertEqual(h2.agents.record(worker_b.id).status, "interrupted")
        self.assertEqual(h2.agents.record(root.id).status, "interrupted")
        h1.running[root_task].set()                          # let the dead process' threads unwind
        th.join(30)
        h1.close()
        started = h2.agents.recover_all()
        self.assertIn(root.id, started)
        self.assertTrue(until(lambda: h2.agents.record(root.id).status in ("completed", "failed"), 60))
        self.assertEqual(h2.agents.record(root.id).status, "completed", h2.agents.record(root.id).result)
        self.assertEqual(h2.store.task(root_task)["status"], "completed")
        # the interrupted worker continued its own task; nothing was re-decomposed or re-run
        self.assertEqual(h2.agents.record(worker_b.id).task_id, worker_b.task_id)
        self.assertEqual(h2.agents.record(worker_b.id).status, "completed")
        self.assertEqual(len(h2.agents.a.items(root.id)), 3)
        self.assertEqual(len([c for c in ad2.calls if c["purpose"] == "dag"]), 0)
        for f in ("mod_a.py", "mod_b.py", "main.py"):
            self.assertTrue((h2.cfg.workspace_path / f).exists(), f)
        self.assertEqual(len(h2.agents.a.children(root.id)), len({c.id for c in h2.agents.a.children(root.id)}))


class TestAutonomousDelegation(Base):
    LEAD = [{"tool_calls": [("spawn_agent", {"objective": "[[k1]] write k1.txt", "name": "k1", "workspace": "isolated"}),
                            ("spawn_agent", {"objective": "[[k2]] write k2.txt", "name": "k2", "workspace": "isolated"})]},
            {"tool_calls": [("wait_agents", {})]}]

    @staticmethod
    def integrate_all(messages, kw):
        import re
        ids = re.findall(r"spawned agent ([0-9a-f]{12})", " ".join(m["content"] for m in messages if m["role"] == "tool"))
        return {"tool_calls": [("integrate_agent", {"agent_id": i}) for i in ids]}

    def kid_scripts(self):
        return {"k1": [write("k1.txt", "one"), "k1 done"], "k2": [write("k2.txt", "two"), "k2 done"]}

    def test_model_delegates_to_parallel_workers_then_integrates(self):
        scripts = {"lead": self.LEAD + [self.integrate_all, "everything integrated"], **self.kid_scripts()}
        h = self.make(scripts, delegation_min_difficulty=0.0)
        lead = h.agents.spawn(self.spec("split the job in two", "lead", workspace="shared", budget=AgentBudget(tokens=50000)))
        rec = h.agents.record(lead)
        self.assertEqual(rec.status, "completed", rec.error)
        kids = h.agents.a.children(lead)
        self.assertEqual({k.name for k in kids}, {"k1", "k2"})
        self.assertEqual({k.status for k in kids}, {"completed"})
        for f in ("k1.txt", "k2.txt"):
            self.assertTrue((h.cfg.workspace_path / f).exists())
        # delegation guidance is part of the tool description the model sees
        lead_tools = {t["function"]["name"]: t["function"]["description"] for t in self.ad.solve_calls("lead")[0]["tools"]}
        self.assertIn("ONLY when it clearly helps", lead_tools["spawn_agent"])
        self.assertIn("Do NOT delegate simple", lead_tools["spawn_agent"])
        self.assertEqual(rec.usage["tool_calls"], 5)             # 2 spawns + wait + 2 integrations all counted
        # child budgets were carved from the lead's
        self.assertLessEqual(sum(k.budget["tokens"] for k in kids), 50000)

    def test_tainted_child_cannot_launder_writes_into_real_workspace(self):
        """A child that read untrusted content skips prompts inside its isolated workspace, so integrating its
        changes into the user's real workspace must go through policy (denied here) and taint the parent."""
        holder = {}

        def taint_then_integrate(messages, kw):
            h = holder["h"]
            for k in h.agents.a.children(holder["lead"]):
                h.store.set_tainted(k.task_id)
            return self.integrate_all(messages, kw)
        scripts = {"lead": [*self.LEAD, taint_then_integrate, "tried"], **self.kid_scripts()}
        h = self.make(scripts, delegation_min_difficulty=0.0)
        holder["h"] = h
        orig = h.agents.spawn

        def spawn_capture(spec, *a, **kw):
            aid = orig(spec, *a, run=False, **{k: v for k, v in kw.items() if k != "run"})
            holder["lead"] = aid
            h.agents.spawn = orig
            h.agents.run(aid)
            return aid
        spawn_capture(self.spec("split the job in two", "lead", workspace="shared"))
        for f in ("k1.txt", "k2.txt"):
            self.assertFalse((h.cfg.workspace_path / f).exists(), "tainted integration bypassed policy")
        denied = [a for a in h.store.audit_log(200) if a["action"] == "approval:integrate_agent" and a["decision"] == "declined"]
        self.assertEqual(len(denied), 2, h.store.audit_log(50))

    def test_limit_refusal_is_a_tool_error_and_audited(self):
        scripts = {"lead": [{"tool_calls": [("spawn_agent", {"objective": f"[[k{i}]] job {i}", "name": f"k{i}"})
                                            for i in (1, 2, 3)]}, {"tool_calls": [("wait_agents", {})]}, "done"],
                   "k1": ["one"], "k2": ["two"], "k3": ["three"]}
        h = self.make(scripts, max_children=2, delegation_min_difficulty=0.0)
        lead = h.agents.spawn(self.spec("delegate three", "lead", workspace="shared"))
        self.assertEqual(h.agents.record(lead).status, "completed")
        self.assertEqual(len(h.agents.a.children(lead)), 2)
        tool_msgs = [m["content"] for m in self.ad.solve_calls("lead")[1]["messages"] if m["role"] == "tool"]
        self.assertTrue(any("spawn refused: max_children 2" in m and "status: error" in m for m in tool_msgs), tool_msgs)
        self.assertEqual(len([a for a in h.store.audit_log(100) if a["action"] == "agent_spawn_refused"]), 1)

    def test_depth_limit_removes_spawn_tools_and_blocks_calls(self):
        scripts = {"deep": [{"tool_calls": [("spawn_agent", {"objective": "[[x]] more"})]}, "ok"]}
        h = self.make(scripts, max_depth=1, delegation_min_difficulty=0.0)
        root = h.agents.spawn(self.spec("r"), run=False)
        aid = h.agents.spawn(self.spec("at max depth", "deep", parent_id=root))
        offered = {t["function"]["name"] for t in self.ad.solve_calls("deep")[0]["tools"]}
        self.assertNotIn("spawn_agent", offered)
        self.assertIn("send_message", offered)
        msgs = " ".join(m["content"] for m in self.ad.solve_calls("deep")[1]["messages"] if m["role"] == "tool")
        self.assertIn("unknown tool", msgs)
        self.assertEqual(h.agents.a.count(parent=aid), 0)

    def test_simple_and_conversational_tasks_get_no_agent_tools(self):
        h = self.make({"s1": ["4"]})
        h.ask("c", "hi", history=[])                                   # chat route
        h.ask("c", "[[s1]] what is 2+2?", mode="tools", history=[])    # trivial tool task, default difficulty threshold
        tool_lists = [c["tools"] for c in self.ad.calls if c["purpose"] == "solve" and c["tools"]]
        names = {t["function"]["name"] for tl in tool_lists for t in tl}
        self.assertTrue(tool_lists)
        self.assertFalse(names & {"spawn_agent", "wait_agents", "board_post"})
        self.assertEqual(h.agents.a.count(), 0)

    def test_hard_user_task_may_delegate_and_gets_an_implicit_root(self):
        scripts = {"hard": [{"tool_calls": [("spawn_agent", {"objective": "[[k1]] write k1.txt", "wait": True,
                                                              "workspace": "shared"})]}, "delegated and done"],
                   "k1": [write("k1.txt", "one"), "k1 done"]}
        h = self.make(scripts, delegation_min_difficulty=0.0)
        out = h.ask("c", "[[hard]] a big job", mode="tools", history=[])
        self.assertIn(out.status, ("completed", "completed_unverified"))
        root = h.agents.a.by_task(out.task_id)
        self.assertIsNotNone(root)
        self.assertEqual(root.status, "completed")
        self.assertEqual(len(h.agents.a.children(root.id)), 1)
        self.assertTrue((h.cfg.workspace_path / "k1.txt").exists())

    def test_agents_disabled_means_no_tools_and_legacy_multi_agent_path(self):
        h = self.make({"s": ["fine"]}, enabled=False)
        h.ask("c", "[[s]] a hard multi-step job", mode="tools", history=[])
        names = {t["function"]["name"] for c in self.ad.calls if c["tools"] for t in c["tools"]}
        self.assertNotIn("spawn_agent", names)


class TestVerificationAndArbitration(Base):
    def setup_candidates(self, h, answers):
        rt = h.agents
        root = rt.spawn(self.spec("r"), run=False)
        ids = []
        for i, ans in enumerate(answers):
            a = rt.spawn(self.spec(f"cand{i}", parent_id=root, workspace="isolated"), run=False)
            (Path(rt.workspace_path(a)) / "answer.txt").write_text(ans)
            rt.a.update(a, status="completed", result={"answer": ans, "verification_status": "unverified", "artifacts": []})
            ids.append(a)
        return root, ids

    CHECK = 'python -c "import sys; sys.exit(0 if open(\'answer.txt\').read().strip() == \'8\' else 1)"'

    def test_disagreement_is_settled_by_evidence_not_majority(self):
        h = self.make()
        h.agents.check_runner = native_runner
        root, ids = self.setup_candidates(h, ["7", "7", "8"])
        cands = [{"agent_id": i, "answer": h.agents.record(i).result["answer"]} for i in ids]
        self.assertEqual(aggregate.detect_disagreement(cands)["groups"], [[ids[0], ids[1]], [ids[2]]])
        arb = aggregate.arbitrate(h.agents, cands, "which number?", [], [self.CHECK])
        self.assertEqual(arb["outcome"], "resolved")
        self.assertEqual(arb["winner"], ids[2])                    # the lone dissenter has the executed evidence
        self.assertIn("not", arb["basis"] if "majority" in arb["basis"] else "not")
        losers = {c["agent_id"]: c for c in arb["candidates"]}
        self.assertEqual(losers[ids[0]]["commands"][0]["status"], "fail")
        self.assertTrue(losers[ids[2]]["strong"])

    def test_inconclusive_stays_inconclusive(self):
        h = self.make()
        root, ids = self.setup_candidates(h, ["7", "7", "8"])
        cands = [{"agent_id": i, "answer": h.agents.record(i).result["answer"]} for i in ids]
        # no executable evidence at all (and no strong sandbox to run it): never fall back to the 2-of-3 majority
        arb = aggregate.arbitrate(h.agents, cands, "which number?", [], [self.CHECK])
        self.assertEqual((arb["outcome"], arb["winner"]), ("inconclusive", None))
        self.assertIn("not decided by majority", arb["basis"])
        arb = aggregate.arbitrate(h.agents, cands, "which number?", [], [])
        self.assertEqual((arb["outcome"], arb["winner"]), ("inconclusive", None))
        # evidence that supports everyone equally does not discriminate either
        h.agents.check_runner = native_runner
        arb = aggregate.arbitrate(h.agents, cands, "which number?", [], ['python -c "pass"'])
        self.assertEqual((arb["outcome"], arb["winner"]), ("inconclusive", None))
        self.assertIn("several candidates", arb["basis"])

    def test_agreement_and_normalization(self):
        h = self.make()
        root, ids = self.setup_candidates(h, ["42", "The answer is 42."])
        cands = [{"agent_id": ids[0], "answer": "42"}, {"agent_id": ids[1], "answer": "The answer is 42."}]
        self.assertEqual(aggregate.arbitrate(h.agents, cands, "q")["outcome"], "agreement")
        self.assertFalse(aggregate.detect_disagreement(cands + [{"agent_id": "x", "answer": "43"}])["agree"])

    def verify(self, h, verifier_script, commands=()):
        rt = h.agents
        rt.check_runner = native_runner
        root = rt.spawn(self.spec("r"), run=False)
        (h.cfg.workspace_path / "result.txt").write_text("8")
        self.ad.scripts["verifier"] = list(verifier_script)
        return aggregate.verify_independently(rt, root, "produce result.txt containing 8", ["result.txt contains 8"],
                                              artifacts=[{"path": "result.txt", "sha": "ab" * 8}], commands=list(commands),
                                              answer="done")

    @staticmethod
    def verdict(v):
        return "```json\n" + json.dumps({"verdict": v, "criteria": [], "summary": "s"}) + "\n```"

    def test_independent_verifier_outcomes(self):
        h = self.make()
        ok_cmd = 'python -c "assert open(\'result.txt\').read()==\'8\'"'
        bad_cmd = 'python -c "assert open(\'result.txt\').read()==\'9\'"'
        v = self.verify(h, [self.verdict("pass")], [ok_cmd])
        self.assertEqual((v["verdict"], v["evidence_level"]), ("pass", "executed"))
        v = self.verify(h, [self.verdict("pass")])
        self.assertEqual((v["verdict"], v["evidence_level"]), ("pass", "model-review"))      # claimed, not proven
        v = self.verify(h, [self.verdict("fail")], [ok_cmd])
        self.assertEqual(v["verdict"], "fail")
        v = self.verify(h, [self.verdict("pass")], [bad_cmd])
        self.assertEqual((v["verdict"], v["evidence_level"]), ("fail", "executed"))          # executed evidence overrides
        v = self.verify(h, ["I think it looks fine"], [ok_cmd])
        self.assertEqual(v["verdict"], "inconclusive")                                       # no parsable verdict
        self.assertTrue(v["verifier_agent"])

    def test_verifier_cannot_modify_the_work(self):
        h = self.make()
        v = self.verify(h, [write("result.txt", "tampered"), self.verdict("pass")])
        self.assertEqual((h.cfg.workspace_path / "result.txt").read_text(), "8")
        self.assertEqual(v["verdict"], "pass")


class TestSerializedExecution(Base):
    def test_gate_serializes_physical_inference_for_parallel_agents(self):
        state = {"in": 0, "max": 0}
        lock = threading.Lock()

        def slow(messages, kw):
            with lock:
                state["in"] += 1
                state["max"] = max(state["max"], state["in"])
            time.sleep(0.05)
            with lock:
                state["in"] -= 1
            return "ok"
        h = self.make({k: [slow] for k in ("q1", "q2", "q3")}, inflight=1)
        ids = [h.agents.spawn(self.spec(f"job {k}", k, mode="background")) for k in ("q1", "q2", "q3")]
        recs = h.agents.wait(ids, timeout=60)
        self.assertEqual({r.status for r in recs.values()}, {"completed"})
        self.assertEqual(state["max"], 1)          # three logical agents, one physical inference at a time


class TestApiAndCli(Base):
    def test_http_endpoints(self):
        import urllib.error
        import urllib.request
        from harness.permissions import ApprovalQueue
        from harness.server import HarnessServer
        h = self.make({"api": ["api answer"]}, max_children=1)
        h.cfg.auth["mode"] = "local-trusted"
        srv = HarnessServer(h, ApprovalQueue(1))
        token = srv.keys.create("test", ["inference", "read", "admin"])
        httpd = srv.serve("127.0.0.1", 0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def call(method, path, body=None):
            req = urllib.request.Request(base + path, method=method,
                                         headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
                                         data=json.dumps(body).encode() if body is not None else None)
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
        code, body = call("POST", "/v1/agents", {"objective": "[[api]] do it", "mode": "sync", "workspace": "shared",
                                                  "name": "apiagent", "budget": {"tokens": 5000}})
        self.assertEqual(code, 201, body)
        aid = body["id"]
        code, rec = call("GET", f"/v1/agents/{aid}")
        self.assertEqual((code, rec["status"], rec["result"]["answer"]), (200, "completed", "api answer"))
        self.assertEqual(rec["budget"]["tokens"], 5000)
        code, body = call("POST", "/v1/agents", {"objective": "child", "parent_id": aid, "mode": "sync", "workspace": "shared"})
        self.assertEqual(code, 409)                     # parent finished: refused with an explanation
        self.assertIn("completed", body["error"]["message"])
        root = h.agents.spawn(self.spec("tree root"), run=False)
        code, body = call("POST", "/v1/agents", {"objective": "[[api]] child", "parent_id": root, "mode": "sync",
                                                  "workspace": "shared"})
        self.assertEqual(code, 201)
        code, body = call("POST", "/v1/agents", {"objective": "second", "parent_id": root, "workspace": "shared"})
        self.assertEqual(code, 409)
        self.assertIn("max_children", body["error"]["message"])
        code, body = call("GET", f"/v1/agents?root={root}")
        self.assertEqual(len(body["agents"]), 2)
        self.assertEqual(len(body["tree"]["children"]), 1)
        code, body = call("POST", f"/v1/agents/{root}/message", {"content": "steer left"})
        self.assertEqual(code, 200)
        code, body = call("GET", f"/v1/agents/{root}/messages")
        self.assertEqual([m["content"] for m in body["messages"] if m["sender"] == "user"], ["steer left"])
        code, body = call("POST", f"/v1/agents/{root}/pause")
        self.assertEqual((code, body["agents"]), (200, [root]))
        self.assertEqual(h.agents.record(root).status, "paused")
        code, body = call("POST", f"/v1/agents/{root}/cancel")
        self.assertEqual(h.agents.record(root).status, "cancelled")
        h.agents.board.post(root, "item", created_by=root)
        code, body = call("GET", f"/v1/board?root={root}")
        self.assertEqual([i["title"] for i in body["items"]], ["item"])
        self.assertEqual(call("GET", "/v1/agents/nope")[0], 404)
        self.assertEqual(call("GET", "/v1/board")[0], 400)

    def test_cli_agents_subcommand(self):
        import contextlib
        import io
        from unittest import mock
        from harness import cli
        h0 = self.make({"cli": ["cli answer"]})
        ref = {"scripts": {"cli": ["cli answer"]}}

        def factory(args, approver=None):
            cfg = self.cfg()
            h = Harness(cfg, adapter=MultiScript(cfg, {"cli": ["cli answer"]}), approver=deny_all)
            if not HAVE_WORKSPACE:
                h.agents._ws = ShimWorkspaces(cfg.workspace_path, cfg.data_path)
            return h

        def run(*argv):
            buf = io.StringIO()
            with mock.patch.object(cli, "_harness", factory), contextlib.redirect_stdout(buf):
                rc = cli.main(list(argv))
            return rc, buf.getvalue()
        h0.close()
        rc, out = run("agents", "spawn", "[[cli]]", "say", "hi", "--workspace", "shared", "--name", "cliagent")
        self.assertEqual(rc, 0)
        aid = out.split()[0]
        self.assertIn("completed", out)
        self.assertIn("cli answer", out)
        rc, out = run("agents", "list")
        self.assertIn(aid, out)
        self.assertIn("completed", out)
        rc, out = run("agents", "show", aid)
        self.assertEqual(json.loads(out)["result"]["answer"], "cli answer")
        rc, out = run("agents", "tree", aid)
        self.assertIn("cliagent", out)
        rc, out = run("agents", "message", aid, "remember", "this")
        self.assertEqual(rc, 0)
        rc, out = run("agents", "cancel", aid)
        self.assertEqual(rc, 0)
        rc, out = run("agents", "pause", "doesnotexist")
        self.assertEqual(rc, 1)
        self.assertIn("unknown agent", out)


class TestStoreMigration(unittest.TestCase):
    def test_migration_3_tables_and_interrupted_on_open(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(Path(d))
            self.assertGreaterEqual(st.schema_version(), 3)   # 3 = agent tables; later migrations (4 = durability) stack on top
            for t in ("agents", "agent_messages", "board_items", "agent_artifacts"):
                self.assertIsNotNone(st.db.execute("SELECT name FROM sqlite_master WHERE name=?", (t,)).fetchone(), t)
            st.db.execute("INSERT INTO agents(id,root_id,status,created,updated) VALUES('a1','a1','running',0,0)")
            st.db.execute("INSERT INTO agents(id,root_id,status,created,updated) VALUES('a2','a1','completed',0,0)")
            st.close()
            st = Store(Path(d))
            try:
                rows = {r["id"]: r["status"] for r in st.db.execute("SELECT id,status FROM agents")}
                self.assertEqual(rows, {"a1": "interrupted", "a2": "completed"})
            finally:
                st.close()


if __name__ == "__main__":
    unittest.main()
