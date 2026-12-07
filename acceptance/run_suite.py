"""Execute reproducible acceptance stages against an actual configured engine.
Every stage retains stdout/stderr, status and duration. Infrastructure unavailability
is not a successful acceptance. No scripted model substitutes for live trials.
"""
from __future__ import annotations
import argparse,json,subprocess,sys,time
from pathlib import Path
from harness.config import Config
from harness.adapters import make_adapter


def main():
    p=argparse.ArgumentParser();p.add_argument('--config',required=True);p.add_argument('--out',required=True);p.add_argument('--stages',default='A,B,C,D,E,F,G,H');p.add_argument('--tuning-configs',nargs='*',default=[]);p.add_argument('--repeats',type=int,default=3);p.add_argument('--lengths',default='8192,16384,32768,65536,131072,262144,524288');p.add_argument('--visual-assets',default=None);p.add_argument('--timeout',type=int,default=14400);a=p.parse_args()
    out=Path(a.out).resolve();out.mkdir(parents=True,exist_ok=False);config=str(Path(a.config).resolve(strict=True));cfg=Config.load(config)
    # Use a separate state and workspace for acceptance. Never edit operator project.
    import dataclasses
    d=dataclasses.asdict(cfg);d.update(workspace=str(out/'workspace'),data_dir=str(out/'state'),acceptance_manifest='');d['policy'].update(exec_unsandboxed='deny',external='deny',shell='deny',overwrite='allow');d['interop']={}
    # Avoid writing credentials in generated configuration. The child can use environment-provided key.
    import os
    env=dict(os.environ);env['HARNESS_API_KEY']=cfg.api_key
    d['api_key']='';d['web']['brave_api_key']='';d['roles']={};d['reviewer_model']='';d['web']['search_provider']='none'
    for k in ('HARNESS_WORKSPACE','HARNESS_DATA_DIR','HARNESS_CONFIG'):env.pop(k,None)
    conf=out/'acceptance-config.json';conf.write_text(json.dumps(d,indent=2),encoding='utf-8')
    manifest={'stages':{},'engine_probe':None,'note':'Exit code indicates execution, not proof of semantic acceptance; inspect recorded criteria. D is a host recovery regression, not a live-engine OS restart.'}
    stages=a.stages.split(',');allowed=set('ABCDEFGH')
    if not stages or set(stages)-allowed:raise ValueError('stages must be comma-separated A–H')
    live=bool(set(stages)&set('ABCFG H'.replace(' ','')))
    if live:
        ad=make_adapter(cfg)
        try:
            caps=ad.probe();manifest['engine_probe']={'backend':caps.backend,'reachable':caps.reachable,'model_present':caps.model_present,'version':caps.version,'context':caps.model_context_length};live=caps.reachable and caps.model_present
        except Exception as e:live=False;manifest['engine_probe']={'error':str(e)}
        finally:
            if hasattr(ad,'close'):ad.close()
    def save(): (out/'acceptance-summary.json').write_text(json.dumps(manifest,indent=2),encoding='utf-8')
    def run(stage,argv,needs_live=True):
        if stage not in stages:return
        if needs_live and not live:manifest['stages'][stage]={'status':'blocked','reason':'configured real model unavailable'};save();return
        start=time.monotonic();log=out/(stage+'.log');print('Running stage',stage,flush=True)
        try:
            with log.open('w',encoding='utf-8') as f:r=subprocess.run([sys.executable,*argv],stdout=f,stderr=subprocess.STDOUT,timeout=a.timeout,env=env)
            content=log.read_text(encoding='utf-8',errors='replace')
            manifest['stages'][stage]={'status':'executed' if r.returncode==0 else 'failed','exit_code':r.returncode,'seconds':time.monotonic()-start,'log':log.name,'reported_skips':('skipped=' in content),'semantic_acceptance':'not automatically certified'}
        except subprocess.TimeoutExpired:manifest['stages'][stage]={'status':'timeout','seconds':time.monotonic()-start,'log':log.name}
        save()
    h=['-m','harness','--config',str(conf)]
    run('A',h+['eval','--conditions','raw,prompt,tools,tools_verify,full,full_no_review,full_no_repair,full_fixed_profile','--repeats',str(a.repeats),'--out',str(out/'reasoning')])
    run('B',['-m','acceptance.visual_demo','--config',str(conf),'--out',str(out/'visual')]+(['--assets',a.visual_assets] if a.visual_assets else []))
    run('C',h+['bench-context','--lengths',a.lengths,'--out',str(out/'context')])
    run('D',['-m','unittest','tests.test_continuation.RecoveryAndAdmission','-v'],False)
    run('E',['-m','unittest','tests.test_sandbox_security','tests.test_v030','tests.test_completion_v030','-v'],False)
    if 'F' in stages:
        if len(a.tuning_configs)<2:manifest['stages']['F']={'status':'blocked','reason':'baseline and candidate configuration files required'};save()
        else:run('F',h+['tune',*a.tuning_configs,'--out',str(out/'tune')])
    run('G',h+['run','Hello','--json'])
    run('H',h+['eval','--conditions','raw,prompt,tools,tools_verify,full','--repeats',str(a.repeats),'--compute-tokens','8192','--out',str(out/'fixed-compute')])
    save();return 0 if all(v['status']=='executed' for v in manifest['stages'].values()) else 2
if __name__=='__main__':raise SystemExit(main())
