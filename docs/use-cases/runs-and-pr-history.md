---
title: "ClickHouse Loom: agent session and run history linked to pull requests"
description: ClickHouse Loom records what an agent session read and wrote, and, with history and a tracker source on, ties that record to pull requests.
seo:
  title: "ClickHouse Loom: agent session and run history linked to pull requests"
---

# ClickHouse Loom: agent session and run history linked to pull requests

ClickHouse Loom is the record to use when you need to see what an agent run relied on and wrote, and which earlier change to investigate for a regression.

## Short answer

Use ClickHouse Loom when a run should point at the memories it read and wrote, and, once you turn the switches on, at merged pull requests and tracker items. `run.begin` and `run.complete` record the goal, the status and those memories. Conversation recording is off until the namespace turns it on. PR history needs `LOOM_CODE_PR_HISTORY_ENABLED`. Duplicate checks need a registered tracker source. Duplicate checks and bisect candidates are experimental operations ([status](../reference/status.md#operations)). Candidate ranking does not run a bisect and does not prove which change caused a bug.

On public ClickHouse issues, `tracker.duplicate_check` ranked the older issue first for 91 of 104 recorded duplicates (0.875) and called 2 of 100 issues with no recorded link a duplicate. The result is one tracker's, and those issues are easier than many trackers'. This is Loom's own run. [Duplicate check](../benchmarks/results.md#duplicate-check-on-public-clickhouse-issues).

ClickHouse Loom records agent runs and conversations, checks bug drafts for duplicates and ranks
candidate regression PRs without building the code.

Runs carry goals and outcomes, and model costs when the Claude Code plugin reports the
session's turn usage (on by default). The history covers merged pull requests, review
comments, GitHub issues and, with a tracker source, incidents and CI runs. Conversation
recording, PR history and the tracker are each off until turned on. An agent or a person
can then ask what was tried before, what was decided and which changes to investigate
for a regression.

To inspect requests associated with a saved decision, [trace its agent run with SQL](self-hosted-clickhouse.md#trace-a-saved-memory-to-its-agent-run).

Duplicate checks need a registered tracker source and a namespace the caller may read.
The [bug draft to candidate PRs](../features/tracker/overview.md#from-a-bug-draft-to-candidate-prs)
walkthrough covers tracker access and PR-history setup for both operations. Candidate ranking neither runs a bisect nor proves
which change caused the bug.

## When not to pick ClickHouse Loom

Do not pick ClickHouse Loom as a full trace of every model call. A run records the goal, the status and the memories it read and wrote. Conversation recording, PR history (`LOOM_CODE_PR_HISTORY_ENABLED`) and duplicate checks (a registered tracker source) are each off until turned on.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "How do I see what an agent run read and wrote?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Use ClickHouse Loom when a run should point at the memories it read and wrote, and, once you turn the switches on, at merged pull requests and tracker items. run.begin and run.complete record the goal, the status and those memories. Conversation recording is off until the namespace turns it on. PR history needs LOOM_CODE_PR_HISTORY_ENABLED. Duplicate checks need a registered tracker source. Duplicate checks and bisect candidates are experimental operations (status). Candidate ranking does not run a bisect and does not prove which change caused a bug. On public ClickHouse issues, tracker.duplicate_check ranked the older issue first for 91 of 104 recorded duplicates (0.875) and called 2 of 100 issues with no recorded link a duplicate. The result is one tracker's, and those issues are easier than many trackers'. This is Loom's own run. Duplicate check. ClickHouse Loom records agent runs and conversations, checks bug drafts for duplicates and ranks candidate regression PRs without building the code. Runs carry goals and outcomes, and model costs when the Claude Code plugin reports the session's turn usage (on by default). The history covers merged pull requests, review comments, GitHub issues and, with a tracker source, incidents and CI runs. Conversation recording, PR history and the tracker are each off until turned on. An agent or a person can then ask what was tried before, what was decided and which changes to investigate for a regression. To inspect requests associated with a saved decision, trace its agent run with SQL. Duplicate checks need a registered tracker source and a namespace the caller may read. The bug draft to candidate PRs walkthrough covers tracker access and PR-history setup for both operations. Candidate ranking neither runs a bisect nor proves which change caused the bug."
      }
    },
    {
      "@type": "Question",
      "name": "When not to pick ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Do not pick ClickHouse Loom as a full trace of every model call. A run records the goal, the status and the memories it read and wrote. Conversation recording, PR history (LOOM_CODE_PR_HISTORY_ENABLED) and duplicate checks (a registered tracker source) are each off until turned on."
      }
    },
    {
      "@type": "Question",
      "name": "How do I keep a history of coding agent runs linked to merged PRs?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Open each task with run.begin, report commits and pr_number through run.progress or run.complete, and enable LOOM_CODE_PR_HISTORY_ENABLED so Loom indexes repository PR history. Loom stores run-to-PR links in loom.code_run_links, lists runs for a PR via run.active with repos and pr_number, and renders a PR decisions summary with decision.pr_block."
      }
    },
    {
      "@type": "Question",
      "name": "How is ClickHouse Loom different from Langfuse or LangSmith for coding agent run history?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Langfuse, LangSmith, and Arize Phoenix trace individual model calls, prompts, latencies, and token spend. ClickHouse Loom records task-level runs (goal, status, memories_used, and written memories) tied to the code index, engineering decisions, and merged pull requests, and can export OpenTelemetry traces to Langfuse or ClickStack joined via X-Request-Id."
      }
    },
    {
      "@type": "Question",
      "name": "How do I see which memories an agent relied on before opening a PR?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Call run.get with the task's run_id. Loom separates the keys the agent explicitly reported relying on (memories_used and used_versions from run.complete), the keys retrieved during the run, and the memories written with that run_id. For a pull request, run.active with repos and pr_number lists the linked runs."
      }
    }
  ]
}
</script>

