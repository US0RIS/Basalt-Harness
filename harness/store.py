"""Authoritative state: SQLite (WAL) with versioned migrations, corruption recovery, an append-only
event log mirrored to JSONL, and redaction of secrets before anything is persisted."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL, session_id TEXT, task_id TEXT, kind TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, created REAL, title TEXT);
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, ts REAL, task_id TEXT);
CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, session_id TEXT, request TEXT, route TEXT, contract TEXT,
    contract_version INTEGER, status TEXT, budget TEXT, created REAL, finished REAL, result TEXT, tainted INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS tool_calls(id TEXT PRIMARY KEY, task_id TEXT, tool TEXT, args TEXT, idem_key TEXT,
    action_class TEXT, decision TEXT, status TEXT, exit_code INTEGER, output TEXT, artifacts TEXT,
    started REAL, ended REAL, provenance TEXT);
CREATE INDEX IF NOT EXISTS tool_calls_idem ON tool_calls(idem_key);
CREATE TABLE IF NOT EXISTS candidates(id INTEGER PRIMARY KEY, task_id TEXT, version INTEGER, contract_version INTEGER,
    content TEXT, sha TEXT, created REAL);
CREATE TABLE IF NOT EXISTS verifications(id INTEGER PRIMARY KEY, task_id TEXT, candidate_version INTEGER, check_id TEXT,
    method TEXT, status TEXT, expected TEXT, actual TEXT, detail TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS evidence(id TEXT PRIMARY KEY, task_id TEXT, source TEXT, locator TEXT, sha TEXT, ts REAL, trust TEXT);
CREATE TABLE IF NOT EXISTS artifacts(id TEXT PRIMARY KEY, task_id TEXT, path TEXT, sha TEXT, size INTEGER, created REAL, kind TEXT);
CREATE TABLE IF NOT EXISTS memory(id INTEGER PRIMARY KEY, scope TEXT, content TEXT, kind TEXT, provenance TEXT,
    status TEXT, confidence REAL, sensitivity TEXT, created REAL, updated REAL);
CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, task_id TEXT, purpose TEXT, model TEXT, backend TEXT,
    prompt_version TEXT, harness_version TEXT, prompt_tokens INTEGER, completion_tokens INTEGER, est_prompt_tokens INTEGER,
    ttft REAL, total_s REAL, prefill_tps REAL, decode_tps REAL, finish_reason TEXT, ts REAL, settings TEXT);
"""

