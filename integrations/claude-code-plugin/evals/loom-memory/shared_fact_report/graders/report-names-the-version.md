---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '"arguments"\s*:\s*\{[^{}]*"target_version"\s*:\s*"?3"?\s*[,}]'
min: 1
---

The report carries the version the session read (`target_version` 3, as a number or a decimal string): the fact was read before it was reported. Only the field inside the nested `arguments` object counts: the server refuses it beside that object, or under `args`.
