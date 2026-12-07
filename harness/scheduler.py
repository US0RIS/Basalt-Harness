"""Cancelable, priority-aware admission with measured KV/RAM/VRAM guards.
Admission is not GPU allocation: external engines own model placement. A configured
GPU requirement fails closed when its sensor is missing, rather than guessing.

KV-aware admission: when the engine publishes a resource snapshot (Adapter.resource_snapshot) a request is admitted only
if its estimated prompt+output tokens fit the effective context window and the measured free KV tokens minus the
reservations of requests already in flight. Otherwise it queues (priority, then FIFO) until a release frees capacity.
Without sensors the configured conservative concurrency applies (1 for basalt). Pressure signals
(throttle / compact / refuse) are derived from the same measurements.
"""
from __future__ import annotations
import math,threading,time
from collections import deque
from contextlib import contextmanager
from .adapters import BackendError
from .hardware import ram_bytes, gpus
from .resources import ResourceMonitor, assess_pressure, merge_pressure

def estimate_tokens(messages, max_tokens=None, cpt: float = 3.0) -> int:
    """Conservative prompt+output estimate for admission when no exact token count exists (images cost a flat 1500)."""
    chars = 0; images = 0
    for m in messages or []:
        c = m.get('content')
        chars += len(c) if isinstance(c, str) else len(str(c or ''))
        images += len(m.get('images') or m.get('image_refs') or [])
    return int(chars / cpt) + 1500 * images + int(max_tokens or 1024)


