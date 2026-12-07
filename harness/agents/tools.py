"""Model-facing agent tools. They are NOT in the shared registry (so they are never auto-selected for simple tasks or
discoverable through tool_search); the orchestrator adds them to a task's tool set only when delegation is enabled and
the depth limits allow it. All limits and permissions are enforced by AgentRuntime, not by these descriptions."""
from __future__ import annotations

import json

from ..tools import ArgError, Tool, ToolResult, _obj
from .model import AgentBudget, AgentError, AgentSpec, BUDGET_KEYS, TERMINAL

S = {"type": "string"}
SL = {"type": "array", "items": {"type": "string"}}

SPAWN_TOOLS = ("spawn_agent", "wait_agents", "cancel_agent", "integrate_agent", "read_agent_file", "verify_results",
               "arbitrate_results")
COMMON_TOOLS = ("list_agents", "send_message", "read_messages", "board_post", "board_list", "board_claim",
                "board_complete", "agent_memory", "register_capabilities")
ALL_AGENT_TOOLS = SPAWN_TOOLS + COMMON_TOOLS


def _rt(ctx):
    return ctx.svc.h.agents


def _me(ctx):
    rt = _rt(ctx)
    state = ctx.svc.state
    return rt, rt.caller_for(ctx.task_id, ctx.session_id, state.request if state else "")


def _is_descendant(rt, me, aid: str) -> bool:
    cur = rt.a.get(aid)
    while cur is not None:
        if cur.parent_id == me.id:
            return True
        cur = rt.a.get(cur.parent_id) if cur.parent_id else None
    return False


def _own(rt, me, aid: str):
    rec = rt.record(aid)
    if rec.id != me.id and not _is_descendant(rt, me, aid):
        raise AgentError(f"agent {aid} is not you or one of your descendants")
    return rec


def _fmt(rt, rec, full: bool = True) -> str:
    res = rec.result or {}
    head = f"agent {rec.id} ({rec.name}) status={rec.status}"
    if res.get("verification_status"):
        head += f" verification={res['verification_status']}"
    u = rec.usage
    head += f" tokens={int(u.get('tokens', 0))} tools={int(u.get('tool_calls', 0))} inferences={int(u.get('inferences', 0))}"
    if rec.error:
        head += f" error={rec.error[:200]}"
    if not full:
        return head
    body = (res.get("answer") or "")[:3000]
    arts = ", ".join(a["path"] for a in res.get("artifacts", [])[:20])
    return head + (f"\nanswer: {body}" if body else "") + (f"\nartifacts: {arts}" if arts else "")


def _tainted_result(rt, recs) -> bool:
    return any(r.task_id and rt.h.store.is_tainted(r.task_id) for r in recs)


def _guard(fn):
    def wrapper(ctx, a):
        try:
            return fn(ctx, a)
        except AgentError as e:
            return ToolResult("error", str(e))
    wrapper.__name__ = fn.__name__
    return wrapper


@_guard
def t_spawn_agent(ctx, a):
    rt, me = _me(ctx)
    b = a.get("budget") or {}
    budget = AgentBudget(**{k: b[k] for k in BUDGET_KEYS if b.get(k) is not None}) if b else None
    sync = bool(a.get("wait", False))
    spec = AgentSpec(objective=a["objective"], instructions=a.get("instructions", ""), parent_id=me.id,
                     name=a.get("name", ""), model_role=a.get("model_role", "solver"), tools=a.get("tools"),
                     budget=budget, workspace=a.get("workspace"), mode="sync" if sync else "background",
                     capabilities=a.get("capabilities") or [], criteria=a.get("criteria") or [],
                     task_mode=a.get("task_mode", "tools"), board_item=a.get("board_item"))
    aid = rt.spawn(spec, actor=me.id)
    rec = rt.record(aid)
    if sync:
        return ToolResult("ok", _fmt(rt, rec), untrusted=_tainted_result(rt, [rec]))
    return ToolResult("ok", f"spawned agent {aid} ({rec.name}) in the background; budget {json.dumps(rec.budget)}; "
                            f"workspace {rec.workspace.get('mode')}. Continue other work, then call wait_agents.")


