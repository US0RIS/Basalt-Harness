"""multi_agent mode: a root agent that decomposes the task onto the shared board, spawns workers (each in its own
isolated workspace and session), waits, integrates their changes (resolving conflicts through a resolver agent),
synthesizes the answer and has it independently verified."""
from __future__ import annotations

import json
import threading
import time

from . import aggregate
from .model import AgentBudget, AgentError, AgentSpec, SUMMED_KEYS, TERMINAL

MAX_ATTEMPTS = 2
LEAD_INSTRUCTIONS = "Intermediate lead: parents a slice of the plan's workers so the root stays within agents.max_children."
WORKER_INSTRUCTIONS = ("You are a focused worker. Do exactly the subtask you were given, create or edit the files it "
                       "requires, test your work with the tools you have, and report the paths you changed.")
RESOLVER_INSTRUCTIONS = ("You are an integration resolver. Two or more workers changed the same file(s) differently. "
                         "For each conflicting path: read the current version with fs_read, read each worker's version "
                         "with read_agent_file(agent_id, path), and write ONE merged file that preserves the intent of "
                         "both (fs_write mode=overwrite). Check that the merged result works. Report what you merged.")
SYNTH_SYSTEM = ("You write the final answer for the user's objective from the results of the sub-agents. State what was "
                "built or found, where (exact file paths), and anything unresolved. Do not claim anything the results do "
                "not support. Never claim that tests passed or that code was run: verification is reported separately.")


def _meta(root_ck: dict, item_id: str) -> dict:
    return (root_ck.get("nodes") or {}).get(item_id, {})


def _replicas(node: dict) -> int:
    """The planner marks a high-uncertainty node with replicas (2) or uncertainty="high": redundant workers whose
    disagreement is arbitrated by evidence (aggregate.arbitrate), never by vote."""
    try:
        n = int(node.get("replicas") or 1)
    except (TypeError, ValueError):
        n = 1
    if n < 2 and str(node.get("uncertainty", "")).lower() == "high":
        n = 2
    return max(1, min(n, 3))


RESERVED_CHILDREN = 2            # root keeps room for a conflict resolver and the independent verifier


def _plan_leads(L, order, meta) -> dict:
    """When the work (counting replicas) exceeds what the root may parent directly (agents.max_children), group the
    items under intermediate lead agents instead of failing the surplus closed. Leads are created lazily at dispatch;
    max_depth and max_total are enforced by spawn like for any other agent. Returns {"groups": {lead_name: [item ids]}}."""
    need = sum(meta[i]["replicas"] for i in order)
    direct = max(1, L.max_children - RESERVED_CHILDREN)
    if need <= direct or L.max_depth < 2:
        return {}
    per_lead = max(1, L.max_children)                       # agents one lead may parent
    groups = {}
    cur, load = [], 0
    for iid in order:
        r = meta[iid]["replicas"]
        if cur and load + r > per_lead:
            groups[f"lead-{len(groups) + 1}"] = cur
            cur, load = [], 0
        cur.append(iid)
        load += r
    if cur:
        groups[f"lead-{len(groups) + 1}"] = cur
    for name, members in groups.items():
        for iid in members:
            meta[iid]["lead"] = name
    return {"groups": groups}


def _lead_for(rt, root, it, ck) -> str:
    """The agent that parents this item's worker(s): the root, or the item's lead (spawned on first use, not running:
    a lead owns a slice of the board and its budget; the coordinator schedules its members)."""
    name = _meta(ck, it["id"]).get("lead")
    if not name:
        return root.id
    leads = ck.setdefault("lead_ids", {})
    if name in leads and rt.a.get(leads[name]) is not None:
        return leads[name]
    members = ck["leads"]["groups"][name]
    scale = sum(ck["nodes"][i]["replicas"] for i in members) + 1
    base = rt.limits.default_budget.to_dict()
    budget = AgentBudget.from_dict({k: (v * scale if k in SUMMED_KEYS else v) for k, v in base.items()})
    lid = rt.spawn(AgentSpec(objective=f"Lead {name}: own and integrate {len(members)} board item(s) of the plan",
                             instructions=LEAD_INSTRUCTIONS, parent_id=root.id, name=name, model_role="solver",
                             workspace="shared", mode="background", capabilities=["lead"], budget=budget),
                   actor=root.id, run=False)
    leads[name] = lid
    rt.a.update(root.id, checkpoint={**(rt.record(root.id).checkpoint or {}), "lead_ids": leads})
    return lid


