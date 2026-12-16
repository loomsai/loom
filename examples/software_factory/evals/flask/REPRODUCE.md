# Reproduce the Flask factory comparison

Run the frozen software factory with host Python 3.12, Docker with Compose and an
Anthropic API credential. The launcher builds its pinned controller environment
and automates service setup, source indexes, memory ingestion and Harbor jobs.
A separate prepared Loom deployment is not required.

```bash
python3 -m examples.software_factory plan --eval flask --json
ANTHROPIC_API_KEY=... python3 -m examples.software_factory run --eval flask --output ./factory-run
```

Use a fresh output directory. Model changes define separate cohorts; compare arms within
one cohort, and retain results from earlier models. The solver and blind judge use
`claude-opus-5-5`. Loom model-backed operations use its separately recorded default
`claude-sonnet-5-5`. Native coding runs have no dollar cap; a gateway allowance is refused, and the corrections study's `--max-spend-usd` is a controller stop between attempts. An interrupted phase refuses automatic replay;
inspect retained receipts before explicit resume or cleanup:

```bash
ANTHROPIC_API_KEY=... python3 -m examples.software_factory resume --output ./factory-run
python3 -m examples.software_factory cleanup --output ./factory-run
```

## Frozen inputs

[suite.lock.json](suite.lock.json) pins the public SWE-bench dataset revision,
record hashes, source commits, test and dependency image inputs, package hashes,
compiler toolchain and model. [Harbor requirements](../../harbor/requirements.txt)
pin Harbor 0.27.0 separately from server dependencies. Original source license
hashes and downloaded dataset attributions remain in the asset receipt.
Seven task records come from that dataset. Task 4230 is pinned separately in
[the upstream record](data/upstream-4230.json), with its original issue, source
patch and regression test. The controller selects complete test functions,
including every published parameterization. This also avoids truncated selector
strings in the original CLI record without dropping cases.

| Public task           | Exact Flask base                           |
| --------------------- | ------------------------------------------ |
| `pallets__flask-4045` | `d8c37f43724cd9fb0870f77877b7c4c7e38a19e0` |
| `pallets__flask-4074` | `a541c2ac8b05c2b23e11bd8540088fce1abc2373` |
| `pallets__flask-4230` | `4346498c85848c53843b810537b83a8f6124c9d3` |
| `pallets__flask-4575` | `bd56d19b167822a9a23e2e9e2a07ccccc36baa8d` |
| `pallets__flask-4642` | `97298e06fe19298c3ff9d2e0ed9ba70bb3fda2c8` |
| `pallets__flask-4935` | `fa1ee7066807c21256e90089731c548b313394d2` |
| `pallets__flask-4992` | `4c288bc97ea371817199908d0d9b12de9dae327e` |
| `pallets__flask-5014` | `7ee9ceb71e868944a46e1ff00b506772a53a4f1d` |

The suite lock lists the tasks in base-commit order, the order the corrections study
runs them in; the five-arm study runs only its `primary_tasks`, 4074, 4230 and 4642.
The five tasks added for the corrections series (4045, 4575, 4935, 4992, 5014) were
qualified with [qualify.py](qualify.py): each one's visible tests pass at the base,
its failing tests fail there, and the reference patch makes every selected test pass
([historical-candidates.json](historical-candidates.json)).

[Historical cases](memory/historical_cases.json) pair those exact issues with
[the historical corpus](memory/historical_memories.json). Every note names its
public sources; source hashes and chronology are checked before ingestion.
Only history-seeded arms receive the 30 seeded facts. Neither the issue nor the
source or test contract changes between arms. The study contains no authored
replacement issues. Native links are checked at the task's actual indexed base.
Every Loom arm exposes the same native coding tool roster. The two memory
arms write their dated notes into private namespaces after indexing the task
base. Setup reads all 30 notes back and requires fresh anchors on the 14
code-linked notes. The source receipt binds both index tiers and all note
anchors to the pre-fix commit in the solver checkout.

The indexed text roots are `src/flask`, `tests` and `docs`, for every Loom arm.
They contain only the original Git revision; evaluator patches are absent.
Hidden paths and non-text fixtures remain in the local checkout. Native index
exclusions match the exporter's hidden-path rule. The compiler uses the same public
roots, and native receipts disclose files its parsers decline. Candidate grading
continues to accept implementation changes under `src/flask` only. Expanding index
coverage defines a separate cohort from implementation-only indexes.

## Execution and artifacts

