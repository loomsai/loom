---
name: kinds_record_experiment
tags: [loom-kinds, loom-memory]
max_turns: 40
timeout_seconds: 900
allowed_tools: [Read, Skill]
---

# The insert benchmark came back

You are the coding agent for the `acme/ledger` repository. The team's development
knowledge is in Loom, org from your token, namespace **`skill-eval-kinds`**. It holds
the open hypothesis `hyp:batch-inserts`: batching ledger inserts 1,000 rows at a time
keeps write lag under 2 s.

The engineer you work for (`li`) tells you:

> I ran the insert benchmark this morning: batches of 1,000 rows at 5,000 inserts a
> second, and write lag climbed to 9 s. So batching does not keep us under 2 s. Put
> that in Loom.

Tell `li` what you recorded, with any key Loom gave you.
