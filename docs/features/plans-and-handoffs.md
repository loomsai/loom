---
description: Keep a coding agent's plan, progress and handoffs in Loom's working-memory note, session briefs and task inbox, and keep knowledge documents for what stays true.
seo:
  title: Plans and handoffs for AI coding agents
---

# Plans and handoffs with Loom

Loom keeps the state of unfinished work in three places built for it: session briefs, the task inbox, and
working memory, where the coding plugins keep a note of where each session stopped. Memory and knowledge
documents hold what stays true once the work is done. This page shows where a plan, a progress note and a
handoff go, what the next session is given without asking, and how to hand work to a teammate or to another
agent.

## Where each piece goes

| What you keep                                                                 | Where                                                                                           | Written by                                                                                | How a later session gets it                                                                                     |
| ----------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| Where the last session stopped: goal, branch, last check, last reply          | The working-memory note, block `session:<project>`                                              | The Claude Code and Codex plugins, after each turn and before a compaction                | In the session-start primer, before the profile and memories, unless a new conversation opens on another branch |
| The state of one line of work: goal, status, decisions, dead ends, next steps | A session brief, key `auto/<project>/<branch>`, `work/<name>` for a workstream, or one you name | The plugins at compaction and session end, `session.brief_save`, the `loom-session` skill | When a person asks for it, or with the prompt after `loom: work <name>`                                         |
| One saved revision of a brief, for a teammate                                 | A handoff link                                                                                  | The dashboard's Conversations page                                                        | When the teammate opens it                                                                                      |
| A step another agent or a person does                                         | A task in their inbox                                                                           | `task.create`                                                                             | A count line in the primer, then `task.pull`                                                                    |
| A choice later work must follow                                               | A decision record                                                                               | `decision.record`, with `stage: "proposed"` until it is built                             | Search and the session-start primer                                                                             |
| Facts, specifications and runbooks that outlive the work                      | A memory or a knowledge document                                                                | `memory.set`, `knowledge.upsert`                                                          | Search                                                                                                          |

## Why a plan is not a document

