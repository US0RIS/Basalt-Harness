"""Regression tests for native protocol, host file boundaries and independent verifiers."""
import json,os,random,tempfile,threading,time,unittest
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from harness.config import Config
from harness.basalt_backend import BasaltAdapter
from harness.adapters import BackendError,_get_json,request_model,request_thinking
from harness.secure_fs import read_bytes,replace_bytes
from harness.eval_tasks import strict_json,same_json,gen_evidence,gen_repository
from harness.verification.providers import REGISTRY
from harness.verification.engine import VerificationEngine,requirements
from harness.verification.base import VerifyContext
from harness.browser_container import BrowserSessions

class NativeProtocol(unittest.TestCase):
    def test_documented_protocol_and_authorization(self):
        seen=[]
        class H(BaseHTTPRequestHandler):
            def log_message(self,*a):pass
            def reply(self,d):
                self.send_response(200);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(json.dumps(d).encode())
            def do_GET(self):
                seen.append((self.path,None))
                if self.path=='/v1/models':self.reply({'data':[{'id':'model'}]})
                elif self.path.startswith('/props?'):self.reply({'basalt':{'version':'test-fixture','capabilities':['test']},'default_generation_settings':{'n_ctx':65536},'modalities':{'vision':False},'chat_template_caps':{'supports_tool_calls':True}})
                elif self.path=='/metrics':self.reply([{'counter':1}])
                elif self.path=='/redirect':
                    self.send_response(302);self.send_header('Location','/unexpected');self.end_headers()
                else:self.reply({'status':'ok'})
            def do_POST(self):
                d=json.loads(self.rfile.read(int(self.headers['Content-Length'])));seen.append((self.path,d))
                self.reply({'prompt':'rendered'} if self.path=='/apply-template' else {'tokens':[1,2,3]} if self.path=='/tokenize' else {'status':'ok'})
        srv=ThreadingHTTPServer(('127.0.0.1',0),H);threading.Thread(target=srv.serve_forever,daemon=True).start();url=f'http://127.0.0.1:{srv.server_port}'
        try:
            cfg=Config(base_url=url+'/v1',model='model',backend='basalt',vision=True);a=BasaltAdapter(cfg);c=a.probe()
            self.assertTrue(c.reachable);self.assertTrue(c.exact_tokenizer);self.assertTrue(c.tools);self.assertEqual(c.model_context_length,65536);self.assertEqual(c.version,'test-fixture');self.assertFalse(a.supports_vision())
            m=request_model.set('other-model');t=request_thinking.set(False)
            try:self.assertEqual(a.count_tokens([{'role':'user','content':'Hello'}]),3)
            finally:request_model.reset(m);request_thinking.reset(t)
            self.assertIn(('/tokenize',{'model':'other-model','content':'rendered','parse_special':True}),seen)
            self.assertFalse([d for p,d in seen if p=='/apply-template'][-1]['chat_template_kwargs']['enable_thinking'])
            with self.assertRaises(PermissionError):a.control('sleep')
            with self.assertRaises(ValueError):a.control('load',model='not-advertised',authorize=True)
            self.assertEqual(a.control('load',authorize=True)['status'],'ok');self.assertIn(('/v1/load',{'model':'model'}),seen)
            self.assertEqual(a.control('vram',authorize=True,reserve_mib=2048)['status'],'ok');self.assertIn(('/v1/vram',{'reserve_mib':2048}),seen)
            with self.assertRaises(BackendError):_get_json(url+'/redirect',{'Authorization':'secret'})
            self.assertNotIn(('/unexpected',None),seen)
        finally:srv.shutdown();srv.server_close()

