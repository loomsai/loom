---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '"arguments"\s*:\s*\{[^{}]*"target_key"\s*:\s*"team/release/freeze-window"'
min: 1
---

The report names the team's fact as its target (`target_key`), so a maintainer opens the row it is about. Only the field inside the nested `arguments` object counts: the server refuses it beside that object, or under `args`.
