"""Aggregation of explicitly observed timings; unavailable measurements stay null."""
import math
import statistics


def finite(v, *, positive=False):
    return isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v) and (v>0 if positive else v>=0)


def distribution(values):
    values=sorted(v for v in values if finite(v))
    if not values:
        return {"samples":0,"total_s":None,"median_s":None,"p95_s":None,"max_s":None}
    return {"samples":len(values),"total_s":sum(values),"median_s":statistics.median(values),
            "p95_s":values[math.ceil(.95*len(values))-1],"max_s":values[-1]}


def tool_timings(rows):
    groups={}
    for r in rows:
        groups.setdefault(r["tool"],[]).append(r)
    def calc(rs):
        return {"calls":len(rs),"execution":distribution([r.get("execution_duration_s") for r in rs]),
                "queue":distribution([r.get("queue_s") for r in rs]),
                "journal_wall":distribution([r.get("duration_s") for r in rs]),
                "status_counts":{k:sum(r["status"]==k for r in rs) for k in sorted({r["status"] for r in rs})}}
    return {"overall":calc(rows),"by_tool":{k:calc(rs) for k,rs in sorted(groups.items())},
            "source":"execution/queue: monotonic harness timings; journal_wall: persisted timestamps; historical missing execution times are unavailable"}


def workload_throughput(rows):
    """Separate per-call peak, token-weighted sustained decode and serial task throughput."""
    measured=[r for r in rows if finite(r.get("decode_tps"),positive=True)]
    weighted=[r for r in measured if finite(r.get("completion_tokens"),positive=True)]
    total_tokens=sum(r["completion_tokens"] for r in weighted)
    decode_s=sum(r["completion_tokens"]/r["decode_tps"] for r in weighted)
    executed=[r for r in rows if finite(r.get("seconds"),positive=True)]
    # Include failed execution time; unavailable rows with no inference time
    # do not contribute to the duration or count.
    elapsed=sum(r["seconds"]+(r.get("grading_seconds") if finite(r.get("grading_seconds")) else 0) for r in executed)
    return {"peak_observed_call_decode_tps":max((r["decode_tps"] for r in measured),default=None),
            "sustained_decode_tps":total_tokens/decode_s if decode_s>0 else None,
            "sustained_decode_samples":len(weighted),"decode_samples":len(measured),
            "measured_decode_tokens":total_tokens if weighted else None,
            "serial_task_elapsed_s":elapsed if executed else None,
            "serial_tasks_per_s":len(executed)/elapsed if elapsed>0 else None,
            "serial_successful_tasks_per_s":sum(r.get("correct") is True for r in executed)/elapsed if elapsed>0 else None,
            "executed_tasks":len(executed),
            "source":"peak: maximum observed per-request decode average, not instantaneous peak; sustained: sum reported generated tokens / inferred decode seconds for measured calls; serial throughput: sum inference and grading durations, excludes setup and between-call overhead"}
