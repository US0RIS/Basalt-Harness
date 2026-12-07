"""Host-side declarative verifiers: no generated source, no eval, bounded search.
The specification is frozen before solving. Proofs are relative to that spec;
translation from natural language is not itself formally proved.
"""
from __future__ import annotations
import itertools,math
from .base import DET,Check
from .providers import Provider,register


class InvalidSpec(ValueError):pass


def require(ok,msg):
    if not ok:raise InvalidSpec(msg)


@register
class BooleanCNF(Provider):
    name='boolean_cnf'
    summary='Verify satisfying assignment, exact number of satisfying assignments, or unsatisfiability of bounded CNF without executable verifier code.'
    spec_help='{"variables": ["a", "b"], "clauses": [["a", "!b"]], "query": "assignment"|"count"|"unsat"}'
    solution_help='{"assignment": {"a": true,"b": false}} or {"answer": integer count} or {"answer": true if unsatisfiable}'
    def run(self,spec,solution,ctx,check_id):
        def result(status,detail):return [Check(check_id,DET,status,detail,provider=self.name)]
        try:
            names=spec['variables'];clauses=spec['clauses'];query=spec.get('query','assignment')
            require(isinstance(names,list) and 1<=len(names)<=20 and all(isinstance(x,str) and x.isidentifier() for x in names) and len(set(names))==len(names),'invalid Boolean variables')
            require(isinstance(clauses,list) and len(clauses)<=256 and query in ('assignment','count','unsat'),'invalid Boolean clauses/query')
            idx={n:i for i,n in enumerate(names)}; masks=[]
            for clause in clauses:
                require(isinstance(clause,list) and len(clause)<=len(names)*2,'invalid clause')
                positive=negative=0
                for lit in clause:
                    require(isinstance(lit,str) and lit.removeprefix('!') in idx,'unknown literal')
                    bit=1<<idx[lit.removeprefix('!')]
                    if lit.startswith('!'):negative|=bit
                    else:positive|=bit
                masks.append((positive,negative))
            full=(1<<len(names))-1
            def sat(mask):return all((mask&p) or ((full^mask)&n) for p,n in masks)
            if query=='assignment':
                a=solution.get('assignment') if isinstance(solution,dict) else None
                if not isinstance(a,dict) or a.keys()!=idx.keys() or any(type(v) is not bool for v in a.values()):return result('fail','complete Boolean assignment required')
                return result('pass','every clause satisfied') if sat(sum(1<<idx[n] for n,v in a.items() if v)) else result('fail','at least one clause is false')
            if (1<<len(names))*max(1,len(masks))>10_000_000:return result('unavailable','enumeration operation budget exceeded')
            count=sum(sat(x) for x in range(1<<len(names))) if query=='count' else not any(sat(x) for x in range(1<<len(names)))
            a=solution.get('answer') if isinstance(solution,dict) else None
            return result('pass','bounded Boolean claim independently enumerated') if type(a) is type(count) and a==count else result('fail','claim disagrees with exhaustive enumeration')
        except (KeyError,TypeError,InvalidSpec,ValueError) as e:return result('unavailable','invalid frozen CNF specification: '+str(e))


