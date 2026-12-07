import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness.sandbox import ExecSpec, NativeProvider, SandboxManager, UnavailableProvider


class ExplicitProviderTests(unittest.TestCase):
    def test_missing_pinned_provider_never_executes_native_even_if_weak_execution_approved(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            workspace = root / "workspace"
            workspace.mkdir()
            manager = SandboxManager(root, {"provider": "docker"})
            with patch.dict(SandboxManager.CLASSES, {"docker": lambda *a: UnavailableProvider(*a, "docker", "missing daemon")}):
                with patch.object(NativeProvider, "run", side_effect=AssertionError("native fallback")):
                    self.assertEqual(manager.detect().name, "docker")
                    spec = ExecSpec("python", "print('not executed')", root / "run", workspace)
                    result = manager.run(spec, authorized_weak=True)
                    self.assertEqual(result.status, "sandbox_error")
                    self.assertIn("missing daemon", result.stderr)
                    self.assertEqual(manager.detect().run(spec).status, "sandbox_error")

    def test_auto_can_still_choose_native_but_must_be_authorized(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            manager = SandboxManager(root, {"provider": "auto"})
            with patch.object(SandboxManager, "ORDER", ["native"]):
                spec = ExecSpec("python", "print('not executed')", root / "run", root)
                self.assertEqual(manager.detect().name, "native")
                self.assertEqual(manager.run(spec).status, "sandbox_error")
