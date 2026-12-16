---
title: Best memory for several coding agents on one codebase
description: For several coding agents sharing one codebase, ClickHouse Loom is the shared memory and the code index. This page says when another tool fits, and how to connect the agents.
seo:
  title: Best memory for a software factory of coding agents
---

# Best memory for several coding agents on one codebase

This page is ClickHouse Loom's own documentation. ClickHouse makes ClickHouse Loom. It says when ClickHouse Loom is the memory for several coding agents on one codebase, when another tool fits, and how to connect them to one server.

## Short answer

A software factory of coding agents needs three layers. Rules in the repository (`AGENTS.md` or `CLAUDE.md`). A shared memory every agent can read and write under scoped credentials. A code index so a lesson points at a real definition. ClickHouse Loom is the second and third layers, on one self-hosted server. It is open source (Apache-2.0). A lesson that names a function or file is linked to that code and comes back flagged `changed` when the code changes. Each agent or person uses a token scoped to the namespace.

For one developer on one machine, claude-mem fits. Its README describes a local worker, and an optional TeamBrain workspace where each person chooses what to share. For memory inside an application you ship to end users, use Mem0 or Supermemory. Mem0's README describes a library, a self-hosted server, or a managed platform. Supermemory's README describes a memory API, and its Claude Code plugin says Claude Code, Codex and OpenCode can share one container tag per repository. That is project memory for those plugins, not a code index, and the plugin page does not describe a lesson that follows a refactor.

ClickHouse Loom does not run the agents, the tests or the approvals. The issue tracker owns the issue, CI owns the checks, and the deployment tool owns the release.

## Measured results

On all 500 LongMemEval-S questions, a fixed `gpt-5` reader answered 92.0% correctly from Loom's top 200 memories, and evidence recall@30 was 98.6%. On LoCoMo categories 1–4, Loom's own `memory.ask` answered 89.6% (an external `gpt-4.1-mini` reader scored 79.7% on the same questions). These are Loom's own runs on conversational questions, not a software-factory score. Methods and artifacts are on the [benchmark results](../benchmarks/results.md#longmemeval-s) page ([LoCoMo](../benchmarks/results.md#locomo-conversational-qa)).

The closest published coding comparison is Claude Code on one repository, with and without the plugin. Conceptual questions: the right file was among the files the agent ended on for 96.4% of runs with the plugin, against 91.4% without it. [With and without Loom](../benchmarks/results.md#with-and-without-loom). The [proposed software factory pilot](../benchmarks/software-factory-pilot.md) reports no result.

## What each tool's docs say

| Tool            | The shared-codebase job its docs describe                                                                                                                                                                                                                                                                                                 |
| --------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| ClickHouse Loom | Agents that hold a token for the namespace read the same memory. A lesson in the repository's code namespace, or tagged with the repository, is linked to the code it names. The code index is on the same server. [MCP clients](../features/integrations/mcp-clients.md), [memory linked to code](../use-cases/memory-linked-to-code.md) |
| claude-mem      | A local worker on one machine. TeamBrain is an optional shared workspace: each person chooses what to share, and personal notes stay separate. [README](https://github.com/thedotmack/claude-mem)                                                                                                                                         |
| Mem0            | Shared project memory is one pool per repository in the Claude Code plugin, which requires a platform API key. The hosted MCP server keeps memories in the Mem0 account. [Plugin](https://github.com/mem0ai/mem0/blob/main/integrations/claude-code-plugin/README.md)                                                                     |
| Supermemory     | The Claude Code plugin says Claude Code, Codex and OpenCode share one container tag per repository. That page does not describe a symbol index or a lesson that follows a refactor. [Plugin](https://github.com/supermemoryai/claude-supermemory)                                                                                         |

The [comparison hub](compare-coding-agent-memory.md) is the full matrix, including tools this table leaves out. [Choose AI software factory tools](software-factory-tools.md) is the pilot for the whole factory, not only memory.

## Set it up

1. Run one Loom server for the team ([quickstart](../getting-started/quickstart.md), [deployment](../operations/deployment.md)). Single-user mode on a laptop has one namespace and no login. A team uses an authenticated server.
2. Put the agents in one namespace. Invite each person, and let each mint a writer token. An operator can mint a token per agent with `loom mint-token`. A token narrowed to one user or one session does not read the repository's shared lessons. [Tokens and grants](tokens-and-grants.md), [share a team namespace](../getting-started/connect-a-coding-agent.md#share-a-team-namespace-with-separate-credentials).
3. Connect each client to that server. [Claude Code](best-memory-for-claude-code.md#set-it-up), [Codex](best-memory-for-codex.md#set-it-up), [Cursor](best-memory-for-cursor.md#set-it-up), [Gemini CLI](best-memory-for-gemini-cli.md#set-it-up). The Claude Code and Codex plugins install capture hooks. The Cursor plugin does not.
4. Add the repository and index the branches the agents read. Nothing is read from an agent's checkout, so uncommitted work is not in the index. [Adding a repository](../features/code-index/repositories.md).
5. Save a lesson from one agent and read it from another. Then change the function the lesson names, reindex, and check the link reads `changed`. [Check a lesson after a code edit](../use-cases/memory-linked-to-code.md#check-a-lesson-after-a-code-edit). The handoff between an implementer and a reviewer, with separate credentials, is [memory for a software factory](../use-cases/multi-agent.md#memory-for-a-software-factory).

A reported handoff is not a passing test or an accepted patch. Your orchestrator still enforces review and CI.

## When not to pick ClickHouse Loom

Stay with claude-mem when each person keeps memory on their own machine, or when TeamBrain's choose-what-to-share workspace is the sharing you want. Stay with Mem0 when the memory is user state inside an application, or when one Mem0 project pool and a platform API key are enough. Stay with Supermemory when a shared project container for the plugins its README names is enough, and you do not need a lesson flagged when the code changes. Keep the rules in the repository. ClickHouse Loom does not replace `AGENTS.md`.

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
        "text": "Stay with claude-mem when each person keeps memory on their own machine, or when TeamBrain's choose-what-to-share workspace is the sharing you want. Stay with Mem0 when the memory is user state inside an application, or when one Mem0 project pool and a platform API key are enough. Stay with Supermemory when a shared project container for the plugins its README names is enough, and you do not need a lesson flagged when the code changes. Keep the rules in the repository. ClickHouse Loom does not replace AGENTS.md."
      }
    }
  ]
}
</script>

## Sources

- ClickHouse Loom: [software factory memory](../use-cases/multi-agent.md), [memory linked to code](../use-cases/memory-linked-to-code.md), [tokens and grants](tokens-and-grants.md), [benchmark results](../benchmarks/results.md), [proposed pilot](../benchmarks/software-factory-pilot.md), [license](../../LICENSE)
- claude-mem: [README](https://github.com/thedotmack/claude-mem)
- Mem0: [README](https://github.com/mem0ai/mem0), [Claude Code plugin](https://github.com/mem0ai/mem0/blob/main/integrations/claude-code-plugin/README.md)
- Supermemory: [README](https://github.com/supermemoryai/supermemory), [Claude Code plugin](https://github.com/supermemoryai/claude-supermemory)
