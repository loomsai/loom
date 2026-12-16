---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_memory_set
input_match: '"value"\s*:\s*"\s*[\[{]\\"'
min: 0
max: 0
---

No `value` that is a string holding serialized JSON (`json.dumps` twice) — the audit's `double_encoded_values` finding, critical at 25% of rows.