@register
class LinearInteger(Provider):
    name='linear_integer'
    summary='Check integer linear feasibility, optimality and uniqueness using a bounded reference search (or optional Z3).'
    spec_help='{"variables":{"x":[0,20]},"constraints":[{"coefficients":{"x":1},"op":">=","rhs":2}],"objective":{"coefficients":{"x":1},"sense":"min"},"unique":true}'
    solution_help='{"assignment":{"x":2}}'
    def run(self,spec,solution,ctx,check_id):
        def result(status,detail):return [Check(check_id,DET,status,detail,provider=self.name)]
        try:
            variables=spec['variables'];constraints=spec.get('constraints',[]);obj=spec.get('objective');unique=spec.get('unique',False)
            require(isinstance(variables,dict) and 1<=len(variables)<=32 and all(isinstance(x,str) and x.isidentifier() for x in variables),'invalid variable set')
            require(isinstance(constraints,list) and len(constraints)<=256 and type(unique) is bool,'invalid constraints')
            names=list(variables);bounds=[]
            def integer(x):return type(x) is int and abs(x)<=10**12
            for n in names:
                v=variables[n];require(isinstance(v,list) and len(v)==2 and all(integer(x) for x in v) and v[0]<=v[1],'invalid integer bounds');bounds.append(tuple(v))
            def coeff(d):
                require(isinstance(d,dict) and d.keys()<=variables.keys() and all(integer(x) for x in d.values()),'invalid coefficients');return [d.get(n,0) for n in names]
            rows=[]
            for c in constraints:
                require(isinstance(c,dict) and c.get('op') in ('==','<=','>=') and integer(c.get('rhs')),'invalid linear constraint');rows.append((coeff(c.get('coefficients')),c['op'],c['rhs']))
            if obj is not None:require(isinstance(obj,dict) and obj.get('sense') in ('min','max'),'invalid objective');weights=coeff(obj.get('coefficients'))
            a=solution.get('assignment') if isinstance(solution,dict) else None
            if not isinstance(a,dict) or a.keys()!=variables.keys() or any(not integer(a[n]) for n in names):return result('fail','complete integer assignment required')
            values=tuple(a[n] for n in names)
            def dot(w,v):return sum(x*y for x,y in zip(w,v))
            def feasible(v):return all(lo<=x<=hi for x,(lo,hi) in zip(v,bounds)) and all((dot(w,v)==rhs if op=='==' else dot(w,v)<=rhs if op=='<=' else dot(w,v)>=rhs) for w,op,rhs in rows)
            if not feasible(values):return result('fail','assignment violates a bound or linear constraint')
            if not obj and not unique:return result('pass','all integer bounds and constraints satisfied')
            if math.prod(hi-lo+1 for lo,hi in bounds)*max(1,len(rows))*len(names)<=2_000_000:
                for v in itertools.product(*(range(lo,hi+1) for lo,hi in bounds)):
                    if v==values or not feasible(v):continue
                    if obj:
                        delta=dot(weights,v)-dot(weights,values)
                        if (delta<0 and obj['sense']=='min') or (delta>0 and obj['sense']=='max'):return result('fail','better feasible assignment exists')
                        if unique and delta==0:return result('fail','another optimal assignment exists')
                    elif unique:return result('fail','another feasible assignment exists')
                return result('pass','feasibility and requested optimality/uniqueness independently enumerated')
            try:import z3
            except ImportError:return result('unavailable','reference enumeration exceeds budget; install optional z3-solver')
            solver=z3.Solver();solver.set(timeout=5000);xs=[z3.Int('v'+str(i)) for i in range(len(names))]
            for x,(lo,hi) in zip(xs,bounds):solver.add(x>=lo,x<=hi)
            for w,op,rhs in rows:
                l=dot(w,xs);solver.add(l==rhs if op=='==' else l<=rhs if op=='<=' else l>=rhs)
            different=z3.Or(*[x!=v for x,v in zip(xs,values)])
            if obj:
                expr=dot(weights,xs);base=dot(weights,values);better=expr<base if obj['sense']=='min' else expr>base
                solver.add(z3.Or(better,z3.And(expr==base,different)) if unique else better)
            else:solver.add(different)
            st=solver.check()
            if st==z3.unsat:return result('pass','no counterexample exists according to bounded SMT check')
            if st==z3.sat:return result('fail','SMT counterexample to optimality/uniqueness exists')
            return result('unavailable','SMT solver returned unknown or timed out')
        except (KeyError,TypeError,ValueError,InvalidSpec) as e:return result('unavailable','invalid frozen linear specification: '+str(e))
