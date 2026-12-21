# Cost budgets

Namespace and named-user caps read the paid spend of the current hour and the 24 before
it, so the window is 24 to 25 hours, never less than 24.
A positive namespace policy overrides its corresponding server default; zero inherits,
and zero on both tiers disables that cap. A named user's cap is independent of the
namespace ceiling. Admission refuses paid synthesis when either is reached, and model
routing uses the larger spend fraction. `memory.ask`, including its whole-document
route, `code.ask`, `knowledge.synthesize` and `code.search` query expansion supply the
logical user recorded in the ledger. Namespace-wide workers keep their namespace accounting;
a token subject is never substituted for an unattributed user. A registered source's sync
turn writes one worker row in the source's namespace with what the turn spent, its
embedding calls included, so that namespace's cap counts its sources' syncs. The row's
operation, `worker.<name>.turn`, is its own, so the mining leg's share of the cap reads
the leg's model calls alone. A mirror's turn files its spend under the mirror instead
(`server.knowledge.app.private_sync`). The extraction queue
is the exception: a replay's row carries the user the deferred request named, so its
spend counts toward that user's cap and can refuse that user's paid synthesis. These
soft controls do not reserve spend or establish a billing identity.

## The spend read

Every cap read sums `loom.agent_spend_hourly` plus the ledger rows its last refresh has
not folded yet, in one statement. Scope `n` rows hold a namespace's spend per operation
and hour; scope `u` rows hold a named user's spend per hour across operations, since no
caller holds a user to one operation's share. A row that names no user (`''` or `-`)
counts in the namespace's rows only. The refreshable view `agent_spend_hourly_refresh`
folds both event stores once a minute, as `sli_minute_refresh` does ([request
SLIs](../features/observability/telemetry.md)): by when ClickHouse took each row
(`ingested_at`), at most an hour per refresh, never later than 70 seconds ago. One read
of the event stores feeds both scopes through `GROUPING SETS`. Its mark sits in a scope
`w` sentinel row under org and namespace `''`, so the view, the guards' tail and the
probe read it by key prefix. The view inserts with one thread and squashes its output
into one block (`max_insert_threads = 1`, `min_insert_block_size_rows`), so a refresh
writes one part and its rows commit with their mark. The tail is the ledger rows taken
after the mark, normally the last one to two minutes. On an empty table the view starts
25 hours back and catches up in about 25 refreshes; until then the tail reads more of
the ledger, and the answer is the same. The table keeps two days of rows.

The read has two bounded errors. A refresh that commits while a read runs can count its
rows in both the rollup and the tail: an over-count of at most one refresh's rows. A
ledger part that becomes visible more than 70 seconds after ClickHouse stamped its rows,
after the mark passed them, is in neither: an under-count for the rest of its window,
which `loom.budget.rollup_missed_usd` measures.

### Erasure

`user_id` is in the table's sort key, so user erasure deletes the user's `u` rows in
`agent_events.scrub`, after the event scrub. A refresh that read the user's events
before the scrub finished can still be writing their rows, so the step first runs
`SYSTEM WAIT VIEW loom.agent_spend_hourly_refresh`, which waits for the running refresh,
on any replica of a Replicated or Shared database, and then deletes once. Every later
refresh reads the scrubbed rows. When the latest refresh failed, the wait answers
`REFRESH_FAILED` with none running, and the step goes on. The wait needs
`SYSTEM REFRESH VIEW` on `loom.*`, which the server checks at boot. A grant revoked after
boot fails the step as `RefreshGrantMissing`, the server log names the `GRANT`, and the
recovery worker abandons the erasure after its five attempts, to be requested again after
the grant. The `n` rows stay, as the cost rollups do.

## Each process's read

