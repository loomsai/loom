# Long-task issue fixes with and without Loom

This benchmark runs a coding agent on long issue-fix tasks twice, with the Loom plugin and
without it, and compares what a session costs, how long it takes and whether it resolves the
issue. Its tasks, measures and decision rule were fixed in
[`bench/issue_fix_long/preregistration.txt`](../../bench/issue_fix_long/preregistration.txt)
before any session ran. The numbers are in [results](results.md#long-task-issue-fixes).

## What runs

- **Tasks.** 23 issue fixes in six public Python repositories. Each is a task that an earlier
  session without Loom classified as long: that session made 15 or more model requests. The
  tasks form two groups that are read apart. The older group (5 tasks, one repository) has
  fixes merged early enough that the model may have met them in training. The newer group
  (18 tasks) has fixes merged later. The pre-registration gives the boundary. `bench/issue_fix_long/tasks.json` lists every
  task with its repository, group and source.
- **Arms.** No Loom: the agent with no plugin. Loom: the same agent with the Loom plugin of the
  pinned commit at its defaults (hooks and tools), except that conversation capture and
  working memory are off (`LOOM_CAPTURE_CONVERSATIONS=false`, `LOOM_WORKING_MEMORY=off`), so
  no chat turn and no end-of-session note is stored. Both arms use `claude-sonnet-5-5` and no
  other model.
- **A session.** One headless Claude Code run with one prompt: the task's repository, base
  commit and issue text, with no hint. The harness, which is not in this repository, runs it
  in its own container on the repository at the base commit with the project installed, code
  hosts blocked and web tools off, for at most one hour. Every session starts with a cold
  prompt cache.
- **Order.** One uncounted warm-up of the Loom arm on every task, then five counted
  repetitions of both arms on every task: 253 sessions, five at a time. The task order comes
  from a seed, and the arm that goes first alternates by task and flips on even repetitions.
- **Loom.** The server runs from the pinned commit. The pre-registration lists every setting
  that differs from the product's default, among them the caches switched off so that no
  session is served what an earlier one left. The code index holds each task's repository at
  its base commit with no history of the code host. Each repetition has new memory
  namespaces, one a repository for the newer group and one a task for the older group. A
  namespace starts with at most three rows: the ones the plugin itself stored for the
  repository in the warm-up (test cost, command conventions, command cost).

## What is measured

- **Dollars.** The whole bill. A session's dollars are its agent's model dollars and, for the
  Loom arm, the server's own model dollars, read from the server's usage ledger and placed in
  the session that caused them.
- **Seconds.** Wall time of the agent's run, as the harness measured it. Installing the
  project and collecting the patch are outside it.
- **Resolved.** The harness's grader applies the session's patch and the task's tests to a
  fresh install of the repository at the base commit. The issue is resolved when every test
  the fix must turn green passes and every test that passed before still passes. A patch that
  does not apply, or no patch, is graded and not resolved. 19 of the 23 tasks are graded; the
  other four are in the per-session measures only.
- **A session that counts.** It ended normally, its first model request read no cached
  token, the model refused none of its requests for the credential, and the fairness audit
  gives no reason against it. The pre-registration's reasons are: an operation or an argument
  that reads the code host's history or names a pull request, an issue or a commit; a commit
  later than the base commit; a web tool; a code host that was not blocked; and a request to
  Loom from the arm without it. The harness's audit also sets a session aside when it asks
  the package index for the project's own release. The pre-registration does not list that
  reason; the results say where it applied.

## How a result is read

Each group is read alone, with a percentile bootstrap over its distinct tasks.

- **Older group.** Dollars per resolved issue is "shown" when it is 10% lower or more with an
  interval whose upper end is below zero. Seconds per resolved issue is read the same way at
  20%.
- **Newer group.** Few sessions resolve these tasks, so the verdict is on seconds a session at
  10%. Dollars a session is worded lower, level or higher by its interval. The per-resolved
  figures are printed without a verdict.

"Shown" is this benchmark's word. It is weaker than the pass of the repository's
[paired gate](methodology.md#the-verdict), which asks for a paired sign-flip test below 50
clusters. Five tasks cannot reach that test's threshold, so the reader prints the exact
sign-flip p beside each verdict.

## Files

| File                                              | What it holds                                                                                                                                                             |
| ------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `bench/issue_fix_long/preregistration.txt`        | What was fixed before any session ran, byte for byte                                                                                                                      |
| `bench/issue_fix_long/preregistration-errata.txt` | Sentences of it that its last check found wrong                                                                                                                           |
| `bench/issue_fix_long/preregistration-full.txt`   | The full text, with the prediction made before the run                                                                                                                    |
| `bench/issue_fix_long/tasks.json`                 | The 23 tasks: repository, group, graded or not, source                                                                                                                    |
| `bench/results/issue_fix_long_hook_text.tsv`      | The same sessions: first-request prompt tokens, each hook's runs and the characters of context it gave, the pre-tool hook's answers and rewritten inputs, Loom tool calls |
| `bench/results/issue_fix_long_sessions.tsv`       | One row a counted session: arm, repetition, dollars, seconds, requests, grade                                                                                             |
| `bench/results/issue_fix_long.txt`                | The result as the run's own reader printed it                                                                                                                             |
| `bench/issue_fix_long/read.py`                    | Reads the rows and prints every figure and verdict                                                                                                                        |

Read the rows:

```sh
python3 bench/issue_fix_long/read.py bench/results/issue_fix_long_sessions.tsv bench/issue_fix_long/tasks.json
```

The rows hold seconds to a tenth and the run's reader worked on hundredths, so a seconds
figure from `read.py` can differ from `issue_fix_long.txt` in its last printed digit.

## Limits

- The older group is one repository, and the model may have met its fixes in training. Both
  arms share that, but it limits what the group says about other repositories.
- The newer group rests on few resolved sessions, so it measures cost and time a session, not
  cost per solved task.
- The server's settings are not the product's defaults, and the pre-registration lists each
  one. Caches and background indexing are off so that repeated sessions of one task stay
  independent. Three settings are on where the default is off or narrower, among them the
  prose search of long bug reports, which shapes the pointers the prompt hook writes.
  Embeddings come from a local model.
- Tasks of one repository sit at different base commits and, in the newer group, share a
  memory namespace, so a session can be handed what a session on a later commit stored.
- The harness that ran the sessions is not in this repository, and the sessions' transcripts
  are not published: they hold the repositories' code. The rows, the reader, the task list and
  the pre-registration are what can be checked here.
