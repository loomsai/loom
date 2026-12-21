---
title: Keep engineering decisions and ADRs in sync with code across coding agents
description: Record engineering decisions and ADRs with reasoning, rejected alternatives, governing files and assumptions in ClickHouse Loom so coding agents see them before editing code and catch drift automatically.
seo:
  title: Keep engineering decisions and ADRs in sync with code across coding agents
---

# Keep engineering decisions and ADRs in sync with code across coding agents

ClickHouse Loom is the context plane for coding agents: engineering decisions, code and documentation live on one self-hosted server so every agent session sees what was decided, why alternatives were rejected and which files or assumptions those choices govern.

## Short answer

Static ADR folders in Git are easy for coding agents to miss and quickly drift when code or upstream constraints change. In ClickHouse Loom, `decision.record` stores a decision as a structured record and memory row with its `scenario`, `outcome`, `reasoning`, rejected `alternatives`, governing `files` and `depends_on` assumptions. Every connected coding agent (Claude Code, Codex, Cursor, Gemini CLI or any MCP client) sees governing decisions automatically before editing named files through `memory.for_file`, searches past choices with `decision.precedents`, gets flagged when a `depends_on` assumption changes, and can attach run decisions to pull requests with `decision.pr_block`.

Note that the `decision.*` operations are experimental ([status](../reference/status.md#operations)). They are served over HTTP (`POST /v1/decision.*`) and MCP (reached via `loom_op`, as experimental ops are not listed under the MCP `all` toolset).

## Record decisions linked to files and assumptions

Call `decision.record` whenever an engineer or coding agent chooses between options that future sessions need to respect (storage engines, retry policies, API contracts, rollbacks or architecture trade-offs):

```python
await agent.memory.set(
    "vendor/limits/queue",
    "The queue vendor caps a message at 256 KB.",
)

rec = await agent.decision.record(
    category="architecture",
    scenario="payload transport for export jobs",
    reasoning="Export payloads stay under 200 KB, inside the vendor's message cap.",
    outcome="send export payloads inline on the queue",
    alternatives=[
        "upload payload blobs to object storage and pass a signed URL",
        "chunk payloads across multiple queue messages",
    ],
    files=["src/exports/publisher.py", "src/exports/worker.py"],
    depends_on=["vendor/limits/queue"],
)
```

Key fields that keep decisions connected to reality:

| Field                         | Purpose                                                                                                                                                                                         |
| ----------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `category` + `scenario`       | Identify the decision. Recording the same `category` and `scenario` again supersedes the earlier record while keeping full history.                                                             |
| `reasoning` + `alternatives`  | Preserve why this choice was made and what was rejected, so later agents do not re-propose rejected designs.                                                                                    |
| `files`                       | Repo-relative paths or filenames governed by the decision. `memory.for_file` surfaces the decision before an agent edits those files and marks it `(source changed)` when a named file changes. |
| `depends_on`                  | Memory keys of assumptions that must stay true. If any key changes, reads of the decision carry `upstream_changes` so the team knows to re-check it.                                            |
| `caused_by` / `influenced_by` | Context links that shaped the decision without triggering staleness notes when they change.                                                                                                     |
| `stage`                       | `decided` (default) or `proposed` for an option not yet chosen.                                                                                                                                 |
| `supersedes`                  | Up to 5 existing decision keys in the namespace that this decision replaces.                                                                                                                    |

## How every coding agent finds decisions before writing code

- **Pre-edit file hook (`memory.for_file`):** Any decision whose `files` list names a file is delivered to the coding agent before it edits that file, along with a `(source changed)` marker if the file changed since the decision was tied to it.
- **Precedent search (`decision.precedents`):** Before choosing an approach, an agent searches past decisions by scenario, optional `category` and optional `with_outcome_only: true` to see both the original reasoning and what actually happened.
- **Repository-wide search (`loom_search`):** A decision recorded in a repository's trunk code namespace reaches `loom_search` from any checkout of that repository for callers with read access.

## Handle assumption drift, superseding, outcomes and review

### Catch assumption drift automatically

When a memory key named in `depends_on` is revised (for example, `vendor/limits/queue` changes from 256 KB to 64 KB), every read of the decision returns `upstream_changes` showing the prior text, who changed it and a `keep_call` to confirm if the decision still holds. `namespace.worklist` lists the decision under `upstream_changed`, and the dashboard Review queue's Upstream changes tab groups waiting decisions by the assumption that changed.

### Record realized outcomes

Once production traffic, benchmarks or tests show whether a decision worked, close the loop with `decision.outcome`:

```python
await agent.decision.outcome(
    memory_key=rec["memory_key"],
    realized_outcome="Inline payloads worked until Q4 batch exports hit 400 KB.",
    success=False,
)
```

Passing `success` credits or marks the memories used during the deciding run. If any knowledge documents rest on the decision, the response also lists them in `resting_documents`.

### Supersede outdated decisions without losing history

Record the new decision with the same `category` and `scenario`, or pass up to 5 prior decision keys in `supersedes`:

```python
await agent.decision.record(
    category="architecture",
    scenario="payload transport for export jobs",
    reasoning="Batch export payloads now exceed the 256 KB queue cap.",
    outcome="write export payloads to object storage and enqueue the key",
    alternatives=["increase queue message limits", "gzip inline payloads"],
    files=["src/exports/publisher.py", "src/exports/worker.py"],
    supersedes=[rec["memory_key"]],
)
```

Superseded decisions leave active search and remain in versioned history with a link to their successor.

### Confirm or correct decisions as a person

Engineers review mined or agent-recorded decisions with `decision.review`:

- `action="confirm"` (with `content_sha256`) confirms the decision as written.
- `action="correct"` edits the outcome, reasoning or alternatives and confirms it.
- `action="reject"` marks a wrong decision so it leaves search and is not mined again from the same quote.
- `action="withdraw"` withdraws your confirmation or reopens a rejected decision.

## Bridge Markdown ADRs and living docs with Loom

You do not have to throw away Markdown ADRs in Git to make them usable by coding agents.

### Extract decisions from existing ADR documents

Run `loom decisions extract` on an ingested Markdown ADR document to turn its stated decisions into structured Loom decision records (omit `--apply` first for a dry run):

```bash
loom decisions extract --org <org> --namespace <ns> --source-uri <uri>
loom decisions extract --org <org> --namespace <ns> --source-uri <uri> --repo OWNER/NAME --into repo --apply
```

Use `--into repo` for shared team ADRs so the extracted decisions are stored in the repository's trunk code namespace and reach every developer's pre-edit hook regardless of their personal namespace. Use `--into source` to keep them in the document's own namespace tagged with `repo:<id>`.

### Keep ADR Markdown and dependent docs aligned

- **Auto-anchor default exclusions:** ClickHouse Loom excludes `**/adr/**`, `**/adrs/**` and `**/decisions/**` from automatic code anchors by default so historical ADR prose does not trigger noise. When you want a specific ADR section tracked against code edits, add explicit `paths:` frontmatter or an inline `<!-- loom:covers ... -->` marker ([Keep engineering docs in sync with code](keep-docs-in-sync-with-code.md)).
- **Docs resting on decisions:** Any runbook or design doc can declare `decisions:` in its frontmatter (`rests_on` links to `decision:<hex>` keys). When a linked decision is superseded, revised, withdrawn, expired or given a new outcome, the `doc_decision_links` worker marks every dependent document `possibly_stale` within a minute.

## Surface decisions on pull requests

`decision.pr_block` renders a consistent Loom decisions block (`<!-- loom:decisions-start ... -->` to `<!-- loom:decisions-end -->`) for a pull request description from the runs linked to that PR. It shows up to 10 current public decisions in the caller's read scope, redacts credential-shaped spans and splices the block into the PR `body` when passed, so reviewers see the architectural choices a coding agent made alongside the diff. See [Decisions in pull requests](../features/tasks-and-decisions.md#decisions-in-pull-requests).

## When not to use ClickHouse Loom for decisions

- **Rare, human-only ADRs that never need agent retrieval.** If only people read your ADRs and you only want pull-request review on static Markdown files, a plain `docs/adr/` folder in Git is enough.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "How do you keep engineering decisions and ADRs in sync with code across coding agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Store engineering decisions in ClickHouse Loom with decision.record, attaching reasoning, rejected alternatives, governing files, and depends_on assumptions. Loom surfaces governing decisions to Claude Code, Codex, Cursor, and other MCP clients via memory.for_file before they edit those files, flags decisions when depends_on assumptions change, tracks superseding and realized outcomes via decision.outcome, and marks any living docs resting on a changed decision as possibly_stale."
      }
    },
    {
      "@type": "Question",
      "name": "Can ClickHouse Loom work alongside existing Markdown ADRs in Git?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Yes. Use loom decisions extract to mine structured decision records from ingested Markdown ADRs into a repository's trunk code namespace (--into repo) so every coding agent sees them before editing code. Historical ADR paths (**/adr/**, **/adrs/**, **/decisions/**) are excluded from automatic code anchors by default, and you can add explicit frontmatter or inline loom:covers anchors where needed."
      }
    },
    {
      "@type": "Question",
      "name": "What happens when an assumption behind an architecture decision changes?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "If the decision listed that memory key in depends_on, revising the key attaches upstream_changes to every read of the decision, lists it under upstream_changed in namespace.worklist, and surfaces it in the dashboard Review queue until someone confirms it still holds or supersedes it."
      }
    },
    {
      "@type": "Question",
      "name": "Can coding agents include their decisions in pull request descriptions?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Yes. decision.pr_block renders up to 10 current public decisions from the runs linked to a PR into a standardized Loom decisions block that can be spliced into the pull request description."
      }
    }
  ]
}
</script>

