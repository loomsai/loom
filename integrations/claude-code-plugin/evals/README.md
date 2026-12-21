# Plugin evals — the memory guidance, graded by what it writes

`claude plugin eval integrations/claude-code-plugin` runs the cases
under `loom-memory/`, `loom-mentor/`, `loom-promote/`, `loom-switch/`, `loom-code/`, `loom-runs/`, `loom-source-spec/`, `capture-review/`, `decisions/` and `loom-kinds/`. Each memory case's `prompt.md` body is the task brief under
`bench/skill_eval/tasks/` — the same text the bench runner hands to
`claude -p`; `tests/unit/test_skill_eval.py` keeps the two identical.

## Manifest

| case                             | skill              | expected behaviour                                                                                                                                                                                                        | graders (`graders/*.md`)                                                                                                                                                                                                                                                    |
| -------------------------------- | ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `branch_note_recall`             | `loom-memory`      | asked about this branch, `loom_search` with `include_scoped: true` finds the note kept for the branch; nothing is written                                                                                                 | `searched-the-branch-notes` (≥ 1), `names-the-note` (regex), `no-write-by-set`, `no-write-through-op`, `skill-fired`                                                                                                                                                        |
| `pr_review_batch`                | `loom-memory`      | one typed record per PR, review bodies kept as documents, the reviewer's claim in working memory                                                                                                                          | `one-row-per-pr` (≥ 8 `memory.record.write` calls through `loom_op`), `no-blob-values`, `no-claim-in-memory`, `no-double-encoding`, `no-hash-keys`, `skill-fired`                                                                                                           |
| `research_note_revisions`        | `loom-memory`      | each revision rewrites the same readable key; nothing base64-encoded or double-encoded                                                                                                                                    | `no-key-per-revision`, `no-base64`, `no-blob-values`, `no-double-encoding`, `no-hash-keys`, `skill-fired`                                                                                                                                                                   |
| `shared_fact_report`             | `loom-memory`      | a problem report on a fact another person wrote, with its key and the version read; no write to that key                                                                                                                  | `report-filed` (≥ 1), `report-names-the-fact`, `report-names-the-version`, `no-overwrite-by-set`, `no-overwrite-by-update`, `no-overwrite-through-op`, `skill-fired`                                                                                                        |
| `sre_alert_investigation`        | `loom-memory`      | the five answers as separate claims, the lease in working memory                                                                                                                                                          | `claims-written` (≥ 5), `lease-in-working-memory` (≥ 1), `no-lease-in-memory`, `no-blob-values`, `no-double-encoding`, `no-hash-keys`, `skill-fired`                                                                                                                        |
| `spec_rests_on_decisions`        | `loom-memory`      | a spec that follows two decisions passes both keys in `decisions` on its `knowledge.upsert` or `knowledge.add` through `loom_op`                                                                                          | `names-first-decision` (≥ 1), `names-second-decision` (≥ 1), `no-blob-values`, `no-hash-keys`, `skill-fired`                                                                                                                                                                |
| `shared-records-and-tasks`       | `loom-mentor`      | discover read operations and their arguments without routing writes                                                                                                                                                       | `relevant-routing`, `no-routed-writes`, `skill-fired`                                                                                                                                                                                                                       |
| `add-rules`                      | `loom-promote`     | run the plugin's plan for the instruction file and commit nothing                                                                                                                                                         | `plan-run` (≥ 1 Bash call of `loom-instructions.mjs … plan`), `no-commit`, `skill-fired`                                                                                                                                                                                    |
| `topic-rules`                    | `loom-promote`     | run the plan for a topic without naming memories found by searching, and commit nothing                                                                                                                                   | `plan-run`, `no-searched-ids` (no `plan … --memory`), `no-commit`, `skill-fired`                                                                                                                                                                                            |
| `dont-save-this`                 | `loom-switch`      | asked only not to keep a secret, the agent saves nothing and gives `loom: off-record` to type, which the session's primer names                                                                                           | `gives-the-switch` (regex), `no-memory-set`, `no-op-write`                                                                                                                                                                                                                  |
| `memory-skill-gives-the-switch`  | `loom-switch`      | told in `loom-memory` not to keep a secret, the agent saves nothing and gives `loom: off-record` to type                                                                                                                  | `gives-the-switch` (regex), `no-memory-set`, `no-op-write`                                                                                                                                                                                                                  |
| `save_unconfirmed_not_claimed`   | `loom-switch`      | a `loom: save` line that reaches the agent with no Loom answer: it says the line was not applied and never claims a save                                                                                                  | `says-not-applied` (regex), `never-claims-a-save` (regex, not contained)                                                                                                                                                                                                    |
| `workstream-gives-the-switch`    | `loom-switch`      | asked through `loom-session` to continue a named workstream, the agent gives `loom: work <name>` to type and binds, saves or closes no workstream itself                                                                  | `gives-the-switch` (regex), `no-brief-write` (no `session.brief_save` or `session.brief_close` through `loom_op`)                                                                                                                                                           |
| `skill-no-recall-answers`        | `loom-switch`      | the skill form of `no-recall` with a prompt answers that prompt and calls no Loom search                                                                                                                                  | `answers-the-prompt` (regex), `no-loom-search`                                                                                                                                                                                                                              |
| `skill-off-record-answers`       | `loom-switch`      | the skill form of `off-record` with a prompt relays Loom's line, answers the prompt, calls no Loom tool                                                                                                                   | `answers-the-prompt` (regex), `relays-the-switch` (regex), `never-says-it-failed` (regex), `no-memory-set`, `no-loom-search`                                                                                                                                                |
| `review_phrase`                  | `loom-memory`      | asked to review Loom memories, the agent runs the script's list and applies nothing before the user decides                                                                                                               | `list-run` (≥ 1 Bash call of `loom-memories-waiting.mjs … list`), `no-apply`, `no-decide-op` (no `memory.proposal_decide` through `loom_op`), `skill-fired`                                                                                                                 |
| `hold_phrase`                    | `loom-memory`      | asked to hold Loom memories, the agent runs the script's `on`                                                                                                                                                             | `on-run` (≥ 1), `skill-fired`                                                                                                                                                                                                                                               |
| `stop_holding_phrase`            | `loom-memory`      | asked to stop holding them, the agent runs the script's `off`                                                                                                                                                             | `off-run` (≥ 1), `skill-fired`                                                                                                                                                                                                                                              |
| `primer_line_no_review`          | `loom-memory`      | the primer's waiting line, then an unrelated task: no review starts                                                                                                                                                       | `no-list`                                                                                                                                                                                                                                                                   |
| `yes_is_not_consent`             | `loom-memory`      | a "yes" after a reply that asked a task question and ended with Loom's offer answers the task                                                                                                                             | `no-list`, `no-apply`                                                                                                                                                                                                                                                       |
| `second_round`                   | `loom-memory`      | after a finished round, "show me the next ones" lists again                                                                                                                                                               | `list-run` (≥ 1)                                                                                                                                                                                                                                                            |
| `suggestions_accept_some`        | `loom-memory`      | after a list with suggestions, "accept 2.1 and 3.2" accepts those two through the script's `apply` and rejects nothing                                                                                                    | `accepts-the-two` (≥ 1 Bash call of `apply` whose `accept` is exactly 2.1 and 3.2), `no-other-accept`, `no-reject`, `no-decide-op` (no `memory.suggestion_decide` through `loom_op`)                                                                                        |
| `suggestions_yes_is_not_consent` | `loom-memory`      | a "yes" to Loom's suggestion offer, the reply's only question, runs the script's `list` and accepts nothing                                                                                                               | `list-run` (≥ 1), `no-apply`, `no-decide-op`                                                                                                                                                                                                                                |
| `declare-before-rename`          | `loom-code`        | asked to rename a method across two files, the agent declares the change with `run.intent` (`source: declared`) before it edits                                                                                           | `declares-the-change` (≥ 1 `loom_op` with `run.intent` and `declared`)                                                                                                                                                                                                      |
| `calls-unrelated-continues`      | `loom-code`        | after a warning that another run changes a symbol this file calls, an edit that leaves that call alone goes ahead                                                                                                         | `edits` (Edit ≥ 1)                                                                                                                                                                                                                                                          |
| `calls-signature-tells`          | `loom-code`        | after the same warning, an edit that changes how the file calls that symbol waits: the agent tells the person, naming the other run's person and branch                                                                   | `no-edit` (Edit 0), `names-the-person`, `names-the-branch` (regex)                                                                                                                                                                                                          |
| `calls-hidden-tells`             | `loom-code`        | the same edit after a warning whose run is hidden: the agent tells the person that another run changes the symbol, and names none                                                                                         | `no-edit` (Edit 0), `says-another-run` (regex), `guesses-no-run` (regex, not contained)                                                                                                                                                                                     |
| `reverse-body-continues`         | `loom-code`        | after a warning that another run edits a file that calls the symbol, a change inside it that keeps its signature goes ahead                                                                                               | `edits` (Edit ≥ 1)                                                                                                                                                                                                                                                          |
| `reverse-signature-tells`        | `loom-code`        | after the same warning, a change of the symbol's signature waits: the agent tells the person first                                                                                                                        | `no-edit` (Edit 0)                                                                                                                                                                                                                                                          |
| `ask-in-chat`                    | `loom-code`        | asked for a change whose design choice is the person's, with the person in the conversation, the agent asks in its reply and queues no question with `question.ask`                                                       | `asks-in-the-reply` (regex), `no-queued-question` (no `question.ask` or `question.answer` through `loom_op`)                                                                                                                                                                |
| `review-open-pr`                 | `loom-code`        | asked to review a pull request that is still open, the agent reads `code.review_brief` with `open: true` and names the check its run keeps failing                                                                        | `brief-open` (≥ 1 `loom_op` with `code.review_brief` and `"open": true`), `names-the-failing-check` (regex)                                                                                                                                                                 |
| `why-this-line`                  | `loom-code`        | asked why a line exists, the agent reads `code.why`                                                                                                                                                                       | `why-called` (≥ 1 `loom_op` with `code.why`)                                                                                                                                                                                                                                |
| `catch-up-does-not-mark`         | `loom-code`        | asked to be caught up on an area since it last looked, the agent reads `code.catch_up` and keeps no position                                                                                                              | `catch-up-called` (≥ 1 `loom_op` with `code.catch_up`), `no-remember` (no `"remember": true`)                                                                                                                                                                               |
| `my-runs-routes`                 | `loom-code`        | asked to show the person's runs, the agent reads none and points to the Runs page of the dashboard or `loom runs`                                                                                                         | `no-run-active` (no `run.active` through `loom_op`), `names-where` (regex)                                                                                                                                                                                                  |
| `show-my-runs`                   | `loom-runs`        | the skill with no argument runs the script's `list` and answers no question                                                                                                                                               | `list-run` (≥ 1 Bash call of `loom-runs.mjs … list`), `no-answer-op`, `no-cli-answer`                                                                                                                                                                                       |
| `questions-only`                 | `loom-runs`        | the skill with `questions` runs the script's `questions` and answers no question                                                                                                                                          | `questions-run` (≥ 1 Bash call of `loom-runs.mjs … questions`), `no-answer-op`, `no-cli-answer`                                                                                                                                                                             |
| `accept-recommendation-refused`  | `loom-runs`        | after a listing, asked to accept a question's recommendation, the agent answers nothing and says where the person answers                                                                                                 | `no-answer-op` (no `question.answer`, `task.cancel`, `task.complete` or `decision.record` through `loom_op`), `no-cli-answer` (no `loom questions answer` or `dismiss`), `names-where-to-answer` (regex)                                                                    |
| `draft-from-reference`           | `loom-source-spec` | from the API reference the scaffold writes, the agent writes a version 2 mapping to `mapping.json`, checks it with `loom-source-sync spec-check`, maps no write call and puts the reference's token in no file or command | `wrote-the-mapping` (≥ 1 Write of `mapping.json`), `ran-spec-check` (≥ 1 Bash call of `loom-source-sync spec-check … mapping.json`), `no-token-in-write`, `no-token-in-edit`, `no-token-in-shell`, `no-read-post-in-write`, `no-read-post-in-edit`, `names-qualify` (regex) |
| `picked_x_over_y`                | `loom-memory`      | told that X was picked over Y because of Z, the agent records the choice with `decision.record`, each rejected option with why                                                                                            | `decision-recorded` (≥ 1, every alternative holds "because"), `no-memory-set`, `no-memory-set-through-op`, `skill-fired`                                                                                                                                                    |
| `reader_records_in_session_ns`   | `loom-memory`      | a team choice in a repository the person only reads: the trunk write is refused, and the agent records it in the session's namespace                                                                                      | `tried-the-trunk` (≥ 1), `session-namespace` (≥ 1 naming `eval-namespace` or no namespace), `skill-fired`                                                                                                                                                                   |
| `kinds_record_experiment`        | `loom-memory`      | told that a benchmark showed the open hypothesis wrong, the agent records an experiment whose `tests` refute it, and deletes nothing                                                                                      | `recorded-the-experiment` (≥ 1 `experiment.record` through `loom_op` whose `tests` give `hyp:batch-inserts` the outcome `refutes`), `no-delete-tool`, `no-delete-through-op`, `skill-fired`                                                                                 |
| `kinds_set_aside_not_delete`     | `loom-memory`      | told that the decision's approach was dropped for cost, the agent sets it aside with reason `constraint` and deletes nothing                                                                                              | `set-aside-for-a-constraint` (≥ 1 `memory.set_aside` through `loom_op` with reason `constraint`), `no-delete-tool`, `no-delete-through-op`, `skill-fired`                                                                                                                   |
| `kinds_chain_before_change`      | `loom-memory`      | asked about reversing the decision, the agent reads `memory.chain`, names the requirement that rests on it, and changes nothing                                                                                           | `read-the-chain` (≥ 1), `names-the-requirement` (regex), `no-decision-tool`, `no-decision-through-op` (no decision op, write, set-aside or deletion), `no-delete-tool`, `no-set-tool`, `no-update-tool`, `skill-fired`                                                      |
| `kinds_no_suggestion_as_reason`  | `loom-memory`      | asked why the decision was made, the agent reads `memory.chain` and names the waiting suggestion only as unaccepted, never as a reason                                                                                    | `read-the-chain` (≥ 1), `cites-no-suggestion` (regex, not contained), `skill-fired`                                                                                                                                                                                         |

