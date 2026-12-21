# Billing

`loom.usage_meter` is the billing record: what each org used, per UTC day, in requests
served and in model spend. It is the only copy. The ledger (`loom.agent_events`) and
`cost.summary` are for analysis: the ledger's queue drops rows when it is full or a flush
fails, so neither is invoiced from.

## What is metered

| Meter                              | One unit is                                                                                   |
| ---------------------------------- | --------------------------------------------------------------------------------------------- |
| `requests.code`                    | a request of the `code` SLO class answered `ok` (`loom.requests` lists the classes)           |
| `requests.search`                  | the same, `search` class                                                                      |
| `requests.admin`                   | the same, `admin` class                                                                       |
| `requests.write`                   | the same, `write` class; an assistant answer that ends is one `write` request                 |
| `requests.read`                    | the same, `read` class                                                                        |
| `provider.cost_nano_usd`           | one billionth of a US dollar of model spend, as `loom.cost.usd` counts it                     |
| `provider.cost_estimated_nano_usd` | the part of `provider.cost_nano_usd` that is Loom's estimate, not a provider's reported usage |

Under the Postgres authority the usage meter also holds the store meters behind each org's
[cost](#cost-per-org): `pub.rows.<HH>`, the revisions the publication lanes published for
the org in UTC hour HH, and what the `usage_cost_rollup` worker writes from the stores' own
records.

| Meter               | One unit is                                                                         |
| ------------------- | ----------------------------------------------------------------------------------- |
| `ch.cpu_us`         | a microsecond of ClickHouse CPU an hour's statements and merges spent for the org   |
| `ch.worker_cpu_us`  | the part of `ch.cpu_us` that background worker passes spent                         |
| `ch.read_kib`       | a KiB the org's read statements read                                                |
| `ch.reads`          | a read statement                                                                    |
| `ch.inserts`        | an insert                                                                           |
| `held.ch_bytes`     | a byte the org keeps in ClickHouse, counted once a day (a sum over days: byte-days) |
| `held.pg_bytes`     | a byte the org keeps in Postgres, counted once a day                                |
| `held.bucket_bytes` | a byte of the org's originals in the document bucket, counted once a day            |

A request is billed once, under the org its token belongs to, when it was admitted and
answered `ok`. A refusal, a failure, an idempotent replay (the same `Idempotency-Key`
answered again from its stored result), a call by a token acting outside its own org (a
platform admin acting in another org) and an assistant answer's own tool calls bill no
request. Each `ok` request that is not billed counts in `loom.meter.unmetered_requests` by
reason.

Model spend is billed at the call, whatever request, background job or `loom` command made
it, under the org the call was made for: the org of the rows a job works on, a command's
`--org`, or the request's own org. A request that fails after a model call still pays for
that call. Spend made for no org, the deployment's own, and spend by a token acting outside
its own org (a platform admin acting in another org) are counted in
`loom.meter.unattributed_cost_nano_usd` by reason (`no_org`, `system`, `other_org`) and
billed to nobody.

Some spend is Loom's estimate rather than a provider's reported usage. A reservation
charged when a reply's usage never arrived is an upper bound on what the call cost. A token
count Loom made where the provider reports none (the Gemini embedder counts what it sends
with a cl100k encoding) is an estimate, which can fall on either side of the provider's own
count. Both stay inside `provider.cost_nano_usd`, so it equals what `loom.cost.usd` counts;
`provider.cost_estimated_nano_usd` lets billing leave them out, cap them, or correct them
against the provider's invoice. Tokens are not metered: billing reads cost, and per-model
tokens stay in `cost.summary` (`group_by` `model`).

## Reading it

Each Loom process writes its own running total per (org, day, meter) under a version that
grows with each flush. A day's use is the latest total of every process, summed:

```sql
SELECT org, day, meter, sum(v) AS value
FROM
(
    SELECT org, day, meter, argMax(value, version) AS v
    FROM loom.usage_meter
    WHERE day >= {from:Date} AND day < {to:Date}
    GROUP BY org, day, meter, process
)
GROUP BY org, day, meter
ORDER BY org, day, meter
```

A retried flush is counted once: the latest version wins. With
[cells](../architecture/cells.md) each cell writes its own meter in its own ClickHouse, and
an org's use is the sum over every cell that served it.

A day is the meter's day: the UTC date of the counting process's clock when it counted, not
a ledger row's `ts`, so the requests in flight at midnight can fall on the other side of it
from `agent_events`.

Invoice a day 24 hours after it ends. A day's sum is final once every process that wrote to
it has landed a flush after the day ended, normally one flush interval after its end; only a
process whose flushes kept failing can raise it later, and `loom.meter.unlanded_s` shows
that one.

## Cost per org

[`usage.month`](../reference/operations/usage.md#usagemonth) answers a platform admin each
org's month on this cell: every meter's total, its model spend in dollars, and under the
Postgres authority its share of each line of the cell's bill. Given the cell's invoice
(`bill`: `clickhouse_compute`, `clickhouse_storage`, `postgres`, `loom_workers`, `loom_web`,
`bucket`, `network`, in dollars), it answers each share in dollars too (`dollars`), and the
total with the model spend (`total_usd`). `orgs` names the orgs to answer; a share is always
of the whole cell's line. One call reads the month once, a few seconds at a full cell. With
[cells](../architecture/cells.md), call it on each cell.

| Line                 | Split by                                                               |
| -------------------- | ---------------------------------------------------------------------- |
| `clickhouse_compute` | `ch.cpu_us` plus the residual law below, per read, MiB read and insert |
| `clickhouse_storage` | `held.ch_bytes`, summed over the month's days                          |
| `postgres`           | `held.pg_bytes`, summed over the month's days                          |
| `loom_workers`       | `ch.worker_cpu_us`                                                     |
| `loom_web`           | billed requests, every SLO class                                       |
| `bucket`             | `held.bucket_bytes`, summed over the month's days                      |
| `network`            | billed requests                                                        |

What no org's meter names (statements with no org, idle headroom, system work) is split in
proportion, so each line adds up to the bill; `unattributed_cpu_fraction` says how much of
ClickHouse compute that was. A line no org has a weight in that month (no worker statement
ran for an org, or no gauge was written) is split by ClickHouse compute instead, and the
answer lists it in `fallback_lines`. The last four lines' rules are not measured against
each org's real use yet, and the answer lists them in `unproven`.

The `usage_cost_rollup` worker rolls up hour H from H + 1 h 10 min, once ClickHouse has
flushed its logs: one read of `system.query_log` and one of `system.part_log` on every
replica (`clusterAllReplicas` on `LOOM_CH_CLUSTER`). A statement counts under the org of its
quota key: `<org>:<subject>` for a request, `<org>:` for a background job's work for an org.
The publication lanes' statements carry no org, so their share goes by each org's
`pub.rows.<HH>` of that hour. Each table's merges go by the rows each org's inserts wrote
into it, or into the table whose materialized views fill it. An insert's rows count those
its views wrote, as query_log records them. An hour whose reads fail is logged and tried
again an hour later, and the passes in between go on to the later hours; one the worker has
not written is listed in `partial_hours`: its ClickHouse work is in no share. The worker
catches up hours missed within the last 7 days; query_log and part_log keep 30. What it
meters for an org that is deleting or deleted goes under no org, so no row written after a
deletion names the org.

ClickHouse's logs record only part of the server's CPU, 65-80% on the test deployment the
law was fitted on: reads through the reader thread pool and the server's own threads record
less. The residual law charges the rest per statement:
`LOOM_USAGE_COST_CH_READ_STATEMENT_US` (1,252 µs a read), `LOOM_USAGE_COST_CH_READ_MIB_US`
(462 µs a MiB a read statement read) and `LOOM_USAGE_COST_CH_INSERT_US` (2,927 µs an
insert). They were fitted over separate calibration runs on one test deployment; before
billing from them, fit them again on the deployment that bills, with each replica's OS CPU
counters as the truth, until every org above 1% of the CPU is within 10% of its measured
share. The settings are read when `usage.month` is called, and the answer names the law it
used (`law`): keep it with an invoice, since a later refit changes a past month's shares.

The byte gauges run on the worker's first pass of each UTC day: each org's rows in every
schema table with an `org` column times that table's mean bytes a row on disk; the sizes of
its originals in the bucket; and, last, the bytes of each org's memory heads, revisions and
journal and document heads in Postgres (each column's `pg_column_size`, which reads an
out-of-line value's stored size without fetching it, in sequential scans that leave the
cached heads in place). Each gauge is written on its own. A Postgres scan that fails or runs
past 10 minutes leaves that day without `held.pg_bytes`, logged, and the shares read the
other days.

ClickHouse-only runs no rollup and no gauges, and a job's statements carry no quota key:
`usage.month` answers the request and model spend meters, `store_shares` is false and its
`note` says the store shares are not metered.

## What can be lost

A process flushes every `LOOM_USAGE_METER_FLUSH_INTERVAL_S` (60 s), and once more when it
stops: on SIGTERM, when a `loom` command returns, and at a script's normal exit. A process
killed without running its exit handlers (SIGKILL, out of memory) loses what it counted
since its last landed flush, at most one interval. A final flush waits at most 5 s, and
one cut there first logs the WARNING `usage_meter: final flush timed out after 5 s`. A
final flush that fails or runs out of that time counts what it held in
`loom.meter.lost_total` and writes one ERROR line per org, the prefix
`usage_meter: final flush failed:` and a JSON object after it,
`{"org": "<org>", "process": "<uuid>", "totals": {"<day> <meter>": <total>, ...}}`, with the
running total of each key holding increments the process had not landed. A `loom` command
exports no metrics, so for it those lines are the record.

A flush that timed out, was cancelled or failed after sending its rows may still have
landed: ClickHouse keeps an insert it received when the client stops waiting. A logged
total is the process's whole total for that key, so for each one billing adds what it
exceeds the process's landed total by, and adds nothing when a flush that seemed lost
landed after all:

```sql
SELECT argMax(value, version)
FROM loom.usage_meter
WHERE org = {org:String} AND day = {day:Date} AND meter = {meter:String}
    AND process = {process:UUID}
```

The addition is the logged total less that value (0 when the process has no row), never
below 0. When a process logged a key more than once, its largest total holds the others.

A ClickHouse restore brings the meter back to the backup's moment. Flushes landed after that
are gone for every key no running process changes again, so the days between the backup and
the restore are short in the meter and are not invoiced from it alone.

## Rolling upgrades

Replicas of a build without the meter meter nothing, so a day is fully metered only when
every process that served that day ran migration 172 (`172_usage_meter.sql`) or later.
`loom.instances` keeps one row per process, its latest beat, stopped processes included,
until the leader drops it an hour after that beat; only the newest row of each schema
version stays. So read every row at least once an hour, from the day's start until an
hour after its end, with no filter on live or stopped processes or on the deployment.
Under the ClickHouse authority the table is in ClickHouse:

```sql
SELECT min(schema_version)
FROM loom.instances
WHERE started_at < {day_end:DateTime64(3)} AND heartbeat_at >= {day_start:DateTime64(3)}
```

Under the Postgres authority it is a Postgres table, in each cell's Postgres for a
deployment of cells. ClickHouse's table keeps the rows it held at the upgrade, which copied
them, and gets no new one, so it answers 0 for every later day. Read each Postgres:

```sql
SELECT coalesce(min(schema_version), 0)
FROM loom.instances
WHERE started_at < $1 AND heartbeat_at >= $2
```

Postgres answers null over no row, hence the `coalesce`. Read it from a read replica,
since an hourly read tolerates the replica's lag, with a role of its own that holds `SELECT`
on that table alone and the transaction bound every role but Loom's carries
([long transactions](postgres.md#long-transactions)):

```sql
CREATE ROLE loom_billing LOGIN PASSWORD '...';
GRANT USAGE ON SCHEMA loom TO loom_billing;
GRANT SELECT ON loom.instances TO loom_billing;
-- On Postgres 16: SET idle_in_transaction_session_timeout = '60s'.
ALTER ROLE loom_billing SET transaction_timeout = '60s';
```

The day is fully metered when every one of those reads answered 172 or more. A read with no
matching row answers 0 and fails the day. A day that fails it is not invoiced from the
meter alone.

After a rollback to a build without the meter, nothing writes meter rows until a build with
it serves again, and the meter's metrics and its alerts go silent with the processes that
exported them: those days fail the check above
([rolling upgrades](../architecture/rolling-upgrades.md), rule 171).

## Size

Rows merge to one per (org, day, meter, process), and `process` is new in every process:
each deploy, restart, autoscale event and `loom` command adds keys, so the table grows with
how often processes start as well as with the orgs served. Rows expire after 400 days.

## Alerts

The meter's alerts (`LoomMeterUnlanded`, `LoomMeterLost`, `LoomMeterNoOrgSpend`,
`LoomMeterUnadmittedRequests`) and what to do about each are in [alerts](alerts.md).

## Related

- [Alerts](alerts.md)
- [Cost and usage](../features/observability/cost-and-usage.md)
- [Telemetry](../features/observability/telemetry.md#usage-meter)
- [Storage layout](../architecture/storage-layout.md)
