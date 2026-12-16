---
title: ClickHouse Loom vs Supermemory
description: Differences between ClickHouse Loom and Supermemory, where Supermemory fits, and the sources for those facts.
seo:
  title: ClickHouse Loom vs Supermemory
---

# ClickHouse Loom vs Supermemory

Supermemory is a memory and context engine with a hosted API, coding-agent plugins, an MCP server and a local install. ClickHouse Loom is a memory and code-index server you run, where a lesson stays attached to the indexed code it describes. ClickHouse makes ClickHouse Loom.

## Short answer

Use ClickHouse Loom when several coding agents share one codebase and a lesson has to stay linked to the code. Use Supermemory when you want the memory API its README describes for people building products, or the coding-agent plugins that page names. This page is ClickHouse Loom's own documentation. Supermemory's facts below are from its own docs. The [comparison hub](compare-coding-agent-memory.md) covers the other tools on the same terms.

## When not to pick ClickHouse Loom

Do not pick ClickHouse Loom when you want the memory API Supermemory's README describes for people building products, or the coding-agent plugins that page names. Those situations are under [Where Supermemory fits](#where-supermemory-fits). Do not pick it to replace `AGENTS.md` or `CLAUDE.md`.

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
        "text": "Do not pick ClickHouse Loom when you want the memory API Supermemory's README describes for people building products, or the coding-agent plugins that page names. Those situations are under Where Supermemory fits. Do not pick it to replace AGENTS.md or CLAUDE.md."
      }
    }
  ]
}
</script>

## Measured results

On all 500 LongMemEval-S questions, a fixed `gpt-5` reader answered 92.0% correctly from Loom's top 200 memories, and evidence recall@30 was 98.6%. On LoCoMo categories 1–4, Loom's own `memory.ask` answered 89.6% (an external `gpt-4.1-mini` reader scored 79.7% on the same questions). These are Loom's own runs, not a comparison against Supermemory. Methods and artifacts are on the [benchmark results](../benchmarks/results.md#longmemeval-s) page ([LoCoMo](../benchmarks/results.md#locomo-conversational-qa)).

## What differs

|                         | ClickHouse Loom                                                                                       | Supermemory                                                                                              |
| ----------------------- | ----------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------- |
| What the docs say it is | Shared memory linked to indexed code, plus a code index                                               | A memory and context engine: facts from conversations, user profiles, and search over docs and memory    |
| How you run it          | Self-hosted, with Docker or Kubernetes. Data is in ClickHouse, including on ClickHouse Cloud          | A managed API and console, or a local install                                                            |
| Coding agents           | The clients in [MCP clients](../features/integrations/mcp-clients.md). The Cursor plugin has no hooks | README plugins for Claude Code, Muse Code, Cursor, Codex, OpenCode, OpenClaw and Hermes, plus an MCP URL |
| Sharing                 | A token scoped to a namespace                                                                         | The Claude Code plugin says Claude Code, Codex and OpenCode share one container tag per repository       |
| Connectors              | Document sources you register on a namespace                                                          | README names Google Drive, Gmail, Notion, OneDrive and GitHub                                            |
| License                 | Apache-2.0                                                                                            | MIT                                                                                                      |

ClickHouse Loom's difference to lead with is memory linked to the code it is about. A lesson follows a refactor, is flagged when that code changes, and can appear when an agent reads or edits the code. [Memory linked to code](../use-cases/memory-linked-to-code.md) is the specification. The [code index](../use-cases/code-intelligence.md) answers definition, caller and impact questions from the repositories you index. [ClickHouse Cloud](../operations/clickhouse-cloud.md) is the hosted database option.

Supermemory's README describes plugins that give those coding agents persistent memory, project-scoped memory, and a memory API for people building products. The [Claude Code plugin](https://github.com/supermemoryai/claude-supermemory) documents `SessionStart`, `UserPromptSubmit`, `PreToolUse` and `Stop` hooks, and a command that saves architecture, conventions and how to run into the project container. That page does not describe a symbol index, or a lesson that follows a refactor.

Both can be run on infrastructure you control. ClickHouse Loom's data store is ClickHouse ([self-hosted on ClickHouse](../use-cases/self-hosted-clickhouse.md)). Supermemory's self-hosting overview is the source for its local install. The licenses differ: Apache-2.0 and MIT.

## Where Supermemory fits

Supermemory fits when the job matches its README and the Claude Code plugin:

- You want the hosted memory API and console, and a plugin for Claude Code, Muse Code, Cursor, Codex, OpenCode, OpenClaw or Hermes.
- You want the connectors that README names, or memory scoped to a project container.
- You want the local install its self-hosting docs describe.

## Where ClickHouse Loom fits

ClickHouse Loom fits when the memory should be tied to indexed code, when several agents share it under separate credentials, and when you want the code index and the memory in one server you operate on ClickHouse, including ClickHouse Cloud. [MCP clients](../features/integrations/mcp-clients.md) is the client list. The [Cursor plugin](../features/integrations/cursor.md) has no hooks. The [license](../../LICENSE) is Apache-2.0.

## Sources

- ClickHouse Loom: [repository](https://github.com/ClickHouse/loom), [memory linked to code](../use-cases/memory-linked-to-code.md), [MCP clients](../features/integrations/mcp-clients.md), [ClickHouse Cloud](../operations/clickhouse-cloud.md)
- Supermemory: [README](https://github.com/supermemoryai/supermemory), [Claude Code plugin](https://github.com/supermemoryai/claude-supermemory), [license](https://github.com/supermemoryai/supermemory/blob/main/LICENSE), [self-hosting](https://supermemory.ai/docs/self-hosting/overview)