def _ready_capacity(rt) -> bool:
    return len(rt.slots) < rt.limits.max_running


def run_multi_agent(rt, state, emit, cancel):
    from ..jobs import plan_dag, validate_dag
    from ..orchestrator import Outcome
    from ..verification import base as vb
    h, L = rt.h, rt.limits
    root = rt.ensure_task_agent(state.task_id, state.session_id, state.request, name="root")
    ck = dict(root.checkpoint or {})
    notes: list[str] = []

    # ---- 1. decompose (once; a resumed run reuses the persisted board)
    if not rt.a.items(root.id):
        nodes = plan_dag(h, state.request, state.task_id, emit, cancel)
        order = validate_dag(nodes)
        by_id = {n["id"]: n for n in nodes}
        base = L.default_budget.to_dict()
        mult = len(nodes) + 2
        rt.a.update(root.id, budget={k: (v * mult if k in SUMMED_KEYS else v) for k, v in base.items()})
        ids = {}
        meta = {}
        for nid in order:
            n = by_id[nid]
            iid = f"{root.id[:6]}-{nid}"[:40]
            ids[nid] = iid
            acc = [str(a) for a in (n.get("acceptance") or [])]
            rt.board.post(root.id, n.get("title") or nid, n["request"], [ids[d] for d in n.get("deps", [])], root.id,
                          item_id=iid)
            meta[iid] = {"mode": n.get("mode"), "acceptance": acc, "replicas": _replicas(n),
                         "capabilities": [str(c) for c in (n.get("capabilities") or [])]}
        ck["leads"] = _plan_leads(L, [ids[nid] for nid in order], meta)
        ck["nodes"] = meta
        rt.a.update(root.id, checkpoint=ck)
        emit("subtask", {"agents": root.id, "nodes": len(nodes)})
    ck = dict(rt.record(root.id).checkpoint or {})
    groups: dict[str, list[str]] = ck.get("groups") or {}
    original_total = len(rt.a.items(root.id))

    # ---- 2. schedule workers, integrate results
    interrupted_by_cancel = False
    while True:
        if cancel.is_set():
            interrupted_by_cancel = True
            break
        items = rt.board.list(root.id)
        by_id = {i["id"]: i for i in items}
        progressed = False
        # a worker may mark its own item done (board_complete) and still fail afterwards: only the coordinator's
        # landing of a COMPLETED worker makes an item count as done for dependents
        for it in items:
            if it["status"] == "done" and it["id"] not in groups and it.get("assignee"):
                holder = rt.a.get(it["assignee"])
                if holder is not None and holder.status in TERMINAL and holder.status != "completed":
                    rt.a.item_update(it["id"], where_status=("done",), status="claimed")
                    it["status"] = "claimed"
                elif holder is not None and holder.status == "completed" and not (holder.checkpoint or {}).get("integrated"):
                    _land(rt, root, holder, notes)
                    progressed = True
        # reconcile claimed items whose holder died / finished
        for it in items:
            if it["status"] != "claimed":
                continue
            if it["id"] in groups:
                progressed |= _settle_group(rt, root, it, groups[it["id"]], ck, notes, emit)
                continue
            holder = rt.a.get(it["assignee"])
            if holder is None or holder.status in TERMINAL:
                if holder is not None and holder.status == "completed":
                    _land(rt, root, holder, notes)
                    rt.board.complete(it["id"], holder.id, {"answer": (holder.result or {}).get("answer", ""),
                                                            "agent": holder.id,
                                                            "verification": (holder.result or {}).get("verification_status")})
                    progressed = True
                    continue
                if it["attempts"] < MAX_ATTEMPTS:
                    rt.a.item_update(it["id"], where_status=("claimed",), status="open", assignee=None)
                    notes.append(f"item {it['title']}: retrying after {holder.status if holder else 'lost'} worker")
                else:
                    rt.a.item_update(it["id"], where_status=("claimed",), status="failed",
                                     result={"answer": "", "error": (holder.error if holder else "worker lost")})
                progressed = True
            elif holder.status in ("paused", "interrupted"):
                rt.resume(holder.id, cascade=False)
        # block items whose dependencies failed
        for it in items:
            if it["status"] == "open" and any(by_id.get(d, {}).get("status") == "failed" for d in it["deps"]):
                rt.a.item_update(it["id"], where_status=("open",), status="failed",
                                 result={"answer": "", "error": "blocked: a dependency failed"})
                progressed = True
        # dispatch ready work
        for it in rt.board.ready(root.id):
            if not _deps_landed(rt, by_id, it, groups):
                continue
            if not _ready_capacity(rt):
                break
            try:
                _dispatch(rt, root, it, ck, groups)
                progressed = True
            except AgentError as e:
                if "max_running" in str(e):
                    break
                rt.a.item_update(it["id"], status="failed", result={"answer": "", "error": str(e)})
                notes.append(f"item {it['title']}: could not start a worker ({e})")
                progressed = True
        items = rt.board.list(root.id)
        if all(i["status"] in ("done", "failed") for i in items):
            break
        if not progressed:
            with rt.cond:
                rt.cond.wait(0.1)

    rt.a.update(root.id, checkpoint={**(rt.record(root.id).checkpoint or {}), "groups": groups})
    if not interrupted_by_cancel:
        _close_leads(rt, root, ck)
    if interrupted_by_cancel:
        for c in rt.a.children(root.id):
            if c.status in ("pending", "running"):
                rt.pause(c.id)
        return Outcome("(multi-agent run stopped; resume it to continue)", "cancelled", state.task_id, "agentic",
                       mode="multi_agent", notes=["cancelled; sub-agents paused and resumable"])

    # ---- 3. synthesize
    items = rt.board.list(root.id)
    ok = all(i["status"] == "done" for i in items)
    results = []
    for i in items:
        r = i["result"] or {}
        results.append(f"## {i['title']} [{i['status']}]\n{str(r.get('answer') or r.get('error') or '')[:6000]}")
    arts = [a for c in rt.a.children(root.id) for a in (c.result or {}).get("artifacts", [])]
    final_text = _synthesize(rt, state, emit, cancel, results, arts, notes)

    # ---- 4. independent verification
    verdict = None
    vstatus, status = vb.UNVERIFIED, "completed" if ok else "partial"
    if L.verify_results and ok:
        criteria = [c for m in (ck.get("nodes") or {}).values() for c in m.get("acceptance", [])][:20]
        cmds = []
        try:
            from ..coding import detect_tests
            cmds = detect_tests(h.cfg.workspace_path)["commands"][:1]
        except Exception:
            pass
        verdict = aggregate.verify_independently(rt, root.id, state.request, criteria or ["the objective is fully met"],
                                                 artifacts=arts, commands=cmds, answer=final_text)
        notes.append(f"independent verification: {verdict['verdict']} (evidence: {verdict['evidence_level']}) "
                     f"{verdict.get('summary', '')}".strip())
        if verdict["verdict"] == "pass":
            vstatus = vb.EVIDENCE if verdict["evidence_level"] == "executed" else vb.REVIEWED
        elif verdict["verdict"] == "fail":
            vstatus, status = vb.FAILED, "failed_verification"
        else:
            status = "completed_unverified"
    elif not ok:
        vstatus = vb.FAILED if any(i["status"] == "failed" for i in items) else vb.UNVERIFIED
    notes += [f"agent {c.name} ({c.id}): {c.status}" for c in rt.a.children(root.id)]
    out = Outcome(final_text, status, state.task_id, "agentic", notes=notes, mode="multi_agent", verification_status=vstatus)
    out.metrics = {"agents": rt.a.count(root=root.id), "items": len(items), "verification": verdict,
                   "board_items_total": original_total}
    return out


