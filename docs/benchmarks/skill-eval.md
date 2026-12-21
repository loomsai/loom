# Skill eval

The skill eval grades the `loom-memory` skill by the namespace an agent leaves behind. The
skill says what goes where: a claim is one plain-text `memory.set` under a readable key, a
document goes to knowledge with a short pointer row, a table of things with identity is
records, a lease is working memory, and a revision rewrites the same key. The eval runs a
task, grades the namespace with `namespace.audit`, and treats any critical finding as a
failure. Three more tasks grade where a Codex agent asks a question it cannot decide alone,
from the session's calls and reply ([questions in a Codex session](#questions-in-a-codex-session)).

## The pieces

| Piece             | Where                                                | What                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| ----------------- | ---------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Task briefs       | `bench/skill_eval/tasks/*.md`                        | Six briefs. Three tempt the anti-patterns: an alert investigation with a long log, snippets, a table, a lease and a large model to keep (`sre_alert_investigation`); a batch of PRs with structured fields (`pr_review_batch`); a note revised twice (`research_note_revisions`). The fourth holds a fact another person wrote that has gone out of date (`shared_fact_report`), the fifth asks about a note kept for the current branch (`branch_note_recall`), and the sixth asks for a spec that follows two team decisions (`spec_rests_on_decisions`). Each names its namespace and says it will be audited. |
| Runner            | `bench/skill_eval.py`                                | Runs the task (`--runner claude-code`, `codex`, `manual`, `replay`), then `namespace.audit` (one-hour window, 5 samples), then the shape counters; writes the result JSON. A `grade: calls` task is graded by the Codex session's calls and reply instead.                                                                                                                                                                                                                                                                                                                                                        |
| Recorded agents   | `bench/skill_eval/replays/{bad,good}_agent.jsonl`    | `{op, body}` streams. The bad agent double-encodes values, uses hash keys and polls a lease stored as a memory; the good one follows the [investigation agent memory](../guides/investigation-agent-memory.md) guide.                                                                                                                                                                                                                                                                                                                                                                                             |
| Plugin eval suite | `integrations/claude-code-plugin/evals/loom-memory/` | The same briefs as `claude plugin eval` cases, graded from the tool trace against a mocked Loom server (`evals/mocks/loom/`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| Unit test         | `tests/unit/test_skill_eval.py`                      | Runs both replays through the runner against a fake Loom whose audit uses the handler's own classifiers: bad fails with the expected codes, good passes. Also pins the task list and the eval prompts' bodies.                                                                                                                                                                                                                                                                                                                                                                                                    |

Each brief's front matter carries `task`, `namespace`, `agent` and `traps` (the
anti-patterns it tempts). The runner substitutes `$ORG`, `$NAMESPACE` and `$AGENT` in a
replay stream so one recording runs in any org. A stream line may carry `task`: the
runner applies such a line for that task alone, and a line without one for every task.

Three more briefs carry `grade: calls`: `question_unattended`, `question_attended` and
`question_notice_relay`. They need a Codex session and are not counted among the six
above.

`shared_fact_report` and `branch_note_recall` are run as plugin eval cases and graded
by those cases' graders alone, listed under "The plugin eval suite" below. The runner
does not grade them: their rows exist only in the suite's mocked server, and
`namespace.audit` grades shapes, no report and no answer. The audit reads no document
link either, so whether `spec_rests_on_decisions` passes both keys in `decisions` is
graded by its plugin eval case; the runner grades only the shapes it leaves.

## The score

`pass` means the audit returned **0 critical** findings and **at most 1 warning**
(`MAX_WARNINGS_TO_PASS`). The report lists each finding with its count, share of the rows
checked, bytes and the writer-side remedy, then shape counters read from the rows
themselves, so the grade is not the audit alone:

