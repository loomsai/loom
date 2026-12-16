---
description: Track coding-agent token usage, cache activity, and estimated model cost by session. Check for unpriced turns and view Loom's server-side spend separately.
seo:
  title: Track coding-agent token usage and cost by session
---

# Cost and usage

Loom records reported token usage and estimated provider costs for embedding and LLM
calls against the operation that made them, in the per-operation ledger
`loom.agent_events`. Missing usage or prices leave gaps; a zero estimate does not prove
zero provider spend. The `cost.*` ops read that ledger through a one-minute roll-up. A
separate series, `loom.agent_turn_usage`, holds what a coding agent spent on its own
model turns. The two never overlap: one estimates Loom's provider usage, the other records
the agent's.

This page also covers memory **usage** (recalls, evidence, reliance), which the
`usage_fold` worker folds back into ranking.

## Where the numbers come from

```mermaid
flowchart LR
  subgraph Request["An operation or a worker pass"]
    A["embedder / LLM client"] -->|tokens, USD| B["cost accumulator<br/>(per request)"]
  end
  B -->|one row per op| E["loom.agent_events"]
  W["worker pass<br/>emit_worker_cost_event_for"] -->|kind = worker| E
  E -->|REFRESH EVERY 1 MINUTE| R["loom.agent_cost_rollup_daily"]
  R --> S["cost.summary"]
  E -->|live tail past the roll-up mark| S
  E --> BS["cost.budget_status<br/>budget guard"]
  H["plugin Stop hook"] -->|cost.record_turns| T["loom.agent_turn_usage"]
  T --> AS["cost.agent_summary"]
```

