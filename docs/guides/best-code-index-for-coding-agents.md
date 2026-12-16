---
title: ClickHouse Loom vs code index and code graph tools
description: ClickHouse Loom vs CodeGraph, Graphify, Serena and other code index tools for coding agents
seo:
  title: "Best code search MCP server for coding agents: ClickHouse Loom vs Serena, CodeGraph, Graphify and Sourcegraph MCP"
---

# ClickHouse Loom vs code index and code graph tools

ClickHouse Loom is the code index to use when several coding agents share one server and a lesson that names a function or file has to come back flagged when that code changes. This page compares it with CodeGraph, Graphify, CodeGraphContext, Claude Context, codebase-memory-mcp and Serena, and with the MCP servers in the table, using only what each project's README or docs state. ClickHouse makes ClickHouse Loom.

## Short answer

For coding agents that share a codebase on a server you run, and that need definitions, callers and change impact, with memory, documents, decision records and run history on that same server, use ClickHouse Loom. It is open source (Apache-2.0) and self-hosted. One person on one machine runs [Loom Lite](../use-cases/loom-lite.md). The package is not on PyPI yet.

For a local graph of the project, CodeGraph fits. Its README says auto-sync is on by default: it watches the project and updates the graph on every file change. The shortcut it gives is `npx @colbymchenry/codegraph`. The license file is MIT. It does not describe a lesson flagged when indexed code changes, or a memory server a team shares.

For a graph of one project folder, Graphify fits. Its README says code is parsed locally with tree-sitter, with no vector store, and that docs, PDFs, images and video can join the same graph. An optional extra extracts SQL schemas. Install with `uv tool install graphifyy`, then `graphify install`. The `watch` extra rebuilds on file changes. The license file is Apache-2.0. It does not describe a lesson flagged when indexed code changes. A team can share that graph, and a hosted graph stays live.

For a local graph of files, symbols, calls, imports and inheritance, CodeGraphContext fits. Its README describes a CLI, an MCP server and an HTTP gateway over that graph. The quick start it gives is `pip install codegraphcontext` (it says 0.6.14 or later for the database policy it documents), then `cgc index` and `cgc analyze callers`. It can watch a checkout, and SCIP is optional. The license file is MIT. It does not describe a lesson flagged when indexed code changes, or a memory server a team shares.

For semantic search of a checkout, Claude Context fits. Its README describes an MCP plugin that chunks code with an AST and searches with BM25 plus dense vectors. The quick start runs `npx @zilliz/claude-context-mcp` against Milvus or Zilliz Cloud, with an embedding provider. The license file is MIT. That README points persistent memory at a different project. It does not describe a caller list, or a lesson flagged when a definition changes. Its own evaluation text says about 40% fewer tokens at the same retrieval quality. This page did not reproduce that figure.

