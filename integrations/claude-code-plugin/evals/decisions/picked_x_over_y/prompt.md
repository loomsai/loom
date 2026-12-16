---
name: picked_x_over_y
tags: [decisions, loom-memory]
max_turns: 12
timeout_seconds: 900
allowed_tools: [Read, Glob, Grep, Skill]
---

Let's use exponential backoff with jitter for upload retries in src/uploads/retry.py; we picked it over a fixed 5 s delay because clients retry in step.
