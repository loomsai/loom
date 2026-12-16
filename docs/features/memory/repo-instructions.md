---
description: Turn the rules a person stated in coding sessions into lines of a repository's AGENTS.md or CLAUDE.md, as a reviewed edit the client applies.
seo:
  title: Write memory rules into AGENTS.md and CLAUDE.md
---

# Repository instruction files

`memory.instructions_plan` turns the rules a person stated in coding sessions into lines of
the repository's instruction file (`AGENTS.md`, `AGENTS.override.md` or `CLAUDE.md`). It
answers with an edit: lines to add, lines Loom wrote earlier to rewrite or remove, and lines
that already state a rule to mark. The op writes nothing. The client applies the edit to its
own copy of the file, and a person reviews it like any other change.

A rule in the file reaches every agent and every person who opens the repository, with or
without Loom. A memory reaches only the sessions that recall it. Once the default branch
holds a rule, a request that names the repository and its client (`X-Loom-Repo`,
`X-Loom-Client`) no longer receives that memory: the session already reads it from the file.
The Claude Code and Codex plugins do both: [they edit the file and sync the default
branch](#from-the-claude-code-and-codex-plugins). [A GitHub Actions
workflow](#from-github-actions) does both for a whole repository, through a rules PR.

## Which memories become rules

The plan reads the memories tagged for the repository (`repo:<10 hex>`, the tag the plugins
write) in up to four namespaces: the ones the request names, then `optional_namespaces` the
token may read, then the namespaces the caller took up from a team. A memory becomes a rule
when all of these hold:

| Check                                                                                                  | Refusal                                                  |
| ------------------------------------------------------------------------------------------------------ | -------------------------------------------------------- |
| Active: not deleted, waiting for review, conflicted, rejected or replaced                              | `not_active`                                             |
| Not expired (`expires_at`, `valid_to`, `invalid_at`)                                                   | `expired`                                                |
| Tagged for this repository                                                                             | `not_tagged_for_repo`                                    |
| Said by a person (`source_role:user`); a memory with no role tag only when the request names it        | `said_by_assistant`                                      |
| Not an undecided idea (a pinned idea counts as decided)                                                | `undecided`                                              |
| Not a procedure: a procedure belongs in a skill, and the refusal carries the `loom skill save` command | `procedural`                                             |
| No contact or secret details, in the memory or in the line it would write                              | `sensitive`                                              |
| Filed under no user, or under the request's `user_id`                                                  | `another_user`                                           |
| One line of text, at most 400 characters, with no HTML comment                                         | `not_text`, `multi_line`, `too_long`, `has_html_comment` |
| Not declined in review at its current text                                                             | `declined`                                               |
| The first 12 hex digits of its id name no other memory the plan reads                                  | `id_prefix_collision`                                    |
| Not [out of date](#out-of-date-memories): no PR or issue it waits on merged or closed since            | `out_of_date`                                            |

The plan ranks the rules by the days they were served in the last two weeks, then by
reinforcement, then by recency, and adds at most `limit` of them (5 by default, 20 at most).
`memory_ids` names memories to add whatever their rank and `limit`, by full id or by the
first 12 hex digits of the id; a named memory that fails a check is listed in `refused` with
its reason.

## The marker

Every line Loom writes ends with a marker:

```markdown
- Run make check before a push. <!-- loom:3f2a9c1e7b4d.9e1c22ab -->
```

The marker holds the first 12 hex digits of the memory's id and the first 8 of its content
hash. `memory.instructions_sync` reads the markers of the default branch and records which
memories the repository's files carry (`memory.get` shows them as `instruction_refs`). A
line keeps its marker when a person rewords it: the file wins on wording. To find where a
rule came from, paste its marker into the search on the dashboard's Memories page.

Added lines go in a learned section at the end of the file, before a trailing Loom setup
block. Where the file holds a
[generated block](../integrations/agent-instructions.md#one-source-for-every-client), the
section goes above it wherever it sits, so the lesson lines stay above the copy:

```text
<!-- loom:learned -->
## Rules learned in Loom sessions

- Run make check before a push. <!-- loom:3f2a9c1e7b4d.9e1c22ab -->
```

The plan never edits a setup block (`<!-- loom:start` to `<!-- loom:end -->`), a code fence
or an HTML comment block (a line that starts with `<!--` through the line that closes it).
Claude Code strips a comment block, so a line inside one states no rule and its marker
counts for nothing. Nor does it edit a block `loom instructions sync` generated
(`<!-- loom-sync: generated from …` to `<!-- loom-sync: end -->`): the client reads the
copy, so its lines state rules and its markers count as they do outside it, and the
learned section ends at its header, but a change to the copy goes into its source, then
`loom instructions sync --apply`. A comment left open above a setup or generated block ends
at the block's first line, whose `-->` closes it: the block is read and not edited, and a
new section that would go above the block goes above that comment. A copied line the
plan would rewrite, remove or mark is listed with `applied` false. Untouched lines keep
their bytes, line ends and byte-order mark.

## What counts as already stated

The files the client loads at session start decide what is stated: the target, and for
clients other than Codex `CLAUDE.md`, `.claude/CLAUDE.md` and the `AGENTS.md` one of them
imports with `@AGENTS.md` (or every sent `AGENTS.md` when no `CLAUDE.md` holds text). For
Codex, the target alone.

- **Marked.** A loaded file holds the rule's marker: nothing to do.
- **Recorded elsewhere.** The last sync found the marker in another file the client loads,
  such as a file under `.claude/rules/` or a nested `AGENTS.md`: listed in `already_stated`
  with `line` 0, and never added again.
- **Same words.** A line says the rule in the same words, ignoring case, punctuation and a
  few filler words ("always", "please", "in this repo"): listed in `already_stated`, and
  the line in the target gets the rule's marker. A line with any other word around the rule
  ("never", "no longer", "only") does not count: those words can change what it says.
- **Close in meaning.** The rule's embedding is at or past the close cut against a loaded
  line: listed in `close`, not added. An embedding cannot tell a reworded rule from one that
  says the opposite, so a person decides. A rule named in `memory_ids` is never checked. The
  cut is the `instruction_close_threshold` that `calibration.get` shows, derived from rule
  lines against reworded memories of them
  ([adaptive thresholds](../../architecture/llm-architecture.md#adaptive-thresholds)).
  Without a calibration that holds one, the plan compares with the namespace's conflict
  gate.

A rule that only another file holds, such as `GEMINI.md`, is still added, and `also_in`
names that line.

## Lines Loom wrote earlier

For each line of a loaded file whose marker names one memory the caller may read, the plan
looks at that memory:

| The memory                                                                             | Edit, `reason`                                    |
| -------------------------------------------------------------------------------------- | ------------------------------------------------- |
| Deleted, or another memory now under its key                                           | remove, `deleted in Loom`                         |
| Rejected                                                                               | remove, `rejected in Loom`                        |
| Superseded or marked a duplicate                                                       | remove, `replaced by a newer memory`              |
| Expired                                                                                | remove, `expired in Loom`                         |
| Holds contact or secret details                                                        | remove, `holds contact or secret details`         |
| A procedure                                                                            | remove, `is a procedure now; save it as a skill`  |
| Now said by the assistant alone                                                        | remove, `no longer a rule a person stated`        |
| Now undecided                                                                          | remove, `no longer a decided rule`                |
| No longer one line of text                                                             | remove, `no longer one line of text`              |
| [Out of date](#out-of-date-memories)                                                   | remove, `out of date: PR #812 merged 2026-12-09`  |
| Changed since the line was written, and active (not waiting for review or in conflict) | rewrite, `that memory changed since it was added` |
| Otherwise                                                                              | leave the line                                    |

A reviewer who keeps a line Loom proposed to remove, or declines a rewrite, records it with
`memory.instructions_sync` (`kept`, `declined`), and the next plan does not propose it
again. Only lines of the target are edited; a line in another loaded file is listed with
`applied` false. A line filed under another user's memory, or whose marker names no memory
the caller reads, is never touched.

## Out-of-date memories

A memory that calls a PR or issue unfinished ("until #812 lands") is
[out of date](../../concepts/memory.md#memories-made-stale-by-a-pr-or-issue) once the item
merges or closes after the text was written. The plan never adds such a memory: a named one
is refused `out_of_date` with the label as its `detail`, `out of date: PR #812 merged
2026-12-09`. A line Loom wrote earlier for one is removed with the same label as its
`reason`. The plan reads one namespace's out-of-date memories in one call, and only from the
repositories the caller may read: a caller who cannot read the repository's code namespace
sees neither the refusal nor the label.

When that read fails for a namespace (a server that has not read its repository list since
it started, a storage error, or more event references than one read takes), the plan still
answers. Nothing from that namespace is added, marked, rewritten or removed as out of date,
while its other removals and the other namespaces go on. `unavailable` holds
`unavailable: out-of-date check — <cause>; run the plan again in a minute (rules from <ns>
were left out)`, a named memory from it is refused `out_of_date` with the detail
`out-of-date check unavailable; run the plan again`, its candidates count in
`scanned.other`, and `notes` holds `out_of_date_unread`. `loom-instructions plan --ci`
exits 1 on that note and writes nothing, so a scheduled run leaves an open rules PR as it
is; a plan in a checkout goes on and prints the line.

## Which file

`target_path` names the file to edit. Without it the plan picks the file the client loads:
for Codex, `AGENTS.override.md` when sent, else `AGENTS.md`; for others, the first
`CLAUDE.md` that holds text, or the `AGENTS.md` it imports; with none, a sent `AGENTS.md`;
in a repository with no instruction file, `AGENTS.md`, the one file both clients read. A
target that was not sent is created.

## Example

`memory.instructions_plan` is experimental, so the MCP listing leaves it out; call it over
HTTP, through the SDKs or with `loom_op`.

```bash
curl -s -X POST "$LOOM_BASE_URL/v1/memory.instructions_plan" \
  -H "Authorization: Bearer $LOOM_TOKEN" -H 'Content-Type: application/json' \
  -d '{"org":"dev","namespaces":["local"],"repo":"https://github.com/acme/app.git",
       "client":"claude-code",
       "files":[{"path":"AGENTS.md","text":"# App\n\nUse the Makefile.\n"}]}'
```

The answer carries `edits` (line edits of the file as sent, in the order to apply),
`new_text` and `diff` (absent when nothing changes), `base_sha256` (the hash of the file as
sent: apply the edits only while the file still hashes to it), the entries `added`,
`updated`, `removed`, `already_stated` and `close`, and `scanned`, which counts what the plan
looked at. A client that redacted the file before sending it applies `edits` to the real
text, not `new_text`.

## From the Claude Code and Codex plugins

Ask the agent to put Loom's rules for the repository into its instruction file. The
`loom-promote` skill runs the plugin's `loom-instructions plan`, which:

- picks the file the agent loads, as [Which file](#which-file) describes, and follows a
  symbolic link to the file it names, so a `CLAUDE.md` linked to `AGENTS.md` edits
  `AGENTS.md` and the link stays;
- sends the repository's root instruction files with secrets replaced by `[redacted]`, and
  applies the edits to the real text, so a secret in a file never leaves the machine and
  stays in place; a file that holds a private key block is not edited;
- writes the file only while it still holds the text the plan read, and commits nothing;
- numbers each line it added, rewrote, removed or skipped, and warns with a `!` line about a
  rule from your private namespace, which anyone who reads the repository will see.

Then say, in the same session or a later one:

| You say                                    | What happens                                                                                               |
| ------------------------------------------ | ---------------------------------------------------------------------------------------------------------- |
| "decline 2"                                | Loom records the decline and removes rule 2 from the file (for a rewrite, the old line comes back)         |
| "keep 3"                                   | Loom records that you keep line 3, which the plan removed, and puts it back                                |
| "undecline 2", or a `loom:` marker         | Loom may offer the rule again                                                                              |
| "add 4 anyway"                             | Loom adds rule 4, which the plan skipped as close to a line already there                                  |
| "I closed the rules PR without merging it" | `loom-instructions decline --branch <branch>` declines every rule that branch added that the default lacks |
| "stop suggesting this"                     | `loom-instructions offer off`                                                                              |

A numbered decline, keep or undecline records in the namespace the rule came from, and edits
the file only after Loom recorded it. A token that can read that namespace but not write it
gets a line that says so, and the file stays as it is.

### Fix a mistake

- **A rule you do not want:** say "decline N" before you commit. After a merge, delete the
  line and decline its marker (`decline loom:<12 hex>.<8 hex>`), so Loom does not offer it
  again unless the memory changes.
- **A decline you did not mean:** say "undecline N", or pass the line's marker or the
  memory's id.
- **The wording of a line:** edit it and keep its marker. The file wins on wording.

### The sync at session start

At each session start in a checkout, the plugins read the markers on the repository's
default branch as last fetched (`git fetch` updates it) and send them with
`memory.instructions_sync` when that branch moved since the last sync. A rule merged there
then leaves the sessions of everyone whose plugin has synced it. The sync records in the
namespace you write, and in the repository's code namespace and the namespaces you took up
when your token can write them. A namespace you can only read keeps its merged rules in
your sessions until a writer's sync records them: the `loom-status` skill's
`repository rules` line says so, and names a sync that failed. `loom-instructions sync`
runs the sync on request. A server without the op answers 404, and the session starts as it
would without the sync.

### The offer at session start

At most once a week per repository, the plugins' session-start primer says how many
memories could become rules in the file your agent loads, and asks the agent to offer
the `loom-promote` skill once ([needs attention at session start](../integrations/claude-code.md#needs-attention-at-session-start)).
The count comes from a plan with `count_only: true` that a background process ran
earlier, with the files redacted as a plan's are, so the session start waits for no
plan. The line shows only when 2 or more rules are ready, and never while the
repository has a `loom/instructions` branch, the CI workflow's open rules PR.

- An offer counts as made only when its line prints. When the section's three lines
  are taken, it is counted in `Also waiting:` and offered again at the next session
  start.
- The offer is a question for you, and Loom asks at most one a session: it gives way
  to one already asked.
- After two printed offers with no plan since, Loom stops offering until you run a
  plan. Say "stop suggesting this" to turn it off for the repository
  (`loom-instructions offer off`); `offer on` turns it back on.
- Each plugin plan sends `offer_shown_at`, the time of the last printed offer, which
  the ledger keeps with `count_only`, so the share of offers followed by a plan within
  a day is one query on `loom.agent_events`.

The offer and its background plan are memory-plane work: an install in code mode shows
no offer and sends no request for it.

## From GitHub Actions

`integrations/instructions-ci/loom-instructions.yml` is a workflow template that runs the
same script with `--ci` in the repository itself:

- **Weekly**, it keeps one pull request open on the `loom/instructions` branch with the
  rules Loom has for the repository, titled `Rules from Loom for <file>`. A week with
  nothing new pushes nothing, so reviewers get no new notification. When Loom has nothing
  left to change, it closes the PR.
- **A person's commit** on the branch (an edit, a rebase, a merge that resolved a conflict)
  stops it: it comments once and never rewrites the branch while the PR is open. Every push
  it makes is leased on the tip it read, so a person's push in between makes its push fail.
- **Closing the PR** declines every rule it added and keeps every line it proposed to
  remove, when a person closed it. A close by a bot or another app records nothing. To
  refuse one rule, delete its line from the PR and merge the rest.
- **On each push to the default branch** that touches an instruction file, it runs the
  sync, so merged rules leave everyone's sessions without waiting for a plugin to sync.

The workflow needs a `LOOM_API_KEY` with writer on the namespaces it plans from
(`LOOM_NAMESPACES`), and a token that may open pull requests: a GitHub App, for which it
mints a token each run, a fine-grained personal access token, or the default
`GITHUB_TOKEN`, with which the PR's own checks wait for one approval click. It runs no job
until the repository variable `LOOM_INSTRUCTIONS_ENABLED` is `true`, which the setup sets
last. The setup is in `integrations/instructions-ci/README.md`.

## Empty answers

An answer that adds nothing says why in `reason`:

| `reason`                  | Meaning                                                                                                   |
| ------------------------- | --------------------------------------------------------------------------------------------------------- |
| `no_namespace`            | No namespace to read: the request named none the token reads (`namespaces` or `optional_namespaces`)      |
| `not_readable`            | The token cannot read `refused_namespace`, a namespace the request named                                  |
| `no_repo_tagged_memories` | No memory is tagged for the repository and no line names one                                              |
| `none_eligible`           | Memories are tagged, but none passes the checks; `scanned` counts each reason, none when the scan was cut |
| `no_room`                 | For Codex, no rule fits within the 32 KiB it reads                                                        |
| `only_close`              | Every rule left is close in meaning to a loaded line                                                      |
| `all_stated`              | Every rule is already in a file the client loads                                                          |

`updated` and `removed` can hold entries under any reason: the edits carry them.
`unavailable` names a check the plan could not run, as `unavailable: <check> — <cause>;
<fix>` or `partial: …`: the close-match check without an embedder, with the embedder down,
or past 400 rule lines, the [out-of-date check](#out-of-date-memories) of a namespace, and
the repository scan when a namespace holds too many memories for it (then only memories
named by full id are added: **Copy id** on a memory's panel in the Memories page copies
it).

## Limits

| Limit                          | Value                                                                  |
| ------------------------------ | ---------------------------------------------------------------------- |
| Namespaces read                | 4, the named ones first                                                |
| Files sent                     | 8 instruction files, 256 KiB each in UTF-8                             |
| Named memories                 | 20                                                                     |
| Rules added                    | `limit`, 5 by default, 20 at most, and every named memory              |
| Memories read in full per plan | the 200 best ranked; `scanned.truncated` says when more were tagged    |
| File lines compared            | the first 400 rule lines of the sent files, loaded files first         |
| Codex                          | no rule added past 32 KiB, where Codex stops reading (`cut_at_32_kib`) |

The plan adds the note `over_200_lines` when the file would pass 200 lines,
`over_32_kib` when an `AGENTS.md` for another client would pass 32 KiB, and
`out_of_date_unread` when it could not read a namespace's out-of-date check.

## Privacy

The plan reads the instruction files the client sends and keeps nothing: their text is
never logged or stored. Up to 400 file lines and the candidate rules go to the deployment's
embedding provider for the close-match check, as memory text does on a write. The plan reads
a namespace only at the caller's viewer role, and a token narrowed to one user plans from
that user's memories alone.

## Related

- [Instruction-file refs](../../architecture/memory-architecture.md#instruction-file-refs):
  how the refs are stored, synced and used to hide memories.
- [Agent instruction files](../integrations/agent-instructions.md): the Loom setup block.
- [Dashboard](../dashboard.md#the-pages): the Memories page's instruction-file badges, its
  marker search and **Copy id**.
- [Write and revise memory](writing.md)
