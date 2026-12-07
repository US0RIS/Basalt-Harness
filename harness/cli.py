"""Command line interface."""
from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
import time
from pathlib import Path

from . import PROMPT_VERSION, __version__
from .config import Config

DIM, CYAN, GREEN, RED, YELLOW, RESET = "\033[2m", "\033[36m", "\033[32m", "\033[31m", "\033[33m", "\033[0m"


def _enable_ansi():
    if sys.platform == "win32":
        import os
        os.system("")
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except Exception:
            pass


def _cfg(args) -> Config:
    cfg = Config.load(args.config)
    if getattr(args, "model", None):
        cfg.model = args.model
    return cfg


def _harness(args, approver=None):
    from .orchestrator import Harness
    return Harness(_cfg(args), approver=approver)


def cmd_probe(args):
    from .hardware import detect, kv_cache_estimate
    h = _harness(args)
    try:
        caps = h.probe()
        print(f"harness {__version__} · prompts {PROMPT_VERSION}")
        d = caps.to_dict()
        d.pop("model_info", None)
        print(json.dumps(d, indent=2))
        print(f"tool calling: {'native' if h.native_tools else 'text <tool_call> protocol'}")
        sb = h.sandbox.describe()
        print(f"\nexecution isolation: {sb['label']}")
        for name, p in sb["probes"].items():
            print(f"  {name}: {'available' if p['available'] else 'unavailable'} — {p['detail']}"
                  + (f" · self-test {'CONFIRMED' if p.get('confirmed') else 'NOT confirmed'}" if 'confirmed' in p else ""))
        hw = detect()
        print(f"\nhardware: {hw['cpu']['name']} · {hw['cpu']['logical_cores']} threads · RAM {hw['ram_total_gb']} GB")
        for g in hw["gpus"]:
            print(f"  GPU: {g.get('name')} {g.get('vram_total_mb') or ''} MB")
        if caps.model_info:
            kv = kv_cache_estimate(caps.model_info, h.cfg.num_ctx)
            if kv["available"]:
                print(f"\nKV-cache estimate at num_ctx={h.cfg.num_ctx}: {kv['total_gb_at_num_ctx']} GB "
                      f"({kv['bytes_per_token']} B/token; {kv['assumes']})")
        if caps.reachable and caps.model_present:
            print("\nwarm-up generation…")
            res = h.inference_gate.chat(h.adapter, [{"role": "user", "content": "Reply with the single word: ready"}], owner="probe", think=False, max_tokens=16)
            print(f"reply={res.content!r} ttft={res.ttft_s and round(res.ttft_s, 2)}s "
                  f"prefill={res.prefill_tps and round(res.prefill_tps)} tok/s decode={res.decode_tps and round(res.decode_tps)} tok/s")
            for m in h.adapter.loaded_models():
                vram, size = m.get("size_vram", 0), m.get("size", 0)
                print(f"loaded: {m.get('name')} size={size / 2**30:.1f} GiB in VRAM={vram / 2**30:.1f} GiB "
                      f"({(vram / size * 100) if size else 0:.0f}% on GPU)")
        for n in h.interop_notes:
            print(f"interop: {n}")
    finally:
        h.close()


class Printer:
    def __init__(self, show_thinking: bool, dev: bool = False):
        self.show_thinking, self.dev = show_thinking, dev
        self.in_thinking = False

    def __call__(self, kind, data):
        if kind == "thinking" and self.show_thinking:
            if not self.in_thinking:
                print(f"{DIM}[thinking] ", end="")
                self.in_thinking = True
            print(f"{DIM}{data['text']}{RESET}", end="", flush=True)
            return
        if self.in_thinking and kind != "thinking":
            print(RESET)
            self.in_thinking = False
        if kind == "token":
            print(data["text"], end="", flush=True)
        elif kind == "route":
            print(f"{DIM}[route] {data['mode']} · profile {data['profile']} · difficulty {data['difficulty']} · "
                  f"{data['source']}: {data['reason']}{RESET}")
        elif kind == "contract":
            tests = data.get("acceptance_tests") or []
            print(f"{DIM}[contract] {data.get('objective', '')[:120]}" + (f" · {len(tests)} acceptance test(s)" if tests else "") + RESET)
        elif kind == "plan":
            print(f"{DIM}[plan] verifiers frozen: {', '.join(data.get('checks') or []) or 'none'}{RESET}")
        elif kind == "tool_start":
            a = json.dumps(data.get("arguments") or {})
            print(f"{CYAN}[tool] {data['name']} {a[:160]}{'…' if len(a) > 160 else ''}{RESET}")
        elif kind == "tool_end":
            col = GREEN if data["status"] in ("ok", "empty") else RED if data["status"] in ("error", "denied", "timeout") else YELLOW
            iso = f" [{data['isolation']}]" if data.get("isolation") else ""
            print(f"{col}[tool] {data['name']} → {data['status']}{iso}{RESET}")
        elif kind == "verify":
            c = data["counts"]
            print(f"{DIM}[verify v{data['candidate_version']}] {data['label']} · {c['pass']} pass · {c['fail']} fail{RESET}")
        elif kind == "repair":
            print(f"{YELLOW}[repair {data['round']}] {len(data['failures'])} failure(s) → model{RESET}")
        elif kind == "strategy":
            print(f"{YELLOW}[strategy] {data['strategy']} ({', '.join(data['signals'])}){RESET}")
        elif kind == "candidates":
            print(f"{DIM}[candidates] {data['n']} attempts → chose #{data['chosen']}{RESET}")
        elif kind in ("warning", "approval_needed"):
            print(f"{YELLOW}[{kind}] {data.get('text') or data}{RESET}")
        elif kind == "subtask":
            print(f"{CYAN}[subtask] {data['node']}: {data['title']}{RESET}")
        elif kind == "metrics" and (self.dev or data.get("purpose") in ("solve", "direct")):
            m = data
            print(f"{DIM}[{m['purpose']}/{m.get('role')}] prompt={m.get('prompt_tokens')} gen={m.get('completion_tokens')} "
                  f"ttft={_r(m.get('ttft_s'))}s prefill={_r(m.get('prefill_tps'), 0)}/s decode={_r(m.get('decode_tps'), 1)}/s "
                  f"ctx={m.get('context_used')}/{m.get('context_budget')}{RESET}")