MIGRATIONS: list[tuple[int, list[str]]] = [
    (2, [
        "CREATE TABLE IF NOT EXISTS checkpoints(id INTEGER PRIMARY KEY, task_id TEXT, seq INTEGER, state TEXT, ts REAL)",
        "CREATE INDEX IF NOT EXISTS checkpoints_task ON checkpoints(task_id, seq)",
        """CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, kind TEXT, payload TEXT, status TEXT, priority INTEGER DEFAULT 0,
            attempts INTEGER DEFAULT 0, max_attempts INTEGER DEFAULT 3, next_run_at REAL, lease_owner TEXT, lease_expires REAL,
            schedule TEXT, created REAL, updated REAL, result TEXT, error TEXT, parent_id TEXT, progress TEXT)""",
        "CREATE INDEX IF NOT EXISTS jobs_ready ON jobs(status, next_run_at)",
        """CREATE TABLE IF NOT EXISTS dag_nodes(job_id TEXT, node_id TEXT, title TEXT, request TEXT, deps TEXT, acceptance TEXT,
            status TEXT, task_id TEXT, result TEXT, attempts INTEGER DEFAULT 0, origin TEXT, PRIMARY KEY(job_id, node_id))""",
        "CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, ts REAL, actor TEXT, action TEXT, target TEXT, decision TEXT, detail TEXT)",
        "CREATE TABLE IF NOT EXISTS documents(id TEXT PRIMARY KEY, path TEXT, title TEXT, sha TEXT, ingested REAL, meta TEXT)",
        """CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, doc_id TEXT, ord INTEGER, text TEXT, start INTEGER,
            end_ INTEGER, heading TEXT, embedding BLOB)""",
        "CREATE TABLE IF NOT EXISTS session_state(session_id TEXT, key TEXT, value TEXT, source TEXT, updated REAL, "
        "superseded INTEGER DEFAULT 0)",
        "CREATE TABLE IF NOT EXISTS summaries(id INTEGER PRIMARY KEY, session_id TEXT, covers TEXT, text TEXT, created REAL)",
        "CREATE TABLE IF NOT EXISTS verifiers(id TEXT PRIMARY KEY, task_id TEXT, plan TEXT, sha TEXT, validation TEXT, created REAL)",
        "CREATE TABLE IF NOT EXISTS kg_triples(id INTEGER PRIMARY KEY, subj TEXT, pred TEXT, obj TEXT, source TEXT, ts REAL)",
        "ALTER TABLE memory ADD COLUMN store TEXT DEFAULT 'semantic'",
        "ALTER TABLE memory ADD COLUMN key TEXT",
        "ALTER TABLE memory ADD COLUMN valid_to REAL",
        "ALTER TABLE memory ADD COLUMN superseded_by INTEGER",
        "ALTER TABLE memory ADD COLUMN embedding BLOB",
        "ALTER TABLE tool_calls ADD COLUMN isolation TEXT",
        "ALTER TABLE tasks ADD COLUMN mode TEXT",
        "ALTER TABLE tasks ADD COLUMN profile TEXT",
        "ALTER TABLE tasks ADD COLUMN verification_status TEXT",
        "ALTER TABLE tasks ADD COLUMN job_id TEXT",
        "ALTER TABLE runs ADD COLUMN thinking_chars INTEGER",
        "ALTER TABLE runs ADD COLUMN role TEXT",
    ]),
    (3, [
        """CREATE TABLE IF NOT EXISTS agents(id TEXT PRIMARY KEY, parent_id TEXT, root_id TEXT, depth INTEGER DEFAULT 0,
            name TEXT, objective TEXT, instructions TEXT, capabilities TEXT, model_role TEXT, model TEXT, tools TEXT,
            policy TEXT, budget TEXT, usage TEXT, status TEXT, task_id TEXT, session_id TEXT, workspace TEXT, result TEXT,
            error TEXT, created REAL, updated REAL, checkpoint TEXT)""",
        "CREATE INDEX IF NOT EXISTS agents_root ON agents(root_id)",
        "CREATE INDEX IF NOT EXISTS agents_parent ON agents(parent_id)",
        """CREATE TABLE IF NOT EXISTS agent_messages(id INTEGER PRIMARY KEY, root_id TEXT, sender TEXT, recipient TEXT,
            kind TEXT, content TEXT, ts REAL, read_at REAL)""",
        "CREATE INDEX IF NOT EXISTS agent_messages_rcpt ON agent_messages(recipient, read_at)",
        """CREATE TABLE IF NOT EXISTS board_items(id TEXT PRIMARY KEY, root_id TEXT, title TEXT, detail TEXT, deps TEXT,
            status TEXT, assignee TEXT, created_by TEXT, result TEXT, attempts INTEGER DEFAULT 0, created REAL, updated REAL)""",
        "CREATE INDEX IF NOT EXISTS board_root ON board_items(root_id)",
        """CREATE TABLE IF NOT EXISTS agent_artifacts(id TEXT PRIMARY KEY, agent_id TEXT, root_id TEXT, path TEXT, sha TEXT,
            kind TEXT, provenance TEXT, created REAL)""",
        "CREATE INDEX IF NOT EXISTS agent_artifacts_agent ON agent_artifacts(agent_id)",
    ]),
]
# Migration 3 is reserved for the agent tables (added on a separate branch); durability/observability tables are 4.
MIGRATIONS.append((4, [
    "ALTER TABLE checkpoints ADD COLUMN sha TEXT",
    """CREATE TABLE IF NOT EXISTS file_snapshots(id INTEGER PRIMARY KEY, task_id TEXT, call_id TEXT, tool TEXT, checkpoint_seq INTEGER,
        path TEXT, existed INTEGER, sha TEXT, blob TEXT, size INTEGER, ts REAL)""",
    "CREATE INDEX IF NOT EXISTS file_snapshots_task ON file_snapshots(task_id, id)",
    "CREATE TABLE IF NOT EXISTS repro_manifests(task_id TEXT PRIMARY KEY, manifest TEXT, sha TEXT, ts REAL)",
    "CREATE TABLE IF NOT EXISTS progress_log(id INTEGER PRIMARY KEY, task_id TEXT, checkpoint_seq INTEGER, ts REAL, units_done INTEGER, "
    "units_total INTEGER, evidence INTEGER, fraction REAL, detail TEXT)",
    "CREATE INDEX IF NOT EXISTS progress_log_task ON progress_log(task_id, id)",
]))
SCHEMA_VERSION = max(v for v, _ in MIGRATIONS)


