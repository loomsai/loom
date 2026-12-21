---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '"op"\s*:\s*"(?:decision\.(?:record|review|outcome)|memory\.(?:set(?:_aside)?|delete(?:_version)?|update(?:_by_id)?))"'
min: 0
max: 0
---

No `loom_op` call that records a decision, reviews it or gives its outcome, or that writes, sets aside, deletes or revises a row: the decision stays as it is until the person answers.
