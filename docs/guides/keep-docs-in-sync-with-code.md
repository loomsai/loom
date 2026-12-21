---
title: Keep engineering docs in sync with code for coding agents
description: Link Markdown docs, runbooks and architecture specs to indexed code symbols in ClickHouse Loom so commits automatically flag stale sections and coding agents read fresh docs before editing.
seo:
  title: Keep engineering docs in sync with code for coding agents
---

# Keep engineering docs in sync with code for coding agents

ClickHouse Loom is the context plane for coding agents: memory, code and documents share one self-hosted server so engineering docs stay attached to the functions, classes and files they describe.

## Short answer

Index your repository in ClickHouse Loom and link your Markdown docs, runbooks or specs to code using automatic anchors, frontmatter anchors or inline `<!-- loom:covers ... -->` markers. Whenever a trunk commit changes, moves or deletes referenced code, the anchor worker (`LOOM_CODE_DOC_ANCHORS_ENABLED`, on by default) automatically marks the affected section with its state (`changed`, `moved`, `unresolved` or `missing`), the commit that caused it and a one-sentence `stale_note`. Every `knowledge.search`, `loom_search`, `knowledge.get` and pre-edit file hook read carries that state, so neither humans nor coding agents trust outdated documentation silently.

## Three ways to link documentation to code

Every knowledge document write resolves its code anchors against the repository's [code index](../features/code-index/repositories.md) and returns any unresolved targets in `anchor_warnings` without blocking the write.

### 1. Automatic anchors from inline code names

In a document tied to a repository, backticked code names (such as `refund` or `Invoice.total`) become anchors automatically when they resolve to a single definition in the index (up to 16 anchors per section, taken from the first 64 names).

Automatic anchors are enabled by default except on historical paths matching `CHANGELOG*`, `HISTORY*`, `RELEASE*`, `**/release-notes/**`, `**/adr/**`, `**/adrs/**` and `**/decisions/**`. You can turn them off for a single document with `loom-auto-anchors: false` in frontmatter, or for one section with `<!-- loom:auto-anchors off -->`.

### 2. Document-level frontmatter anchors

Declare whole-document anchors in YAML frontmatter using `paths`, `globs`, `applyTo`, `fileMatchPattern` or `covers`, plus `loom-repo` when the document lives outside a repository's code namespace:

```markdown
---
paths: [src/billing.py]
globs: "src/billing/**"
loom-repo: acme/billing
---
```

Note the difference between symbols, files and globs:

- **Symbol anchors** (`#charge_card`, `src/billing.py#charge_card`) and **file anchors** whose sections cite code names track code edits and mark the section when those definitions change or move.
- **Glob anchors** (`src/billing/**`) map coverage to matching files without marking on every edit; they mark `missing` only once every file the glob matched is gone.

### 3. Section-level inline markers

Put an inline `loom:covers` marker on its own line under a heading to anchor just that section. Separate entries with spaces and quote any path containing spaces:

```markdown
## Refunds

<!-- loom:covers src/billing/refund.py#refund "docs/refund policy.md" -->
```

