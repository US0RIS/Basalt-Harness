"""Networkless browser worker. All public HTTP traffic is brokered over stdin/stdout.
Static workspace previews use a synthetic origin. An optional app server can run inside
this same networkless container, never on the host. No host callbacks or credentials.
"""
import base64,json,mimetypes,os,subprocess,sys,time,urllib.parse,urllib.request,select,stat
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT=Path('/workspace').resolve();ORIGIN='https://basalt-preview.invalid';MAX_TOTAL=32_000_000

def rpc(msg):
    print(json.dumps(msg),flush=True)
    raw=sys.stdin.buffer.readline(12_000_001)
    if not raw or len(raw)>12_000_000:raise ValueError('invalid broker reply')
    res=json.loads(raw)
    if not res.get('ok'):raise ValueError(res.get('error','request blocked'))
    return res['status'],res['headers'],base64.b64decode(res['body'],validate=True)


def local_server(a,deadline):
    argv=a.get('server_argv');port=int(a.get('server_port',8000))
    if not argv:return None,None
    if not isinstance(argv,list) or not argv or len(argv)>40 or not all(isinstance(x,str) and len(x)<4096 for x in argv) or not 1024<=port<=65535:raise ValueError('invalid application server configuration')
    # No host environment: worker already runs inside the network-disabled container.
    log=open('/tmp/basalt-app.log','wb')
    proc=subprocess.Popen(argv,cwd=ROOT,stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,start_new_session=True,env={**os.environ,'HOST':'127.0.0.1','PORT':str(port)})
    log.close();url=f'http://127.0.0.1:{port}/'
    import socket
    try:
        ready_deadline=min(deadline,time.monotonic()+15)
        while time.monotonic()<ready_deadline:
            if proc.poll() is not None:raise RuntimeError('app server exited: '+Path('/tmp/basalt-app.log').read_bytes()[-2000:].decode(errors='replace'))
            try:
                with socket.create_connection(('127.0.0.1',port),timeout=.2):return proc,url
            except OSError:time.sleep(.1)
        raise TimeoutError('app server failed readiness check')
    except BaseException:
        proc.terminate();raise


