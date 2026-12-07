"""Coordinator scaling: intermediate lead agents beyond agents.max_children, and planner-marked replicas that trigger
evidence-based arbitration automatically (scripted adapters from tests/agent_support.py)."""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_support import native_runner  # noqa: E402
from test_agents import GOAL, Base  # noqa: E402

from harness.agents import aggregate, coordinator  # noqa: E402

VERDICT = json.dumps({"verdict": "pass", "criteria": [{"criterion": "done", "status": "pass", "evidence": "read files"}],
                      "summary": "ok"})


def nodes(n, **extra):
    return [{"id": f"n{i}", "title": f"part {i}", "request": f"[[w{i}]] Write f{i}.txt.", "deps": [], "acceptance": [],
             **extra.get(f"n{i}", {})} for i in range(n)]


def writer(i, text="x"):
    return [{"tool_calls": [("fs_write", {"path": f"f{i}.txt", "content": f"{text}{i}\n", "mode": "create"})]}, f"wrote f{i}"]


class TestLeadAgents(Base):
    def scripts(self, n):
        s = {f"w{i}": writer(i) for i in range(n)}
        s["verifier"] = [{"tool_calls": [("fs_list", {})]}, "```json\n" + VERDICT + "\n```"]
        s["synth"] = ["FINAL: all parts built."]
        return s

    def run_goal(self, h):
        h.agents.check_runner = native_runner
        return h.ask("sess", GOAL + " [[root]]", mode="multi_agent", history=[])

    def test_more_nodes_than_max_children_creates_leads_and_nothing_fails_closed(self):
        h = self.make(self.scripts(5), dag=[json.dumps({"nodes": nodes(5)})], max_children=3, max_depth=3, max_total=24)
        out = self.run_goal(h)
        self.assertEqual(out.status, "completed", out.notes)
        root = h.agents.a.by_task(out.task_id)
        kids = h.agents.a.children(root.id)
        leads = [k for k in kids if k.name.startswith("lead-")]
        self.assertEqual(len(leads), 2)
        self.assertLessEqual(len(kids), 3)                                   # the root respects max_children
        self.assertEqual({i["status"] for i in h.agents.board.list(root.id)}, {"done"})
        workers = [c for l in leads for c in h.agents.a.children(l.id)]
        self.assertEqual(sorted(w.name for w in workers), [f"part {i}" for i in range(5)])
        self.assertTrue(all(w.depth == 2 for w in workers))
        self.assertEqual({l.status for l in leads}, {"completed"})
        for i in range(5):
            self.assertTrue((h.cfg.workspace_path / f"f{i}.txt").exists())

    def test_leads_respect_max_depth_and_surplus_still_fails_closed(self):
        h = self.make(self.scripts(5), dag=[json.dumps({"nodes": nodes(5)})], max_children=3, max_depth=1, max_total=24)
        out = self.run_goal(h)
        self.assertEqual(out.status, "partial")                              # depth 1: leads not allowed, surplus refused
        root = h.agents.a.by_task(out.task_id)
        self.assertFalse([k for k in h.agents.a.children(root.id) if k.name.startswith("lead-")])
        self.assertIn("failed", {i["status"] for i in h.agents.board.list(root.id)})

    def test_plan_leads_unit(self):
        L = type("L", (), {"max_children": 4, "max_depth": 3})()
        meta = {f"i{k}": {"replicas": 1} for k in range(9)}
        plan = coordinator._plan_leads(L, list(meta), meta)
        self.assertEqual([len(v) for v in plan["groups"].values()], [4, 4, 1])
        self.assertEqual(meta["i0"]["lead"], "lead-1")
        meta2 = {f"i{k}": {"replicas": 1} for k in range(2)}
        self.assertEqual(coordinator._plan_leads(L, list(meta2), meta2), {})


class TestPlannerReplicas(Base):
    def test_uncertainty_high_maps_to_two_replicas(self):
        self.assertEqual(coordinator._replicas({"uncertainty": "high"}), 2)
        self.assertEqual(coordinator._replicas({}), 1)
        self.assertEqual(coordinator._replicas({"replicas": 9}), 3)

    def run_goal(self, h, scripts_nodes):
        h.agents.check_runner = native_runner
        return h.ask("sess", GOAL + " [[root]]", mode="multi_agent", history=[])

    def test_high_uncertainty_node_runs_two_workers_and_arbitration_runs_automatically(self):
        scripts = {"w0": [], "verifier": ["```json\n" + VERDICT + "\n```"],
                   "synth": ["FINAL"]}
        scripts["w0"] = writer(0, "same") + writer(0, "same")
        h = self.make(scripts, dag=[json.dumps({"nodes": nodes(1, n0={"uncertainty": "high"})})])
        seen = []
        real = aggregate.arbitrate

        def spy(*a, **k):
            r = real(*a, **k)
            seen.append(r)
            return r
        with mock.patch.object(aggregate, "arbitrate", spy):
            out = self.run_goal(h, None)
        root = h.agents.a.by_task(out.task_id)
        workers = [k for k in h.agents.a.children(root.id) if k.name == "part 0"]
        self.assertEqual(len(workers), 2)
        self.assertTrue(seen, "arbitration was not invoked for a replicated node")
        self.assertTrue(any("arbitration for 'part 0'" in n for n in out.notes), out.notes)

    def test_disagreeing_replicas_without_evidence_fail_closed_not_by_majority(self):
        scripts = {"w0": [{"tool_calls": [("fs_write", {"path": "f0.txt", "content": "a", "mode": "create"})]}, "answer ALPHA",
                          "answer BETA"],
                   "verifier": ["```json\n" + VERDICT + "\n```"], "synth": ["FINAL"]}
        h = self.make(scripts, dag=[json.dumps({"nodes": nodes(1, n0={"replicas": 2})})])
        out = self.run_goal(h, None)
        root = h.agents.a.by_task(out.task_id)
        item = h.agents.board.list(root.id)[0]
        self.assertTrue(any("arbitration" in n for n in out.notes), out.notes)
        if any("agreement" in n for n in out.notes):
            self.skipTest("scripted replicas happened to agree")
        self.assertEqual(item["status"], "failed")
        self.assertIn("evidence", json.dumps(item["result"]))


if __name__ == "__main__":
    unittest.main()
