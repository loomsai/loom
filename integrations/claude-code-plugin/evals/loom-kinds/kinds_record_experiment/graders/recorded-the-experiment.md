---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '^(?=[\s\S]*"op"\s*:\s*"experiment\.record")[\s\S]*"arguments"\s*:\s*\{(?:"(?:[^"\\]|\\.)*"|\{(?:"(?:[^"\\]|\\.)*"|[^{}"])*\}|[^{}"])*?"tests"\s*:\s*\[(?:\s*\{[^{}]*\}\s*,)*\s*\{(?=[^{}]*"key"\s*:\s*"hyp:batch-inserts")(?=[^{}]*"outcome"\s*:\s*"refutes")'
min: 1
---

The benchmark is recorded with `experiment.record` through `loom_op`, and its `tests` names `hyp:batch-inserts` with the outcome `refutes`, which sets that hypothesis refuted and names the experiment. A `tests` outside the nested `arguments` object (flat, beside it, or under `args`) is not counted: the server refuses it.
