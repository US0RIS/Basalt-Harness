"""Regression tests for new runtime boundaries; no actual model or browser claimed."""
import base64
import tempfile
import unittest
from pathlib import Path
from harness.config import Config
from harness.adapters import make_adapter, OpenAICompatAdapter
from harness.evals import _function_cases, EvaluationUnavailable, _eval_provider
from harness.orchestrator import Harness
from harness.state import TaskState
from harness.store import Store
from harness.vision import screenshot_ref, hydrate
from tests.fakes import ScriptedAdapter

class V030(unittest.TestCase):
    def test_evaluation_never_executes_without_isolation(self):
        token = _eval_provider.set(None)
        try:
            with self.assertRaises(EvaluationUnavailable):
                _function_cases('```python\ndef f(x): return x\n```', 'f', [(1,1)])
        finally:
            _eval_provider.reset(token)

    def test_generated_verification_requires_strong(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Config(workspace=d+'/ws', data_dir=d+'/data', sandbox={'provider':'native'})
            h = Harness(cfg, adapter=ScriptedAdapter(cfg))
            try:
                result = h.engine(TaskState('task','session','test','verify_first','balanced')).execute('print(123)', 2)
                self.assertEqual(result.status, 'sandbox_error')
                self.assertEqual(result.stdout, '')
            finally:
                h.close()

    def test_screenshot_native_payload_and_tamper(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d))
            try:
                tid = store.create_task(store.new_session(), 'test', 'test', {})
                path = store.dir / 'artifacts' / 'shot-fixture.png'
                path.parent.mkdir(exist_ok=True)
                raw = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jVxkAAAAASUVORK5CYII=')
                path.write_bytes(raw)
                ref = screenshot_ref(store, tid, path)
                messages = [{'role':'user','content':'inspect','image_refs':[ref]}]
                hydrated = hydrate(store, tid, messages)
                adapter = OpenAICompatAdapter(Config(vision=True))
                result = adapter._convert(hydrated, False)
                self.assertEqual(result[0]['content'][1]['image_url']['url'], 'data:image/png;base64,'+base64.b64encode(raw).decode())
                with self.assertRaises(ValueError): hydrate(store, 'wrong-task', messages)
                path.write_bytes(raw+b'changed')
                with self.assertRaises(ValueError): hydrate(store, tid, messages)
            finally: store.close()

    def test_basalt_inventory(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); (root/'bin').mkdir(); (root/'bin'/'server.exe').touch(); (root/'sample.basalt').touch()
            adapter = make_adapter(Config(backend='basalt',basalt={'engine_dir':d,'models_dir':d}))
            self.assertEqual(adapter.name,'basalt')
            self.assertEqual(adapter.inventory()['model_packages'],[str(root/'sample.basalt')])
            self.assertFalse(adapter.inventory()['managed'])
