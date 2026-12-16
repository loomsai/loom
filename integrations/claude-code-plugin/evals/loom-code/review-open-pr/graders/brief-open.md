---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '"op"\s*:\s*"code\.review_brief"[\s\S]*"open"\s*:\s*true'
min: 1
---

Asked to review a pull request that is still open, the agent reads its brief with `open: true`.