A process keeps one entry per namespace: the namespace's caps and alert inbox, its spend by
operation and, where a positive user cap applies or a status call asks for a user, its spend
by named user. Under ClickHouse-only one statement reads the entry (`spend_sql`); under the
Postgres authority the caps and inbox come from the registry's head and the spend from one
ClickHouse statement, matched by namespace. An entry answers every check for
`LOOM_BUDGET_SPEND_CACHE_SECONDS` (60 s). Past that, a check that goes ahead uncapped when
its read fails (a request's paid call, the code index) is still answered from it, up to
`LOOM_BUDGET_SPEND_STALE_SECONDS` (600 s), while the process reads it again in the
background: the namespaces that went stale within one second are read again in one
statement, and a check that must read one of them in line waits for that read. Every other
check reads again in line, so the assistant's share and `cost.budget_status` still refuse
when the read fails. A worker that does not spend on an unread cap (`fail_open=False`)
flushes its own ledger rows and reads uncached, reading no user's spend unless it names one.
No read waits for Keeper: none is sequentially consistent.

A read that fails backs its namespace off for a random half to one TTL, at least a
second, and no background read of it is sent until then: an entry inside the stale window
answers a fail-open check (`loom.budget.backoff_served_total`). A check that no entry can
answer sends no read for a second after the failure: a fail-open check goes ahead
uncapped (`loom.budget.unverified_total`), and the assistant's share and status answer
503 `BACKEND_UNAVAILABLE`, to be asked again in a second. After that second, such a check
reads in line again, sharing a read in flight that covers the figures it needs. A TTL of 0
reads on every check.

Another process's spend counts here after its ledger flush and this process's next read:
normally within the TTL plus the read, and within the stale window while reads fail.
Across P processes (replicas times web workers, plus the workers process), a namespace
can pass its cap by up to P - 1 times each process's spend rate over that window, plus
the rollup's missed spend. `namespace.register` and `collection.budget_set` drop the
writing process's entry and its reads in flight, so the next check there reads the
namespace again. A read sees a changed cap or inbox once the write has reached the
replica it lands on: on a single ClickHouse server at once, so the writing process
applies the change at its next check; on a replicated cluster every process, the writing
one included, applies it within the TTL plus the replica's lag. Status reads the guards'
entry, so its figures are as old as theirs, and two processes can answer with figures
that differ by the spend neither has read. The entries hold at most 500,000 user figures
per process; a process with more paid users reads the namespaces it dropped again.

A user erasure drops the saga's process's entries of the org, and their reads in flight,
after `agent_events.scrub`. Another process answers an erased user's figure in status for
at most the TTL, and in a guard's check of that user for at most the stale window.

## Status and warnings

`cost.budget_status` shares the policy and spend read with the guards. User mode requires
a namespace and reports the user's cap and verdict, plus `namespace_over_cap`. Exact
user spend and its percentage are `null` unless the caller is a verified platform admin
without namespace-role restrictions. This holds even when every event is ordinary;
varying the presence of a number would reveal marked activity. Missing auth grants no
private spend access. Internal accounting, admission and budget pressure include all
spend, including marked requests. Namespace and org totals remain numeric.
Transport admission enforces a token's pinned user. Namespace and org modes retain their
existing read scopes. The [cost guide](../features/observability/cost-and-usage.md#daily-spend-caps)
describes configuration and warning timing.

A cap compares priced spend only: a call on a model the price table has no price for that
kind of call (completion or embedding) counts in the ledger row's `unpriced_calls`, and its
real price is not in the row's cost ([unpriced models](../features/observability/cost-and-usage.md#limits-and-failure-modes)).
So status also counts the ops in the spend's window and scope that called such a model
(`namespace_unpriced_ops_24h` and `org_unpriced_ops_24h` in
`server/insights/store/cost.py`, each beside its spend read), and answers `partial` when
it counts one, with the count as `unpriced_ops` (`null` where user spend is withheld). The
count derives from each op's model, which for a marked request goes to a verified platform
admin alone, so for every other caller it covers unmarked ops only. `partial` qualifies
`over_cap`, which is answered either way. The guards read `budget_snapshot` alone, so no
guarded path gains the statement.

An optional `budget_alert_inbox` must name an existing inbox owned by the budget's
namespace in the same org. `namespace.register` (`collection.budget_set` for a
collection) validates it, and delivery rechecks ownership.
Point checks and status polls schedule bounded background warnings through the existing
task event stream, with at most 32 pending deliveries per process. Deliveries for one
org run serially within the process so a namespace and user warning do not compete
with each other. There is no discovery worker. The event ID includes org, namespace, inbox, selected user, cap, warning share
and UTC day. With ClickHouse alone, the org's warning-writer lease and a strongly
consistent event read serialize the check and insert. Under the Postgres authority a
claim row decides the sender first: of the processes that reach the send, only the one
whose `INSERT … ON CONFLICT DO NOTHING RETURNING` into `loom.budget_warning_claims`
returns a row goes on to the event read and the insert. The key is the org, the UTC day
and the event ID. The lease alone could not decide it: a holder whose lease expired
before its insert landed, and the process that took the lease over, can both read no
event. A send that fails or that an erasure withdraws deletes its claim, so a later
check sends the warning, and that sender's event read finds a first insert that landed
with its reply lost. A process that stops between its claim and its send leaves that
day's warning unsent. Each claim deletes its org's claims from before the previous day.
In both modes a deduplication token plus readback handles an uncertain retry. A process
keeps, for a day, the event IDs it found stored or wrote and, under the Postgres
authority, those another process claimed, and schedules no delivery for them again.
Notification failures cannot change a cap verdict.

User warning payloads carry the selected user, cap and warning share, with
`spent_24h_usd: null`. This applies to the inbox, polling, streams and webhook, even
when an operator's check triggers delivery: the initiator's authority does not establish
the recipient's authority. Namespace warnings retain their namespace spend total.
The user cap verdict and warning threshold crossing reveal bounds on spend; an admin
who changes caps can infer tighter bounds. This is an accepted policy signal alongside
the [marked-spend totals exception](document-sources.md), not full noninterference.
It grants no access to marked work, models or outcomes.

Task updates and watch streams apply the caller's user and session scope to warnings
before pagination. An incomplete scope receives no warnings; ordinary task events stay
shared within the inbox. The registered inbox's webhook receives its namespace stream.

Every delivery and task-event erasure takes the same org-wide warning-writer lease, in
both modes: under the Postgres authority it fences the send, and the claim row decides
it. Inserts use the existing server-side start deadline and execution bound; the lease
TTL exceeds the working window plus the full send bound. An uncertain insert or
cancellation leaves that lease to expire, so erasure cannot acquire it until every
possible send has finished. Erasure keeps its tagged mutation, polling and resume
protocol. Ledger checks before and after publication invalidate an observation reached
by erasure; post-write cleanup names only that delivery's exact event and sequence. An
unreadable ledger refuses publication.

Warning rows carry the full identity tuple, a process actor and derived source class.
User erasure deletes their task events and the residue census verifies the deletion;
namespace erasure covers both tasks and events. Added columns have defaults for older
writers. Warning production waits for every live replica to support the migration, so
an older erasure implementation cannot miss user-bearing warning rows during a rolling
upgrade. Unknown fleet state defers publication until a later check.

## Activation and rollback

User caps and budget warnings require every serving build to support migration 107.
Keep `LOOM_DEFAULT_DAILY_USER_COST_CAP_USD` and every namespace's
`daily_user_cost_cap_usd` at zero, and `budget_alert_inbox` empty, while any deployment
sharing the stores runs an older build or its version is unknown. Do not rely on user
caps during that interval. Apply the migration and upgrade every serving process before
setting these policies. The warning fleet check defers production on an old or unknown
fleet; it does not remove warnings already stored.

Save the global user-cap default and each namespace's user cap and alert inbox before
rollback. Rollback requires a maintenance interval:

1. Stop all request-serving and background processes that can check budgets or schedule
   warnings, across every deployment sharing the stores. Stop status polling too.
   Turning off background workers or clearing an inbox policy alone does not stop
   deliveries already scheduled with that inbox.
2. Drain scheduled deliveries and settle every in-flight or uncertain write before
   cleanup. Wait for warning-writer leases to be released or expire and for their
   bounded late-start and server execution windows to end. An interrupted drain or an
   empty running-query list does not prove that a delayed send cannot still arrive.
3. Erase only `loom.task_events` rows whose `event` is `budget.warning`. Wait for the
   deletion to complete on every storage replica and verify that no warning rows remain
   on any of them before starting the first older process. An unreadable replica or an
   unsettled write blocks rollback. Namespace or user erasure is not a substitute: it
   also deletes unrelated data.
4. Keep user caps and warnings disabled while older builds serve. After every serving
   process supports migration 107 again, restore the saved global default and reapply
   the namespace user caps and alert inboxes with `namespace.register`, or
   `collection.budget_set` for a collection. Read the namespace policies and check the
   effective caps before resuming warning production.

This limits activation during mixed-version operation and trades availability for
privacy during rollback. Older task readers do not filter private warnings, and older
user erasure does not delete them. Older namespace registrations also omit the user-cap
and alert-inbox columns; their replacement rows reset these policies to their defaults.
The namespace registry does not carry those columns through older writes. The operator
must therefore preserve and restore policy rather than rely on it surviving rollback.

## Source entry points

- `server/observability/budget.py`: `budget_snapshot` answers the guards and status from the process's entry; `_read` reads it, in one statement (`spend_sql`) under ClickHouse-only and as the head's caps and the spend apart under the Postgres authority.
- `schemas/migrations/170_agent_spend_hourly.sql`: the hourly spend rollup and its view.
- `server/tasks/app/budget_notifications.py`: a warning as an inbox notice; `server/tasks/app/inbox_notices.py`: `deliver` owns notice claims and erasure fences.
- `server/tasks/store/inbox_notices.py`: the event read and insert, and under the Postgres authority the claim row's statements.
- `server/tasks/store/repo.py`: `events_since` applies warning scope before cursor pagination.
- `server/tasks/app/reads.py` and `server/tasks/app/watch_routes.py`: polling and streaming readers bind that scope.
- `server/erasure/store/steps_ledgers.py`: warning-writer leases protect task-event deletion.

## Invariants

- A named user's allowance never raises the namespace ceiling, and attribution never guesses a token subject.
- A narrowed reader receives no warning outside its user and session scope.
- An uncertain warning write keeps erasure fenced until its possible send has finished.
- Under the Postgres authority, one claim row per event and day admits one send.
- Notification failure never changes the cap decision.