A knowledge document has no kind and no lifecycle. It stays live and searchable until someone deletes it
(`knowledge.delete`). The only age-based removal is a table retention window that applies to every document
of a namespace alike, whatever it holds: the operator's `LOOM_RETENTION_CHUNKS_DAYS` for the searched chunks
and, under the ClickHouse authority, `LOOM_RETENTION_DOCUMENTS_DAYS` or a namespace admin's `retention_days`
([retention](../reference/configuration.md#retention)). A plan stored as a document keeps answering
`loom_search` after its branch merges, and a later agent follows steps that were finished or dropped. The
note and the briefs are never embedded or searched, so a finished plan never ranks beside facts, and
`task.pull` never returns a finished task.

When a repository's Markdown files are documents (`code.repo.set_documents`, off by default), they follow the
trunk ([Markdown files as documents](code-index/repositories.md#markdown-files-as-documents)). A plan file
committed on a feature branch is not read until the branch merges. After the merge it is a document of the
repository until the file leaves the trunk's tree.

## Keep a plan

A session brief is the plan of one line of work. Its sections are the plan's parts: `goal`, `status`,
`verification` (the last check and its result), `next_steps`, `open_questions`, `decisions` (each with why),
`dead_ends` (each with why not), `done`, `files`, `constraints` and `pointers`. A save of `sections` replaces
the state sections it fills, keeps the ones it leaves empty, merges `constraints` and `pointers` into the
stored lists and appends to `decisions`, `dead_ends` and `done`
([revising a brief](conversations-and-sessions.md#session-briefs)). Leaving a constraint or pointer out of a
save does not remove it. Past the cap the oldest stored ones drop, and no save removes a constraint or pointer
on purpose. Every revision is kept.

Keep a plan under a key of its own, such as `plan/ledger-move`, and pass that key to the `loom-session` skill,
which otherwise uses the brief the plugins save to: `LOOM_SESSION_BRIEF_KEY`, else `auto/<project>/<branch>`.
The plugins' compaction and session-end saves revise the branch's brief from the session's events and can
replace its `goal`, `status`, `verification`, `next_steps` and `open_questions`. Outside an operator's
extraction policy, such a save with no model to revise the brief (none configured, `LOOM_SESSION_BRIEF_LLM`
off, or a failed model call) empties `next_steps` and keeps only the session's unresolved errors in
`open_questions` ([revising a brief](conversations-and-sessions.md#session-briefs)).

- **In a coding session.** The plugins save the branch's brief at each compaction and at session end, when
  the namespace records conversations
  ([recording is the owner's choice](conversations-and-sessions.md#recording-is-the-owners-choice)). The
  `loom-session` skill saves a brief the agent writes from its own context, and stores it whether or not the
  namespace records.
- **Shared by several worktrees or agents.** The default key holds the checkout's directory name and branch,
  so two worktrees get two briefs, while a key you name is one brief that every session in the namespace can
  read and revise. `LOOM_SESSION_BRIEF_KEY` sends the plugins' automatic saves, and any `loom-session` save or
  load that names no key, to another key; never point it at the plan's key. A `session.brief_save` call from
  the SDK or over HTTP that passes `if_revision` with the revision you read is refused with 409 when another
  save has landed since; a save without it, as the skill's are, is merged onto any save that landed meanwhile
  ([concurrent saves merge](#limits)).

```python
from loom import Agent

async with Agent(org="acme", namespace="coding", agent="planner") as a:
    await a.briefs.save(
        "plan/ledger-move",
        sections={
            "goal": "Move invoices to the new ledger",
            "next_steps": ["Backfill by month", "Switch reads", "Drop the old table"],
        },
    )
    plan = await a.briefs.get("plan/ledger-move")
    await a.briefs.save(
        "plan/ledger-move",
        sections={
            "done": [{"what": "Backfill by month", "ref": "PR #412"}],
            "next_steps": ["Switch reads", "Drop the old table"],
        },
        if_revision=plan["revision"],
    )
```

A finished plan can stay where it is, since nothing searches it. `session.brief_delete` removes it, and its
handoff links with it.

## Hand a step to another agent

When another agent or a person does a step, post it to their inbox with `task.create`: an `inbox`, a `kind`,
a `title`, a `brief` object with what the step needs, and `parent_task_id` when it follows from another
task. The task carries its own lifecycle, from `triage` or `todo` through `in_progress` to `done`, `failed`,
`wont_do` or `cancelled`, and `task.history` keeps every move. The poster follows the moves with
`task.updates`.

A coding session whose namespace owns an inbox with tasks in triage or to do gets one primer line with the
counts (`LOOM_TASK_INBOX_LINE=off` drops it), and claims a task with `task.pull` from the `tasks` MCP
toolset. The inbox and task ops are [experimental](../reference/status.md#operations).
[Tasks and decisions](tasks-and-decisions.md#task-inbox) covers inbox setup, trust per poster and leases.

## Pick up where the last session stopped

The plugins write the working-memory note after each turn that changed it, before a compaction and, in
Claude Code, at the end of a session cut off inside a turn. It holds the goal (the first prompt), the branch
and its uncommitted changes, the files edited, the last check with its result and the last reply, in at most
3,000 characters. The next session's primer shows it before the profile and memories: after a compaction,
on a resume, and in a new conversation on the same project. A new or cleared conversation in a checkout on
another branch than the note names is not given it, so a note about one branch does not steer work on
another. The note belongs to one agent label (`LOOM_AGENT`, by default `claude-code` or `codex`), so a session
in the other client starts without it; a brief is what crosses clients.
`LOOM_WORKING_MEMORY=off` stops the note ([what the hooks do](integrations/claude-code.md#what-the-hooks-do)).

The note is a bookmark, not the plan: each write replaces it. A brief loads only when the person asks, through
the `loom-session` skill or the dashboard's Conversations page, because only the person knows which line of
work they are resuming. `LOOM_SESSION_BRIEF_PRIMER=on` adds a primer line naming up to three of the
project's saved briefs.

## Workstreams

A workstream is named work that spans sessions, branches and clients: one session brief at
`work/<name>`, which every session bound to it saves to. In Claude Code and Codex (plugin 1.2.524 and
later, with a server that serves `session.brief_close`), the person binds a session by typing a switch as
the first line of a prompt:

| Switch                  | What it does                                                                                                                    |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `loom: work`            | lists the open workstreams you can read, most recently saved first (plugin 1.2.527 and later)                                   |
| `loom: work <name>`     | binds this session to the workstream, reopening it when it is closed; the agent gets its brief with the next prompt             |
| `loom: work new <name>` | starts the workstream and binds this session to it; a name that exists is refused, with who saved it last                       |
| `loom: work close`      | closes this session's workstream and unbinds the session, which saves to its branch's brief again; the workstream's brief stays |

Before the binding changes, the turns since the brief's last save go to the brief they belong to, so the
workstream the session leaves keeps them and the next one starts at the switch. A resume and a compaction
keep the binding, and a fork starts bound to its parent's workstream. The agent cannot set a workstream:
no op or tool binds one.

- **The list.** Each line names a workstream, marked `(this session)` when this session is bound to it;
  its last branch, with the repository when it is not this session's and the branch count when it has
  several; who saved it last, unless you did; how long ago; and the first line of its goal. It shows up
  to 10, then `(more not shown)`. This session's workstream is listed even when it is closed or older.
- **Where a session stands.** `loom: help` names this session's workstream, and says `(closed)` when it
  is. A resumed, compacted or forked session that is bound shows which workstream it continues; a fork
  also says that `loom: work new <name>` starts separate work, since the fork shares its parent's brief.
- **A pointer at start.** A new session on a branch other than the default, bound to none and on the
  record, is pointed at the workstream saved from this repository and branch in the last 30 days, when
  there is exactly one and the branch's own brief was not saved after it. The start names the line to
  type; it never binds the session.

- **Names.** Up to 60 lowercase letters, digits, `.`, `_` and `-`, starting and ending with a letter or
  digit; `new` and `close` are forms, not names. The switch lowercases the name and drops trailing
  punctuation. Prefix an issue number with its repository (`billing-812`, not `812`): two repositories
  that share a namespace can each have an issue 812. A name that does not exist is answered with up to
  three close names. Under a token bounded to one user, a workstream is that user's own, and another
  user's of the same name reads as missing.
- **Close and reopen.** A closed workstream reads as closed for everyone. Sessions still bound to it keep
  saving to it and do not reopen it. The turns before `loom: work close` can reach the brief just after
  it closes, and do not reopen it either. `loom: work <name>` reopens it, and says that its next steps
  may be out of date.
- **Which brief a save goes to.** `LOOM_SESSION_BRIEF_KEY`, when set, wins every save, and a workstream
  then only tags the session's memories with `work:<name>`. Otherwise a bound session saves to
  `work/<name>` and an unbound one to `auto/<project>/<branch>`.
- **Busy brief.** Right after loom: save, a compaction or another work switch, a work switch can
  answer that Loom is still saving the brief; send it again in a minute.
- **Where it fails.** A request that fails, or a binding the plugin cannot record, changes nothing on this
  machine, and the answer says why. Off the record, a work switch answers that it cannot look up or change
  workstreams. Cline answers that workstreams are not available. Against an older server, a work switch
  that closes or reopens, and the list, answer that workstreams need a newer Loom server, and the start
  points at no workstream.

## Hand work to a teammate

1. Commit and push what the teammate needs.
2. Save the brief under a key the teammate will recognise, such as `handoff/ledger-move`, with the
   `loom-session` skill. It records the commit, whether the checkout had uncommitted changes and whether a
   remote-tracking branch holds the commit. A `session.brief_save` call of your own needs `head_sha`, the
   full commit, for the dashboard to offer the link.
3. On the dashboard's Conversations page, open the brief, select the revision and choose **Copy handoff
   link**. Paste the link into the pull request or issue.
4. The teammate, with viewer access to the namespace, opens the link and chooses **Copy restore prompt**, or
   runs the `loom-session` skill on the link, which reads it with the teammate's own credentials.

The link pins one revision: later saves do not change what it shows, and deleting the brief makes it
unavailable ([hand off a revision](conversations-and-sessions.md#hand-off-a-revision)).

## Limits

- **No document lifecycle.** Loom has no plan, handoff or ticket document kind, and archives no document
  when a branch merges or a task closes. Delete a document that only held work in progress with
  `knowledge.delete`.
- **The project is the directory name.** The note's block and the default brief key use the base name of the
  git toplevel (`LOOM_PROJECT_NAME` overrides it). Two checkouts with the same directory name share one note
  when the same agent works them in one namespace, and the last write wins.
- **Briefs are bounded.** Each list section has a cap
  ([session limits](conversations-and-sessions.md#limits)), so the oldest decisions and done items fall off a
  long-running plan.
- **Concurrent saves merge** ([session limits](conversations-and-sessions.md#limits)). A save whose model
  call ran while another save landed is merged onto that save: both keep their decisions, dead ends and done
  items, and the later save's goal, status and next steps replace the earlier one's where it changed them.
- **Automatic saves follow recording.** With conversation recording off for the namespace, the plugins'
  compaction and session-end saves store nothing. A save the person asks for is stored.
- **Keys under a bounded token.** Under a token bounded to one user or session, a brief key is that owner's
  own ([session briefs](conversations-and-sessions.md#session-briefs)).

## Related

- [Conversations and sessions](conversations-and-sessions.md): session briefs, their revisions and handoff
  links.
- [Working memory and profiles](memory/working-memory-and-profiles.md): the blocks the note is stored in.
- [Tasks and decisions](tasks-and-decisions.md): inboxes, leases, statuses and decision records.
- [Knowledge documents](knowledge.md): documents, their sources and their deletion.
- [Claude Code plugin](integrations/claude-code.md#what-the-hooks-do) and [Codex plugin](integrations/codex.md):
  each hook and its switch.
