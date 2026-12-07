"""Live-model visual acceptance runner. Execute from repository root with python -m acceptance.visual_demo.
Trace evidence is not semantic proof. An operator must inspect screenshots and functionality.
"""
import argparse,json,shutil,time
from pathlib import Path
from harness.config import Config
from harness.orchestrator import Harness
from harness.permissions import deny_all


def main():
    p=argparse.ArgumentParser();p.add_argument('--config',required=True);p.add_argument('--out',required=True);p.add_argument('--assets',help='trusted directory of project-local assets to copy into workspace');p.add_argument('--objective',default='Create a fully rendered, highly detailed medieval castle environment using Three.js, built entirely from voxel-style geometry.');a=p.parse_args()
    out=Path(a.out).resolve();out.mkdir(parents=True,exist_ok=False)
    cfg=Config.load(a.config)
    if not cfg.web.get('enable_browser') or cfg.web.get('browser_provider','docker')!='docker':raise SystemExit('Enable the isolated browser container before running acceptance.')
    # Explicit disposable workspace for this acceptance run; no pre-existing user files.
    cfg.workspace=str(out/'workspace');cfg.data_dir=str(out/'state');cfg.policy.update({'overwrite':'allow','exec_unsandboxed':'deny','external':'deny','shell':'deny','test_modify':'deny'})
    if a.assets:
        from harness.secure_fs import read_bytes,replace_bytes
        src=Path(a.assets).resolve(strict=True);dest=cfg.workspace_path/'project';dest.mkdir()
        total=0
        for asset in sorted(src.rglob('*')):
            if asset.is_symlink():raise ValueError('linked acceptance asset forbidden')
            if not asset.is_file():continue
            data=read_bytes(src,asset,8_000_000);total+=len(data)
            if total>64_000_000:raise ValueError('acceptance asset bundle exceeds 64 MB')
            replace_bytes(dest,asset.relative_to(src),data,create=True)
    h=Harness(cfg,approver=deny_all)
    try:
        caps=h.probe()
        if not caps.reachable or not caps.model_present:raise RuntimeError('live inference model unavailable')
        sid=h.store.new_session('visual acceptance');start=time.perf_counter()
        result=h.ask(sid,a.objective+("\nUse the pre-provided offline assets under project/; do not access the network." if a.assets else ""),mode='software',profile='max',on_event=lambda k,v: print(k,str(v)[:500]))
        tid=result.task_id;calls=[dict(x) for x in h.store.task_tool_calls(tid)];runs=[dict(x) for x in h.store.last_runs(task_id=tid)];artifacts=[]
        for item in h.store.task_artifacts(tid):
            item=dict(item);path=Path(item['path']);item['exported']=None
            if path.is_file() and path.parent.resolve()==(h.store.dir/'artifacts').resolve() and path.name.startswith('shot-'):
                from harness.visual import read_screenshot
                try:
                    data=read_screenshot(h.store,tid,item['id']);target=out/path.name;target.write_bytes(data);item['exported']=target.name
                except (OSError,ValueError):pass
            artifacts.append(item)
        cursor=0
        with (out/'trace.jsonl').open('w',encoding='utf-8') as f:
            while batch:=h.store.events_since(cursor,tid,500):
                for e in batch:f.write(json.dumps(e,default=str)+'\n')
                cursor=batch[-1]['id']
        successful=[c for c in calls if c['tool'] in ('browser_render','visual_app') and c['status']=='ok'];writes=[c for c in calls if c['tool'] in ('fs_write','apply_patch') and c['status']=='ok'];shots=[i for i in artifacts if i['exported']]
        revised=any(first['ended']<=w['started']<=last['started'] for first in successful for last in successful for w in writes)
        summary={'objective':a.objective,'task_id':tid,'status':result.status,'verification':result.verification_status,'elapsed_s':time.perf_counter()-start,'successful_browser_calls':len(successful),'screenshots':len(shots),'write_between_renders':revised,'trace_evidence':'present' if len(shots)>=2 and revised else 'insufficient','semantic_acceptance':'requires independent human or objective verifier review','answer':result.answer,'calls':calls,'runs':runs,'artifacts':artifacts}
        (out/'report.json').write_text(json.dumps(summary,indent=2,default=str),encoding='utf-8')
        print('Trace:',out/'report.json');return 0 if summary['trace_evidence']=='present' else 2
    finally:h.close()
if __name__=='__main__':raise SystemExit(main())
