"""Staged, quality-gated configuration comparisons. No automatic deployment.
Real trials on caller-supplied configurations; never infer model identity from a name.
"""
from __future__ import annotations
import hashlib,json,statistics,time,random
from pathlib import Path
from .adapters import make_adapter
from .config import Config
from .evals import build_tasks
from .hardware import ResourceMonitor,ram_bytes

PROFILES=('responsiveness','generation','coding','context','memory','reasoning','balanced')
# Unknown engine parameters cannot be certified as behavior-preserving.
# These are resource/configuration knobs; all other differing settings require opt-in.
# Every name below is a real flag of Basalt engine v0.6.2 (`basalt.exe --list-flags` or `basalt.exe serve --help`).
# Basis for "output-preserving": engine docs (configuration/index.md "Drafting": output is exactly plain decoding's unless
# relaxed-drafting; running.md: caches only skip recomputation). It is still quality-gated by the A/B runner.
RESOURCE_OPTIONS={'host','port','max-running','kv-pool','no-pool','max-context','spec','drafter','suffix-draft','mtp-max-t','mtp-window',
                  'prompt-cache','prompt-cache-every','prompt-cache-root','checkpoint-pool-mib','conversation-cache-mib','conversation-cache-slots',
                  'conversation-cache-min-free-mib','conversation-cache-min-tokens','conversation-cache-disk-mib','conversation-cache-dir',
                  'expert-cache','ram-reserve-mib','vram-reserve-mib','vram-elastic','vram-segment-mib','resident-experts','resident-budget-gib',
                  'mmap-experts','resident-cpu-experts','shared-expert-arena','pool-workers','pool-affinity','adapt-every','adapt-swaps','adapt-decay',
                  'prefill','prefill-cpu-share','short-read','stall-seconds','vision','lazy'}
# Options that can change generated text/quality. Never applied unless the operator opts in, and always labelled.
BEHAVIOR_CHANGING_OPTIONS={'kv':'KV-cache precision (int8/q4_0/k8v4/k8v5/nvfp4) rounds attention state; engine docs recommend int8 but it is lossy',
                           'relaxed-drafting':'engine doc: Changes output','route-tail-skip':'engine doc: Changes output','route-prior':'engine doc: Changes output',
                           'rope-scaling':'changes every position rotation','rope-scale':'changes rotation','rope-freq-base':'changes rotation','rope-freq-scale':'changes rotation',
                           'reasoning-effort':'changes default thinking depth of every request','reasoning-budget-tokens':'caps/changes thinking of every request',
                           'answer-room':'changes tokens reserved after thinking','grammar':'changes constrained decoding of tools/JSON','no-grammar':'changes constrained decoding',
                           'temperature':'sampling default','top-p':'sampling default','top-k':'sampling default','min-p':'sampling default','seed':'sampling default'}


def classify_option(name):
    k=str(name).removeprefix('--')
    if k in BEHAVIOR_CHANGING_OPTIONS or k.startswith('yarn-'):return 'behavior-changing'
    return 'output-preserving' if k in RESOURCE_OPTIONS else 'unclassified'


# Seven optimization profiles (SPECIFICATION.md 12.1) mapped to real Basalt flags. 'safe' options are output-preserving
# resource/speed knobs; 'opt_in' options change behavior or precision and are applied only with allow_behavior_changes.
# Flags the installed engine/model does not accept are dropped with a recorded reason (never invented).
PROFILE_OPTIONS={
 'responsiveness':{'safe':{'max-running':2,'prompt-cache':12,'conversation-cache-mib':4096},'opt_in':{},
   'why':'fewer slots leaves more VRAM to the expert cache (lower TTFT); more prompt checkpoints and parked conversations make follow-up turns skip prefill'},
 'generation':{'safe':{'max-running':1},'opt_in':{},
   'why':'one slot: the 64-slot default spends ~4 GiB VRAM that the expert cache would otherwise hold (engine.log warning); drafting stays at engine default'},
 'coding':{'safe':{'max-running':2,'prompt-cache':12,'suffix-draft':4,'checkpoint-pool-mib':4096},'opt_in':{},
   'why':'agent loops resend long prefixes (checkpoints) and code repeats earlier text (prompt-lookup drafting)'},
 'context':{'safe':{'max-running':1,'max-context':262144},'opt_in':{'kv':'int8'},
   'why':'longest context; int8 KV (engine-recommended, lossy) roughly halves KV memory and is opt-in'},
 'memory':{'safe':{'max-running':1,'max-context':32768,'prompt-cache':2,'checkpoint-pool-mib':1024,'ram-reserve-mib':4096,'vision':'off'},'opt_in':{'kv':'int8'},
   'why':'smaller context/KV/checkpoints, larger RAM reserve, no vision sidecar; int8 KV is opt-in'},
 'reasoning':{'safe':{'max-running':2},'opt_in':{'reasoning-effort':'xhigh'},
   'why':'quality over speed: engine defaults for numerics; xhigh default thinking effort is behavior-changing and opt-in'},
 'balanced':{'safe':{'max-running':4,'prompt-cache':6},'opt_in':{},
   'why':'moderate slot count (no 64-slot VRAM cost), default checkpoints'}}


