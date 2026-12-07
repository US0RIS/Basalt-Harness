import json
import unittest
from harness.search_reasoning import Node, explore
from harness.verification import base as vb
from tests.fakes import ScriptedAdapter
from tests.test_verification_v030 import OrchBase, EXACT49


class TestSearchTree(unittest.TestCase):
    def test_expands_ranked_parent_and_counts_duplicates(self):
        def report(version, fails):
            return vb.Report(version, checks=[vb.Check(str(i), vb.DET, 'fail') for i in range(fails)], status=vb.FAILED)
        root = Node('root', {'x': 0}, report(1, 4))
        proposals = iter([('a', {'x': 1}), ('b', {'x': 2}), ('dup', {'x': 2}), ('c', {'x': 3})])
        visited, events = [], []
        def propose(parent, variant):
            visited.append(parent.report.candidate_version)
            return next(proposals)
        def verify(answer, sol):
            return report(sol['x']+1, {1:3, 2:1, 3:0}[sol['x']]) if sol['x'] != 3 else vb.Report(4, status=vb.DETERMINISTIC)
        result = explore(root, propose, verify, lambda: True, events.append, max_branches=4)
        self.assertEqual(visited, [1, 1, 3, 3])
        self.assertEqual(result.depth, 2)
        self.assertEqual(result.report.status, vb.DETERMINISTIC)
        self.assertEqual(events[2]['status'], 'duplicate')


class TestSearchIntegration(OrchBase):
    def test_verified_branch_is_selected_without_new_tools(self):
        ad = ScriptedAdapter(self.cfg, plan=[json.dumps(EXACT49)], solve=[
            {'tool_calls': [('submit_solution', {'solution': {'answer': 48}})]}, 'The answer is 48.',
            json.dumps({'answer': 'The answer is 49.', 'solution': {'answer': 49}})])
        h = self.H(ad, trusted=True)
        out = h.ask(h.store.new_session(), '/mode verify_first /profile high Solve this puzzle by enumerating the search space: compute 7^222 modulo 1000.')
        self.assertEqual(out.verification_status, vb.DETERMINISTIC, out.render())
        self.assertEqual(out.metrics['allocation']['execution_mode'], 'search_based')
        self.assertIn('49', out.answer)
        self.assertIsNone(ad.calls[-1]['tools'])
        self.assertNotIn('expected_code', json.dumps(ad.calls[-1]['messages']))