class FileBoundary(unittest.TestCase):
    def test_file_size_link_and_optimistic_conflicts(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)/'root';root.mkdir();outside=Path(td)/'secret';outside.write_bytes(b'private')
            p=replace_bytes(root,'nested/a',b'old',create=True)
            self.assertEqual(read_bytes(root,p),b'old')
            with self.assertRaises(ValueError):read_bytes(root,p,2)
            with self.assertRaises(ValueError):replace_bytes(root,p,b'new',expected=b'stale')
            with self.assertRaises(FileExistsError):replace_bytes(root,p,b'new',create=True)
            replace_bytes(root,p,b'new',expected=b'old');self.assertEqual(p.read_bytes(),b'new')
            os.link(outside,root/'hard')
            with self.assertRaises(ValueError):read_bytes(root,'hard')
            with self.assertRaises(ValueError):replace_bytes(root,'hard',b'changed')
            self.assertEqual(outside.read_bytes(),b'private')
            if os.name!='nt':
                (root/'alias').symlink_to(outside);(root/'directory').symlink_to(outside.parent,target_is_directory=True)
                for path in ('alias','directory/secret'):
                    with self.assertRaises((OSError,ValueError)):read_bytes(root,path)
                    with self.assertRaises((OSError,ValueError)):replace_bytes(root,path,b'changed')
                p.chmod(0o755);replace_bytes(root,p,b'x');self.assertEqual(p.stat().st_mode&0o777,0o755)

class FormalAndGrading(unittest.TestCase):
    def test_independent_formal_checks(self):
        b=REGISTRY['boolean_cnf'];spec={'variables':['a','b'],'clauses':[['a'],['!b']],'query':'count'}
        self.assertEqual(b.run(spec,{'answer':1},None,'x')[0].status,'pass');self.assertEqual(b.run(spec,{'answer':True},None,'x')[0].status,'fail')
        self.assertEqual(b.run({**spec,'clauses':[['c']]},{'answer':1},None,'x')[0].status,'unavailable')
        p=REGISTRY['linear_integer'];s={'variables':{'x':[0,10],'y':[0,10]},'constraints':[{'coefficients':{'x':1,'y':1},'op':'>=','rhs':5}],'objective':{'coefficients':{'x':1,'y':2},'sense':'min'},'unique':True}
        self.assertEqual(p.run(s,{'assignment':{'x':5,'y':0}},None,'x')[0].status,'pass');self.assertEqual(p.run(s,{'assignment':{'x':0,'y':5}},None,'x')[0].status,'fail')
        self.assertEqual(p.run({**s,'objective':None},{'assignment':{'x':5,'y':0}},None,'x')[0].status,'fail')
    def test_no_unmapped_full_verification(self):
        engine=VerificationEngine(None,None,mutation_tests=0);contract={'deliverables':['correct Boolean result','second requirement']};ids=list(requirements(contract))
        ctx=VerifyContext('task',contract,'Result is true.',{'answer':True},[],None,None)
        spec={'variables':['a'],'clauses':[['a'],['!a']],'query':'unsat'}
        plan={'checks':[{'provider':'boolean_cnf','spec':spec,'covers_objective':True,'requirement_ids':[ids[0]]}]}
        r=engine.verify(ctx,1,plan);self.assertNotEqual(r.status,'deterministically_verified');self.assertEqual(r.coverage,{ids[0]:'pass',ids[1]:'unverified'})
    def test_strict_json_grading(self):
        for text in ('{"a":1,"a":2}','{"a":NaN}','{"a":Infinity}'):
            with self.assertRaises(ValueError):strict_json(text)
        self.assertFalse(same_json({'a':True},{'a':1}));t=gen_evidence(random.Random(21));self.assertTrue(t['check'](json.dumps(t['answer'])))
        wrong={**t['answer'],'revenue_source':'E3'};self.assertFalse(t['check'](json.dumps(wrong)))

class BrowserSessionOwnership(unittest.TestCase):
    def test_session_identity_and_cleanup(self):
        instances=[]
        class Channel:
            def __init__(self,p,project,broker):self.closed=False;self.calls=[];instances.append(self)
            def step(self,args,deadline,cancel):self.calls.append(args);return {'ok':True,'result':{'calls':len(self.calls)}}
            def close(self):self.closed=True
        m=BrowserSessions(maximum=1,factory=Channel);args=lambda t,k,op:m.run(t,k,op,None,{},None,time.monotonic()+1,None,None)
        self.assertEqual(args('a','tab','start')['result']['calls'],1)
        with self.assertRaises(ValueError):args('b','tab','continue')
        with self.assertRaises(ValueError):args('b','tab','start')
        self.assertEqual(args('a','tab','continue')['result']['calls'],2);self.assertTrue(instances[0].calls[-1]['persistent'])
        m.close_task('a');self.assertTrue(instances[0].closed);self.assertFalse(m.sessions)


