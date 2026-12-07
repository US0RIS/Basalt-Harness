"""Exact code-change evidence survives checkpoints and file rollback."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from harness.state import TaskLedger, TaskState
from harness.store import Store, sha256
from harness.tools import ToolContext, t_apply_patch, t_artifact_read, t_fs_read, t_fs_write, t_rollback_file


class CodeChangeLedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.ws = root / "ws"
        self.ws.mkdir()
        self.store = Store(root / "data")
        self.addCleanup(self.store.close)
        sid = self.store.new_session()
        tid = self.store.create_task(sid, "edit files", "agentic", {})
        self.state = TaskState(tid, sid, "edit files", "software", "balanced")
        self.ctx = ToolContext(self.ws, self.store.dir, self.store, tid, sid, 10, svc=SimpleNamespace(state=self.state))

    def test_exact_diff_and_rollback_in_ledger(self):
        old = "before\n" * 2000
        new = "after\n" * 2000
        (self.ws / "a.txt").write_bytes(old.encode())
        self.assertIn(t_fs_read(self.ctx, {"path": "a.txt"}).status, ("ok", "partial"))
        result = t_fs_write(self.ctx, {"path": "a.txt", "content": new, "mode": "overwrite"})
        self.assertEqual(result.status, "ok")
        self.assertIn("diff truncated", result.output)
        change = self.state.code_changes[0]
        self.assertEqual(change["before_sha256"], sha256(old))
        self.assertEqual(change["after_sha256"], sha256(new))
        diff = "".join(Path(self.store.artifact(a)["path"]).read_text(encoding="utf-8") for a in change["diff_artifacts"])
        self.assertEqual(sha256(diff), change["diff_sha256"])
        self.assertGreater(len(diff), 6000)
        self.assertEqual(t_artifact_read(self.ctx, {"id": change["diff_artifacts"][0], "limit": 100_000}).status, "ok")
        self.assertEqual(t_rollback_file(self.ctx, {"path": "a.txt"}).status, "ok")
        self.assertEqual((self.ws / "a.txt").read_bytes(), old.encode())
        self.assertEqual(self.state.code_changes[-1]["after_sha256"], sha256(old))
        ledger = TaskLedger().sync(self.state)
        self.state.ledger = ledger.to_dict()
        restored = TaskState.from_dict(json.loads(json.dumps(self.state.to_dict())))
        self.assertEqual(restored.code_changes, self.state.code_changes)
        self.assertEqual(TaskLedger(restored.ledger).render(), ledger.render())
        self.assertIn("Code changes (exact diffs in artifacts)", ledger.render())

    def test_failed_multi_file_patch_rolls_back_state_and_workspace(self):
        from harness import tools
        for name in ("a.txt", "b.txt"):
            (self.ws / name).write_bytes(b"old\n")
            t_fs_read(self.ctx, {"path": name})
        original = tools._write_file
        def flaky(ctx, p, new, mode, old):
            if p.name == "b.txt":
                raise OSError("simulated replacement failure")
            return original(ctx, p, new, mode, old)
        diff = "".join(f"--- a/{n}\n+++ b/{n}\n@@ -1 +1 @@\n-old\n+new\n" for n in ("a.txt", "b.txt"))
        with patch.object(tools, "_write_file", side_effect=flaky):
            result = t_apply_patch(self.ctx, {"patch": diff})
        self.assertEqual(result.status, "error")
        self.assertEqual(self.state.code_changes, [])
        self.assertEqual(self.state.written_files, {})
        self.assertEqual((self.ws / "a.txt").read_bytes(), b"old\n")
        self.assertEqual((self.ws / "b.txt").read_bytes(), b"old\n")