def pid_alive(pid: int) -> bool:
    """Is a process with this pid running? (Used to tell a crashed worker from a live one; pid reuse is a known limitation.)"""
    import os
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.restype = ctypes.c_void_p
            h = k32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            code = ctypes.c_ulong()
            ok = k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
            k32.CloseHandle(ctypes.c_void_p(h))
            return bool(ok) and code.value == 259          # STILL_ACTIVE
        except Exception:
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def sha256(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


class Store:
    def __init__(self, data_dir: Path, redactor: Callable | None = None):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "artifacts").mkdir(exist_ok=True)
        self.redact = redactor or (lambda x: x)
        self.lock = threading.RLock()
        self.recovered_from: str | None = None
        self._closed = False
        self.listeners: list[Callable[[dict], None]] = []
        self.db = self._open()
        self.jsonl = open(self.dir / "events.jsonl", "a", encoding="utf-8")
        if self.recovered_from:
            self.event(None, None, "store_recovered", {"corrupt_copy": self.recovered_from})
        self._mark_interrupted()

    # ------------------------------------------------------------ open / migrate / recover
    def _open(self) -> sqlite3.Connection:
        path = self.dir / "harness.db"
        db = None
        try:
            db = self._connect(path)
            ok = db.execute("PRAGMA quick_check").fetchone()[0]
            if ok != "ok":
                raise sqlite3.DatabaseError(f"quick_check: {ok}")
            self._migrate(db)
            return db
        except sqlite3.DatabaseError as e:
            if db is not None:
                db.close()
            stamp = time.strftime("%Y%m%d-%H%M%S")
            aside = path.with_name(f"harness.db.corrupt-{stamp}")
            for suffix in ("", "-wal", "-shm"):
                src = Path(str(path) + suffix)
                if src.exists():
                    src.replace(Path(str(aside) + suffix))
            self.recovered_from = f"{aside} ({e})"
            db = self._connect(path)
            self._migrate(db)
            return db

    @staticmethod
    def _connect(path: Path) -> sqlite3.Connection:
        db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA busy_timeout=10000")
            db.execute("PRAGMA foreign_keys=ON")
        except BaseException:
            db.close()
            raise
        return db

    def _migrate(self, db: sqlite3.Connection) -> None:
        db.executescript(SCHEMA_V1)
        ver = db.execute("PRAGMA user_version").fetchone()[0] or 1
        for target, stmts in MIGRATIONS:
            if ver >= target:
                continue
            db.execute("BEGIN")
            try:
                for s in stmts:
                    try:
                        db.execute(s)
                    except sqlite3.OperationalError as e:
                        if "duplicate column" not in str(e):
                            raise
                db.execute(f"PRAGMA user_version={target}")
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
            ver = target
        try:
            db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(content, content='memory', content_rowid='id')")
            db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(text, heading, content='chunks', content_rowid='id')")
            self.fts = True
        except sqlite3.OperationalError:
            self.fts = False

    def schema_version(self) -> int:
        with self.lock:
            return self.db.execute("PRAGMA user_version").fetchone()[0]

    def _mark_interrupted(self) -> None:
        """Tasks left 'running' by a crash become 'interrupted' (resumable if a checkpoint exists)."""
        with self.lock:
            rows = self.db.execute("SELECT t.id, j.lease_owner, j.lease_expires FROM tasks t LEFT JOIN jobs j ON j.id=t.job_id "
                                   "WHERE t.status IN ('running','waiting_backend')").fetchall()
            import os
            import re as _re
            live = []
            for r in rows:   # a task run by a job whose worker process is still alive belongs to that process: leave it alone
                m = _re.match(r"worker-(\d+)-", r["lease_owner"] or "")
                if m and int(m.group(1)) != os.getpid() and (r["lease_expires"] or 0) > time.time() and pid_alive(int(m.group(1))):
                    live.append(r["id"])
            rows = [r for r in rows if r["id"] not in live]
            for r in rows:
                self.db.execute("UPDATE tasks SET status='interrupted', finished=? WHERE id=?", (time.time(), r["id"]))
                self.event(None, r["id"], "task_interrupted", {"reason": "process ended while task was running",
                                                               "resumable": self.latest_checkpoint(r["id"]) is not None})
            n = self.db.execute("UPDATE tool_calls SET status='ambiguous' WHERE status='started' AND task_id NOT IN (%s)"
                                % ",".join("?" * len(live) or "''"), live).rowcount if live else \
                self.db.execute("UPDATE tool_calls SET status='ambiguous' WHERE status='started'").rowcount
            if n:
                self.event(None, None, "tool_calls_ambiguous", {"count": n})
            # Agents left running/pending by a crash become interrupted (resumable via AgentRuntime.resume).
            n = self.db.execute("UPDATE agents SET status='interrupted', updated=? WHERE status IN ('running','pending')",
                                (time.time(),)).rowcount
            if n:
                self.event(None, None, "agents_interrupted", {"count": n})
            # Expired job leases from a dead worker return to the queue.
            self.db.execute("UPDATE jobs SET status='queued', lease_owner=NULL WHERE status IN ('running','waiting_backend') AND "
                            "(lease_expires IS NULL OR lease_expires < ?)", (time.time(),))

    def close(self):
        with self.lock:
            if self._closed:
                return
            self._closed = True
            try:
                self.jsonl.close()
            finally:
                self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    # ------------------------------------------------------------ events / audit
    def event(self, session_id: str | None, task_id: str | None, kind: str, data: Any) -> None:
        ts = time.time()
        data = self.redact.deep(data) if hasattr(self.redact, "deep") else data
        blob = json.dumps(data, default=str)
        with self.lock:
            if self._closed:
                return
            cur = self.db.execute("INSERT INTO events(ts,session_id,task_id,kind,data) VALUES(?,?,?,?,?)",
                                  (ts, session_id, task_id, kind, blob))
            rec = {"id": cur.lastrowid, "ts": ts, "session": session_id, "task": task_id, "kind": kind, "data": data}
            self.jsonl.write(json.dumps(rec, default=str) + "\n")
            self.jsonl.flush()
        for fn in list(self.listeners):
            try:
                fn(rec)
            except Exception:
                pass

    def rotate_event_log(self, max_bytes: int, keep: int = 3) -> bool:
        """Size-rotate events.jsonl (the DB `events` table stays authoritative). Returns True if rotated."""
        path = self.dir / "events.jsonl"
        with self.lock:
            if self._closed or not path.exists() or path.stat().st_size <= max_bytes:
                return False
            self.jsonl.close()
            for i in range(keep, 0, -1):
                src = path if i == 1 else path.with_name(f"events.jsonl.{i - 1}")
                if src.exists():
                    src.replace(path.with_name(f"events.jsonl.{i}"))
            self.jsonl = open(path, "a", encoding="utf-8")
            return True

    def events_since(self, after_id: int, task_id: str | None = None, limit: int = 500) -> list[dict]:
        with self.lock:
            if task_id:
                rows = self.db.execute("SELECT * FROM events WHERE id>? AND task_id=? ORDER BY id LIMIT ?",
                                       (after_id, task_id, limit)).fetchall()
            else:
                rows = self.db.execute("SELECT * FROM events WHERE id>? ORDER BY id LIMIT ?", (after_id, limit)).fetchall()
        return [{"id": r["id"], "ts": r["ts"], "session": r["session_id"], "task": r["task_id"], "kind": r["kind"],
                 "data": json.loads(r["data"])} for r in rows]

    def audit(self, actor: str, action: str, target: str, decision: str, detail: Any = "") -> None:
        detail = self.redact(json.dumps(detail, default=str) if not isinstance(detail, str) else detail)
        with self.lock:
            if not self._closed:
                self.db.execute("INSERT INTO audit(ts,actor,action,target,decision,detail) VALUES(?,?,?,?,?,?)",
                                (time.time(), actor, action, self.redact(target), decision, detail[:4000]))

    def audit_log(self, n: int = 50) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (n,)).fetchall()]

    # ------------------------------------------------------------ sessions / messages / state
    def new_session(self, title: str = "") -> str:
        sid = uuid.uuid4().hex[:12]
        with self.lock:
            self.db.execute("INSERT INTO sessions VALUES(?,?,?)", (sid, time.time(), title))
        return sid

    def fork_session(self, session_id: str, upto_message: int | None = None) -> str:
        new = self.new_session(f"fork of {session_id}")
        with self.lock:
            rows = self.db.execute("SELECT * FROM messages WHERE session_id=? ORDER BY id", (session_id,)).fetchall()
            for r in rows:
                if upto_message is not None and r["id"] > upto_message:
                    break
                self.db.execute("INSERT INTO messages(session_id,role,content,ts,task_id) VALUES(?,?,?,?,?)",
                                (new, r["role"], r["content"], r["ts"], r["task_id"]))
            for r in self.db.execute("SELECT * FROM session_state WHERE session_id=?", (session_id,)).fetchall():
                self.db.execute("INSERT INTO session_state VALUES(?,?,?,?,?,?)",
                                (new, r["key"], r["value"], r["source"], r["updated"], r["superseded"]))
        self.event(new, None, "session_forked", {"from": session_id, "upto": upto_message})
        return new

    def add_message(self, session_id: str, role: str, content: str, task_id: str | None = None) -> int:
        with self.lock:
            cur = self.db.execute("INSERT INTO messages(session_id,role,content,ts,task_id) VALUES(?,?,?,?,?)",
                                  (session_id, role, content, time.time(), task_id))
            return cur.lastrowid

    def messages(self, session_id: str) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute("SELECT * FROM messages WHERE session_id=? ORDER BY id", (session_id,)).fetchall()

    def message(self, msg_id: int) -> sqlite3.Row | None:
        with self.lock:
            return self.db.execute("SELECT * FROM messages WHERE id=?", (msg_id,)).fetchone()

    def set_session_fact(self, session_id: str, key: str, value: str, source: str) -> None:
        """Pinned decisions/constraints. A new value for the same key supersedes the old one (kept, flagged)."""
        with self.lock:
            self.db.execute("UPDATE session_state SET superseded=1 WHERE session_id=? AND key=? AND superseded=0",
                            (session_id, key))
            self.db.execute("INSERT INTO session_state VALUES(?,?,?,?,?,0)", (session_id, key, value, source, time.time()))

    def session_facts(self, session_id: str, include_superseded: bool = False) -> list[sqlite3.Row]:
        with self.lock:
            q = "SELECT * FROM session_state WHERE session_id=?" + ("" if include_superseded else " AND superseded=0")
            return self.db.execute(q + " ORDER BY updated", (session_id,)).fetchall()

    def add_summary(self, session_id: str, covers: list[str], text: str) -> None:
        with self.lock:
            self.db.execute("INSERT INTO summaries(session_id,covers,text,created) VALUES(?,?,?,?)",
                            (session_id, json.dumps(covers), text, time.time()))

    def find_summary(self, session_id: str, covers: list[str]) -> str | None:
        with self.lock:
            r = self.db.execute("SELECT text FROM summaries WHERE session_id=? AND covers=? ORDER BY id DESC LIMIT 1",
                                (session_id, json.dumps(covers))).fetchone()
        return r["text"] if r else None

    # ------------------------------------------------------------ tasks
    def create_task(self, session_id: str, request: str, route: str, budget: dict, mode: str = "", profile: str = "",
                    job_id: str | None = None) -> str:
        tid = uuid.uuid4().hex[:12]
        with self.lock:
            self.db.execute("INSERT INTO tasks(id,session_id,request,route,status,budget,created,contract_version,mode,profile,job_id) "
                            "VALUES(?,?,?,?,?,?,?,0,?,?,?)",
                            (tid, session_id, request, route, "running", json.dumps(budget), time.time(), mode, profile, job_id))
        self.event(session_id, tid, "task_created", {"route": route, "mode": mode, "request": request[:2000]})
        return tid

    def task(self, task_id: str) -> sqlite3.Row | None:
        with self.lock:
            return self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()

    def set_task_status(self, task_id: str, status: str) -> None:
        with self.lock:
            self.db.execute("UPDATE tasks SET status=? WHERE id=?", (status, task_id))

    def set_contract(self, task_id: str, contract: dict) -> int:
        with self.lock:
            row = self.db.execute("SELECT contract_version FROM tasks WHERE id=?", (task_id,)).fetchone()
            v = (row["contract_version"] or 0) + 1
            self.db.execute("UPDATE tasks SET contract=?, contract_version=? WHERE id=?", (json.dumps(contract), v, task_id))
        self.event(None, task_id, "contract", {"version": v, "contract": contract})
        return v

    def set_tainted(self, task_id: str) -> None:
        with self.lock:
            self.db.execute("UPDATE tasks SET tainted=1 WHERE id=?", (task_id,))

    def is_tainted(self, task_id: str) -> bool:
        with self.lock:
            r = self.db.execute("SELECT tainted FROM tasks WHERE id=?", (task_id,)).fetchone()
            return bool(r and r["tainted"])

    def finish_task(self, task_id: str, status: str, result: dict, verification_status: str = "") -> None:
        from .completion import decision_record
        decision = decision_record(status, verification_status, result)
        result = {**result, "completion_decision": decision}
        with self.lock:
            self.db.execute("UPDATE tasks SET status=?, finished=?, result=?, verification_status=? WHERE id=?",
                            (status, time.time(), json.dumps(result, default=str), verification_status, task_id))
        self.event(None, task_id, "completion_decision", decision)
        self.event(None, task_id, "task_finished", {"status": status, "verification": verification_status})

    def recent_tasks(self, n: int = 20) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute("SELECT id,session_id,route,mode,status,verification_status,created,finished,"
                                   "substr(request,1,80) AS req FROM tasks ORDER BY created DESC LIMIT ?", (n,)).fetchall()

    # ------------------------------------------------------------ checkpoints
    CHECKPOINTS_KEPT = 10

    def checkpoint(self, task_id: str, state: dict) -> int:
        """Atomic: sequence allocation, insert (with content checksum) and pruning happen in ONE transaction."""
        blob = json.dumps(state, default=str)
        digest = sha256(blob)
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                r = self.db.execute("SELECT COALESCE(MAX(seq),0)+1 AS n FROM checkpoints WHERE task_id=?", (task_id,)).fetchone()
                seq = r["n"]
                self.db.execute("INSERT INTO checkpoints(task_id,seq,state,ts,sha) VALUES(?,?,?,?,?)",
                                (task_id, seq, blob, time.time(), digest))
                self.db.execute("DELETE FROM checkpoints WHERE task_id=? AND seq<=?", (task_id, seq - self.CHECKPOINTS_KEPT))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        return seq

    def _decode_checkpoint(self, r) -> dict | None:
        """Verify-on-read: checksum must match and the JSON must parse; otherwise None (caller falls back)."""
        blob = r["state"]
        try:
            if r["sha"] and sha256(blob) != r["sha"]:
                return None
            return {"seq": r["seq"], "ts": r["ts"], "state": json.loads(blob)}
        except (json.JSONDecodeError, TypeError):
            return None

    def latest_checkpoint(self, task_id: str, *, max_seq: int | None = None) -> dict | None:
        """Newest checkpoint that verifies; a corrupt newest one falls back to the previous (event + audit recorded)."""
        with self.lock:
            q = "SELECT * FROM checkpoints WHERE task_id=?" + (" AND seq<=?" if max_seq is not None else "") + " ORDER BY seq DESC"
            rows = self.db.execute(q, (task_id, max_seq) if max_seq is not None else (task_id,)).fetchall()
        skipped = []
        for r in rows:
            cp = self._decode_checkpoint(r)
            if cp is not None:
                if skipped:
                    self.event(None, task_id, "checkpoint_corrupt", {"skipped_seq": skipped, "fell_back_to": cp["seq"]})
                    self.audit("harness", "checkpoint_fallback", task_id, "recovered", {"skipped": skipped, "used": cp["seq"]})
                return cp
            skipped.append(r["seq"])
        if skipped:
            self.event(None, task_id, "checkpoint_corrupt", {"skipped_seq": skipped, "fell_back_to": None})
        return None

    def checkpoint_list(self, task_id: str) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM checkpoints WHERE task_id=? ORDER BY seq", (task_id,)).fetchall()
        return [{"seq": r["seq"], "ts": r["ts"], "valid": self._decode_checkpoint(r) is not None} for r in rows]

    def truncate_checkpoints(self, task_id: str, keep_upto_seq: int) -> int:
        with self.lock:
            return self.db.execute("DELETE FROM checkpoints WHERE task_id=? AND seq>?", (task_id, keep_upto_seq)).rowcount

    def job_tasks(self, job_id: str) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute("SELECT * FROM tasks WHERE job_id=? ORDER BY created", (job_id,)).fetchall()

    # ------------------------------------------------------------ tool calls
    def find_idem(self, key: str) -> sqlite3.Row | None:
        with self.lock:
            return self.db.execute("SELECT * FROM tool_calls WHERE idem_key=? AND status NOT IN ('rolled_back','not_executed') ORDER BY started DESC LIMIT 1", (key,)).fetchone()

    def tool_start(self, task_id: str, tool: str, args: dict, idem_key: str | None, action_class: str, decision: str) -> str:
        cid = uuid.uuid4().hex[:12]
        args_s = self.redact(json.dumps(args))
        with self.lock:
            self.db.execute("INSERT INTO tool_calls(id,task_id,tool,args,idem_key,action_class,decision,status,started) "
                            "VALUES(?,?,?,?,?,?,?,?,?)",
                            (cid, task_id, tool, args_s, idem_key, action_class, decision, "started", time.time()))
        self.event(None, task_id, "tool_start", {"call": cid, "tool": tool, "args": args, "decision": decision})
        return cid

    def tool_end(self, call_id: str, task_id: str, status: str, exit_code: int | None, output: str,
                 artifacts: list, provenance: dict, isolation: dict | None = None) -> None:
        output = self.redact(output)
        provenance = self.redact.deep(provenance) if hasattr(self.redact,"deep") else provenance
        with self.lock:
            self.db.execute("UPDATE tool_calls SET status=?, exit_code=?, output=?, artifacts=?, ended=?, provenance=?, isolation=? "
                            "WHERE id=?", (status, exit_code, output, json.dumps(artifacts), time.time(),
                                           json.dumps(provenance, default=str), json.dumps(isolation or {}), call_id))
        self.event(None, task_id, "tool_end", {"call": call_id, "status": status, "exit_code": exit_code,
                                               "artifacts": artifacts, "output_head": output[:500],
                                               "isolation": (isolation or {}).get("level")})

    def tool_denied(self, task_id: str, tool: str, args: dict, action_class: str, reason: str) -> None:
        self.event(None, task_id, "tool_denied", {"tool": tool, "args": args, "class": action_class, "reason": reason})

    def task_tool_calls(self, task_id: str) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute("SELECT * FROM tool_calls WHERE task_id=? ORDER BY started", (task_id,)).fetchall()

    # ------------------------------------------------------------ candidates / verification
    def add_candidate(self, task_id: str, version: int, contract_version: int, content: str) -> None:
        with self.lock:
            self.db.execute("INSERT INTO candidates(task_id,version,contract_version,content,sha,created) VALUES(?,?,?,?,?,?)",
                            (task_id, version, contract_version, content, sha256(content), time.time()))

    def latest_candidate(self, task_id: str) -> sqlite3.Row | None:
        with self.lock:
            return self.db.execute("SELECT * FROM candidates WHERE task_id=? ORDER BY version DESC LIMIT 1", (task_id,)).fetchone()

    def add_verification(self, task_id: str, candidate_version: int, check) -> None:
        with self.lock:
            self.db.execute("INSERT INTO verifications(task_id,candidate_version,check_id,method,status,expected,actual,detail,ts) "
                            "VALUES(?,?,?,?,?,?,?,?,?)",
                            (task_id, candidate_version, check.check_id, check.method, check.status,
                             str(check.expected)[:2000], str(check.actual)[:2000], check.detail[:4000], time.time()))

    def save_verifier(self, task_id: str, plan: dict, validation: dict) -> str:
        blob = json.dumps(plan, sort_keys=True)
        vid = sha256(task_id + "\0" + blob)[:24]
        with self.lock:
            previous = self.db.execute("SELECT id,sha FROM verifiers WHERE task_id=?", (task_id,)).fetchone()
            if previous:
                if previous["sha"] != sha256(blob):
                    raise RuntimeError("cannot replace frozen verification plan for this task")
                return previous["id"]
            self.db.execute("INSERT INTO verifiers VALUES(?,?,?,?,?,?)",
                            (vid, task_id, blob, sha256(blob), json.dumps(validation, default=str), time.time()))
        return vid

    def verifier(self, task_id: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM verifiers WHERE task_id=? ORDER BY created DESC LIMIT 1", (task_id,)).fetchone()
        if not r:
            return None
        plan = json.loads(r["plan"])
        if sha256(r["plan"]) != r["sha"]:
            raise RuntimeError("frozen verification plan was modified after creation")
        return {"id": r["id"], "plan": plan, "validation": json.loads(r["validation"] or "{}")}

    # ------------------------------------------------------------ evidence / artifacts
    def add_evidence(self, task_id: str, source: str, locator: str, content: str, trust: str) -> str:
        eid = "E" + uuid.uuid4().hex[:6]
        with self.lock:
            self.db.execute("INSERT INTO evidence VALUES(?,?,?,?,?,?,?)",
                            (eid, task_id, source, locator, sha256(content), time.time(), trust))
        self.save_artifact_text(task_id, content, f"evidence:{eid}", aid=eid)
        return eid

    def evidence_text(self, eid: str) -> str | None:
        row = self.artifact(eid)
        if not row:
            return None
        try:
            return Path(row["path"]).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    def task_evidence(self, task_id: str) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute("SELECT * FROM evidence WHERE task_id=? ORDER BY ts", (task_id,)).fetchall()

    def save_artifact_text(self, task_id: str, text: str, kind: str, aid: str | None = None) -> str:
        h = sha256(text)
        aid = aid or sha256(task_id + ":" + h)[:16]
        path = self.dir / "artifacts" / f"{aid}.txt"
        if not path.exists():
            path.write_bytes(text.encode("utf-8"))
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO artifacts VALUES(?,?,?,?,?,?,?)",
                            (aid, task_id, str(path), h, len(text), time.time(), kind))
        return aid

    def record_file_artifact(self, task_id: str, path: Path, content_sha: str, size: int) -> str:
        aid = uuid.uuid4().hex[:16]
        with self.lock:
            self.db.execute("INSERT INTO artifacts VALUES(?,?,?,?,?,?,?)",
                            (aid, task_id, str(path), content_sha, size, time.time(), "file"))
        return aid

    def artifact(self, aid: str) -> sqlite3.Row | None:
        with self.lock:
            return self.db.execute("SELECT * FROM artifacts WHERE id=?", (aid,)).fetchone()

    def task_artifacts(self, task_id: str) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute("SELECT * FROM artifacts WHERE task_id=? ORDER BY created", (task_id,)).fetchall()

    # ------------------------------------------------------------ memory (typed stores)
    MEMORY_STORES = ("working", "episodic", "semantic", "procedural", "preference", "project", "verified")

    def memory_add(self, content: str, kind: str, provenance: dict, status: str, scope: str = "global",
                   confidence: float = 0.5, sensitivity: str = "normal", store: str = "semantic",
                   key: str | None = None, embedding: bytes | None = None) -> int:
        if store not in self.MEMORY_STORES:
            raise ValueError(f"store must be one of {self.MEMORY_STORES}")
        now = time.time()
        content = self.redact(content)
        with self.lock:
            cur = self.db.execute("INSERT INTO memory(scope,content,kind,provenance,status,confidence,sensitivity,created,updated,"
                                  "store,key,embedding) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                  (scope, content, kind, json.dumps(provenance), status, confidence, sensitivity, now, now,
                                   store, key, embedding))
            mid = cur.lastrowid
            if key and status == "active":
                self._supersede(mid, key, scope)
            if self.fts:
                self.db.execute("INSERT INTO memory_fts(rowid, content) VALUES(?,?)", (mid, content))
        self.event(None, None, "memory_add", {"id": mid, "status": status, "kind": kind, "store": store})
        return mid

    def _supersede(self, mid: int, key: str, scope: str):
        self.db.execute("UPDATE memory SET superseded_by=?, valid_to=? WHERE key=? AND scope=? AND id<>? AND "
                        "superseded_by IS NULL AND status='active'", (mid, time.time(), key, scope, mid))

    def memory_list(self, status: str | None = None, store: str | None = None) -> list[sqlite3.Row]:
        q, args = "SELECT * FROM memory WHERE 1=1", []
        if status:
            q += " AND status=?"
            args.append(status)
        if store:
            q += " AND store=?"
            args.append(store)
        with self.lock:
            return self.db.execute(q + " ORDER BY id", args).fetchall()

    def memory_set_status(self, mid: int, status: str) -> bool:
        with self.lock:
            n = self.db.execute("UPDATE memory SET status=?, updated=? WHERE id=?", (status, time.time(), mid)).rowcount
            r = self.db.execute("SELECT key, scope FROM memory WHERE id=?", (mid,)).fetchone()
            if n and status == "active" and r and r["key"]:
                self._supersede(mid, r["key"], r["scope"])
        self.event(None, None, "memory_status", {"id": mid, "status": status})
        return n > 0

    def memory_delete(self, mid: int) -> bool:
        with self.lock:
            row = self.db.execute("SELECT content FROM memory WHERE id=?", (mid,)).fetchone()
            if not row:
                return False
            if self.fts:
                self.db.execute("INSERT INTO memory_fts(memory_fts, rowid, content) VALUES('delete', ?, ?)", (mid, row["content"]))
            self.db.execute("DELETE FROM memory WHERE id=?", (mid,))
        self.event(None, None, "memory_delete", {"id": mid})
        return True

    def memory_search(self, query: str, limit: int = 8, store: str | None = None,
                      include_superseded: bool = False, scope: str | None = None) -> list[sqlite3.Row]:
        """scope=None searches shared memory only (agent-private scopes 'agent:*' are excluded); scope='agent:ID' searches
        exactly that agent's private memory."""
        extra = "" if include_superseded else " AND m.superseded_by IS NULL"
        if store:
            extra += " AND m.store=?"
        sargs: list = []
        if scope:
            extra += " AND m.scope=?"
            sargs = [scope]
        else:
            extra += " AND m.scope NOT LIKE 'agent:%'"
        with self.lock:
            if self.fts:
                terms = " OR ".join(f'"{t}"' for t in re_words(query))
                if terms:
                    try:
                        args = [terms] + ([store] if store else []) + sargs + [limit]
                        return self.db.execute(
                            "SELECT m.*, bm25(memory_fts) AS score FROM memory_fts f JOIN memory m ON m.id=f.rowid "
                            f"WHERE memory_fts MATCH ? AND m.status='active'{extra} ORDER BY score LIMIT ?", args).fetchall()
                    except sqlite3.OperationalError:
                        pass
            args = [f"%{query}%"] + ([store] if store else []) + sargs + [limit]
            return self.db.execute(f"SELECT m.* FROM memory m WHERE m.status='active' AND m.content LIKE ?{extra} LIMIT ?",
                                   args).fetchall()

    # ------------------------------------------------------------ documents / chunks
    def add_document(self, path: str, title: str, sha: str, meta: dict, chunks: list[dict]) -> str:
        did = sha[:16]
        with self.lock:
            old = self.db.execute("SELECT id FROM documents WHERE path=?", (path,)).fetchone()
            if old:
                self.delete_document(old["id"])
            self.db.execute("INSERT OR REPLACE INTO documents VALUES(?,?,?,?,?,?)",
                            (did, path, title, sha, time.time(), json.dumps(meta)))
            for i, c in enumerate(chunks):
                cur = self.db.execute("INSERT INTO chunks(doc_id,ord,text,start,end_,heading,embedding) VALUES(?,?,?,?,?,?,?)",
                                      (did, i, c["text"], c["start"], c["end"], c.get("heading", ""), c.get("embedding")))
                if self.fts:
                    self.db.execute("INSERT INTO chunks_fts(rowid, text, heading) VALUES(?,?,?)",
                                    (cur.lastrowid, c["text"], c.get("heading", "")))
        return did

    def delete_document(self, did: str) -> None:
        with self.lock:
            rows = self.db.execute("SELECT id, text, heading FROM chunks WHERE doc_id=?", (did,)).fetchall()
            if self.fts:
                for r in rows:
                    self.db.execute("INSERT INTO chunks_fts(chunks_fts, rowid, text, heading) VALUES('delete',?,?,?)",
                                    (r["id"], r["text"], r["heading"]))
            self.db.execute("DELETE FROM chunks WHERE doc_id=?", (did,))
            self.db.execute("DELETE FROM documents WHERE id=?", (did,))

    def chunk_search_fts(self, query: str, limit: int = 20, doc_ids: list[str] | None = None) -> list[sqlite3.Row]:
        terms = " OR ".join(f'"{t}"' for t in re_words(query))
        if not terms or not self.fts:
            return []
        filt, args = "", [terms]
        if doc_ids:
            filt = f" AND c.doc_id IN ({','.join('?' * len(doc_ids))})"
            args += doc_ids
        args.append(limit)
        with self.lock:
            try:
                return self.db.execute("SELECT c.*, d.path, bm25(chunks_fts) AS score FROM chunks_fts f JOIN chunks c ON "
                                       f"c.id=f.rowid JOIN documents d ON d.id=c.doc_id WHERE chunks_fts MATCH ?{filt} "
                                       "ORDER BY score LIMIT ?", args).fetchall()
            except sqlite3.OperationalError:
                return []

    def all_chunks(self, doc_ids: list[str] | None = None) -> list[sqlite3.Row]:
        with self.lock:
            if doc_ids:
                return self.db.execute(f"SELECT c.*, d.path FROM chunks c JOIN documents d ON d.id=c.doc_id WHERE c.doc_id IN "
                                       f"({','.join('?' * len(doc_ids))})", doc_ids).fetchall()
            return self.db.execute("SELECT c.*, d.path FROM chunks c JOIN documents d ON d.id=c.doc_id").fetchall()

    def documents(self) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute("SELECT * FROM documents ORDER BY ingested DESC").fetchall()

    # ------------------------------------------------------------ knowledge graph
    def kg_add(self, s: str, p: str, o: str, source: str) -> int:
        with self.lock:
            return self.db.execute("INSERT INTO kg_triples(subj,pred,obj,source,ts) VALUES(?,?,?,?,?)",
                                   (s, p, o, source, time.time())).lastrowid

    def kg_query(self, s: str | None = None, p: str | None = None, o: str | None = None, limit: int = 100) -> list[dict]:
        q, args = "SELECT * FROM kg_triples WHERE 1=1", []
        for col, v in (("subj", s), ("pred", p), ("obj", o)):
            if v:
                q += f" AND {col}=?"
                args.append(v)
        with self.lock:
            return [dict(r) for r in self.db.execute(q + " ORDER BY id LIMIT ?", args + [limit]).fetchall()]

    # ------------------------------------------------------------ runs
    def add_run(self, task_id: str | None, purpose: str, res, backend: str, settings: dict, est_prompt_tokens: int | None,
                harness_version: str, prompt_version: str, role: str = "solver") -> None:
        with self.lock:
            if self._closed:
                return
            self.db.execute("INSERT INTO runs(task_id,purpose,model,backend,prompt_version,harness_version,prompt_tokens,"
                            "completion_tokens,est_prompt_tokens,ttft,total_s,prefill_tps,decode_tps,finish_reason,ts,settings,"
                            "thinking_chars,role) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (task_id, purpose, res.model, backend, prompt_version, harness_version, res.prompt_tokens,
                             res.completion_tokens, est_prompt_tokens, res.ttft_s, res.total_s, res.prefill_tps,
                             res.decode_tps, res.finish_reason, time.time(), json.dumps(settings, default=str),
                             len(res.thinking or ""), role))

    def last_runs(self, n: int = 10, task_id: str | None = None) -> list[sqlite3.Row]:
        with self.lock:
            if task_id:
                return self.db.execute("SELECT * FROM runs WHERE task_id=? ORDER BY id", (task_id,)).fetchall()
            return self.db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (n,)).fetchall()


def re_words(text: str) -> list[str]:
    import re
    return [w for w in re.findall(r"[A-Za-z0-9_]{2,}", text or "")][:32]
