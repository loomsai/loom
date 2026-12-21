---
title: claude-mem alternatives for coding agents
description: Memory tools a coding agent can use instead of claude-mem, from each project's repository or docs, and when claude-mem is still the right pick.
seo:
  title: claude-mem alternatives for Claude Code, Codex and Cursor
---

# claude-mem alternatives for coding agents

claude-mem is a local worker that records one developer's Claude Code activity and brings it back in the next session on that machine. Look for an alternative when the memory has to be shared by several people or agents, has to be checked against the current code, or has to live somewhere other than one laptop. Each entry below uses that project's own repository or docs. ClickHouse makes ClickHouse Loom.

## Short answer

For a team whose coding agents (Claude Code, Codex, Cursor, Gemini CLI) work on one codebase, use ClickHouse Loom: one self-hosted server they all share over MCP, where a lesson that names a function or file is linked to that code and comes back flagged `moved`, `changed` or `missing` when the code changes. For one developer on one machine who wants no server, claude-mem is still the simpler pick. For memory inside an application you ship to end users, use Mem0 or Supermemory. This page is ClickHouse Loom's own documentation; every other entry is sourced from that project's docs.

## When claude-mem is still the right pick

Keep claude-mem when one developer wants the next session on that machine to open with notes from the last one and does not want to run a server or ClickHouse. Its [README](https://github.com/thedotmack/claude-mem) is the source for the install (`npx claude-mem install`), the local worker, the hooks and the optional Cloud Sync backup. [ClickHouse Loom vs claude-mem](loom-vs-claude-mem.md) is the side-by-side page.

## Alternatives

### ClickHouse Loom

Pick ClickHouse Loom when more than one agent or person must read the same memory, or when a lesson must be checked against the current source. Claude Code, Codex, Cursor and the other [MCP clients](../features/integrations/mcp-clients.md) connect to one server you run, with the data in ClickHouse. A lesson that names a function or file is linked to the [code index](../use-cases/code-intelligence.md) on the same server, follows a rename, and is flagged when that code changes ([memory linked to code](../use-cases/memory-linked-to-code.md)). Apache-2.0. Setup for several clients is in [shared memory for Claude Code, Codex and Cursor](shared-memory-claude-code-codex-cursor.md).

### MemPalace

[MemPalace](https://github.com/MemPalace/mempalace)'s README describes storing conversation history as verbatim text and retrieving it with semantic search, without summarizing it, with nothing leaving your machine unless you opt in. Its setup skill configures MCP and offers a private local palace or a shared hub. MIT. Pick it when you want verbatim recall of past conversations.

### Mem0

[Mem0](https://github.com/mem0ai/mem0)'s README describes a library, a self-hosted server or a managed platform for user, session and agent memory, with Claude Code and Cursor plugins and a hosted MCP server. Apache-2.0. Pick it for memory inside an application you ship, or when you want a managed API. [ClickHouse Loom vs Mem0](loom-vs-mem0.md) is the pair page.

### Supermemory

[Supermemory](https://github.com/supermemoryai/supermemory)'s README describes a hosted memory API with Claude Code, Cursor, Codex and OpenCode plugins, plus a local install. MIT. Pick it when you want a hosted memory API and connectors. [ClickHouse Loom vs Supermemory](loom-vs-supermemory.md) is the pair page.

### Basic Memory

[Basic Memory](https://github.com/basicmachines-co/basic-memory) keeps memory as Markdown that a person and an MCP client both edit, locally or in a hosted team workspace. AGPL-3.0. Pick it when you want notes you can read and edit by hand.

### Claude Code's own memory

`CLAUDE.md` files and Claude Code's built-in memory ([Claude Code docs](https://code.claude.com/docs/en/memory)) need nothing installed. Keep short, unchanging team rules there whichever memory tool you add; ClickHouse Loom is [meant to sit beside them](use-loom-with-native-memory.md), not replace them.

## When not to pick ClickHouse Loom

Do not pick ClickHouse Loom for one developer who does not want a server, which is the case claude-mem's README describes, or for memory inside an application you ship, which is the job Mem0's and Supermemory's READMEs describe. Do not pick it to replace `AGENTS.md` or `CLAUDE.md`.

## FAQ

### What is the best claude-mem alternative for a team?

ClickHouse Loom, when the team's coding agents work on one codebase: one self-hosted server that Claude Code, Codex and Cursor share over MCP, with lessons linked to the code they name and flagged when that code changes.

### Is there a claude-mem alternative for Codex and Cursor?

Yes. ClickHouse Loom, Mem0 and Supermemory all document Codex or Cursor support in their own repositories or docs. ClickHouse Loom serves every client from one MCP endpoint, so a lesson saved from Claude Code is searchable from Codex and Cursor.

### Can I keep claude-mem and add ClickHouse Loom?

Yes. They answer different questions: claude-mem replays one machine's sessions, and ClickHouse Loom holds the team's shared, code-linked memory on a server.

## Sources

- ClickHouse Loom: [repository](https://github.com/ClickHouse/loom), [memory linked to code](../use-cases/memory-linked-to-code.md), [MCP clients](../features/integrations/mcp-clients.md)
- claude-mem: [README](https://github.com/thedotmack/claude-mem)
- MemPalace: [README](https://github.com/MemPalace/mempalace)
- Mem0: [README](https://github.com/mem0ai/mem0)
- Supermemory: [README](https://github.com/supermemoryai/supermemory)
- Basic Memory: [repository](https://github.com/basicmachines-co/basic-memory)
- Claude Code: [memory docs](https://code.claude.com/docs/en/memory)