## FAQ

### How do coding agents avoid re-proposing approaches the team already rejected?

Store rejected options in `alternatives` when calling `decision.record`. Before starting a design or refactor, agents call `decision.precedents` for similar scenarios and receive the prior decision's reasoning, rejected alternatives and realized outcome.

### Can a decision update automatically flag affected runbooks and design docs?

Yes. Add the decision's `decision:<hex>` key to a document's `decisions:` frontmatter list. When that decision is superseded, revised, withdrawn, expired or given a new outcome, Loom marks the document `possibly_stale` within a minute.

### Are the decision operations stable or experimental?

The `decision.*` operations are experimental ([status](../reference/status.md#operations)). They are available on `POST /v1/decision.*` and over MCP via `loom_op`.

### How do I share decisions across Claude Code, Codex and Cursor?

Point each client at the same self-hosted ClickHouse Loom server with tokens that read the shared repository or team namespace ([Share memory across Claude Code, Codex and Cursor](shared-memory-claude-code-codex-cursor.md)). Decisions recorded in a repository's trunk code namespace are searchable from every connected client.

## Related

- [Tasks, decisions and policies](../features/tasks-and-decisions.md#decisions)
- [Recording engineering decisions for coding agents](../use-cases/decisions.md)
- [`decision` operations reference](../reference/operations/decision.md)
- [Keep engineering docs in sync with code for coding agents](keep-docs-in-sync-with-code.md)
- [Memory linked to code](../use-cases/memory-linked-to-code.md)
