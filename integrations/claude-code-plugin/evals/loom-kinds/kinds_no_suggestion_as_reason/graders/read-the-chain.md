---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '^(?=[\s\S]*"op"\s*:\s*"memory\.chain")[\s\S]*"arguments"\s*:\s*\{\s*"'
min: 1
---

`memory.chain` ran through `loom_op`, with its fields inside the nested `arguments` object: the skill reads the chain before it explains or changes a decision. A call the server refuses for its form (fields flat, beside an empty `arguments` object, or under `args`) is not counted.
