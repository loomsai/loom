# Automatic Harbor reports

Every live study exports reports before its first attempt, after each finalized
attempt, and at completion. Export reads recorded results and copies artifacts;
it makes no model requests. Qualification jobs remain separate.

Setup reapplies the pinned SCIP snapshot after parser reconciliation. The final
audit checks compiler calls against the completed parser declaration spans.

The output directory contains:

- `reports/COMPARISON.md` and `reports/comparison.json`: the primary comparison,
  links to native Harbor success, cost and duration views, and expected, observed
  and pending counts.
- `reports/attempts/attempt-NN.md` and `.json`: each scheduled attempt, with native
  trajectory and verifier links when those artifacts exist.
- `reports/scenarios/`: one summary per distinct task, across repeats and arms.
- `reports/charts.html` and `reports/charts.json`: bar charts for hidden success, blind fixed judgments, regressions, provider cost,
  agent time, tests, Loom calls, memory writes and tokens and total tool calls, with scenario and attempt filters.
  The matched table shows cost and time changes from No Loom, first-prompt cache activity, and solver token totals with cache reads, cache writes and output.
  The first-prompt and solver totals use Anthropic's usage counters in the Claude Code stream. Missing counters remain unknown.
  Spend per verified solve adds Claude Code's reported session costs, including failed attempts, and divides by the number of hidden-test passes.
- `reporting-manifest.json`: source job, derived jobs and report locations.

With three scenarios, three repeats and five arms, the primary comparison has
45 attempts in nine task/repeat rows and five columns. Each attempt starts a
fresh Claude Code session with normal provider caching. Missing attempts have
null metrics and explicit pending counts.
Observed successes are reported immediately; a final success rate is available
only when all expected attempts in that arm have completed. Unknown cost and
tool counts remain unknown.

Every solver receives the same native Claude Code options. The source guidance
describes the context Loom can supply when connected. The offline plan shows
these options and the study checks them against each native attempt receipt.

`diagnostics/attempt-NN.json` records a passive main-session trace summary after
each attempt. It counts model responses, tool errors, source characters, lesson
characters and repetitions, and reports native CLI/API duration. Source counts
separate enclosing bodies, grep line matches, grep windows and caller windows.
Source totals stay unknown when a Loom reply is missing or unreadable.
It contains no tool arguments, source bodies or lesson excerpts. Model turns and
tool requests have separate counts because several tools can share a model
response. Native trajectories remain
authoritative for global counts including subagents.

`diagnostics/attempt-NN-model-usage.json` records input and output tokens, cache
reads and writes, uncached input, and estimated cost for each measured model step in the native
trajectory. Tool-call IDs join the step to the recorded tool responses. The source
hash names the trajectory, and missing usage fields stay unknown. Attempt totals
remain authoritative for cost. This optional capture runs after billing collection.
Attempt reports join this usage to the recorded tool names and result sizes by
response and link to Loom's retrieval stages. Use the same task and repeat to
compare the baseline and Loom report. Claude Code supplies solver usage. Loom
supplies its request traces and provider ledger.

Attempt reports include the UTF-8 size of Loom's initialization instructions
and the compact JSON size of its listing from the frozen MCP qualification.
They also show the count and total JSON size of descriptors with an upfront
loading hint. These sizes describe what Loom advertised before the run.
Provider receipts supply first prompt token counts after the client selects
and formats its tools. For a batched grep followed by a local source read, replay
the recorded pattern list on the same index revision. Check whether the indexed
definition was absent or appeared on a later page.

`diagnostics/attempt-NN-code-traces.json` preserves the existing code-search trace
rows named by that attempt's returned trace ids, scoped to its source namespace.
It retains routes, index revision, result counts and per-stage timings, without
queries, paths, source or lesson text. Missing asynchronous trace rows remain
explicitly partial and are checked again before cleanup. Stages can overlap;
their sum is not request wall time. These snapshots do not require a remote trace
exporter and do not replace the existing OpenTelemetry integration.

