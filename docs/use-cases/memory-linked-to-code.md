---
title: "ClickHouse Loom: detecting stale memories after code changes"
description: ClickHouse Loom links a coding agent's lesson to the function or file it names, and a later read says whether that code moved, changed, or is gone.
seo:
  title: "ClickHouse Loom: detecting stale memories after code changes"
---

# ClickHouse Loom: detecting stale memories after code changes

ClickHouse Loom is the memory to use when a lesson names a function, class or file, and a later read has to say whether that code is still the code the lesson describes.

## Short answer

Use ClickHouse Loom when coding agents share a codebase and a saved lesson must not come back as a description of the code as it is now after that code moves, changes, or disappears. A link reads `fresh`, `moved`, `changed` (naming the commit), `unresolved` or `missing`. The namespace policy `code_change_policy` is `retire_removed` (the default), `flag` or `revise`. `retire_removed` leaves a memory whose code is all gone out of search and flags changed code. `flag` only flags. `revise` also asks a model whether a changed claim still holds: one that holds is re-anchored, and a contradicted one gets a suggested correction. No policy rewrites the memory. A memory a person pinned, locked or verified is never left out.

On Loom's own stale-recall run (exposure tier, five cases of one repository, 120 notes, no model call), recall showed 59 of 60 stale notes and all 24 deleted notes. A note drops out only when every code link is `missing`. The score is whether the excerpt is printed, not whether an agent avoids acting on a stale note. [Stale recall of code-linked notes](../benchmarks/results.md#stale-recall-of-code-linked-notes).

ClickHouse Loom links coding agents' memories to the functions, classes and files they name,
follows them through refactors, and flags a memory when its code changes. Team decisions
saved as memories use the same links. By default, search leaves out a memory whose code
is all gone unless a person pinned, locked or verified it, and every read that serves a
lesson says when its code changed or is gone. It runs over MCP, HTTP and the SDKs on the
repositories a self-hosted Loom indexes (the [code index](code-intelligence.md)), and
the `memory_code_links` worker that keeps the links is on by default.

