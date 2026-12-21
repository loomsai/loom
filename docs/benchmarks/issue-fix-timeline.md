# Issue fixes along a repository's timeline, with and without Loom

This benchmark works through each repository's issues in the order they were really fixed,
with the Loom plugin installed on the repository for the whole time and without it. It
compares what fixing the next issue costs, how long it takes and whether the issue is
resolved. Its tasks, measures, rules and predictions were fixed in
[`bench/issue_fix_timeline/preregistration.txt`](../../bench/issue_fix_timeline/preregistration.txt)
before any session of this benchmark ran, and
[`preregistration-errata.txt`](../../bench/issue_fix_timeline/preregistration-errata.txt)
beside it corrects that text. The numbers are in [results](results.md#issue-fix-timeline).

## What runs

- **Tasks.** 153 issue fixes in eight public Python repositories: pylint-dev/pylint 30,
  sympy/sympy 27, pydata/xarray 21, django/django 19, pytest-dev/pytest 18, python/mypy 16,
  psf/black 13 and astropy/astropy 9. Each is a real bug report with its merged fix. Inside a
  repository the tasks are ordered by the time of their base commit, and each task's checkout
  already holds the fixes of the tasks before it. 149 tasks are graded. 90 are marked
  multi-file (the merged fix changes two or more source files) and 23 long (the tasks of the
  [long-task benchmark](issue-fix-long.md)). `bench/issue_fix_timeline/tasks.json` lists every
  task with its repository, position, marks and commits. A task's id ends in the number of
  its bug report: an issue of the repository, a pull request where `pr` precedes the number
  (twelve tasks), or for django/django a ticket of that project's own tracker.
- **Arms.** No Loom: the agent with no plugin. Loom: the same agent with the Loom plugin of the
  pinned commit at the product's defaults, with no option beside the server's address, so
  the plugin sends the session's turns and writes its working-memory note. Both arms use
  `claude-sonnet-5-5` and no other model. The errata names the pin.
- **A session.** One headless Claude Code run with one prompt: the issue's text, with no hint.
  For twelve tasks the text is the bug report as the fixing pull request's description
  states it, with the links to the fix removed.
  The harness, which is not in this repository, runs it in its own container on the
  repository at the task's base commit with the project installed, code hosts blocked and web
  tools off, for at most one hour. Every session starts with a cold prompt cache.
- **Order.** Step i of a repetition runs the i-th task of every repository that has one: 30
  steps. A task's two sessions run in the same step, and a step starts only when every session
  of the step before it has ended and the rows of its namespaces have stopped changing. Two
  repetitions, 612 sessions, at most five at a time. The arm that starts alternates by
  position and flips in the second repetition.
- **Loom.** The server runs from the pinned commit with the settings of the long-task
  benchmark, which the published settings file lists: no model reads what a session sends,
  the caches and answer stores the pre-registration names are off or emptied before every
  step, and nothing re-indexes during the run. Two caches the server's process keeps of its
  model's replies in memory search live for a repetition. The code index holds
  each task's repository at its base commit with no history of the code host. Memory is one
  namespace a repository in a repetition, empty at the start, with no warm-up: the first
  session of a repository meets an empty namespace.
- **What a namespace gathers.** A fix record for each session whose tests passed on its
  change, three rows a repository (test cost, command conventions, command cost), the
  working-memory note, which each session overwrites, and passages of each session's prompt
  and replies, stored by its end-of-session hand-over. A later session of the repository can
  be handed any of these in the text of its hooks.

## What is measured

- **Dollars.** The whole bill: the agent's model dollars and, for the Loom arm, every model
  dollar the server spent.
- **Seconds.** From the agent's start to its end. Model requests are counted beside them.
- **Resolved.** The task's hidden tests pass on the session's patch in a fresh install of the
  repository at the base commit. An empty patch, or one that does not apply, is graded and
  not resolved.
- **A session that counts.** It is valid: the agent ran to its own end inside the hour, its
  first model request read no cached token, and the model refused none of its requests for
  the credential. And it is not set aside. A session is set aside, with the other arm's
  session of its task and repetition, when its record shows a read of the code host's
  history, a commit later than the base commit, a web tool, a request to a code host that
  was not blocked, a request to the package index that names the task's own project, a
  request to Loom from the arm without it, or a Loom session outside its plugin pin or
  namespace. A session whose agent started is never run again.

## How a result is read

Every figure is Loom over no Loom, less one, on the task-repetitions that count in both arms.
Its interval is a bootstrap over tasks inside their repositories, 10,000 draws. Beside it
stands an exact one-sided sign-flip test over the repositories, each giving one value.

- **Primary.** Dollars per resolved issue is "shown lower" when it is 10% lower or more, its
  interval lies below zero and the test over repositories gives p below 0.025.
- **Beside it, with no verdict word.** Seconds per resolved issue, dollars, seconds and
  requests a session, and the issues each arm resolved.
- **Along the timeline.** Each repository's order is cut into a first third, a last third and
  the tasks between: 50, 53 and 50 tasks. "Loom's reading improves along the timeline" is
  shown when dollars a session read five points or more lower in the last third than in the
  first, with the interval of that difference below zero and p below 0.025.
- **The instrument's own spread.** The arm without Loom in the second repetition over the
  same arm in the first. A per-session figure that lies inside that interval is called
  "inside the instrument's spread".
- **With no verdict word, whatever they read.** The multi-file tasks, the long tasks and each
  repository alone.

Sessions of the Loom arm in one repository depend on each other, so the bootstrap over tasks
understates the spread of a whole timeline; the test over repositories is there for that.
With eight repositories it has little power, and a true effect near the bar can read "not
shown".

## Files

| File                                                  | What it holds                                                                                                       |
| ----------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| `bench/issue_fix_timeline/preregistration.txt`        | What was fixed before any session ran, with the predictions, byte for byte                                          |
| `bench/issue_fix_timeline/preregistration-errata.txt` | Its corrections, the pin and the SHA-256 of the reader, also written before any session ran                         |
| `bench/issue_fix_timeline/tasks.json`                 | The 153 tasks: repository, position, graded, multi-file, long, commits                                              |
| `bench/issue_fix_timeline/read.py`                    | Reads the rows and prints every figure and verdict; its bytes are the ones the errata names                         |
| `bench/results/issue_fix_timeline_sessions.tsv`       | One row for each of the 612 sessions: arm, repetition, state, dollars, seconds, requests, grade, rows held at start |
| `bench/results/issue_fix_timeline.txt`                | The result as the run's own reader printed it                                                                       |
| `bench/results/issue_fix_timeline_settings.txt`       | Every server setting that differs from the product's default, as the run printed the list before its first session  |
| `bench/results/issue_fix_timeline_hook_text.tsv`      | One row a valid Loom session: each kind of text its hooks handed it, and when its hand-over was stored              |

Read the rows:

```sh
python3 bench/issue_fix_timeline/read.py bench/results/issue_fix_timeline_sessions.tsv bench/issue_fix_timeline/tasks.json
```

The output is `bench/results/issue_fix_timeline.txt`, byte for byte.

## Limits

- Single-prompt sessions: no follow-up turn, no review round, no task spread over several
  sessions. Eight Python repositories, one model, one agent CLI version.
- Most of these issues are short for this model: in this run the median session without
  Loom made five to seven model requests in seven of the eight repositories. The long tasks
  are read apart.
- A task's position is also the date of its fix, and the Loom arm differs by the whole
  product: the code index, the hooks' text and the memory. A reading that changes along the
  timeline is not shown to come from the memory alone.
- The arm without Loom carries nothing from one task to the next. A developer without Loom
  remembers the repository; an agent without a memory does not.
- No model reads a session on this server, and the code index holds no history of the code
  host. A deployment that leaves both on stores more and spends more than the Loom arm does
  here.
- A fix record states the change its own session made, and a passage holds what its session
  wrote, also about a change whose tests failed. Neither is the fix that was merged.
- Earlier stages of this series ran sessions of both arms on these tasks. The 10% bar, the
  marks and the predictions were set knowing those results. The list of tasks was not, apart
  from three tasks that earlier stages had taken out of the pool, two of them by a choice
  made on what Loom did.
- The repositories are in the model's training data, and the model may have met some of the
  fixes. Both arms share that.
- The harness that ran the sessions is not in this repository, and the sessions' transcripts
  are not published: they hold the repositories' code. The rows, the reader, the task list,
  the pre-registration and its errata are what can be checked here.
