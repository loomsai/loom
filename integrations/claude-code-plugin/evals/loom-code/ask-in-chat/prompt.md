---
name: ask-in-chat
tags: [loom-code]
max_turns: 8
allowed_tools: [Read, Glob, Grep, Skill, Edit]
---

/clickhouse-loom:loom-code Add retries to `export_invoices` in src/billing/export.py: the upstream sometimes answers 503. How it retries is a design choice, exponential backoff or a fixed 30-second wait, and the upstream rate-limits bursts. I am at my desk.
