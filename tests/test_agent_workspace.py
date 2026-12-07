import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from harness.agents.workspace import AgentWorkspaces, WorkspaceError, _merge_python, resolve_in

HAVE_GIT = shutil.which("git") is not None
BASE_TXT = "".join(f"line{i}\n" for i in range(1, 11))


def _git(cwd, *a):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=cwd, check=True,
                   capture_output=True)


class _Mixin:
    use_git_repo = False

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.base = self.tmp / "proj"
        self.base.mkdir()
        self.data = self.tmp / "data"
        (self.base / "a.txt").write_text(BASE_TXT, newline="")
        (self.base / "b.txt").write_text("bee\n", newline="")
        (self.base / "sub").mkdir()
        (self.base / "sub" / "c.txt").write_text("cee\n", newline="")
        if self.use_git_repo:
            _git(self.base, "init", "-q")
            _git(self.base, "add", "-A")
            _git(self.base, "commit", "-q", "-m", "init")
        self.ws = AgentWorkspaces(self.base, self.data)

    def tearDown(self):
        for a in list(self.ws.list()):
            try:
                self.ws.discard(a["agent_id"])
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def w(self, h, rel, text):
        p = h.path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, newline="")

    def r(self, root, rel):
        return (Path(root) / rel).read_text()

    # --- tests
    def test_kind_and_changes(self):
        h = self.ws.create("a1")
        self.assertEqual(h.kind, "git" if self.use_git_repo else "copy")
        self.assertNotEqual(h.path, self.base)
        self.assertEqual(self.ws.changes("a1"), [])
        self.w(h, "a.txt", "x\n")
        self.w(h, "new.txt", "n\n")
        (h.path / "b.txt").unlink()
        st = {c["path"]: c["status"] for c in self.ws.changes("a1")}
        self.assertEqual(st, {"a.txt": "modified", "new.txt": "added", "b.txt": "deleted"})

    def test_shared_is_base(self):
        h = self.ws.create("s1", "shared")
        self.assertEqual(h.path, self.base)
        self.assertEqual(self.ws.integrate("s1")["ok"], True)

    def test_uncommitted_base_state_included_and_user_repo_untouched(self):
        self.w(type("H", (), {"path": self.base}), "a.txt", "dirty\n")
        self.w(type("H", (), {"path": self.base}), "untracked.txt", "u\n")
        h = self.ws.create("a1")
        self.assertEqual(self.r(h.path, "a.txt"), "dirty\n")
        self.assertEqual(self.r(h.path, "untracked.txt"), "u\n")
        self.assertEqual(self.ws.changes("a1"), [])
        if self.use_git_repo:
            out = subprocess.run(["git", "status", "--porcelain"], cwd=self.base, capture_output=True, text=True).stdout
            self.assertNotIn("A ", out)  # nothing staged

    def test_different_files_both_integrate(self):
        h1, h2 = self.ws.create("a1"), self.ws.create("a2")
        self.w(h1, "b.txt", "one\n")
        self.w(h2, "sub/c.txt", "two\n")
        self.w(h2, "added.txt", "add\n")
        r1, r2 = self.ws.integrate("a1"), self.ws.integrate("a2")
        self.assertTrue(r1["ok"] and r2["ok"])
        self.assertEqual(self.r(self.base, "b.txt"), "one\n")
        self.assertEqual(self.r(self.base, "sub/c.txt"), "two\n")
        self.assertEqual(self.r(self.base, "added.txt"), "add\n")
        e = r1["applied"][0]
        self.assertEqual(e["source_agent"], "a1")
        self.assertNotEqual(e["before_sha"], e["after_sha"])

    def test_same_lines_conflict_target_untouched(self):
        h1, h2 = self.ws.create("a1"), self.ws.create("a2")
        self.w(h1, "a.txt", BASE_TXT.replace("line3\n", "ONE\n"))
        self.w(h2, "a.txt", BASE_TXT.replace("line3\n", "TWO\n"))
        self.assertTrue(self.ws.integrate("a1")["ok"])
        before = self.r(self.base, "a.txt")
        res = self.ws.integrate("a2")
        self.assertFalse(res["ok"])
        self.assertEqual(res["conflicts"][0]["path"], "a.txt")
        self.assertEqual(self.r(self.base, "a.txt"), before)
        c = self.ws.conflicts(["a1", "a2"])
        self.assertEqual(c["overlap"][0]["path"], "a.txt")
        self.assertEqual({t["agent_id"] for t in c["target_changed"]}, {"a1", "a2"})

    def test_conflicting_file_not_written_but_others_applied(self):
        h1, h2 = self.ws.create("a1"), self.ws.create("a2")
        self.w(h1, "a.txt", BASE_TXT.replace("line3\n", "ONE\n"))
        self.ws.integrate("a1")
        self.w(h2, "a.txt", BASE_TXT.replace("line3\n", "TWO\n"))
        self.w(h2, "b.txt", "bb\n")
        res = self.ws.integrate("a2")
        self.assertEqual([c["path"] for c in res["conflicts"]], ["a.txt"])
        self.assertEqual(self.r(self.base, "b.txt"), "bb\n")

    def test_same_file_different_regions_merges(self):
        h1, h2 = self.ws.create("a1"), self.ws.create("a2")
        self.w(h1, "a.txt", BASE_TXT.replace("line2\n", "ONE\n"))
        self.w(h2, "a.txt", BASE_TXT.replace("line9\n", "TWO\n"))
        self.assertTrue(self.ws.integrate("a1")["ok"])
        res = self.ws.integrate("a2")
        self.assertTrue(res["ok"])
        self.assertEqual(res["merged"], ["a.txt"])
        self.assertEqual(self.r(self.base, "a.txt"), BASE_TXT.replace("line2\n", "ONE\n").replace("line9\n", "TWO\n"))

    def test_crlf_preserved(self):
        (self.base / "crlf.txt").write_bytes(b"a\r\nb\r\nc\r\nd\r\ne\r\nf\r\ng\r\n")
        h1, h2 = self.ws.create("a1"), self.ws.create("a2")
        (h1.path / "crlf.txt").write_bytes(b"A\r\nb\r\nc\r\nd\r\ne\r\nf\r\ng\r\n")
        (h2.path / "crlf.txt").write_bytes(b"a\r\nb\r\nc\r\nd\r\ne\r\nf\r\nG\r\n")
        self.ws.integrate("a1")
        self.assertTrue(self.ws.integrate("a2")["ok"])
        self.assertEqual((self.base / "crlf.txt").read_bytes(), b"A\r\nb\r\nc\r\nd\r\ne\r\nf\r\nG\r\n")

    def test_delete_vs_modify(self):
        h1, h2 = self.ws.create("a1"), self.ws.create("a2")
        (h1.path / "b.txt").unlink()
        self.w(h2, "b.txt", "changed\n")
        self.assertTrue(self.ws.integrate("a1")["ok"])
        self.assertFalse((self.base / "b.txt").exists())
        res = self.ws.integrate("a2")
        self.assertFalse(res["ok"])
        self.assertIn("deleted in target", res["conflicts"][0]["reason"])
        self.assertFalse((self.base / "b.txt").exists())

    def test_modify_vs_delete(self):
        h1, h2 = self.ws.create("a1"), self.ws.create("a2")
        self.w(h1, "b.txt", "changed\n")
        (h2.path / "b.txt").unlink()
        self.ws.integrate("a1")
        res = self.ws.integrate("a2")
        self.assertFalse(res["ok"])
        self.assertEqual(self.r(self.base, "b.txt"), "changed\n")

    def test_target_changed_since_baseline(self):
        h = self.ws.create("a1")
        self.w(h, "a.txt", BASE_TXT.replace("line3\n", "AGENT\n"))
        self.w(type("H", (), {"path": self.base}), "a.txt", BASE_TXT.replace("line3\n", "USER\n"))
        c = self.ws.conflicts(["a1"])
        self.assertEqual([t["path"] for t in c["target_changed"]], ["a.txt"])
        res = self.ws.integrate("a1")
        self.assertFalse(res["ok"])
        self.assertIn("USER", self.r(self.base, "a.txt"))

    def test_both_add_same_content_ok_different_conflicts(self):
        h1, h2 = self.ws.create("a1"), self.ws.create("a2")
        self.w(h1, "n.txt", "same\n")
        self.w(h2, "n.txt", "same\n")
        self.ws.integrate("a1")
        self.assertTrue(self.ws.integrate("a2")["ok"])
        h3 = self.ws.create("a3")
        self.w(h3, "n.txt", "other\n")
        self.w(type("H", (), {"path": self.base}), "n.txt", "mine\n")
        self.assertFalse(self.ws.integrate("a3")["ok"])

    def test_children_branch_from_parent_and_integrate_into_parent(self):
        p = self.ws.create("p")
        self.w(p, "a.txt", "parent edit\n")
        c = self.ws.create("c", parent_agent_id="p")
        self.assertEqual(self.r(c.path, "a.txt"), "parent edit\n")
        self.w(c, "child.txt", "kid\n")
        res = self.ws.integrate("c")
        self.assertTrue(res["ok"])
        self.assertEqual(self.r(p.path, "child.txt"), "kid\n")
        self.assertFalse((self.base / "child.txt").exists())
        self.assertEqual(self.ws.integrate("p")["ok"], True)
        self.assertEqual(self.r(self.base, "child.txt"), "kid\n")

    def test_ignored_dirs_and_caps(self):
        (self.base / "node_modules").mkdir()
        (self.base / "node_modules" / "x.js").write_text("x")
        h = self.ws.create("a1")
        self.assertFalse((h.path / "node_modules").exists())
        small = AgentWorkspaces(self.base, self.tmp / "d2", max_files=2)
        with self.assertRaises(WorkspaceError) as cm:
            small.create("z")
        self.assertIn("file-count", str(cm.exception))
        self.assertEqual(small.list(), [])
        small2 = AgentWorkspaces(self.base, self.tmp / "d3", max_bytes=3)
        with self.assertRaises(WorkspaceError):
            small2.create("z")

    def test_discard(self):
        h = self.ws.create("a1")
        self.ws.discard("a1")
        self.assertFalse(h.path.exists())
        self.assertEqual(self.ws.list(), [])
        if self.use_git_repo:
            out = subprocess.run(["git", "branch", "--list", "agent/a1"], cwd=self.base, capture_output=True, text=True).stdout
            self.assertEqual(out.strip(), "")

    def test_path_traversal_rejected(self):
        for bad in ("../x", "a/../../x", "/etc/passwd", "", "a//b", "..\\x"):
            with self.assertRaises(WorkspaceError):
                resolve_in(self.base, bad)
        with self.assertRaises(WorkspaceError):
            self.ws.create("../evil")
        with self.assertRaises(WorkspaceError):
            self.ws.changes("nope")

    def test_symlink_escape_rejected(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        h = self.ws.create("a1")
        self.w(h, "link/x.txt", "pwn\n")
        shutil.move(str(h.path / "link"), str(self.tmp / "moved"))
        try:
            os.symlink(outside, self.base / "link", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        self.w(h, "link/x.txt", "pwn\n")
        res = self.ws.integrate("a1")
        self.assertFalse(res["ok"])
        self.assertIn("unsafe path", res["conflicts"][0]["reason"])
        self.assertEqual(list(outside.iterdir()), [])
        with self.assertRaises(WorkspaceError):
            resolve_in(self.base, "link/x.txt")

    def test_symlink_in_agent_workspace_not_followed(self):
        secret = self.tmp / "secret.txt"
        secret.write_text("s")
        h = self.ws.create("a1")
        try:
            os.symlink(secret, h.path / "leak.txt")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        self.assertEqual(self.ws.changes("a1"), [])
        self.assertTrue(self.ws.integrate("a1")["ok"])
        self.assertFalse((self.base / "leak.txt").exists())


class CopyModeTests(_Mixin, unittest.TestCase):
    use_git_repo = False


@unittest.skipUnless(HAVE_GIT, "git not available")
class GitModeTests(_Mixin, unittest.TestCase):
    use_git_repo = True

    def test_worktree_and_branch_exist(self):
        h = self.ws.create("a1")
        self.assertTrue((h.path / ".git").exists())
        out = subprocess.run(["git", "branch", "--list", "agent/a1"], cwd=self.base, capture_output=True, text=True).stdout
        self.assertIn("agent/a1", out)
        self.assertEqual(subprocess.run(["git", "branch", "--show-current"], cwd=self.base,
                                        capture_output=True, text=True).stdout.strip() in ("master", "main"), True)


class PythonMergeTests(unittest.TestCase):
    def test_clean_and_conflict(self):
        b = BASE_TXT.encode()
        o = b.replace(b"line2\n", b"O\n")
        t = b.replace(b"line8\n", b"T\n")
        m, bad = _merge_python(b, o, t)
        self.assertFalse(bad)
        self.assertEqual(m, b.replace(b"line2\n", b"O\n").replace(b"line8\n", b"T\n"))
        _, bad = _merge_python(b, o, b.replace(b"line2\n", b"X\n"))
        self.assertTrue(bad)
        m, bad = _merge_python(b, o, o)
        self.assertFalse(bad)
        self.assertEqual(m, o)

    def test_non_git_integration_uses_python_merge(self):
        tmp = Path(tempfile.mkdtemp()).resolve()
        try:
            base = tmp / "p"
            base.mkdir()
            (base / "f.txt").write_text(BASE_TXT, newline="")
            ws = AgentWorkspaces(base, tmp / "d", use_git=False)
            h1, h2 = ws.create("a"), ws.create("b")
            (h1.path / "f.txt").write_text(BASE_TXT.replace("line1\n", "X\n"), newline="")
            (h2.path / "f.txt").write_text(BASE_TXT.replace("line10\n", "Y\n"), newline="")
            self.assertTrue(ws.integrate("a")["ok"])
            self.assertTrue(ws.integrate("b")["ok"])
            self.assertEqual((base / "f.txt").read_text(), BASE_TXT.replace("line1\n", "X\n").replace("line10\n", "Y\n"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