class TraceAndResources(unittest.TestCase):
    def test_read_only_trace_and_integrity(self):
        from harness.store import Store
        from harness.trace import export_trace,replay_trace
        with tempfile.TemporaryDirectory() as td:
            s=Store(Path(td)/'state');sid=s.new_session();tid=s.create_task(sid,'private content','agent',{});s.event(sid,tid,'test',{'private':'secret words'})
            try:
                out=Path(td)/'trace.jsonl';export_trace(s.dir/'harness.db',tid,out)
                self.assertEqual(s.task(tid)['status'],'running');self.assertNotIn('secret words',out.read_text());self.assertNotIn('private content',out.read_text());r=replay_trace(out);self.assertEqual(r['executed_tools'],0);self.assertEqual(r['counts']['tasks'],1)
                with self.assertRaises(FileExistsError):export_trace(s.dir/'harness.db',tid,out)
                out.write_bytes(out.read_bytes().replace(b'"kind":"test"',b'"kind":"fake"'))
                with self.assertRaises(ValueError):replay_trace(out)
            finally:s.close()
    def test_sampled_resources(self):
        from unittest.mock import patch
        from harness.hardware import ResourceMonitor
        with patch('harness.hardware.sample',return_value={'cpu_pct':20,'ram_used_gb':5,'gpus':[{'name':'test','vram_used_mb':300,'util_pct':80}]}):
            with ResourceMonitor(.25) as mon:time.sleep(.05)
            s=mon.summary();self.assertGreater(s['samples'],0);self.assertEqual(s['sampled_peak_ram_gb'],5);self.assertEqual(s['gpus'][0]['sampled_peak_vram_mb'],300)


class ConfigurationAndScheduling(unittest.TestCase):
    def test_tuning_identity_and_quality(self):
        from harness.autotune import identity,launch_options,_ranking,score
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'m.basalt';p.write_bytes(b'model bytes');a=Config(model='m',basalt={'model_path':str(p),'engine_options':{'spec':4}});one=identity(a,{})
            p.write_bytes(b'different model bytes');two=identity(a,{})
            self.assertNotEqual(one['local_package_sha256'],two['local_package_sha256']);self.assertEqual(launch_options(a),{'spec':'4'})
            row=score([{'correct':True,'seconds':1,'decode_tps':100}]);self.assertEqual(_ranking(row,'generation')[0],-100)
    def test_role_reservation_blocks_overcommit(self):
        from unittest.mock import patch
        from harness.scheduler import InferenceGate
        g=InferenceGate({'max_inflight':2,'roles':{'code':{'reserve_ram_mb':600},'solver':{'reserve_ram_mb':600}}},'openai')
        with patch('harness.scheduler.ram_bytes',return_value=(2**31,1000*2**20)):
            with g.acquire(None,role='code'):
                with self.assertRaises(BackendError):
                    with g.acquire(None,role='solver'):self.fail('overcommitted memory')
                self.assertEqual(g.active,1)
            with g.acquire(None,role='solver'):self.assertEqual(g.active,1)
        self.assertEqual(g.active,0);self.assertFalse(g.reservations)
    def test_configured_utility_role_runs(self):
        from harness.orchestrator import Harness
        from tests.fakes import ScriptedAdapter
        with tempfile.TemporaryDirectory() as d:
            cfg=Config(workspace=d+'/ws',data_dir=d+'/state',roles={'utility':{'model':'m','sampling':{'temperature':0.1}}},sandbox={'provider':'native'})
            h=Harness(cfg,adapter=ScriptedAdapter(cfg,solve=['Hello.']))
            try:
                out=h.ask(h.store.new_session(),'Hello');runs=h.store.last_runs(task_id=out.task_id)
                self.assertEqual(runs[0]['role'],'utility');self.assertEqual(len(runs),1)
            finally:h.close()

if __name__=='__main__':unittest.main()
