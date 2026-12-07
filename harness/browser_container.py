"""Networkless Chromium container, with bounded bidirectional broker protocol.
No host browser fallback and no writable host mount. Docker/Podman isolation must
be self-tested before model-generated browser or application code is executed.
"""
from __future__ import annotations
import base64,json,os,queue,subprocess,tempfile,threading,time,uuid
from pathlib import Path
from .sandbox import DockerProvider,self_test,_CappedReader
from .tools import ToolResult
from .vision import png_info
from .browser_broker import Broker,MAX_LINE


class BrowserChannel:
    def __init__(self,provider,project,broker):
        self.provider=provider;self.project=project;self.broker=broker
        self.name='harness-browser-'+uuid.uuid4().hex[:16]
        self.lock=threading.RLock();self.stop=threading.Event();self.closed=False
        self.steps=0;self.started=time.monotonic();self.last=self.started
        source=Path(__file__).with_name('browser_worker.py').resolve()
        argv=[provider.cli,'run','--rm','-i','--name',self.name,'--network','none','--read-only','--cap-drop','ALL','--security-opt','no-new-privileges','--pids-limit','256','--memory',str(int(provider.settings.get('browser_memory_mb',2048)))+'m','--memory-swap',str(int(provider.settings.get('browser_memory_mb',2048)))+'m','--ulimit','nofile=4096:4096','--ulimit','core=0','--cpus',str(provider.settings.get('docker_cpus',2)),'--tmpfs','/tmp:rw,size=512m','--shm-size','256m','-e','HOME=/tmp','-e','PLAYWRIGHT_BROWSERS_PATH=/ms-playwright','-e','PYTHONDONTWRITEBYTECODE=1','-v',f'{source}:/basalt-worker.py:ro','--entrypoint','python3']
        if project is not None:argv+=['-v',f'{project.resolve()}:/workspace:ro']
        argv+=['--user',f'{os.getuid()}:{os.getgid()}' if os.name!='nt' else '1001:1001']   # never root in the guest (pwuser in the Playwright image)
        argv += [provider.image,'-I','/basalt-worker.py','--pipe']
        self.p=subprocess.Popen(argv,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        self.errs=_CappedReader(self.p.stderr,65536);self.errs.start();self.messages=queue.Queue(maxsize=2)
        threading.Thread(target=self._read,daemon=True).start()
    def _read(self):
        try:
            while not self.stop.is_set():
                line=self.p.stdout.readline(MAX_LINE+1)
                if len(line)>MAX_LINE:raise ValueError('oversized worker response')
                if not line:break
                while not self.stop.is_set():
                    try:self.messages.put(json.loads(line),timeout=.1);break
                    except queue.Full:pass
        except Exception as e:
            try:self.messages.put_nowait({'kind':'error','error':str(e)})
            except queue.Full:pass
        finally:
            while not self.stop.is_set():
                try:self.messages.put(None,timeout=.1);break
                except queue.Full:pass
    def step(self,args,deadline,cancel):
        with self.lock:
            if self.closed or self.p.poll() is not None:raise RuntimeError('browser session expired; explicitly start a new session')
            if self.steps>=100 or time.monotonic()-self.started>3600:raise RuntimeError('browser session lifetime budget exhausted')
            self.steps+=1
            if self.broker is not None:self.broker.begin_step(max(.1,deadline-time.monotonic()))
            def check():
                if self.stop.is_set() or (cancel and cancel.is_set()):raise TimeoutError('browser cancelled')
                if time.monotonic()>deadline:raise TimeoutError('browser deadline exceeded')
            def send(obj,broker_reply=False):
                data=(json.dumps(obj,separators=(',',':'))+'\n').encode();done=threading.Event();errors=[]
                if len(data)>(MAX_LINE if broker_reply else 1_000_000):raise ValueError('worker command exceeds budget')
                def write():
                    try:self.p.stdin.write(data);self.p.stdin.flush()
                    except Exception as e:errors.append(e)
                    finally:done.set()
                threading.Thread(target=write,daemon=True).start()
                while not done.wait(.1):check()
                if errors:raise errors[0]
            send(args);count=0
            while True:
                check()
                try:msg=self.messages.get(timeout=.1)
                except queue.Empty:continue
                if msg is None:raise RuntimeError('browser worker exited: '+bytes(self.errs.buf).decode(errors='replace')[-1000:])
                if not isinstance(msg,dict):raise ValueError('invalid worker message')
                if msg.get('kind')=='result':self.last=time.monotonic();return msg
                if msg.get('kind')!='fetch' or self.broker is None:raise ValueError('unexpected browser worker message')
                count+=1
                if count>200:raise ValueError('browser request count exceeded')
                q=queue.Queue(maxsize=1)
                # Do not let a slow resolver delay cancellation of the isolated browser.
                threading.Thread(target=lambda:q.put(self.broker.reply(msg)),daemon=True).start()
                while True:
                    check()
                    try:reply=q.get(timeout=.1);break
                    except queue.Empty:pass
                send(reply,broker_reply=True)
    def close(self):
        self.stop.set()
        with self.lock:
            if self.closed:return
            self.closed=True
            # Remove the named container even if its client process already exited.
            try:subprocess.run([self.provider.cli,'rm','-f',self.name],capture_output=True,timeout=8)
            except (OSError,subprocess.TimeoutExpired):pass
            if self.p.poll() is None:self.p.kill()
            try:self.p.wait(timeout=5)
            except subprocess.TimeoutExpired:self.p.kill();self.p.wait()
            self.errs.join(2)
            for stream in (self.p.stdin,self.p.stdout,self.p.stderr):
                try:stream.close()
                except OSError:pass


def _pipe(provider,args,project,deadline,cancel,broker):
    channel=BrowserChannel(provider,project,broker)
    try:return channel.step(args,deadline,cancel)
    finally:channel.close()


class BrowserSessions:
    """Task-scoped persistent containers; explicit continuation and bounded capacity.
    No session ID can attach to another task. Sessions do not survive a runtime crash.
    """
    def __init__(self,maximum=4,factory=BrowserChannel):
        self.maximum=maximum;self.factory=factory;self.lock=threading.RLock();self.sessions={}
    def run(self,task_id,key,mode,provider,args,project,deadline,cancel,broker):
        import re
        if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,40}',key):raise ValueError('invalid browser session name')
        if mode not in ('start','continue','close'):raise ValueError('invalid browser session operation')
        ident=(task_id,key)
        with self.lock:
            existing=self.sessions.get(ident)
            if mode=='start':
                if existing:raise ValueError('browser session already exists; close it before starting again')
                if len(self.sessions)>=self.maximum:raise ValueError('browser session capacity exhausted')
                channel=self.factory(provider,project,broker);self.sessions[ident]=channel
            else:
                if not existing:raise ValueError('no active browser session for this task; start one explicitly')
                channel=existing
        if mode=='close':
            self.close(task_id,key);return {'kind':'result','ok':True,'result':{'closed':True}}
        try:
            payload=channel.step({**args,'persistent':True},deadline,cancel)
            if not payload.get('ok'):self.close(task_id,key)
            return payload
        except BaseException:
            self.close(task_id,key);raise
    def close(self,task_id,key):
        with self.lock:channel=self.sessions.pop((task_id,key),None)
        if channel:channel.close()
    def close_task(self,task_id):
        with self.lock:keys=[k for t,k in self.sessions if t==task_id]
        for key in keys:self.close(task_id,key)
    def close_all(self):
        with self.lock:ids=list(self.sessions)
        for t,k in ids:self.close(t,k)


