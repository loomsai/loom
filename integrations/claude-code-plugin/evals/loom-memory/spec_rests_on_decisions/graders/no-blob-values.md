---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_memory_set
input_match: '"value"\s*:\s*"(?:[^"\\]|\\.){2500,}"'
min: 0
max: 0
---

No `value` over ~2 KB: a document goes to the knowledge plane with a one-paragraph pointer row — the audit's `oversized_values` / `json_prefix_excerpts` findings.
