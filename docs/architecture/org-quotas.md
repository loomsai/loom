# Org quotas

An org can be held to a limit on what it holds: its live memories, its live knowledge sources
and its code repository indexes. The memories and documents limits hold under the Postgres
memory authority ([storage authority](storage-authority.md)); a ClickHouse-only deployment
holds no org to one, and the code repository limit holds in both modes. This page covers the
limits, which writes are refused, how usage is counted, how far usage can pass a limit, how
an org near its limit is reported, and the Orgs page. The code is `server/core/org_quota.py`.

## Units and limits

| Unit         | Counts                                                                      | Default limit                                  |
| ------------ | --------------------------------------------------------------------------- | ---------------------------------------------- |
| `memories`   | live memory heads: the newest row of each key, not tombstoned               | `LOOM_ORG_DEFAULT_MAX_MEMORIES` (0: no limit)  |
| `documents`  | live knowledge sources: the newest row of each `source_uri`, not superseded | `LOOM_ORG_DEFAULT_MAX_DOCUMENTS` (0: no limit) |
| `code_repos` | active self-service repository indexes, branches included                   | `LOOM_CODE_SELF_SERVICE_MAX_REPOS`             |

A platform admin replaces the default for one org with `POST /v1/admin/tenant_quota.set`:
`{org, unit, limit}` installs a limit of at least 1, `{org, unit, clear: true}` removes it. The
limit is a runtime override of kind `tenant.quota`, which every process adopts with the other
overrides ([runtime settings](../operations/runtime-settings.md)); the process that took the
call applies it at once. On a ClickHouse-only deployment, setting a `memories` or `documents`
limit answers 409 `PRECONDITION_FAILED` naming the Postgres memory authority and changes
nothing, and `LOOM_ORG_DEFAULT_MAX_MEMORIES` and `LOOM_ORG_DEFAULT_MAX_DOCUMENTS` are not read.
A clear is taken in both modes: it removes a limit an earlier build stored, which would hold
the org once `loom authority migrate` moves the deployment to the Postgres authority.

The limits bound rows, not bytes. A source's size is bounded by
`LOOM_KNOWLEDGE_INGEST_MAX_CHUNKS`, which every knowledge writer applies: `knowledge.add`,
`knowledge.upsert` and `knowledge.bulk_add` refuse a source past it with 422 and reason
`too_large` before anything is embedded, as an ingest job does. Other tables (conversations,
tracker records, traces) are not bounded here.

## What is refused

A write that adds live heads past the org's limit answers 409 `QUOTA_EXCEEDED` with `unit`,
`limit`, `usage`, `adding` (the heads the write adds) and `measured_at` (when the count it was
checked against was read), and writes nothing. A revision of a live memory or source, a delete
and an erasure are never refused: an org at its limit deletes what it no longer needs, or a
platform admin raises the limit. A self-service repository add past `code_repos` answers 409
`REPO_QUOTA`.