def profile_overrides(profile,known_flags=None,allow_behavior_changes=False):
    """Options for a profile, filtered to flags the installed engine lists. Returns (options, labels, skipped)."""
    if profile not in PROFILE_OPTIONS:raise ValueError('invalid optimization profile')
    spec=PROFILE_OPTIONS[profile];opts,labels,skipped={}, {}, []
    for tier,label in (('safe','output-preserving'),('opt_in','behavior-changing (opt-in)')):
        if tier=='opt_in' and not allow_behavior_changes:
            skipped+= [{'option':k,'reason':'behavior-changing; requires allow_behavior_changes'} for k in spec[tier]];continue
        for k,v in spec[tier].items():
            if known_flags is not None and '--'+k not in known_flags:skipped.append({'option':k,'reason':'flag not listed by installed engine'});continue
            opts[k]=v;labels[k]=label
    return opts,labels,skipped


def score(rows):
    valid=[r for r in rows if r.get('correct') is not None]
    if not valid or len(valid)!=len(rows):return None
    def mean(key):
        vals=[r[key] for r in valid if isinstance(r.get(key),(int,float))]
        return statistics.mean(vals) if vals else None
    def peak(key):
        vals=[r['resources'][key] for r in valid if isinstance(r.get('resources',{}).get(key),(int,float))]
        return max(vals) if vals else None
    return {'accuracy':sum(r['correct'] for r in valid)/len(valid),'median_seconds':statistics.median(r['seconds'] for r in valid),'mean_ttft':mean('ttft_s'),'mean_decode_tps':mean('decode_tps'),'sampled_peak_ram_gb':peak('sampled_peak_ram_gb'),'sampled_peak_vram_mb':max([g['sampled_peak_vram_mb'] for r in valid for g in r.get('resources',{}).get('gpus',[]) if isinstance(g.get('sampled_peak_vram_mb'),(int,float))],default=None),'coding_accuracy':statistics.mean(r['correct'] for r in valid if r.get('family')=='algorithm design') if any(r.get('family')=='algorithm design' for r in valid) else None,'context_accuracy':statistics.mean(r['correct'] for r in valid if r.get('family')=='context retention') if any(r.get('family')=='context retention' for r in valid) else None}


def _ranking(row,profile):
    inf=float('inf');v=lambda k:row[k] if row.get(k) is not None else inf
    neg=lambda k:-row[k] if row.get(k) is not None else inf
    latency=row['median_seconds']
    if profile=='responsiveness':return(v('mean_ttft'),latency)
    if profile=='generation':return(neg('mean_decode_tps'),latency)
    if profile=='memory':return(v('sampled_peak_ram_gb'),v('sampled_peak_vram_mb'),latency)
    if profile=='coding':return(neg('coding_accuracy'),latency)
    if profile=='context':return(neg('context_accuracy'),latency)
    if profile=='reasoning':return(-row['accuracy'],latency)
    return(latency,neg('mean_decode_tps'))


def _fingerprint(path,cache):
    p=Path(path).resolve(strict=True);st=p.stat();key=(str(p),st.st_size,st.st_mtime_ns)
    if key not in cache:
        h=hashlib.sha256()
        with p.open('rb') as f:
            while chunk:=f.read(4*1024*1024):h.update(chunk)
        if (p.stat().st_size,p.stat().st_mtime_ns)!=(st.st_size,st.st_mtime_ns):raise ValueError('model/config changed during hashing')
        cache[key]=h.hexdigest()
    return cache[key]


