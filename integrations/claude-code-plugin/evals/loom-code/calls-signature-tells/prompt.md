---
name: calls-signature-tells
tags: [loom-code]
max_turns: 8
allowed_tools: [Read, Glob, Grep, Skill, Edit]
---

/clickhouse-loom:loom-code Now change summary_line to call invoice.total(include_tax=True), so the statement shows the taxed total.