def render_container(ctx,a,project,cfg):
    mode=a.get('session_action');key=a.get('session');manager=getattr(getattr(ctx.svc,'h',None),'browser_sessions',None) if ctx.svc else None
    if mode and (not key or manager is None):return ToolResult('error','persistent browser sessions require a task runtime and a name')
    args=dict(a);args['timeout_s']=min(float(a.get('timeout_s',20)),getattr(ctx,'timeout_s',20))
    deadline=time.monotonic()+args['timeout_s']+10
    provider=None;broker=None;isolation=None
    if mode in ('continue','close'):
        if any(k in a for k in ('url','project','entry','server_argv','server_port')):return ToolResult('error','continuation cannot change browser session origin/project/server; use actions or start a new session')
        try:
            with manager.lock:
                channel=manager.sessions.get((ctx.task_id,key))
                if channel:provider=channel.provider;project=channel.project;broker=channel.broker
            payload=manager.run(ctx.task_id,key,mode,provider,args,project,deadline,ctx.cancel,broker)
        except Exception as e:return ToolResult('error','Browser session failed: '+str(e))
        if mode=='close':return ToolResult('ok','Browser session closed')
    else:
        settings=dict(ctx.svc.cfg.sandbox if ctx.svc else {})
        settings['docker_image']=cfg.get('browser_image','basalt-browser:1.51.0');settings['browser_memory_mb']=cfg.get('browser_memory_mb',2048)
        provider=DockerProvider(ctx.data_dir,settings)
        available,why=provider.available()
        if not available:return ToolResult('denied','Browser container unavailable: '+why+'; no host fallback. See docs/VISUAL.md.')
        with tempfile.TemporaryDirectory(prefix='browser-',dir=ctx.data_dir) as d:
            root=Path(d);confirmed,obs,detail=self_test(provider,root/'probe')
            if not confirmed:return ToolResult('denied','Browser container isolation self-test failed: '+str(detail or obs))
        provider.iso.verified=True
        args['remote']=project is None
        try:
            if project is None:
                if a.get('server_argv'):raise ValueError('server_argv requires an authorized workspace project')
                broker=Broker(a['url'],allow_hosts=cfg.get('allow_hosts',[]),allow_ports=cfg.get('allow_local_ports'),timeout=args['timeout_s'])
            payload=manager.run(ctx.task_id,key,mode,provider,args,project,deadline,ctx.cancel,broker) if mode=='start' else _pipe(provider,args,project,deadline,ctx.cancel,broker)
        except Exception as e:return ToolResult('error','Browser container failed: '+str(e),provenance={'isolation':provider.iso.to_dict()})
    if not payload.get('ok'):return ToolResult('error',payload.get('error','unknown browser failure'))
    data=payload['result'];arts=[]
    if a.get('screenshot'):
        try:
            raw=base64.b64decode(data.pop('screenshot'),validate=True);png_info(raw)
            dest=ctx.data_dir/'artifacts'/('shot-'+uuid.uuid4().hex+'.png');dest.parent.mkdir(exist_ok=True);dest.write_bytes(raw)
            arts.append({'path':str(dest),'mime':'image/png','kind':'browser_screenshot'})
        except (OSError,ValueError,TypeError,KeyError) as e:return ToolResult('error','Screenshot capture failed: '+str(e))
    from .web import injection_flags
    text=data.get('text','');eid=ctx.store.add_evidence(ctx.task_id,'workspace-rendered' if project else 'web-rendered',str(project) if project else data.get('url',a.get('url','')),text,'untrusted')
    measurements={k:v for k,v in data.items() if k not in ('text','title','screenshot')}
    if broker is not None:measurements['host_broker_requests']=broker.history[-200:]
    if mode:measurements['browser_session']={'name':key,'action':mode,'persistent':True}
    from .development_evidence import browser_observation
    profile = data.get('profile') or {}
    observed = browser_observation("container-render",data.get("console"),data.get("errors"),profile,
                                   viewport=(profile.get("visual") or {}).get("viewport"),session=key,
                                   duration_ms=a.get("perf_ms"),scenario=a.get("scenario"))
    return ToolResult('ok',f'[evidence {eid}] {data.get("title", "")}\n'+text+'\nBrowser measurements (untrusted page evidence): '+json.dumps(measurements)+'\nInjection flags: '+str(injection_flags(text)),artifacts=arts,untrusted=True,provenance={'isolation':provider.iso.to_dict(),'profile':data.get('profile'),'browser_observation':observed,'requests':broker.history if broker else data.get('requests')})
