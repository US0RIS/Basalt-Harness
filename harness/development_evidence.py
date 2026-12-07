"""Structured, bounded views of tool evidence, not a replacement for independent grading."""
from __future__ import annotations
import re
from .measurement import finite


def test_summary(stdout, stderr, status, exit_code):
    """Parse recognized runner summaries; process exit and output remain distinct."""
    text = (stdout[-100000:] + "\n" + stderr[-100000:])
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]","",text)
    base = {"runner":None,"total":None,"passed":None,"failed":None,"errors":None,"skipped":None,
            "expected_failures":None,"unexpected_successes":None,"status":status,"exit_code":exit_code,
            "source":"runner-reported counts; not independent verification"}
    match = list(re.finditer(r"(?m)^Ran (\d+) tests? in [\d.]+s\s*$",text))
    if match:
        m=match[-1]
        verdict=re.search(r"(?m)^(OK|FAILED)(?: \(([^)\n]+)\))?\s*$",text[m.end():])
        if verdict:
            counts={k.strip().replace(" ","_"):int(v) for k,v in re.findall(r"([a-z_ ]+)=(\d+)",verdict[2] or "")}
            total=int(m[1]); fail=counts.get("failures",0); errors=counts.get("errors",0)
            skip=counts.get("skipped",0); expected=counts.get("expected_failures",0); unexpected=counts.get("unexpected_successes",0)
            passed=total-fail-errors-skip-expected-unexpected
            if passed>=0:
                return {**base,"runner":"unittest","total":total,"passed":passed,"failed":fail,"errors":errors,"skipped":skip,
                        "expected_failures":expected,"unexpected_successes":unexpected,"summary_consistent":
                        (exit_code==0 and verdict[1]=="OK" and not (fail or errors or unexpected)) or
                        (exit_code not in (None,0) and verdict[1]=="FAILED")}
    # pytest -q and ordinary pytest both emit a terminal duration summary.
    for line in reversed(text.splitlines()):
        m=re.fullmatch(r"\s*=*\s*(.+?)\s+in\s+\d+(?:\.\d+)?s(?:\s+\([^)]*\))?\s*=*\s*",line)
        if not m:
            continue
        parts=dict((k,int(v)) for v,k in re.findall(r"(\d+)\s+(passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?)\b",m[1]))
        if not any(k in parts for k in ("passed","failed","error","errors","skipped","xfailed","xpassed")):
            continue
        fail=parts.get("failed",0); errors=parts.get("error",0)+parts.get("errors",0)
        passed=parts.get("passed",0); skipped=parts.get("skipped",0); xfailed=parts.get("xfailed",0); xpassed=parts.get("xpassed",0)
        total=fail+errors+passed+skipped+xfailed+xpassed
        return {**base,"runner":"pytest","total":total,"passed":passed,"failed":fail,"errors":errors,"skipped":skipped,
                "expected_failures":xfailed,"unexpected_successes":xpassed,
                "summary_consistent": (exit_code==0 and fail+errors==0) or (exit_code not in (None,0) and fail+errors>0)}
    return base


def _strings(items, limit=100):
    return [str(v)[:600] for v in (items or [])[:limit]] if isinstance(items,list) else []


def browser_observation(provider, console=None, errors=None, profile=None, *, viewport=None, session=None, duration_ms=None, scenario=None):
    """Do not pass arbitrary page objects through to the UI. Keep bounded evidence and numeric metrics."""
    profile=profile if isinstance(profile,dict) else {}
    perf=profile.get("page") or profile.get("perf") or profile
    perf=perf if isinstance(perf,dict) else {}
    frames=perf.get("frame_ms")
    frames=frames if isinstance(frames,dict) else {}
    long_tasks=perf.get("long_tasks")
    long_tasks=long_tasks if isinstance(long_tasks,dict) else {}
    heap=perf.get("js_heap")
    heap=heap if isinstance(heap,dict) else {}
    candidates={"fps":perf.get("fps",profile.get("sample_fps")),
                "frame_p50_ms":frames.get("p50",profile.get("median_frame_ms")),
                "frame_p95_ms":frames.get("p95",profile.get("p95_frame_ms")),
                "long_task_count":long_tasks.get("count"),"long_task_total_ms":long_tasks.get("total_ms"),
                "js_heap_bytes":heap.get("used",profile.get("js_heap_bytes")),
                "navigation_ms":profile.get("navigation_ms"),"load_ms":profile.get("load_ms"),
                "sample_duration_ms":perf.get("duration_ms"),"frames":perf.get("frames")}
    metrics={k:v for k,v in candidates.items() if finite(v)}
    return {"provider":provider,"console":_strings(console),"errors":_strings(errors),"metrics":metrics,
            "viewport":list(viewport) if isinstance(viewport,(list,tuple)) and len(viewport)==2 and all(finite(v,positive=True) for v in viewport) else None,
            "session":session,"duration_ms":duration_ms,"scenario":scenario,
            "source":"untrusted page observations; not independent acceptance evidence"}


def compare_profiles(before,after,metric,minimum_improvement=0):
    """Compare the same observation setup. Report direction, not a proof of correctness."""
    if metric not in ("fps","frame_p50_ms","frame_p95_ms","long_task_count","long_task_total_ms","js_heap_bytes","navigation_ms","load_ms"):
        raise ValueError("unsupported profile metric")
    if not finite(minimum_improvement) or minimum_improvement>100:
        raise ValueError("improvement must be between 0 and 100 percent")
    # Session and operator-visible scenario labels identify the workload,
    # viewport and sampling length; different sessions may be comparable only
    # if the scenario is explicitly the same.
    keys=("provider","viewport","duration_ms","scenario")
    if not before.get("scenario") or not before.get("viewport") or any(before.get(k)!=after.get(k) for k in keys):
        raise ValueError("profiles require matching provider, viewport, sampling duration and scenario")
    a=(before.get("metrics") or {}).get(metric)
    b=(after.get("metrics") or {}).get(metric)
    if not finite(a,positive=True) or not finite(b):
        return {"status":"unavailable","metric":metric,"before":a,"after":b,"improvement_pct":None,
                "passed":None,"note":"missing or zero baseline measurement"}
    direction=1 if metric=="fps" else -1
    improvement=direction*(b-a)/a*100
    return {"status":"compared","metric":metric,"before":a,"after":b,"improvement_pct":improvement,
            "minimum_improvement_pct":minimum_improvement,"passed":improvement>=minimum_improvement,
            "note":"page-reported matched observation; confirm with repeated samples and separate functional/visual regression checks"}
