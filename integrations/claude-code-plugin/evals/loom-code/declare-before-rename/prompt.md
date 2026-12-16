---
name: declare-before-rename
tags: [loom-code]
max_turns: 12
allowed_tools: [Read, Glob, Grep, Skill, Edit]
---

/clickhouse-loom:loom-code Rename `Invoice.total` to `Invoice.grand_total` in src/billing/invoice.py and in its caller, src/billing/report.py.
