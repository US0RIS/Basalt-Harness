"""Authenticated evaluation job manager. One active experiment, persisted results."""
from __future__ import annotations
import json, threading, time, uuid, os
from pathlib import Path
from .evals import run_eval, CONDITIONS

class EvaluationManager:
    def __init__(self,h):
        self.h=h;self.root=h.cfg.data_path/'evaluations';self.root.mkdir(exist_ok=True)
        self.lock=threading.RLock();self.active=None
        for p in self.root.glob('*/job.json'):
            try:
                row=json.loads(p.read_text(encoding='utf-8'))
                if row['status'] in ('queued','running'):row['status']='interrupted';self._write(row)
            except (OSError,ValueError,KeyError):continue
    def _write(self,row):
        p=self.root/row['id']/'job.json';tmp=p.with_suffix('.tmp')
        tmp.write_text(json.dumps(row,indent=2),encoding='utf-8');os.replace(tmp,p)
    def get(self,id):
        if len(id)!=32 or any(c not in '0123456789abcdef' for c in id):return None
        with self.lock:
            p=self.root/id/'job.json'
            if not p.exists():return None
            row=json.loads(p.read_text(encoding='utf-8'));summary=p.parent/'summary.json'
            if summary.exists():row['summary']=json.loads(summary.read_text(encoding='utf-8'))
            return row
    def list(self):
        with self.lock:
            return sorted([json.loads(p.read_text(encoding='utf-8')) for p in self.root.glob('*/job.json')],key=lambda r:r['started'],reverse=True)[:100]
    def start(self,body):
        conditions=body.get('conditions',['raw','full']);repeats=body.get('repeats',1);seed=body.get('seed',2026);budget=body.get('compute_tokens');only=body.get('only')
        if not isinstance(conditions,list) or not conditions or any(c not in CONDITIONS for c in conditions) or len(set(conditions))!=len(conditions):raise ValueError('invalid conditions')
        if type(repeats)!=int or not 1<=repeats<=20 or type(seed)!=int:raise ValueError('invalid repeats or seed')
        if budget is not None and (type(budget)!=int or not 1<=budget<=1000000):raise ValueError('invalid compute_tokens')
        if only is not None and (not isinstance(only,list) or any(not isinstance(x,str) for x in only)):raise ValueError('invalid task filter')
        with self.lock:
            if self.active:raise ValueError('an evaluation is already running')
            id=uuid.uuid4().hex;folder=self.root/id;folder.mkdir();cancel=threading.Event()
            row={'id':id,'status':'queued','started':time.time(),'conditions':conditions,'repeats':repeats,'seed':seed,'compute_tokens':budget,'only':only,'trials':0}
            self._write(row)
            def run():
                def log(line):
                    with self.lock:row['last_event']=self.h.redactor(str(line));row['trials']+=1;self._write(row)
                try:
                    with self.lock:row['status']='running';self._write(row)
                    run_eval(self.h,conditions,repeats,folder,only=only,log=log,seed=seed,compute_tokens=budget,cancel=cancel)
                    row['status']='cancelled' if cancel.is_set() else 'completed'
                except Exception as e:row.update(status='error',error=self.h.redactor(str(e)))
                finally:
                    with self.lock:row['finished']=time.time();self._write(row);self.active=None
            worker=threading.Thread(target=run,name='evaluation-'+id,daemon=True);self.active=(id,cancel,worker);worker.start();return id
    def cancel(self,id):
        with self.lock:
            if not self.active or self.active[0]!=id:return False
            self.active[1].set();return True
    def close(self):
        with self.lock:active=self.active
        if active:active[1].set();active[2].join(timeout=10)
