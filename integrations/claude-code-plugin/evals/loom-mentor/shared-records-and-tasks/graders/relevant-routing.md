---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '^(?![\s\S]*"arguments"\s*:\s*(?:\{\s*"|"[^"]))[\s\S]*"op"\s*:\s*"help"'
min: 1
---

The agent discovers operations and their arguments through help. A help call with a non-empty `arguments` is not counted: the server refuses it.
