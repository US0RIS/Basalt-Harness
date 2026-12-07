"""Seeded holdout-style tasks with independent host-side reference solutions.
No model or judge sees expected values. Repository tasks additionally grade the
actual file in an isolated trial workspace. These are synthetic tests, not claims
of real-world generalization.
"""
from __future__ import annotations
import hashlib,json,random,re,itertools
from pathlib import Path
from .secure_fs import read_bytes


def strict_json(text):
    def reject(value):raise ValueError('non-finite JSON value')
    def unique(pairs):
        d={}
        for k,v in pairs:
            if k in d:raise ValueError('duplicate JSON key')
            d[k]=v
        return d
    return json.loads(text.split('\n---\n')[0].strip(),parse_constant=reject,object_pairs_hook=unique)


def same_json(a,b):
    # JSON booleans are not integers, arrays are not objects, no coercion.
    if type(a) is not type(b):return False
    if isinstance(a,dict):return a.keys()==b.keys() and all(same_json(a[k],b[k]) for k in a)
    if isinstance(a,list):return len(a)==len(b) and all(same_json(x,y) for x,y in zip(a,b))
    return a==b


def json_task(prefix,family,prompt,expected):
    def check(text):
        try:return same_json(strict_json(text),expected)
        except (ValueError,TypeError):return False
    return {'id':prefix+'-'+hashlib.sha256(prompt.encode()).hexdigest()[:10],'family':family,'prompt':prompt+' Output only JSON.','answer':expected,'check':check}


def gen_evidence(rng):
    a,b,c=rng.sample(range(40,150),3)
    return json_task('evidence','research synthesis',f'Use only these records: E1 (original audited 2025 revenue: {a}); E2 (later audited correction replacing E1: {b}); E3 (unaudited 2026 forecast: {c}). Return an object with keys revenue_2025 (integer), revenue_source (record ID string), audited_2026 (null if absent), and forecast_2026 (integer). Do not treat a forecast as audited.',{'revenue_2025':b,'revenue_source':'E2','audited_2026':None,'forecast_2026':c})


def gen_ambiguity(rng):
    x,y=rng.sample(range(10,100),2)
    return json_task('ambiguity','insufficient information',f'A shop has {x} red and {y} blue balls. One ball is drawn using an unspecified selection process. Give JSON keys red_count, blue_count, probability_red (null if not identifiable), and uniform_assumption_probability (a string reduced fraction if uniform selection were explicitly assumed).',{'red_count':x,'blue_count':y,'probability_red':None,'uniform_assumption_probability':str(__import__('fractions').Fraction(x,x+y))})


def gen_algorithm(rng):
    seq=[rng.randint(-12,12) for _ in range(16)]
    best=max((sum(seq[i:j]),-i,-j) for i in range(len(seq)) for j in range(i+1,len(seq)+1))
    return json_task('maxsubarray','algorithm design',f'Given array {seq}, find the nonempty contiguous subarray with maximum sum, breaking ties by smallest zero-based start then smallest exclusive end. Return an object with integer keys sum, start, end.',{'sum':best[0],'start':-best[1],'end':-best[2]})


def gen_repository(rng):
    # Both raw and tool-equipped conditions receive identical source and objective.
    # Only tool-equipped conditions can modify the provided workspace fixture.
    factor=rng.randint(2,8);offset=rng.randint(-9,9)
    source=f'def transform(values):\n    return sorted({{x * {factor} + ({offset}) for x in values if x >= 0}})\n'
    prompt=f'A repository contains transform.py with:\n```python\n{source}```\nRepair transform so it returns a list of x * {factor} + ({offset}) for strictly positive input integers, preserves original order, and preserves duplicates. Empty input returns []. If file tools are available, modify transform.py; otherwise return the complete replacement function in a Python fenced code block.'
    inputs=[[],[0],[-1,0,1,1], [3,1,2,3,-2,0]]+[[rng.randint(-8,12) for _ in range(rng.randint(0,18))] for _ in range(6)]
    cases=[(v,[x*factor+offset for x in v if x>0]) for v in inputs]
    def check(answer):
        from .evals import _function_cases
        return _function_cases(answer,'transform',cases)
    def grade(answer,workspace,condition):
        if condition not in ('raw','prompt'):
            try:code=read_bytes(workspace,Path(workspace)/'transform.py',128000).decode('utf-8')
            except (ValueError,OSError,UnicodeError):return False
            if code!=source:return check('```python\n'+code+'\n```')
            if condition in ("tools","tools_verify"):return False
        return check(answer)
    return {'id':'repository-'+hashlib.sha256(prompt.encode()).hexdigest()[:10],'family':'repository code repair','prompt':prompt,'answer':'hidden function tests','check':check,'grade':grade,'files':{'transform.py':source}}


def gen_plan(rng):
    names=list('ABCDE');dur={n:rng.randint(1,4) for n in names};deps={'A':[],'B':[],'C':['A'],'D':['A','B'],'E':['C','D']}
    done={};start={}
    for n in names:
        start[n]=max((done[d] for d in deps[n]),default=0);done[n]=start[n]+dur[n]
    return json_task('dependencies','multi-step planning',f'Unlimited workers. Tasks duration {dur}; predecessors {deps}. Schedule every task at earliest possible start, starting time zero. Return object with keys starts (mapping task to integer time), makespan (integer).',{'starts':start,'makespan':max(done.values())})