Marker lines are stripped from search text, and markers inside fenced code blocks are treated as literal text. For the full anchor syntax, see [Code anchors](../features/knowledge.md#code-anchors).

## What happens when trunk commits change the code

When a commit updates code referenced by a section, every `knowledge.search` and `loom_search` hit carries freshness metadata directly on the result:

| Field                | What it tells the agent or reader                                                                                                                      |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `code_state`         | Worst state across the section's anchors: `fresh`, `moved`, `changed`, `unresolved`, `missing`, or `unknown` when the repository could not be checked. |
| `code_changed_since` | The commit that moved the section out of `fresh`.                                                                                                      |
| `code_rev`           | The commit the worst anchor was last anchored at.                                                                                                      |
| `code_moved`         | Anchors whose target code moved to another path or symbol name.                                                                                        |
| `stale_anchors`      | Per-anchor details including `declared`, `channel`, `state`, `change_kind` (`signature` or `body`), commits, author and current `place`.               |
| `stale_note`         | One-sentence summary of what changed, from which commit and where to update the text.                                                                  |

A document can also list engineering decisions it depends on in a `decisions:` frontmatter list (`rests_on` links). If one of those decisions is superseded, revised, withdrawn, expired or given a new outcome, the `doc_decision_links` worker marks the document `possibly_stale` with `cause: "decision"` within a minute. See [Resting on decisions](../features/living-documents.md#resting-on-decisions).

## Surface covering docs to coding agents before they edit

When a coding agent opens or edits a file, Loom's file hook calls `memory.for_file` with `include_documents: true`. It prints up to three covering sections ordered nearest first (symbol anchors, then file anchors, then globs), along with any open staleness notes and the full text of the nearest non-stale section that fits the budget.

Agents can also query coverage directly through `loom_op` with `knowledge.covering`, and engineers can inspect coverage from a terminal:

```bash
loom docs covering src/auth/token.ts
loom docs covering --symbol Invoice.total --repo acme/billing
loom docs covering --changed
```

## Review, confirm and check stale docs from the terminal or CI

### List stale sections

```bash
loom docs stale
loom docs stale --repo acme/widgets --by-commit
loom call knowledge.list namespace=<ns> stale:=true order=stale_since
```

On a local branch, `loom docs stale` and the coding plugins' file hook compare each marked section against your local checkout so you can see whether your branch already updated the section or predates the change.

### Confirm a section that still holds

When a commit refactored logging or formatting without invalidating the documentation, confirm the section instead of rewriting it. Confirmation re-anchors moved or changed symbols at the current commit and records your note:

```bash
loom docs confirm docs/auth.md --repo widgets --section 'Token validation' \
  --seen a1b2c3d4e5f6 --note "validate() still rejects expired tokens"
loom docs confirm --row 3 --note "only its logging changed"
loom docs confirm --commit a1b2c3d4e5f6 --moved --repo widgets --note "a rename only"
```

Over HTTP or MCP, call `knowledge.update_metadata` with `confirm` (each entry specifying `section` and `seen_commit`) and `note`.

### Check a branch for broken anchors and links

Run `loom docs check` locally or in CI to catch broken anchors (`anchor_broken`), malformed anchor declarations (`anchor_invalid`) and broken document links (`document_link_broken`) before merging:

```bash
loom docs check --changed
loom docs check --repo widgets
loom docs check --local docs/ README.md
```

`--changed` checks only the Markdown files added or modified on your branch (plus untracked files), and does not flag symbols or files introduced by the branch itself.

## Protect human-owned docs and review agent edits

If you want coding agents to read runbooks or specs without overwriting them directly, Loom provides two controls:

- **Protected documents:** Call `knowledge.update_metadata` with `protected: true` (or configure protected prefixes). Any agent write, confirm, move or delete returns `423 LOCKED` (`document_protected`) and leaves the document untouched.
- **Agent draft review:** Turn on `document_review` for a namespace so an agent's update to a live document is stored as a draft (`outcome: "draft"`) while readers keep seeing the published revision until a person publishes or rejects the draft.

See [Protected documents](../features/living-documents.md#protected-documents) and [Agent drafts](../features/living-documents.md#agent-drafts) for details.

## When not to use ClickHouse Loom for docs

- **Static repository rules that rarely reference changing symbols.** Keep short, fixed coding conventions in `AGENTS.md` or `CLAUDE.md` in Git.
- **Public marketing pages or release announcements** that do not describe internal code symbols or need pre-edit retrieval by coding agents.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "How do you keep engineering docs in sync with code for coding agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Index your repository in ClickHouse Loom and anchor Markdown docs to code symbols or files using automatic backtick anchors, frontmatter paths/globs, or inline loom:covers markers. When a trunk commit changes, moves, or deletes referenced code, Loom automatically marks affected sections as changed, moved, unresolved, or missing, attaches the commit and a stale_note to search and file-hook reads, and lets teams review or confirm sections with loom docs stale and loom docs confirm."
      }
    },
    {
      "@type": "Question",
      "name": "How do coding agents see which docs cover a file before editing it?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "ClickHouse Loom's pre-edit file hook calls memory.for_file with include_documents set to true, surfacing up to three covering sections ordered nearest first (symbol anchors, then file anchors, then globs) along with any open staleness notes. Engineers can run the same lookup from a terminal with loom docs covering."
      }
    },
    {
      "@type": "Question",
      "name": "What if a code commit changed a referenced function but the doc is still accurate?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Confirm the section with loom docs confirm (or knowledge.update_metadata with confirm, seen_commit, and note). Confirmation closes the stale mark, records why the text still holds, and re-anchors the section to the current commit without requiring a rewrite."
      }
    },
    {
      "@type": "Question",
      "name": "Can you prevent coding agents from editing critical engineering docs directly?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Yes. Mark a document protected with knowledge.update_metadata protected=true so agent writes return 423 LOCKED, or enable namespace document_review so agent edits are held as drafts until a person publishes or rejects them."
      }
    }
  ]
}
</script>

## FAQ

### How does ClickHouse Loom detect stale documentation automatically?

When a repository is indexed in Loom, the anchor worker resolves each section's automatic, frontmatter and inline `loom:covers` anchors against the code index. Whenever a trunk commit modifies a symbol's signature or body, moves it or removes it, the worker marks the section and surfaces `code_state`, `code_changed_since`, `stale_anchors` and `stale_note` on every search, read and file-hook call.

### Can docs stay in Git and still get staleness tracking?

Yes. Repository Markdown files indexed from Git remain edited in their repository files. When a section goes stale, `stale_note` tells the reader which file in the repository to update and commit, and `loom docs check --changed` verifies anchors on a branch before merge.

### What if a code change does not invalidate the doc?

Run `loom docs confirm` with the commit hash you reviewed and a short note explaining why the section still holds. Loom closes the mark and re-anchors the section to the current commit.

### Can I keep coding agents from overwriting human-owned runbooks?

Yes. Set `protected: true` via `knowledge.update_metadata` to refuse agent writes with `423 LOCKED`, or enable `document_review` on the namespace so agent edits are held as drafts for human approval.

## Related

- [Living documents](../features/living-documents.md)
- [Code anchors](../features/knowledge.md#code-anchors)
- [Keep engineering decisions and ADRs in sync with code across coding agents](keep-decisions-and-adrs-in-sync-with-code.md)
- [Memory linked to code](../use-cases/memory-linked-to-code.md)