def main(a, persistent=False):
    blocked=[]; logs=[]; errors=[]; requests=[]; total=0; failed=[]; httperr=[]; evals=[]; imgcore=None
    if a.get('imgcore_src'):
        import types
        imgcore=types.ModuleType('imgcore'); exec(compile(a['imgcore_src'],'imgcore','exec'),imgcore.__dict__)
    deadline=time.monotonic()+float(a['timeout_s']);remote=bool(a.get('remote'))
    proc,app_origin=local_server(a,deadline) if not remote else (None,None)
    initial=a['url'] if remote else ((app_origin or ORIGIN+'/')+urllib.parse.quote(a.get('entry','' if app_origin else 'index.html'),safe='/'))
    app_host=urllib.parse.urlsplit(app_origin).netloc if app_origin else None
    def ms():
        if time.monotonic()>=deadline:raise TimeoutError('browser deadline')
        return max(100,int((deadline-time.monotonic())*1000))
    def guard(route):
        nonlocal total
        try:
            u=urllib.parse.urlsplit(route.request.url);method=route.request.method
            if len(requests)>=200 or total>=MAX_TOTAL:raise ValueError('browser request budget exhausted')
            if remote:
                status,hdr,body=rpc({'kind':'fetch','url':route.request.url,'method':method,'headers':{k:v for k,v in route.request.headers.items() if k.lower() in ('accept','accept-language','user-agent')}})
            elif app_origin:
                if u.scheme!='http' or u.netloc!=app_host:raise ValueError('local app origin violation')
                # Chromium connects only to the selected server inside the networkless container.
                if method not in ('GET','HEAD','POST','PUT','PATCH','DELETE','OPTIONS'):raise ValueError('unsupported local method')
                route.continue_();requests.append({'url':route.request.url,'status':None});return
            else:
                if u.scheme!='https' or u.netloc!='basalt-preview.invalid' or method not in ('GET','HEAD'):raise ValueError('offline origin/method violation')
                raw=urllib.parse.unquote(u.path).lstrip('/') or 'index.html'
                if '\\' in raw or ':' in raw or any(x.startswith('.') for x in raw.split('/')):raise ValueError('unsafe asset')
                p=(ROOT/raw).resolve(strict=True)
                if ROOT not in p.parents or not p.is_file() or p.suffix.lower() not in {'.html','.htm','.css','.js','.mjs','.json','.png','.jpg','.jpeg','.webp','.svg','.woff','.woff2','.wasm','.glb','.gltf','.ico','.bin','.mp4','.webm'}:raise ValueError('invalid asset')
                st=p.stat()
                if st.st_nlink!=1 or not stat.S_ISREG(st.st_mode) or st.st_size>min(8_000_000,MAX_TOTAL-total):raise ValueError('asset budget or linked file')
                body=p.read_bytes() if method=='GET' else b'';status=200;hdr={'content-type':mimetypes.guess_type(p.name)[0] or 'application/octet-stream','cache-control':'no-store','x-content-type-options':'nosniff'}
            total+=len(body);requests.append({'url':route.request.url,'bytes':len(body),'status':status})
            route.fulfill(status=status,headers=hdr,body=body)
        except Exception as e:
            if len(blocked)<100:blocked.append(str(e)[:1000])
            route.abort()
    try:
        with sync_playwright() as p:
            browser=p.chromium.launch(headless=True,args=['--disable-quic','--disable-background-networking','--disable-extensions','--disable-component-extensions-with-background-pages','--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1','--enable-unsafe-swiftshader','--use-angle=swiftshader','--ignore-gpu-blocklist','--force-webrtc-ip-handling-policy=disable_non_proxied_udp'])
            try:
                ctx=browser.new_context(accept_downloads=False,service_workers='block',viewport={'width':max(320,min(1920,int(a.get('width',1280)))),'height':max(240,min(1200,int(a.get('height',720))))})
                ctx.route('**/*',guard)
                # WebSockets are NOT proxied: route_web_socket deadlocks the sync driver on close (verified), and the container has
                # no network, so a socket can only ever reach a server inside this same container (the app under test).
                ctx.on('page',lambda page:(page.on('console',lambda m:logs.append(('error: ' if m.type=='error' else '')+m.text[:500]) if len(logs)<100 else None),page.on('pageerror',lambda e:errors.append(str(e)[:500]) if len(errors)<100 else None),page.on('requestfailed',lambda r:failed.append({'url':r.url[:200],'failure':(r.failure or '')[:120]}) if len(failed)<100 else None),page.on('response',lambda r:httperr.append({'url':r.url[:200],'status':r.status}) if r.status>=400 and len(httperr)<100 else None)))
                if a.get('probe_js'):ctx.add_init_script(a['probe_js'])
                ctx.add_init_script("window.__basaltLongTasks=[]; try{new PerformanceObserver(l=>window.__basaltLongTasks.push(...l.getEntries().map(e=>e.duration))).observe({type:'longtask',buffered:true})}catch(e){}")
                page=ctx.new_page()
                def nav_url(value):
                    u=urllib.parse.urlsplit(urllib.parse.urljoin(page.url,value))
                    if u.username or u.password or u.scheme not in ('http','https'):raise ValueError('invalid browser navigation scheme')
                    if app_origin and (u.scheme,u.netloc)!=('http',app_host):raise ValueError('local application origin violation')
                    if not remote and not app_origin and (u.scheme,u.netloc)!=('https','basalt-preview.invalid'):raise ValueError('offline preview origin violation')
                    return u.geturl()
                def step(a,first):
                    nonlocal page,deadline,blocked,logs,errors,requests,total,failed,httperr,evals
                    deadline=time.monotonic()+float(a['timeout_s']);blocked=[];logs=[];errors=[];requests=[];total=0;failed=[];httperr=[];evals=[]
                    if first:page.goto(initial,timeout=ms(),wait_until='domcontentloaded')
                    if a.get('reload'):page.reload(timeout=ms(),wait_until='domcontentloaded')
                    for action in a.get('actions',[])[:40]:
                        page.set_default_timeout(ms());kind=action['kind'];selector=action.get('selector');value=action.get('value')
                        if kind=='click':page.locator(selector).click()
                        elif kind=='fill':page.locator(selector).fill(value)
                        elif kind=='press':page.keyboard.press(value)
                        elif kind=='scroll':page.mouse.wheel(0,int(value))
                        elif kind=='hover':page.locator(selector).hover()
                        elif kind=='drag':page.locator(selector).drag_to(page.locator(value))
                        elif kind=='move':page.mouse.move(float(value[0]),float(value[1]))
                        elif kind=='select':page.locator(selector).select_option(value)
                        elif kind=='check':page.locator(selector).check()
                        elif kind=='navigate':page.goto(nav_url(value),timeout=ms(),wait_until='domcontentloaded')
                        elif kind=='reload':page.reload(timeout=ms(),wait_until='domcontentloaded')
                        elif kind=='back':page.go_back(timeout=ms(),wait_until='domcontentloaded')
                        elif kind=='forward':page.go_forward(timeout=ms(),wait_until='domcontentloaded')
                        elif kind=='new_tab':
                            if len(ctx.pages)>=8:raise ValueError('tab budget')
                            url=nav_url(value or page.url);page=ctx.new_page();page.goto(url,timeout=ms(),wait_until='domcontentloaded')
                        elif kind=='switch_tab':page=ctx.pages[int(value)]
                        elif kind=='close_tab':
                            if len(ctx.pages)<2:raise ValueError('cannot close sole tab')
                            page.close();page=ctx.pages[-1]
                        elif kind=='click_at':page.mouse.click(float(value[0]),float(value[1]),click_count=int(action.get('count',1)))
                        elif kind=='drag_xy':
                            x0,y0,x1,y1=[float(v) for v in value[:4]];page.mouse.move(x0,y0);page.mouse.down();page.mouse.move(x1,y1,steps=12);page.mouse.up()
                        elif kind=='type':
                            if selector:page.locator(selector).first.click()
                            page.keyboard.type(str(value),delay=int(action.get('delay',0)))
                        elif kind=='key_down':page.keyboard.down(str(value))
                        elif kind=='key_up':page.keyboard.up(str(value))
                        elif kind=='wait_for':
                            if selector:page.locator(selector).first.wait_for(state=action.get('state','visible'))
                            elif action.get('text'):page.get_by_text(action['text']).first.wait_for(state='visible')
                            elif action.get('function'):page.wait_for_function(action['function'],timeout=ms())
                            else:page.wait_for_timeout(min(int(value or 100),10000,ms()))
                        elif kind=='evaluate':
                            r=json.dumps(page.evaluate(str(value)),default=str)
                            if len(evals)<20:evals.append(r[:4000])
                        elif kind=='viewport':page.set_viewport_size({'width':max(320,min(1920,int(value[0]))),'height':max(240,min(1200,int(value[1])))})
                        else:raise ValueError('unsupported action '+kind)
                    if a.get('wait_ms'):page.wait_for_timeout(min(int(a['wait_ms']),10000,ms()))
                    page.set_default_timeout(ms());text=page.inner_text('body')[:min(int(a.get('max_chars',12000)),200000)]
                    metrics={}
                    if a.get('profile'):
                        metrics=page.evaluate('''async () => {const f=[];let t=performance.now();for(let i=0;i<30;i++){const done=await Promise.race([new Promise(r=>requestAnimationFrame(()=>r(true))),new Promise(r=>setTimeout(()=>r(false),200))]);if(!done)break;let n=performance.now();f.push(n-t);t=n;}const nav=performance.getEntriesByType('navigation')[0];const r=window.__basaltRenderer;const sorted=[...f].sort((a,b)=>a-b);const resources=performance.getEntriesByType('resource');return {frame_ms:f,median_frame_ms:sorted.length?sorted[Math.floor(sorted.length/2)]:null,p95_frame_ms:sorted.length?sorted[Math.floor((sorted.length-1)*.95)]:null,sample_fps:f.length?1000*f.length/f.reduce((a,b)=>a+b,0):null,navigation_ms:nav?.domContentLoadedEventEnd??null,load_ms:nav?.loadEventEnd??null,resource_count:resources.length,transfer_bytes:resources.reduce((a,b)=>a+b.transferSize,0),long_tasks_ms:(window.__basaltLongTasks||[]).slice(0,200),js_heap_bytes:performance.memory?.usedJSHeapSize??null,document:{w:document.documentElement.scrollWidth,h:document.documentElement.scrollHeight},viewport:{w:innerWidth,h:innerHeight},renderer:r?.info?{render:r.info.render,memory:r.info.memory}:null}}''')
                    if a.get('perf_ms'):
                        metrics['perf']=page.evaluate('ms=>window.__basaltProbe?window.__basaltProbe.perf(ms):null',min(int(a['perf_ms']),8000))
                    vis={'diagnosed':False,'viewport':[page.viewport_size['width'],page.viewport_size['height']],'failed_requests':failed,'http_errors':httperr,'exceptions':[{'message':e} for e in errors],'console_errors':[l for l in logs if l.startswith('error: ')][:50],'blocked':blocked[:20]}
                    if a.get('diagnose') and a.get('diag_js'):
                        vis.update({'diagnosed':True,'page':(lambda d:{**d,'issues':d['issues'][:40]})(page.evaluate(a['diag_js'])),'webgl':page.evaluate('()=>window.__basaltProbe?window.__basaltProbe.webgl():null'),'canvas':[]})
                        if imgcore:
                            for i in range(min(page.locator('canvas').count(),6)):
                                loc=page.locator('canvas').nth(i)
                                if not loc.is_visible():vis['canvas'].append({'index':i,'visible':False,'blank':True});continue
                                try:vis['canvas'].append({'index':i,'visible':True,**imgcore.blank_verdict(imgcore.pixel_stats(loc.screenshot(timeout=ms()),force_pure=True))})
                                except Exception as e:vis['canvas'].append({'index':i,'error':str(e)[:120]})
                    metrics['visual']=vis
                    if a.get('accessibility'):metrics['aria_snapshot']=page.locator('body').aria_snapshot(timeout=ms())[:16000]
                    if a.get('checks'):
                        metrics['checks']=[]
                        for check in a['checks'][:40]:
                            loc=page.locator(check['selector']);kind=check['kind'];expected=check.get('expected')
                            if kind in ('color','spacing'):
                                metrics['checks'].append(page.evaluate(a['checks_js'],check))
                                continue
                            if kind=='visible':actual=loc.first.is_visible()
                            elif kind=='count':actual=loc.count()
                            elif kind=='text':actual=loc.first.inner_text(timeout=ms())
                            elif kind=='value':actual=loc.first.input_value(timeout=ms())
                            elif kind=='attribute':actual=loc.first.get_attribute(check['attribute'],timeout=ms())
                            else:raise ValueError('unknown browser check '+kind)
                            metrics['checks'].append({'kind':kind,'selector':check['selector'],'expected':expected,'actual':actual,'pass':actual==expected})
                    if a.get('dom'):
                        metrics['dom']=page.evaluate('''()=>Array.from(document.querySelectorAll('body *')).slice(0,300).map(e=>{let r=e.getBoundingClientRect(),s=getComputedStyle(e);return {tag:e.tagName,id:e.id,role:e.getAttribute('role'),rect:[r.x,r.y,r.width,r.height],color:s.color,background:s.backgroundColor,font_size:s.fontSize,overflow:[e.scrollWidth>e.clientWidth,e.scrollHeight>e.clientHeight],visible:s.visibility!=='hidden'&&s.display!=='none'}})''')
                    shot=None
                    if a.get('screenshot'):
                        raw=page.locator(a['selector']).screenshot(timeout=ms()) if a.get('selector') else page.screenshot(full_page=bool(a.get('full_page')),timeout=ms())
                        if len(raw)>8_000_000:raise ValueError('screenshot too large')
                        shot=base64.b64encode(raw).decode('ascii')
                    return {'title':page.title(),'text':text,'url':page.url,'tabs':[x.url for x in ctx.pages],'blocked':blocked,'console':logs,'errors':errors,'requests':requests,'profile':metrics,'evals':evals,'screenshot':shot}
                if not persistent:return step(a,True)
                first=True
                while True:
                    try:
                        if a.get('close'):
                            print(json.dumps({'kind':'result','ok':True,'result':{'closed':True}}),flush=True);return None
                        result=step(a,first)
                        print(json.dumps({'kind':'result','ok':True,'result':result},ensure_ascii=True),flush=True)
                    except Exception as e:
                        print(json.dumps({'kind':'result','ok':False,'error':str(e)[:2000]}),flush=True)
                        # Browser state after a failing step is not assumed valid.
                        return None
                    first=False
                    if not select.select([sys.stdin.buffer],[],[],180)[0]:return None
                    raw=sys.stdin.buffer.readline(1_000_001)
                    if not raw or len(raw)>1_000_000:return None
                    a=json.loads(raw)
            finally:browser.close()
    finally:
        if proc is not None:
            try:
                import signal;os.killpg(proc.pid,signal.SIGTERM);proc.wait(timeout=2)
            except (OSError,subprocess.TimeoutExpired):
                try:os.killpg(proc.pid,signal.SIGKILL)
                except OSError:pass

if __name__=='__main__':
    try:
        if len(sys.argv)>1 and sys.argv[1]=='--pipe':a=json.loads(sys.stdin.buffer.readline(1_000_001))
        else:a=json.loads(Path('/work/request.json').read_text())
        persistent=bool(a.get('persistent')) and len(sys.argv)>1
        result=main(a,persistent)
        if persistent:sys.exit(0)
        if len(sys.argv)==1 and result.get('screenshot'):
            Path('/work/screenshot.png').write_bytes(base64.b64decode(result.pop('screenshot')))
        print(json.dumps({'kind':'result','ok':True,'result':result},ensure_ascii=True),flush=True)
    except Exception as e:print(json.dumps({'kind':'result','ok':False,'error':str(e)[:2000]}),flush=True)