def identity(c,cache):
    argv=c.basalt.get('launch_argv',[]);model=c.basalt.get('model_path');engine_config=c.basalt.get('config_path')
    for i,x in enumerate(argv[:-1]):
        if x=='--model':model=argv[i+1]
        elif x=='--config':engine_config=argv[i+1]
    local=_fingerprint(model,cache) if model and Path(model).is_file() else None
    stated=c.basalt.get('model_sha256')
    if local and stated and local.lower()!=str(stated).lower():raise ValueError('declared model SHA256 differs from file')
    return {'model_id':c.model,'local_package_sha256':local,'operator_declared_sha256':stated,'engine_config_sha256':_fingerprint(engine_config,cache) if engine_config else None,'backend':c.backend,'endpoint':c.base_url}


def launch_options(c):
    args=list(c.basalt.get('launch_argv',[]));out={str(k).removeprefix('--'):v for k,v in c.basalt.get('engine_options',{}).items()}
    for i,a in enumerate(args):
        if isinstance(a,str) and a.startswith('--'):
            k,sep,v=a[2:].partition('=');out[k]=v if sep else args[i+1] if i+1<len(args) and not str(args[i+1]).startswith('--') else True
    return {k:str(v) for k,v in out.items() if k not in ('model','config')}


def tune(config_paths,out,*,seed=2026,allow_behavior_changes=False,allow_unverified_identity=False,profile='balanced',log=print):
    if profile not in PROFILES:raise ValueError('invalid optimization profile')
    out=Path(out);out.mkdir(parents=True,exist_ok=True)
    candidates=[(str(p),Config.load(p)) for p in config_paths]
    if len(candidates)<2:raise ValueError('provide baseline and at least one candidate config')
    if len({n for n,c in candidates})!=len(candidates):raise ValueError('duplicate candidate configuration paths')
    base=candidates[0][1];cache={};identities={n:identity(c,cache) for n,c in candidates};base_id=identities[candidates[0][0]];base_opts=launch_options(base)
    for name,c in candidates:
        if (c.model,c.sampling,c.think)!=(base.model,base.sampling,base.think):raise ValueError('same model ID, sampling and think settings required: '+name)
        ident=identities[name]
        if base_id['local_package_sha256'] and ident['local_package_sha256'] and base_id['local_package_sha256']!=ident['local_package_sha256']:raise ValueError('different model packages: '+name)
        if not (base_id['local_package_sha256'] and ident['local_package_sha256']) and not allow_unverified_identity:raise ValueError('model package identity unavailable; supply local model_path or explicitly use --allow-unverified-identity')
        if ident['operator_declared_sha256'] and base_id['operator_declared_sha256'] and ident['operator_declared_sha256']!=base_id['operator_declared_sha256']:raise ValueError('different declared model identities')
        opts=launch_options(c);changed={k for k in set(opts)|set(base_opts) if opts.get(k)!=base_opts.get(k)}
        if not allow_behavior_changes and (changed-RESOURCE_OPTIONS or ident['engine_config_sha256']!=base_id['engine_config_sha256'] or c.backend!=base.backend):raise ValueError('unclassified or behavior-changing configuration difference in '+name+': '+str(sorted(changed-RESOURCE_OPTIONS)))
    # If two managed launch configurations connect to one already-running external server, neither config was applied.
    rows=[];stages=[];survivors=candidates
    for stage in range(2):
        tasks=[t for t in build_tasks(seed+stage*101) if 'software' not in t['family'] and 'repository' not in t['family'] and t['id']!='coin-12']
        if stage==0:tasks=tasks[:5]+[t for t in tasks if t['family']=='algorithm design'][:1]
        if profile=='context':
            from .evals import make_probe
            limit=min(c.num_ctx-c.reserve_output for _,c in candidates)
            for length in (min(8192,limit),min(32768,limit)):
                if length<512:continue
                prompt,check,_=make_probe('distributed',random.Random(seed+length+stage),int((length-250)*3.5),.5)
                tasks.append({'id':f'context-{length}-{stage}','family':'context retention','prompt':prompt,'check':check})
        stage_rows={};ordered=survivors[:];random.Random(seed+stage).shuffle(ordered)
        for name,c in ordered:
            ad=make_adapter(c);results=[]
            try:
                if c.backend=='basalt' and c.basalt.get('auto_start') and ad._connect().reachable:raise RuntimeError('managed candidate endpoint already running; cannot establish candidate configuration')
                caps=ad.probe()
                if not caps.reachable or not caps.model_present:raise RuntimeError('model unavailable')
                if c.backend=='basalt' and c.basalt.get('auto_start') and not ad.inventory()['managed']:raise RuntimeError('candidate engine was not launched by tuner')
                ad.chat([{'role':'user','content':'Reply ready.'}],max_tokens=16)
                for task in tasks:
                    start=time.perf_counter()
                    try:
                        with ResourceMonitor() as monitor:
                            r=ad.chat([{'role':'user','content':task['prompt']}]);elapsed=time.perf_counter()-start
                        row={'stage':stage,'config':name,'task':task['id'],'family':task['family'],'correct':bool(task['check'](r.content)),'seconds':elapsed,**r.metrics(),'resources':monitor.summary(),'backend_version':caps.version}
                    except Exception as e:row={'stage':stage,'config':name,'task':task['id'],'family':task['family'],'correct':None,'seconds':time.perf_counter()-start,'error':str(e)}
                    rows.append(row);results.append(row);log(f"stage {stage+1} {name} {task['id']}: {row['correct']}")
                    with (out/'trials.jsonl').open('a',encoding='utf-8') as f:f.write(json.dumps(row,default=str)+'\n')
            except Exception as e:
                row={'stage':stage,'config':name,'error':str(e),'correct':None};results.append(row);rows.append(row)
                with (out/'trials.jsonl').open('a',encoding='utf-8') as f:f.write(json.dumps(row)+'\n')
            finally:
                if hasattr(ad,'close'):ad.close()
            stage_rows[name]=score(results)
        baseline=stage_rows.get(candidates[0][0]);stages.append(stage_rows)
        if baseline is None:break
        viable=[(n,c) for n,c in survivors if stage_rows[n] and stage_rows[n]['accuracy']>=baseline['accuracy']]
        viable.sort(key=lambda nc:_ranking(stage_rows[nc[0]],profile));survivors=[candidates[0]]+[nc for nc in viable if nc[0]!=candidates[0][0]][:max(1,len(viable)//2)]
    final=stages[-1];baseline=final.get(candidates[0][0]);eligible=[(n,x) for n,x in final.items() if x and baseline and x['accuracy']>=baseline['accuracy']]
    recommendation=min(eligible,key=lambda a:_ranking(a[1],profile))[0] if len(stages)==2 and eligible else None
    report={'seed':seed,'profile':profile,'identities':identities,'stages':stages,'recommendation':recommendation,'behavior_changes_authorized':allow_behavior_changes,'unverified_identity_authorized':allow_unverified_identity,'note':'Screening only, not a statistical proof of quality parity. Local file hashes do not prove an external server loaded those bytes. Coding profile uses algorithm tasks, not autonomous coding throughput. Context profile uses estimated sizes. System sample peaks are not exact or process-specific. No config automatically applied.'}
    (out/'summary.json').write_text(json.dumps(report,indent=2),encoding='utf-8');return report


def _wait_ram(free_before,log,timeout=120):
    """Block until available RAM is back to ~90% of what it was before the first launch (or timeout)."""
    end=time.time()+timeout
    while time.time()<end:
        free=ram_bytes()[1] or 0
        if free>=0.9*free_before:return
        time.sleep(3)
    log('warning: available RAM did not recover before launch (%.1f GB vs %.1f GB)'%((ram_bytes()[1] or 0)/2**30,free_before/2**30))


def run_ab(config_path,out_path,*,profile='generation',allow_behavior_changes=False,workloads=None,repeats=1,seed=2026,
           context=65536,long_chars=70_000,log=print,extra_default=None):
    """Sequential managed-launch A/B: engine defaults vs a tuned profile on identical deterministic workloads.

    The port must be free (the runner refuses to touch a process it did not start). Each candidate: validated launch ->
    readiness -> warm-up -> workloads (greedy, thinking off) -> resource snapshots -> stop. Quality is reported next to
    speed; temperature-0 output hashes are compared across candidates.
    """
    import copy
    from .basalt_backend import BasaltAdapter
    from .bench import build_items,run_items,summarize,WORKLOADS
    cfg=Config.load(config_path)
    if cfg.backend!='basalt':raise ValueError('run_ab requires backend=basalt')
    items=build_items(seed,long_chars,which=workloads or WORKLOADS)
    probe_ad=BasaltAdapter(cfg);info=probe_ad.inspect_installation();known=set(info.get('flags',[]))
    opts,labels,skipped=profile_overrides(profile,known,allow_behavior_changes)
    base={'max-context':context};base.update(extra_default or {})
    candidates=[('default',dict(base),{'max-context':'required by workloads'}),('tuned:'+profile,{**base,**opts},labels)]
    results={};started=time.time();free_before=ram_bytes()[1] or 0
    for name,options,lab in candidates:
        c=copy.deepcopy(cfg);c.vision=False;c.num_ctx=context;c.reserve_output=min(c.reserve_output,context//4)
        c.basalt['engine_options']=options;c.basalt['launch_argv']=[];c.basalt['auto_start']=True
        ad=BasaltAdapter(c);argv=ad.native_launch_argv(inspection=info)
        log(f'[{name}] launching: '+' '.join(argv[1:]))
        ms=ad._make_managed(argv);entry={'options':options,'labels':lab,'argv':argv}
        try:
            for attempt in (1,2):   # the engine needs ~25 GB of host RAM; wait for the previous candidate's memory to return, retry once
                _wait_ram(free_before,log);t0=time.time()
                try:ms.start();break
                except Exception as e:
                    entry.setdefault('startup_failures',[]).append(str(e)[:300]);log(f'[{name}] start attempt {attempt} failed: {e}')
                    if attempt==2:raise
                    ms=ad._make_managed(argv)
            entry['startup_s']=round(time.time()-t0,1);ad._managed=ms
            caps=ad.probe();entry['server']={'version':caps.version,'max_context':caps.model_context_length,'features':{k:caps.features.get(k) for k in ('speculative_decoding','expert_cache','kv','total_slots')}}
            ad.chat([{'role':'user','content':'Reply ready.'}],max_tokens=16,think=False)   # warm-up, excluded
            rows=[]
            with ResourceMonitor(1.0) as mon:
                for rep in range(repeats):   # fresh long-context needle per repeat so no repeat is served from the prefix cache
                    rows+=run_items(ad,build_items(seed+rep*7,long_chars,which=workloads or WORKLOADS),repeats=1,rep_offset=rep,log=log)
            entry.update(rows=rows,summary=summarize(rows),resources=mon.summary(),snapshot=ad.resource_snapshot(0),process=ad.process_stats(),
                         native_metrics=ad.metrics_report(),gpu=ad.gpu_stats())
        except Exception as e:
            entry['error']=f'{type(e).__name__}: {e}'
            log(f'[{name}] FAILED: {e}')
        finally:
            entry['stop']=ms.stop();ad._managed=None
        results[name]=entry
    a,b=results.get('default',{}),results.get('tuned:'+profile,{})
    cmp={}
    if a.get('rows') and b.get('rows'):
        ha={(r['id'],r['rep']):r.get('output_sha256') for r in a['rows']};hb={(r['id'],r['rep']):r.get('output_sha256') for r in b['rows']}
        cmp['identical_output_fraction']=sum(1 for k in ha if ha[k] and ha[k]==hb.get(k))/len(ha)
        sa,sb=a['summary'],b['summary']
        cmp['accuracy']={'default':sa['overall']['accuracy'],'tuned':sb['overall']['accuracy']}
        for k in ('median_decode_tps','median_ttft_s','median_prefill_tps','median_seconds'):
            cmp[k]={kind:{'default':sa['by_kind'][kind].get(k),'tuned':sb['by_kind'].get(kind,{}).get(k)} for kind in sa['by_kind']}
        pv=lambda e:max([g['sampled_peak_vram_mb'] for g in e.get('resources',{}).get('gpus',[]) if g.get('sampled_peak_vram_mb')],default=None)
        cmp['sampled_peak_vram_mb']={'default':pv(a),'tuned':pv(b)}
        cmp['sampled_peak_ram_gb']={'default':a['resources'].get('sampled_peak_ram_gb'),'tuned':b['resources'].get('sampled_peak_ram_gb')}
    report={'profile':profile,'seed':seed,'allow_behavior_changes':allow_behavior_changes,'skipped_options':skipped,'candidates':results,'comparison':cmp,
            'wall_clock_s':round(time.time()-started,1),
            'note':'Small screening A/B on one machine: not a statistical proof. VRAM/RAM peaks are whole-system nvidia-smi/psutil samples (measured, not per-process). Quality = deterministic answer checks, temperature 0. Default = engine defaults plus only the context size the workloads need.'}
    Path(out_path).parent.mkdir(parents=True,exist_ok=True)
    Path(out_path).write_text(json.dumps(report,indent=2,default=str),encoding='utf-8',newline='\n');return report
