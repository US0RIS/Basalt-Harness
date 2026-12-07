"""Regression tests of real host-side execution boundaries; target engine/container tests are separate."""
import hashlib,json,os,sys,tempfile,threading,unittest
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from unittest.mock import patch
from harness.config import Config
from harness.store import Store
from harness.basalt_backend import BasaltAdapter
from harness.browser_broker import Broker
from harness.web import resolve_safe,FetchError
from harness.context import Item,ContextManager,TokenCounter
from harness.orchestrator import Harness
from harness.state import TaskState
from harness.adapters import ToolCall,BackendError
from tests.fakes import ScriptedAdapter

class ReleaseCompletion(unittest.TestCase):
    def test_separate_frozen_plans(self):
        with tempfile.TemporaryDirectory() as d:
            s=Store(Path(d));sid=s.new_session();a=s.create_task(sid,'a','agent',{});b=s.create_task(sid,'b','agent',{})
            try:
                plan={'checks':[]};v=s.save_verifier(a,plan,{});w=s.save_verifier(b,plan,{})
                self.assertNotEqual(v,w);self.assertEqual(s.verifier(a)['id'],v);self.assertEqual(s.verifier(b)['id'],w)
                with self.assertRaises(RuntimeError):s.save_verifier(a,{'checks':[1]}, {})
                self.assertEqual(s.save_verifier(a,plan,{}),v)
            finally:s.close()
    def test_native_launch_validates_installed_flags(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'model.basalt';p.touch();cfg=Config(backend='basalt',base_url='http://127.0.0.1:8000/v1',basalt={'model_path':str(p),'engine_options':{'spec':8}});a=BasaltAdapter(cfg)
            info={'executable':sys.executable,'flags':['--host','--port','--spec','--model']}
            argv=a.native_launch_argv(inspection=info);self.assertEqual(argv[:4],[sys.executable,'serve','--model',str(p.resolve())]);self.assertIn('--spec',argv);self.assertIn('127.0.0.1',argv)
            with self.assertRaises(ValueError):a.native_launch_argv({'not-a-real-flag':3},info)
            with self.assertRaises(ValueError):a.native_launch_argv(inspection={'executable':sys.executable,'flags':['--port','--spec']})
    def test_broker_real_http_and_origin_boundary(self):
        seen=[]
        class H(BaseHTTPRequestHandler):
            def log_message(self,*a):pass
            def do_GET(self):
                seen.append(dict(self.headers));self.send_response(200);self.send_header('Set-Cookie','secret=1');self.end_headers();self.wfile.write(b'hello')
        srv=ThreadingHTTPServer(('127.0.0.1',0),H);threading.Thread(target=srv.serve_forever,daemon=True).start()
        try:
            url=f'http://127.0.0.1:{srv.server_address[1]}/';b=Broker(url,allow_hosts=['127.0.0.1'])
            def msg(u=url,method='GET'):return {'kind':'fetch','url':u,'method':method,'headers':{'Authorization':'secret','Cookie':'secret'}}
            result=b.reply(msg());self.assertTrue(result['ok']);self.assertNotIn('Authorization',seen[0]);self.assertNotIn('Cookie',seen[0]);self.assertNotIn('Set-Cookie',result['headers'])
            self.assertFalse(b.reply(msg(method='POST'))['ok']);self.assertFalse(b.reply(msg('http://127.0.0.1:9/'))['ok']);self.assertFalse(b.reply(msg('http://169.254.169.254/'))['ok'])
            self.assertFalse(b.reply({'kind':'exec','code':'x'})['ok'])
        finally:srv.shutdown();srv.server_close()
    def test_allowlist_does_not_exempt_rebinding_hostname(self):
        import socket
        fake=[(socket.AF_INET,socket.SOCK_STREAM,6,'',('169.254.169.254',80))]
        with patch('harness.web.socket.getaddrinfo',return_value=fake):
            with self.assertRaises(FetchError):resolve_safe('trusted.example',80,['trusted.example'])
            with self.assertRaises(FetchError):resolve_safe('169.254.169.254',80,['169.254.169.254'])
    def test_operator_acceptance_frozen_and_hidden(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'criteria.json';req='Output exactly secret expected answer';secret='SENTINEL_9381';p.write_text(json.dumps({'objectives':{hashlib.sha256(req.encode()).hexdigest():[{'id':'exact','kind':'answer_exact','expected':secret}]}}))
            cfg=Config(workspace=d+'/ws',data_dir=d+'/data',acceptance_manifest=str(p),sandbox={'provider':'native'},reviewer=False)
            ad=ScriptedAdapter(cfg,solve=[{'tool_calls':[('context_read',{'id':'state'})]},'wrong']);h=Harness(cfg,adapter=ad)
            try:
                out=h.ask(h.store.new_session(),req,mode='verify_first',flags={'plan':False,'repairs':False,'reviewer':False})
                self.assertEqual(out.status,'failed_verification');self.assertEqual(out.report.coverage['operator:exact'],'fail');self.assertFalse(any(secret in str(c['messages']) for c in ad.calls))
                self.assertEqual(h.store.latest_checkpoint(out.task_id)['state']['operator_acceptance'][0]['expected'],secret)
            finally:h.close()
    def test_vram_guard_fails_closed_and_releases_slot(self):
        from harness.scheduler import InferenceGate
        g=InferenceGate({'min_free_vram_mb':100},'basalt')
        with patch('harness.scheduler.gpus',return_value=[]):
            with self.assertRaises(BackendError):
                with g.acquire(None):self.fail('admitted unmeasured VRAM')
        with patch('harness.scheduler.gpus',return_value=[{'vendor':'nvidia','vram_total_mb':1024,'vram_used_mb':0}]):
            with g.acquire(None):self.assertEqual(g.active,1)
        self.assertEqual(g.active,0)
    def test_weak_shell_requires_explicit_execution_permission(self):
        with tempfile.TemporaryDirectory() as d:
            cfg=Config(workspace=d+'/ws',data_dir=d+'/state',sandbox={'provider':'native'},policy={'shell':'allow','exec_unsandboxed':'deny'})
            h=Harness(cfg,adapter=ScriptedAdapter(cfg));s=h.store.new_session();t=h.store.create_task(s,'shell','agent',{});state=TaskState(t,s,'shell','tools','balanced')
            try:
                r=h.execute_tool(state,ToolCall('a','shell',{'command':'echo forbidden'}),lambda *_:None,threading.Event());self.assertEqual(r.status,'denied')
            finally:h.close()
    def test_verifier_file_escape_rejected(self):
        from harness.verification.providers import REGISTRY
        from harness.verification.base import VerifyContext
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'private.py';p.write_text('PRIVATE');ws=Path(d)/'ws';ws.mkdir()
            ctx=VerifyContext('t',{},'',None,[],None,None,workspace=ws)
            self.assertEqual(REGISTRY['code_tests'].prepare({'file':str(p)},None,ctx),{'code':''})

    def test_eval_manager_real_trial_and_persistence(self):
        from harness.dashboard_evals import EvaluationManager
        import time
        with tempfile.TemporaryDirectory() as d:
            cfg=Config(workspace=d+'/ws',data_dir=d+'/state',sandbox={'provider':'native'})
            h=Harness(cfg,adapter=ScriptedAdapter(cfg,solve=['wrong']));mgr=EvaluationManager(h)
            try:
                jid=mgr.start({'conditions':['raw'],'only':['state'],'repeats':1})
                deadline=time.monotonic()+15
                while mgr.active and time.monotonic()<deadline:time.sleep(.02)
                row=mgr.get(jid);self.assertEqual(row['status'],'completed',row);self.assertIn('summary',row);self.assertGreater(row['trials'],0)
                self.assertTrue((mgr.root/jid/'results.csv').is_file())
                self.assertEqual(EvaluationManager(h).get(jid)['status'],'completed')
            finally:mgr.close();h.close()
    def test_explicit_budgets_are_ceilings(self):
        from harness.budget import AdaptiveBudget
        b=AdaptiveBudget('max',1,{'gen_tokens':25,'iterations':2,'wall_s':3,'tool_calls':1})
        self.assertEqual((b.max_gen_tokens,b.max_iterations,b.wall_s,b.max_tool_calls),(25,2,3,1));b.reward_progress('test');self.assertEqual(b.max_iterations,2)

if __name__=='__main__':unittest.main()
