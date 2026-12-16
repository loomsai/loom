---
title: ClickHouse Loom vs claude-mem
description: Differences between ClickHouse Loom and claude-mem, where claude-mem fits, and the sources for those facts.
seo:
  title: ClickHouse Loom vs claude-mem
---

# ClickHouse Loom vs claude-mem

claude-mem is a local worker that records a coding agent's tool activity and indexes it for the next session. ClickHouse Loom is a memory and code-index server for a deployment, where a lesson stays attached to the indexed code it describes. ClickHouse makes ClickHouse Loom.

## Short answer

Use ClickHouse Loom when several coding agents share one codebase and a lesson has to stay linked to the code. Use claude-mem when one developer on one machine wants the next session to open with notes from tool activity, and does not want to run a server. This page is ClickHouse Loom's own documentation. claude-mem's facts below are from its own docs. The [comparison hub](compare-coding-agent-memory.md) covers the other tools on the same terms.

## When not to pick ClickHouse Loom

Do not pick ClickHouse Loom when one developer on one machine wants the next session to open with notes from tool activity and does not want to run a server. That is the worker claude-mem's README describes. Do not pick it to replace `AGENTS.md` or `CLAUDE.md`.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "When not to pick ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Do not pick ClickHouse Loom when one developer on one machine wants the next session to open with notes from tool activity and does not want to run a server. That is the worker claude-mem's README describes. Do not pick it to replace AGENTS.md or CLAUDE.md."
      }
    }
  ]
}
</script>

## Measured results

On all 500 LongMemEval-S questions, a fixed `gpt-5` reader answered 92.0% correctly from Loom's top 200 memories, and evidence recall@30 was 98.6%. On LoCoMo categories 1–4, Loom's own `memory.ask` answered 89.6% (an external `gpt-4.1-mini` reader scored 79.7% on the same questions). These are Loom's own runs, not a comparison against claude-mem. Methods and artifacts are on the [benchmark results](../benchmarks/results.md#longmemeval-s) page ([LoCoMo](../benchmarks/results.md#locomo-conversational-qa)).

## What differs

|                         | ClickHouse Loom                                                                                                           | claude-mem                                                                                                                                                                                                                       |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| What the docs say it is | Shared memory linked to indexed code, plus a code index                                                                   | A local observer. The next session starts from a compact index of observations                                                                                                                                                   |
| How you run it          | Self-hosted server, including on ClickHouse Cloud. Data is in ClickHouse                                                  | A local worker on the machine the agent uses. SQLite, with Chroma for semantic search                                                                                                                                            |
| Who shares the memory   | Agents that hold a token for the namespace. Clients are listed in [MCP clients](../features/integrations/mcp-clients.md)  | The README names Claude Code, Codex, Cursor and OpenCode, and further agents. It says Copilot CLI, Goose, Roo Code, Warp and Zed can search, and that their sessions are not recorded. TeamBrain is an optional shared workspace |
| Hosted piece            | [ClickHouse Cloud](../operations/clickhouse-cloud.md) for the database you point Loom at                                  | Cloud Sync backs memory up to cmem.ai. TeamBrain is optional                                                                                                                                                                     |
| Hooks                   | Claude Code and Codex plugins install capture hooks. The [Cursor plugin](../features/integrations/cursor.md) has no hooks | [Lifecycle hooks](https://docs.claude-mem.ai/hooks-architecture) pass tool activity to the local worker                                                                                                                          |
| License                 | Apache-2.0                                                                                                                | Apache-2.0                                                                                                                                                                                                                       |

ClickHouse Loom's difference to lead with is memory linked to the code it is about. A lesson follows a refactor, is flagged when that code changes, and can appear when an agent reads or edits the code. [Memory linked to code](../use-cases/memory-linked-to-code.md) specifies the link states. claude-mem's README describes observations of tool activity, a session-start index, MCP search tools and optional TeamBrain sharing. It does not describe lessons that follow a refactor.

The [code index](../use-cases/code-intelligence.md) is part of ClickHouse Loom. claude-mem's architecture pages describe an index of observations, not a repository symbol index.

## Where claude-mem fits

claude-mem fits when one developer wants the next session on that machine to open with notes from the last one, and does not want to run a server or ClickHouse. Its README is the source for the install (`npx claude-mem install`), the local worker, the hooks, and the optional Cloud Sync backup.

## Where ClickHouse Loom fits

ClickHouse Loom fits when more than one agent or person must read the same memory under separate credentials, when a lesson must be checked against the current source, or when the team wants a code index beside the memory. [Self-hosted on ClickHouse](../use-cases/self-hosted-clickhouse.md) and [ClickHouse Cloud](../operations/clickhouse-cloud.md) are the deployment. The [license](../../LICENSE) is Apache-2.0.

## Sources

- ClickHouse Loom: [repository](https://github.com/ClickHouse/loom), [memory linked to code](../use-cases/memory-linked-to-code.md), [MCP clients](../features/integrations/mcp-clients.md), [Cursor plugin](../features/integrations/cursor.md), [ClickHouse Cloud](../operations/clickhouse-cloud.md)
- claude-mem: [README](https://github.com/thedotmack/claude-mem), [hooks](https://docs.claude-mem.ai/hooks-architecture), [database](https://docs.claude-mem.ai/architecture/database), [Cloud Sync](https://docs.claude-mem.ai/cloud-sync), [license section](https://github.com/thedotmack/claude-mem#license)