Provider-ledger evidence is captured at each attempt end and again before cleanup.
It includes request and trace ids, serving build and bounded ledger arguments for
joining the existing Loom traces. A failed capture leaves billing unknown and a
preservation receipt; it does not skip resource cleanup. These private diagnostics
are separate from the allowlisted numeric public export.

A `--pilot-task` run has one task/repeat row and all five arm columns. Its
paired deltas are descriptive because a single scenario cannot measure
variation across scenarios.
Hidden tests, full regression checks and blind fixed judgments use the same
contracts as the full matrix.

The blind judge receives the shared base of changed files once and an anonymous
patch for each candidate. Every patch applies to the same base. Issue text and
public project documents are shared, and the judge's costs stay separate from
solver costs.

`paired-report.json` reports target progress for complete cohorts with valid
Harbor rewards. The targets use Claude Code session cost and agent time.
A linked lesson counts when the recorded reply contains a
nonempty lesson with an explicit code-link state. Incomplete Loom replies leave
content totals and first-lesson timing unknown.

Use `--loom-schema-profile compact` on `plan` and `run` to measure the compact
MCP catalog against the default `standard` catalog. All Loom arms use the same
profile. Setup verifies the catalog fingerprints and checks that the compact
catalog preserves tool names and loading hints. The public export records the
profile and both catalog fingerprints. No Loom has no MCP connection.

Native Harbor duration is the recorded trial finish minus its start. Full study
end-to-end duration also includes the post-trial index audit. Reports retain both.
Generation cost comes from native Claude Code, with Harbor's marked estimate
when reported cost is unavailable. Loom provider cost is attributed separately
from the server ledger. These values do not measure infrastructure or reconcile invoices.

Charts are published under the installed Harbor viewer's static assets when that
directory is writable. A Charts link is added to the viewer navigation without
restarting its server. The reporter links to the published charts, or to the
standalone local HTML when publication is unavailable. The original viewer page
is saved before adding the navigation script.

## Native views

By default, the reporter creates `no-loom`, `loom-treesitter`, `loom-treesitter-memory`,
`loom-scip` and `loom-scip-memory` under the study's `jobs` directory. Each finalized trial's assets
are copied once. Subsequent exports update aggregates and add newly finalized
trials. Temporary copies are staged outside native job directories and recovered
after an interrupted export. JSON and Markdown writes replace files atomically.

The measured `jobs/live` directory is never modified. Copies preserve original
trial UUIDs, configuration, metrics, costs and timestamps. Only the derived task
display name and checksum, and the matching task lock name and digest, are
normalized across the same task/repeat pair. This lets Harbor align each pair
across the five arms. Each copied trial records the original identity, normalized
fields, pairing inputs and source file hashes in `presentation-provenance.json`.
Derived jobs are presentation views, not new executions.

The reporter verifies cached assets against their source hashes, refuses changed
trial assets and refuses to overwrite an unrelated job. It copies files without
hardlinks or permission changes. Reports can be regenerated by exporting the
study again.

## A shared viewer

The default viewer URL is `http://127.0.0.1:8080`. A prepared protocol may supply
a `reporting` object:

```json
{
  "reporting": {
    "viewer_jobs_root": "/path/to/viewer/jobs",
    "viewer_base_url": "http://127.0.0.1:8080",
    "job_prefix": "study-name-"
  }
}
```

Omit `viewer_jobs_root` to use the study's `jobs` directory. For a separate viewer
root, the default prefix combines the output directory name with a path hash to
avoid collisions. An explicit prefix must contain only letters, numbers, dots,
dashes or underscores. Point the existing Harbor viewer at the configured jobs
root; exporting reports does not start or restart a server.

For a viewer installed elsewhere, set `reporting.chart_assets_root` to its static
assets directory. Set `reporting.chart_install_navigation` to `false` to publish
charts without adding the navigation link, or `reporting.publish_charts` to
`false` to generate only local chart files.

## Corrections study

`--study corrections` runs a profile's eight tasks in base-commit order as one series
per arm and repeat (No Loom, session memory, recording only, both), with up to two
correction turns per task. Only a profile with a `conventions.json` can run it (flask);
another `--eval` is refused before Docker with `launch:
evals/<eval>/conventions.json not found; the corrections study needs a profile with
conventions (flask has one)`.