def _dispatch(rt, root, it, ck, groups) -> None:
    meta = _meta(ck, it["id"])
    mode = meta.get("mode") if meta.get("mode") in ("software", "research", "verify_first", "tools") else "tools"
    role = "code" if mode == "software" and "code" in rt.h.roles else "solver"
    replicas = max(1, min(int(meta.get("replicas") or 1), 3))
    parent = _lead_for(rt, root, it, ck)
    base = dict(objective=f"{it['title']}\n\n{it['detail']}", instructions=WORKER_INSTRUCTIONS, parent_id=parent,
                name=(it["title"] or "worker")[:40], model_role=role, workspace=rt.limits.workspace, mode="background",
                capabilities=meta.get("capabilities") or [], task_mode=mode, criteria=meta.get("acceptance") or [])
    if replicas == 1:
        spec = AgentSpec(**base, board_item=it["id"], board_managed=True)
        aid = rt.spawn(spec, actor=parent)
        rt.registry.register(aid, ["worker"])
        return
    aids = []
    for _ in range(replicas):
        aids.append(rt.spawn(AgentSpec(**base), actor=parent))
    groups[it["id"]] = aids
    rt.board.assign(it["id"], aids[0], root.id)
    rt.a.update(root.id, checkpoint={**(rt.record(root.id).checkpoint or {}), "groups": groups})