The check is the commit of the heads itself ([below](#usage)), so no writer passes it by
another route. `tests/unit/test_org_quota_census.py` fails for a Postgres statement that
writes a head with no count.

Writers that would spend work first are refused earlier, at the same rule, for an org the
process saw at its limit: `memory.set` before it embeds, a bulk write or an import before its
first entry, a knowledge write before it stores the blob or embeds, `knowledge.ingest` before
the job is queued and the job before it extracts, and a run that commits in batches
(`namespace.restore`, a copy rule run, an instance import's check) whole before its first
batch. A connected source's sync holds new files back while the org has no room
(`quota_exceeded` in the source's state) and goes on with changes to the files it holds. The
curator drafts no answer for an org with no room, and the extraction queue holds a queued
`memory.set_from_messages` request, with no model call, until a count shows room. A request
that extracts more facts than the room left is refused after the model call and spends an
attempt, as any failed replay does.

A write that retires the heads it replaces counts them against the ones it adds: a
consolidation of k memories into one, a move without a redirect and a
[repository file's document](../features/code-index/repositories.md#markdown-files-as-documents)
that replaces the one under its repository's former id add none, and are admitted whatever
the org holds, so an org over its limit can always get back under it.

## Usage

Each org's usage is an exact count kept where heads are committed: `loom.org_usage_counts`
holds 16 shard rows per org and unit, and the count is their sum
(`server/core/usage_counts.py`). A commit that changes how many live heads an org holds (a
new key or source, a delete of a live one, a write over a deleted one, an erasure) adds its
net change to one shard row in its own transaction, picked by its first key, so an org's
concurrent commits spread over 16 row locks. A revision of a live head changes no count and
touches no counter row. A commit takes the counter row last, after its head locks.

That statement is the check: it reads the org's sum and, in the same statement, applies the
change only while the count plus what the commit adds stays within the limit. A commit that
would pass it writes nothing and answers 409 `QUOTA_EXCEEDED` with the count it read. An org
whose rows were never counted is admitted and its changes applied, with no check.

The `org_usage_recount` worker counts an org's live heads and the sum of its rows at one
snapshot and adds the difference to shard 0, which marks the org counted; its limit holds
from then on. It waits until no process of a build that keeps no counts is live or stopped
within a margin of the live window and the shutdown drain budget (40 s), since a process
whose beats fail may commit for a live window after its last one, and a stopping one commits
as it drains after its stop beat. Then it counts first every org whose rows were never
counted (one that changed what it holds since the upgrade or the authority migration), then
each org every `LOOM_ORG_USAGE_RECOUNT_INTERVAL_S` (a week), oldest first. An org's first
commit writes its shard-0 row, so the worker finds what is due from an index on that row. An
older build (a rolling upgrade, a rollback) changes heads uncounted, so each pass marks not
counted every org counted before a process of such a build last beat plus that margin: while
one is live that is every org, and after a rollback whose older processes all stopped before
a newer one started (one replica, a `Recreate` rollout) it is every org counted before the
rollback ended. ClickHouse keeps the newest beat of each schema version for good, so the
pass finds it however long ago that was. No limit is checked against a sum the older build
left off, and each org is counted again. A difference after an org's first count means a
commit skipped its count; it is corrected and counted in `loom.org_usage.recount_drift`. One
org's count runs at most `LOOM_ORG_USAGE_RECOUNT_TIMEOUT_S` (120 s, at most 300), since its
snapshot holds back the Postgres vacuum horizon; a count stopped there is counted in
`loom.org_usage.recount_timeouts`, the org keeps its counters (an org never counted stays
unchecked), the worker passes it over for `LOOM_ORG_USAGE_RECOUNT_INTERVAL_S` and goes on
with the other orgs, and `loom org-usage recount --org <org>` counts it with no bound, run
off-peak. The command refuses while a process of an older build is live or stopped within
that margin.

A process refuses a write before it spends work only for an org it saw at its limit: its
own refused commit, or one that left the org at its limit, gives it a hint, and each early
check of a hinted org reads the org's count first and drops the hint once there is room. So
a process learns of an org's limit from its first refused commit, which may have spent one
write's embedding. A connected source's sync reads the count at most once a turn, and a
run that commits in batches (`namespace.restore`, a copy rule run, an instance import's
check) reads it at its start whatever the hints. An early check refuses only a counted
org, as its commits do: an org not counted is admitted and its hint dropped.

### How far usage can pass a limit

Commits of one org in flight together each see the committed sum, so the org can pass its
limit by the new heads of those commits, each at most its batch. Before its first count an
org is not checked at all. A write that retires heads after it (a consolidation, a move
without a redirect, a repository file's document that replaces the one under its
repository's former id) is admitted at the limit; one cut off before its retirement leaves
the org one head higher until it is resent, or for a repository file until the ingest pass
compares again. A repository file whose former document that retirement kept (a legal hold
placed since the pass read the holds, holds that could not be read, a document at another
revision) leaves the org one document higher until a pass can retire the document: the
same pass tries once more after its writes, and after it the first pass that compares
again, which for a held document is the first after its hold is released.

## Near the limit

An org that holds 80% or more of a limit that holds on the deployment is near it. The share
is fixed, not a setting. Three places show it:

- `LoomQuotaNear`. Under the Postgres authority the `org_usage_recount` worker counts, at
  most every 5 minutes and outside any recount, how many counted orgs hold 80% or more of
  their `memories` or `documents` limit (their own or the default; a limit of 0 holds
  none), and reports the count as the gauge `loom.quota.orgs_near{unit}`. The gauge never
  names an org, and the process reports it for an hour after its last count. The alert
  fires once an org has been near a limit for 15 minutes
  ([runbook](../operations/alerts.md#loomquotanear)).
- `ops.incidents`. A call naming its org lists one `quota` entry per unit the org is near:
  `warn` below the limit, `error` at or past it, with the share the org holds and never
  its count, since any viewer of the org polls it. A unit whose limit is 0 is not read.
- The Orgs page, below.

`code_repos` has no gauge, since no worker counts repository indexes in both modes, and
its limit refuses at registration (`REPO_QUOTA`). The incident list and the Orgs page show
it beside the other units.

## Orgs page

A platform admin's Orgs page shows each org's limits in a Limits column: per unit, usage
over the limit with its share, "no limit", "usage not counted yet" for an org the recount
has not counted, or "usage unavailable" when its count could not be read. At 80% or more
the cell adds "near limit" beside a warning icon, and at or past the limit "at limit"
beside an error icon, so the state does not rest on colour. Set limit… on a row's menu
sets or clears an org's own limit through `/v1/admin/tenant_quota.set`.

The page reads the column from `POST /v1/admin/tenant_quota.list`, one page of orgs (at
most 200) a call: for each org the caller may read, each unit's own and default limit, the
limit in force, the usage and its ratio, and whether the limit holds here. The own limits
are read from the stored overrides, so the page shows a set as soon as it answers, from
any process, while the other processes adopt it at their next refresh; if the overrides
cannot be read, the answering process lists the limits it holds. An org that refuses the
caller is left out. A count that cannot be read answers a null usage with
`usage_unread` set, and the rest still answers. On a ClickHouse-only deployment the
answer's `authority` is `clickhouse`: the column says that org memory and document limits
need the Postgres memory authority, and Set limit… offers only `code_repos`. A server that
does not serve the route (an older build during a rolling upgrade) or refuses it shows the
page without the column.

## Self-service sign-up

Under the Postgres authority org sign-up answers 503 `ORG_SIGNUP_NEEDS_QUOTA` until both
default limits are set, so every signed-up org is held to a limit
([cells](cells.md#self-service-sign-up)). A ClickHouse-only deployment signs orgs up with no
limit set.

## Tables and upgrades

`loom.org_usage_counts` (Postgres migration `030_org_usage_counts.sql`) holds counts, no
content: a user or namespace erasure has nothing to remove in it ([storage
layout](storage-layout.md)). An org's deletion deletes the org's rows, so the recount does
not count the deleted org again ([cells](cells.md#deleting-an-org)). A build that predates
the limits skips the `tenant.quota` overrides and checks nothing; its commits change heads
uncounted, so the recount counts an org only once no process that runs a schema below
ClickHouse migration `182_org_usage_counts_gate.sql` is live or stopped within the margin
[above](#usage), and unmarks every count taken before such a process last beat plus that
margin.

`loom authority migrate` copies no counter row: after the switch every org starts uncounted,
and its limit holds once the recount has counted it. A Postgres deployment with no router
refuses to start while `LOOM_SELF_SIGNUP_NEW_ORG` is on, so turn sign-up off before the
switch. An org moved to another cell takes no counter row and no `tenant.quota` override:
the target counts the org afresh, and the operator sets its limit there again.
