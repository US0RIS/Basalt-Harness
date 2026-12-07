"""Request-scoped measured output token budget for fair evaluations."""
from contextvars import ContextVar
from dataclasses import dataclass
from .adapters import BackendError

@dataclass
class ComputeLimit:
    maximum: int
    used: int = 0
    input_tokens: int = 0
    requests: int = 0
    complete: bool = True

    def limit(self, requested):
        if not self.complete or self.used >= self.maximum:
            raise BackendError('context','fixed-compute evaluation token budget exhausted or usage missing')
        return min(requested,self.maximum-self.used)

    def observe(self,result,requested):
        self.requests += 1
        if result.prompt_tokens is None: self.complete=False
        else: self.input_tokens += result.prompt_tokens
        if result.completion_tokens is None or result.completion_tokens > requested:
            self.complete=False
        else: self.used += result.completion_tokens

active_limit=ContextVar('active_compute_limit',default=None)
