"""Operator-authored, frozen acceptance criteria. Never inserted in solver context.

The operator provides an external JSON manifest keyed by the exact objective hash.
Only public requirement labels are disclosed; expected values stay in host memory.
Candidate code is evaluated one input at a time in the same strong Docker grader
used by real-model evaluations. This is a finite test, not a universal proof.
"""
from __future__ import annotations
import hashlib,json
from pathlib import Path
from .verification.base import Check, DET, EXECUTED
from .tools import safe_path, ArgError
from .secure_fs import read_bytes as bounded_read


def select(path,workspace,request):
    if not path:return None
    p=Path(path).resolve(strict=True);root=Path(workspace).resolve()
    if root==p or root in p.parents:raise ValueError('acceptance manifest must be outside writable workspace')
    if p.stat().st_size>2_000_000:raise ValueError('acceptance manifest too large')
    d=json.loads(p.read_text(encoding='utf-8')); key=hashlib.sha256(request.encode()).hexdigest()
    item=d.get('objectives',{}).get(key)
    if item is None:return None
    if not isinstance(item,list) or not item or len(item)>100:raise ValueError('acceptance checks must be a nonempty bounded list')
    ids=set()
    for c in item:
        if not isinstance(c,dict) or not isinstance(c.get('id'),str) or not c['id'] or c['id'] in ids or c.get('kind') not in ('answer_exact','answer_json','file_sha256','file_contains','python_function'):
            raise ValueError('invalid or duplicate acceptance criterion')
        ids.add(c['id'])
        if c['kind'] in ('answer_exact','answer_json','file_sha256','file_contains') and 'expected' not in c:raise ValueError('missing expected value')
        if c['kind'].startswith('file_') and not isinstance(c.get('path'),str):raise ValueError('missing file path')
        if c['kind']=='python_function':
            if not isinstance(c.get('function'),str) or not c['function'].isidentifier() or not isinstance(c.get('cases'),list) or not c['cases'] or len(c['cases'])>100 or any(not isinstance(x,list) or len(x)!=2 for x in c['cases']):raise ValueError('invalid function cases')
    return item


def check_all(criteria, answer, workspace, provider):
    from .evals import _eval_provider,_function_cases,EvaluationUnavailable
    out=[]
    for c in criteria or []:
        cid='operator:'+c['id'];kind=c['kind'];method=EXECUTED if kind=='python_function' else DET
        status='fail';detail='operator criterion not satisfied'
        try:
            if kind=='answer_exact':ok=answer.strip()==str(c['expected']).strip()
            elif kind=='answer_json':
                from .eval_tasks import strict_json,same_json
                ok=same_json(strict_json(answer.strip()),c['expected'])
            elif kind.startswith('file_'):
                p=safe_path(Path(workspace),c['path'])
                if not p.is_file() or p.stat().st_size>8_000_000:raise OSError('file missing or exceeds read budget')
                data=bounded_read(workspace,p,8_000_000)
                ok=hashlib.sha256(data).hexdigest()==c['expected'] if kind=='file_sha256' else str(c['expected']) in data.decode('utf-8',errors='replace')
            else:
                token=_eval_provider.set(provider)
                try:ok=_function_cases(answer,c['function'],c['cases'])
                finally:_eval_provider.reset(token)
            status='pass' if ok else 'fail';detail='operator criterion satisfied' if ok else detail
        except EvaluationUnavailable:status='unavailable';detail='independent code grader unavailable'
        except (ValueError,TypeError,OSError,ArgError):pass
        # No expected values, test source, or hidden input is placed in repair prompts.
        out.append(Check(cid,method,status,detail,provider='operator_acceptance',covers_objective=True))
    return out
