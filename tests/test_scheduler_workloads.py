import threading
import time
import unittest
from types import SimpleNamespace

from harness.scheduler import InferenceGate, ToolGate, tool_resource_class


class SchedulerWorkloadTests(unittest.TestCase):
    def test_load_cost_affinity_is_bounded_by_priority_and_age(self):
        gate = InferenceGate({"max_model_affinity_wait_s": 2, "model_load_cost_s": {"large": 8}}, "ollama")
        gate.observe_model("primary","small",SimpleNamespace(native_metrics={"load_duration_s": 3.2}))
        gate.waiters = [(0,1),(0,2)]
        gate.meta = {(0,1):{"since":time.monotonic(),"engine":"primary","model":"large"},
                     (0,2):{"since":time.monotonic(),"engine":"primary","model":"small"}}
        self.assertEqual(gate._next_ticket(),(0,2))
        gate.meta[(0,1)]["since"] -= 3
        self.assertEqual(gate._next_ticket(),(0,1))
        self.assertEqual(gate.model_costs[("primary","small")],3.2)

    def test_cpu_and_accelerator_slots_are_independent(self):
        gate = ToolGate({"max_cpu_tools":1,"max_accelerator_tools":1})
        self.assertEqual(tool_resource_class("transcribe",{"device":"cpu"}),"cpu")
        self.assertEqual(tool_resource_class("transcribe",{}),"accelerator")
        self.assertEqual(tool_resource_class("web_fetch",{}),"io")
        with gate.acquire("cpu",None):
            with gate.acquire("accelerator",None):
                self.assertEqual(gate.to_dict()["cpu"]["active"],1)
                self.assertEqual(gate.to_dict()["accelerator"]["active"],1)
        self.assertEqual(gate.to_dict()["cpu"]["active"],0)
        cancel = threading.Event();cancel.set()
        with self.assertRaisesRegex(Exception,"cancelled"):
            with gate.acquire("cpu",cancel):
                self.fail("cancelled tool should not run")
