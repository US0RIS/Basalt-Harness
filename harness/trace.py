"""Read-only recorded trace export/replay. Never execute historical tools.
Exports a transaction-consistent SQLite snapshot without opening Store (which
performs recovery on startup). Default mode omits user/model/tool content.
"""
from __future__ import annotations
import hashlib,json,os,sqlite3,tempfile,time
from contextlib import closing
from pathlib import Path
from .security import Redactor
from . import __version__

FORMAT='basalt-recorded-trace-v1'
TABLES={
    'tasks':('id','id,session_id,route,status,created,finished,mode,profile,verification_status'),
    'events':('task_id','id,ts,session_id,task_id,kind'),
    'runs':('task_id','id,task_id,purpose,model,backend,prompt_version,harness_version,prompt_tokens,completion_tokens,est_prompt_tokens,ttft,total_s,prefill_tps,decode_tps,finish_reason,ts,thinking_chars,role'),
    'tool_calls':('task_id','id,task_id,tool,action_class,decision,status,exit_code,started,ended'),
    'verifications':('task_id','id,task_id,candidate_version,check_id,method,status,ts'),
    'artifacts':('task_id','id,task_id,sha,size,created,kind'),
    'checkpoints':('task_id','id,task_id,seq,ts'),
    'candidates':('task_id','id,task_id,version,contract_version,sha,created'),
    # SPEC 14: reproducibility manifest, artifact (file) changes with their pre-image hashes, evidence-backed progress.
    'repro_manifests':('task_id','task_id,sha,ts'),
    'file_snapshots':('task_id','id,task_id,call_id,tool,checkpoint_seq,path,existed,sha,size,ts'),
    'progress_log':('task_id','id,task_id,checkpoint_seq,ts,units_done,units_total,evidence,fraction'),
}
# Hidden acceptance/verifier code/checkpoint state never exported. Content opt-in
# is intentionally separate; stored redaction is best effort, not anonymization.
CONTENT={'tasks':',request,contract,budget,result','events':',data','runs':',settings','tool_calls':',args,output,provenance,artifacts','verifications':',detail','candidates':',content','repro_manifests':',manifest'}


def _canonical(obj):return json.dumps(obj,sort_keys=True,separators=(',',':'),ensure_ascii=True,allow_nan=False).encode('ascii')


def export_trace(db_path,task_id,out,*,include_content=False,redactor=None):
    db_path=Path(db_path).resolve(strict=True);out=Path(out).absolute();out.parent.mkdir(parents=True,exist_ok=True)
    if out.exists():raise FileExistsError('trace export refuses to overwrite existing files')
    r=redactor or Redactor();fd,tmp=tempfile.mkstemp(dir=out.parent,prefix='.trace-');prev='0'*64;count=0
    try:
        with closing(sqlite3.connect(db_path.as_uri()+'?mode=ro',uri=True)) as db,os.fdopen(fd,'wb') as f:
            fd=None;db.row_factory=sqlite3.Row;db.execute('PRAGMA query_only=ON');db.execute('BEGIN')
            if not db.execute('SELECT id FROM tasks WHERE id=?',(task_id,)).fetchone():raise ValueError('task not found')
            def write(payload):
                nonlocal prev,count
                record={'previous':prev,'payload':payload};digest=hashlib.sha256(_canonical(record)).hexdigest();record['sha256']=digest
                f.write(_canonical(record)+b'\n');prev=digest;count+=1
            write({'type':'manifest','format':FORMAT,'harness_version':__version__,'task_id':task_id,'created':time.time(),'content_included':include_content,'replay':'recorded data only'})
            for table,(key,columns) in TABLES.items():
                fields=columns+(CONTENT.get(table,'') if include_content else '')
                for row in db.execute(f'SELECT {fields} FROM {table} WHERE {key}=? ORDER BY rowid',(task_id,)):
                    write({'type':table,'record':r.deep(dict(row))})
            write({'type':'end','records_before_end':count});f.flush();os.fsync(f.fileno())
        # Publish without clobbering an existing destination.
        os.link(tmp,out)
        return {'path':str(out),'records':count,'sha256_chain_tip':prev,'content_included':include_content}
    finally:
        if fd is not None:os.close(fd)
        try:os.unlink(tmp)
        except FileNotFoundError:pass


def replay_trace(path,*,emit=None):
    prev='0'*64;count=0;counts={};manifest=None;ended=False
    with Path(path).open('rb') as f:
        while True:
            line=f.readline(32_000_001)
            if not line:break
            if len(line)>32_000_000 or ended:raise ValueError('oversized or trailing trace record')
            record=json.loads(line);digest=record.pop('sha256',None)
            if record.get('previous')!=prev or digest!=hashlib.sha256(_canonical(record)).hexdigest():raise ValueError('trace checksum chain mismatch')
            payload=record['payload'];kind=payload['type'];prev=digest
            if not count:
                if kind!='manifest' or payload.get('format')!=FORMAT:raise ValueError('invalid trace manifest')
                manifest=payload
            elif kind=='end':
                if payload.get('records_before_end')!=count:raise ValueError('invalid trace end count')
                ended=True
            elif kind not in TABLES:raise ValueError('unknown trace record')
            else:
                counts[kind]=counts.get(kind,0)+1
                if emit:emit(payload) # data only, never a dispatch instruction
            count+=1
    if not ended:raise ValueError('truncated trace')
    return {'manifest':manifest,'records':count,'counts':counts,'sha256_chain_tip':prev,'executed_tools':0}