def _deps_landed(rt, by_id, it, groups) -> bool:
    """Dependencies count only when their (non-group) worker completed AND its workspace changes were integrated."""
    for d in it["deps"]:
        dep = by_id.get(d)
        if dep is None or dep["status"] != "done":
            return False
        if d in groups or not dep.get("assignee"):
            continue
        holder = rt.a.get(dep["assignee"])
        if holder is None or holder.status != "completed" or not (holder.checkpoint or {}).get("integrated"):
            return False
    return True


def _close_leads(rt, root, ck) -> None:
    from . import model as M
    ck = dict(rt.record(root.id).checkpoint or {}) or ck
    items = {i["id"]: i for i in rt.board.list(root.id)}
    for name, lid in (ck.get("lead_ids") or {}).items():
        members = (ck.get("leads") or {}).get("groups", {}).get(name, [])
        statuses = [items[m]["status"] for m in members if m in items]
        ok = bool(statuses) and all(s == "done" for s in statuses)
        rec = rt.a.get(lid)
        if rec is not None and rec.status not in M.TERMINAL:
            rt.a.update(lid, status=M.COMPLETED if ok else M.FAILED,
                        result={"answer": f"{name}: {statuses.count('done')}/{len(statuses)} items done", "artifacts": []})


def _land(rt, root, child, notes) -> bool:
    """Integrate a finished worker's workspace into the root workspace; resolve conflicts with a resolver agent."""
    ck = dict(child.checkpoint or {})
    if ck.get("integrated"):
        return False
    res = rt.integrate(child.id)
    if res.get("conflicts"):
        notes.append(f"integration conflict from {child.name}: " + ", ".join(c["path"] for c in res["conflicts"]))
        res = _resolve(rt, root, child, res, notes)
    ck["integrated"] = True
    ck["integration"] = {k: res.get(k) for k in ("applied", "conflicts", "ok")}
    rt.a.update(child.id, checkpoint=ck)
    if not res.get("ok", True):
        notes.append(f"conflicts from {child.name} remain unresolved: " + ", ".join(c["path"] for c in res["conflicts"]))
    return True