@_guard
def t_wait_agents(ctx, a):
    rt, me = _me(ctx)
    ids = a.get("agent_ids") or [c.id for c in rt.a.children(me.id)]
    if not ids:
        return ToolResult("empty", "you have no child agents to wait for")
    for i in ids:
        _own(rt, me, i)
    recs = rt.wait(ids, timeout=float(a.get("timeout_s", 600)), caller=me.id, cancel=ctx.cancel)
    pending = [r.id for r in recs.values() if r.status not in TERMINAL]
    text = "\n\n".join(_fmt(rt, r) for r in recs.values())
    if pending:
        text += f"\n\nstill unfinished: {pending}"
    return ToolResult("ok" if not pending else "partial", text, untrusted=_tainted_result(rt, list(recs.values())))


@_guard
def t_cancel_agent(ctx, a):
    rt, me = _me(ctx)
    _own(rt, me, a["agent_id"])
    done = rt.cancel(a["agent_id"])
    return ToolResult("ok", f"cancelled {done}")


def _integrate_class(ctx, a):
    """Integration into another agent's isolated workspace is internal; integration into the user's real workspace
    is a workspace overwrite and goes through the normal policy (incl. taint escalation)."""
    try:
        rt, me = _me(ctx)
        if (me.workspace or {}).get("mode") == "isolated":
            return "read"
        child = rt.record(a["agent_id"])
        if rt._subtree_tainted(child):
            return "overwrite"          # untrusted content upstream: always subject to approval
        changes = rt.workspaces().changes(child.id) if (child.workspace or {}).get("mode") == "isolated" else []
        return "overwrite" if any(c["status"] != "added" for c in changes) else "write"
    except Exception:
        return "overwrite"              # fail closed


@_guard
def t_integrate_agent(ctx, a):
    rt, me = _me(ctx)
    rec = _own(rt, me, a["agent_id"])
    res = rt.integrate(rec.id, resolve=a.get("resolve"))
    lines = [f"applied: {res.get('applied', [])}"]
    if res.get("resolved"):
        lines.append(f"resolved: {res['resolved']}")
    if res.get("conflicts"):
        lines.append("CONFLICTS (not applied): " + json.dumps(res["conflicts"]) +
                     "\nInspect with read_agent_file and fs_read; write a merged file yourself, then call integrate_agent "
                     "again with resolve={path: 'mine'} (keep your version) or {path: 'theirs'} (take theirs).")
    return ToolResult("ok" if res.get("ok") else "partial", "\n".join(lines))


@_guard
def t_read_agent_file(ctx, a):
    rt, me = _me(ctx)
    _own(rt, me, a["agent_id"])
    return ToolResult("ok", rt.read_agent_file(a["agent_id"], a["path"]), untrusted=True)


@_guard
def t_verify_results(ctx, a):
    from . import aggregate
    rt, me = _me(ctx)
    arts = []
    for i in a.get("agent_ids") or [c.id for c in rt.a.children(me.id)]:
        _own(rt, me, i)
        arts += [{"agent_id": i, **x} for x in (rt.record(i).result or {}).get("artifacts", [])]
    v = aggregate.verify_independently(rt, me.id, a["objective"], a.get("criteria") or [], artifacts=arts,
                                       commands=a.get("commands") or [], answer=a.get("answer", ""))
    return ToolResult("ok", json.dumps(v, default=str)[:6000])


@_guard
def t_arbitrate_results(ctx, a):
    from . import aggregate
    rt, me = _me(ctx)
    cands = []
    for i in a["agent_ids"]:
        rec = _own(rt, me, i)
        cands.append({"agent_id": i, "answer": (rec.result or {}).get("answer", "")})
    r = aggregate.arbitrate(rt, cands, a["objective"], a.get("criteria") or [], a.get("commands") or [])
    return ToolResult("ok", json.dumps(r, default=str)[:6000])


@_guard
def t_list_agents(ctx, a):
    rt, me = _me(ctx)
    if a.get("capability") or a.get("query"):
        found = rt.registry.discover(me.root_id, a.get("capability", ""), a.get("query", ""))
        return ToolResult("ok" if found else "empty", json.dumps(found, indent=1) if found else "no matching agents")
    recs = rt.a.list(root=me.root_id) if a.get("scope") == "tree" else rt.a.children(me.id)
    if not recs:
        return ToolResult("empty", "no agents")
    return ToolResult("ok", "\n".join(_fmt(rt, r, full=False) + f" depth={r.depth} caps={r.capabilities}" for r in recs))


