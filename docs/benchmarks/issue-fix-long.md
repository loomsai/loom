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

## The tasks

A task's id is its repository and the number of its bug report: an issue of the repository,
or for one task (`pr` before the number) the pull request whose description is the report.
The session's checkout is the repository at the commit under "Starts from", and the fix is
the merged pull request whose commit is under "Fix commit". The
[issue-fix timeline](issue-fix-timeline.md) runs the same 23 tasks from the same commits;
`bench/issue_fix_timeline/tasks.json` holds both commits of each task in full.

| Task                       | Bug report                                                       | Fix                                                                   | Starts from                                                                                          | Fix commit                                                                                           |
| -------------------------- | ---------------------------------------------------------------- | --------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------- |
| `astropy__astropy-18914`   | [issue 18914](https://github.com/astropy/astropy/issues/18914)   | [pull request 20716](https://github.com/astropy/astropy/pull/20716)   | [`5489952f1a`](https://github.com/astropy/astropy/commit/5489952f1a75cee5bf13afaeb51cb5655bc8ccbb)   | [`4843904c67`](https://github.com/astropy/astropy/commit/4843904c67ff839f8105c68b304af543f4821c48)   |
| `astropy__astropy-8946`    | [issue 8946](https://github.com/astropy/astropy/issues/8946)     | [pull request 20509](https://github.com/astropy/astropy/pull/20509)   | [`056fbf3da4`](https://github.com/astropy/astropy/commit/056fbf3da4e67049ad6a511e732b2c5bb648b8b4)   | [`28615b3fae`](https://github.com/astropy/astropy/commit/28615b3fae87d592c753ab3c2b6ebc218ffbb39e)   |
| `psf__black-3855`          | [issue 3855](https://github.com/psf/black/issues/3855)           | [pull request 5434](https://github.com/psf/black/pull/5434)           | [`52ab313a6c`](https://github.com/psf/black/commit/52ab313a6c506620eb96595a03b4a02554c138f2)         | [`1e6d48e437`](https://github.com/psf/black/commit/1e6d48e43718ca534da4da600c9f591e949b2c17)         |
| `psf__black-3926`          | [issue 3926](https://github.com/psf/black/issues/3926)           | [pull request 5427](https://github.com/psf/black/pull/5427)           | [`5f4516d267`](https://github.com/psf/black/commit/5f4516d267e705f73a648a713cf1b25cb0c9d019)         | [`42047e102f`](https://github.com/psf/black/commit/42047e102f6df3847a14524c875e02b00a8f0c6b)         |
| `psf__black-4231`          | [issue 4231](https://github.com/psf/black/issues/4231)           | [pull request 5516](https://github.com/psf/black/pull/5516)           | [`3f61e7d2b0`](https://github.com/psf/black/commit/3f61e7d2b0d75ae8cd3f73d5694b0b83baf0049f)         | [`6112e64586`](https://github.com/psf/black/commit/6112e64586f2cd0bc09c8ed5ee67ea4b7eb866e6)         |
| `pydata__xarray-10338`     | [issue 10338](https://github.com/pydata/xarray/issues/10338)     | [pull request 11638](https://github.com/pydata/xarray/pull/11638)     | [`ede38e513f`](https://github.com/pydata/xarray/commit/ede38e513f648eaf38fc5acf5ad03fba05c35d8d)     | [`5bf7aa271c`](https://github.com/pydata/xarray/commit/5bf7aa271cc4660aa5768af9d2178042cfc03cd4)     |
| `pylint-dev__pylint-11295` | [issue 11295](https://github.com/pylint-dev/pylint/issues/11295) | [pull request 11303](https://github.com/pylint-dev/pylint/pull/11303) | [`d10ab053fc`](https://github.com/pylint-dev/pylint/commit/d10ab053fca01fcc1e69d82cb29ce16fc6eab050) | [`5fccce7093`](https://github.com/pylint-dev/pylint/commit/5fccce7093f964b0b7a5c7f847e4e5754acc534b) |
| `pylint-dev__pylint-9126`  | [issue 9126](https://github.com/pylint-dev/pylint/issues/9126)   | [pull request 11577](https://github.com/pylint-dev/pylint/pull/11577) | [`7c9992f7d6`](https://github.com/pylint-dev/pylint/commit/7c9992f7d6d5640dae4f2aa1adab07bfeea5e2cb) | [`1d73ad3c58`](https://github.com/pylint-dev/pylint/commit/1d73ad3c58fe90be9ef5c8df72009c0d758c28b3) |
| `python__mypy-11347`       | [issue 11347](https://github.com/python/mypy/issues/11347)       | [pull request 22011](https://github.com/python/mypy/pull/22011)       | [`e3003dd876`](https://github.com/python/mypy/commit/e3003dd8761c9d66553039ca88c84cd56b46737b)       | [`f501cd0b7a`](https://github.com/python/mypy/commit/f501cd0b7ab673daef6a0bcf1859656f1616ae3e)       |
| `python__mypy-12358`       | [issue 12358](https://github.com/python/mypy/issues/12358)       | [pull request 22180](https://github.com/python/mypy/pull/22180)       | [`2a8d6ab34e`](https://github.com/python/mypy/commit/2a8d6ab34e5d38b41f32e245559ba94d0a22342e)       | [`45b9b1d03e`](https://github.com/python/mypy/commit/45b9b1d03ed704ecc245b9636a3e63cbd8aa57a3)       |
| `python__mypy-12776`       | [issue 12776](https://github.com/python/mypy/issues/12776)       | [pull request 21651](https://github.com/python/mypy/pull/21651)       | [`7a45d25581`](https://github.com/python/mypy/commit/7a45d255818e972b293825d701393732b971c4b3)       | [`e68ecefd18`](https://github.com/python/mypy/commit/e68ecefd1884f7e53e8ac45f0373e60c717e4753)       |
| `python__mypy-19110`       | [issue 19110](https://github.com/python/mypy/issues/19110)       | [pull request 21518](https://github.com/python/mypy/pull/21518)       | [`3a969d1af8`](https://github.com/python/mypy/commit/3a969d1af84cdda459f5403e15a978d4ed67b46c)       | [`9b96cbe2a8`](https://github.com/python/mypy/commit/9b96cbe2a81e2844be5fc329f28afaf863680810)       |
| `python__mypy-20608`       | [issue 20608](https://github.com/python/mypy/issues/20608)       | [pull request 20610](https://github.com/python/mypy/pull/20610)       | [`fb0845d66f`](https://github.com/python/mypy/commit/fb0845d66f10ec220e7ec69be98a2671527884d9)       | [`61b3b5dd5f`](https://github.com/python/mypy/commit/61b3b5dd5f8d5e80c980d76c38e092f7020ed656)       |
| `python__mypy-21102`       | [issue 21102](https://github.com/python/mypy/issues/21102)       | [pull request 21639](https://github.com/python/mypy/pull/21639)       | [`3179030edc`](https://github.com/python/mypy/commit/3179030edcee070153b29cf21e06a0966beb088c)       | [`24335663f5`](https://github.com/python/mypy/commit/24335663f560c3e2b1311464f0edd80e88ea5ff8)       |
| `python__mypy-21273`       | [issue 21273](https://github.com/python/mypy/issues/21273)       | [pull request 21294](https://github.com/python/mypy/pull/21294)       | [`4c68d1b5bd`](https://github.com/python/mypy/commit/4c68d1b5bd18766c950e95f943daaf0e66ea8303)       | [`2b136f05a5`](https://github.com/python/mypy/commit/2b136f05a53424b93c4bc9f481d6d4bb5e966151)       |
| `python__mypy-21528`       | [issue 21528](https://github.com/python/mypy/issues/21528)       | [pull request 21535](https://github.com/python/mypy/pull/21535)       | [`e61adeaa67`](https://github.com/python/mypy/commit/e61adeaa67d0cdf4b177b835aa17a57de8e1f18e)       | [`21e2859b7f`](https://github.com/python/mypy/commit/21e2859b7f7956f8587a172e517ce7b265edb563)       |
| `python__mypy-21866`       | [issue 21866](https://github.com/python/mypy/issues/21866)       | [pull request 21888](https://github.com/python/mypy/pull/21888)       | [`1dab3c5f3d`](https://github.com/python/mypy/commit/1dab3c5f3d4cf8a3df88e5bcccfd6f3194fbd66f)       | [`44c0d9f1ef`](https://github.com/python/mypy/commit/44c0d9f1efc39af78da28fced51261b022252fec)       |
| `sympy__sympy-16498`       | [issue 16498](https://github.com/sympy/sympy/issues/16498)       | [pull request 31021](https://github.com/sympy/sympy/pull/31021)       | [`71230155ce`](https://github.com/sympy/sympy/commit/71230155ce20818370c6fe9e28cc7d23cb984e31)       | [`18d97299cb`](https://github.com/sympy/sympy/commit/18d97299cbe7f450ebafe8efb256d3df98c7fcc4)       |
| `sympy__sympy-23983`       | [issue 23983](https://github.com/sympy/sympy/issues/23983)       | [pull request 30605](https://github.com/sympy/sympy/pull/30605)       | [`998fbe45fc`](https://github.com/sympy/sympy/commit/998fbe45fcff8947ff4fa4f920cc16548d0c08c1)       | [`30eb1f6c84`](https://github.com/sympy/sympy/commit/30eb1f6c84198b851a43337c4fdfe75ddd303f90)       |
| `sympy__sympy-30268`       | [issue 30268](https://github.com/sympy/sympy/issues/30268)       | [pull request 30275](https://github.com/sympy/sympy/pull/30275)       | [`48b80f446e`](https://github.com/sympy/sympy/commit/48b80f446e32c88b60a79f0fce01b90e9cdd5703)       | [`bc9a0f2e6e`](https://github.com/sympy/sympy/commit/bc9a0f2e6e39b7b6ba32528417992cfdfc62e076)       |
| `sympy__sympy-30387`       | [issue 30387](https://github.com/sympy/sympy/issues/30387)       | [pull request 30392](https://github.com/sympy/sympy/pull/30392)       | [`13f2aa6350`](https://github.com/sympy/sympy/commit/13f2aa63503e27984fde581fcc7bfad31795d17d)       | [`e0e25c8eaa`](https://github.com/sympy/sympy/commit/e0e25c8eaab46155ee7c35c783e3f6f41e147b9b)       |
| `sympy__sympy-30714`       | [issue 30714](https://github.com/sympy/sympy/issues/30714)       | [pull request 30715](https://github.com/sympy/sympy/pull/30715)       | [`4a62acbde5`](https://github.com/sympy/sympy/commit/4a62acbde58cabed69be427447e718dab8a1aea4)       | [`71e7c5055a`](https://github.com/sympy/sympy/commit/71e7c5055a305735cbe6cd086ae8bfd51b40be2c)       |
| `sympy__sympy-pr30601`     | [pull request 30601](https://github.com/sympy/sympy/pull/30601)  | [pull request 30601](https://github.com/sympy/sympy/pull/30601)       | [`5199eff1ff`](https://github.com/sympy/sympy/commit/5199eff1ff7e07ae38d81db6fcae6b0541d66124)       | [`be5df6064e`](https://github.com/sympy/sympy/commit/be5df6064ea0d10ee7cae7a517270d1766f6ed56)       |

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
| `bench/issue_fix_long/by_task.py`                 | Reads the rows and prints each task's dollars and seconds by arm, for [the task-by-task tables](results.md#long-tasks-task-by-task)                                       |
| `bench/issue_fix_long/run.py`                     | Runs a session of either arm in a container and adds its row ([run it yourself](#run-it-yourself))                                                                        |
| `bench/issue_fix_long/Dockerfile`                 | The sandbox image of `run.py`, its base images pinned by digest                                                                                                           |
| `bench/issue_fix_long/agent-cli/`                 | The agent CLI's version, locked with its packages' hashes and bound by `bind-native.cjs`                                                                                  |
| `bench/issue_fix_long/pip-requirements.txt`       | The pip of the sandbox's virtualenv, pinned by hash                                                                                                                       |
| `bench/issue_fix_long/manual.yaml`                | What a session of `run.py` is told about its checkout                                                                                                                     |
| `bench/issue_fix_long/read.py`                    | Reads the rows and prints every figure and verdict                                                                                                                        |

Read the rows:

```sh
python3 bench/issue_fix_long/read.py bench/results/issue_fix_long_sessions.tsv bench/issue_fix_long/tasks.json
```

The rows hold seconds to a tenth and the run's reader worked on hundredths, so a seconds
figure from `read.py` can differ from `issue_fix_long.txt` in its last printed digit.

## Run it yourself

`bench/issue_fix_long/run.py` runs a session of either arm on any of the 23 tasks and adds a
row in the format of the committed sessions file, so `by_task.py` reads its output once a
repetition has a row in both arms. It needs Docker, Python 3.10 or later, a model key and
this repository checked out, and for the Loom arm `make` and Docker Compose 2.34 or later;
it imports nothing outside the standard library. A session spends model money: the dollars
column of
[the task-by-task tables](results.md#long-tasks-task-by-task) shows what the published
sessions cost. The examples keep their files under `var/`, which git ignores: a key or a
token under another path of the checkout can be committed by mistake.

Without Loom:

```sh
python3 bench/issue_fix_long/run.py image
python3 bench/issue_fix_long/run.py session --task psf__black-4231 --arm none --out var/runs --dry-run
python3 bench/issue_fix_long/run.py session --task psf__black-4231 --arm none --out var/runs \
    --api-key-file var/key.txt
```

- `image` builds the sandbox every session runs in: Python 3.12, the agent CLI 2.1.332, git
  and a compiler.
- `--dry-run` spends nothing and keeps nothing. It makes the container, checks the
  repository out at the task's base commit as one commit, installs it with what its tests
  import, and closes the code hosts to the container.
- A session then gives the agent the bug report, as the code host serves it at that moment,
  and one hour. Under `var/runs/<task>/<arm>-<repetition>/` it keeps the prompt, the
  install's log, the agent's stream and the patch against the base commit, and it adds one
  row to `var/runs/sessions.tsv`. A session whose stream does not end in the agent's
  successful result with its bill (the hour ran out, the key was refused, a provider failed)
  gets no row, and its folder stays: the same task, arm and repetition is never run over,
  so remove the folder to run a failed one again.

With Loom, the server holds each task's repository at its base commit:

```sh
make bootstrap
python3 bench/issue_fix_long/run.py settings >> .env
make dev
curl --retry 30 --retry-all-errors --silent --output /dev/null localhost:7777/v1/health
python3 bench/issue_fix_long/run.py index --task psf__black-4231
python3 bench/issue_fix_long/run.py session --task psf__black-4231 --arm loom --out var/runs \
    --api-key-file var/key.txt
python3 bench/issue_fix_long/by_task.py var/runs/sessions.tsv
```

- `settings` prints the lines the stack's `.env` needs, and a later line of `.env` wins over
  an earlier one: one org, one code namespace and one clone a task, auth on, the local
  embedder, and the server settings of `bench/issue_fix_long/preregistration.txt` that
  decide what a session is served (the caches and the code trace log off, and the workers
  that fetch or re-index a repository off, so an index stays at its commit).
  Append them before the stack's first start: the embedder's width is fixed when the
  tables are made. A task has its own org because the server takes the first index of a
  repository in an org as the repository's trunk and any other as a branch of it, and
  several tasks share a repository.
- The `curl` line waits for the server, which builds and migrates on its first start.
- `index` works in the server's container (`--server`, `loom-server` for `make dev`). It
  clones the task's repository, cuts the clone at the base commit so the server holds no
  later commit, and indexes it with embeddings. It then restarts the server's container
  and waits for the index's graph statistics (file ranks, the map between tests and
  sources), which the server computes when its workers start and find an index without
  them: run one `index` at a time, and no session beside it. Last it writes a token under
  `var/issue-fix-long/tokens/` (`--tokens`) that names this task's code namespace and a
  memory namespace of its own, and no other task's. An index that stops can be run again:
  it goes on from the files it has.
- `--arm loom` puts the container on the server container's Docker network and loads this
  checkout's plugin (`--plugin-dir` names another) with `LOOM_CAPTURE_CONVERSATIONS=false`
  and `LOOM_WORKING_MEMORY=off`, as the long-task benchmark ran it. A session whose stream
  does not show the plugin loaded and its tools connected gets no row.

### What differs from the published runs

The runner is not the harness that produced the published numbers, and a run of it is a new
measurement of the same comparison on the same tasks.

- **No grade.** A row says `no` under `graded`. The patch is kept for whoever grades it;
  the fix's own tests are in the pull request [the tasks](#the-tasks) links.
- **Prompt cache.** The published runs started every session on a cold prompt cache. The
  runner does not: a session's first request can read the agent's own system prompt from
  the cache of an earlier session, in either arm.
- **Dollars and the server's model.** A row holds the agent's model dollars as the agent
  CLI reports them. The stack of `make dev` answers with its stand-in model and spends
  nothing; the published server held the sessions' provider key and spent nothing. A
  server with a model provider configured spends beside the row.
- **Product version.** The stack and the plugin are this checkout's, not the commits the
  pre-registrations pin.
- **Server.** `settings` prints the pre-registered settings named above; every other
  setting is the development stack's, where the published server ran with the
  pre-registered ones and no other. The harness also emptied the server's stored answers
  before every batch of sessions; the runner empties nothing, so a question a session asks
  the server can be answered from an earlier session's.
- **Memory.** A task's token saves to one memory namespace of its own, which starts empty
  and which a second repetition finds as the first left it. The published runs gave each
  repetition new namespaces, one a repository for the newer group, each starting with the
  rows the plugin stored in a warm-up.
- **Requests.** `answered_requests` counts the distinct model answers in the agent's
  stream. The published column is the model requests of a session's result less the rows
  the agent CLI writes itself.
- **Bug report.** The report is fetched when the session runs, so an edit to it after the
  published runs changes the prompt.
- **Environment.** One Python for every task, where the harness chose one per commit; the
  repositories' dependencies at the versions the package index serves on the day, with
  a pin where a newer release breaks a repository's own tests; and the runner's own
  wording of the session manual (`bench/issue_fix_long/manual.yaml`).
- **Fairness.** The code hosts are closed in the container's hosts file, and the package
  index stays open. The task's token can ask the server to index the repository again
  (`code.refresh`), which would move the index past the base commit. A Loom session's
  container is on the stack's network, where the stack's database answers with the
  development login and holds every task's index. No audit reads the stream for a session
  that used any of the three.
- **Order.** One session at a time, with no warm-up session.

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
  the pre-registration are what can be checked here. [Run it yourself](#run-it-yourself) runs
  the same comparison on the same tasks with a runner of this repository, and lists where it
  differs from that harness.