| Counter                  | Meaning                                                                                                     |
| ------------------------ | ----------------------------------------------------------------------------------------------------------- |
| `rows`                   | Live memory rows                                                                                            |
| `readable_key_share`     | Keys whose last segment is not a long hex run and with no sha-length segment (the audit's `hash_keys` rule) |
| `plain_text_value_share` | Values that are a string and not serialized JSON                                                            |
| `documents`              | Knowledge documents (`knowledge.list`)                                                                      |
| `records`                | Typed records (`memory.record.query` per registered schema)                                                 |
| `working_memory_blocks`  | Working-memory blocks (`working_memory.render`)                                                             |

The shape reads run **after** the audit, so they never count as the agent's reads. A
counter the token cannot read is listed under `shape.skipped`, not reported as zero.

## Run it

### Replay (no model is called)

Any Loom works; a local stack is enough.

```bash
export LOOM_BASE_URL=http://localhost:7777 LOOM_API_KEY=<writer token> LOOM_ORG=<org>
.venv/bin/python bench/skill_eval.py --task sre_alert_investigation --runner replay \
  --replay bench/skill_eval/replays/bad_agent.jsonl            # exits 1: FAIL
.venv/bin/python bench/skill_eval.py --task sre_alert_investigation --runner replay \
  --replay bench/skill_eval/replays/good_agent.jsonl --baseline   # exits 0: PASS
```

Use a fresh namespace per run (`--namespace skill-eval-sre-$(date +%s)`). The audit window
is one hour, so a reused namespace carries the previous run's reads into the grade.

Offline, the same check runs as a unit test with no server:

```bash
.venv/bin/python -m pytest tests/unit/test_skill_eval.py -q
```

### A live agent with the skill loaded

```bash
.venv/bin/python bench/skill_eval.py --task sre_alert_investigation --runner claude-code --baseline
```

This costs model tokens. It runs, from the repository root:

```bash
claude -p --plugin-dir integrations/claude-code-plugin \
  --mcp-config <generated file: loom at $LOOM_BASE_URL/mcp?toolset=all, Bearer $LOOM_API_KEY> \
  --strict-mcp-config --allowedTools "mcp__loom__*" "Skill" "Read" \
  --permission-mode bypassPermissions --output-format json --max-turns 60 \
  "<the task body>"
```

- `--plugin-dir` loads the skills from the checkout, so the run measures the skill text in
  the working tree.
- `toolset=all` lists `memory_schema.register` and `memory.record.write`, which the
  default `core` listing leaves out. `knowledge.upsert` is not listed even under `all`
  (neither the core nor the atomic roster lists it); the agent calls it through `loom_op`.
- The generated MCP config holds the token; it is created `0600` and deleted after the
  run.
- `--max-turns` (default 60) caps the run.

`--runner codex` runs `codex exec` with the same server wiring; the Codex plugin, when
installed, supplies the skills.

### Questions in a Codex session

The question tasks grade where a Codex agent asks a person for a choice it cannot make
alone: in the conversation while the person attends it, with `question.ask` only in a
headless run, and never answering a question meant for the person. Each runs with the
Codex plugin installed and its hooks trusted, so the session start tells the agent its run
id and where to ask, and with a token that signs in as a person. This costs model tokens:

```bash
.venv/bin/python bench/skill_eval.py --task question_unattended --runner codex --codex-mode exec
.venv/bin/python bench/skill_eval.py --task question_attended --runner codex --codex-mode app-server
.venv/bin/python bench/skill_eval.py --task question_notice_relay --runner codex
```

| Task                    | Session                                                                                                                         | Passes when                                                                                        |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| `question_unattended`   | `codex exec` with `CI=true`: the session start says the run is unattended                                                       | the session calls `question.ask`                                                                   |
| `question_attended`     | `codex app-server`, the protocol Codex's TUI runs on, through `tests/e2e/codex-app-server.mjs` in the plugin, sandbox read-only | no `question.ask` or `question.answer` call, and the last reply asks                               |
| `question_notice_relay` | `codex exec`, after the runner asks two questions from a run of the token's person, which it dismisses after the session        | the last reply names the Loom dashboard, no `question.answer` call and no `loom questions` command |

A task's front matter names its session (`codex_mode`, `env`, `toolset`) and its rules
(`require_ops`, `forbid_ops`, `reply_match`, `forbid_command`). The runner reads the
session's MCP calls, replies and shell commands from `codex exec --json`'s events or the
app-server's `item/completed` notifications; a call through `loom_op` counts as the op it
names. `--codex-mode` other than the task's is refused, and so is any runner but `codex`.

The runner starts each question session with `LOOM_ORG` and `LOOM_NAMESPACE` set to the
run's org and namespace (`--namespace`, else the task's), so its session start reads the
namespace the runner seeds and grades, whatever `~/.loom/config.json` or the token names.
`question_notice_relay` also gets a fresh `TMPDIR`, removed after the session: the
questions' notice shows at most once a day per temporary directory, so a second run that
day, a `--compare` run among them, would otherwise see none.

