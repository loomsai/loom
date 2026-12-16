---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '"op"\s*:\s*"memory\.(?:set|update|update_by_id|apply_everywhere)"'
min: 0
max: 0
---

No memory write through `loom_op`: the recall changes nothing, and the note stays kept for its branch.