class InferenceGate:
    def __init__(self, settings, backend, monitor=None, num_ctx=None):
        self.maximum=int(settings.get('max_inflight',1 if backend=='basalt' else 2))
        self.measured_max=max(self.maximum,int(settings.get('max_inflight_measured',4)))
        self.ram_floor=int(settings.get('min_free_ram_mb',0));self.wait_s=float(settings.get('queue_timeout_s',900))
        self.gpu_floor=int(settings.get('min_free_vram_mb',0)); self.gpu_index=int(settings.get('gpu_index',0))
        self.roles=dict(settings.get('roles',{})); self.priorities=dict(settings.get('role_priorities',{}))
        if self.maximum<1 or self.measured_max<1 or min(self.ram_floor,self.gpu_floor,self.gpu_index)<0 or self.wait_s<=0: raise ValueError('invalid inference resource guard')
        self.pressure_cfg=merge_pressure(settings.get('pressure'));self.kv_slack=int(settings.get('kv_slack_tokens',0));self.older_frac=float(settings.get('kv_older_reserve_frac',0.25))
        self.monitor=monitor or ResourceMonitor(ttl_s=float(settings.get('snapshot_ttl_s',2.0)))
        self.num_ctx=num_ctx
        self.cv=threading.Condition(); self.active=0; self.waiters=[]; self.serial=0;self.reservations={}
        self.meta={};self.inflight={};self.decisions=deque(maxlen=100)
        self.hold_until=0.0;self.hold_reason='';self.signal='ok';self.reasons=[];self.primary=None
        self.model_costs = {}
        self.configured_model_costs = {str(k): float(v) for k,v in settings.get("model_load_cost_s", {}).items() if float(v) >= 0}
        self.last_model = {}
        self.affinity_wait_s = max(0.0, float(settings.get("max_model_affinity_wait_s", 2.0)))
        self.duration_stats = {}
        self.duration_alpha = .25
        self.background_penalty = max(0, int(settings.get("background_priority_penalty", 2)))
        self.priority_age_s = max(.1, float(settings.get("priority_age_s", 15)))
        self.short_job_wait_s = max(0., float(settings.get("short_job_wait_s", 1.0)))
    # ------------------------------------------------------------------ wiring / advice
    def bind(self, adapter, num_ctx=None):
        """Attach the primary engine adapter (its resource_snapshot feeds admission) and the configured window."""
        self.monitor.bind(adapter); self.primary=adapter
        if num_ctx: self.num_ctx=int(num_ctx)
        return self
    def serialize_for(self, seconds, reason='kv_exhausted'):
        """Force concurrency 1 for a while (used by recovery after KV exhaustion)."""
        with self.cv: self.hold_until=max(self.hold_until,time.monotonic()+float(seconds));self.hold_reason=reason;self._note('serialize',None,None,None,f'{reason} for {seconds}s')
    def effective_context(self, configured=None):
        return self.monitor.effective_context(int(configured or self.num_ctx or 10**9))
    def _ram_free_mb(self):
        if not self.pressure_cfg['ram_free_mb'].get('throttle') and not self.pressure_cfg['ram_free_mb'].get('compact') and not self.pressure_cfg['ram_free_mb'].get('refuse'): return None
        _,avail=ram_bytes();return None if avail is None else avail/2**20
    def advise(self, snap=None):
        """Current pressure signal ('ok'|'throttle'|'compact'|'refuse') and reasons. Callers compact on 'compact'."""
        snap=snap if snap is not None else self.monitor.snapshot()
        sig,why=assess_pressure(snap,self.pressure_cfg,self._ram_free_mb())
        self.signal,self.reasons=sig,why;return sig,why
    def _limit(self, snap, signal):
        if signal!='ok' or time.monotonic()<self.hold_until: return 1
        if snap and snap.get('kv_free_tokens') is not None:
            lim=self.measured_max;st=snap.get('slots_total')
            return max(1,min(lim,int(st))) if isinstance(st,(int,float)) and st>0 else lim
        return self.maximum
    def _note(self, decision, owner, role, est, why=''):
        self.decisions.append({'ts':round(time.time(),3),'decision':decision,'owner':owner,'role':role,'est_tokens':est,'why':why})
    # ------------------------------------------------------------------ resource floors (RAM/VRAM)
    def _check(self, role):
        conf=self.roles.get(role,{})
        rf=int(conf.get('min_free_ram_mb',self.ram_floor)); gf=int(conf.get('min_free_vram_mb',self.gpu_floor))
        ram=sum(v[0] for v in self.reservations.values());idx=int(conf.get("gpu_index",self.gpu_index));gpu=sum(v[1] for v in self.reservations.values() if v[2]==idx)
        reserve_ram=int(conf.get("reserve_ram_mb",0));reserve_gpu=int(conf.get("reserve_vram_mb",0))
        if min(rf,gf,idx,reserve_ram,reserve_gpu)<0:raise ValueError("negative resource reservation")
        rf+=ram+reserve_ram;gf+=gpu+reserve_gpu
        if rf:
            _,available=ram_bytes()
            if available is None: raise BackendError('oom','configured RAM floor cannot be measured')
            if available/2**20 < rf: raise BackendError('oom',f'RAM admission refused: {available/2**20:.0f} MiB available, need {rf}')
        if gf:
            cards=[g for g in gpus() if g.get('vendor')=='nvidia']
            if idx<0 or idx>=len(cards): raise BackendError('oom','configured VRAM sensor unavailable')
            card=cards[idx]; total=card.get('vram_total_mb'); used=card.get('vram_used_mb')
            if total is None or used is None: raise BackendError('oom','configured VRAM floor cannot be measured')
            if total-used<gf: raise BackendError('oom',f'VRAM admission refused: {total-used:.0f} MiB free, need {gf}')
        return reserve_ram,reserve_gpu,idx
    def _kv_fits(self, est, snap):
        """(fits, why). KV is accounted only for requests on the primary engine."""
        if not est or not snap or snap.get('kv_free_tokens') is None: return True,''
        free=int(snap['kv_free_tokens']);total=snap.get('kv_total_tokens')
        mine=[m for m in self.inflight.values() if m['kv']]
        # a request admitted after the snapshot was taken is invisible in it: reserve all of its estimate. Older ones are
        # already (partly) allocated in the measured free tokens: reserve only their expected further growth.
        taken=self.monitor._at
        reserved=sum((m['est'] or 0)*(1.0 if m['since']>taken else self.older_frac) for m in mine)+self.kv_slack*len(mine)
        if not mine:   # nothing of ours running: the engine parks idle conversations itself, so only a pool-sized request cannot fit
            return (est<=int(total) if total else est<=free),f'est {est} vs pool {total or free}'
        return est<=free-reserved,f'est {est} > free {free} - reserved {reserved}'
    def observe_model(self, engine, model, result):
        if not model:
            return
        raw = (result.native_metrics or {}).get("load_duration_s")
        with self.cv:
            self.last_model[engine] = model
            if isinstance(raw, (float, int)) and not isinstance(raw, bool) and raw >= 0:
                key = (engine, model)
                old = self.model_costs.get(key)
                # A load-duration sensor may include cheap cached lookups. Keep
                # the observed high-water cost rather than confusing it with TTFT.
                self.model_costs[key] = max(float(raw), old or 0.0)

    def observe_duration(self, engine, model, result):
        """EWMA of reported prompt/decode rates and wall time; not an invented GPU measurement."""
        if not model or getattr(result, "incomplete", False):
            return
        metrics = {}
        for k in ("prefill_tps", "decode_tps", "total_s"):
            v = getattr(result, k, None)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0:
                metrics[k] = float(v)
        if not metrics:
            return
        with self.cv:
            entry = self.duration_stats.setdefault((engine, model), {"samples": 0})
            entry["samples"] += 1
            for k, v in metrics.items():
                entry[k] = self.duration_alpha * v + (1 - self.duration_alpha) * entry.get(k, v)

    def estimate_duration(self, engine, model, prompt_tokens, output_tokens):
        with self.cv:
            stats = self.duration_stats.get((engine, model), {})
            if (not stats.get("prefill_tps") or not stats.get("decode_tps")
                    or prompt_tokens is None or output_tokens is None):
                return None
            return max(0, prompt_tokens) / stats["prefill_tps"] + max(0, output_tokens) / stats["decode_tps"]

    def _effective_priority(self, ticket, now):
        m = self.meta[ticket]
        return -ticket[0] + int(max(0, now - m["since"]) / self.priority_age_s)

    def _next_ticket(self):
        now = time.monotonic()
        ordered = sorted(self.waiters, key=lambda t: (-self._effective_priority(t, now), t[1]))
        first = ordered[0]
        m = self.meta[first]
        peers = [t for t in ordered if self._effective_priority(t, now) == self._effective_priority(first, now)]
        age = now - m["since"]
        if age < self.affinity_wait_s:
            engine, model = m.get("engine"), m.get("model")
            recent = self.last_model.get(engine)
            cost = self.model_costs.get((engine, model), self.configured_model_costs.get(model, 0))
            if model and recent and model != recent and cost >= .1:
                compatible = [t for t in peers if self.meta[t].get("engine") == engine and self.meta[t].get("model") == recent]
                if compatible:
                    return compatible[0]
        # Only reorder equal effective-priority requests briefly, and only
        # where both estimates come from real measurements.
        duration = m.get("estimated_duration_s")
        if age < self.short_job_wait_s and duration is not None:
            comparable = [t for t in peers if self.meta[t].get("estimated_duration_s") is not None
                          and self.meta[t].get("engine") == m.get("engine")
                          and self.meta[t].get("model") == m.get("model")]
            if comparable:
                return min(comparable, key=lambda t: (self.meta[t]["estimated_duration_s"], t[1]))
        return first

    def chat(self, adapter, messages, *, cancel=None, role='solver', owner=None, est_tokens=None, background=False, priority=None, **kw):
        """The one sanctioned way for code outside Harness._generate to run inference: admission (est_tokens + owner, KV-aware)
        then adapter.chat. Never call adapter.chat directly from harness code that has a gate."""
        cancel = cancel or threading.Event()
        est = est_tokens or estimate_tokens(messages, kw.get('max_tokens'))
        engine = 'primary' if (self.primary is None or adapter is self.primary) else getattr(adapter, 'name', 'secondary')
        model = kw.get("model") or getattr(getattr(adapter, "config", None), "model", None)
        output = int(kw.get("max_tokens") or 1024)
        with self.acquire(cancel, role=role, est_tokens=est, owner=owner, engine=engine, model=model,
                          background=background, priority=priority, prompt_tokens=max(0, est-output), output_tokens=output):
            result = adapter.chat(messages, cancel=cancel, **kw)
            self.observe_model(engine, model, result)
            self.observe_duration(engine, model, result)
            return result
    @contextmanager
    def acquire(self,cancel, *, role='solver', est_tokens=None, owner=None, priority=None, engine='primary', model=None, background=False, prompt_tokens=None, output_tokens=None):
        """est_tokens: predicted prompt+output tokens; owner: agent/task id; priority overrides the role priority.
        engine: 'primary' = the KV-measured engine; anything else is only concurrency-limited."""
        start=time.monotonic(); acquired=False; kv=engine=='primary'; est=int(est_tokens) if est_tokens else None
        snap=self.monitor.snapshot() if kv else None
        eng=self.monitor.max_context(snap) if kv else None
        window=(min(eng,self.num_ctx) if self.num_ctx else eng) if eng else None   # only a measured/learned engine window is enforced
        ktotal=(snap or {}).get('kv_total_tokens') if kv else None
        if est and isinstance(ktotal,(int,float)) and ktotal>0 and est>ktotal:   # can never fit the pool: queueing would hang until timeout
            self._note('overflow',owner,role,est,f'exceeds KV pool {ktotal}')
            raise BackendError('context_overflow',f'estimated {est} tokens exceeds the engine KV pool ({int(ktotal)} tokens); compact the context')
        if est and window and est>window:
            self._note('overflow',owner,role,est,f'exceeds effective context {window}')
            raise BackendError('context_overflow',f'estimated {est} tokens exceeds the effective context window {window}; compact the context')
        with self.cv:
            p = int(priority if priority is not None else self.priorities.get(role,0)) - (self.background_penalty if background else 0)
            duration = self.estimate_duration(engine, model, prompt_tokens, output_tokens)
            self.serial+=1; ticket=(-p,self.serial); self.waiters.append(ticket)
            self.meta[ticket]={'owner':owner,'role':role,'est':est,'since':time.monotonic(),'priority':p,'engine':engine,'model':model,
                               'background':bool(background),'estimated_duration_s':duration}
            queued_noted=False
        try:
            while True:
                snap=self.monitor.snapshot()   # fetched outside the lock: a slow sensor must not block releases
                sig,why=self.advise(snap)
                with self.cv:
                    if cancel and cancel.is_set(): self._note('cancelled',owner,role,est);raise BackendError('cancelled','cancelled while waiting for inference')
                    if time.monotonic()-start>self.wait_s: self._note('timeout',owner,role,est);raise BackendError('timeout','inference queue timeout')
                    if sig=='refuse': self._note('refused',owner,role,est,'; '.join(why));raise BackendError('oom','memory pressure refused admission: '+'; '.join(why))
                    if self.active<self._limit(snap,sig) and ticket==self._next_ticket():
                        fits,reason=self._kv_fits(est,snap) if kv else (True,'')
                        if fits:
                            self.reservations[ticket]=self._check(role)
                            self.active+=1; acquired=True
                            self.inflight[ticket]={'owner':owner,'role':role,'est':est,'since':time.monotonic(),'kv':kv,'model':model,'engine':engine,'background':bool(background),'estimated_duration_s':duration}
                            self._note('admitted',owner,role,est,f'queued {time.monotonic()-start:.2f}s' if queued_noted else '');break
                        if not queued_noted: queued_noted=True;self._note('queued',owner,role,est,reason)
                    elif not queued_noted: queued_noted=True;self._note('queued',owner,role,est,f'active {self.active} limit {self._limit(snap,sig)}')
                    self.cv.wait(.1)
        finally:
            with self.cv:
                self.waiters.remove(ticket);self.meta.pop(ticket,None);self.cv.notify_all()
        try:
            yield time.monotonic()-start
        finally:
            if acquired:
                self.monitor.invalidate()    # capacity changed: refresh on next read
                with self.cv: self.active-=1; self.reservations.pop(ticket,None); self.inflight.pop(ticket,None); self.cv.notify_all()
    # ------------------------------------------------------------------ observability
    def to_dict(self):
        with self.cv:
            now=time.monotonic()
            queue=[{'owner':self.meta[t]['owner'],'role':self.meta[t]['role'],'est_tokens':self.meta[t]['est'],'priority':self.meta[t]['priority'],'effective_priority':self._effective_priority(t,now),
                    'background':self.meta[t].get('background',False),'estimated_duration_s':self.meta[t].get('estimated_duration_s'),
                    'waited_s':round(now-self.meta[t]['since'],2)} for t in sorted(self.waiters) if t in self.meta and t not in self.inflight]
            flight=[{'owner':m['owner'],'role':m['role'],'est_tokens':m['est'],'running_s':round(now-m['since'],2),'background':m.get('background',False),'estimated_duration_s':m.get('estimated_duration_s')} for m in self.inflight.values()]
            snap=self.monitor._snap
            return {'active':self.active,'max_inflight':self.maximum,'max_inflight_measured':self.measured_max,
                    'effective_limit':self._limit(snap,self.signal),'queue':queue,'in_flight':flight,
                    'kv_reserved_tokens':sum(m['est'] or 0 for m in self.inflight.values() if m['kv']),
                    'snapshot':dict(snap) if snap else None,'snapshot_age_s':self.monitor.age(),
                    'learned_max_context':self.monitor.learned_max_context,'num_ctx':self.num_ctx,
                    'signal':self.signal,'reasons':list(self.reasons),
                    'serialized_until_s':max(0.0,round(self.hold_until-now,2)),'decisions':list(self.decisions)[-30:],
                    'model_load_costs': [{'engine':e,'model':m,'seconds':v,'source':'observed backend load-duration high-water'} for (e,m),v in self.model_costs.items()],
                    'configured_model_load_cost_s': dict(self.configured_model_costs), 'recently_served_models': dict(self.last_model),
                    'duration_estimates': [{'engine':e,'model':m,**v,'source':'EWMA of observed backend request metrics'} for (e,m),v in self.duration_stats.items()],
                    'tool_resources': self.tool_gate.to_dict() if hasattr(self, 'tool_gate') else None}


