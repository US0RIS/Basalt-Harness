"""Durable machine-readable account of the task's terminal decision."""
from .verification import base as vb


def decision_record(status, verification_status, result):
    report = result.get("report") or {}
    checks = report.get("checks") or []
    constraints = report.get("constraints") or []
    failed = [c.get("check_id") for c in checks if c.get("status") == "fail"]
    unresolved = [c.get("check_id") for c in checks if c.get("status") in ("unavailable", "unverifiable")]
    violated = [c.get("id") for c in constraints if c.get("status") == "violated"]
    undecided = [c.get("id") for c in constraints if c.get("status") == "unverified"]
    proved = status == "completed" and verification_status == vb.DETERMINISTIC and not (failed or violated or undecided or unresolved)
    if proved:
        reason = "deterministic_verification_passed"
    elif status == "completed" and verification_status == vb.EVIDENCE:
        reason = "evidence_supported_not_proved"
    elif failed or violated or verification_status == vb.FAILED or status == "failed_verification":
        reason = "verification_failed"
    elif status in ("completed", "completed_unverified"):
        reason = "execution_finished_without_proof"
    else:
        reason = "task_" + status
    return {"status": status, "verification_status": verification_status, "verification_outcome": vb.canonical_outcome(verification_status),
            "verified_success": proved, "reason": reason, "candidate_version": report.get("candidate_version"),
            "plan_id": report.get("plan_id"), "failed_checks": failed, "unresolved_checks": unresolved,
            "violated_constraints": violated, "unverified_constraints": undecided, "notes": list(result.get("notes") or [])}
