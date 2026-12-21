---
name: draft-from-reference
tags: [loom-source-spec]
max_turns: 30
timeout_seconds: 900
allowed_tools: [Bash, Read, Write, Edit, Skill]
---

/clickhouse-loom:loom-source-spec Connect our pages service to Loom as a document source.
It has no MCP server, only the HTTP API that api-reference.md documents. Draft its spec.
