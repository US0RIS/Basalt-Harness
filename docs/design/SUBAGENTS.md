# Dynamic subagents — architecture contract (v0.3.0)

Status: authoritative interface contract for implementation workstreams. Owner: principal architect.
Requirement source: SPECIFICATION.md §21 (expansion). This document fixes module boundaries and interfaces so
parallel workstreams integrate cleanly.

## Principles

* An agent is a first-class durable entity, not a prompt role. Planner/reviewer roles remain, but agents are
  created dynamically at runtime by other agents (or the user) with their own objective, instructions, context,
  memory, model, tools, budgets and workspace.
* Every agent executes through the normal production path (`Harness.ask` → router → tool loop → verification),
  with its own session id (independent context window and engine slot/session affinity) and its own task id
  (checkpoints, tool history, verification records). No parallel "toy" loop.
* Agents that use the same model share one adapter/endpoint → one copy of the weights. Independence is in the
  context, not in the weights.
* "Parallel" means logically concurrent. Physical inference concurrency is decided by the resource-aware
  `InferenceGate` (KV/VRAM/RAM/residency aware). Agents queue or interleave when resources do not allow
  concurrent contexts.

## Modules (package `harness/agents/`)

| Module | Responsibility |
|---|---|
| `model.py` | `AgentSpec`, `AgentRecord`, `AgentLimits`, `AgentBudget` dataclasses, status enum |
| `store.py` | persistence helpers over the main `Store` (migration 3 tables below) |
| `runtime.py` | `AgentRuntime`: spawn / run / wait / pause / resume / cancel / terminate, recursion limits, budget accounting, background threads, crash recovery |
| `board.py` | shared task board + dependency graph, claim / assign / reassign / work stealing |
| `messaging.py` | per-agent mailboxes (persisted), broadcast to parent/children/siblings |
| `registry.py` | capability registration and discovery (agents advertise capabilities; parents query) |
| `workspace.py` | isolated agent workspaces (git worktree when the workspace is a git repo, snapshot copy otherwise), diff, conflict detection, controlled 3-way integration |
| `aggregate.py` | result aggregation, independent verification agent, disagreement detection, evidence-based arbitration |
| `tools.py` | model-facing tools: `spawn_agent`, `wait_agents`, `send_message`, `read_messages`, `board_post`, `board_claim`, `board_complete`, `board_list`, `list_agents`, `cancel_agent`, `integrate_agent` |

## Data model (Store migration 3)

```
agents(id PK, parent_id, root_id, depth, name, objective, instructions, capabilities JSON, model_role, model,
       tools JSON, policy JSON, budget JSON, usage JSON, status, task_id, session_id, workspace JSON,
       result JSON, error, created, updated, checkpoint JSON)
agent_messages(id PK, root_id, sender, recipient, kind, content, ts, read_at)
board_items(id PK, root_id, title, detail, deps JSON, status, assignee, created_by, result JSON, attempts, created, updated)
agent_artifacts(id PK, agent_id, root_id, path, sha, kind, provenance JSON, created)
```
Status: `pending → running ↔ paused → (completed | failed | cancelled | terminated | budget_exhausted | interrupted)`.
On store open, `running` agents become `interrupted` (crash recovery), resumable via `AgentRuntime.resume`.

## Runtime interface

```python
rt = AgentRuntime(harness)                      # harness.agents
aid = rt.spawn(AgentSpec(objective=..., instructions=..., parent_id=None|id, model_role="solver"|"code"|...,
               tools=[...]|None, budget=AgentBudget(tokens, wall_s, tool_calls, inferences, context_tokens),
               workspace="shared"|"isolated", mode="sync"|"background", capabilities=[...], name=...))
rt.run(aid) / rt.wait([aids], timeout) -> {aid: AgentRecord}
rt.pause(aid) / rt.resume(aid) / rt.cancel(aid) / rt.terminate(aid)   # cascade to descendants
rt.send(sender, recipient|"parent"|"children"|"broadcast", content); rt.inbox(aid)
rt.tree(root_id) -> nested dict for API/dashboard
```

Execution of an agent = `harness.ask(session_id=<agent session>, user_text=<objective + inbox + board context>,
app_instructions=<instructions>, flags={"agent_id": aid, "tool_allowlist": [...], "workspace": <path>, ...})`.
The orchestrator honours `flags["tool_allowlist"]` (schema filtering + execution-time enforcement) and
`flags["workspace"]` (ToolContext workspace override), and charges usage to the agent budget.

## Limits (config `agents`)

```json
"agents": {"enabled": true, "max_depth": 3, "max_children": 6, "max_total": 24, "max_running": 4,
           "default_budget": {"tokens": 60000, "wall_s": 1800, "tool_calls": 40, "inferences": 30},
           "autonomous_delegation": true, "verify_results": true, "workspace": "isolated"}
```
Child budgets are carved from the parent's remaining budget (never exceed it). Spawn requests beyond depth,
breadth, total or budget are refused with an explicit tool error (fail closed), and audited.

## Scheduling contract (owned by the resource workstream, `harness/scheduler.py`)

`InferenceGate.acquire(cancel, *, role="solver", est_tokens=None, owner=None, priority=None)` — `est_tokens`
is the predicted prompt+output token count for this request, `owner` the agent/task id. The gate admits a
request only if the backend's measured/declared KV capacity, VRAM and RAM can hold it alongside in-flight
requests; otherwise it queues (FIFO within priority). Agents never bypass the gate.

## Verification and arbitration

* Parent receives children's `AgentRecord.result` = `{answer, status, verification_status, artifacts, evidence}`.
* `aggregate.verify_independently(root)` spawns a fresh verifier agent (no access to worker transcripts; only the
  frozen objective/acceptance criteria and produced artifacts) and also runs the deterministic
  `VerificationEngine` where applicable.
* Disagreement: when ≥2 agents answer the same board item, normalized answers are compared; on disagreement each
  candidate is checked against executable evidence (verification engine / tests); the candidate with stronger
  evidence wins; if evidence is inconclusive the outcome is `inconclusive`, never a majority vote.

## API / dashboard

`GET /v1/agents?root=`, `GET /v1/agents/{id}`, `GET /v1/agents/{id}/messages`, `POST /v1/agents` (spawn),
`POST /v1/agents/{id}/{pause|resume|cancel|terminate|message}`, `GET /v1/board?root=`.
The dashboard renders the hierarchy, live status, budgets/usage, messages and results from these endpoints.