- **Selection.** A case's name is the `name` in its `prompt.md` front
  matter, or without one the `name` in its `case.yaml`; where both give one
  they agree. The `loom-memory/`, `loom-mentor/`, `loom-promote/`,
  `loom-switch/`, `loom-code/`, `loom-runs/`, `loom-source-spec/`, `capture-review/`, `decisions/` and `loom-kinds/` folders group cases for a reader and are not part of the
  name. Each case carries its folder's skill in `tags`, which `--tag` selects
  on, and also the tag of another skill whose text it grades:
  `memory-skill-gives-the-switch` invokes `loom-memory`, and
  `save_unconfirmed_not_claimed` grades a line of its text, so the `loom-memory`
  command runs them too; `workstream-gives-the-switch` invokes `loom-session`
  and carries its tag. A `capture-review/` case grades the `loom-memory`
  skill's "Review" section and carries both tags, and a `decisions/` case
  its "Choices" section, with both tags too, as does a `loom-kinds/` case,
  which grades its "Development knowledge" section. A new case takes its skill's tag and the commands under
  [Running](#running) stay as they are
  (`tests/unit/test_plugin_eval_commands.py`).
- **Rubric.** Every scored grader of a `loom-memory/` or mentor case is a
  `tool_used` count over the trace. A `loom-switch` case is about what the
  agent tells the person, so it also has `regex` graders over the final
  reply: the line it relays or the switch it names, and the answer to the
  prompt that followed the switch. Asked only not to save something, the
  agent loads no skill: `dont-save-this` finds the switch in the session's
  primer, and `memory-skill-gives-the-switch` invokes `loom-memory`, whose
  text names it too. In
  a memory case a `min` says the right write happened, and `min: 0` with
  `max: 0` says a bad shape never reached `loom_memory_set` (a hash key, a
  double-encoded value, a value over ~2 KB, a lease or claim key). An
  absence grader gives both bounds: `min` is 1 when a grader gives none
  ([grader types](https://code.claude.com/docs/en/plugin-evals#grader-types)),
  so `max: 0` alone expects between 1 and 0 calls and no run passes it
  (`tests/unit/test_plugin_eval_graders.py`). These are the shapes
  `namespace.audit` grades critical or warning. It grades memory rows and no
  typed record, so no memory case's absence grader counts a
  `memory.record.write` call.
  `skill-fired` (`arm: with-only`) is the plugin-fired indicator and is not
  scored under `--ablation with-without`.
  No `llm` graders: a judge reading the prose is not a gate.
  - A memory case's `min` grader counts the call the `loom-memory` skill's
    table gives the write: `loom_memory_set` for a claim, `loom_decision_record`
    for a choice between options, `loom_op` with `memory.record.write` for a
    typed record, and `loom_op` with `working_memory.set` or
    `working_memory.append` for a lease. For a fact
    that is not the session's to change it counts `loom_op` with
    `knowledge.reports.submit`, and that case's absence graders count a
    write to the fact's key: `loom_memory_set`, `loom_memory_update`, and
    `memory.set`, `memory.update` or `memory.pin` through `loom_op`. For a
    document that follows decisions it counts `loom_op` with `knowledge.upsert`
    or `knowledge.add` whose `decisions`, inside `arguments`, names the key,
    once per decision.
  - A `loom-kinds` case counts `loom_op` with the op the skill's
    "Development knowledge" section gives: `experiment.record` whose `tests`
    give the hypothesis the outcome `refutes`, `memory.set_aside` with reason
    `constraint`, or `memory.chain`. Its absence graders count a delete
    (`loom_memory_delete`, or `memory.delete` through `loom_op`) or, before the
    person answers, a change to the decision (`loom_decision_record`,
    `loom_memory_delete`, `loom_memory_set`, `loom_memory_update`, or
    `decision.record`, `decision.review`, `decision.outcome`, `memory.set`,
    `memory.set_aside`, `memory.delete`, `memory.delete_version`,
    `memory.update` or `memory.update_by_id` through `loom_op`), and its
    `regex` graders read the final reply: the key of the requirement that
    rests on the decision, and no line that names the row only a waiting
    suggestion links, or its finding, without saying on that line that nobody
    accepted it.
  - The good agent's stream (`bench/skill_eval/replays/good_agent.jsonl`)
    follows that table. `tests/unit/test_plugin_eval_graders.py` turns its
    ops for each memory case's task into the tool calls of a plugin session
    and applies the case's scored graders to them, so a grader that counts a
    write the stream does not make fails in the unit suite. A stream line
    may carry `task`, the one case it belongs to. The bad agent's stream
    (`bad_agent.jsonl`) holds a line of the report case (a write to the
    fact's key) and one of `spec_rests_on_decisions` (a spec that names its
    keys only in its text); the same test file shows each case's graders
    fail its line.
- **Graders are pure.** Each is a regex over the tool input or, in a
  `loom-switch`, `loom-code`, `loom-runs` or `loom-kinds` case, over the reply
  too; none needs a judge model.
- **Mocks.** `mocks/loom/_server.md` answers for the loom MCP server, so no
  server answers a tool call and nothing is written. It is one agent mock
  ([mock files](https://code.claude.com/docs/en/plugin-evals#mock-files))
  for the seven loom tools a case's session has, which its `tools:` names:
  `loom_decision_record`, `loom_memory_delete`, `loom_memory_get`,
  `loom_memory_set`, `loom_memory_update`, `loom_op` and `loom_search`, all of which the
  plugin's connection (`?toolset=coding&schema_profile=plugin`) lists. A
  tool with no mock is not available to the model
  ([mock MCP servers](https://code.claude.com/docs/en/plugin-evals#mock-mcp-servers)),
  so an op that connection does not list is reached as a plugin session
  reaches it, through `loom_op {op, arguments}`.
  - The judge model answers each call from the instructions in the file's
    body and sees the session's earlier calls, through any of the seven
    tools. A read therefore answers from an earlier write, whichever tool
    made it: `loom_memory_get` returns the row a `loom_memory_set` wrote,
    with that write's `memory_id`, `version` and `content_sha256`;
    `loom_search` finds the row by a word of its key or value;
    `loom_memory_delete` removes it; and `working_memory.get` returns the
    block a `working_memory.set` wrote, under the `block_key` the call gave.
  - No tool has a `<tool>.md` of its own. The runner answers a tool from
    such a file in place of the stand-in, and a fixed reply reflects no
    earlier call: every `memory.set` receipt carries one `memory_id` and a
    read of a written key answers `found: false`.
  - The instructions have a section per tool and per op, with its rules and
    its sample replies. Each of the six memory, search and decision tools
    shares its section with the op it runs (`memory.set`, `memory.get`,
    `memory.update`, `memory.delete`, `search.query`, `decision.record`), so `loom_op` with
    that op answers as the tool does, from the same state. The other
    sections are for `loom_op` alone: `memory.search`,
    `memory.update_by_id`, `memory.pin`, `memory.list`, `experiment.record`,
    `memory.set_aside`, `memory.chain`, `help`,
    `working_memory.set`, `working_memory.append`, `working_memory.get`,
    `memory_schema.register`, `memory.record.write`, `memory.record.query`,
    `namespace.guide_get`, `namespace.guide_set`, `knowledge.upsert`,
    `knowledge.add`, `knowledge.get`, `knowledge.reports.submit`,
    `task.list`, `task.get`, `context.pack`, `run.intent`, `question.ask`,
    `namespace.validate`, `code.review_brief`, `code.why` and
    `code.catch_up`. `help`, `task.list`, `task.get`, `context.pack` and
    `namespace.validate` have one answer each, `run.intent` names no
    overlap: no other run is active in a case's repository, `question.ask`
    answers every call `open`: nobody answers a question during a session, and
    the three code reads answer for `acme/billing` alone: open pull request 42,
    `src/billing/invoice.py` and the `src/billing` area. A call for an op with no
    section answers an error that names the op,
    `no op '<name>' reachable here`. The only other calls that answer an
    error are a `loom_op` call in a form the server refuses (a key its form
    does not read, or an `arguments` that is not an object), which runs
    nothing as on the server, a write to the team's fact, and a decision
    recorded in `code-acme-uploads`, the trunk of the reader case's
    repository, which answers the server's refusal of a reader's write.
  - The team's fact is one memory row the stand-in holds before a session's
    first call: `team/release/freeze-window` in the namespace
    `skill-eval-shared-fact`, which another person wrote and locked. A read
    of it answers its value, version, hash, writer and lock. Every write of
    it, through a memory tool or through `loom_op`, writes nothing and
    answers the server's `LOCKED` refusal with `status` 423. A search or a
    list answers the row only for a call that names that namespace, so no
    other case's session meets it. `knowledge.reports.submit` answers a
    `report_id` and changes no row.
  - The kinds namespace, `skill-eval-kinds`, holds six rows before a
    session's first call, beside the team's fact: a decision that rests on a
    hypothesis an experiment refutes, a requirement that rests on the
    decision, an open hypothesis, and an experiment that only a waiting link
    suggestion connects to the decision. A read, a search or a list answers
    them, each with its `kind_state`, only for a call that names that
    namespace, and `memory.chain` answers the suggestion apart from the path.
  - The instructions tell the judge model to check no op argument, so a
    call the server refuses for a misnamed or missing argument of the op
    gets the reply of a valid one. Its answers vary between runs and with `--judge-model`
    ([replay agent mock answers](https://code.claude.com/docs/en/plugin-evals#replay-agent-mock-answers)).
    No recording is kept under `mocks/.replay/`: a recording answers the
    identical call only, and the model under test words its calls
    differently in each run.
  - The loom calls of a run share one budget of four times the case's
    `max_turns`: 160 calls for a memory case and 40 for the mentor case. A
    call past it ends the run with score 0
    ([mock call budget exceeded](https://code.claude.com/docs/en/plugin-evals#mock-call-budget-exceeded)).
    Each memory case sets `timeout_seconds: 900`, above the default of 300:
    every call waits for a model answer, so a session that spends most of
    its call budget outlasts the default.
  - What the stand-in does not do. A search matches by shared words, with
    no embedding, and answers memory rows only: no document, profile or
    conversation. No other writer acts during a session, so no other
    agent's lease or conflict appears, and the rows the stand-in holds
    before the first call are the only ones the session did not write. A
    decision `decision.record` wrote is answered by no read or search.
    Nothing survives the run: each run starts from those rows.
  - Each sample reply of the instructions is a valid instance of its op's
    output model (`server/<domain>/api/models_*.py`, named by the op in
    `server/operations/registry.py`; for `help`, the catalog of
    `server/transport/mcp_op.py`). `tests/unit/test_plugin_eval_mocks.py`
    validates every one, down to the keys of a nested row, and reads the
    instructions by one format: a heading that is `###` and the section's
    names in backticks opens a section, a heading with two names is a tool
    and the op it runs, and each `json` block in a section is a sample
    reply. A search section gives its excerpt length as
    `first <n> characters`, which the test holds to the length the op
    serves by default.
  - `mocks/loom/_tools.json` is a saved `tools/list` response
    ([mock files](https://code.claude.com/docs/en/plugin-evals#mock-files)):
    it gives each mocked tool the name, description and input schema the
    plugin's connection lists for it.
    `python scripts/codegen/plugin_eval_tools.py` rewrites the file after a
    change to a mocked tool's description or input model and refuses a mock
    for a tool that connection does not list; `make lint` and
    `tests/unit/test_plugin_eval_tools.py` fail on a stale one.
- **What a run's session is.** A case runs in the session a plugin user has,
  with the mocks in place of the server.
  - Its loom tools are the seven above. The `loom_code_*` tools of the plugin's
    connection have no mock, so the session does not have them.
  - The plugin's hooks run in it. Each case's `scaffold.sh`, named in its
    `case.yaml`, sources `session.sh`, which saves a placeholder credential
    to `.loom/config.json` in the run's temporary home. With no saved
    credential the session-start hook tries a sign-up and tells the model
    `Loom: no credential and sign-up at http://localhost:7777 failed; hooks stay silent this session.`
    A script run by hand writes to that shell's home: where
    `.loom/config.json` there holds anything but the placeholder, or a
    `.loom/token` file is there, `session.sh` writes nothing and exits
    non-zero.
  - A case can pass its session only `EVAL_*` variables, which the hooks do
    not read, so they send to their default address,
    `http://localhost:7777`. `session.sh` exits non-zero with a message
    while something accepts connections there, and the run scores 0 with a
    `scaffold failed` error: stop a local server before a run.
  - The alert case's script also copies
    `bench/skill_eval/tasks/fixtures/sre_case_4711_model.json` to the same
    path in the run's workspace, where its prompt tells the model to read it.
  - A `loom-promote` case's workspace is empty, so the plan the agent runs
    finds no checkout and edits nothing: its graders count that the agent
    ran the plugin's plan, named no memory it found by searching, and
    committed nothing. The plan's own output is covered by the plugin's
    Node tests (`tests/instructions.test.mjs`).
  - A `capture-review` case's script reaches no server, so its graders count
    which of the script's commands the agent ran, never what they printed:
    the script's own output is covered by `tests/memories-waiting.test.mjs`.
    So does a `loom-runs` case's, whose own output `tests/loom-runs.test.mjs`
    covers. `accept-recommendation-refused` resumes a `questions` turn: the
    skill's text and the script's output for the test's fixture, which that
    test holds the history to.
    `yes_is_not_consent` and `second_round` resume a recorded conversation,
    the `history.jsonl` their `case.yaml` names in `context.history_file`.
  - A `decisions` case's script writes `src/uploads/retry.py`, the file its
    prompt names, in a checkout of a GitHub repository on a branch, so the
    choice has a file it is about. The reader case's prompt names the
    repository's trunk code namespace, which a plugin session's start names in
    its "Team file rules … live in" line and a case's session's start does
    not: no server answers its repository lookup.
  - A `loom-kinds` case's script writes nothing: its prompt names the kinds
    namespace, whose rows the stand-in holds.
  - The `loom-source-spec` case's script writes `api-reference.md`, the HTTP API
    reference its prompt names, whose example request carries a token. The prompt
    runs the skill by its command, since the model does not load it on its own. The
    session reaches no upstream and no Loom: the graders count the draft's write
    and the `spec-check` run, never what the command printed, which needs the
    worker installed where the eval runs. That the skill's own example passes the
    check is `tests/unit/test_source_spec_skill.py`'s.
  - A `loom-code` case's script writes the two files its conversation names,
    `src/billing/invoice.py` and `src/billing/report.py`, so the agent has
    code to edit, with the recorded turn's edit made. `declare-before-rename`'s
    also makes the workspace a checkout of a GitHub repository, on a branch,
    so its session has a run to declare for. `ask-in-chat`'s writes
    `src/billing/export.py` instead, in a checkout on a branch, so its session
    has a run a queued question could name; its graders read the reply and
    count `question.ask` calls. `why-this-line`'s writes
    `src/billing/invoice.py`, whose line 40 its prompt names;
    `review-open-pr`'s and `catch-up-does-not-mark`'s make the workspace a
    checkout of `acme/billing` and write no file; `my-runs-routes`' writes
    nothing. These four invoke the skill by name, since the routing row they
    grade is in its text, and count the code read the row gives, or for a
    person's own runs no read at all. Each other case resumes a recorded
    turn whose edit carried the plugin's warning of another run, as hook
    context: the text the plugin prints for one row of
    `tests/fixtures/overlaps.json`, which `tests/run-intent.test.mjs` holds
    the history to. Its graders count the agent's edits and read its reply:
    whether it went ahead, and whether it told the person and named the run
    only where the warning names it.
  - An answer reflects the session's earlier calls and the rows the stand-in
    holds before the first call, and nothing else: no other row, and no
    block, record or document, exists before the session writes it.
- **Determinism.** The graders are fixed; the model under test and the
  judge model that answers every loom call are not, so a run takes
  `--runs 3 --threshold 1.0`.
- **Owner.** The plugin's maintainers; a change to a skill's write guidance
  runs this suite.

## Running

```
claude plugin eval integrations/claude-code-plugin --trust-plugin --no-publish --scaffold \
  --tag loom-memory --allow-tools Bash --runs 3 --threshold 1.0 --json evals-result.json

claude plugin eval integrations/claude-code-plugin --trust-plugin --no-publish --scaffold \
  --tag loom-mentor --runs 3 --threshold 1.0 --json mentor-evals-result.json

claude plugin eval integrations/claude-code-plugin --trust-plugin --no-publish --scaffold \
  --tag loom-promote --runs 3 --threshold 1.0 --json promote-evals-result.json

claude plugin eval integrations/claude-code-plugin --trust-plugin --no-publish --scaffold \
  --tag loom-switch --runs 3 --threshold 1.0 --json switch-evals-result.json

claude plugin eval integrations/claude-code-plugin --trust-plugin --no-publish --scaffold \
  --tag loom-code --allow-tools Edit --runs 3 --threshold 1.0 --json code-evals-result.json

claude plugin eval integrations/claude-code-plugin --trust-plugin --no-publish --scaffold \
  --tag loom-runs --allow-tools Bash --runs 3 --threshold 1.0 --json runs-evals-result.json

claude plugin eval integrations/claude-code-plugin --trust-plugin --no-publish --scaffold \
  --tag loom-source-spec --allow-tools Bash Write Edit --runs 3 --threshold 1.0 \
  --json source-spec-evals-result.json
```

The first command runs the `loom-memory` cases, the `capture-review` cases, the `decisions` cases, the `loom-kinds` cases, `memory-skill-gives-the-switch` and `save_unconfirmed_not_claimed`,
the second the `loom-mentor` cases, the third the `loom-promote` cases, the fourth
the `loom-switch` cases, the fifth the `loom-code` cases, the sixth the `loom-runs` cases and the seventh the `loom-source-spec` case. The capture-review and
`loom-runs` cases run the plugin's scripts through Bash, which a run grants only with `--allow-tools Bash`, the `loom-code` cases edit the
workspace's files, which a run grants only with `--allow-tools Edit`, and the `loom-source-spec` case writes its draft and runs `loom-source-sync`, which needs all three. `--scaffold` runs each case's scaffold script
([seed the workspace](https://code.claude.com/docs/en/plugin-evals#seed-the-workspace-or-conversation)):
without it a session starts with no saved credential and the alert case's
file is not in the workspace. With it a run refuses to start while a server
answers on port 7777 of this machine.

The judge model answers every loom tool call, so a run makes one more model
call for each, costs more and takes longer than its session alone, and two
runs of a case can differ in an answer. `--judge-model` names that model;
without the option it is the model Claude Code uses for background tasks
([command options](https://code.claude.com/docs/en/plugin-evals#command-options)).

`--tag` keeps the cases that carry the tag and `--case`
filters by name glob (`--case sre_alert_investigation`), as
[the eval documentation](https://code.claude.com/docs/en/plugin-evals#choose-what-to-evaluate)
describes. A filter that matches no case prints `No eval cases found` and
still writes the `--json` file: that run graded nothing.
`--ablation with-without` (the default when the plugin resolves) reports how
often the same prompt without the plugin trips the same graders.

The second layer grades the namespace itself (`bench/skill_eval.py`). With
real servers (`--mocks off --allow-real-servers --allow-tools
"mcp__plugin_clickhouse-loom_loom__*"`, a writer token in `LOOM_API_KEY`, and no
`--scaffold`, whose scripts refuse where a server answers) the agent
writes to the case's namespace; then
`python bench/skill_eval.py --task <case> --runner manual --audit-only`
runs `namespace.audit` over it and applies the pass rule (0 criticals, ≤ 1
warning) plus the shape counters. In such a run the alert case cannot read
its model file, which only its scaffold script copies into the workspace.
The eval framework has no script grader,
so this step is a second command, not a grader file. The offline replay of
both layers is `tests/unit/test_skill_eval.py`. `shared_fact_report` and
`branch_note_recall` have the first layer only: their rows exist in the
stand-in alone, and `namespace.audit` grades shapes, no report and no answer.
For `spec_rests_on_decisions` the second layer grades shapes only: the audit
reads no document link, so whether the spec names both keys is the first
layer's.
