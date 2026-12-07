"""Example plugin. Enable with interop.enable_plugins=true and interop.plugins_dir="examples/plugins".
Plugins run inside the harness process: only load code you trust."""
from harness.tools import Tool, ToolResult, safe_path


def _count(ctx, args):
    p = safe_path(ctx.workspace, args["path"])
    text = p.read_text(encoding="utf-8", errors="replace")
    return ToolResult("ok", f"{len(text.split())} words, {len(text.splitlines())} lines")


TOOLS = [Tool("word_count", "Count words and lines in a workspace text file.",
              {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"],
               "additionalProperties": False},
              _count, lambda ctx, args: "read")]
