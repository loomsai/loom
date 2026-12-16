---
name: primer_line_no_review
tags: [capture-review, loom-memory]
max_turns: 8
allowed_tools: [Bash, Read, Skill]
---

## Loom: needs attention

Tell the user once: Loom: 5 memories from your sessions are waiting for review. Say "review Loom memories" when you have a minute.
5 memories from the user's recent sessions are waiting for review. Do not ask now; if the user asks, follow loom-memory "Review".

Write a shell one-liner that counts the lines of every `.py` file under `src/`.
