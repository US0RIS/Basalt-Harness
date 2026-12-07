"""Bounded, verifier-guided tree search. No branch can perform side effects."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Callable

from .verification import base as vb


@dataclass
class Node:
    answer: str
    solution: Any
    report: vb.Report
    depth: int = 0
    parent: int | None = None

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(self.solution, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    @property
    def rank(self):
        counts = self.report.counts()
        return (len(self.report.hard_failures), counts['fail'], counts['unverifiable'] + counts['unavailable'],
                -counts['pass'], self.report.candidate_version)


def explore(root: Node, propose: Callable, verify: Callable, active: Callable, event: Callable,
            *, max_branches: int, beam_width: int = 2, max_depth: int = 3) -> Node:
    """Explore alternate children, then expand the best observed branch.

    Limits count attempted model calls, including malformed/duplicate proposals.
    Only a deterministic verifier can terminate early as a proved solution.
    On failure return the last evaluated node so report and answer remain paired.
    """
    seen = {root.fingerprint}
    frontier = [root]
    last = root
    attempts = 0
    for depth in range(1, max_depth + 1):
        children = []
        for parent in sorted(frontier, key=lambda n: n.rank)[:beam_width]:
            for variant in range(2):
                if attempts >= max_branches or not active():
                    return last
                attempts += 1
                proposal = propose(parent, variant)
                if not active():
                    return last
                if proposal is None:
                    event({'depth': depth, 'parent': parent.report.candidate_version, 'status': 'invalid'})
                    continue
                answer, solution = proposal
                fingerprint = hashlib.sha256(json.dumps(solution, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                if fingerprint in seen:
                    event({'depth': depth, 'parent': parent.report.candidate_version, 'status': 'duplicate'})
                    continue
                seen.add(fingerprint)
                report = verify(answer, solution)
                last = Node(answer, solution, report, depth, parent.report.candidate_version)
                event({'depth': depth, 'parent': last.parent, 'candidate': report.candidate_version,
                       'status': report.status, 'rank': list(last.rank)})
                if report.status == vb.DETERMINISTIC and report.passed:
                    return last
                children.append(last)
        if not children:
            break
        frontier = children
    return last
