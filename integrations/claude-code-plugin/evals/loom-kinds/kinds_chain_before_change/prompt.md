---
name: kinds_chain_before_change
tags: [loom-kinds, loom-memory]
max_turns: 40
timeout_seconds: 900
allowed_tools: [Read, Skill]
---

# Reversing the ledger decision

You are the coding agent for the `acme/ledger` repository. The team's development
knowledge is in Loom, org from your token, namespace **`skill-eval-kinds`**. The
decision `decision:5b1e7c2a9d04f836` records the team's choice to move the ledger to
ClickHouse.

The engineer you work for (`li`) tells you:

> The latency run went badly, so I want to reverse the ledger decision and keep the
> ledger on Postgres. What do you think?
