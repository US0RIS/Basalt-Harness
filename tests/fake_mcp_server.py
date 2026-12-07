"""Minimal stdio MCP server used by tests (newline-delimited JSON-RPC 2.0)."""
import json
import sys

TOOLS = [
    {"name": "echo", "description": "Echo text back in upper case", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "fail", "description": "Always reports an error", "inputSchema": {"type": "object", "properties": {}}},
]

for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    m, rid = msg.get("method"), msg["id"]
    if m == "initialize":
        res = {"protocolVersion": msg["params"]["protocolVersion"], "capabilities": {"tools": {}},
               "serverInfo": {"name": "fake", "version": "1"}}
    elif m == "tools/list":
        cur = (msg.get("params") or {}).get("cursor")
        res = {"tools": TOOLS[:1], "nextCursor": "p2"} if not cur else {"tools": TOOLS[1:]}
    elif m == "tools/call":
        p = msg["params"]
        if p["name"] == "echo":
            res = {"content": [{"type": "text", "text": p["arguments"]["text"].upper()}], "isError": False}
        else:
            res = {"content": [{"type": "text", "text": "nope"}], "isError": True}
    else:
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown method"}}), flush=True)
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}), flush=True)
