# Measure what an agent's reads cost

`bench/trace_decompose.py` reads the OpenTelemetry GenAI spans an agent already exports
and reports, per group of questions, where its tokens, time and money go: tool
definitions, system prompt, history, tool results, model time and tool time. It needs no
Loom server, no credential and no provider key. This guide covers the inputs it reads, a
run, the report and the optional inputs that add time to first evidence, failed reads and
fallbacks after a cutover. The measures and their rules are defined in the
[methodology](../benchmarks/methodology.md#trace-decomposition).

The examples use one set of invented names: two agents export spans under the service
names `agent-a` and `agent-b-web`, each session is one question, and the agents call the
tools `search_notes`, `lookup_note`, `write_note` and Loom's `loom_search`.

## What it is for

Run it before a change to an agent's read path, to see which component is worth cutting,
and after it, on the same kind of traffic, to see what moved. Two cohorts in one run
compare two agents, or one agent before and after a change, on one set of rules.

## What it reads

- **Spans.** An OTLP JSON export (`ExportTraceServiceRequest`), JSONL of such exports, or
  JSONL of flat spans (`trace_id`, `span_id`, `name`, `start_time_unix_nano`,
  `end_time_unix_nano`, `attributes`, and optionally `resource` and `events`), each
  optionally gzipped. A directory is read for `*.json`, `*.jsonl` and their `.gz` forms.
  Both generations of the GenAI conventions read alike: `gen_ai.usage.input_tokens` or
  `gen_ai.usage.prompt_tokens`, the `gen_ai.input.messages` attribute or one span event
  per message, and `gen_ai.tool.definitions` and `gen_ai.system_instructions` where the
  exporter records them.
- **A cohort file**, the one required input besides the spans.

A generation span is one with `gen_ai.operation.name` `chat`, `text_completion` or
`generate_content`, or with token usage and no operation name. A tool span has
`execute_tool` or a `gen_ai.tool.name`. A span of any other operation, such as an
`embeddings` span or an `invoke_agent` span that carries the run's total usage, counts
only toward its question's wall time. Message text is measured while the file is read
and never kept.

## Write the cohort file

```json
{
  "version": 1,
  "cohorts": [
    { "name": "cohort-a", "attribute": "service.name", "equals": "agent-a" },
    { "name": "cohort-b", "attribute": "service.name", "prefix": "agent-b" }
  ],
  "question_attribute": "session.id",
  "tool_classes": [
    ["loom_search", "loom_read"],
    ["search_notes", "consumer_read"],
    ["lookup_*", "consumer_read"],
    ["write_note", "consumer_write"]
  ],
  "input_includes_cache": "auto",
  "cache_write_ttl": "5m"
}
```

| Field                      | Meaning                                                                                                                                                                                                                                  |
| -------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `version`                  | `1`.                                                                                                                                                                                                                                     |
| `cohorts`                  | Rules in order, each a span `attribute` with `equals` or `prefix`. A question belongs to the first rule any of its spans matches; a question no rule matches is reported under `unassigned`, never dropped.                              |
| `question_attribute`       | The span attribute that names a question. A span without it takes the question of its trace; with the field absent or empty, each trace is a question.                                                                                   |
| `tool_classes`             | `[pattern, class]` pairs, shell-style patterns tried in order. A class is `loom_read`, `loom_write`, `consumer_read`, `consumer_write` or `other`; a tool no pattern matches is `other`.                                                 |
| `input_includes_cache`     | `auto` (the default), `true` or `false`: whether the input token count includes the cached tokens. `auto` reads it as the uncached share when the cache counts exceed it ([the rule](../benchmarks/methodology.md#trace-decomposition)). |
| `cache_write_ttl`          | `5m` (the default) or `1h`: the cache-write rate the cost uses.                                                                                                                                                                          |
| `attribute_aliases`        | Extra attribute names to read for a figure, such as `{"input_tokens": ["llm.usage.input"]}`, tried before the conventions' names.                                                                                                        |
| `prompt_version_attribute` | A span attribute naming the prompt version; the report lists each version's first and last time per cohort.                                                                                                                              |
| `live_query_tools`         | Tool name patterns that query a live system; the report counts the steps that call one and the dependent-chain share.                                                                                                                    |
| `query_log`                | The cohort a query log belongs to and its column names ([failed reads](#failed-or-retried-reads)).                                                                                                                                       |

An unknown field at any level, a wrong type or an unknown class stops the run with exit
code 2 and one line naming the file and the field. The integration map is checked the
same way.

## Run it

```bash
PYTHONPATH=$PWD .venv/bin/python bench/trace_decompose.py spans/ --cohorts cohorts.json --out bench/out/read-cost
```

It writes three files to `--out` (default `bench/out/trace_decompose/`) and prints the
Markdown report:

| File              | Holds                                                                                                            |
| ----------------- | ---------------------------------------------------------------------------------------------------------------- |
| `components.json` | Per cohort: every measure, its label, the time window, models, spend and traffic shares, and the sum check.      |
| `components.md`   | The same as tables, with cohorts as columns.                                                                     |
| `questions.jsonl` | One line per question: its cohort, tokens, cost and label per component, time split, batches and first evidence. |

`--selftest` runs it on the synthetic spans in `bench/fixtures/spans/` and checks the
figures. The outputs stay under `bench/out/`, which Git ignores.

## Read the report

- **Tokens per question** gives each component's mean and its label. `estimated` means
  UTF-8 bytes / 4; `unavailable` means the spans lack the attribute, with the share of
  calls missing it. What the recorded regions leave of the provider's input count is the
  unsplit input.
- **Cost per question** prices each component at its cache share's rate. A model the
  price table lacks shows the cohort's cost as unpriced, with the share of calls on it;
  its tokens still count. A call without usage has no cost: a cohort where no call
  carried usage shows the cost as unavailable, and one where some calls lack it gives
  the cost of the rest with the share of calls left out. A prompt region whose
  attribute the spans lack, such as the tool definitions, reads unavailable when no
  call has it, else gives the share of calls missing it; that input is priced in the
  unsplit input.
- **Calls and turns** and **time to answer** show how many model steps a question takes
  and where the wall time goes: model time, the slowest call of each parallel tool batch,
  and the gap between them.
- **Upstream calls** count tool calls by class.
- **Sum check** compares each cohort's components with its calls' usage. A difference
  above 0.5% exits with code 3 after the files are written, and names the cohort and the
  calls at fault: a counted region larger than the input the provider reported, such as a
  count from an endpoint that tokenizes for another model.

## Count tool definitions exactly

The bytes / 4 estimate is fine for comparing cohorts on one model. For exact definitions
and system prompt sizes, point `--count-endpoint` at a service that answers
`POST {"model": ..., "kind": "definitions" | "system", "content": ...}` with
`{"tokens": N}`. Each distinct content is counted once per model; a failed count keeps the
estimate and is counted in `count_failures`. The request carries no auth header, so the
service runs beside the harness, not at a provider.

## Time to first evidence

`--citation-map` reads JSONL, one line per question with the ids and links its answer
cites:

```json
{ "question": "q-1042", "cited": ["note-0042"], "links": ["https://notes.example.com/n/42"] }
```

The first tool result that holds one of them, by end time, is the first evidence. The
report gives the time from the question's start and the tokens spent until then. A
question whose results hold none is `not_found`; a question the map lacks is
`unavailable`. A question with a call without usage before the evidence has no token
figure, and the cohort's median leaves it out and says how many it left out.

## Failed or retried reads

`--query-log` reads JSONL of the statements a cohort's tools ran, one per line. The
cohort file's `query_log` field names the cohort and maps the four columns the harness
reads:

```json
{
  "query_log": {
    "cohort": "cohort-a",
    "columns": {
      "ts": "event_time",
      "question": "session",
      "statement": "query",
      "error": "exception"
    },
    "error_classes": { "timeout": "(?i)timed out" }
  }
}
```

A non-empty error is a failure, classed by the first matching pattern: `unknown_column`,
`wrong_join`, `syntax`, `unknown_relation`, the file's own `error_classes`, else `other`.
The statement after a failure within `--retry-window-s` (default 120) is a re-issue, with
a changed or the same shape. Only rows of the named cohort's questions count; the report
gives the number of rows that match none of them. The report's header gives both counts,
also when the spans hold no question of the named cohort.

## Fallback rate after a cutover

When a read moves from a per-system tool to Loom, `--integration-map` counts, per week,
the questions that still called the old tool:

```json
{
  "version": 1,
  "integrations": [
    {
      "name": "notes",
      "cohorts": ["cohort-a"],
      "read_tools": ["search_notes"],
      "lookup_tools": ["lookup_*"],
      "cutover": "2026-03-02T00:00:00Z"
    }
  ],
  "holdback_attribute": "holdback"
}
```

A question is in scope when its cohort is listed, it started at or after the cutover and
no span marks it held back. Calls to a lookup tool, kept for reads before a write, are
counted apart and are not a fallback. The cutover needs a UTC offset.

## From a decomposition to a proved replay

A decomposition shows where an agent's tokens go on its own traffic. To ask whether the
same questions cost less, at the same answer quality, through Loom's read tools,
`bench/read_surface.py` replays them: `plan` pins the items, the arms, the margin and
each cohort's listings and recordings, and `run` plays each arm against recorded
per-system answers and a bench server. Before any number prints, `run` proves from the
requests sent, the calls and the server's ledger that each arm got exactly its planned
tools and techniques; an arm whose proof fails prints no number. The plan's
`--time-sd` flag takes the decomposition's spread of time to answer.

A replay's items, cohort files and recordings describe a deployment's own systems: keep
them outside the repository. A paid run spends model money and runs only on request
([running it](../benchmarks/running.md#read-surface-against-per-system-tools),
[method](../benchmarks/methodology.md#read-surface-against-per-system-tools)).

## Limits

- Region sizes are estimates unless a count endpoint answers; the provider's usage is
  never estimated.
- A span set without definitions, system instructions or messages can still give totals,
  time and calls, but not the split.
- Turns follow the user messages in each call's input; without messages, a pause longer
  than `--turn-gap-s` (default 300) opens a turn.

## Related

- [Benchmark methodology: trace decomposition](../benchmarks/methodology.md#trace-decomposition)
- [Telemetry](../features/observability/telemetry.md)
- [Cost and usage](../features/observability/cost-and-usage.md)