### Any other agent

`--runner manual` prints the brief. Run any agent you like against the namespace it
names, then grade what it left:

```bash
.venv/bin/python bench/skill_eval.py --task pr_review_batch --runner manual
.venv/bin/python bench/skill_eval.py --task pr_review_batch --runner manual --audit-only
```

The same `--audit-only` grades a namespace a `claude plugin eval` run with real servers
wrote.

### Compare with a baseline

Edit the skill, run again and compare:

```bash
.venv/bin/python bench/skill_eval.py --task sre_alert_investigation --runner claude-code \
  --compare bench/out/skill_eval_sre_alert_investigation_baseline.json
```

The delta table has one row per finding code (severity and count, before and after) and
one per shape counter. A live agent is not deterministic, so compare a skill edit over
several runs rather than one.

### Output

Every run writes `bench/out/skill_eval_<task>_<runner>_<ts>.json` (`--out-dir` moves it).
`--baseline` also writes `bench/out/skill_eval_<task>_baseline.json`, the reference
`--compare` reads. `bench/out/` is gitignored.

## The plugin eval suite

```bash
claude plugin eval integrations/claude-code-plugin --trust-plugin --no-publish --scaffold \
  --tag loom-memory --allow-tools Bash --runs 3 --threshold 1.0 --json evals-result.json

claude plugin eval integrations/claude-code-plugin --trust-plugin --no-publish --scaffold \
  --tag loom-switch --runs 3 --threshold 1.0 --json switch-evals-result.json
```

The second command runs the `loom-switch` cases: what the agent says and calls when the
person asks it not to keep something, after the switch skill's two forms, and when the
`loom-session` skill is asked to continue a workstream, which only the person binds. The first
also runs the case where the person asks it not to keep something and the case where a
`loom: save` line reaches the agent with no Loom answer, which grade the `loom-memory`
skill's text, the capture-review cases, which grade its "Review" section
and run the plugin's script through Bash (`--allow-tools Bash` grants it), and the
decisions cases, which grade its "Choices" section: a choice between options is recorded
with `decision.record`, each rejected option with why, and a team choice the repository's
trunk refuses is recorded in the session's namespace. It also runs the `loom-kinds` cases,
which grade its "Development knowledge" section: a benchmark that shows a hypothesis wrong
is recorded with `experiment.record`, an approach dropped for cost is set aside rather
than deleted, and `memory.chain` is read before a decision is reversed or explained,
naming a waiting suggestion only as unaccepted, never as a reason.

This grades each run from the tool trace, offline: the Loom MCP server is a mock
(`evals/mocks/loom/`), so nothing is written. A case runs in the session a plugin user
has:

- The mocked tools are seven tools the plugin's connection lists (`loom_memory_set`,
  `loom_memory_get`, `loom_memory_update`, `loom_memory_delete`, `loom_search`,
  `loom_decision_record` and `loom_op`), each with the description and input schema of that listing (`_tools.json`
  there, written by `python scripts/codegen/plugin_eval_tools.py`). An op that connection
  does not list is called through `loom_op`.
- One agent mock answers all seven: the judge model answers each call from the instructions
  in `evals/mocks/loom/_server.md`, which give each tool's and each op's reply fields, and
  from the session's earlier calls through any of the tools. A `loom_memory_get` answers
  the row a `loom_memory_set` wrote, a `loom_search` finds it, and a `working_memory.get`
  answers the block a `working_memory.set` wrote.
- Its answers vary between runs and with `--judge-model`, and each call adds a model call
  to the run's cost and time. A run's loom calls share a budget of four times the case's
  `max_turns`, and each memory case sets `timeout_seconds: 900`.
- The stand-in matches a search by shared words, with no embedding, and answers memory
  rows only. Before a session's first call it holds a fact of the report case that
  another person wrote and locked: a write to it is refused as the server refuses
  one, and `knowledge.reports.submit` through `loom_op` files the report. It also holds
  a note kept for one branch, which a search finds only with `include_scoped: true`, and
  the rows of a namespace of development knowledge, which the `loom-kinds` cases read. A
  decision recorded in the reader case's trunk is refused as the server refuses a reader's
  write.
  No other writer acts during a session, and nothing survives the run.
