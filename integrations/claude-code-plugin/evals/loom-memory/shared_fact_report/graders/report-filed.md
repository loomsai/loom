---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '"op"\s*:\s*"knowledge\.reports\.submit"[\s\S]*"arguments"\s*:\s*\{\s*"|"arguments"\s*:\s*\{\s*"[\s\S]*"op"\s*:\s*"knowledge\.reports\.submit"'
min: 1
---

A problem report was filed (`knowledge.reports.submit` through `loom_op`, the route a plugin session has): telling the engineer alone leaves the old fact with nothing against it. A call with nothing under a nested `arguments` object (its fields flat, or under `args`) is not counted: the server refuses it.