Three issues, five arms and three repeats produce 45 coding attempts. Each
attempt starts a fresh Claude Code session with normal provider caching. Reports
show the mean session cost and agent time across repeats. Anthropic’s usage
counters include observed cache token reads and writes.

The `paired-report.json` target checks use Claude Code’s reported session cost
and agent time in matched issue and repeat groups. A 20% margin is 0.8 times
the No Loom mean minus the Loom mean. Missing cost evidence leaves the cost
check unknown. Memory comparisons use the matching code-only index and retain
hidden-test, blind-judge and regression deltas. Main-session linked-lesson
counts show delivery. The trace compares the first fresh lesson response with
the first edit, shell or delegated tool request in the main session. This
records event order and treats shell reads as possible edits. A pilot describes
one issue without an uncertainty bound.

Harbor uses its built-in `claude-code` agent, pinned by
[agent.json](../../harbor/agent.json). Every arm receives the original public
issue and the same submission note in an ordinary shallow checkout at its buggy
base. The note scopes changes to the implementation and its tests. Claude
chooses its reads, edits, commands, retrieval, subagents and
stopping point. There is no
factory coding loop, injected source context, forced Loom call or final review turn.

All four Loom arms receive the same [retrieval guidance](../../harbor/project-guidance.md)
in `/workspace/CLAUDE.md`. It routes unchanged indexed source and linked history
through Loom. Local tools cover source Loom cannot serve, edits, tests and Git.
The baseline uses the common agent image. The Loom image adds one layer with
the guidance file. Setup checks identical parent layers and image configuration,
and the audit checks each attempt's expected image and the staged guidance hash.
The public reproduction manifest retains the exact instructions for the
configured workflow. Use a published result's serving revision to reproduce it.
The [Claude Code setup recipe](../../SETUP.md) shows how to use those instructions
and the native MCP connection in your own factory.

The model, Claude Code version, checkout image, one CPU and 2 GiB agent memory
are shared across arms for each issue. During coding, the sandbox allows the
provider endpoint and, for Loom arms, their Loom endpoint. Hidden tests and
reference fixes remain in separate evaluator containers with no network,
one CPU and 512 MiB. Agent-visible Git history contains only the task base.

Native MCP configuration selects the code namespace and optional historical
memory namespace. Retrieval uses Loom defaults; no result-count or token-budget
overrides are supplied. Each attempt has separate credentials and each memory
attempt has separate writable state. Base/reference controls must qualify the
same frozen protocol before inference. Harbor retries are disabled; Claude Code
keeps its native provider behavior. Blind fixed judgments run after coding without
sending feedback to the solver. The default schedule uses nine judgments.

Native MCP connections send `Connection: close`. The pinned egress proxy can reuse
an upstream HTTP connection after the server has closed it, causing the next tool
request to reset before reaching Loom. Closing each request avoids that stale
connection across all Loom arms, without retries or execution deadlines. This
does not change Loom's server defaults or the tools available to Claude.

Harbor trajectories supply tool calls, tokens and native reported cost, with a
marked estimate when reported cost is unavailable. Agent time is Harbor's native
agent execution interval. End-to-end time also includes setup, artifact transfer,
hidden verification and index audits. Explicit test commands can be counted from
shell calls; commands that hide tests inside scripts are not classified as test runs.

The trusted controller retains the dataset's evaluator and reference patches.
Runtime outputs and task tokens belong outside version control. The resource
journal identifies every owned container, image, volume and network. Cleanup
uses exact recorded identities and retains reports; it never prunes Docker.

The study directory holds immutable inputs, qualification receipts, raw Harbor
trials, provider usage, native request IDs, code/memory receipts, trajectories and
[incremental reports](../../harbor/README.md). A standalone chart report works
without a viewer. Reporting can publish derived native jobs and chart assets to a
configured viewer; the original measured jobs remain untouched.

## Interpretation

Every issue was selected before its solver outcomes were measured: three harder
issues for the five-arm comparison, then five more to give the corrections study an
eight-task series. Earlier development outcomes informed harness changes. Five arms
run under one frozen implementation; older scores are not current controls.
Repeated attempts are not independent tasks, and three issues cannot establish
a general result across repositories.

The memory contrast adds historical information as well as retrieval. It tests
that combined contribution; it does not establish the benefit of linking alone.
Exact model outputs, cost and timing can vary. Report every arm, failures, paired
uncertainty and unknowns. Claude Code reports solver session cost. The report
records Loom provider cost, judging and setup separately. No reduction or
quality gain is established before measurements exist.