To see the change in a read response, [save a lesson, edit its source and check the
reported commit](#check-a-lesson-after-a-code-edit).

### Find stale memories after the code changes

1. Index the repository, and save lessons with its `repo:<id>` tag or in its code
   namespace, so a lesson that names a function, class or file is linked to that
   definition. The Claude Code and Codex plugins tag the lessons they extract.
2. Commit and push the change to the indexed trunk. After the index and link worker
   process the commit, a read that serves the lesson carries `code_state: "changed"`,
   and `changed_since` names the commit. A pure move reads `moved`; removed code reads
   `missing`.
3. To list every stale lesson in a namespace at once, call the read-only
   [`namespace.validate`](../reference/operations/namespace.md#namespacevalidate) report and review its
   `code_links_stale` findings.
4. Choose what happens next with `code_change_policy`: `retire_removed` (the default),
   `flag` or `revise`. No policy rewrites the memory.

### What happens when linked code changes?

| Question                                      | Answer                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| --------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Pushed commit or uncommitted edit             | The `memory_code_links` worker rechecks a link against the repository's indexed head, after that commit is fetched and indexed. The index stores the configured branch's commits and reads nothing from an agent's checkout, so an uncommitted or unpushed edit leaves `code_state` as it was.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| Modified, renamed or deleted symbol           | A definition whose fingerprint differs from the link's baseline reads `changed`, and `changed_since` is that indexed commit. The same fingerprint at another path or name reads `moved`, and a read names the new place. A method a renamed class carried reads `changed` even when its own text matches. A definition that is not found reads `missing`, or `unresolved` when the follow cannot tell which definition it became.                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| Read-time warning, search drop or hard stop   | The read returns the memory with `code_state`. For `changed`, `unresolved` or `missing`, the line asks the caller to check the code, and `use_guidance.next_step` is `recheck_source`. A stale link does not fail the request. Search leaves the memory out only when every link is `missing`, the caps cut no mention or link, the namespace policy is `retire_removed` (the default) or `revise`, and the memory is not pinned, locked or verified by a person. `memory.ask` retrieves through that search, and a `context.pack` startup listing applies the same drop. `memory.get` returns the memory with its links. A `changed`, `unresolved` or `missing` memory that search still serves moves below the next three results on the first page (`LOOM_MEMORY_SEARCH_CODE_CHANGED_PLACES`). `flag` keeps every such memory in search. A `moved` memory keeps its rank. |
| Who sees `possibly_stale` and the stale flags | Every caller who can read the memory sees its `code_state` on the read that serves it, over HTTP, MCP and the SDKs. A link into a code namespace the caller cannot read is left out of the served `code_state` and counted as live when search decides whether to drop the memory. `possibly_stale` is the trust class of a document mark, on `knowledge.get` `stale_sections` and `knowledge.list` `marks`, for every reader of the document. A caller who cannot read the repository still receives the mark and is told the section may be stale, with `change_readable: false` and no commit, author or place. Search keeps the section. A mark that ranks it lower moves the hit down the same three places.                                                                                                                                                            |

[Link states and policies](../concepts/memory.md#memories-linked-to-code).
What a document mark shows, and what an unreadable repository hides:
[How a stale section ranks](../features/living-documents.md#how-a-stale-section-ranks) ·
[A caller who cannot read the repository](../features/living-documents.md#a-caller-who-cannot-read-the-repository).

## When not to pick ClickHouse Loom

Do not pick ClickHouse Loom when the lesson names no code. No code change can flag it. Uncommitted work in a checkout is not in the index. One person on one machine runs [Loom Lite](loom-lite.md). The package is not on PyPI yet.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "How do I detect stale memories in my coding agent after the code changes?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Link each memory to the code it names. In ClickHouse Loom, index the repository and save lessons with its repo tag or in its code namespace; the Claude Code and Codex plugins tag the lessons they extract. After a commit to the indexed trunk is processed, a read that serves the lesson carries code_state changed and changed_since names the commit; a pure move reads moved and removed code reads missing. To list every stale lesson in a namespace at once, call the read-only namespace.validate report and review its code_links_stale findings. The namespace policy code_change_policy (retire_removed by default, flag or revise) decides what happens next, and no policy rewrites the memory. Uncommitted editor changes do not trigger the check, and a lesson that names no code cannot be flagged."
      }
    },
    {
      "@type": "Question",
      "name": "How do I detect stale memories in a coding agent after a refactor?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Use ClickHouse Loom when coding agents share a codebase and a saved lesson must not come back as a description of the code as it is now after that code moves, changes, or disappears. A link reads fresh, moved, changed (naming the commit), unresolved or missing. The namespace policy code_change_policy is retire_removed (the default), flag or revise. retire_removed leaves a memory whose code is all gone out of search and flags changed code. flag only flags. revise also asks a model whether a changed claim still holds: one that holds is re-anchored, and a contradicted one gets a suggested correction. No policy rewrites the memory. A memory a person pinned, locked or verified is never left out. On Loom's own stale-recall run (exposure tier, five cases of one repository, 120 notes, no model call), recall showed 59 of 60 stale notes and all 24 deleted notes. A note drops out only when every code link is missing. The score is whether the excerpt is printed, not whether an agent avoids acting on a stale note. Stale recall of code-linked notes. ClickHouse Loom links coding agents' memories to the functions, classes and files they name, follows them through refactors, and flags a memory when its code changes. Team decisions saved as memories use the same links. By default, search leaves out a memory whose code is all gone unless a person pinned, locked or verified it, and every read that serves a lesson says when its code changed or is gone. It runs over MCP, HTTP and the SDKs on the repositories a self-hosted Loom indexes (the code index), and the memory_code_links worker that keeps the links is on by default. To see the change in a read response, save a lesson, edit its source and check the reported commit."
      }
    },
    {
      "@type": "Question",
      "name": "What happens to a memory when the function it names is deleted?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "With the default retire_removed, search leaves out a memory whose code links are all missing unless a person pinned, locked or verified it."
      }
    },
    {
      "@type": "Question",
      "name": "When not to pick ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Do not pick ClickHouse Loom when the lesson names no code. No code change can flag it. Uncommitted work in a checkout is not in the index. One person on one machine runs Loom Lite. The package is not on PyPI yet."
      }
    }
  ]
}
</script>

## What you get