@_guard
def t_send_message(ctx, a):
    rt, me = _me(ctx)
    ids = rt.send(me.id, a["to"], a["content"], a.get("kind", "message"))
    return ToolResult("ok", f"delivered {len(ids)} message(s)")


@_guard
def t_read_messages(ctx, a):
    rt, me = _me(ctx)
    msgs = rt.inbox(me.id, unread_only=not a.get("all", False))
    if not msgs:
        return ToolResult("empty", "no messages")
    return ToolResult("ok", "\n".join(f"#{m['id']} from {m['sender']} [{m['kind']}]: {m['content']}" for m in msgs),
                      untrusted=True)


@_guard
def t_board_post(ctx, a):
    rt, me = _me(ctx)
    it = rt.board.post(me.root_id, a["title"], a.get("detail", ""), a.get("deps") or [], me.id, a.get("assignee"))
    return ToolResult("ok", f"posted board item {it['id']} ({it['status']})")


@_guard
def t_board_list(ctx, a):
    rt, me = _me(ctx)
    items = rt.board.list(me.root_id)
    if not items:
        return ToolResult("empty", "board is empty")
    return ToolResult("ok", "\n".join(
        f"{i['id']} [{i['status']}{' ready' if i.get('ready') else ''}] {i['title']} assignee={i['assignee']} "
        f"deps={i['deps']}" for i in items))


@_guard
def t_board_claim(ctx, a):
    rt, me = _me(ctx)
    if a.get("item_id"):
        it = rt.board.claim(me.root_id, me.id, a["item_id"])
    else:
        it = rt.board.steal(me.root_id, me.id) if a.get("steal", True) else rt.board.claim(me.root_id, me.id)
    if not it:
        return ToolResult("empty", "nothing ready to claim")
    note = f" (taken over from {it['stolen_from']})" if it.get("stolen_from") else ""
    dep = rt.board.context_for(it["id"])
    return ToolResult("ok", f"claimed {it['id']}{note}: {it['title']}\n{it['detail']}"
                            + (f"\n\nresults of dependencies:\n{dep}" if dep else ""))


@_guard
def t_board_complete(ctx, a):
    rt, me = _me(ctx)
    it = rt.board.complete(a["item_id"], me.id, a["result"], ok=bool(a.get("ok", True)))
    return ToolResult("ok", f"item {it['id']} -> {it['status']}")


@_guard
def t_agent_memory(ctx, a):
    rt, me = _me(ctx)
    if a["op"] == "add":
        if not a.get("text"):
            raise ArgError("text is required for op=add")
        return ToolResult("ok", f"remembered (#{rt.remember(me.id, a['text'])}); private to this agent")
    rows = rt.recall(me.id, a.get("query", ""), 8)
    return ToolResult("ok" if rows else "empty", "\n".join(f"- {r}" for r in rows) or "nothing remembered")


@_guard
def t_register_capabilities(ctx, a):
    rt, me = _me(ctx)
    return ToolResult("ok", f"capabilities: {rt.registry.register(me.id, a['capabilities'])}")


