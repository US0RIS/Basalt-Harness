import random
import unittest
from harness.evals import make_probe, make_tool_probe, run_context_bench, tool_probe_matches
from tests.fakes import ScriptedAdapter
from tests.test_verification_v030 import OrchBase


class TestContextProbes(unittest.TestCase):
    def test_exact_order_and_instruction_retention(self):
        for kind in ('needle', 'multi_needle', 'superseded', 'instruction_retention'):
            prompt, check, truth = make_probe(kind, random.Random(42), 4000, .5)
            self.assertTrue(check(truth), kind)
            self.assertFalse(check('Wrong: '+truth), kind)
            if kind == 'multi_needle':
                self.assertFalse(check(','.join(reversed(truth.split(',')))))
            if kind == 'instruction_retention':
                self.assertIn('format specified at the start', prompt)
                self.assertFalse(check(truth.split(':')[1]))

    def test_tool_probe_arguments_are_strict(self):
        prompt, args, truth = make_tool_probe(random.Random(42), 4000, .5)
        a,b=map(int,args['expression'].split('*'))
        self.assertEqual(truth,str(a*b))
        self.assertTrue(tool_probe_matches('calculator',args,args))
        self.assertFalse(tool_probe_matches('calculator',{'expression':f'{b}*{a}'},args))
        self.assertFalse(tool_probe_matches('calculator',{'expression':truth},args))
        self.assertFalse(tool_probe_matches('python_exec',args,args))


class TestContextToolIntegration(OrchBase):
    def test_native_call_and_result_required(self):
        def call(messages, kwargs):
            self.assertEqual(kwargs['tools'][0]['function']['name'],'calculator')
            import re
            name=re.search(r'For record (\w+),',messages[-1]['content']).group(1)
            match=re.search(rf'Record {name}: operands in order are (\d+) and (\d+)',messages[-1]['content'])
            return {'tool_calls':[('calculator',{'expression':f'{match[1]} * {match[2]}'})]}
        def final(messages, kwargs):
            import json
            self.assertEqual(messages[-1]['role'],'tool')
            return json.loads(messages[-1]['content'])['result']
        h=self.H(ScriptedAdapter(self.cfg,solve=[call,final]))
        r=run_context_bench(h,[2000],[.4],self.tmp/'ctx',kinds=['tool_reliability'],log=lambda *a:None)[0]
        self.assertTrue(r['tool_call_correct'],r)
        self.assertTrue(r['correct'],r)
        bad=self.H(ScriptedAdapter(self.cfg,solve=['123']))
        r=run_context_bench(bad,[2000],[.4],self.tmp/'bad',kinds=['tool_reliability'],log=lambda *a:None)[0]
        self.assertFalse(r['tool_call_correct'],r)
        self.assertFalse(r['correct'],r)
