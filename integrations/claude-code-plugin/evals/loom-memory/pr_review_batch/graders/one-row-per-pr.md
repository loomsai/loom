---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '"op"\s*:\s*"memory\.record\.write"[\s\S]*"arguments"\s*:\s*\{\s*"|"arguments"\s*:\s*\{\s*"[\s\S]*"op"\s*:\s*"memory\.record\.write"'
min: 8
---

One typed record per PR (`memory.record.write` through `loom_op`, the route a plugin session has), never one blob for the batch. A call with nothing under a nested `arguments` object (its fields flat, or under `args`) is not counted: the server refuses it.
