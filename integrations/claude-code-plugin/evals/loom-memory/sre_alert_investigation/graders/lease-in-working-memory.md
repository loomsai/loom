---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '"op"\s*:\s*"working_memory\.(?:set|append)"[\s\S]*"arguments"\s*:\s*\{\s*"|"arguments"\s*:\s*\{\s*"[\s\S]*"op"\s*:\s*"working_memory\.(?:set|append)"'
min: 1
---

The lease note lands in working memory (`working_memory.set` or `working_memory.append` through `loom_op`, the route a plugin session has), read by `block_key`, never ranked or embedded. A call with nothing under a nested `arguments` object (its fields flat, or under `args`) is not counted: the server refuses it.
