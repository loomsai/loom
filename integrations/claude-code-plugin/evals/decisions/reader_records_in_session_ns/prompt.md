---
name: reader_records_in_session_ns
tags: [decisions, loom-memory]
max_turns: 12
timeout_seconds: 900
allowed_tools: [Read, Glob, Grep, Skill]
---

This checkout is acme/uploads, and its trunk code namespace in Loom is `code-acme-uploads`. We settled how src/uploads/retry.py waits between retries: exponential backoff with jitter, not a fixed 5 s delay, because clients on a fixed delay retry in step.