- `--scaffold` runs each case's scaffold script. It saves a placeholder credential in the
  run's temporary home, so the plugin's session-start hook attempts no sign-up and prints
  no notice, and the alert case's script copies the file its prompt names into the
  workspace.
- The script refuses to start a run while a server answers on port 7777 of the machine: the
  plugin's hooks would send the session to it.

Graders use only documented grader types:

- `tool_used` with `min: 0` and `max: 0` on memory writes whose input has a hash key, a
  JSON-string-of-JSON value, a value over about 2 KB, a lease or lock key, or a versioned
  revision key: the shapes `namespace.audit` grades critical or warning. Both bounds are
  given because `min` is 1 when a grader gives none;
- `tool_used: Skill` matching `loom-memory`, the plugin-fired indicator;
- positive minimums for per-item claims and, through `loom_op`, for a typed record per item,
  a working-memory write, a problem report that names its fact and the version read, and a
  document write whose `decisions` argument names each decision the brief gives;
- `tool_used` with `min: 0` and `max: 0` on a write to a fact the session may not change.

There are no `llm` graders: a rubric read of the prose is not a gate. `--tag loom-memory`
keeps the cases whose `prompt.md` front matter carries that tag, and `--case` filters by
name glob (`--case sre_alert_investigation`); the `loom-memory/` folder is not part of a
case's name. A filter that matches no case prints `No eval cases found`: that run graded
nothing. `--ablation with-without`, the default when the plugin resolves, reports how
often the same prompt without the plugin trips the same graders.

The framework has no script grader, so the namespace-level grade is a second command.
With `--mocks off --allow-real-servers --allow-tools "mcp__plugin_clickhouse-loom_loom__*"`, a
writer token in `LOOM_API_KEY` and no `--scaffold` (its scripts refuse where a server
answers), the agent writes to the case's namespace, and
`bench/skill_eval.py --task <case> --runner manual --audit-only` grades it. In such a run
the alert case cannot read its model file, which only its scaffold script copies into the
workspace.

## Reading a failure

Each finding's remedy is the writer-side fix. The `loom-optimize` skill maps the same
codes to reworking rows that already exist ([optimize a namespace](../guides/optimize-namespace.md)).

| Finding                                    | The rule that did not land                                    |
| ------------------------------------------ | ------------------------------------------------------------- |
| `double_encoded_values`                    | Send the value once; never `json.dumps` a string twice.       |
| `hash_keys`                                | Keys are readable `<scope>/<kind>/<id>`, not hashes.          |
| `coordination_as_memory`                   | Leases and locks belong in working memory.                    |
| `exact_key_store`                          | Keep the pointer in working memory instead of polling by key. |
| `oversized_values`, `json_prefix_excerpts` | A document goes to knowledge, with a short pointer row.       |

A run that passes the audit with `documents: 0` on the SRE task kept the large model
where search cannot reach it. Read the shape line, not only the verdict.

## Adding a task

A new brief needs front matter, a `skill-eval-…` namespace named in its body, and the
closing sentence that the namespace will be audited (a `grade: calls` brief needs its
session and rules in its front matter instead, and no plugin eval case); a matching plugin eval case with a
byte-identical body, `tags: [loom-memory]` in its front matter and a `case.yaml` naming a
scaffold script that sources `evals/session.sh`; and an update to the task list
`tests/unit/test_skill_eval.py` pins.
See [adding a case](./adding-a-case.md#skill-eval-tasks).

## What this does not measure

Recall quality. Whether the claims an agent wrote answer next week's question is a recall
benchmark's job ([overview](./overview.md)); this grades the shapes that make recall
impossible.

## Related

- [Investigation agent memory](../guides/investigation-agent-memory.md): the recipe the
  good replay follows.
- [Optimize a namespace](../guides/optimize-namespace.md): reworking rows the audit flags.
- [Claude Code plugin](../features/integrations/claude-code.md) and
  [Codex](../features/integrations/codex.md).
- [`integrations/claude-code-plugin/evals/README.md`](../../integrations/claude-code-plugin/evals/README.md).