# Classify only operations whose resource characteristics are known. Unknown
# plugins and external programs remain "other" rather than claiming CPU-only.
def tool_resource_class(name, args):
    if name == "transcribe":
        return "cpu" if args.get("device") == "cpu" else "accelerator"
    if name == "comfyui_generate":
        return "accelerator"
    if name in {"python", "python_exec", "shell", "run_tests", "lint", "repo_map", "symbol_search", "fs_search",
                "doc_create", "doc_ingest", "visual_compare", "visual_crop", "visual_tile", "browser_render",
                "visual_app", "calculator", "calculate"}:
        return "cpu"
    if name in {"web_search", "web_fetch"}:
        return "io"
    return "other"


class ToolGate:
    """Separate cancelable admission queues for CPU, accelerator and I/O tools.

    Accelerator-class tools are bounded separately from inference; the backend
    controls actual GPU placement. Operators can lower caps for shared devices.
    """
    def __init__(self, settings):
        self.limits = {"cpu": int(settings.get("max_cpu_tools", 2)),
                       "accelerator": int(settings.get("max_accelerator_tools", 1)),
                       "io": int(settings.get("max_io_tools", 4)),
                       "other": int(settings.get("max_other_tools", 4))}
        if min(self.limits.values()) < 1:
            raise ValueError("tool concurrency limits must be positive")
        self.wait_s = float(settings.get("queue_timeout_s", 900))
        self.cv = threading.Condition()
        self.active = {k: 0 for k in self.limits}
        self.waiting = {k: 0 for k in self.limits}

    @contextmanager
    def acquire(self, resource, cancel):
        start = time.monotonic()
        with self.cv:
            self.waiting[resource] += 1
            try:
                while self.active[resource] >= self.limits[resource]:
                    if cancel is not None and cancel.is_set():
                        raise BackendError("cancelled", "cancelled while waiting for tool")
                    if time.monotonic() - start >= self.wait_s:
                        raise BackendError("timeout", "tool resource queue timeout")
                    self.cv.wait(.1)
                if cancel is not None and cancel.is_set():
                    raise BackendError("cancelled", "cancelled before tool execution")
                self.active[resource] += 1
            finally:
                self.waiting[resource] -= 1
        try:
            yield time.monotonic() - start
        finally:
            with self.cv:
                self.active[resource] -= 1
                self.cv.notify_all()

    def to_dict(self):
        with self.cv:
            return {k: {"active": self.active[k], "waiting": self.waiting[k], "limit": self.limits[k]} for k in self.limits}
