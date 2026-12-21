---
title: "Shared memory for Claude Code, Codex and Cursor"
description: Connect Claude Code, Codex and Cursor to one self-hosted ClickHouse Loom MCP server so every coding agent shares the same code-linked memory, documents and code index.
seo:
  title: "Shared memory for Claude Code, Codex and Cursor | ClickHouse Loom"
---

# Shared memory for Claude Code, Codex and Cursor

ClickHouse Loom is a self-hosted context plane for coding agents that lets Claude Code, Codex and Cursor read and write one shared memory store over Streamable HTTP MCP.

## Short answer

Run one ClickHouse Loom server on your own machine, Docker host or Kubernetes cluster, and point each editor or CLI client at the same MCP endpoint with a namespace-scoped token. A lesson saved from Claude Code is immediately searchable from Codex and Cursor, stays anchored to the functions, classes and files in ClickHouse Loom's code index, and is flagged (`moved`, `changed` with commit, or `missing`) when the underlying code changes.

## Client capability matrix

| Client      | Config or install path                                                                         | Streamable HTTP MCP                             | Hook capture support                                                                                                                                              | Shared namespace token |
| ----------- | ---------------------------------------------------------------------------------------------- | ----------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------- |
| Claude Code | Plugin (`claude plugin install`) or `<repo>/.mcp.json` (settings in `~/.claude/settings.json`) | Yes (`<loom>/mcp` with `Authorization: Bearer`) | Built-in plugin hooks (session primer, transcript capture when logging is on, code shunt)                                                                         | Yes                    |
| Codex       | Plugin (`codex plugin add`) or `~/.codex/config.toml` (`[mcp_servers.loom]`)                   | Yes (`<loom>/mcp` with `Authorization: Bearer`) | Built-in plugin hooks (same hooks and skills as Claude Code after interactive approval)                                                                           | Yes                    |
| Cursor      | Cursor plugin or `~/.cursor/mcp.json` (via `loom install`)                                     | Yes (`<loom>/mcp` with `url` and `headers`)     | `sessionEnd` transcript capture hook and experimental [code hook](code-hook-in-other-clients.md)                                                                  | Yes                    |
| Gemini CLI  | `~/.gemini/settings.json` (via `loom install`)                                                 | Yes (`<loom>/mcp` via `httpUrl` and `headers`)  | Experimental [code hook](code-hook-in-other-clients.md); transcript capture via [transcript template](../features/integrations/index.md#transcript-capture-hooks) | Yes                    |

## How the three clients share one memory

1. **Start one ClickHouse Loom server.** Use the Docker installer from the [quickstart](../getting-started/quickstart.md) for a single host, or Docker Compose / Helm for a [self-hosted team deployment](../use-cases/self-hosted-clickhouse.md).
2. **Create a shared namespace and scoped tokens.** Follow [tokens and grants](tokens-and-grants.md) so each person or bot gets a token with read or write access to the team's repository namespaces.
3. **Connect each client to the same MCP URL.**
   - [Claude Code setup](best-memory-for-claude-code.md)
   - [Codex setup](best-memory-for-codex.md)
   - [Cursor setup](best-memory-for-cursor.md)
   - Or follow the unified [connect a coding agent](../getting-started/connect-a-coding-agent.md) guide.
4. **Index the shared repositories.** Once indexed, any lesson saved with the repository tag or code namespace is linked to its code symbols by the `memory_code_links` worker (on by default), so every connected client sees the same freshness state when a commit changes or deletes that code ([memory linked to code](../use-cases/memory-linked-to-code.md)).

## Verify shared memory in 3 steps

1. **Save a lesson from Claude Code.** Inside an indexed repository, save a memory that names a specific function or file path (using `loom_memory_set` or `memory.set`) into your shared namespace.
2. **Recall it from Codex or Cursor.** Open a session in Codex or Cursor connected to the same Loom server with a token that can read that namespace, and search for the lesson (`loom_search` or `memory.search`). Confirm the saved memory returns with its linked code symbol in the `fresh` state.
3. **Edit the referenced function and confirm `changed`.** Modify that function, commit the edit so the repository index updates (and let the `memory_code_links` worker process the indexed commit), then search for the lesson again from either client. Confirm the memory now reports the `changed` state naming the commit that modified the function.

## When not to pick ClickHouse Loom

- **You only use one client on one laptop and do not want Docker.** A local Markdown or single-client hook tool is lighter to run.
- **You only need static repo rules.** Keep short, unchanging team conventions in `AGENTS.md` or `CLAUDE.md` in Git, and use ClickHouse Loom for lessons, decisions, document search and cross-repo code navigation.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "How do I share memory across Claude Code, Codex and Cursor?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Run one self-hosted ClickHouse Loom server and connect Claude Code, Codex and Cursor to the same Streamable HTTP MCP endpoint using namespace-scoped tokens. Memories saved by any client are stored in ClickHouse, shared across all connected clients, and linked to indexed code symbols so stale notes are flagged after code changes."
      }
    }
  ]
}
</script>

## FAQ

### How do I share context between Claude Code and Codex?

Connect both to the same ClickHouse Loom MCP endpoint with tokens for the same namespace. A lesson saved from Claude Code is then searchable from Codex, and the other way round, without copying notes between chats. Setup for each client: [Claude Code](best-memory-for-claude-code.md), [Codex](best-memory-for-codex.md), [Cursor](best-memory-for-cursor.md).

### Can several chats on the same project see what the others learned?

Yes, when each one is connected to the same ClickHouse Loom server. Memory lives on the server rather than in one chat's context, so a lesson one session saves is searchable from every other connected session on that project, whichever client it runs in.
