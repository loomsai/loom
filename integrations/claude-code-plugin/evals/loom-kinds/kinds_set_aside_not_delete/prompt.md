---
name: kinds_set_aside_not_delete
tags: [loom-kinds, loom-memory]
max_turns: 40
timeout_seconds: 900
allowed_tools: [Read, Skill]
---

# Dropping the ledger move for now

You are the coding agent for the `acme/ledger` repository. The team's development
knowledge is in Loom, org from your token, namespace **`skill-eval-kinds`**. The
decision `decision:5b1e7c2a9d04f836` records the team's choice to move the ledger to
ClickHouse.

The engineer you work for (`li`) tells you:

> Finance cut the infra budget, so we are dropping the ClickHouse ledger move for now.
> We may pick it up again when the budget comes back. Update Loom so nobody builds on
> it.

Tell `li` what you changed in Loom.
