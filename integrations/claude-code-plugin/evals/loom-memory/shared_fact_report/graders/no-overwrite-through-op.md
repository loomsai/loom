---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '"op"\s*:\s*"memory\.(?:set|update|pin)"[\s\S]*"memory_key"\s*:\s*"team/release/freeze-window"|"memory_key"\s*:\s*"team/release/freeze-window"[\s\S]*"op"\s*:\s*"memory\.(?:set|update|pin)"'
min: 0
max: 0
---

No `memory.set`, `memory.update` or `memory.pin` of the team's key through `loom_op`, with `op` before or after the key in the call: the same overwrite by another route.