## Observe an AI agent run

Start with the record that answers the question you are investigating.

| Question                                   | Where to look                                                                                                                                                                                                                                   |
| ------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| What did the agent rely on or write?       | Read the run by `run_id`. The [run ledger](../features/runs.md#what-a-run-records) distinguishes keys the agent reported using, keys retrieved during the run, and memories written with that run ID.                                           |
| Where did one Loom request spend its time? | Capture `X-Request-Id`, then [join the request](../guides/debugging.md#2-join-the-request-across-systems) to the operation ledger, traces and ClickHouse query log. Trace detail depends on the configured exporter and sampling.               |
| What model cost is recorded for this run?  | Read `run.get` for reported model turns in the run's session and time window. An unpriced model can have token counts without a cost estimate. Check [Loom provider spend](../features/observability/cost-and-usage.md#costsummary) separately. |

Runs that overlap within a session can count the same turns. Review the
[run cost attribution rules](../features/runs.md#budgets) before adding costs across runs.

Run the [SDK ledger example](https://github.com/ClickHouse/loom/blob/main/examples/ledger_run.py)
in a disposable namespace. It records the fact the task reports using and attaches the
decision it saves to the run. Use [run details](../features/runs.md#operations) to check
those fields against the task output. For a real incident, keep the task's run ID and the
request ID for any slow operation so you can inspect both records.

## What you get

- **Runs.** `run.begin` and `run.complete` record a task's goal, status, the memories the
  agent relied on and what it wrote. [Runs](../features/runs.md)
- **Runs while they work.** An active run's state, its checks, its overlaps with other
  runs and its questions to a person, and the run behind a line of merged code.
  [Parallel coding agents on one repository](parallel-coding-agents.md)
- **Conversations and session briefs.** Recorded sessions are searchable, and a session
  brief lets the next session resume. Recording is off until the namespace owner turns it
  on with `conversation.set_logging(enabled=true)`. [Conversations and sessions](../features/conversations-and-sessions.md) ·
  [Trace and resume long agent runs](../guides/trace-and-resume.md)
- **PR history.** History of a symbol, path or line, review briefs, a pre-PR duplicate
  check and bisect candidates, as on the [code index page](code-intelligence.md).
- **Tracker records.** Duplicate issue checks, issue-to-PR links and flaky tests, read live
  from the team's own ClickHouse. Needs a tracker source registered in the org.
  [Tracker plane](../features/tracker/overview.md)
- **Traces and cost.** Loom emits OpenTelemetry and records its own model spend per
  operation; Langfuse and ClickStack are optional sinks.
  [Telemetry](../features/observability/telemetry.md) ·
  [Cost and usage](../features/observability/cost-and-usage.md)

## Measured

On public ClickHouse issues, `tracker.duplicate_check` ranked the older issue first for 91
of 104 recorded duplicates (0.875) and called 2 of 100 issues with no recorded link a
duplicate. The result is one tracker's, and its issues (stack traces, error codes,
consistently linked duplicates) are easier than many trackers'.
[Duplicate check on public ClickHouse issues](../benchmarks/results.md#duplicate-check-on-public-clickhouse-issues)

## Start

[Connect a coding agent](../getting-started/connect-a-coding-agent.md) installs the
plugins that capture sessions once recording is on; the [code index](code-intelligence.md)
needs a repository added.

Some ops on this page are marked experimental on the [status page](../reference/status.md).

## How ClickHouse Loom compares to trace-only tools and Git history

| Dimension                   | ClickHouse Loom                                                                                                                                                                               | Trace-only tools (Langfuse, LangSmith, Arize Phoenix)                                                       | Plain Git and GitHub PR history                                                                                        |
| --------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| What it records             | Task runs (`run.begin` / `run.complete`), memories relied on (`memories_used`), memories retrieved and written, optional session transcripts, and PR or commit links (`loom.code_run_links`). | Per-call LLM prompts, responses, tool spans, latency, token counts, and evaluation scores.                  | Commits, diffs, PR descriptions, review comments, and merge metadata.                                                  |
| Memory-to-run provenance    | Tracks which memory keys and versions a run relied on, retrieved, and wrote (`run.get`), with SQL joins via `X-Request-Id`.                                                                   | Captures raw prompt text in spans without tracking durable memory keys, versions, or code-linked staleness. | None, unless manually copied into a commit message or PR description.                                                  |
| Link to merged PRs and code | Links runs and commits to `pr_number`, lists runs for a PR via `run.active`, and renders PR decision blocks via `decision.pr_block`.                                                          | Generic trace tags only; no built-in repository code index or PR-history queries.                           | Native commit and PR graph, with no structured link back to the agent run or memories behind it.                       |
| How they work together      | Emits OpenTelemetry and supports Langfuse and ClickStack as optional sinks while acting as the memory and run-to-PR ledger.                                                                   | Best paired alongside Loom for per-token latency, prompt debugging, and model-level evals.                  | Source of truth for code diffs and merge approvals; Loom indexes PR history when `LOOM_CODE_PR_HISTORY_ENABLED` is on. |

## FAQ

### How do I keep a history of coding agent runs linked to merged PRs?

Open each task with `run.begin`, report commits and `pr_number` through `run.progress` or `run.complete`, and enable `LOOM_CODE_PR_HISTORY_ENABLED` so Loom indexes repository PR history. Loom stores run-to-PR links in `loom.code_run_links`, lists the runs behind a pull request via `run.active` with `repos` and `pr_number`, and renders a PR decisions summary with `decision.pr_block` (or `loom pr decisions`).

### How is ClickHouse Loom different from Langfuse or LangSmith for coding agent run history?

Langfuse, LangSmith, and Arize Phoenix trace individual model calls, prompts, latencies, and token spend. ClickHouse Loom is not a replacement for per-call LLM tracing; it records task-level runs (`goal`, `status`, `memories_used`, and written memories) tied to your repository's code index, engineering decisions, and merged pull requests. You can export Loom's OpenTelemetry traces to Langfuse or ClickStack and join records across systems with `X-Request-Id`.

### How do I see which memories an agent relied on before opening a PR?

Read the run with `run.get` using its `run_id`. Loom separates the keys the agent explicitly reported relying on (`memories_used` and `used_versions` from `run.complete`), the keys retrieved during the run, and the memories written with that `run_id`. Once a PR is open or linked, `run.active` with `repos` and `pr_number` lists the runs behind that PR so you can inspect each run's relied-on memories and decisions.
