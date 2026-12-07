import json
import tempfile
import unittest
from pathlib import Path

from harness.config import Config
from harness.orchestrator import Harness
from harness.operator_plan import amend_task_plan
from harness.server import route_scope
from harness.state import TaskState
from harness.verification import plan as pl, base as vb
from tests.fakes import ScriptedAdapter


class OperatorPlanCompletion(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        cfg = Config(data_dir=d.name+'/data', workspace=d.name+'/workspace', sandbox={'provider':'native'})
        self.h = Harness(cfg, adapter=ScriptedAdapter(cfg))
        self.addCleanup(self.h.close)
        self.st = self.h.store
        sid = self.st.new_session()
        self.tid = self.st.create_task(sid, 'integer answer', 'agentic', {})
        contract = {'deliverables':['integer answer']}
        rid = next(iter(pl.requirements(contract)))
        self.check = {'provider':'json_schema', 'spec':{'schema':{'type':'object','required':['answer'], 'properties':{'answer':{'type':'integer'}}}},
                      'criterion':'integer answer','requirement_ids':[rid], 'covers_objective':True}
        original = pl.freeze({'checks':[self.check], 'positive_examples':[{'answer':1}], 'negative_examples':[{'answer':'wrong'}]},contract)
        self.vid = self.st.save_verifier(self.tid, original,{})
        state = TaskState(self.tid, sid, 'integer answer','verify_first','balanced',contract=contract, plan={**original,'_id':self.vid},phase='solving')
        self.st.checkpoint(self.tid,state.to_dict())
        self.st.set_task_status(self.tid,'interrupted')
        self.body = {'expected_plan_id':self.vid,'reason':'Check the answer schema independently','add_checks':[self.check]}

    def test_operator_amendment_preserves_original_and_requires_revision(self):
        p = amend_task_plan(self.h,self.tid,self.body,'key:admin')
        self.assertEqual(len(p['checks']),2)
        self.assertFalse(p['checks'][-1]['covers_objective'])
        self.assertEqual(p['_amendments'][-1]['actor'],'operator:key:admin')
        self.assertEqual(self.st.verifier(self.tid)['id'],self.vid)
        self.assertEqual(pl.load_effective(self.st,self.tid)['_id'],p['_id'])
        with self.assertRaises(ValueError): amend_task_plan(self.h,self.tid,self.body,'key:admin')
        self.assertEqual(route_scope('POST',f'/v1/tasks/{self.tid}/amend-plan'),(True,'admin'))

    def test_invalid_check_and_solver_actor_override_refused(self):
        bad = {**self.check,'spec':{'schema':{'type':'string'}}}
        with self.assertRaises(ValueError): amend_task_plan(self.h,self.tid,{**self.body,'add_checks':[bad]},'key:admin')
        with self.assertRaises(ValueError): amend_task_plan(self.h,self.tid,{**self.body,'actor':'solver'},'key:admin')
        self.st.set_task_status(self.tid,'running')
        with self.assertRaises(ValueError): amend_task_plan(self.h,self.tid,self.body,'key:admin')
        self.assertEqual(pl.load_effective(self.st,self.tid)['_id'],self.vid)

    def test_completion_record_retains_verification_failure(self):
        report = vb.Report(2,checks=[vb.Check('x',vb.DET,'fail')],status=vb.FAILED,plan_id=self.vid)
        self.st.finish_task(self.tid,'failed_verification',{'report':report.to_dict(),'notes':['counterexample']},vb.FAILED)
        record = json.loads(self.st.task(self.tid)['result'])['completion_decision']
        self.assertEqual(record['reason'],'verification_failed')
        self.assertEqual(record['failed_checks'],['x'])
        self.assertFalse(record['verified_success'])
        self.assertTrue(any(e['kind']=='completion_decision' for e in self.st.events_since(0,self.tid)))
        self.st.finish_task(self.tid,'completed',{},vb.UNVERIFIED)
        self.assertFalse(json.loads(self.st.task(self.tid)['result'])['completion_decision']['verified_success'])