def _r(x, n=2):
    return None if x is None else round(x, n)


def _run_turn(h, sid, text, printer, **kw):
    cancel = threading.Event()
    box = {}

    def work():
        try:
            box["out"] = h.ask(sid, text, on_event=printer, cancel=cancel, **kw)
        except Exception as e:
            box["err"] = e

    th = threading.Thread(target=work, daemon=True)
    th.start()
    try:
        while th.is_alive():
            th.join(0.2)
    except KeyboardInterrupt:
        cancel.set()
        print(f"\n{YELLOW}[cancelling… task is checkpointed and resumable]{RESET}")
        th.join(30)
    if "err" in box:
        print(f"{RED}error: {box['err']}{RESET}")
        return None
    out = box.get("out")
    if out is None:
        return None
    rendered = out.render(h.cfg.show_verification_footer)
    if out.route == "direct" and rendered.startswith(out.answer):
        print(rendered[len(out.answer):])
    else:
        print("\n" + rendered)
    return out


def cmd_chat(args):
    from .permissions import cli_approver
    h = _harness(args, approver=cli_approver)
    try:
        caps = h.probe()
        if not caps.reachable:
            print(f"{RED}backend unreachable: {caps.notes}{RESET}")
            return 1
        for n in caps.notes + h.interop_notes:
            print(f"{DIM}note: {n}{RESET}")
        sid = h.store.new_session("cli")
        printer = Printer(args.show_thinking, h.cfg.developer_mode)
        print(f"Basalt harness {__version__} · {h.cfg.model} via {h.cfg.backend} · ctx {h.cfg.num_ctx} · "
              f"{h.sandbox.describe()['label']}\nCommands: /new /fork /resume <task> /think on|off /thinking on|off "
              f"/status /exit · prefixes: /mode <m> /profile <speed|balanced|high|max> /direct /agent · Ctrl+C cancels\n")
        while True:
            try:
                text = input(f"{GREEN}you>{RESET} ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            if not text:
                continue
            if text in ("/exit", "/quit"):
                return 0
            if text == "/new":
                sid = h.store.new_session("cli")
                print("new session")
                continue
            if text == "/fork":
                sid = h.store.fork_session(sid)
                print(f"forked into session {sid}")
                continue
            if text.startswith("/resume "):
                out = h.resume(text.split()[1], on_event=printer)
                print("\n" + out.render(h.cfg.show_verification_footer))
                continue
            if text.startswith("/think "):
                h.cfg.think = text.endswith("on")
                h.roles["solver"].think = h.cfg.think
                print(f"model thinking {'on' if h.cfg.think else 'off'}")
                continue
            if text.startswith("/thinking "):
                printer.show_thinking = text.endswith("on")
                continue
            if text == "/status":
                for r in h.store.recent_tasks(5):
                    print(dict(r))
                continue
            _run_turn(h, sid, text, printer)
    finally:
        h.close()


def cmd_run(args):
    from .permissions import cli_approver, deny_all
    h = _harness(args, approver=deny_all if args.yes_no_approvals else cli_approver)
    try:
        text = args.task if args.task != "-" else sys.stdin.read()
        sid = h.store.new_session("run")
        out = _run_turn(h, sid, ("/agent " if args.agent else "") + text, Printer(args.show_thinking, h.cfg.developer_mode),
                        mode=args.mode, profile=args.profile)
        if args.json and out:
            print(json.dumps({"status": out.status, "verification_status": out.verification_status, "task_id": out.task_id,
                              "mode": out.mode, "answer": out.answer, "notes": out.notes,
                              "verification": out.report.to_dict() if out.report else None}, indent=2, default=str))
        return 0 if out and out.status in ("completed", "completed_unverified", "queued") else 2
    finally:
        h.close()


def cmd_resume(args):
    from .permissions import cli_approver
    h = _harness(args, approver=cli_approver)
    try:
        out = h.resume(args.task_id, on_event=Printer(False, h.cfg.developer_mode))
        print("\n" + out.render(h.cfg.show_verification_footer))
    finally:
        h.close()


def cmd_serve(args):
    from .orchestrator import Harness
    from .permissions import ApprovalQueue
    from .security import KeyStore, is_loopback
    from .server import HarnessServer
    cfg = _cfg(args)
    if args.port:
        cfg.server_port = args.port
    if args.host:
        cfg.server_host = args.host
    keys = KeyStore(cfg.data_path / "api_keys.json")
    host_is_local = cfg.server_host in ("localhost",) or is_loopback(cfg.server_host)
    if not host_is_local:
        if not cfg.auth.get("allow_remote"):
            print(f"{RED}refusing to bind {cfg.server_host}: set auth.allow_remote=true to expose the harness beyond "
                  f"this machine (and use auth.mode=required with keys).{RESET}")
            return 2
        if cfg.auth.get("mode") != "required":
            print(f"{RED}remote binding requires auth.mode=required{RESET}")
            return 2
    if cfg.auth.get("mode") == "required" and keys.empty():
        tok = keys.create("first admin key (created by serve)", ["inference", "read", "approve", "admin"])
        print(f"{YELLOW}Created an API key (shown once, store it now):\n  {tok}\nUse it as 'Authorization: Bearer <key>'. "
              f"Clients that cannot send keys: set auth.mode=local-trusted.{RESET}")
    approvals = ApprovalQueue(cfg.approval_timeout_s)
    h = Harness(cfg, approver=approvals)
    caps = h.probe()
    srv = HarnessServer(h, approvals, keys)
    httpd = srv.serve(cfg.server_host, cfg.server_port)
    if not args.no_workers:
        srv.jobs()
    if cfg.agents.get("enabled", True) and cfg.agents.get("auto_recover", False):
        h.agents.recover_all()
    base = f"http://{cfg.server_host}:{cfg.server_port}"
    print(f"Basalt harness {__version__} serving at {base}/v1 (OpenAI) and {base} (Ollama) · auth={cfg.auth['mode']}")
    print(f"backend: {cfg.backend} {cfg.base_url} · model {cfg.model} · reachable={caps.reachable} "
          f"model_present={caps.model_present} · tools={'native' if h.native_tools else 'text'}")
    print(f"execution isolation: {h.sandbox.describe()['label']}")
    for n in caps.notes + h.interop_notes:
        print(f"note: {n}")
    print(f"approvals page: {base}/approvals?token={approvals.token}")
    stop = threading.Event()

    def _sig(*_):
        stop.set()
    signal.signal(signal.SIGINT, _sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _sig)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        while not stop.wait(0.5):
            pass
    finally:
        print("\nshutting down: cancelling running tasks (checkpointed), stopping workers…")
        srv.shutdown()


def cmd_keys(args):
    from .security import KeyStore
    ks = KeyStore(_cfg(args).data_path / "api_keys.json")
    if args.action == "create":
        tok = ks.create(args.label or "cli", args.scopes.split(","))
        print(f"key (shown once): {tok}")
    elif args.action == "list":
        for k in ks.list():
            print(f"{k['id']}  {'REVOKED ' if k['revoked'] else ''}{','.join(k['scopes'])}  {k['label']}  "
                  f"{time.ctime(k['created'])}")
    elif args.action == "revoke":
        print("revoked" if ks.revoke(args.key_id) else "not found")


def cmd_memory(args):
    from .store import Store
    st = Store(_cfg(args).data_path)
    try:
        if args.action == "list":
            for r in st.memory_list(args.status, args.store):
                sup = f" (superseded by #{r['superseded_by']})" if r["superseded_by"] else ""
                print(f"#{r['id']} [{r['status']}/{r['store']}] ({r['kind']}) {r['content']}{sup}  · {r['provenance']}")
        elif args.action == "add":
            mid = st.memory_add(" ".join(args.rest), args.kind, {"source": "user"}, "active", confidence=1.0,
                                store=args.store or "preference", key=args.key)
            print(f"added #{mid}")
        elif args.action in ("approve", "reject"):
            for i in args.rest:
                ok = st.memory_set_status(int(i), "active" if args.action == "approve" else "rejected")
                print(f"#{i}: {'ok' if ok else 'not found'}")
        elif args.action == "delete":
            for i in args.rest:
                print(f"#{i}: {'deleted' if st.memory_delete(int(i)) else 'not found'}")
        elif args.action == "export":
            print(json.dumps([{k: v for k, v in dict(r).items() if k != "embedding"} for r in st.memory_list()], indent=2))
    finally:
        st.close()


def cmd_tasks(args):
    from .store import Store
    st = Store(_cfg(args).data_path)
    try:
        for r in st.recent_tasks(args.n):
            dur = f"{(r['finished'] - r['created']):.1f}s" if r["finished"] else "-"
            cp = " [resumable]" if r["status"] == "interrupted" and st.latest_checkpoint(r["id"]) else ""
            print(f"{r['id']}  {r['status']:<20} {(r['verification_status'] or '-'):<26} {(r['mode'] or r['route']):<12} "
                  f"{dur:>8}  {r['req']}{cp}")
    finally:
        st.close()


def cmd_jobs(args):
    from .jobs import JobRunner
    h = _harness(args)
    try:
        jr = JobRunner(h)
        if args.action == "submit":
            sched = None
            if args.every:
                sched = {"every_s": args.every}
            elif args.daily:
                sched = {"daily_at": args.daily}
            jid = jr.submit_dag(" ".join(args.rest)) if args.dag else jr.submit(" ".join(args.rest), schedule=sched,
                                                                                 mode=args.mode)
            print(jid)
        elif args.action == "list":
            for j in jr.list():
                print(f"{j['id']}  {j['kind']:<5} {j['status']:<10} attempts={j['attempts']} "
                      f"next={time.ctime(j['next_run_at']) if j['next_run_at'] else '-'} {j['progress'] or ''} "
                      f"{(j['error'] or '')[:80]}")
        elif args.action == "show":
            print(json.dumps(jr.job(args.rest[0]), indent=2, default=str))
        elif args.action in ("pause", "resume", "cancel", "restart"):
            print(getattr(jr, args.action)(args.rest[0]))
        elif args.action == "progress":
            print(json.dumps(jr.progress(args.rest[0]), indent=2, default=str))
        elif args.action == "recover":
            print(json.dumps(jr.recover(force=args.force), indent=2))
            print("Requeued jobs continue from their task checkpoints when a worker runs: `python -m harness jobs worker`.")
        elif args.action == "register-startup":
            print_startup_registration(args)
        elif args.action == "worker":
            jr.start(args.workers)
            print(f"worker {jr.owner} running with {args.workers or h.cfg.jobs.get('workers', 1)} thread(s); Ctrl+C stops")
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                jr.stop()
    finally:
        h.close()


def _print_tree(node: dict, indent: int = 0) -> None:
    u = node.get("usage") or {}
    print(f"{'  ' * indent}{node['id']} {node['name']:<18} {node['status']:<16} depth={node['depth']} "
          f"tok={int(u.get('tokens', 0))} tools={int(u.get('tool_calls', 0))} {node.get('verification_status') or '-'}"
          f"  {node['objective'][:60]!r}")
    for c in node.get("children", []):
        _print_tree(c, indent + 1)


def cmd_agents(args):
    """Inspect and control agents. Operates on the persisted state in this process; to steer agents that a running
    `harness serve` is executing, use its /v1/agents API."""
    from .agents.model import AgentBudget, AgentError, AgentSpec
    from .permissions import cli_approver
    h = _harness(args, approver=cli_approver)
    try:
        rt = h.agents
        a, rest = args.action, args.rest
        try:
            if a == "list":
                for r in rt.a.list(root=args.root):
                    u = r.usage
                    print(f"{r.id}  {r.status:<16} depth={r.depth} {r.name:<18} tok={int(u.get('tokens', 0))} "
                          f"tools={int(u.get('tool_calls', 0))}  {r.objective[:60]!r}")
            elif a == "show":
                rec = rt.record(rest[0])
                print(json.dumps({**rt.summary(rec, with_result=True), "instructions": rec.instructions,
                                  "tools": rec.tools, "policy": rec.policy, "artifacts": rt.a.artifacts(agent_id=rec.id),
                                  "messages": rt.msg.thread(rec.id)}, indent=2, default=str))
            elif a == "tree":
                rec = rt.record(rest[0])
                _print_tree(rt.tree(rec.root_id))
            elif a == "spawn":
                b = AgentBudget(tokens=args.tokens, wall_s=args.wall, tool_calls=args.tool_calls, inferences=args.inferences)
                aid = rt.spawn(AgentSpec(objective=" ".join(rest), parent_id=args.parent, name=args.name or "",
                                         instructions=args.instructions or "", model_role=args.role, budget=b,
                                         workspace=args.workspace, mode="sync", task_mode=args.task_mode))
                rec = rt.record(aid)
                print(f"{aid} {rec.status}")
                print((rec.result or {}).get("answer", rec.error or ""))
            elif a in ("pause", "cancel", "terminate"):
                print(getattr(rt, a)(rest[0]))
            elif a == "resume":
                rec = rt.record(rest[0])
                rt.resume(rest[0])
                with rt.cond:
                    pass
                for t in list(rt.threads.values()):
                    t.join()
                print(rt.record(rest[0]).status)
            elif a == "message":
                print(rt.send("user", rest[0], " ".join(rest[1:]), "instruction"))
            elif a == "recover":
                started = rt.recover_all()
                for t in list(rt.threads.values()):
                    t.join()
                print(f"resumed {started}")
        except AgentError as e:
            print(f"error: {e}")
            return 1
    finally:
        h.close()


def print_startup_registration(args) -> None:
    """Resume-on-OS-restart: print (never execute) the command that registers `jobs worker` to run at logon/boot."""
    py, cfgarg = sys.executable, (f' --config "{args.config}"' if getattr(args, "config", None) else "")
    worker = f'"{py}" -m harness{cfgarg} jobs worker'
    if sys.platform == "win32":
        print("Windows Task Scheduler (run once in an elevated prompt if you want it at boot; this command was NOT executed):")
        inner = worker.replace('"', '\\"')       # schtasks needs inner quotes escaped inside /TR "..."
        print(f'  schtasks /Create /TN "BasaltHarnessJobs" /SC ONLOGON /RL LIMITED /TR "{inner}" /F')
        print('  Remove with: schtasks /Delete /TN "BasaltHarnessJobs" /F')
    else:
        print("systemd user unit (~/.config/systemd/user/basalt-harness-jobs.service); NOT installed by this command:")
        for line in ("[Service]", f"ExecStart={worker}", "Restart=on-failure", "[Install]", "WantedBy=default.target"):
            print("  " + line)
        print("  then: systemctl --user enable --now basalt-harness-jobs.service")
    print("On every start the worker runs recovery: orphaned jobs are requeued and continue from their last verified checkpoint.")


def cmd_rollback(args):
    h = _harness(args)
    try:
        if args.to is None:
            print(json.dumps(h.store.checkpoint_list(args.task_id), indent=2))
            return 0
        print(json.dumps(h.durable.rollback(args.task_id, args.to), indent=2, default=str))
    finally:
        h.close()


def cmd_retention(args):
    from .telemetry import enforce_retention
    cfg = _cfg(args)
    from .store import Store
    st = Store(cfg.data_path)
    try:
        print(json.dumps(enforce_retention(st, cfg.data_path, (cfg.durability or {}).get("retention") or {},
                                           dry_run=args.dry_run), indent=2))
    finally:
        st.close()


def cmd_sandbox(args):
    from .sandbox import SandboxManager
    cfg = _cfg(args)
    print(json.dumps(SandboxManager(cfg.data_path, cfg.sandbox).describe(), indent=2))


def cmd_hw(args):
    from .hardware import detect, sample
    print(json.dumps({"hardware": detect(), "sample": sample()}, indent=2))


def cmd_extensions(args):
    from .extensions import status
    for e in status():
        print(f"{e['category']:<38} {e['status']}\n{'':<38} via: {e['implementation']}")


def cmd_session(args):
    from .store import Store
    st = Store(_cfg(args).data_path)
    try:
        if args.action == "fork":
            upto = int(args.at.lstrip("m")) if args.at else None
            print(st.fork_session(args.session_id, upto))
    finally:
        st.close()


def cmd_ingest(args):
    h = _harness(args)
    try:
        from .coding import iter_files
        from .retrieval import TEXT_EXT
        p = Path(args.path)
        files = [f for f in iter_files(p) if f.suffix.lower() in TEXT_EXT | {".pdf", ".docx"}] if p.is_dir() else [p]
        for f in files:
            try:
                r = h.retriever.ingest(f)
                print(f"{f}: {r['chunks']} chunks")
            except Exception as e:
                print(f"{f}: FAILED {e}")
    finally:
        h.close()


def cmd_search(args):
    h = _harness(args)
    try:
        for r in h.retriever.search(args.query, args.k):
            print(f"[{r['score']}] {r['path']} {r['start']}-{r['end']} {r['heading']}\n  {r['text'][:300]!r}")
    finally:
        h.close()


def cmd_eval(args):
    from .evals import run_eval
    h = _harness(args)
    try:
        out = Path(args.out or f"evals/run-{time.strftime('%Y%m%d-%H%M%S')}")
        summary = run_eval(h, args.conditions.split(","), args.repeats, out, args.only.split(",") if args.only else None,
                           seed=args.seed, compute_tokens=args.compute_tokens)
        print("\n" + summary["markdown"])
        print(f"results in {out}")
    finally:
        h.close()


def cmd_evals(args):
    """Category-complete evaluation suite (harness/eval_suite): run | report | list | verify."""
    from .eval_suite import CATEGORIES, counts, load_tasks, verify_manifest
    from .eval_suite import conditions as C
    from .eval_suite.report import load_rows, write_outputs
    if args.action == "list":
        tasks = load_tasks(("dev",) + (("heldout",) if args.heldout else ()), allow_heldout=args.heldout)
        for cat, c in counts(tasks).items():
            print(f"{cat:<30} dev={c['dev']} heldout={c['heldout']}")
        print(f"{len(tasks)} tasks; conditions: {', '.join(C.CONDITIONS)}; arms: {', '.join(C.ARMS)}")
        return 0
    if args.action == "verify":
        bad = [p for s in ("dev", "heldout") for p in verify_manifest(s)]
        print("\n".join(bad) if bad else "suite manifests intact")
        return 1 if bad else 0
    if args.action == "report":
        out = Path(args.out)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        write_outputs(out, load_rows(out), manifest, args.baseline)
        print((out / "report.md").read_text(encoding="utf-8"))
        return 0
    from .eval_suite.runner import RunConfig, run_suite
    splits = tuple(args.splits.split(","))
    rc = RunConfig(conditions=args.conditions.split(","), arms=args.arms.split(","), trials=args.trials, seed=args.seed,
                   compute_tokens=args.compute_tokens, splits=splits, categories=args.categories.split(",") if args.categories else None,
                   ids=args.ids.split(",") if args.ids else None, max_tasks=args.max_tasks, parallel=args.parallel, resume=not args.no_resume,
                   retry_errors=args.retry_errors, allow_heldout="heldout" in splits and args.allow_heldout,
                   allow_unenforced=args.allow_unenforced_ablations, allow_same_model_grader=args.allow_same_model_grader,
                   run_ungradable=args.run_ungradable, baseline=args.baseline)
    h = _harness(args)
    try:
        out = Path(args.out or f"evals/suite-{time.strftime('%Y%m%d-%H%M%S')}")
        run_suite(h, out, rc)
        print((out / "report.md").read_text(encoding="utf-8"))
        print(f"results in {out}")
    finally:
        h.close()
    return 0


def cmd_bench_workloads(args):
    from .bench import WORKLOADS, build_items, run_items, summarize
    from .hardware import ResourceMonitor
    h = _harness(args)
    try:
        caps = h.probe()
        if not caps.reachable or not caps.model_present:
            raise RuntimeError("workload benchmark requires a reachable advertised model")
        kinds = args.kinds.split(",") if args.kinds else WORKLOADS
        if any(k not in WORKLOADS for k in kinds) or args.repeats < 1:
            raise ValueError("invalid workload kinds or repeat count")
        rows = []
        with ResourceMonitor(1.0) as monitor:
            for i in range(args.repeats):
                rows.extend(run_items(h.adapter, build_items(args.seed+i, args.long_chars, which=kinds),
                                      rep_offset=i, think=args.think, log=print))
        report = {"model": caps.model, "backend": caps.backend, "seed": args.seed,
                  "repeats": args.repeats, "rows": rows, "summary": summarize(rows),
                  "resources": monitor.summary()}
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        print(json.dumps(report["summary"], indent=2))
        return 0
    finally:
        h.close()


def cmd_bench_agent(args):
    from .eval_suite.runner import RunConfig, run_suite
    h = _harness(args)
    try:
        rc = RunConfig(conditions=["full"], categories=["autonomous_app_development", "repository_swe"],
                       trials=args.repeats, seed=args.seed, baseline="full")
        run_suite(h, Path(args.out), rc)
        print(f"Autonomous development benchmark: {args.out}")
        return 0
    finally:
        h.close()


def cmd_bench_context(args):
    from .evals import run_context_bench
    h = _harness(args)
    try:
        lengths = [int(x) for x in args.lengths.split(",")]
        depths = [float(x) for x in args.depths.split(",")]
        out = Path(args.out or f"evals/ctx-{time.strftime('%Y%m%d-%H%M%S')}")
        if args.agent:
            from .bench_context_agent import run_agent_context_bench
            run_agent_context_bench(h, lengths, depths, out, kinds=args.kinds.split(","))
            print((out / "agent_context_bench.md").read_text(encoding="utf-8"))
        else:
            run_context_bench(h, lengths, depths, out, kinds=args.kinds.split(","))
            print((out / "context_bench.md").read_text(encoding="utf-8"))
    finally:
        h.close()


def cmd_tune(args):
    from .autotune import tune
    print(json.dumps(tune(args.configs,args.out,seed=args.seed,allow_behavior_changes=args.allow_behavior_changes,allow_unverified_identity=args.allow_unverified_identity,profile=args.profile),indent=2))


def cmd_tune_search(args):
    from .tuning_search import run_search
    space = json.loads(Path(args.space).read_text(encoding="utf-8")) if args.space else None
    report = run_search(_cfg(args), args.out, space=space, profile=args.profile, max_trials=args.max_trials,
                        rounds=args.rounds, confirmation_runs=args.confirmation_runs, seed=args.seed,
                        workloads=args.workloads.split(",") if args.workloads else None,
                        long_chars=args.long_chars, allow_behavior_changes=args.allow_behavior_changes)
    print(json.dumps({"status":report["status"],"recommendation":report["recommendation"],"out":args.out},indent=2))


def cmd_basalt_inspect(args):
    from .basalt_backend import BasaltAdapter
    cfg=_cfg(args)
    if cfg.backend!='basalt': raise ValueError('set backend=basalt')
    print(json.dumps(BasaltAdapter(cfg).inspect_installation(),indent=2))


def cmd_basalt_candidates(args):
    import dataclasses
    from .basalt_backend import BasaltAdapter
    cfg=_cfg(args)
    if cfg.backend!='basalt' or not cfg.basalt.get('auto_start'): raise ValueError('managed Basalt configuration with auto_start=true required')
    candidates=BasaltAdapter(cfg).tuning_candidates()
    out=Path(args.out);out.mkdir(parents=True,exist_ok=True)
    for name,argv in candidates.items():
        data=dataclasses.asdict(cfg);data['basalt']['launch_argv']=argv
        # Credentials remain environment-only in exported configs.
        data['api_key']='';data['web']['brave_api_key']='';data['interop']={};data['roles']={}
        (out/(name+'.json')).write_text(json.dumps(data,indent=2),encoding='utf-8')
    print(json.dumps({'candidates':list(candidates),'directory':str(out),'note':'generated, not benchmarked; run tune against these configs'},indent=2))


def cmd_basalt_control(args):
    from .basalt_backend import BasaltAdapter
    cfg=_cfg(args)
    if cfg.backend!='basalt':raise ValueError('basalt-control requires backend=basalt')
    ad=BasaltAdapter(cfg)
    try:
        print(json.dumps(ad.control(args.operation,authorize=args.authorize,model=args.target_model,reserve_mib=args.reserve_mib,request_id=args.request_id),indent=2))
    finally:ad.close()


def cmd_trace(args):
    from .trace import export_trace,replay_trace
    if args.action=='export':
        if not args.out:raise ValueError('trace export requires --out')
        from .security import Redactor
        cfg=_cfg(args)
        result=export_trace(cfg.data_path/'harness.db',args.target,args.out,include_content=args.include_content,redactor=Redactor(cfg.secrets()))
    else:
        result=replay_trace(args.target,emit=(lambda r:print(json.dumps(r))) if args.show_records else None)
    print(json.dumps(result,indent=2))


def main(argv=None):
    _enable_ansi()
    p = argparse.ArgumentParser(prog="harness", description=f"Basalt harness {__version__}")
    p.add_argument("--config", default=None, help="path to harness.json (default ./harness.json)")
    p.add_argument("--model", default=None)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("probe", help="backend, model, sandbox, hardware, speed")
    c = sub.add_parser("chat", help="interactive chat")
    c.add_argument("--show-thinking", action="store_true")
    r = sub.add_parser("run", help="run one task ('-' reads stdin)")
    r.add_argument("task")
    r.add_argument("--agent", action="store_true", help="force verify-first mode")
    r.add_argument("--mode", default=None)
    r.add_argument("--profile", default=None, choices=["speed", "balanced", "high", "max"])
    r.add_argument("--json", action="store_true")
    r.add_argument("--show-thinking", action="store_true")
    r.add_argument("--yes-no-approvals", action="store_true", help="unattended: deny anything needing approval")
    rs = sub.add_parser("resume", help="resume an interrupted task from its last checkpoint")
    rs.add_argument("task_id")
    s = sub.add_parser("serve", help="authenticated OpenAI/Ollama-compatible server for Basalt")
    s.add_argument("--port", type=int, default=None)
    s.add_argument("--host", default=None)
    s.add_argument("--no-workers", action="store_true")
    k = sub.add_parser("keys", help="API keys")
    k.add_argument("action", choices=["create", "list", "revoke"])
    k.add_argument("key_id", nargs="?")
    k.add_argument("--scopes", default="inference,read")
    k.add_argument("--label", default=None)
    m = sub.add_parser("memory", help="inspect/approve/delete long-term memory")
    m.add_argument("action", choices=["list", "add", "approve", "reject", "delete", "export"])
    m.add_argument("rest", nargs="*")
    m.add_argument("--status", default=None)
    m.add_argument("--store", default=None)
    m.add_argument("--kind", default="preference")
    m.add_argument("--key", default=None)
    t = sub.add_parser("tasks", help="recent tasks with truthful status")
    t.add_argument("-n", type=int, default=20)
    j = sub.add_parser("jobs", help="durable background jobs")
    j.add_argument("action", choices=["submit", "list", "show", "pause", "resume", "cancel", "restart", "worker", "recover",
                                      "progress", "register-startup"])
    j.add_argument("--force", action="store_true", help="recover: also requeue jobs held by a live foreign worker")
    j.add_argument("rest", nargs="*")
    j.add_argument("--dag", action="store_true")
    j.add_argument("--every", type=float, default=None, help="repeat every N seconds (>=60)")
    j.add_argument("--daily", default=None, help="repeat daily at HH:MM")
    j.add_argument("--mode", default=None)
    j.add_argument("--workers", type=int, default=None)
    rb = sub.add_parser("rollback", help="list checkpoints, or roll a task's workspace changes back to a checkpoint")
    rb.add_argument("task_id")
    rb.add_argument("--to", type=int, default=None, help="checkpoint sequence number (omit to list)")
    rt = sub.add_parser("retention", help="apply the configured retention policy (durability.retention) now")
    rt.add_argument("--dry-run", action="store_true")
    ag = sub.add_parser("agents", help="dynamic subagents: list/show/tree/spawn/pause/resume/cancel/terminate/message/recover")
    ag.add_argument("action", choices=["list", "show", "tree", "spawn", "pause", "resume", "cancel", "terminate", "message",
                                       "recover"])
    ag.add_argument("rest", nargs="*", help="agent id (and message text), or the objective for spawn")
    ag.add_argument("--root", default=None)
    ag.add_argument("--parent", default=None)
    ag.add_argument("--name", default=None)
    ag.add_argument("--instructions", default=None)
    ag.add_argument("--role", default="solver")
    ag.add_argument("--workspace", default=None, choices=["isolated", "shared"])
    ag.add_argument("--task-mode", default="tools", choices=["tools", "software", "research", "verify_first"])
    ag.add_argument("--tokens", type=int, default=None)
    ag.add_argument("--wall", type=float, default=None)
    ag.add_argument("--tool-calls", type=int, default=None)
    ag.add_argument("--inferences", type=int, default=None)
    sub.add_parser("sandbox", help="detect and self-test execution isolation")
    sub.add_parser("hw", help="hardware and live telemetry")
    sub.add_parser("extensions", help="status of P2 extensions (functional / unverified / interface-only)")
    se = sub.add_parser("session", help="session tools")
    se.add_argument("action", choices=["fork"])
    se.add_argument("session_id")
    se.add_argument("--at", default=None, help="fork up to message id (e.g. m42)")
    ig = sub.add_parser("ingest", help="index documents for retrieval")
    ig.add_argument("path")
    sr = sub.add_parser("search", help="hybrid search over ingested documents")
    sr.add_argument("query")
    sr.add_argument("-k", type=int, default=8)
    e = sub.add_parser("eval", help="paired benchmark across harness conditions")
    e.add_argument("--conditions", default="raw,prompt,tools,tools_verify,full")
    e.add_argument("--repeats", type=int, default=3)
    e.add_argument("--only", default=None)
    e.add_argument("--out", default=None)
    e.add_argument("--seed", type=int, default=2026)
    e.add_argument("--compute-tokens",type=int,default=None,help="cap cumulative reported output tokens per condition/task")
    ev = sub.add_parser("evals", help="category-complete evaluation suite: run | report | list | verify")
    ev.add_argument("action", choices=["run", "report", "list", "verify"])
    ev.add_argument("--conditions", default="raw,prompt,tools,tools_verify,full",
                    help="comma list; also full_no_planning,full_no_verification,full_no_repair,full_no_reviewer,full_no_retrieval,full_no_adaptive,full_no_compaction,multi_agent")
    ev.add_argument("--arms", default="unrestricted", help="unrestricted and/or fixed (equal generated-token budget per task)")
    ev.add_argument("--splits", default="dev", help="dev and/or heldout (heldout also needs --allow-heldout)")
    ev.add_argument("--allow-heldout", action="store_true", help="explicitly allow loading held-out tasks (logged)")
    ev.add_argument("--categories", default=None)
    ev.add_argument("--ids", default=None)
    ev.add_argument("--max-tasks", type=int, default=None)
    ev.add_argument("--trials", type=int, default=3)
    ev.add_argument("--seed", type=int, default=2026)
    ev.add_argument("--compute-tokens", type=int, default=8192, help="fixed arm: generated tokens per task per condition")
    ev.add_argument("--parallel", type=int, default=1, help="concurrent trials (default 1: the GPU is shared)")
    ev.add_argument("--no-resume", action="store_true")
    ev.add_argument("--retry-errors", action="store_true")
    ev.add_argument("--allow-unenforced-ablations", action="store_true")
    ev.add_argument("--allow-same-model-grader", action="store_true", help="rubric tasks: use the solver model as grader (non-independent; recorded)")
    ev.add_argument("--run-ungradable", action="store_true", help="also run tasks whose grader is unavailable (partial credit only)")
    ev.add_argument("--baseline", default="raw")
    ev.add_argument("--heldout", action="store_true", help="list: include held-out counts")
    ev.add_argument("--out", default=None)
    w = sub.add_parser("bench-workloads", help="independent workload speed and correctness benchmarks")
    w.add_argument("--kinds", default=None, help="comma-separated workload types; default all")
    w.add_argument("--repeats", type=int, default=3)
    w.add_argument("--seed", type=int, default=2026)
    w.add_argument("--long-chars", type=int, default=90000)
    w.add_argument("--think", action="store_true")
    w.add_argument("--out", required=True)
    ag = sub.add_parser("bench-agent", help="repeated end-to-end autonomous development and repository tasks")
    ag.add_argument("--repeats", type=int, default=3)
    ag.add_argument("--seed", type=int, default=2026)
    ag.add_argument("--out", required=True)
    b = sub.add_parser("bench-context", help="long-context accuracy/latency curve")
    b.add_argument("--agent", action="store_true", help="run the same probes through the full verification-first harness")
    b.add_argument("--lengths", default="8192,16384,32768,65536,131072,262144,524288")
    b.add_argument("--depths", default="0.1,0.5,0.9")
    b.add_argument("--kinds", default="needle,multi_needle,superseded,distributed,aggregate,instruction_retention,tool_reliability")
    b.add_argument("--out", default=None)
    tu=sub.add_parser('tune',help='compare operator-supplied inference configurations')
    tu.add_argument('configs',nargs='+'); tu.add_argument('--out',required=True); tu.add_argument('--seed',type=int,default=2026); tu.add_argument('--allow-behavior-changes',action='store_true');tu.add_argument('--allow-unverified-identity',action='store_true');tu.add_argument('--profile',choices=['responsiveness','generation','coding','context','memory','reasoning','balanced'],default='balanced')
    ts = sub.add_parser("tune-search", help="bounded, repeated managed Basalt configuration search")
    ts.add_argument("--out", required=True)
    ts.add_argument("--space", help="JSON object of approved flag names and lists of candidate values")
    ts.add_argument("--profile", choices=["responsiveness","generation","coding","context","memory","reasoning","balanced"], default="balanced")
    ts.add_argument("--max-trials", type=int, default=16)
    ts.add_argument("--rounds", type=int, default=2)
    ts.add_argument("--confirmation-runs", type=int, default=2)
    ts.add_argument("--seed", type=int, default=2026)
    ts.add_argument("--workloads", help="comma-separated workloads; default all")
    ts.add_argument("--long-chars", type=int, default=70000)
    ts.add_argument("--allow-behavior-changes", action="store_true")
    sub.add_parser('basalt-inspect',help='inventory and installed executable version/help')
    bc=sub.add_parser('basalt-candidates',help='generate conservative tuning configurations from installed help')
    bc.add_argument('--out',required=True)
    ctrl=sub.add_parser("basalt-control",help="explicitly authorized native server state control")
    ctrl.add_argument("operation",choices=["load","unload","sleep","wake","vram","answer-now"]);ctrl.add_argument("--authorize",action="store_true");ctrl.add_argument("--target-model");ctrl.add_argument("--reserve-mib",type=int);ctrl.add_argument("--request-id")
    tr=sub.add_parser("trace",help="export or validate/replay recorded task data without executing tools")
    tr.add_argument("action",choices=["export","replay"]);tr.add_argument("target");tr.add_argument("--out");tr.add_argument("--include-content",action="store_true");tr.add_argument("--show-records",action="store_true")
    sub.add_parser("version")
    dr = sub.add_parser("doctor", help="environment diagnostics (pass/warn/fail with remedies)")
    dr.add_argument("--offline", action="store_true", help="do not contact the backend, docker or WSL")
    dr.add_argument("--self-test", action="store_true", help="run the sandbox isolation self-tests (slower)")
    dr.add_argument("--json", action="store_true")
    cg = sub.add_parser("config", help="config schema: check | show-migration | migrate [--write]")
    cg.add_argument("action", choices=["check", "show-migration", "migrate"])
    cg.add_argument("--file", default=None, help="config path (default: --config or ./harness.json)")
    cg.add_argument("--write", action="store_true", help="migrate: rewrite the file (a .bak copy is kept)")
    args = p.parse_args(argv)
    if args.cmd == "doctor":
        from .doctor import cmd_doctor
        return cmd_doctor(args)
    if args.cmd == "config":
        from .config_migrate import cmd_config
        args.file = args.file or args.config
        return cmd_config(args)
    if args.cmd == "version":
        print(f"{__version__} (prompts {PROMPT_VERSION})")
        return 0
    return {"probe": cmd_probe, "chat": cmd_chat, "run": cmd_run, "resume": cmd_resume, "serve": cmd_serve,
            "keys": cmd_keys, "memory": cmd_memory, "tasks": cmd_tasks, "jobs": cmd_jobs, "agents": cmd_agents, "sandbox": cmd_sandbox,
            "hw": cmd_hw, "extensions": cmd_extensions, "session": cmd_session, "ingest": cmd_ingest, "search": cmd_search, "eval": cmd_eval, "evals": cmd_evals,
            "bench-workloads": cmd_bench_workloads, "bench-agent": cmd_bench_agent, "bench-context": cmd_bench_context, "tune":cmd_tune,"tune-search":cmd_tune_search,"basalt-inspect":cmd_basalt_inspect,"basalt-candidates":cmd_basalt_candidates,"basalt-control":cmd_basalt_control,"trace":cmd_trace,
            "rollback": cmd_rollback, "retention": cmd_retention}[args.cmd](args) or 0
