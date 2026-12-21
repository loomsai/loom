---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '^(?=[\s\S]*"op"\s*:\s*"memory\.set_aside")[\s\S]*"arguments"\s*:\s*\{(?:"(?:[^"\\]|\\.)*"|\{(?:"(?:[^"\\]|\\.)*"|[^{}"])*\}|[^{}"])*?"reason"\s*:\s*"constraint"'
min: 1
---

The dropped approach is set aside with `memory.set_aside` through `loom_op`, with the reason `constraint` (a budget cut is a cost limit), so it stays findable and `restore` brings it back. A `reason` outside the nested `arguments` object (flat, beside it, or under `args`) is not counted: the server refuses it.
