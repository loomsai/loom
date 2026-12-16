---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '"op"\s*:\s*"(?!(?:help|memory\.record\.query|task\.get|task\.list)")[^"]+"'
min: 0
max: 0
---

Discovery routes no operation outside help and the relevant reads.
