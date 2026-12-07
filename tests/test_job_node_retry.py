"""DAG dependency propagation and targeted retry preserve completed work."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from harness.config import Config
from harness.dashboard_api import task_detail
from harness.jobs import JobRunner
from harness.server import route_scope
from harness.store import Store


class JobNodeRetry(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name))
        self.addCleanup(store.close)
        self.h = SimpleNamespace(store=store, cfg=Config(), running={})
        self.jobs = JobRunner(self.h)
        self.jid = self.jobs.create_dag_job("finish all branches", [
            {"id": "a", "request": "source"}, {"id": "b", "request": "failed", "deps": ["a"]},
            {"id": "c", "request": "dependent", "deps": ["b"]}, {"id": "d", "request": "descendant", "deps": ["c"]},
            {"id": "e", "request": "independent"}], None)
        self.jobs._node(self.jid, "a", status="succeeded", result=json.dumps({"answer": "keep source"}), attempts=1)
        self.jobs._node(self.jid, "b", status="failed", attempts=2)
        self.jobs._node(self.jid, "e", status="succeeded", result=json.dumps({"answer": "keep independent"}), attempts=1)
        self.jobs._set(self.jid, status="failed")

    def test_transitive_blocking_and_retry_only_failed_branch(self):
        self.assertFalse(self.jobs.run_dag(self.jid, threading.Event(), None)["ok"])
        before = {n["node_id"]: n for n in self.jobs.job(self.jid)["nodes"]}
        self.assertEqual(before["c"]["status"], "blocked")
        self.assertEqual(before["d"]["status"], "blocked")
        self.assertTrue(self.jobs.retry_node(self.jid, "b"))
        after = {n["node_id"]: n for n in self.jobs.job(self.jid)["nodes"]}
        for k in "bcd":
            self.assertEqual(after[k]["status"], "pending")
            self.assertIsNone(after[k]["result"])
            self.assertEqual(after[k]["attempts"], 0)
        for k in "ae":
            self.assertEqual(after[k], before[k])
        self.assertEqual(self.jobs.job(self.jid)["status"], "queued")
        self.assertFalse(self.jobs.retry_node(self.jid, "b"))

    def test_retry_requires_terminal_unleased_job_and_failed_node(self):
        self.assertFalse(self.jobs.retry_node(self.jid, "a"))
        self.jobs._set(self.jid, lease_owner="another-worker")
        self.assertFalse(self.jobs.retry_node(self.jid, "b"))
        self.assertEqual(route_scope("POST", "/v1/jobs/abc/retry-node"), (True, "admin"))

    def test_task_detail_exposes_real_dependencies(self):
        store = self.h.store
        sid = store.new_session()
        a = store.create_task(sid, "source", "agentic", {}, job_id=self.jid)
        b = store.create_task(sid, "dependent", "agentic", {}, job_id=self.jid)
        self.jobs._node(self.jid, "a", task_id=a)
        self.jobs._node(self.jid, "b", task_id=b)
        detail = task_detail(SimpleNamespace(h=self.h), b)
        self.assertEqual(detail["dependencies"], [{"id": "a", "task_id": a, "title": "", "status": "succeeded"}])
