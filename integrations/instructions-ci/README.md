# instructions-ci — Loom's rules PR for a repository

`loom-instructions.yml` is a GitHub Actions workflow for a repository whose
`AGENTS.md` or `CLAUDE.md` should carry the rules people stated in Loom
sessions. Once a week it keeps one pull request open on the
`loom/instructions` branch with the rules Loom has for the repository, and it
records what reviewers decide: a rule deleted from the PR, a closed PR, a
line kept that Loom proposed to remove. It never commits to the default
branch, and it never force-pushes over a person's commit. It runs the Claude
Code plugin's `bin/loom-instructions.mjs` with `--ci`, the script the
`loom-promote` skill runs on a developer's machine
([repository instruction files](../../docs/features/memory/repo-instructions.md)).

`memory.instructions_plan` and `memory.instructions_sync`, the ops it calls,
are experimental. `tests/unit/test_instructions_ci.py` runs each job's script
against a local git origin, with a stub gh that prints gh 2.87's JSON fields
and applies `--jq` with the system jq.

## Setup

Copy `loom-instructions.yml` to `.github/workflows/loom-instructions.yml`, set
its `push:` branch to your default branch, then:

1. In the repository's **Settings → Actions → General**, turn on **Allow
   GitHub Actions to create and approve pull requests** (off by default).
2. With the default `GITHUB_TOKEN`, the PR's own checks wait for one approval
   click by a person with write access, since GitHub starts no workflow for a
   push made with that token. To run the checks without that click (and on
   GitHub Enterprise Server), use one of:
   - a GitHub App installed on this repository with **Contents** and **Pull
     requests** write: its client ID as the `LOOM_APP_CLIENT_ID` variable and
     its private key as the `LOOM_APP_PRIVATE_KEY` secret. The workflow mints
     a token each run, asking for those two permissions only (an App token
     you store yourself expires within an hour). The App ties the bot to no
     person's account and works where the organisation disallows
     fine-grained personal access tokens.
   - a fine-grained personal access token with `contents: write` and
     `pull-requests: write`, as the `LOOM_PR_TOKEN` secret.

   The App wins when both are set. A set `LOOM_APP_CLIENT_ID` with a missing
   or wrong private key fails the job before the checkout; the workflow never
   falls back to another identity.

3. Add a `LOOM_API_KEY` secret: a namespace token (not one limited to one
   user) with writer on every namespace in `LOOM_NAMESPACES`. The plan reads
   them; the sync and the reviews write them. For example:

   ```bash
   loom mint-token --subject loom-instructions-ci --org <org> --namespaces <ns> --roles writer
   ```

   Add `LOOM_BASE_URL`, `LOOM_ORG` and `LOOM_NAMESPACES` (a comma-separated
   list) as repository variables. A viewer-only token makes the sync and
   review jobs fail with the `not_writable` line, which names the namespace.

4. Set `LOOM_REF` in the workflow to the commit of the Loom release you run
   (its release page lists the commit). The workflow refuses anything but a
   40-character SHA: the script is versioned with the server it talks to,
   and a branch or tag can move under a green run.
5. A Loom server the GitHub-hosted runners cannot reach needs a self-hosted
   runner (version 2.327.1 or later when the App is set: the App step runs on
   Node 24), or the `loom-promote` skill on a developer's machine instead.
   The runner needs Node, gh and git 2.38 or later (the workflow runs
   `git merge-tree --write-tree`).
6. Route `AGENTS.md` to the people who own the rules with CODEOWNERS.
7. Once the variables and secrets above are in place, turn the workflow on:
   set the repository variable `LOOM_INSTRUCTIONS_ENABLED` to `true`. Without
   it no job runs, so the workflow makes no Loom call, push, PR or comment.
   Setting it to anything else, or deleting it, turns the workflow off again.
   Turning it on starts nothing by itself: the next push that touches an
   instruction file syncs, and the plan runs on Monday or from **Run
   workflow**.

LOOM_TARGET defaults to the instruction file your agents load; a repository
with none gets `AGENTS.md`. Set the `LOOM_TARGET` variable to edit another
file the agents load.