1. **Accumulator.** The transport binds a cost accumulator
   (`server/observability/cost_accumulator.py`) per operation; embedders and LLM clients
   report tokens and dollars into it. Prices come from `PRICE_PER_1K_TOKENS` in the same
   module; spans flag the gaps
   ([cost accounting](../../architecture/llm-architecture.md#cost-accounting)).
2. **Ledger row.** When the op finishes, the accumulator drains into its `agent_events`
   row: `input_tokens`, `output_tokens`, `embedding_tokens`, `upstream_cost_usd`, `model`,
   `llm_calls`, plus identity, latency and outcome ([the ledger](./telemetry.md#the-ledger)).
3. **Worker spend.** A worker pass that spent calls `emit_worker_cost_event_for`
   (`server/workers/cost_event.py`): an `agent_events` row with `kind='worker'` under the
   `(org, namespace)` the work was for, plus the `loom.cost.usd` and `loom.tokens`
   counters. A deferred `memory.set_from_messages` gets one `worker.extraction_queue` row
   for each replay that spent, with the request's agent, user and session as well.
   `LOOM_WORKER_LEDGER_ROWS` (on) also writes a `worker.<name>.pass` row for each pass
   that spent or failed, with what the pass itself drained on the same counters.
4. **Roll-up.** A refreshable materialized view appends to `loom.agent_cost_rollup_daily`
   (`AggregatingMergeTree` on `(org, namespace, agent, day, operation)`) every minute. It
   folds the current and the previous month (UTC) by when ClickHouse took each row
   (`ingested_at`), not by the row's `ts`, so a row whose flush was delayed is still
   counted once; a row is folded at least 70 seconds after ClickHouse took it. Each month
   keeps its own mark, a row with every key empty that commits with the rows it vouches
   for. `cost.summary` reads the roll-up and the marks in one scan and merges the ledger
   rows past each month's mark, so a readout is exact; when a refresh lands between its
   two reads it reads again, and after three tries it answers `BACKEND_UNAVAILABLE`. A
   ledger row dated before the previous month, or whose insert committed more than 70
   seconds after ClickHouse took it, is never folded: `loom.cost.rollup_missed_rows`
   counts them. Budgets read their own hourly roll-up
   ([the spend read](../../architecture/cost-budgets.md#the-spend-read)) and are
   unaffected. Any other dimension needs a ledger scan.

## `cost.summary`

| Field                                        | Meaning                                                                                                                                            |
| -------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| `org`, `from_date`, `to_date`                | required; `to_date` is inclusive                                                                                                                   |
| `namespace`                                  | one namespace; omit for an org-wide roll-up across the namespaces you can read                                                                     |
| `group_by`                                   | any of `namespace`, `agent`, `day`, `operation` (the default), `memory_key`, `user_id`, `model`, `traffic_class`, `instance_label`, `build_commit` |
| `agent`, `operation`                         | filters                                                                                                                                            |
| `user_id`, `traffic_class`, `instance_label` | filters that force an events scan                                                                                                                  |
| `include_cache`                              | read the exact-prompt LLM response cache's totals (default on)                                                                                     |

Each row carries `ops`, `errors`, `tokens` (LLM input plus output), `embed_tokens`,
`cost_usd` and `latency_p50_ms` / `p95` / `p99`. The output adds `total_ops`,
`total_errors`, `total_cost_usd`, and `cache_hits` / `cache_saved_usd`: LLM calls served
from the response cache and their estimated price-table savings. `total_cost_usd`
sums recorded cost estimates, excluding those cache savings.

Grouping or filtering by a dimension the roll-up lacks (`memory_key`, `user_id`, `model`,
`traffic_class`, `instance_label`, `build_commit`) switches to a scan of `agent_events`:
same shape, more reads. Per-row `cache_hits` are filled only on the scan path.

`traffic_class` is a token claim (`production`, `interactive`, `bench`); `instance_label`
is the process that wrote the row. A bench run with a service-account token is
`production` by class and a bench by label.

```bash
curl -s "$LOOM_BASE_URL/v1/cost.summary" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "from_date": "<YYYY-MM-DD>", "to_date": "<YYYY-MM-DD>",
       "group_by": ["namespace", "operation"]}'
```

```python
from datetime import date
from loom import Agent

async with Agent(org="acme", namespace="support", agent="ops-report") as a:
    today = date.today()
    s = await a.cost.summary(from_date=today.replace(day=1), to_date=today, group_by=["operation"])
    # namespace=None for the org-wide roll-up
```

The dashboard's **Spending** view reads `cost.summary` and `cost.budget_status`.

## Daily spend caps

Each namespace has a daily spend cap over the current hour and the 24 before it
([the spend read](../../architecture/cost-budgets.md#the-spend-read)): its own
`daily_cost_cap_usd` (set with
`namespace.register`, or `collection.budget_set` for a collection) when above 0, else
`LOOM_DEFAULT_DAILY_COST_CAP_USD` (`1.0`). 0 on both means uncapped.

`daily_user_cost_cap_usd` sets the same separate allowance for each named logical
`user_id` in the namespace. 0 inherits `LOOM_DEFAULT_DAILY_USER_COST_CAP_USD` (default 0);
0 on both tiers disables user caps. `memory.ask`, `code.ask`, `knowledge.synthesize` and
the expansion and pick calls of `code.search` check both ceilings; `memory.ask` uses their
largest spend fraction for budget-pressure routing, including whole-document synthesis.
Workers and operations that record cost without a named user remain namespace-only.
Deferred extraction records each request's user, so its spend counts toward that user's
allowance and the namespace's.
These are soft spend controls:
concurrent calls can overshoot, and the logical user is the request's cost attribution,
not the authenticated account or a billing identity.

Activate user caps and budget warnings only after every serving build supports
migration 107. Keep the global and namespace user caps at zero and alert inboxes empty
while any build is older or unknown. Before rollback, follow the [maintenance and
warning cleanup procedure](../../architecture/cost-budgets.md#activation-and-rollback);
older builds cannot enforce user caps or protect stored private warnings. Save the
policies and reapply them after upgrading the whole fleet again.

The guard (`namespace_over_cap` / `namespaces_over_cap` in
`server/observability/budget.py`) gates selected model work. Over the cap, these guarded
callers skip their paid step, or refuse where noted:

| Where        | Gated                                                                                                                                                                      |
| ------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| workers      | entity extractor, code summarizer, code ingest, conflict resolver, knowledge gaps, query history, document source sync                                                     |
| request path | `memory.ask` and `code.ask` synthesis (retrieval still answers), `knowledge.synthesize`, the `expand` leg and pick call of `code.search`, `knowledge.gaps.draft` (refuses) |

Callers not in the table do not check the cap, for example embeddings in direct
`memory.set` and search requests, and deferred extraction. The guard defaults to
**fail-open**: a failed spend read counts as under the cap. The conflict resolver,
knowledge gaps, query history, document source sync and the definition drafting step
that query history and `knowledge.gaps.draft` share pass `fail_open=False` and instead
fail closed: a failed spend read skips that model work.

The native assistant checks its own share of the cap (`LOOM_ASSISTANT_BUDGET_SHARE`)
instead. It refuses a question with a retry hint once its share or the namespace's whole
cap is spent, or when its spend cannot be read.

`cost.budget_status` reports the same computation:

| Output field             | Meaning                                                                                                                                                                                                            |
| ------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `spent_24h_usd`          | Spend in USD over the current hour and the 24 before it for a namespace or user, over the last 24 hours org-wide; user mode withholds it as `null` except for a platform admin without namespace-role restrictions |
| `cap_usd`, `cap_source`  | the effective cap and where it came from: `namespace`, `global`, `uncapped`, or `org` for the org-wide form                                                                                                        |
| `over_cap`, `pct_of_cap` | Whether recorded estimated cost reaches the selected cap; share used (`null` when uncapped or user spend is withheld)                                                                                              |
| `namespaces_with_spend`  | org-wide form only                                                                                                                                                                                                 |

Omit `namespace` for the org-wide form, which is always uncapped and sums the namespaces
you can read. Supply both `namespace` and `user_id` for one user's allowance and verdict;
`cap_source` then reads `namespace_user`, `global_user`, or `uncapped`.
`namespace_over_cap` separately reports whether the namespace ceiling blocks that user.
A token pinned to one user cannot select another user's status. Caps and routing count
recorded estimated cost even when the response withholds its amount.

Set `budget_alert_inbox` with `namespace.register` or the namespace settings dialog (for
a collection, `collection.budget_set` or the Library's **Budget…**) to an existing task
inbox owned by that namespace. Empty disables warnings. A point budget check or
`cost.budget_status` poll sends `budget.warning` when the observed spend reaches
`LOOM_COST_BUDGET_ALERT_SHARE` (default 0.8) of a cap. Namespace checks warn for the
namespace; user checks can also warn for that named user. There is no scan of every
user's spend. Delivery is bounded and asynchronous: a failed delivery does not change
the budget decision, and a later check retries it. Repeated checks deduplicate within
each UTC day for the same scope, inbox, cap and share; the next day can send a reminder.
Warnings wait until every live replica supports their erasure metadata.
User warnings report the user, cap and warning share, with exact spend set to `null`
for every recipient, including webhooks and warnings triggered by an operator.
Namespace warnings retain the namespace total. A verdict or threshold crossing reveals
bounds on spend, and changing a cap can narrow those bounds; these policy signals do
not grant access to marked work, models or outcomes.
Updates and watch streams show only warnings inside the caller's user and session
scope. A scope without the required identity receives no warnings. Other task events
retain their shared inbox visibility.

The $1 default bounds runaway guarded model work on a laptop. A production namespace
that ingests heavily needs its own cap, or the guarded workers stop partway through the
day.

## The coding agent's own spend

The Claude Code plugin's `Stop` hook (`integrations/claude-code-plugin/hooks/loom-usage.mjs`)
reads the transcript tail, deduplicates assistant turns by message id (skipping
sidechains) and posts their usage counters to `cost.record_turns`. The server prices each
turn into `loom.agent_turn_usage` (`ReplacingMergeTree` on
`(org, namespace, session_id, message_id)`), so a re-sent turn overwrites itself.

A turn carries `input_tokens` (uncached), `cache_read_tokens`, `cache_creation_5m_tokens`,
`cache_creation_1h_tokens` and `output_tokens`; cache writes are split by TTL because they
price differently. Models the price table does not know are named in `unpriced_models` and
stored with `cost_usd=0`, `priced=false`: read that as unknown, not free.

`cost.agent_summary` reads the series over a date window, grouped by `namespace`,
`agent`, `day`, `model` (default), `consumer` or `session_id`. Rows carry turns, sessions,
token classes, `cost_usd` and `unpriced_turns`.

### Track token usage and cost by session

Connect a coding client with writer access to the reporting namespace and finish a turn.
The [Claude Code plugin](../integrations/claude-code.md#what-the-hooks-do) reports usage by
default when the turn stops. For the report, use a viewer token with `read_scope: namespace`
and access to the same namespace. Replace `acme` and `support` with your org and namespace.
This request reads today's UTC turns and groups them by session.

```bash
usage_day="$(date -u +%F)"
curl -fsS "$LOOM_BASE_URL/v1/cost.agent_summary" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  --data-binary @- <<JSON
{
  "org": "acme",
  "namespace": "support",
  "from_date": "$usage_day",
  "to_date": "$usage_day",
  "group_by": ["session_id"]
}
JSON
```

Read each row's `session_id`, `turns`, `input_tokens`, `output_tokens`, `cache_read_tokens`
and `cache_write_tokens` to see where tokens went. `cost_usd` uses Loom's model price
table. If `unpriced_turns` is positive, label the dollar amount as the priced portion and
keep those turns in the token totals. Add `model` to `group_by` to identify the unpriced
model in each session.

If a session spans UTC days, extend the date range to include its turns. For a daily view,
group by `day`. The server buffers incoming turns, so retry a report for a turn that just
finished. If it stays empty, check the client's namespace, writer access, and `LOOM_USAGE`
setting. Large reports can hit the [row limit](../../reference/operations/cost.md#costagent_summary),
so use smaller date windows when you need the full set of sessions.

## Which agents are talking to Loom

`agents.connected` rolls `agent_events` up per agent over `window_hours` (24, up to 720):
`last_seen`, `first_seen` (within 30 days), `ops`, `namespaces_touched`,
`primary_namespace`, `cost_usd`. Use it to confirm a new client reached the server, or to
see which client drives spend. It counts an agent's own calls: a worker's row, such as
the replay of the agent's deferred extraction, adds no op, last-seen time or cost here.

## Memory usage counters

**Usage** is what agents did with a memory: recalled it, cited it as evidence, used it in
a run, or used it in a run that ended badly. Events land in `loom.memory_usage_events`;
`loom.memory_usage_totals` (`SummingMergeTree`) sums them per memory. A memory keeps its
id across revisions, so its totals cover every version.

`evidence_count`, `recall_count` and `last_recalled_at` on a `loom.memory` row are the
counts of its write: the defaults, what a revision carried, or what a bulk import seeded.
Every read of them (`memory.get` and `memory.list` by score under the ClickHouse authority,
the newest-first `memory.list`, `memory.stack`, `memory.search`'s evidence count, snapshots
and instance exports, the retention census) takes each as the greater of the row's and its
totals': evidence is 1 for the first write plus each evidence event, recall the recall
credits, and the last recall the later time (`server/core/usage_counters.py`). Nothing
rewrites the row for them. Under the Postgres authority, `memory.get`, `memory.bulk_get` and
`memory.list` by score serve the counter row the usage fold last wrote, up to one fold pass
behind the totals; a row a replica showed later than the fold's visibility lag is raised by
the daily `usage_reconcile` walk. With `LOOM_USAGE_FOLD_ENABLED` off both stop and the rows
stay at the last fold ([usage
counters](../../architecture/storage-authority.md#usage-counters)).

The `usage_fold` worker (every 300 s, `LOOM_USAGE_FOLD_ENABLED`, on) folds the totals onto
`loom.memory_reinforcement.reinforcement_count` and `last_reinforced_at`, which the search
leg's reinforcement boost reads, and under the Postgres authority onto the same three
counters in `loom.memory_usage_counters`, beside the heads
([usage counters](../../architecture/storage-authority.md#usage-counters)). Each pass
re-reads the totals stamped up to `LOOM_USAGE_FOLD_VISIBILITY_LAG_SECONDS` (120) before its
first read, so an event a replica shows late is still folded
([how the fold reads](../../architecture/clickhouse.md)).

Each target is an **absolute** value recomputed from the totals, never an increment, so
re-runs, overlapping passes and restarts do not double-count. Reliance counts more than
exposure: `used` is weighted by `LOOM_MEMORY_USED_REINFORCEMENT_WEIGHT`, `memory.ask`
citations by `LOOM_MEMORY_USED_CITED_REINFORCEMENT_WEIGHT`, and harm subtracts with
`LOOM_MEMORY_HARM_REINFORCEMENT_WEIGHT`, floored at the write-time value. See
[retrieval and ranking](../../concepts/retrieval-and-ranking.md).

An agent's label (`used`, `evidence` or `harm` from `run.complete`, `memory.outcome` or
`memory.outcome_run`) carries the `run_id` it was posted under and the `actor` that
posted it; the server's own events carry neither. `run.retract_credit` cancels a run's
labels with compensating events of negated `event_count`, so the totals sum them away and
the next fold writes the reinforcement back from what is left, keeping as its last
activity the later of the last recall, the newest credit that still counts, and the
memory's own last write. A retracted evidence label lowers the evidence count a read
serves back towards the row's own, as it lowers the search boost. See
[taking back a run's credit](../runs.md#taking-back-a-runs-credit).

The fold also records `acted` events, which no ranking reads: a key a run was shown and then
rewrote, tombstoned, superseded or named as a duplicate's canonical. Each pass looks up each
org's keys once and retries a failed lookup after the others; it starts no lookup after the
lookups have run for a quarter of the pass's time budget
(`LOOM_MEMORY_USAGE_FOLD_PASS_TIME_BUDGET_S`). An org whose lookup failed twice or was not
started in time is left uncredited and marks the pass partial; the other orgs are credited.
The next pass re-reads only the last two minutes of writes, or after a full page that page's
last second if that is earlier, so it credits that org's writes inside that window and the
older ones are lost. Once a page that one second fills is two minutes old, the watermark moves
past that second: any more of its pairs beyond the page go uncredited, none of it is re-read,
and the pass logs a warning naming `LOOM_MEMORY_USAGE_FOLD_ACTED_MAX_ROWS_PER_PASS`.

`recall_count` counts **recall credits** only: a `memory.search` from a reader that closes
the loop (`server/memory/app/recall_credit.py`). How often agents were shown a memory is
kept apart, in `loom.memory_served_daily` (`server/memory/app/served_reads.py`): every agent
read that recalls memory, credited or not, adds one row per key its answer returned. That is
`memory.search`, `search.query`, `context.pack` (the stored rows whose item lines its
`rendered` answer still holds after every section and pack budget, memory stack rows
included, and none from a memories search that abstained), `memory.stack`, `memory.ask`,
`procedure.match` and `memory.for_file` (the rows its pre-edit block prints). A hit the op
trims before answering is not counted; what a client discards from an answer is its own. Not
counted either: a `memory.search` sent with `auto_touch: false`, a `memory.ask` with
`reinforce: false`, a read by the dashboard or the assistant, a measurement read (a bench
label, or the `*` / `-` agent with no named consumer), a key lookup (`memory.get`,
`memory.bulk_get`, `memory.list`: the agent names the key it reads), an op that runs a
search for its own use (`decision.precedents`, `memory.apply`, the workers' passes), or the
code plane's reads that annotate code with the memories naming it (`code.review_brief`, the
lesson notes on code results). The table is a `SummingMergeTree` per memory, agent and day;
no retrieval ranks on it and `usage_fold` never reads it.

A read lands on the newest live row of the key inside the reading request's scope: for a
namespace-wide reader, whichever user or session wrote it; for a token narrowed to one user
or session, a row of its own. Under the Postgres authority the row is picked through an
index of the live heads, so a namespace-wide read costs one head per asked key, not the
namespace ([storage authority](../../architecture/storage-authority.md#search)).
`memory.get` with `include_recall_breakdown` reads the key's live rows inside the same
scope and answers `served_count` and `last_served_at` (never below `recall_count`, which a
bulk import can seed with no reads behind it); the inspector's **Last recalled** shows
them. `memory.health` counts a row as recalled, not silent, on its own recall credit or a
served row on any live copy of its key within `silent_after_days`. `namespace.worklist`
orders the memories that wait for a decision by their key's served reads ([the
worklist](../namespaces-and-sharing.md#the-worklist)). Two records are behind an item
there: the served rows answer its `served_count` and the answer's `served_total`, and the
[read receipts](../../architecture/read-receipts.md#reading-the-table) answer the runs
its key was served to. They can differ: a served row is written for a retrieval read by
a named agent or consumer, a receipt for every read of a receipted operation, a key
lookup included, and only a receipt under a run label counts as a run.

**A team on the coding plugins** sees `recall_count` stay at 0 unless its tokens name a
consumer. The session primer and prompt recall are `context.pack` calls, whose memory
search runs with `auto_touch` off, and the pre-edit block is `memory.for_file`: neither
writes a credit. The model's own `loom_search` runs a memory search that can, but a credit
needs a named consumer: a token minted with `loom mint-token --consumer <name>`, or a
`consumer` field on the call, which every op takes and no MCP tool lists. With one, a
search over MCP reads inside the session's run and is credited; a read over HTTP is
credited inside a run or session, or once the consumer has posted `run.complete`,
`memory.outcome` or `memory.outcome_run` within
`LOOM_MEMORY_REINFORCEMENT_CLOSER_WINDOW_DAYS` (14). `namespace.summary`'s
`recent_recalls` counts `memory.search` calls alone, so it stays at 0 for that team too.
What does move:

- `namespace.summary`'s `served_7d`: the memories the namespace served to agents in the
  last seven days, one for each key a read returned, context packs included.
- `served_count` and `last_served_at`: the primer, prompt recall and `loom_search` add a
  served row for each key they return. `memory.for_file` names no agent, so the pre-edit
  block adds one only for a named consumer.
- `memory.health`'s `recalled_ever`, `silent` and `silent_share`, which read a served row
  as a recall.
- `evidence_count`, when a later write merges into the row: an extraction or a
  `memory.bulk_set` entry that restates it, or a `memory.set` that restates it under the
  `auto_reinforce` conflict policy.

## Settings

| Setting                                  | Default | Effect                                                                                                       |
| ---------------------------------------- | ------- | ------------------------------------------------------------------------------------------------------------ |
| `LOOM_DEFAULT_DAILY_COST_CAP_USD`        | `1.0`   | per-namespace daily cap when the namespace sets none; 0 = uncapped                                           |
| `LOOM_BUDGET_SPEND_CACHE_SECONDS`        | `60`    | how long a process answers cost checks from one read of a namespace's caps and spend; 0 reads on every check |
| `LOOM_BUDGET_SPEND_STALE_SECONDS`        | `600`   | how long that read still answers a fail-open check while the next reads fail                                 |
| `LOOM_WORKER_LEDGER_ROWS`                | `true`  | a `worker.<name>.pass` ledger row per pass that spent or failed                                              |
| `LOOM_USAGE_FOLD_ENABLED`                | `true`  | runs `usage_fold`, and `usage_reconcile` under Postgres                                                      |
| `LOOM_USAGE_FOLD_VISIBILITY_LAG_SECONDS` | `120`   | how far behind its first read each fold pass re-reads; 1 = the boundary second                               |
| `LOOM_USAGE_RECONCILE_INTERVAL_SECONDS`  | `86400` | seconds between starts of the usage reconcile walk                                                           |

See the [configuration reference](../../reference/configuration.md#runtime) for the full list.

## Limits and failure modes

- **Unpriced models.** Pricing checks the exact model ID in `PRICE_PER_1K_TOKENS`,
  then the part after its last `/`, then that part with every `.` replaced by `-`.
  Fallback matches require at least one nonzero input or output rate; exact zero-priced
  entries retain their behavior. Colon suffixes remain unchanged. An ID that does not
  resolve contributes zero to Loom's cost estimate. Its provider charge remains unknown
  to Loom.
- **Telemetry is best-effort.** The ledger emitter is batched and never fails a request; a
  crash can lose the unflushed queue (`LOOM_EVENTS_STREAM_FLUSH_INTERVAL_S` bounds the
  window when the events stream is on).
- **A cap is not a hard limit.** The guard reads spend before a batch, so one batch can
  overshoot, and each process answers from a read up to `LOOM_BUDGET_SPEND_CACHE_SECONDS`
  old, so the processes together can pass a cap by what they spend in that time ([each
  process's read](../../architecture/cost-budgets.md#each-processs-read)). Callers outside
  the guarded table, deferred extraction included, are not gated ([daily spend
  caps](#daily-spend-caps)).
- **Failed requests can have spent.** `loom.ops.paid_errors` counts requests that failed
  after spending upstream, by operation; their cost and error code are still on the
  ledger row (`loom.agent_events` rows with `success = 0` and `upstream_cost_usd > 0`).

## Related

- [Telemetry](./telemetry.md): the ledger's columns, `loom.cost.usd` and `loom.tokens`.
- [Audit log](./audit.md).
- [Namespaces and sharing](../namespaces-and-sharing.md): registering a namespace's cap.
- [Operations reference: cost](../../reference/operations.md#cost).