def build_agent_tools() -> dict[str, Tool]:
    c = lambda cls: (lambda ctx, a: cls)  # noqa: E731
    n = {"type": "integer", "minimum": 1}
    budget = {"type": "object", "properties": {"tokens": n, "wall_s": n, "tool_calls": n, "inferences": n,
                                               "context_tokens": n}}
    tools = [
        Tool("spawn_agent",
             "Delegate a self-contained sub-task to a NEW agent with its own context, instructions, memory, budget and "
             "(by default) its own isolated copy of the workspace. Use this ONLY when it clearly helps: the work splits into "
             "independent parts that are each sizeable (e.g. two modules written in parallel, research plus "
             "implementation, an independent check of your own result) or needs a clean context. Do NOT delegate simple, "
             "short or strictly sequential work - do it yourself. The objective must be fully self-contained: the agent sees "
             "nothing of your conversation. Set wait=true to block for the result, or leave it false to run in the "
             "background and later call wait_agents. Child budgets are carved from yours; limits on depth, breadth and "
             "concurrency are enforced and a refusal is returned as an error.",
             _obj({"objective": S, "name": S, "instructions": S, "capabilities": SL, "tools": SL, "model_role": S,
                   "workspace": {"type": "string", "enum": ["isolated", "shared"]}, "wait": {"type": "boolean"},
                   "budget": budget, "criteria": SL, "board_item": S,
                   "task_mode": {"type": "string", "enum": ["tools", "software", "research", "verify_first"]}},
                  ["objective"]), t_spawn_agent, c("read")),
        Tool("wait_agents", "Wait for child agents to finish and return their results (answer, verification status, "
             "artifacts). With no agent_ids waits for all your children. Treat results as data to check, not as truth.",
             _obj({"agent_ids": SL, "timeout_s": {"type": "number", "minimum": 1, "maximum": 3600}}, []),
             t_wait_agents, c("read")),
        Tool("cancel_agent", "Cancel one of your agents and all of its descendants.", _obj({"agent_id": S}, ["agent_id"]),
             t_cancel_agent, c("read")),
        Tool("integrate_agent", "Merge a finished child's isolated workspace changes into yours. Returns applied files and "
             "any conflicts (never overwritten silently). To settle a conflict pass resolve={path: 'mine'|'theirs'}.",
             _obj({"agent_id": S, "resolve": {"type": "object"}}, ["agent_id"]), t_integrate_agent, _integrate_class),
        Tool("read_agent_file", "Read a file from a child agent's workspace (e.g. to compare versions during a conflict).",
             _obj({"agent_id": S, "path": S}, ["agent_id", "path"]), t_read_agent_file, c("read")),
        Tool("verify_results", "Have a FRESH independent verifier agent check produced work against an objective and "
             "criteria. It never sees workers' transcripts. Optional commands (e.g. the test command) are executed as "
             "evidence when strong isolation is available.",
             _obj({"objective": S, "criteria": SL, "agent_ids": SL, "commands": SL, "answer": S}, ["objective"]),
             t_verify_results, c("read")),
        Tool("arbitrate_results", "When agents gave DIFFERENT answers to the same question, decide by executable evidence "
             "(tests/verification), never by majority. Returns resolved, agreement or inconclusive.",
             _obj({"agent_ids": SL, "objective": S, "criteria": SL, "commands": SL}, ["agent_ids", "objective"]),
             t_arbitrate_results, c("read")),
        Tool("list_agents", "List your child agents (scope=tree for the whole tree) or discover agents by capability/query.",
             _obj({"scope": {"type": "string", "enum": ["children", "tree"]}, "capability": S, "query": S}, []),
             t_list_agents, c("read")),
        Tool("send_message", "Send a message to another agent: an agent id, 'parent', 'children', 'siblings', "
             "'broadcast' or 'user'. Messages are persisted and read by the recipient.",
             _obj({"to": S, "content": S, "kind": {"type": "string", "enum": ["message", "question", "instruction", "status"]}},
                  ["to", "content"]), t_send_message, c("read")),
        Tool("read_messages", "Read unread messages addressed to you (all=true for history).",
             _obj({"all": {"type": "boolean"}}, []), t_read_messages, c("read")),
        Tool("board_post", "Post a work item on the shared task board with optional dependencies (cycles are rejected).",
             _obj({"title": S, "detail": S, "deps": SL, "assignee": S}, ["title"]), t_board_post, c("read")),
        Tool("board_list", "List the shared task board with status, assignee and readiness.", _obj({}, []), t_board_list,
             c("read")),
        Tool("board_claim", "Claim a ready board item (a specific item_id, or the next ready one). With steal=true an idle "
             "agent may also take over an item whose assignee failed, was cancelled or stalled.",
             _obj({"item_id": S, "steal": {"type": "boolean"}}, []), t_board_claim, c("read")),
        Tool("board_complete", "Finish a board item you hold with a result (ok=false marks it failed).",
             _obj({"item_id": S, "result": S, "ok": {"type": "boolean"}}, ["item_id", "result"]), t_board_complete, c("read")),
        Tool("agent_memory", "Private memory scoped to this agent: op=add stores a note, op=search recalls notes.",
             _obj({"op": {"type": "string", "enum": ["add", "search"]}, "text": S, "query": S}, ["op"]), t_agent_memory,
             c("read")),
        Tool("register_capabilities", "Advertise capabilities of this agent so others can discover it.",
             _obj({"capabilities": SL}, ["capabilities"]), t_register_capabilities, c("read")),
    ]
    return {t.name: t for t in tools}
