import io, json, tempfile, threading, unittest, urllib.request, urllib.error
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from harness.config import Config
from harness.adapters import request_session, GenResult, BackendError
from harness.basalt_backend import BasaltAdapter
from harness.visual import preview_resource, compare_png, transform_png
from harness.compute import ComputeLimit
from harness.autotune import score
from harness.orchestrator import Harness
from harness.permissions import ApprovalQueue
from harness.server import HarnessServer
from tests.fakes import ScriptedAdapter

class NativeProtocol(unittest.TestCase):
    def test_documented_endpoints_and_session_header_over_http(self):
        seen=[]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_GET(self):
                data={'/v1/models':{'data':[{'id':'fixture'}]},'/health':{'service':'basalt','loaded':True},'/metrics':{'engine':{'commit':'test-build'},'conversation':{'parked':2}},'/slots':[]}.get(self.path)
                if data is None: self.send_error(404);return
                body=json.dumps(data).encode();self.send_response(200);self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
            def do_POST(self):
                seen.append((self.headers.get('X-Session-Id'),json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                rows=[{'choices':[{'delta':{'content':'ready'},'finish_reason':'stop'}],'usage':{'prompt_tokens':20,'completion_tokens':1,'prompt_tokens_details':{'cached_tokens':16}},'timings':{'prompt_ms':25,'decode_ms':8}}]
                data=(''.join('data: '+json.dumps(x)+'\n\n' for x in rows)+'data: [DONE]\n\n').encode();self.send_response(200);self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
        srv=ThreadingHTTPServer(('127.0.0.1',0),Handler);threading.Thread(target=srv.serve_forever,daemon=True).start()
        try:
            ad=BasaltAdapter(Config(backend='basalt',model='fixture',base_url=f'http://127.0.0.1:{srv.server_address[1]}/v1'))
            caps=ad.probe();self.assertTrue(caps.model_present);self.assertEqual(caps.version,'test-build');self.assertTrue(caps.features['native_metrics'])
            token=request_session.set('task:solver')
            try: r=ad.chat([{'role':'user','content':'test'}])
            finally: request_session.reset(token)
            self.assertEqual(seen[0][0],'task:solver');self.assertEqual(r.content,'ready');self.assertEqual(r.native_metrics['prompt_tokens_details']['cached_tokens'],16)
            self.assertEqual(r.native_metrics['timings']['prompt_ms'],25)
        finally: srv.shutdown();srv.server_close()

class Visual(unittest.TestCase):
    def test_offline_project_and_escape(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'project';root.mkdir();(root/'index.html').write_text('<h1>demo</h1>');(Path(d)/'private.json').write_text('secret')
            self.assertIn(b'demo',preview_resource(root,'https://basalt-preview.invalid/','GET')[2])
            for url in ['https://other.invalid/index.html','https://basalt-preview.invalid/%2e%2e/private.json','https://basalt-preview.invalid/.env','https://basalt-preview.invalid/a%5cb.js']:
                with self.assertRaises((ValueError,OSError)):preview_resource(root,url,'GET')
            with self.assertRaises(ValueError):preview_resource(root,'https://basalt-preview.invalid/','POST')
            try:(root/'escape.json').symlink_to(Path(d)/'private.json')
            except OSError: return
            with self.assertRaises(ValueError):preview_resource(root,'https://basalt-preview.invalid/escape.json','GET')
    def test_pixel_diff_masks_and_crop(self):
        try:from PIL import Image
        except ImportError:self.skipTest('Pillow missing')
        a=Image.new('RGB',(10,10),'black');b=a.copy();b.putpixel((3,4),(255,0,0))
        def png(im):
            s=io.BytesIO();im.save(s,format='PNG');return s.getvalue()
        result,diff=compare_png(png(a),png(b));self.assertEqual(result['changed_pixels'],1);self.assertEqual(result['changed_fraction'],.01)
        self.assertEqual(compare_png(png(a),png(b),masks=[[3,4,3,4]])[0]['changed_pixels'],0)
        self.assertEqual(compare_png(png(a),png(b),tolerance=255)[0]['changed_pixels'],0)
        self.assertEqual(Image.open(io.BytesIO(transform_png(png(b),region=[2,3,5,6]))).size,(3,3));self.assertTrue(diff)

class Compute(unittest.TestCase):
    def test_budget_and_unavailable_usage(self):
        c=ComputeLimit(10);self.assertEqual(c.limit(20),10);c.observe(GenResult(prompt_tokens=8,completion_tokens=7),10);self.assertEqual(c.limit(9),3);c.observe(GenResult(prompt_tokens=8,completion_tokens=3),3)
        with self.assertRaises(BackendError):c.limit(1)
        c=ComputeLimit(10);c.observe(GenResult(),10);self.assertFalse(c.complete)
        with self.assertRaises(BackendError):c.limit(1)
    def test_tune_quality_score(self):
        self.assertIsNone(score([{'correct':None}]))
        self.assertEqual(score([{'correct':True,'seconds':1},{'correct':False,'seconds':3}])['accuracy'],.5)

class Dashboard(unittest.TestCase):
    def test_real_http_routes_and_scopes(self):
        with tempfile.TemporaryDirectory() as d:
            cfg=Config(workspace=d+'/ws',data_dir=d+'/data');h=Harness(cfg,adapter=ScriptedAdapter(cfg));a=ApprovalQueue(1);srv=HarnessServer(h,a);http=srv.serve('127.0.0.1',0);threading.Thread(target=http.serve_forever,daemon=True).start();base=f'http://127.0.0.1:{http.server_address[1]}'
            try:
                key=srv.keys.create('read',['read']);admin=srv.keys.create('admin',['read','admin','approve']);sid=h.store.new_session();tid=h.store.create_task(sid,'test','direct',{});h.store.event(sid,tid,'fixture',{'text':'test'})
                def get(path,k=None):
                    try:
                        with urllib.request.urlopen(urllib.request.Request(base+path,headers={'Authorization':'Bearer '+k} if k else {}),timeout=4) as r:return r.status,r.read()
                    except urllib.error.HTTPError as e:return e.code,e.read()
                self.assertIn(b'Basalt Harness',get('/dashboard')[1]);self.assertEqual(get('/v1/tasks/'+tid+'/snapshot')[0],401)
                r=json.loads(get('/v1/tasks/'+tid+'/snapshot',key)[1]);self.assertTrue(any(x['kind']=='fixture' for x in r['events']));self.assertEqual(get('/v1/approvals',key)[0],403);self.assertEqual(get('/v1/approvals',admin)[0],200)
            finally:http.shutdown();http.server_close();h.close()

class RecoveryAndAdmission(unittest.TestCase):
    def test_abrupt_process_exit_preserves_checkpoint(self):
        import subprocess,sys
        from harness.store import Store
        with tempfile.TemporaryDirectory() as d:
            source="from harness.store import Store;from pathlib import Path;import os,sys;s=Store(Path(sys.argv[1]));sid=s.new_session();tid=s.create_task(sid,'preserve exact objective','agent',{});s.checkpoint(tid,{'objective':'preserve exact objective','completed':['first step'],'pending':['second step']});print(tid,flush=True);os._exit(17)"
            child=subprocess.run([sys.executable,'-c',source,d],capture_output=True,text=True,timeout=15)
            self.assertEqual(child.returncode,17,child.stderr);tid=child.stdout.strip();store=Store(Path(d))
            try:
                self.assertEqual(store.task(tid)['status'],'interrupted');self.assertEqual(store.latest_checkpoint(tid)['state']['pending'],['second step'])
            finally:store.close()
    def test_cancelled_admission_does_not_leak_slot(self):
        from harness.scheduler import InferenceGate
        gate=InferenceGate({'max_inflight':1},'basalt');cancel=threading.Event();cancel.set()
        with self.assertRaises(BackendError):
            with gate.acquire(cancel):self.fail('cancelled request admitted')
        with gate.acquire(threading.Event()) as delay:self.assertGreaterEqual(delay,0)
    def test_nonpublic_and_transition_networks_denied(self):
        from harness.web import check_address
        for ip in ('100.64.1.1','::ffff:127.0.0.1','2002:7f00:1::','2001:0000:4136:e378:8000:63bf:3fff:fdd2'):
            self.assertIsNotNone(check_address(ip),ip)
        self.assertIsNone(check_address('8.8.8.8'))
    def test_browser_container_unavailable_fails_closed(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from harness.browser_container import render_container
        with tempfile.TemporaryDirectory() as d:
            ctx=SimpleNamespace(svc=None,data_dir=Path(d))
            with patch('harness.browser_container.DockerProvider.available',return_value=(False,'no daemon')):
                res=render_container(ctx,{},Path(d),{})
            self.assertEqual(res.status,'denied');self.assertIn('no host fallback',res.output)
