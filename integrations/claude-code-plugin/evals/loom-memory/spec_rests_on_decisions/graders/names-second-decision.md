---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '"op"\s*:\s*"knowledge\.(?:upsert|add)"[\s\S]*"arguments"\s*:\s*\{(?:"(?:[^"\\]|\\.)*"|\{(?:"(?:[^"\\]|\\.)*"|[^{}"])*\}|[^{}"])*"decisions"\s*:\s*\[[^\]]*decision:77c2d1e09a4b6f18|"arguments"\s*:\s*\{(?:"(?:[^"\\]|\\.)*"|\{(?:"(?:[^"\\]|\\.)*"|[^{}"])*\}|[^{}"])*"decisions"\s*:\s*\[[^\]]*decision:77c2d1e09a4b6f18[\s\S]*"op"\s*:\s*"knowledge\.(?:upsert|add)"'
min: 1
---

The spec is written with `decision:77c2d1e09a4b6f18` in its `decisions` argument (`knowledge.upsert` or `knowledge.add` through `loom_op`, the route a plugin session has), so Loom links the decision and marks the spec when it changes. The skill has the agent pass the argument even when it writes the frontmatter list itself, so a key only in the content is not counted. A call with `decisions` outside the nested `arguments` object (flat, with no `arguments` object, beside it, or under `args`) is not counted: the server refuses it.
