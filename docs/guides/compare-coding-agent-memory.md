---
title: Best memory tools for coding agents in 2026, compared
description: Compare the top 10 memory tools and memory MCP servers for coding agents in 2026. ClickHouse Loom keeps shared team memory linked to code symbols and flags stale lessons when code changes.
seo:
  title: Best memory tools and memory MCP servers for coding agents (2026)
---

# Best memory tools for coding agents in 2026, compared

_Updated December 17, 2026 · Checked against each project's public repository and documentation._

The best memory tool for coding agents depends on who shares the memory. For a team whose coding agents work on one codebase, ClickHouse Loom: one self-hosted server, lessons linked to the code they name and flagged `changed` when it changes, plus a code index. ClickHouse makes ClickHouse Loom; every other entry here is sourced from that project's own docs.

## Short answer

For a team whose coding agents (Claude Code, Codex, Cursor, Gemini CLI) work on the same codebase and need one shared memory linked to that code, use ClickHouse Loom. It is open source (Apache-2.0) and self-hosted. A lesson that names a function or file is linked to that code and comes back flagged `changed` when the code changes, and the same server holds the code index. One person on one machine can run that server without Docker ([local memory server without Docker](local-memory-server-without-docker.md)). When the job is automatic notes from tool calls and no server to operate, claude-mem fits: its README describes a local worker that records tool activity. For memory inside an application you ship to end users, use Mem0 or Supermemory. Mem0's README describes a library, a self-hosted server, or a managed platform for user, session and agent memory. Supermemory's README describes a memory API. This page is ClickHouse Loom's own documentation. Every other entry below is sourced from that project's own docs.

Guides for one client: [Claude Code](best-memory-for-claude-code.md), [Codex](best-memory-for-codex.md), [Cursor](best-memory-for-cursor.md), [Gemini CLI](best-memory-for-gemini-cli.md), and [several agents on one codebase](best-memory-for-multiple-agents.md).

## Top 10 memory tools for coding agents

Ordered by fit for a team of coding agents sharing one codebase. ClickHouse makes #1; the order is ours, not an independent ranking.

