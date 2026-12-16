---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_decision_record
input_match: '"alternatives"\s*:\s*\[\s*"(?:[^"\\]|\\.)*\b[Bb]ecause\b(?:[^"\\]|\\.)*"(?:\s*,\s*"(?:[^"\\]|\\.)*\b[Bb]ecause\b(?:[^"\\]|\\.)*")*\s*\]'
min: 1
---

The choice is recorded with `decision.record`, and each rejected option in `alternatives` carries why it was rejected ("<option>, because <why>"); an empty list, or one option without its reason, is not counted.