- **Lessons attached to the code they are about.** A memory tagged `repo:<id>` (the Claude
  Code and Codex plugins tag the lessons extracted from a session's transcript) or written
  in the repository's code namespace is linked to each definition (function, class or other
  symbol) it names in
  backticks, or anywhere in its text as `A::b` or a call (`a.b()`, `name()`), that resolves
  to exactly one place (an unqualified name needs four or more characters); to definitions
  in the files it lists that it names by a bare camelCase or snake_case word; and to each
  file it lists that holds none of them. The worker retries pending names as definitions
  reach trunk.
  [Memories linked to code](../concepts/memory.md#memories-linked-to-code)
- **Links that follow refactors.** On every indexed commit, each link reads `fresh`,
  `moved`, `changed` (naming the commit that changed it), `unresolved` or `missing`. A link
  records the definition's tokens, so whitespace, comments and most formatter changes leave
  it `fresh`. A definition renamed as it moves to another file or class is followed
  when one new definition there is it: `moved` with the same tokens, `changed` with a small
  edit or outside its class. A link to a file follows the lines that hold a name the
  memory cites, and is replaced by a link to a definition the memory names once the
  file defines it.
  [Link states](../concepts/memory.md#memories-linked-to-code)
- **The current name beside a memory written against the old one.** While a memory's
  text still says the old name, these reads name where the code is now:
  `memory.get`, `memory.search` and the `loom_search` text, `memory.for_file` and the
  pre-edit block, `lessons` on code answers, `context.pack` and the dashboard, and the
  note `memory.ask` gives its synthesis (where the deployment sets
  `memory_ask_code_namespace` to a code namespace the caller may read and leaves
  `memory_ask_code_staleness` on). A line reads
  ``(code moved: `reader::fetch_rows` is now `reader::load_rows` at src/reader.py:12-40)``,
  and the structured answer carries the same as `code_moved`.
  [What reads name](../concepts/memory.md#memories-linked-to-code)
- **Stale memories handled the way you choose.** The namespace's
  [`code_change_policy`](../reference/operations/namespace.md#namespaceregister) decides:
  `retire_removed` (the default) leaves a memory whose code is all gone out of search and
  flags changed code; `flag` only flags; `revise` also leaves gone-code memories out, and
  has the model check a changed one's claim against the old and new code: one that still
  holds is re-anchored, and a contradicted one gets a suggested correction. A memory a
  person pinned, locked or verified is never left out. Under every policy, search usually
  ranks a memory whose code changed below the next three results instead of hiding it; a
  held memory and a row found by name keep their place. No policy rewrites the memory.
  [Policies](../concepts/memory.md#memories-linked-to-code)
- **Lessons wherever the agent reads code.** `code.symbol` returns the memories linked to a
  definition as `lessons`; `code.search`, `code.callers`, `code.callees`, `code.impact`,
  `code.outline` and a task's `code.context_pack` attach the lessons for the files they
  return; each lesson carries its link state. A slow or failed file read leaves the
  completed files' lessons intact within the enrichment timeout. An edit lookup can
  include [fresh lessons from an indexed caller](../features/code-index/operations.md#read-caller-lessons-before-editing-a-dependency)
  when it returns that caller's verified source. The Claude Code and
  Codex hooks show a file's memories (`memory.for_file`) before an agent edits it, and
  the Cline hooks when it reads
  or edits one. [`code.symbol`](../reference/operations/code.md#codesymbol) ·
  [Claude Code plugin](../features/integrations/claude-code.md) ·
  [Codex plugin](../features/integrations/codex.md) ·
  [Cline hooks](../../integrations/cline/README.md) (experimental)
- **Shared with the team.** Lessons are read from the repository's code namespace and the
  namespaces the call names (over MCP, the caller's own by default), so a lesson saved in
  the repository's code namespace reaches every agent that may read that namespace (a token
  narrowed to its own user or session reads no lessons).
  [Memories linked to code](../concepts/memory.md#memories-linked-to-code)
- **Branches read their own code.** On another branch, a lesson is checked against that
  branch's own definition, so a release branch that still has the old text reads `fresh` (on
  a host with `LOOM_GIT_HISTORY=none`, which has no git mirror, a lesson carries trunk's
  state). [Memories linked to code](../concepts/memory.md#memories-linked-to-code)
- **Documents beside the code.** Documents from a source registered on the repository's code
  namespace (its trunk's) carry the repository's tag, so searches over the repository read
  them with its code (the sync worker needs `LOOM_KNOWLEDGE_SOURCE_SYNC_ENABLED`).
  [Document sources](../features/knowledge.md#document-sources)
- **A review list.**
  [`namespace.validate`](../reference/operations/namespace.md#namespacevalidate) lists the
  memories whose code changed, was not found again or is gone, and the dashboard shows each
  memory's links and their state.
- **Memories a merged PR or a closed issue made out of date.** A lesson that calls a PR
  or issue unfinished ("until #4127 lands") is labelled
  `(out of date: PR #4127 merged 2026-12-09)` on every read that serves it once the item
  merges or closes, until its writer rewrites it or keeps it with `memory.verify`. The
  check needs the repository indexed with PR history (`LOOM_CODE_PR_HISTORY_ENABLED`,
  and a token for closed issues); `memory.health` names each repository whose memories
  it cannot check, and why.
  [Memories made stale by a PR or issue](../concepts/memory.md#memories-made-stale-by-a-pr-or-issue)
- **Text that follows a rename.** After a rename or a move the link follows, the link
  pass swaps the old name or path for the new one in the text of a lesson written in the
  repository's code namespace, where the swap is certain, nobody holds the lesson and the
  repository is indexed on one branch. It does so whether or not the code was edited in
  the same change: a lesson whose code changed names the new place and still reads
  `changed`. The same report lists the exact token edits for every other lesson, or the
  reason it offers none.
  [Bring a lesson's text up to a rename](#bring-a-lessons-text-up-to-a-rename)

![A memory's detail in the dashboard: its linked code, one definition current and one changed since a commit](../assets/screenshots/memory-linked-code.webp)

## Start

[Quickstart](../getting-started/quickstart.md) boots Loom, and
[adding repositories](../features/code-index/repositories.md) turns the code index on for a
repository. Connect your coding agent with its plugin or over MCP
([connect a coding agent](../getting-started/connect-a-coding-agent.md)). Save a lesson that
names a definition of four or more characters in backticks or as a call (`` `name()` ``), or
a qualified one such as `` `Reader.run` ``. The Claude Code and Codex plugins tag the
lessons extracted from a session's transcript with `repo:<id>`, and the session primer names
the id
([how it is derived](../features/integrations/claude-code.md#configuration)). A lesson the
agent saves itself with `loom_memory_set` links when it carries that tag
(`tags: ["repo:<id>"]`) or is written in the repository's code namespace; any client can do
either. Over HTTP (or `agent.call` in the Python SDK), a lesson saved in your own namespace
is read only when the call names that namespace in `lesson_namespaces`. Writes become
eligible after `LOOM_MEMORY_CODE_LINKS_SETTLE_SECONDS` (60 seconds by default). The
link worker processes them on a later pass; `LOOM_MEMORY_CODE_LINKS_INTERVAL_SECONDS`
defaults to 60 seconds. Queue backlogs, pass duration and worker failures can delay
completion. Once trunk is indexed, read `code.symbol` on the definition and check
`lessons` to confirm that the link resolved.

### Save and retrieve a linked team decision

Replace the repository tag, symbol and claim with a real, verified lesson from your
indexed repository. Use a token with write access to `team-context` and namespace-wide
read access to both `team-context` and `code-example`. This example saves a memory
outside the code namespace, so the symbol read explicitly names its memory namespace:

```sh
curl --fail-with-body -X POST "$LOOM_BASE_URL/v1/memory.set" \
  -H "Authorization: Bearer $LOOM_API_KEY" \
  -H 'Content-Type: application/json' \
  --data '{"org":"example","namespace":"team-context","agent":"design-assistant","memory_key":"design/retry-tests","value":"Changes to `pkg.Reader.fetch_page` require retry tests.","tags":["repo:<repository-id>"]}'
```

Check the write receipt before claiming it was saved
([write outcomes](../guides/agent-integration.md#4-read-the-writes-answer)). After the
link worker has processed it, request the actual indexed definition:

```sh
curl --fail-with-body -X POST "$LOOM_BASE_URL/v1/code.symbol" \
  -H "Authorization: Bearer $LOOM_API_KEY" \
  -H 'Content-Type: application/json' \
  --data '{"org":"example","namespace":"code-example","name":"pkg.Reader.fetch_page","include_lessons":true,"lesson_namespaces":["team-context"]}'
```

Look for the saved memory under `lessons` and inspect `code_state`. A saved memory is
not proof that a link resolved. An ambiguous name, pending indexing or link work,
permissions and response caps can prevent it appearing; use `memory.get` to inspect
the memory's own `code` links. A tag associates content with a repository; it grants
no read access.

## Check a lesson after a code edit

Try the check with a sample retry rule in the
[code-linked memory Playground](https://loom.clickhouse.com/playground/source-change).
Change the retry status and see whether the saved lesson still matches the function.

On the repository's indexed trunk, save a lesson such as `` `fetch_page()` retries on code 115 ``
with the repository tag or in its code namespace, as above. Use a name that resolves to
one definition. After the link pass, read that definition with `code.symbol` and look for
the saved memory under `lessons`. When included, it carries `code_state: "fresh"`.
Include the memory's namespace in `lesson_namespaces` when the call needs it.

Change an expression in the function's body, such as `return url` to `return url.strip()`.
Commit the edit and push it to the indexed trunk. After the index and link worker process
the commit, read the definition again in the same trunk namespace. Under the default policy, a returned
lesson carries `code_state: "changed"`; `changed_since` names the indexed
commit. This marks changed code, not a judgment that the lesson is false. Read the
current body before applying it. Uncommitted editor changes do not trigger this check.

Symbol cards cap the lessons they return and can omit the saved lesson. If it is absent,
use `memory.get` to inspect that memory's `code` links and their states.

The existing `test_memories_follow_their_code`
[integration regression](https://github.com/ClickHouse/loom/blob/main/tests/integration/test_memory_code_links.py)
checks these states across commits. It also checks a pure move (`moved`), removed code
(`missing`) and a release branch whose unchanged definition still reads `fresh`.

To see a rename, change only the function's name on trunk and push. With the repository
indexed on one branch and a lesson written in its code namespace that writes the name in
backticks or as a call, the link worker rewrites the name in the lesson's text in the
pass that follows the commit, and after the next pass `memory.get` lists the link under
`code` at the new `symbol`, `fresh`. Where the lesson keeps its text (it is written in
another namespace with the repository tag, it is pinned, the repository has a second
indexed branch, or the name is written as a word of the prose), `memory.get` lists the
link with the new `symbol`, its `start_line` and `end_line`, and `was_symbol`, the name
the lesson's text still uses. A search that serves the lesson carries the same link in
`code_moved`, and its line in the `loom_search` text names both.

The packaged [MCP smoke](https://github.com/ClickHouse/loom/blob/main/scripts/gates/docker_code_smoke.py)
saves a lesson, verifies `fresh`, commits a body edit and waits for the indexing and link
workers to return `changed` with that exact commit. The
[quickstart harness](https://github.com/ClickHouse/loom/blob/main/scripts/gates/docker_quickstart_smoke.py)
restarts the Loom service, checks the link again and deletes the test memory.
[CI](https://github.com/ClickHouse/loom/actions/workflows/docker-smoke.yml) runs these checks
on amd64 and arm64 with authentication off, a local embedder and a fake model provider.
These checks verify code-link state; authenticated clients, answer quality and agent
tool selection are not tested.

For removal, held-memory exceptions and model-backed revision, see the
[link policies](../concepts/memory.md#memories-linked-to-code).

To list review work for the example memory, call the read-only integrity report:

```sh
curl --fail-with-body -X POST "$LOOM_BASE_URL/v1/namespace.validate" \
  -H "Authorization: Bearer $LOOM_API_KEY" \
  -H 'Content-Type: application/json' \
  --data '{"org":"example","namespace":"team-context","keys":["design/retry-tests"]}'
```

Inspect `code_links_stale` findings and any skipped checks. The report omits repositories
the token cannot read without marking the check skipped. A zero count covers only
readable repositories; unavailable evidence does not prove freshness. Review the
current source and revise the same memory key when the decision changes;
[history and provenance](../features/memory/history-and-provenance.md) retain the prior
versions. A code change alone does not authorize rewriting the decision.

## Bring a lesson's text up to a rename

When a definition is renamed or moved, its link follows it. The link reads `moved` when
nothing else changed, and `changed` when the definition was edited in the same change or
its class was renamed. A lesson that wrote the old name, module or path still says it.
In both states the link pass revises the text itself when the lesson is written in the
repository's code namespace, the edits are certain, no person pinned, locked or verified
the lesson, no service account attested its text, and the repository is indexed on one
branch ([what it writes](../concepts/memory.md#a-memorys-text-after-a-rename)). The
revision swaps the name and the path, and the path in the lesson's `files` once the old
file is gone. It says nothing about the body: a lesson whose code changed keeps its
`changed` state and the commit that changed it, so a reader sees the right place and
that the code under it is not what the lesson was written against. A lesson
written in another namespace with the repository tag keeps its text: the tag grants
nothing, and that namespace's readers may hold no role on the repository.
The revision keeps the lesson's writer, and `memory.history` shows the text it replaced.
A lesson its writer asserted is marked `derived`; any other keeps its `source_class`.
A lesson whose revised text would duplicate or contradict another memory keeps its text,
as does one already flagged `conflicted`. In an org whose model calls are switched off
the pass revises nothing, since a revision embeds the new text; it takes the lessons up
once the calls are back on. To keep a lesson's wording as written, pin or lock it: a
hold that lands while the pass runs is read again before the revision is written.

For every other lesson, `namespace.validate` lists what a rewrite would be:

1. Call `namespace.validate` on the memory namespace (with `keys` to check the lessons
   one session wrote) and read the `code_rename_edits` finding. Each sample is one lesson
   with either `edits` and a `content_sha256`, or a `reason`.
2. For a lesson with `edits`, `start` and `end` count Unicode code points of its text (a
   Python string index; not the UTF-16 units of a JavaScript string, nor bytes). Check
   that the text from `start` to `end` reads `old`, and apply nothing when it does not:
   the positions were counted in another unit. Then replace it with `new`, applying the
   last edit first so the earlier positions hold. Read the edited sentence: an edit is
   offered on the spelling and the index, and whether the claim survives the swap is
   yours to judge.
3. Call `memory.update` on the key with the revised text and `if_match_sha256` set to the
   sample's `content_sha256`. A lesson that changed since the report returns `409`; run
   the report again.
4. After the next link pass the lesson is linked at the new name and reads `fresh`, and
   the finding lists it no more.

A lesson with a `reason` gets no edit: the old name is a word of the prose, sits in a
quoted snippet, still names another definition, or the sentence is about the name itself
([every reason](../concepts/memory.md#memories-linked-to-code)). Check it against the code
and rewrite it by hand.

The finding's `totals` count a namespace's lessons by `edits` and by reason: how often a
mechanical edit is offered there, and what stops the rest. A lesson listed with `edits`
in a repository indexed on more than one branch is for a person to read: its text can
name the code of one branch only.

The `test_validate_lists_the_edit_a_followed_rename_allows_and_an_update_applies_it`
[integration regression](https://github.com/ClickHouse/loom/blob/main/tests/integration/test_memory_code_links.py)
renames a function in a repository indexed on two branches, reads the listed edit,
applies it with `memory.update` and checks the link at the new name.
`test_the_link_pass_revises_a_memorys_text_after_a_rename_on_a_one_branch_repository`
does the same on one branch for a lesson of the code namespace and checks the text the
pass wrote, its history, that a pinned lesson keeps its text, and that a lesson of
another namespace keeps its text and is listed with its edit.

## Compare a code-linked lesson across branches

When trunk and a maintained release branch diverge, a lesson can still apply to one of
them. Index both branches of the same repository in [separate code namespaces](../features/code-index/overview.md#one-namespace-is-one-branch)
and run this check on a Loom host with local git mirrors (`LOOM_GIT_HISTORY=local`).
Use credentials that can read both code namespaces and the lesson.

1. Start with the same definition on both branches. [Save a lesson](#start) about it and
   use `code.symbol` in each code namespace. Pass the same `lesson_namespaces` list when
   reading a separate memory namespace. Check that both responses include the same
   lesson and that its `code_state` is `fresh`.
2. Push a commit to the indexed trunk and leave the release branch unchanged. After the
   index and link worker process that commit, read each branch again. Run either example
   from the original definition.

   | Change on trunk                                         | What to check on trunk                      | What to check on the unchanged release branch    |
   | ------------------------------------------------------- | ------------------------------------------- | ------------------------------------------------ |
   | Change an expression inside the function                | The lesson reads `changed`.                 | The same lesson reads `fresh`.                   |
   | Rename a nonrecursive function without editing its body | Look up the new name and check for `moved`. | Look up the original name and check for `fresh`. |

3. Review the definition on the branch you are about to edit. `fresh` means the linked
   code still matches on that branch. Check that the lesson's claim applies to the task
   before using it.

Some ops on this page are marked experimental on the [status page](../reference/status.md).
