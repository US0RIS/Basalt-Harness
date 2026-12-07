import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from harness.budget import AdaptiveBudget
from harness.budget_control import apply_pending, status, update
from harness.server import route_scope
from harness.store import Store


class BudgetControlTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store=Store(Path(tmp.name))
        self.addCleanup(self.store.close)
        self.b=AdaptiveBudget("balanced",.5)
        self.t=self.store.create_task(self.store.new_session(),"objective","agentic",self.b.to_dict())
        self.h=SimpleNamespace(store=self.store,active_budgets={self.t:self.b},
                               cfg=SimpleNamespace(scheduling={}),_budget_overrides=lambda:{})
    def test_edit_is_revision_checked_and_applied_at_boundary(self):
        old=self.b.max_gen_tokens
        body={"expected_revision":0,"limits":{"max_generated_tokens":1000,"max_repairs":1},"reason":"reduce work"}
        c=update(self.h,self.t,body,"operator")
        self.assertEqual(c["revision"],1)
        self.assertEqual(self.b.max_gen_tokens,old)
        self.assertEqual(c["applied_revision"],0)
        with self.assertRaises(ValueError): update(self.h,self.t,body,"operator")
        apply_pending(self.h,self.t,self.b)
        self.assertEqual(self.b.max_gen_tokens,1000)
        self.assertEqual(self.b.max_repairs,1)
        self.b.reward_progress("new evidence")
        self.assertEqual(self.b.max_repairs,1)
        self.assertEqual(status(self.h,self.store.task(self.t))["applied_revision"],1)
        self.assertEqual(route_scope("POST",f"/v1/tasks/{self.t}/budget"),(True,"admin"))
    def test_cannot_raise_above_permitted_limit_or_change_policy(self):
        for limits in ({"max_generated_tokens":10**8},{"tool_allowlist":["shell"]},{"max_iterations":True}):
            with self.assertRaises(ValueError):
                update(self.h,self.t,{"expected_revision":0,"limits":limits,"reason":"test"},"operator")
        self.assertEqual(self.b.control_revision,0)
    def test_restore_all_counters_and_limits_after_restart(self):
        self.b.iterations=3;self.b.tool_calls=2;self.b.gen_tokens=700;self.b.repairs=1
        self.b.start-=30
        update(self.h,self.t,{"expected_revision":0,"limits":{"max_tool_calls":4,"max_repairs":1,"wall_s":60},"reason":"limit"},"operator")
        apply_pending(self.h,self.t,self.b)
        snap=self.b.to_dict()
        restored=AdaptiveBudget.restore("balanced",snap)
        self.assertEqual(restored.max_tool_calls,4)
        self.assertEqual(restored.max_repairs,1)
        self.assertEqual(restored.tool_calls,2)
        self.assertEqual(restored.gen_tokens,700)
        self.assertEqual(restored.wall_s,60)
        self.assertGreaterEqual(time.monotonic()-restored.start,29)
        self.assertEqual(restored.control_revision,1)
        self.assertEqual(restored.repair_cap,1)
    def test_newly_stricter_config_is_a_ceiling(self):
        r=AdaptiveBudget.restore("balanced",self.b.to_dict(),{"iterations":2,"gen_tokens":500})
        self.assertEqual(r.max_iterations,2)
        self.assertEqual(r.max_gen_tokens,500)