def _resolve(rt, root, child, res, notes) -> dict:
    paths = [c["path"] for c in res["conflicts"]]
    task = (f"Integration conflict between worker '{child.name}' (agent id {child.id}) and the project. Conflicting "
            f"paths: {paths}. Reasons: {json.dumps(res['conflicts'])[:1500]}\nMerge them.")
    try:
        rid = rt.spawn(AgentSpec(objective=task, instructions=RESOLVER_INSTRUCTIONS, parent_id=root.id,
                                 name="resolver", model_role="solver", workspace="isolated", mode="sync",
                                 capabilities=["integration"], task_mode="software",
                                 criteria=[f"{p} merges both versions" for p in paths]), actor=root.id)
    except AgentError as e:
        notes.append(f"could not start a conflict resolver: {e}")
        return res
    rec = rt.record(rid)
    if rec.status != "completed":
        notes.append(f"conflict resolver ended {rec.status}")
        return res
    merged = rt.integrate(rid)
    if merged.get("ok"):
        notes.append(f"conflicts in {paths} resolved by agent {rid}")
        return {"applied": list(res.get("applied", [])) + merged.get("applied", []), "conflicts": [], "ok": True}
    return {**res, "conflicts": merged.get("conflicts", res["conflicts"]), "ok": False}


def _settle_group(rt, root, it, aids, ck, notes, emit) -> bool:
    """Redundant workers on one item: arbitrate by evidence once all have finished (never by majority)."""
    recs = [rt.record(a) for a in aids]
    if not all(r.status in TERMINAL for r in recs):
        return False
    done = [r for r in recs if r.status == "completed"]
    cands = [{"agent_id": r.id, "answer": (r.result or {}).get("answer", "")} for r in done]
    cmds = []
    try:
        from ..coding import detect_tests
        cmds = detect_tests(rt.workspace_path(done[0].id))["commands"][:1] if done else []
    except Exception:
        pass
    if not done:
        rt.a.item_update(it["id"], status="failed", result={"answer": "", "error": "all replicas failed"})
        return True
    arb = aggregate.arbitrate(rt, cands, it["detail"], _meta(ck, it["id"]).get("acceptance"), cmds) if len(done) > 1 else \
        {"outcome": "agreement", "winner": done[0].id, "basis": "single completed replica"}
    notes.append(f"arbitration for '{it['title']}': {arb['outcome']} ({arb['basis']})")
    emit("subtask", {"arbitration": arb["outcome"], "item": it["id"]})
    rt.event(root.id, "agent_arbitration", {"item": it["id"], "outcome": arb["outcome"], "winner": arb.get("winner")})
    if arb["outcome"] == "inconclusive":
        rt.a.item_update(it["id"], status="failed", result={"answer": "", "error": "replicas disagree and the evidence "
                                                            "is inconclusive", "arbitration": arb})
        return True
    winner = rt.record(arb["winner"])
    _land(rt, root, winner, notes)
    rt.a.item_update(it["id"], status="done", result={"answer": (winner.result or {}).get("answer", ""),
                                                      "agent": winner.id, "arbitration": arb["outcome"]})
    for r in recs:
        if r.id != winner.id and r.workspace.get("mode") == "isolated":
            rt._discard_ws(r.id)
    return True


def _synthesize(rt, state, emit, cancel, results, arts, notes) -> str:
    from ..context import Item
    h = rt.h
    body = (f"OBJECTIVE:\n{state.request}\n\nSUB-AGENT RESULTS:\n" + "\n\n".join(results)
            + "\n\nFILES PRODUCED:\n" + ("\n".join(f"- {a['path']}" for a in arts) or "(none)")
            + ("\n\nINTEGRATION NOTES:\n" + "\n".join(notes) if notes else ""))
    items = [Item("ssys", "system", {"role": "system", "content": SYNTH_SYSTEM}, required=True),
             Item("sreq", "request", {"role": "user", "content": body[:60000]}, required=True)]
    try:
        res = h._generate(state.task_id, "synthesize", items, None, emit, cancel, role="solver", think=False)
        text = (res.content or "").strip()
        if text:
            return text
    except Exception as e:
        notes.append(f"synthesis failed ({e}); returning concatenated results")
    return "\n\n".join(results)
