"""Regression evidence for required items, recovery integrity and dependency-aware compaction."""
import tempfile
import unittest
from pathlib import Path

from harness.compaction import Compactor, recover_span, sha256_text
from harness.config import Config
from harness.context import Item, TokenCounter
from harness.state import TaskLedger, TaskState
from harness.store import Store
from tests.fakes import ScriptedAdapter


class CompactionIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name))
        self.addCleanup(self.store.close)
        self.sid = self.store.new_session()
        self.tid = self.store.create_task(self.sid, "preserve context", "agentic", {})
        self.ledger = TaskLedger()
        self.comp = Compactor(self.store, TokenCounter(ScriptedAdapter(Config())), protect_tail=0)

    @staticmethod
    def item(id_, text, kind="loop", required=False, **kw):
        return Item(id_, kind, {"role": "user", "content": text, **kw}, required=required)

    def test_duplicate_spans_have_independent_exact_recovery_and_sticky_rendering(self):
        text = "same evidence " * 300
        items = [self.item(f"obs-{i}", text) for i in range(3)]
        info = {"spans": []}
        out = self.comp._level(self.tid, items, self.ledger, 1, 10, info)
        self.assertEqual(len(set(info["spans"])), 3)
        for handle in info["spans"]:
            self.assertEqual(recover_span(self.store, handle, self.tid), (text, sha256_text(text), True))
        self.assertEqual([x.message for x in out], [x.message for x in self.comp._reapply(items, self.ledger)])
        self.assertEqual(len(self.comp.references("review obs-1", self.ledger)), 1)

    def test_required_items_and_distinct_images_never_deduplicated(self):
        text = "must keep this text " * 500
        items = [self.item("keep1", text, required=True), self.item("keep2", text, required=True),
                 self.item("img1", text, image_refs=["one"]), self.item("img2", text, image_refs=["two"])]
        out = self.comp._dedup(self.tid, items, self.ledger, {"spans": []})
        self.assertEqual(out, items)
        for level in (1, 2, 3, 4):
            out = self.comp._level(self.tid, out, self.ledger, level, 1, {"spans": []})
            self.assertEqual(out[:2], items[:2])

    def test_tampered_recovery_never_enters_model_context(self):
        text = "original evidence " * 100
        item = self.item("obs-1", text)
        handle, _ = self.comp._archive(self.tid, item, text, 1, self.ledger)
        stub = self.comp._stub(item, text, handle, sha256_text(text), 1)
        Path(self.store.artifact(handle)["path"]).write_text("tampered marker", encoding="utf-8")
        self.comp.note_output(self.tid, "review obs-1", self.ledger)
        out = self.comp._recovery_items(self.tid, [stub], self.ledger, self.sid)
        self.assertEqual(out, [stub])
        self.assertTrue(any(e["kind"] == "context_recovery_rejected" for e in self.store.events_since(0, self.tid)))
        other = self.store.create_task(self.sid, "other", "agentic", {})
        with self.assertRaises(KeyError):
            recover_span(self.store, handle, other)

    def test_transitive_dependencies_protected_during_relevance_pruning(self):
        items = [self.item("doc-1", "see doc-2 " + "one " * 140, "evidence"),
                 self.item("doc-2", "two " * 140, "evidence"),
                 self.item("noise", "unrelated " * 60, "evidence"),
                 self.item("tail1", "recent"), self.item("tail2", "recent"),
                 self.item("request", "use doc-1", "request", required=True)]
        info = {"spans": []}
        out = self.comp._prune_irrelevant(self.tid, items, self.ledger, 1, info)
        self.assertEqual(out[:2], items[:2])
        self.assertIn("[[omitted", out[2].message["content"])
        self.assertEqual(len(info["spans"]), 1)

    def test_level_three_summary_is_recoverable_by_original_id(self):
        items = [self.item(f"obs-{i}", f"record {i} " * 80) for i in range(5)]
        self.comp.summarize = lambda body: "earlier records summarized"
        info = {"spans": []}
        out = self.comp._level(self.tid, items, self.ledger, 3, 1, info)
        self.assertEqual(out[0].kind, "summary")
        h = info["spans"][0]
        recovered, sha, ok = recover_span(self.store, h, self.tid)
        self.assertTrue(ok)
        self.assertEqual(sha, self.ledger.spans[h]["sha"])
        self.assertIn(items[0].message["content"], recovered)
        self.assertEqual(self.comp.note_output(self.tid, "look at obs-0", self.ledger), [h])
        out = self.comp._recovery_items(self.tid, out, self.ledger, self.sid)
        self.assertTrue(any(x.id == f"recovered-{h}" for x in out))

    def test_security_constraints_preserved_in_ledger_roundtrip(self):
        s = TaskState(self.tid, self.sid, "objective", "tools", "balanced", contract={
            "hard_constraints": ["Never access credentials", "Produce exactly 4 results"],
            "security": ["Read-only network"]})
        self.ledger.sync(s)
        r = TaskLedger(self.ledger.to_dict())
        self.assertEqual(r.data["security"], ["Never access credentials", "Read-only network"])
        self.assertEqual(r.render(), self.ledger.render())