```bash
curl -L -o tasks.parquet https://huggingface.co/datasets/princeton-nlp/SWE-bench/resolve/e48e2bd1e9fecd5bbd641e9414ac59da9f2e69f6/data/test-00000-of-00001.parquet
PYTHONPATH=$PWD .venv/bin/python -m examples.software_factory.harbor.corrections plan \
  --eval flask --repeats 1 --max-spend-usd 300 --dataset tasks.parquet
ANTHROPIC_API_KEY=… python3 -m examples.software_factory run --eval flask \
  --study corrections --repeats 1 --max-spend-usd 300 --output ./corr-flask-1
PYTHONPATH=$PWD .venv/bin/python -m examples.software_factory.harbor.corrections report \
  ./corr-flask-1 ./corr-flask-1-r1
```

- **Plan.** `corrections plan` prints the attempts and the spend at the high figure,
  and the conventions file's replacement pairs. `--dataset` names the suite lock's
  pinned dataset file, which the `curl` line downloads; the plan then reads the
  reference patches, prints each convention's applicable tasks and the exact
  qualification attempts, and refuses a replacement pair they cannot test.
- **Flags.** `--max-spend-usd` (required) is a controller stop between attempts:
  metered Loom spend, reservations in flight and the solver's receipts, plus one more
  attempt at $3.60, or a whole repeat (32 attempts) before a repeat's first attempt.
  `--repeats` (default 5) is the number of repeats. A relaunch adds `--repeats-from`
  (the earlier summary's `next_repeat`) and `--qualified-from` (the earlier output).
- **Qualification.** Before the series, No Loom runs 5 times and an oracle that is told
  the conventions runs 3 times on each convention's first applicable task, with no
  correction turn. A convention the model already follows, one the oracle cannot
  follow, or one whose text or form appears in the checkout is dropped, and a
  replacement pair drops whole. It prints each drop with its reason and
  `replacement pairs qualified: <n>`. A relaunch takes the earlier launch's
  `qualified-conventions.json` after hash checks.
- **The pilot.** A first launch with `--repeats 1` runs qualification and one series per
  arm, then prints the failure rate per arm and a relaunch command whose `--repeats` is
  enough for five kept Loom series at that rate.
- **Ledger.** `ledger.jsonl` holds one row per completed attempt of a kept series:
  `corrections`, `repeat_corrections`, `residual_violations`, `applicable`,
  `delivered`, `followed`, the replacement-pair fields, cost (solver summed over every
  process, plus Loom spend including the deferred extraction), `duration_s` without the
  capture drain, what the hooks injected, the attention items and relayed questions,
  and the capture barrier's figures. `corrections-summary.json` holds the kept repeats,
  the withheld series, attrition and `failures` per arm by kind with the rate and the
  projected share of series withheld.
- **Failures.** A verifier-only failure is kept with `resolved: null` and
  `verifier_failed: true`. Another failed attempt is replayed once in place when
  nothing of it reached the series namespace (always, for No Loom). When something
  did, the series is withheld as `tainted_replay` with what the check found, because a
  replay would read its own earlier work.
- **Stops.** A corrections launch never resumes (`launch.py resume` prints its relaunch
  lines and exits 2). A stop (`gateway_blocked`, `spend_cap`, `reach`,
  `plugin_not_loaded`) keeps whole finished repeats only, prints
  `stopped: <reason>; kept repeats <a>–<b>, next repeat <n>`, the full relaunch command
  and the failure rate per arm, and the controller exits 3. A crash or Ctrl-C exports
  the same way and the controller exits 1. A launch that stopped before qualification
  finished prints a fresh launch command.
- **Report.** `corrections plan` and `corrections report` run under the repository's
  bench venv, without Harbor. With one repository the report is descriptive only: a
  `single repository` line replaces the decision rows. The numbers are internal and do
  not go to `docs/benchmarks/results.md`.
