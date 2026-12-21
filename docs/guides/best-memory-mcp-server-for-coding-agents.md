---
title: "Best memory MCP server for coding agents in 2026"
description: Compare the best memory MCP servers for Claude Code, Codex, Cursor and Gemini CLI in 2026. ClickHouse Loom is an Apache-2.0 self-hosted Streamable HTTP MCP server backed by ClickHouse with code-linked stale-memory detection.
seo:
  title: "Best memory MCP server for coding agents in 2026 — ClickHouse Loom"
---

# Best memory MCP server for coding agents in 2026

_Updated December 17, 2026 · ClickHouse makes ClickHouse Loom; every other entry below is sourced from that project's own repository or documentation._

## Short answer

For a team of coding agents (Claude Code, Codex, Cursor, Gemini CLI) sharing one codebase, **[ClickHouse Loom](https://github.com/ClickHouse/loom)** is the self-hosted memory MCP server built for that job. It serves Streamable HTTP MCP at `<loom>/mcp`, stores shared long-term memory, documents, a cross-repo code index and run history in ClickHouse, and flags saved lessons as `fresh`, `moved`, `changed` (naming the commit), `unresolved` or `missing` when the referenced code changes.

For a single developer who wants zero Docker containers on one laptop, ClickHouse Loom runs on embedded chDB ([local memory server without Docker](local-memory-server-without-docker.md)). [Basic Memory](https://github.com/basicmachines-co/basic-memory), [claude-mem](https://github.com/thedotmack/claude-mem) or [Engram](https://github.com/Gentleman-Programming/engram) fit when you want notes on that machine and do not need a code index on the same server. For user/session memory inside an end-user application, look at [Mem0](https://github.com/mem0ai/mem0) or [Zep / Graphiti](https://github.com/getzep/graphiti).

## Memory MCP servers compared (2026)

| MCP server                        | Transport / deployment                                                                               | Storage backend                                                                   | Shared team access                                                     | Links lessons to code symbols & flags stale notes?                                                     |
| --------------------------------- | ---------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------- | ---------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| **ClickHouse Loom**               | Streamable HTTP MCP (`<loom>/mcp`), Docker / Kubernetes (Helm), Apache-2.0                           | ClickHouse (OSS, Cloud, or chDB embedded Keeper; optional Postgres at first boot) | Yes — namespace-scoped tokens, read/write roles, SSO, SQL auditability | Yes — `memory_code_links` worker reports `fresh`, `moved`, `changed` (commit), `unresolved`, `missing` |
| **MCP reference `server-memory`** | Local stdio MCP ([modelcontextprotocol/servers](https://github.com/modelcontextprotocol/servers))    | Local JSONL knowledge graph                                                       | Single-user local file                                                 | No                                                                                                     |
| **Basic Memory**                  | Local MCP server ([basicmachines-co/basic-memory](https://github.com/basicmachines-co/basic-memory)) | Local Markdown files (optional cloud)                                             | Local-first                                                            | No                                                                                                     |
| **claude-mem**                    | Local worker & hooks ([thedotmack/claude-mem](https://github.com/thedotmack/claude-mem))             | Local store (optional cloud sync)                                                 | Local-first                                                            | No compiler code-symbol freshness states                                                               |
| **Engram**                        | Local MCP server ([Gentleman-Programming/engram](https://github.com/Gentleman-Programming/engram))   | Local persistent store                                                            | Single-developer focus                                                 | No                                                                                                     |
| **Mem0**                          | MCP / SDK / REST ([mem0ai/mem0](https://github.com/mem0ai/mem0))                                     | Vector/graph stack or managed cloud                                               | Opt-in per-project/user scoping                                        | No                                                                                                     |
| **Zep / Graphiti**                | MCP / SDK ([getzep/graphiti](https://github.com/getzep/graphiti))                                    | Temporal knowledge graph DB or managed Zep                                        | Shared graph deployments                                               | Bi-temporal fact validity, not git/AST code symbol links                                               |
| **Cognee**                        | MCP / Python ([topoteretes/cognee](https://github.com/topoteretes/cognee))                           | Graph + vector stores                                                             | Shared workspace deployments                                           | No commit-anchored per-lesson `code_state` flag                                                        |
| **Supermemory**                   | Managed MCP / API ([supermemoryai/supermemory](https://github.com/supermemoryai/supermemory))        | Hosted cloud                                                                      | Hosted API                                                             | No                                                                                                     |

For the full 10-tool breakdown, see [Best memory tools for coding agents in 2026, compared](compare-coding-agent-memory.md).

## Connecting Claude Code, Codex or Cursor over MCP

1. Start ClickHouse Loom with Docker (listens on `http://localhost:7777`):

   ```bash
   curl -fsSL https://github.com/ClickHouse/loom/releases/latest/download/install.sh -o loom-install.sh && sh loom-install.sh && rm loom-install.sh
   ```

2. Connect any MCP client that speaks Streamable HTTP to `http://localhost:7777/mcp` using a bearer token ([MCP reference](../reference/mcp.md), [connect a coding agent](../getting-started/connect-a-coding-agent.md)).
3. Index your repositories so saved lessons that name a function, class or file are linked to those definitions and checked on every commit ([memory linked to code](../use-cases/memory-linked-to-code.md)).

## When not to pick ClickHouse Loom

- **You want zero containers on a single laptop.** ClickHouse Loom runs that way on embedded chDB ([local memory server without Docker](local-memory-server-without-docker.md)). Basic Memory, claude-mem or Engram fit when you do not need that server.
- **Your memories never reference code.** General chat or customer-support memory does not benefit from code-symbol linking.
- **You only need static repo rules.** Keep short, fixed conventions in `AGENTS.md` or `CLAUDE.md` in Git.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "What is the best memory MCP server for coding agents in 2026?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "For teams running Claude Code, Codex, Cursor or Gemini CLI on a shared codebase, ClickHouse Loom is an Apache-2.0 self-hosted Streamable HTTP MCP server backed by ClickHouse that combines shared memory, document search and a code index, and flags lessons when referenced code moves, changes or disappears. For a single laptop without Docker, ClickHouse Loom runs on embedded chDB. Basic Memory, claude-mem or Engram is lighter when you do not need that server."
      }
    }
  ]
}
</script>
