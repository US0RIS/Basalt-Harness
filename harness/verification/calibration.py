"""Verifier calibration measurement: how often does a verdict agree with ground truth?

`verdict_confusion` is the hook the eval framework (harness/evals.py) uses. It deliberately keeps "abstentions" (partial,
inconclusive, unverifiable, infrastructure failure) separate: an abstention on a wrong answer is NOT counted as a correct
rejection, and an abstention is never counted as success.
"""
from __future__ import annotations

from .base import (OUTCOME_FAILED, OUTCOME_VERIFIED, canonical_outcome)

VERDICT_KEYS = ("verdict", "verification_status", "status")
TRUTH_KEYS = ("correct", "ground_truth", "is_correct")


def _get(rec: dict, keys):
    for k in keys:
        if k in rec and rec[k] is not None:
            return rec[k]
    return None


def verdict_confusion(records: list[dict], *, accept_partial: bool = False) -> dict:
    """records: dicts with a verdict (internal status or canonical outcome) and a ground-truth `correct` bool.
    Returns counts and rates. Records without ground truth are counted under `ungraded` and otherwise ignored."""
    c = {"incorrect_acceptance": 0, "correct_acceptance": 0, "correct_rejection": 0, "incorrect_rejection": 0,
         "abstained_on_correct": 0, "abstained_on_wrong": 0, "ungraded": 0, "n": 0}
    for rec in records or []:
        truth = _get(rec, TRUTH_KEYS)
        verdict = _get(rec, VERDICT_KEYS)
        if truth is None or verdict is None:
            c["ungraded"] += 1
            continue
        outcome = verdict if verdict in (OUTCOME_VERIFIED, OUTCOME_FAILED) else canonical_outcome(verdict)
        accepted = outcome == OUTCOME_VERIFIED or (accept_partial and outcome == "partially_verified")
        rejected = outcome == OUTCOME_FAILED
        c["n"] += 1
        if accepted:
            c["correct_acceptance" if truth else "incorrect_acceptance"] += 1
        elif rejected:
            c["incorrect_rejection" if truth else "correct_rejection"] += 1
        else:
            c["abstained_on_correct" if truth else "abstained_on_wrong"] += 1
    wrong = c["incorrect_acceptance"] + c["correct_rejection"] + c["abstained_on_wrong"]
    right = c["correct_acceptance"] + c["incorrect_rejection"] + c["abstained_on_correct"]
    decided = c["correct_acceptance"] + c["incorrect_acceptance"] + c["correct_rejection"] + c["incorrect_rejection"]
    c["false_acceptance_rate"] = c["incorrect_acceptance"] / wrong if wrong else None
    c["false_rejection_rate"] = c["incorrect_rejection"] / right if right else None
    c["decision_rate"] = decided / c["n"] if c["n"] else None
    accepted_n = c["correct_acceptance"] + c["incorrect_acceptance"]
    c["acceptance_precision"] = c["correct_acceptance"] / accepted_n if accepted_n else None
    return c