## What each job does

| Job           | Runs on                                                     | What it does                                                                                                                                                                                               |
| ------------- | ----------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `sync`        | a push to the default branch that touches a rule file       | records which rules the default branch holds, so sessions in the repository stop receiving the memories its files already state                                                                            |
| `plan`        | Monday 06:17 UTC, or **Run workflow** on the default branch | opens or updates the rules PR; closes it when Loom has nothing to change; reviews a closed rules PR no `closed` job reviewed                                                                               |
| `closed`      | a rules PR closed or merged                                 | records what a person declined by closing, then deletes the branch; for another branch's PR into the default branch that a person closed unmerged, declines the Loom lines it added on a best-effort basis |
| `synchronize` | a push to `loom/instructions`                               | when the push holds a person's commit, records the rules they deleted from the PR and the removals they undid                                                                                              |

`loom-instructions` exits **0** when it is done, nothing to change included;
**2** on configuration or a wrong request (no namespace, a token that cannot
write, a server without the ops); **3** when the target file changed while
Loom planned or cannot be edited safely (over 256 KiB, not UTF-8, a private
key block); **1** on anything else, such as a server that does not answer.
A non-zero exit fails the job before it pushes or comments.

Each commit the workflow makes is authored and committed by
`loom-instructions@users.noreply.github.com` and carries the trailer
`Loom-Instructions: plan <default-branch commit>`. Any other commit on the
branch is a person's, except the merge or rebase GitHub's **Update branch**
button makes.

## Reviewing the PR

- To refuse one rule, delete its line from the PR and merge the rest. To keep
  a line Loom proposed to remove, put it back in the PR.
- Closing the PR declines every rule it added and keeps every line it
  proposed to remove. Loom does not offer them again unless the memory
  changes; to offer one again, someone with writer access to its namespace
  tells their agent "undecline `<marker>`".
- To see where a rule came from, paste its `loom:` marker into the search of
  the dashboard's Memories page.
- When a week brings nothing new, the workflow leaves the open PR alone: no
  push, no new review request. A changed PR description (the days each rule
  was served) is edited in place.
- Once a person pushes a commit to the branch (an edit, a rebase, a merge that
  resolved a conflict), the workflow comments once and stops rewriting it:
  merge or close it, and the next week's run starts a fresh PR. GitHub's
  **Update branch** button is not a person's commit.

## Closes the workflow reads

- A close by a bot or another app records nothing, and the next weekly run
  opens a fresh PR with the same rules. Still exclude the
  `loom/instructions` branch from stale bots.
- GitHub runs no workflow for a PR with a merge conflict. A Loom PR closed in
  that state, or whose `closed` job failed, is reviewed by the next weekly
  run. A closed Loom PR is reviewed once, even when its branch was deleted.
- Closing your own rules PR (from `loom-promote`) declines the rules it added
  from `LOOM_NAMESPACES`; tell the agent you closed it to record the rest,
  such as rules from your personal namespace, which the CI token cannot
  write.
- The workflow trusts its hidden markers (`reviewed`, `bot-closed`,
  `hands-off`) only in comments its own identity wrote: the token it runs
  with, the GitHub App's bot when the App is set, or the repository's
  `github-actions` bot. A marker anyone else posts is read as absent.
  Switching between the App, a PAT and the default token, or replacing the
  App or the PAT, makes the markers the old identity wrote read as absent
  (those the `github-actions` bot wrote keep counting): the newest closed Loom
  PR is reviewed once more, and if the workflow had closed it, the rules it
  carried are declined.

## Security

Every action is pinned to a full commit SHA, with its version in a comment.
The workflow grants no permission at the top and each job only what it needs:
`contents: read` for `sync` and `synchronize`, `contents: write` and
`pull-requests: write` for `plan` and `closed`. Event values reach the
scripts through `env`, never through an expression inside a script. The jobs
run for pull requests from this repository only (`pull_request`, never
`pull_request_target`), so a fork's PR never reaches a token that can write.
The Loom checkout keeps no credentials; the instruction files go to Loom with
secrets replaced by `[redacted]`, as from the plugin.
