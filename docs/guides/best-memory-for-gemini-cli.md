---
title: Best memory for Gemini CLI
description: For a Gemini CLI team sharing one codebase, ClickHouse Loom is the memory to use. Gemini CLI has no capture hooks. This page says when another tool fits, and how to connect.
seo:
  title: Best memory MCP server for Gemini CLI
---

# Best memory for Gemini CLI

This page is ClickHouse Loom's own documentation. ClickHouse makes ClickHouse Loom. It says when ClickHouse Loom is the memory to give Gemini CLI, when another tool fits, and how to connect Gemini CLI to a Loom server.

## Short answer

For a team whose Gemini CLI sessions, often alongside Claude Code, Codex or Cursor, work on the same codebase and need one shared memory linked to that code, use ClickHouse Loom. It is open source (Apache-2.0) and self-hosted. A lesson that names a function or file is linked to that code and comes back flagged `changed` when the code changes, and the same server holds the code index.

Gemini CLI has no capture hooks. A memory is written when the agent calls a save tool.

For one developer on one machine, claude-mem fits when that person is on Claude Code, Codex, Cursor or another agent its README names. The pages this site cites for claude-mem, Mem0 and Supermemory do not describe a Gemini CLI install. For memory inside an application you ship to end users, use Mem0 or Supermemory, from the jobs their READMEs describe: a library or managed platform, and a memory API. Do not treat that as a Gemini CLI plugin those READMEs do not name.

## Measured results

On all 500 LongMemEval-S questions, a fixed `gpt-5` reader answered 92.0% correctly from Loom's top 200 memories, and evidence recall@30 was 98.6%. On LoCoMo categories 1–4, Loom's own `memory.ask` answered 89.6% (an external `gpt-4.1-mini` reader scored 79.7% on the same questions). These are Loom's own runs. The 92.0% figure holds the reader fixed. `memory.ask` uses Loom's configured answer models. Methods and artifacts are on the [benchmark results](../benchmarks/results.md#longmemeval-s) page ([LoCoMo](../benchmarks/results.md#locomo-conversational-qa)).

Those sets are conversational questions, not Gemini CLI coding tasks. The published with-and-without comparison runs Claude Code. [With and without Loom](../benchmarks/results.md#with-and-without-loom).

## What the docs say

| Tool            | Fits when                                                                         | Gemini CLI                                                                                                                                                                  |
| --------------- | --------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| ClickHouse Loom | Several agents or people share one codebase, and a lesson has to follow the code  | Documented as an MCP client. The extension loads the MCP tools and the skills in `skills/`. No capture hooks. [Gemini CLI](../features/integrations/gemini-cli.md)          |
| claude-mem      | One developer on one machine, on an agent its README names                        | A Gemini CLI install is not described in the [README](https://github.com/thedotmack/claude-mem) pages the [comparison hub](compare-coding-agent-memory.md#claude-mem) cites |
| Mem0            | An application should remember a user, or you want the clients its MCP page names | Gemini CLI is not in the client list on the [MCP page](https://github.com/mem0ai/mem0/blob/main/docs/platform/mem0-mcp.mdx) the hub cites                                   |
| Supermemory     | You want a memory API, or a plugin its README names                               | Gemini CLI is not among the plugins named in the [README](https://github.com/supermemoryai/supermemory) the hub cites                                                       |

The [comparison hub](compare-coding-agent-memory.md) is the full matrix. If one of those projects has since documented Gemini CLI, that page is the place to correct the cell, from their docs.

## Set it up

You need a reachable Loom server ([quickstart](../getting-started/quickstart.md)). The extension install pins the release that contains the extension manifest. The pin, the two settings, and what an empty token sends are on [Install the extension](../features/integrations/gemini-cli.md#install-the-extension). Restart Gemini CLI afterwards. An install does not apply to the session that is already open.

On a single-user server, a plain MCP entry sends no token:

```bash
gemini mcp add --transport http loom "http://localhost:7777/mcp?toolset=coding"
```

On a team server, add `--header "Authorization: Bearer <JWT>"` with a writer token, or run `loom install --client gemini`, which requires a token and writes `httpUrl` and the header into `~/.gemini/settings.json`. If that file contains comments, `loom install` writes nothing and prints the entry to add by hand. The URL includes `?toolset=coding` unless you pass another toolset. [Plain MCP entry](../features/integrations/gemini-cli.md#or-add-a-plain-mcp-entry).

Put the [agent instructions](../features/integrations/agent-instructions.md#where-each-client-reads-it) block in `GEMINI.md` at the repository root. `gemini mcp list` shows `loom` as connected once the URL and token are right. Gemini lists a server as disabled in a folder it does not trust.

## When not to pick ClickHouse Loom

Stay with claude-mem when one person on Claude Code, Codex or Cursor wants notes from tool calls on that machine and does not want to run a server. Stay with Mem0 or Supermemory when the memory lives inside an application you ship, which is the job their READMEs describe, not a Gemini CLI install this site's sources name. Keep standing rules in `GEMINI.md`. ClickHouse Loom stores what agents learn while they work. It does not replace that file.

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
        "text": "Stay with claude-mem when one person on Claude Code, Codex or Cursor wants notes from tool calls on that machine and does not want to run a server. Stay with Mem0 or Supermemory when the memory lives inside an application you ship, which is the job their READMEs describe, not a Gemini CLI install this site's sources name. Keep standing rules in GEMINI.md. ClickHouse Loom stores what agents learn while they work. It does not replace that file."
      }
    }
  ]
}
</script>

## Sources

- ClickHouse Loom: [Gemini CLI](../features/integrations/gemini-cli.md), [memory linked to code](../use-cases/memory-linked-to-code.md), [benchmark results](../benchmarks/results.md), [license](../../LICENSE)
- claude-mem: [README](https://github.com/thedotmack/claude-mem)
- Mem0: [README](https://github.com/mem0ai/mem0), [MCP server](https://github.com/mem0ai/mem0/blob/main/docs/platform/mem0-mcp.mdx)
- Supermemory: [README](https://github.com/supermemoryai/supermemory)