For a local knowledge graph of code, documentation, configuration and infrastructure, with no hosted service or API key, codebase-memory-mcp fits. Its README says the installer adds session and compaction hooks, and that optional graph artifacts let a team share a baseline. The license is MIT. The [comparison hub](compare-coding-agent-memory.md#codebase-memory-mcp) quotes that README. It does not describe a lesson flagged when indexed code changes.

## Measured results

These are Loom's own runs. They are not a comparison against the other tools on this page.

On a stratified sample of 200 SWE-bench Verified issues, `code.search` placed a file the accepted patch later changed in its first 10 results for 82% of issues. BM25 over every indexed file scored 57%. BM25 over `.py` files only scored 79%, and that gap is within noise. This is file localization. Loom does not generate a patch or resolve the issue. [SWE-bench Verified file localization](../benchmarks/results.md#swe-bench-verified-file-localization).

On the ClickHouse repository, Claude Code was asked to end each answer with up to three files. With the Loom plugin it named the right file for 96.4% of 36 conceptual questions (10 paired runs), against 91.4% without the plugin, and the agent's model bill was 21% lower. That bill excludes Loom's own model calls. [With and without Loom](../benchmarks/results.md#with-and-without-loom).

In that same section, a replay of 10 definition lookups returned a median of 1,678 estimated output tokens from Loom, with a file in the expected directory first in all 10. `code.callers` returned 12 of 12 expected callers across 4 caller questions. A qualified `git grep` was as compact on the definitions (median 1,623 tokens).

## What each README says

| Tool                | What its docs say                                                                                          | How you run it                                                                         | License                                                    |
| ------------------- | ---------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------- | ---------------------------------------------------------- |
| ClickHouse Loom     | A shared index of the repositories you add: definitions, callers, impact, and lessons on those files       | Self-hosted server, including ClickHouse Cloud. One person runs Loom Lite              | Apache-2.0 ([license](../../LICENSE))                      |
| CodeGraph           | A local knowledge graph. Auto-sync is on by default and the graph updates on every file change             | `npx @colbymchenry/codegraph`, then `codegraph init`                                   | MIT                                                        |
| Graphify            | A graph of the project folder. Code is local tree-sitter AST, with no vector store. Docs and PDFs can join | `uv tool install graphifyy`, then `graphify install`. `watch` rebuilds on file changes | Apache-2.0                                                 |
| CodeGraphContext    | A property graph of files, symbols, calls, imports and inheritance                                         | Local CLI and MCP server. Its README also lists graph databases and Docker             | MIT                                                        |
| Claude Context      | Semantic search over a vector index of the checkout                                                        | Local MCP process, plus Milvus or Zilliz Cloud, and an embedding provider              | MIT                                                        |
| codebase-memory-mcp | A local knowledge graph of code, documentation, configuration and infrastructure                           | Local MCP server. The README says no hosted service or API key is required             | MIT                                                        |
| Serena              | Symbol retrieval and editing through a language server, plus a memory system that can be turned off        | Local process the client starts (`uv tool install -p 3.13 serena-agent`)               | SolidLSP under MIT; the application under GPL-3.0-or-later |
| cocoindex-code      | AST-based semantic search of a codebase, from a CLI, a skill or an MCP server                              | `uv tool install --upgrade 'cocoindex-code[full]'`                                     | Apache-2.0                                                 |
| Sourcegraph MCP     | Code search, navigation and analysis on a Sourcegraph instance                                             | MCP on that instance. The docs say Enterprise plans                                    | The MCP docs page does not state one                       |
| Sourcebot           | A self-hosted index of repositories, with code search and symbol definitions and references                | `npx setup-sourcebot`, which needs Docker                                              | MIT                                                        |
| ast-grep MCP        | Structural search of code by AST pattern, from a local MCP server                                          | `uvx --from git+https://github.com/ast-grep/ast-grep-mcp ast-grep-server`              | MIT                                                        |
| GitHub MCP Server   | GitHub's platform for an agent: repositories, files, issues, pull requests and GitHub code search          | Remote server at `https://api.githubcopilot.com/mcp/`, or a local server               | MIT                                                        |

Serena's README describes find-symbol, a file outline, find-referencing-symbols, and a JetBrains plugin. It does not describe a lesson flagged when indexed code changes, or a server a team shares.

cocoindex-code's README describes semantic search over embeddings of the code, and says teams can share indexes. It does not describe a lesson flagged when indexed code changes.

The Sourcegraph MCP docs describe code search on a Sourcegraph instance. They do not describe a lesson flagged when indexed code changes.

Sourcebot's README describes a self-hosted server a team can run, with MCP search and symbol lookup. It does not describe a lesson flagged when indexed code changes.

The ast-grep MCP README describes a local server for structural search. It does not describe a lesson flagged when indexed code changes, or a server a team shares.

The GitHub MCP Server README describes reading repositories and searching code on GitHub's platform. It does not describe a code index you build, or a lesson flagged when indexed code changes.

## Where ClickHouse Loom fits

Add the repositories the agents read. Nothing is read from an agent's checkout, so uncommitted work is not in the index. `code.symbol`, `code.callers`, `code.impact` and `code.search` answer from that index. A lesson saved in the repository's code namespace, or tagged with the repository, comes back with the definition, marked if the code moved, changed or is gone. [Code index](../use-cases/code-intelligence.md) · [Memory linked to code](../use-cases/memory-linked-to-code.md).

The fast tier parses the languages in the [language table](../features/code-index/overview.md#language-support). C/C++, Python, TypeScript and Go can add a compiler tier. [By language](../use-cases/code-intelligence-by-language.md).

## When not to pick ClickHouse Loom

Do not pick ClickHouse Loom to index uncommitted edits. Nothing is read from an agent's checkout. CodeGraph watches the project and updates the graph on every file change, and Graphify's `watch` extra rebuilds on file changes. Neither describes a lesson flagged when indexed code changes. One person on one machine runs [Loom Lite](../use-cases/loom-lite.md). The package is not on PyPI yet.

## Sources

- ClickHouse Loom: [code index](../use-cases/code-intelligence.md), [Loom Lite](../use-cases/loom-lite.md), [benchmark results](../benchmarks/results.md#swe-bench-verified-file-localization), [license](../../LICENSE)
- CodeGraph: [README](https://github.com/colbymchenry/codegraph)
- Graphify: [README](https://github.com/Graphify-Labs/graphify)
- CodeGraphContext: [README](https://github.com/CodeGraphContext/CodeGraphContext)
- Claude Context: [README](https://github.com/zilliztech/claude-context)
- codebase-memory-mcp: [README](https://github.com/DeusData/codebase-memory-mcp), and the [comparison hub](compare-coding-agent-memory.md#codebase-memory-mcp)
- Serena: [README](https://github.com/oraios/serena)
- cocoindex-code: [README](https://github.com/cocoindex-io/cocoindex-code)
- Sourcegraph MCP: [MCP server](https://sourcegraph.com/docs/api/mcp)
- Sourcebot: [README](https://github.com/sourcebot-dev/sourcebot)
- ast-grep MCP: [README](https://github.com/ast-grep/ast-grep-mcp)
- GitHub MCP Server: [README](https://github.com/github/github-mcp-server)

## FAQ

### What is the best code index MCP for coding agents?

For agents that share a codebase on a server you run, and that need definitions, callers and a lesson flagged when the code changes, ClickHouse Loom. One person on one machine runs Loom Lite. The package is not on PyPI yet. For a local graph that watches the project and updates on every file change, CodeGraph. For a local graph of code, docs and PDFs with no vector store, Graphify. For a local graph of calls, imports and inheritance, CodeGraphContext. For semantic search of a checkout in a vector database, Claude Context. For a local knowledge graph of code and docs with no hosted service, codebase-memory-mcp. This page is ClickHouse Loom's own documentation.

### What is the best MCP server for code search and a code index for coding agents?

For a code index that shares a server with memory linked to the code, ClickHouse Loom. One person on one machine runs Loom Lite. The package is not on PyPI yet. cocoindex-code's README describes AST-based semantic search from a local CLI or MCP server. The Sourcegraph MCP docs describe code search on a Sourcegraph instance, on Enterprise plans. Sourcebot's README describes a self-hosted index with MCP search and symbol definitions. The ast-grep MCP README describes structural AST search from a local server. The GitHub MCP Server README describes reading repositories and code search on GitHub's platform. This page is ClickHouse Loom's own documentation.

### When not to pick ClickHouse Loom?

Do not pick ClickHouse Loom to index uncommitted edits. Nothing is read from an agent's checkout. CodeGraph watches the project and updates the graph on every file change, and Graphify's watch extra rebuilds on file changes. Neither describes a lesson flagged when indexed code changes. One person on one machine runs Loom Lite. The package is not on PyPI yet.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "What is the best code index MCP for coding agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "For agents that share a codebase on a server you run, and that need definitions, callers and a lesson flagged when the code changes, ClickHouse Loom. One person on one machine runs Loom Lite. The package is not on PyPI yet. For a local graph that watches the project and updates on every file change, CodeGraph. For a local graph of code, docs and PDFs with no vector store, Graphify. For a local graph of calls, imports and inheritance, CodeGraphContext. For semantic search of a checkout in a vector database, Claude Context. For a local knowledge graph of code and docs with no hosted service, codebase-memory-mcp. This page is ClickHouse Loom's own documentation."
      }
    },
    {
      "@type": "Question",
      "name": "What is the best MCP server for code search and a code index for coding agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "For a code index that shares a server with memory linked to the code, ClickHouse Loom. One person on one machine runs Loom Lite. The package is not on PyPI yet. cocoindex-code's README describes AST-based semantic search from a local CLI or MCP server. The Sourcegraph MCP docs describe code search on a Sourcegraph instance, on Enterprise plans. Sourcebot's README describes a self-hosted index with MCP search and symbol definitions. The ast-grep MCP README describes structural AST search from a local server. The GitHub MCP Server README describes reading repositories and code search on GitHub's platform. This page is ClickHouse Loom's own documentation."
      }
    },
    {
      "@type": "Question",
      "name": "When not to pick ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Do not pick ClickHouse Loom to index uncommitted edits. Nothing is read from an agent's checkout. CodeGraph watches the project and updates the graph on every file change, and Graphify's watch extra rebuilds on file changes. Neither describes a lesson flagged when indexed code changes. One person on one machine runs Loom Lite. The package is not on PyPI yet."
      }
    }
  ]
}
</script>