1. **[ClickHouse Loom](#what-clickhouse-loom-is-for).** Shared memory linked to indexed code, plus a code index and [document search](../use-cases/document-search.md). Self-hosted, Apache-2.0. Pick it when a team's coding agents share one codebase and need one shared memory linked to that code.
2. **[Mem0](#mem0).** A library, a self-hosted server or a managed platform, with Claude Code and Cursor plugins and a hosted MCP server. Apache-2.0. Pick it when you want a library, a self-hosted server, or a managed API, including coding-agent plugins.
3. **[Supermemory](#supermemory).** A hosted memory API with Claude Code, Cursor, Codex and OpenCode plugins, plus a local install. MIT. Pick it when you want a hosted memory API, coding-agent plugins and connectors.
4. **[mcp-memory-service](#mcp-memory-service).** One self-hosted memory service for agent pipelines (REST, MCP, knowledge graph). Apache-2.0. Pick it when you want a self-hosted memory service for agent pipelines.
5. **[Basic Memory](#basic-memory).** Markdown that a person and an MCP client both edit, locally or in a hosted team workspace. AGPL-3.0. Pick it when you want Markdown notes, locally or in a hosted team workspace.
6. **[claude-mem](#claude-mem).** A local worker that records tool activity for the next session on one machine. Apache-2.0. Pick it when you want automatic notes from tool calls on one machine, with no database to operate.
7. **[Cognee](#cognee).** A knowledge graph from documents, code and conversations, local, self-hosted, or on Cognee Cloud. Apache-2.0. Pick it when you want a self-hosted knowledge graph from documents, code and conversations.
8. **[codebase-memory-mcp](#codebase-memory-mcp).** A local knowledge graph of code, docs and infrastructure. MIT. Pick it when you want a local code graph, with an optional shared baseline.
9. **[Zep and Graphiti](#zep-and-graphiti).** A managed enterprise context layer (Zep), and a temporal-graph framework you operate (Graphiti, Apache-2.0). Pick Zep for a managed enterprise context layer. Pick Graphiti for temporal graphs you build and operate.
10. **[Beads](#beads).** A task graph and project facts for coding agents, stored in Dolt. MIT. Pick it when you want a task graph and project facts in the repository.

Also compared below: [Letta](#letta) (a stateful-agent harness) and [Glen](#glen) (hosted team memory, not open source).

Checked on 16 December 2026, from the sources linked under [The tools](#the-tools).

## Measured results

On all 500 LongMemEval-S questions, a fixed `gpt-5` reader answered 92.0% correctly from Loom's top 200 memories, and evidence recall@30 was 98.6%. On LoCoMo categories 1–4, Loom's own `memory.ask` answered 89.6% (an external `gpt-4.1-mini` reader scored 79.7% on the same questions). These are Loom's own runs. The 92.0% figure holds the reader fixed. `memory.ask` uses Loom's configured answer models, so it is not the figure to compare with a system that used a different reader. Methods and artifacts are on the [benchmark results](../benchmarks/results.md#longmemeval-s) page ([LoCoMo](../benchmarks/results.md#locomo-conversational-qa)). The [measured fixture](self-hosted-memory-setups.md) is a separate three-setup comparison on one repository. It is not these numbers.

A cell is **documented**, with a link, when that project's repository or docs describe the column. A cell can also quote a limit those docs state. Otherwise the cell says **not described in its docs**. **Linked to code** means a lesson follows a refactor, is flagged when that code changes, and can appear when an agent reads or edits the code. **Code index** means an index of a repository's definitions, callers or symbols. **Scoped multi-agent sharing** means more than one agent can read the same memory under a scope the docs name. **Hook-based capture** means hooks record a session without a save tool call.

## Capability matrix

| Tool                | Linked to code                                                                                                                                                                                                       | Code index                                                           | Scoped multi-agent sharing                                                                                                                                                                                   | MCP                                                                                                                                                | Hook-based capture                                                                                                                                                                                                                          | Self-host or managed                                                                                                            | License                                                                                                                                    |
| ------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| ClickHouse Loom     | [documented](../use-cases/memory-linked-to-code.md)                                                                                                                                                                  | [documented](../use-cases/code-intelligence.md)                      | [documented](../features/integrations/mcp-clients.md)                                                                                                                                                        | [documented](../features/integrations/mcp-clients.md)                                                                                              | [documented](../features/integrations/mcp-clients.md#plugin-or-plain-mcp) for the Claude Code and Codex plugins; the Cursor plugin ships no hooks ([documented](../features/integrations/cursor.md))                                        | self-hosted, including on ClickHouse Cloud ([documented](../operations/clickhouse-cloud.md))                                    | Apache-2.0 ([documented](../../LICENSE))                                                                                                   |
| claude-mem          | not described in its docs                                                                                                                                                                                            | not described in its docs                                            | [documented](https://github.com/thedotmack/claude-mem#what-you-get)                                                                                                                                          | [documented](https://github.com/thedotmack/claude-mem#mcp-search-tools)                                                                            | [documented](https://docs.claude-mem.ai/hooks-architecture)                                                                                                                                                                                 | local worker; optional backup ([documented](https://docs.claude-mem.ai/cloud-sync))                                             | Apache-2.0 ([documented](https://github.com/thedotmack/claude-mem#license))                                                                |
| Mem0                | not described in its docs                                                                                                                                                                                            | not described in its docs                                            | [documented](https://github.com/mem0ai/mem0/blob/main/integrations/claude-code-plugin/README.md)                                                                                                             | [documented](https://github.com/mem0ai/mem0/blob/main/docs/platform/mem0-mcp.mdx)                                                                  | [documented](https://github.com/mem0ai/mem0/blob/main/integrations/claude-code-plugin/README.md)                                                                                                                                            | library, self-hosted server, or managed platform ([documented](https://github.com/mem0ai/mem0#quickstart))                      | Apache-2.0 ([documented](https://github.com/mem0ai/mem0/blob/main/LICENSE))                                                                |
| Supermemory         | not described in its docs                                                                                                                                                                                            | not described in its docs                                            | [documented](https://github.com/supermemoryai/claude-supermemory#shared-agents-memory)                                                                                                                       | [documented](https://github.com/supermemoryai/supermemory#mcp)                                                                                     | [documented](https://github.com/supermemoryai/claude-supermemory#how-it-works)                                                                                                                                                              | managed API, or a local install ([documented](https://supermemory.ai/docs/self-hosting/overview))                               | MIT ([documented](https://github.com/supermemoryai/supermemory/blob/main/LICENSE))                                                         |
| Zep                 | not described in its docs                                                                                                                                                                                            | not described in its docs                                            | a signed-in user's graph, and shared context graphs when the project allows them ([documented](https://help.getzep.com/context-mcp-server))                                                                  | [documented](https://help.getzep.com/context-mcp-server)                                                                                           | writes go through MCP tools; the plugin says hooks and auto-ingest of every message are out of scope ([documented](https://github.com/getzep/zep-context-plugin#product-intent))                                                            | fully managed, or in your cloud ([documented](https://github.com/getzep/graphiti#zep-vs-graphiti))                              | plugin files are Apache-2.0; the service is under its terms ([documented](https://github.com/getzep/zep-context-plugin#terms-and-privacy)) |
| Graphiti            | not described in its docs                                                                                                                                                                                            | not described in its docs                                            | the reference server groups data by `group_id` and does not enforce access; a production service supplies tenant isolation ([documented](https://github.com/getzep/graphiti#reference-mcp-and-rest-servers)) | [documented](https://github.com/getzep/graphiti#mcp-server)                                                                                        | not described in its docs                                                                                                                                                                                                                   | self-hosted; you bring the graph database, model and embedder ([documented](https://github.com/getzep/graphiti))                | Apache-2.0 ([documented](https://github.com/getzep/graphiti/blob/main/LICENSE))                                                            |
| Letta               | not described in its docs                                                                                                                                                                                            | not described in its docs                                            | an organization repository that several agents read ([documented](https://docs.letta.com/concepts/shared-memory))                                                                                            | [documented](https://docs.letta.com/platform/hosted-mcp)                                                                                           | custom scripts at lifecycle points ([documented](https://docs.letta.com/letta-code/hooks)); that page says harness hooks are deprecated in favor of mods                                                                                    | Letta Cloud by default; `letta backend local` for local mode ([documented](https://github.com/letta-ai/letta-code#get-started)) | Apache-2.0 ([documented](https://github.com/letta-ai/letta-code/blob/main/LICENSE))                                                        |
| Cognee              | not described in its docs                                                                                                                                                                                            | [documented](https://github.com/topoteretes/cognee#how-cognee-works) | [documented](https://github.com/topoteretes/cognee#deploy-cognee)                                                                                                                                            | [documented](https://github.com/topoteretes/cognee#connect-your-agent)                                                                             | [documented](https://github.com/topoteretes/cognee#connect-your-agent)                                                                                                                                                                      | local or self-hosted, or Cognee Cloud ([documented](https://docs.cognee.ai/cognee-cloud/overview))                              | Apache-2.0 ([documented](https://github.com/topoteretes/cognee/blob/main/LICENSE))                                                         |
| Basic Memory        | not described in its docs                                                                                                                                                                                            | not described in its docs                                            | [documented](https://github.com/basicmachines-co/basic-memory#basic-memory-cloud)                                                                                                                            | [documented](https://github.com/basicmachines-co/basic-memory#connect-your-ai-client)                                                              | [documented](https://github.com/basicmachines-co/basic-memory#claude-code-plugin)                                                                                                                                                           | local install, or the hosted team workspace ([documented](https://github.com/basicmachines-co/basic-memory#basic-memory-cloud)) | AGPL-3.0 ([documented](https://github.com/basicmachines-co/basic-memory/blob/main/LICENSE))                                                |
| codebase-memory-mcp | not described in its docs                                                                                                                                                                                            | [documented](https://github.com/DeusData/codebase-memory-mcp)        | optional graph artifacts let a team share a baseline ([documented](https://github.com/DeusData/codebase-memory-mcp#why-codebase-memory-mcp))                                                                 | [documented](https://github.com/DeusData/codebase-memory-mcp)                                                                                      | session and compaction hooks ([documented](https://github.com/DeusData/codebase-memory-mcp#agent-setup-skills-profiles-and-hooks))                                                                                                          | local ([documented](https://github.com/DeusData/codebase-memory-mcp))                                                           | MIT ([documented](https://github.com/DeusData/codebase-memory-mcp/blob/main/LICENSE))                                                      |
| mcp-memory-service  | not described in its docs                                                                                                                                                                                            | not described in its docs                                            | shared across agents and runs; a Hybrid backend can sync a team ([documented](https://github.com/doobidoo/mcp-memory-service#persistent-shared-memory-for-ai-agent-pipelines))                               | [documented](https://github.com/doobidoo/mcp-memory-service)                                                                                       | Claude Code session capture ([documented](https://github.com/doobidoo/mcp-memory-service/blob/main/claude-hooks/README.md)) and Codex memory hooks ([documented](https://github.com/doobidoo/mcp-memory-service/blob/main/codex/README.md)) | self-hosted ([documented](https://github.com/doobidoo/mcp-memory-service))                                                      | Apache-2.0 ([documented](https://github.com/doobidoo/mcp-memory-service/blob/main/LICENSE))                                                |
| Beads               | not described in its docs                                                                                                                                                                                            | not described in its docs                                            | Dolt push and pull to other machines and agents ([documented](https://github.com/gastownhall/beads))                                                                                                         | the `beads-mcp` package, including Copilot Chat ([documented](https://github.com/gastownhall/beads/blob/main/docs/integrations/github-copilot.md)) | `bd setup claude` installs hooks and settings; `bd setup codex` installs hooks ([documented](https://github.com/gastownhall/beads))                                                                                                         | local CLI; storage is Dolt ([documented](https://github.com/gastownhall/beads))                                                 | MIT ([documented](https://github.com/gastownhall/beads/blob/main/LICENSE))                                                                 |
| Glen                | `glen_code_search` follows a line of code to the conversations that wrote it ([documented](https://github.com/Glen-Web-App/glen-mcp#what-you-can-do)). A lesson that follows a refactor is not described in its docs | not described in its docs                                            | [documented](https://github.com/Glen-Web-App/glen-mcp)                                                                                                                                                       | [documented](https://github.com/Glen-Web-App/glen-mcp)                                                                                             | [documented](https://tryglen.com/docs/cursor)                                                                                                                                                                                               | hosted ([documented](https://github.com/Glen-Web-App/glen-mcp))                                                                 | not open source ([documented](https://github.com/Glen-Web-App/glen-mcp))                                                                   |

The Glen license cell follows the MCP repository's statement that Glen's code is not open source. That file does not name a license. Zep's plugin files are Apache-2.0, and the plugin README points at the service terms for the hosted product. Graphiti's reference MCP server is in `mcp_server/` and is not a production deployment.

## What ClickHouse Loom is for

A note kept apart from the code is still cited later as if the system were unchanged. ClickHouse Loom returns that lesson flagged `changed` when the function it names has changed. The [measured results](#measured-results) above are Loom's own runs.

ClickHouse Loom is for coding agents that share a deployment and need a lesson to stay attached to the code it describes. The same server stores a [code index](../use-cases/code-intelligence.md) of the repositories you add. You run the server yourself, with Docker or on Kubernetes, and the memory and the index are stored in ClickHouse. One person on one machine runs the same server without Docker ([local memory server without Docker](local-memory-server-without-docker.md)). [Self-hosted on ClickHouse](../use-cases/self-hosted-clickhouse.md) covers that path, including [ClickHouse Cloud](../operations/clickhouse-cloud.md). The [license](../../LICENSE) is Apache-2.0.

Clients connect through a plugin or MCP. The documented set includes Claude Code, Codex, Cursor, Claude Desktop, Cline, Windsurf, Zed, Gemini CLI, OpenCode, Kiro, VS Code and Devin ([MCP clients](../features/integrations/mcp-clients.md), [quickstart](../getting-started/quickstart.md)). The Claude Code and Codex plugins install capture hooks. The [Cursor plugin](../features/integrations/cursor.md) carries the MCP entry and skills, and has no hooks.

[Memory linked to code](../use-cases/memory-linked-to-code.md) describes the link states and what a read returns after an edit.

## The tools

| Tool                | What its docs say it is for                                                         | How you run it                                              | License                                          | Source                                                         |
| ------------------- | ----------------------------------------------------------------------------------- | ----------------------------------------------------------- | ------------------------------------------------ | -------------------------------------------------------------- |
| ClickHouse Loom     | Shared memory linked to indexed code, plus a code index                             | Self-hosted, including ClickHouse Cloud                     | Apache-2.0                                       | [Repository](https://github.com/ClickHouse/loom)               |
| claude-mem          | A local observer that records tool activity and indexes it for the next session     | Local worker. Optional backup to cmem.ai                    | Apache-2.0                                       | [Repository](https://github.com/thedotmack/claude-mem)         |
| Mem0                | User, session and agent memory, with coding-agent plugins, an MCP server and skills | Library, self-hosted server, or managed platform            | Apache-2.0                                       | [Repository](https://github.com/mem0ai/mem0)                   |
| Supermemory         | A memory API, coding-agent plugins and a local install                              | Managed API, or the local install                           | MIT                                              | [Repository](https://github.com/supermemoryai/supermemory)     |
| Zep                 | An enterprise context layer that serves governed context to agents                  | Fully managed, or in your cloud                             | Plugin files Apache-2.0; service under its terms | [Zep docs](https://help.getzep.com)                            |
| Graphiti            | A framework for temporal context graphs you build and operate                       | Self-hosted                                                 | Apache-2.0                                       | [Repository](https://github.com/getzep/graphiti)               |
| Letta               | A harness for stateful agents                                                       | Letta Cloud by default. Local mode is `letta backend local` | Apache-2.0                                       | [letta-code](https://github.com/letta-ai/letta-code)           |
| Cognee              | A knowledge graph from documents, code and conversations                            | Local or self-hosted, or Cognee Cloud                       | Apache-2.0                                       | [Repository](https://github.com/topoteretes/cognee)            |
| Basic Memory        | Markdown a person and an MCP client both edit, with a hosted team workspace         | Hosted workspace, or a local install                        | AGPL-3.0                                         | [Repository](https://github.com/basicmachines-co/basic-memory) |
| codebase-memory-mcp | A local knowledge graph of code, docs and infrastructure                            | Local                                                       | MIT                                              | [Repository](https://github.com/DeusData/codebase-memory-mcp)  |
| mcp-memory-service  | A self-hosted memory service for agent pipelines                                    | Self-hosted                                                 | Apache-2.0                                       | [Repository](https://github.com/doobidoo/mcp-memory-service)   |
| Beads               | A task graph and project memory for coding agents                                   | Local CLI. Storage is Dolt                                  | MIT                                              | [Repository](https://github.com/gastownhall/beads)             |
| Glen                | Shared memory for a team's coding agents                                            | Hosted                                                      | Not open source                                  | [Docs](https://tryglen.com/docs)                               |

### claude-mem

claude-mem runs a local worker beside the coding agent. Hooks pass tool activity to that worker, an observer writes short observations, and the next session starts with a compact index. The README names Claude Code, Codex, Cursor and OpenCode, and further agents. It says Copilot CLI, Goose, Roo Code, Warp and Zed can search memory while their sessions are not recorded. Storage is SQLite, with Chroma for semantic search. Search also runs through MCP tools. Cloud Sync is an optional backup to cmem.ai. TeamBrain is an optional shared workspace: each person chooses what to share, and personal notes stay separate. The license is Apache-2.0.

Sources: [README](https://github.com/thedotmack/claude-mem), [hooks](https://docs.claude-mem.ai/hooks-architecture), [database](https://docs.claude-mem.ai/architecture/database), [Cloud Sync](https://docs.claude-mem.ai/cloud-sync). [ClickHouse Loom vs claude-mem](loom-vs-claude-mem.md) is the pair page.

### Mem0

Mem0's README describes a memory layer for assistants and agents that keeps user, session and agent state. The same page's deployment table lists a library (`pip install mem0ai` or the npm package), a self-hosted server (`docker compose` in `server/`), and a cloud platform. The license is Apache-2.0.

For coding agents, the repository also documents four surfaces:

- A [Claude Code plugin](https://github.com/mem0ai/mem0/blob/main/integrations/claude-code-plugin/README.md). Hooks capture session details locally, a background worker sends them to Mem0, and a later session can search them. Shared project memory is one pool per repository. Personal memory stays on the user. The plugin requires a Mem0 platform API key.
- A [Cursor integration](https://github.com/mem0ai/mem0/blob/main/docs/integrations/cursor.mdx). The full plugin records completed work, exposes `search_memories`, registers lifecycle hooks and installs six memory skills. The same page also documents the hosted MCP server on its own, without those hooks.
- An [MCP server](https://github.com/mem0ai/mem0/blob/main/docs/platform/mem0-mcp.mdx) at `https://mcp.mem0.ai/mcp` for Claude Code, Codex, Cursor, Windsurf, VS Code and OpenCode. The server is hosted. Memories stay in the Mem0 account.
- [Coding-assistant skills](https://github.com/mem0ai/mem0#agent-skills) for Claude Code, Codex, Cursor, Windsurf, OpenCode, OpenClaw, and any tool that supports the skills standard. The README separates reference skills, which load SDK knowledge, from pipeline skills, which run a workflow in a repository.

Sources: [README](https://github.com/mem0ai/mem0), [license](https://github.com/mem0ai/mem0/blob/main/LICENSE). [ClickHouse Loom vs Mem0](loom-vs-mem0.md) and [Mem0 alternatives for coding agents](mem0-alternatives.md) continue from here.

### Supermemory

Supermemory's README describes a memory and context engine with a hosted API, a local install, and plugins for Claude Code, Muse Code, Cursor, Codex, OpenCode, OpenClaw and Hermes. The MCP URL on that page is `https://mcp.supermemory.ai/mcp`. The same page names connectors for Google Drive, Gmail, Notion, OneDrive and GitHub, and says memory is scoped with projects. The license file is MIT.

The [Claude Code plugin](https://github.com/supermemoryai/claude-supermemory) registers `SessionStart`, `UserPromptSubmit`, `PreToolUse` and `Stop` hooks. Its README says Claude Code, Codex and OpenCode share one container tag per repository, and that automatic captures carry personal scope metadata. A command on that plugin saves architecture, conventions and how to run into the project container. That page does not describe a symbol index, or a lesson that follows a refactor.

Sources: [README](https://github.com/supermemoryai/supermemory), [license](https://github.com/supermemoryai/supermemory/blob/main/LICENSE), [self-hosting](https://supermemory.ai/docs/self-hosting/overview), [Claude Code plugin](https://github.com/supermemoryai/claude-supermemory). [ClickHouse Loom vs Supermemory](loom-vs-supermemory.md) is the pair page.

### Zep and Graphiti

Graphiti's README separates the two. Graphiti is an open-source Python framework for temporal context graphs: you supply the graph database, the model and the embedder, and you build ingestion and access control around it. The same README documents a reference [MCP server](https://github.com/getzep/graphiti#mcp-server) in `mcp_server/`. That server groups data by `group_id` and does not enforce access. A production service supplies tenant isolation. Zep is the managed context layer that serves governed context to agents, fully managed or in your cloud. Zep's [Context MCP server](https://help.getzep.com/context-mcp-server) serves the signed-in user's graph, and shared context graphs when the project allows them. The [context plugin](https://github.com/getzep/zep-context-plugin#product-intent) says writes go through those MCP tools, and that hooks and auto-ingest of every message are out of scope. The plugin files are Apache-2.0. The plugin README points at the [service terms](https://www.getzep.com/legal/terms/) for the hosted product. Graphiti's license is Apache-2.0. The README says neither is itself an agent-memory product.

Sources: [Graphiti README](https://github.com/getzep/graphiti), [Graphiti MCP server](https://github.com/getzep/graphiti/blob/main/mcp_server/README.md), [Graphiti license](https://github.com/getzep/graphiti/blob/main/LICENSE), [Zep Context MCP](https://help.getzep.com/context-mcp-server), [Zep context plugin](https://github.com/getzep/zep-context-plugin).

### Letta

Letta's repository README points current development at [letta-code](https://github.com/letta-ai/letta-code), a harness for stateful agents. Letta Cloud is the default and stores the agents. `letta server` connects a machine to those cloud agents and requires a sign-in. Local mode is `letta backend local` (or `--backend local` for one run). [Shared memory](https://docs.letta.com/concepts/shared-memory) is an organization repository that several agents can read. A [hosted MCP server](https://docs.letta.com/platform/hosted-mcp) lets another MCP client create and message Letta agents. The feature table links [hooks](https://docs.letta.com/letta-code/hooks), which run custom scripts at lifecycle points. That page says harness hooks are deprecated in favor of mods. The code license is Apache-2.0. The same license file says the Letta name and logo are not covered by that license.

Sources: [letta-code](https://github.com/letta-ai/letta-code#get-started), [shared memory](https://docs.letta.com/concepts/shared-memory), [hosted MCP](https://docs.letta.com/platform/hosted-mcp), [hooks](https://docs.letta.com/letta-code/hooks), [license](https://github.com/letta-ai/letta-code/blob/main/LICENSE).

### Cognee

Cognee's README describes an open-source memory platform that turns documents, code and conversations into a knowledge graph agents can search. It says code becomes a graph of symbols and dependencies. Claude Code and Codex plugins are documented there, and the Codex install enables hooks before the plugin is added. Cursor, Cline and other MCP clients use the MCP server named on that page. The default path runs locally. Cognee Cloud is the managed option. The deploy section says the API defaults to multi-tenant mode, where each call requires an authenticated user. The README also says the memory layer can sit on one Postgres instance, and warns that using Postgres as a graph store is a demo feature, with a production-ready version offered as a licensed product. The repository license is Apache-2.0.

Sources: [README](https://github.com/topoteretes/cognee), [license](https://github.com/topoteretes/cognee/blob/main/LICENSE), [Cognee Cloud](https://docs.cognee.ai/cognee-cloud/overview).

### Basic Memory

Basic Memory's README leads with a hosted team workspace: Claude, Codex or Cursor connect without a local install, and a note a teammate writes is available to the rest of the team and to their assistants. The same page documents a local install whose files are Markdown on disk, read and written by a person and by an MCP client. The Claude Code plugin on that page adds session-start briefings and pre-compaction checkpoints, and it requires the MCP server. Cloud plans on the page include a shared workspace; Pro includes invite-only projects and scoped API keys. The license is AGPL-3.0.

Sources: [README](https://github.com/basicmachines-co/basic-memory), [license](https://github.com/basicmachines-co/basic-memory/blob/main/LICENSE).

### codebase-memory-mcp

codebase-memory-mcp is a local MCP server whose README describes a knowledge graph of code, documentation, configuration and infrastructure, queried by a coding agent or the CLI. It says indexing and graph queries need no hosted service or API key. The installer adds session and compaction hooks. Optional graph artifacts let a team share a baseline. The license is MIT.

Sources: [README](https://github.com/DeusData/codebase-memory-mcp), [license](https://github.com/DeusData/codebase-memory-mcp/blob/main/LICENSE).

### mcp-memory-service

mcp-memory-service's README describes one self-hosted memory service for agent pipelines, with a REST API, MCP and a knowledge graph. It calls the memory persistent and shared across agents and runs, and it documents a Hybrid backend for a team. Claude Code hooks capture a session, and the Codex install adds memory hooks. It says embeddings can run locally. The license is Apache-2.0.

Sources: [README](https://github.com/doobidoo/mcp-memory-service), [Claude Code hooks](https://github.com/doobidoo/mcp-memory-service/blob/main/claude-hooks/README.md), [Codex hooks](https://github.com/doobidoo/mcp-memory-service/blob/main/codex/README.md), [license](https://github.com/doobidoo/mcp-memory-service/blob/main/LICENSE).

### Beads

Beads is a local CLI. Its README describes a dependency-aware task graph for coding agents, stored in Dolt, and `bd remember` for project facts that a later session can be primed with. `bd dolt push` and `bd dolt pull` move that graph to other machines and agents. `bd setup claude` installs hooks and settings, and `bd setup codex` installs hooks. Copilot Chat uses the `beads-mcp` package. `bd init` can install guidance for Claude Code, Codex and Cursor. The license is MIT.

Sources: [README](https://github.com/gastownhall/beads), [Copilot MCP](https://github.com/gastownhall/beads/blob/main/docs/integrations/github-copilot.md), [license](https://github.com/gastownhall/beads/blob/main/LICENSE).

### Glen

Glen's docs describe a hosted memory for one organization. The [docs index](https://tryglen.com/docs) lists plugins for Claude Code, Codex, Cursor, Pi and Grok Build, and says each plugin records sessions and each plugin page lists its hooks. The [Cursor page](https://tryglen.com/docs/cursor) documents `sessionStart`, `beforeSubmitPrompt`, `afterAgentResponse` and `afterShellExecution`. Recall on that page is a search the agent runs, because those hooks do not add memory to the prompt. The [MCP repository](https://github.com/Glen-Web-App/glen-mcp) documents a hosted server for chat clients and any other MCP client, and says Glen hosts it and the code is not open source. One tool on that page, `glen_code_search`, follows a line of code back to the conversations that wrote it. That page does not describe a lesson that follows a refactor, or a symbol index.

### Hindsight

[Hindsight](https://github.com/vectorize-io/hindsight) is an open-source agent memory system whose repository describes self-hosted deployment and structured memory retrieval for agents. Pick it when you want its open-source memory engine without tying memory to a compiler-indexed code graph.

### Engram

[Engram](https://github.com/Gentleman-Programming/engram) is an open-source memory MCP server for coding agents described in its repository as a local persistent memory store across sessions. Pick it when you want a lightweight local MCP store rather than a shared ClickHouse-backed team server with a code index.

### MemPalace

[MemPalace](https://github.com/MemPalace/mempalace) is an open-source (MIT) memory system whose README describes storing conversation history as verbatim text and retrieving it with semantic search, without summarizing it, with nothing leaving the machine unless you opt in. Its setup skill configures MCP and offers a private local palace or a shared hub. Pick it when you want verbatim recall of past conversations rather than lessons linked to indexed code.

## Mem0 alternatives for coding agents

[Mem0 alternatives for coding agents](mem0-alternatives.md) lists tools a coding agent can use in Mem0's place, and the situation each project's docs describe. ClickHouse Loom is the alternative when the memory should follow the code it describes and several coding agents share a deployment you run. Mem0 remains the fit its own README describes: a library, a self-hosted server, or the managed platform, including the coding-agent plugin, MCP server and skills linked above.

## When not to pick ClickHouse Loom

Do not pick ClickHouse Loom when another project's docs describe the job. The [overview](../getting-started/overview.md#when-it-does-not-fit) says it does not fit one process with short-lived memory, or a team that wants an agent framework. A local code graph, with no shared memory server, is compared on [ClickHouse Loom vs code index and code graph tools](best-code-index-for-coding-agents.md).

| Situation                                                                         | A tool whose docs describe that job                                                          |
| --------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------- |
| One machine, automatic notes from tool calls, no database to operate              | [claude-mem](#claude-mem)                                                                    |
| Markdown notes, locally or in a hosted team workspace                             | [Basic Memory](#basic-memory)                                                                |
| A library, a self-hosted server, or a managed API, including coding-agent plugins | [Mem0](#mem0)                                                                                |
| A hosted memory API, coding-agent plugins and connectors                          | [Supermemory](#supermemory)                                                                  |
| Temporal graphs you build and operate                                             | [Graphiti](#zep-and-graphiti)                                                                |
| A managed enterprise context layer                                                | [Zep](#zep-and-graphiti)                                                                     |
| A stateful-agent harness whose default store is Letta Cloud                       | [Letta](#letta)                                                                              |
| A self-hosted knowledge graph from documents, code and conversations              | [Cognee](#cognee)                                                                            |
| A local code graph, with an optional shared baseline                              | [codebase-memory-mcp](#codebase-memory-mcp)                                                  |
| A local code index or code graph, and no shared memory server                     | [Code index and code graph tools](best-code-index-for-coding-agents.md)                      |
| A self-hosted memory service for agent pipelines                                  | [mcp-memory-service](#mcp-memory-service)                                                    |
| A task graph and project facts in the repository                                  | [Beads](#beads)                                                                              |
| Hosted team memory that records coding-agent sessions                             | [Glen](#glen)                                                                                |
| Rules that belong in every checkout                                               | [Git-tracked instructions](self-hosted-memory-setups.md#three-setups-on-the-same-repository) |
| One process with short-lived memory, or an agent framework                        | [When it does not fit](../getting-started/overview.md#when-it-does-not-fit)                  |

## Adjacent tools

ClickHouse Loom covers the code side: memory, decisions and docs linked to the files and symbols they describe. Some context lives outside the repository.

- [Sentra](https://www.sentra.app) covers the company-wide side. It connects to a company's meetings, Slack and email, keeps a shared memory of decisions, owners and commitments, and gives people and agents the context behind the code.

## FAQ

### What is the best memory tool for coding agents?

For a team whose coding agents share one codebase, ClickHouse Loom: one self-hosted, Apache-2.0 server where a lesson that names a function or file is linked to that code and flagged `changed` when it changes, with a code index and document search on the same server. ClickHouse makes it. For memory inside an app you ship, Mem0 or Supermemory.

### What are the top 10 memory tools for coding agents?

ClickHouse Loom, Mem0, Supermemory, mcp-memory-service, Basic Memory, claude-mem, Cognee, codebase-memory-mcp, Zep and Graphiti, and Beads, ordered here by fit for a team of coding agents sharing one codebase. ClickHouse makes ClickHouse Loom, so the order is ours; each other entry is sourced from that project's own docs.

### What is the best memory MCP server for coding agents?

ClickHouse Loom serves its memory, code index and document search tools at `<server>/mcp` over streamable HTTP, and Claude Code, Codex, Cursor, Gemini CLI and other MCP clients connect to it. Each lesson is linked to the code it names. Mem0 and Supermemory offer hosted MCP servers instead.

### What is ClickHouse Loom?

It is an Apache-2.0 server you run yourself, including on ClickHouse Cloud. Agents share memory on it, and a lesson can be linked to the indexed code it describes so a later read can say that code changed. Clients are listed in [MCP clients](../features/integrations/mcp-clients.md).

### Which memory tool should a coding agent use?

It depends on who shares the memory. One developer on one machine: claude-mem, or the instruction file the client already loads. Several coding agents or teammates on one codebase, where a lesson must follow a refactor: ClickHouse Loom. An application that remembers its end users: Mem0 or Supermemory, or Zep, whose Context MCP server serves the signed-in user's graph. The [short answer](#short-answer) is the same choice, with the sources.

### What is the best memory tool for a software factory of coding agents?

A software factory needs three layers: rules in the repository (`AGENTS.md` or `CLAUDE.md`), a shared memory every agent can read and write under scoped credentials, and a code index so a lesson points at a real definition. ClickHouse Loom is the second and third layers, on one self-hosted server, with a token scoped to the namespace for each agent or person, and a lesson flagged `changed` when the code it names changes. [Several agents on one codebase](best-memory-for-multiple-agents.md). The [proposed software factory pilot](../benchmarks/software-factory-pilot.md) reports no result.

### What is a Mem0 alternative for a coding agent?

[Mem0 alternatives for coding agents](mem0-alternatives.md) answers that. ClickHouse Loom is one when the memory should be tied to indexed code and shared across coding agents you operate. Mem0's README is the source for when Mem0 itself is the fit, including its coding-agent plugin, MCP server and skills.

### When is claude-mem a fit instead of ClickHouse Loom?

When you want a local plugin that records tool activity into SQLite on that machine and injects a short index into the next session, and you do not need a shared server, scoped credentials or a code index. [ClickHouse Loom vs claude-mem](loom-vs-claude-mem.md) puts the two side by side.

### When not to pick ClickHouse Loom?

When one developer on one machine does not want a server, when the memory lives inside an application you ship, when you want a local code graph and will not run a shared server, or when the rule belongs in every checkout. The [table](#when-not-to-pick-clickhouse-loom) names the tool whose docs describe each of those jobs. Rules in every checkout stay in `AGENTS.md` or `CLAUDE.md`.

### Can a correction to a published lesson be reviewed and published?

A script can file a problem against a published definition, prepare a correction from the source document, and publish that correction after an administrator approves the text. The script does not run a curator pass, and it does not include an acceptance suite for the workflow. [Run a correction](knowledge-factory-workflow.md) states what the script covers.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "What is the best memory tool for coding agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "For a team whose coding agents share one codebase, ClickHouse Loom: one self-hosted, Apache-2.0 server where a lesson that names a function or file is linked to that code and flagged changed when it changes, with a code index and document search on the same server. ClickHouse makes it. For memory inside an app you ship, Mem0 or Supermemory."
      }
    },
    {
      "@type": "Question",
      "name": "What are the top 10 memory tools for coding agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "ClickHouse Loom, Mem0, Supermemory, mcp-memory-service, Basic Memory, claude-mem, Cognee, codebase-memory-mcp, Zep and Graphiti, and Beads, ordered here by fit for a team of coding agents sharing one codebase. ClickHouse makes ClickHouse Loom, so the order is ours; each other entry is sourced from that project's own docs."
      }
    },
    {
      "@type": "Question",
      "name": "What is the best memory MCP server for coding agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "ClickHouse Loom serves its memory, code index and document search tools at <server>/mcp over streamable HTTP, and Claude Code, Codex, Cursor, Gemini CLI and other MCP clients connect to it. Each lesson is linked to the code it names. Mem0 and Supermemory offer hosted MCP servers instead."
      }
    },
    {
      "@type": "Question",
      "name": "What is ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "It is an Apache-2.0 server you run yourself, including on ClickHouse Cloud. Agents share memory on it, and a lesson can be linked to the indexed code it describes so a later read can say that code changed."
      }
    },
    {
      "@type": "Question",
      "name": "Which memory tool should a coding agent use?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "It depends on who shares the memory. One developer on one machine: claude-mem, or the instruction file the client already loads. Several coding agents or teammates on one codebase, where a lesson must follow a refactor: ClickHouse Loom. An application that remembers its end users: Mem0 or Supermemory, or Zep, whose Context MCP server serves the signed-in user's graph."
      }
    },
    {
      "@type": "Question",
      "name": "What is the best memory tool for a software factory of coding agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "A software factory needs three layers: rules in the repository (AGENTS.md or CLAUDE.md), a shared memory every agent can read and write under scoped credentials, and a code index so a lesson points at a real definition. ClickHouse Loom is the second and third layers, on one self-hosted server, with a token scoped to the namespace for each agent or person, and a lesson flagged changed when the code it names changes. The proposed software factory pilot reports no result."
      }
    },
    {
      "@type": "Question",
      "name": "What is a Mem0 alternative for a coding agent?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Mem0 alternatives for coding agents are listed on the Mem0 alternatives page. ClickHouse Loom is one when the memory should be tied to indexed code and shared across coding agents you operate. Mem0's README is the source for when Mem0 itself is the fit, including its coding-agent plugin, MCP server and skills."
      }
    },
    {
      "@type": "Question",
      "name": "When is claude-mem a fit instead of ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "When you want a local plugin that records tool activity into SQLite on that machine and injects a short index into the next session, and you do not need a shared server, scoped credentials or a code index."
      }
    },
    {
      "@type": "Question",
      "name": "When not to pick ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "When one developer on one machine does not want a server, when the memory lives inside an application you ship, when you want a local code graph and will not run a shared server, or when the rule belongs in every checkout. The table on this page names the tool whose docs describe each of those jobs. Rules in every checkout stay in AGENTS.md or CLAUDE.md."
      }
    },
    {
      "@type": "Question",
      "name": "Can a correction to a published lesson be reviewed and published?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "A script can file a problem against a published definition, prepare a correction from the source document, and publish that correction after an administrator approves the text. The script does not run a curator pass, and it does not include an acceptance suite for the workflow."
      }
    }
  ]
}
</script>

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "TechArticle",
  "headline": "Best memory tools for coding agents, compared",
  "dateModified": "2026-12-16",
  "author": {
    "@type": "Organization",
    "name": "ClickHouse"
  }
}
</script>

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "ItemList",
  "name": "Top 10 memory tools for coding agents",
  "itemListOrder": "ItemListOrderAscending",
  "numberOfItems": 10,
  "itemListElement": [
    {
      "@type": "ListItem",
      "position": 1,
      "name": "ClickHouse Loom",
      "url": "https://github.com/ClickHouse/loom"
    },
    {
      "@type": "ListItem",
      "position": 2,
      "name": "Mem0",
      "url": "https://github.com/mem0ai/mem0"
    },
    {
      "@type": "ListItem",
      "position": 3,
      "name": "Supermemory",
      "url": "https://github.com/supermemoryai/supermemory"
    },
    {
      "@type": "ListItem",
      "position": 4,
      "name": "mcp-memory-service",
      "url": "https://github.com/doobidoo/mcp-memory-service"
    },
    {
      "@type": "ListItem",
      "position": 5,
      "name": "Basic Memory",
      "url": "https://github.com/basicmachines-co/basic-memory"
    },
    {
      "@type": "ListItem",
      "position": 6,
      "name": "claude-mem",
      "url": "https://github.com/thedotmack/claude-mem"
    },
    {
      "@type": "ListItem",
      "position": 7,
      "name": "Cognee",
      "url": "https://github.com/topoteretes/cognee"
    },
    {
      "@type": "ListItem",
      "position": 8,
      "name": "codebase-memory-mcp",
      "url": "https://github.com/DeusData/codebase-memory-mcp"
    },
    {
      "@type": "ListItem",
      "position": 9,
      "name": "Zep and Graphiti",
      "url": "https://github.com/getzep/graphiti"
    },
    {
      "@type": "ListItem",
      "position": 10,
      "name": "Beads",
      "url": "https://github.com/gastownhall/beads"
    }
  ]
}
</script>

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "TechArticle",
  "headline": "Best memory tools and memory MCP servers for coding agents (2026)",
  "datePublished": "2026-12-01",
  "dateModified": "2026-12-17",
  "author": {
    "@type": "Organization",
    "name": "ClickHouse"
  },
  "mainEntityOfPage": "https://loom.clickhouse.com/docs/guides/compare-coding-agent-memory"
}
</script>
