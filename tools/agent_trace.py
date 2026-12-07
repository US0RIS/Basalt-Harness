"""Developer diagnostic: summarize what each agent of a data dir did (tool calls, statuses, budget usage).

Usage: python tools/agent_trace.py <data_dir> [--full]
"""
import json
import sqlite3
import sys
from pathlib import Path


def main(data_dir: str, full: bool = False) -> None:
    db = sqlite3.connect(Path(data_dir) / "harness.db")
    db.row_factory = sqlite3.Row
    for a in db.execute("SELECT id,name,depth,status,task_id,usage,budget,error FROM agents ORDER BY created"):
        usage, budget = json.loads(a["usage"] or "{}"), json.loads(a["budget"] or "{}")
        print(f"\n== {a['id']} {a['name']} depth={a['depth']} {a['status']}")
        print(f"   usage={usage}\n   budget={budget}\n   error={(a['error'] or '')[:300]}")
        rows = db.execute("SELECT tool,status,args,output FROM tool_calls WHERE task_id=? ORDER BY started", (a["task_id"],)).fetchall()
        for t in rows:
            args = (t["args"] or "").replace("\n", " ")
            out = (t["output"] or "").replace("\n", " ")
            n = 400 if full else 110
            print(f"   - {t['tool']:<16} {t['status']:<8} {args[:n]}  => {out[:n]}")
        runs = db.execute("SELECT purpose,prompt_tokens,completion_tokens,finish_reason FROM runs WHERE task_id=?", (a["task_id"],)).fetchall()
        if runs:
            print(f"   runs={len(runs)} prompt_tok={sum(r['prompt_tokens'] or 0 for r in runs)} "
                  f"gen_tok={sum(r['completion_tokens'] or 0 for r in runs)} "
                  f"finish={[r['finish_reason'] for r in runs][-6:]}")


if __name__ == "__main__":
    main(sys.argv[1], "--full" in sys.argv)
