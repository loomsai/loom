# Upstream budgets

An upstream budget is the rate at which a deployment calls one upstream API with one
credential. Every process of the deployment draws from the same budget, kept in the
deployment's own store, so all of them together stay within the upstream's limit, a
throttle one process meets pauses them all, and the budget outlives a restart. This page
explains what a budget holds, where it lives, how a draw is decided and written, and how
it fails.

## A budget

A budget is keyed by four parts:

| Part            | What                                                                                             |
| --------------- | ------------------------------------------------------------------------------------------------ |
| `org`           | the organization the credential belongs to                                                       |
| `credential_id` | the credential's id, never its secret                                                            |
| `upstream`      | the upstream the client calls, such as a source kind                                             |
| `method_class`  | `default`, or a class of the upstream's methods that the upstream limits apart (search and bulk) |

Each part is 1 to 256 characters with no NUL or lone surrogate, and the four parts
together hold at most 2,560 bytes of UTF-8, the longest key a Postgres index takes
(`BudgetKey`). Method classes of one credential draw from separate budgets: a bulk export
drawn to its limit leaves searches on the same credential admitted.

A draw names its principal: who waits for the calls. A principal is `live`, a caller
waiting for an answer, or `sync`, background synchronization. A live principal weighs 1
and the sync principal weighs `LOOM_UPSTREAM_BUDGET_SYNC_WEIGHT`, which sets how the rate
is shared while several principals draw (below).

The budget's rate is the lowest limit it knows:

1. the limit the caller's client declares (`Declared(rps, burst)`), and the limit the
   upstream's rate-limit headers state, whichever is lower: the cap;
2. the learned rate, when throttles have pushed it below the cap;
3. `LOOM_UPSTREAM_BUDGET_UNKNOWN_RPS` when neither a declared nor a header limit is known.

## The operations

`server/core/upstream_budget.py` holds five calls:

| Call         | Answers                                                                                                                                                   |
| ------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `acquire`    | a `Grant` of `n` calls (at most 100), to send before its `lease_until`, or a `Deny` with the wait and its reason: `rate_limited`, `paused` or `contended` |
| `reserve`    | a `Reservation`: a share of the rate a remote holder paces its own calls at, until its `until`; a renewal by the same holder replaces it                  |
| `release`    | nothing: drops a holder's reservation, one attempt, never raised                                                                                          |
| `report`     | what an upstream answer taught the budget (a throttle, a pause or a limit in its headers), answering the budget's pause after it, on the store's clock    |
| `states_for` | an org's named budgets, each a point read of its (credential, upstream, method class): rate, declared and learned rate, pause, throttles of 24 hours      |

## Where a budget lives

A budget lives in the store the deployment's storage authority names
([storage authority](storage-authority.md)), never in a process:

| Authority  | Store                                                                               | Clock               |
| ---------- | ----------------------------------------------------------------------------------- | ------------------- |
| Postgres   | a row of `loom.upstream_budgets`, keyed by the four parts                           | `clock_timestamp()` |
| ClickHouse | a key of the KeeperMap `loom.upstream_budgets_km`, the SHA-256 of the parts as JSON | `now64(6)`          |

Every decision is judged on the clock the store returned with the read, never on a
process clock, so processes whose clocks disagree draw from one timeline. A decision
written late used an earlier time than the write's, so a slow write can only grant less.
Under the ClickHouse authority the clock is that of the ClickHouse server answering the
read, so with several replicas behind one endpoint the timeline carries their clock skew,
and a budget can grant about the skew times the rate past its `rate × L + burst` bound
(below).

What a draw costs:

- **Postgres.** A grant is two statements on one row, a read and a compare-and-set write
  whose commit waits for its WAL flush, and for the synchronous standbys where they are
  configured. Draws on one key serialize on that row, so a key admits at most about one
  grant per commit latency, and concurrent draws on it retry their conflicts.
- **KeeperMap.** A grant is two statements on one key, a read and an `ALTER UPDATE`,
  each a Keeper round trip. It costs about 9 ms of ClickHouse CPU, two thirds of it the
  `ALTER UPDATE`: the sum of `ProfileEvents['OSCPUVirtualTimeMicroseconds']` over the
  statements tagged `upstream_budget.acquire` in `system.query_log`, divided by the
  grants, while `tests/integration/test_upstream_budget_stores.py` runs. Draws on one key
  serialize on those two statements, three Keeper requests (the read, and the update's
  own read and write), and concurrent draws retry their conflicts, so a key admits at
  most about one grant per three Keeper round trips. A budget whose rate is above its
  key's ceiling grants less than its rate, never more.

## The decision

`server/core/gcra.py` decides, with no I/O: the state read and the store's time in, the
answer and the state to write out.

- **GCRA.** The rate less the live reservations is drawn by one generic cell rate
  algorithm: a theoretical arrival time `tat` moves by `n / rate` a grant, and `n` calls
  are admitted while `tat` stays within the burst ahead of now. The burst is the declared
  burst, else the rate (at least 1), and never below `n`. In any window of `L` seconds a
  budget grants at most `rate × L + burst`.
- **Fair share with lending.** With `LOOM_UPSTREAM_BUDGET_FAIR_SHARE` on and two
  principals or more active, each principal's share is the rate times its weight over the
  active weights. A principal past its share is held to half the burst headroom, so it
  takes only what the others leave: an idle principal lends its share, and one that has
  not drawn for two leases stops counting. A refused principal writes a seen mark, at
  most every half lease, so a waiting principal counts as active.
- **Reservations.** A remote holder that paces its own calls reserves up to the rate the
  other reservations leave, within its principal's share while another principal is
  active. A reservation lasts `LOOM_UPSTREAM_BUDGET_LEASE_SECONDS` unless renewed; during
  a pause, or past 64 holders, it grants 0.
- **Learned rate.** A throttle halves the rate in force, at most once a second and never
  below 5% of the cap. A grant or a reservation outside a pause that comes after a clean
  60 s window adds one step of 5% of the cap, at least one call a second, and starts the
  next window; back at the cap the learned rate is unset again.
- **Pauses.** A throttle's `Retry-After` (seconds, or an HTTP date read against the
  answer's `Date`) pauses the budget, at most an hour, and so does an answer that says no
  calls remain until its reset. A pause refuses every draw whatever the rate.
- **Headers.** `RateLimit-Policy` and `RateLimit` of the IETF draft and their older
  forms, and `X-RateLimit-*`, set the header limit. A reset above 10^9 is epoch seconds,
  otherwise a delta. A value that is unreadable is named in the observation's `unparsed`
  and changes nothing.

## Writes

A write is a compare-and-set on the row's `fencing_token`: it lands only on the token it
read. In Postgres it is an `UPDATE … WHERE fencing_token = $n`; in KeeperMap an
`ALTER UPDATE` under `keeper_map_strict_mode = 1` whose `throwIf` raises when the key's
token moved before the update read it, while strict mode's version check raises when it
moved between that read and the Keeper write. Either way the statement answers whether it
landed. The first write of a key is an insert, of which one of two concurrent writers
lands. A write the driver sends again after it landed reads as a conflict, so the budget
counts a grant nobody uses: a lost answer can only grant less.

- A grant, a reservation and an observation that changes the state write durably: in
  Postgres the transaction keeps `synchronous_commit` on, so its commit waits for the WAL
  flush, and for the synchronous standbys where `synchronous_standby_names` names them.
- A refusal writes nothing, or only a stale seen mark, with `synchronous_commit` off for
  that transaction alone, never retried: a mark lost to another writer is covered by that
  writer's.
- A call reads and decides at most 6 times in all. The conflict of attempt `k`, counted
  from 0, waits a full-jitter draw of up to `min(200 ms, 5 ms × 2^k)`, and a draw whose
  sixth attempt also conflicts is then refused `contended`.

## Failure

A store that fails or does not answer within a second refuses: `acquire`, `reserve` and
`states_for` raise `Unavailable`, which answers 503 `BACKEND_UNAVAILABLE`, and no upstream
call is made. A caller's own deadline (`within_s`) shortens the wait, and none left sends
no statement. `release` and `report` never raise: an unreleased reservation ends at its
own `until`, and an unwritten observation costs only what it would have taught: it counts
in `STATS["unwritten_reports"]` alone, apart from the draws' `contended` and
`unavailable`. The log line of a refusal names the call, the store, the upstream and the
method class, never the credential's id. Each call tags its ClickHouse statements
`upstream_budget.<call>` for its own duration and leaves its caller's tag in place.

## Rolling upgrades and erasure

The budget rows live in Postgres or ClickHouse, the deployment's stores, so the rule that
builds N-1 and N serve side by side with nothing replica-wide outside those stores holds
as written ([rolling upgrades](rolling-upgrades.md)). Both tables belong to the build that
draws from them: a build that does not draw keeps its own pacing, and its calls reach the
budget only through the headers the drawing build sees. A rollback leaves the tables
unread. A state's unknown JSON keys are ignored on read, and every write rewrites the
state with the keys its build knows, so a key a later build adds must read as unset
whenever an earlier build has written the budget since. Budgets start empty at the switch
from the ClickHouse authority to the Postgres one: nothing copies the KeeperMap keys, which
stay unread until their org's deletion.

The rows hold ids, rates and times, never memory content
([storage layout](storage-layout.md)). An org deletion deletes the org's Postgres rows by
key prefix and its KeeperMap keys by their `org` column. A budget names each principal
by a pseudonymous digest, the first 16 hex digits of its unsalted SHA-256 (`share_key`):
neither store holds a principal in clear, but whoever guesses one can confirm the guess by
hashing it. Every write of the key drops a principal idle for two leases, and a key nobody
writes again keeps its principals until the org's deletion. A removed source's budgets
stay until the org is deleted; a credential used again reads them as its state.

## Callers

Every request of a knowledge-source client draws one call from its budget before it is
sent and reports its answer after (`server/clients/upstream_draw.py`): `draw`, the send,
`observed`, then the client's own reading of the answer. The entry point opens the scope
the draws name (`server/knowledge/app/source_draw.py`): the org, the source's credential
(its account connection's id, else the source's own id), the source's kind as the
upstream, the principal and a deadline. Sources that hold one connection share its
budgets; two sources that each hold a copy of one credential, such as two chat sources on
one token, have a budget each.

| Entry point                                                         | Scope                                                                                                                                                        |
| ------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| a sync turn, every kind's, a transcript backfill and a store check  | `sync`, principal `sync` (`backfill`, `store_check`), until the pass's end (a store check: its slice's)                                                      |
| `knowledge.source.add`, `update`, `check`, `rotate` and `set_rules` | `live`, the caller, within each probe's bound; `add` draws on the id it gives the source, a dry run on the name it checks                                    |
| a live leg and the revalidation of its hits                         | `live`, the caller's principal set, a leg until its own deadline and the revalidation until the search's (the [live broker](live-broker.md#upstream-budget)) |
| `knowledge.source.push.configure` / a drive channel's renewal       | `live`, the caller / `sync`, principal `push`, within `LOOM_KNOWLEDGE_SOURCE_PUSH_PROVIDER_TIMEOUT_S`, a cleanup within its own                              |
| `erasure.speaker_preview`'s chat lookups                            | `live`, the caller, on the source with the lowest id holding the token                                                                                       |

A draw outside a scope raises `RuntimeError`: an upstream call nobody accounts for fails
closed. A refusal is waited out while its wait fits the scope's deadline and is at most
10 seconds for a sync turn, 5 for a live call; the bound is per refusal, so only a
deadline bounds a draw's total wait. A longer refusal raises `BudgetDenied`, which each
client raises as its own rate-limit error, so a turn ends `rate_limited` and records as
`paused_until` when the budget lets its next request out: the stored pause, else the end
of the refusal's wait. A rate-limit answer records the pause `report` answers, on the
store's clock, and the process's own clock only when the store did not take the answer,
so the turn's `paused_until` and the source's `rate.paused_until` name one instant. A
refusal the turn waited out records nothing. An op's probe holds
its draws to its own time bound (`LOOM_KNOWLEDGE_SOURCE_PROBE_TIMEOUT_S`), and a chat
probe's channel checks go out together as one batch (`upstream_draw.step`): a class drawn
one at a time takes them at once, and its later draws wait until the rate has paid them
back. `add` draws before the source exists, on the budget of the id it gives the source,
so what its probes spend holds back the source's first turns; an add refused after its
probes leaves the budget of an id no source holds, until the org's deletion. A dry run,
which stores nothing, draws on the budget of the namespace and name it checks, so every
check before an add of one name shares one budget. A store that does not answer raises
`Unavailable`, and every later draw of the scope raises it too with no store call, so a
flapping store lets nothing through unmetered; a turn that met it ends
`upstream_budget_unavailable`, charges no file a pass for it, and is not listed by the
failing sources read. An unchanged header limit is reported at most once a minute per
process. `tests/integration/test_upstream_draw_fleet.py` runs processes that take this
path on each store: together they draw the declared rate and never pass it, a
`Retry-After` answered to one of them stops them all until it ends, and a store that is
down lets no call out.

A client passes its upstream's published rate as `documented`, used for a method class
the source declares nothing for: the chat client draws each method as its own class, at
50 a minute (`conversations.*`, `users.conversations`, `users.lookupByEmail`), 100 a
minute (`users.info`, `conversations.members`) or 20 a minute (`users.list`), one at a
time, and `auth.test` at the unknown-limit rate; the page
store draws at one request every 0.35 seconds. A chat answer that says `ratelimited` in a
200 body, and a refusal that names a rate limit, report as a 429; a chat rate limit that
names no wait reports the minute the chat upstream advises. The tracker and drive clients
keep the sleeps between one walk's pages and draw at the unknown-limit rate on top of
them. Not drawn: an identity provider's token endpoint, and the operator's tracker feed,
which holds no source credential and paces its own pages (`linear.graphql_undrawn`).

## Remote holders

A source assigned to a worker subject is read by its worker, outside every Loom process,
so its requests cannot draw one at a time: each turn holds a reservation and the worker
paces its reader's steps to it (`server/knowledge/app/source_worker_budget.py`, and the
worker package's `loom_source_worker/budget.py`). The budget is the worker connection's.
Its credential id is `connection:<digest>/<connection id>`, the digest being `share_key`
of the worker subject and the connection id the one the subject named its connection by
(the assignment's `ref`), so every turn on one worker connection shares one budget, two
subjects never share one by naming the same id, and no subject is stored in clear. Its
upstream is the source's kind, and a turn draws the one method class `default`.

- **Claim.** A claim that asks for a share (`budget_want_rps`) reserves it under the turn
  lease, for the principal `sync` and the turn lease's holder. A reservation that fails
  gives the lease back. A claim that asks for none, from a worker that does not pace,
  holds no share. Every claim answer lists `budget_reservations` in `server_features`, so
  a worker sends the fields below only to a server that reads them.
- **Renewal.** `knowledge.source.worker.stored`, `put` and `commit` renew the share when
  they carry `budget_want_rps`, and `knowledge.source.worker.renew` renews it between
  them: it proves the turn, takes no sources lease and writes no turn state. The turn's
  last commit releases the share, and one not released ends a lease after its last
  renewal.
- **Rate-limit answers.** `put`, `commit` and `renew` may carry `rate_limit_answers`: at
  most 16 upstream answers the turn met since its last exchange, each a status and its
  rate-limit headers alone, of 11 names (`Retry-After`, `Date`, `RateLimit*` and
  `X-RateLimit-*`) with values of printable ASCII up to 64 characters. Once the
  exchange's own work is done, and before the share is renewed or released, each counts
  in the throttle and unreadable-header metrics as an answer to a replica's own draw
  does, and the budget learns all of them in one write: throttled when any was, the
  longest wait any asked for and the lowest limit any stated. The share answered then
  already waits as the upstream asked, and every process drawing on the budget waits with
  it. `stored` takes none: the field's name holds `limit`, a field `stored` already has,
  which a server without the field reads as a misspelling and refuses. The worker package
  reports a rate limit that ended its turn on the turn's last commit, and never sends the
  field on `put`, whose size it measured against its channel's bound without it.
- **The answer.** `budget` holds `rps`, `ends_in_s` and `paused_for_s`, times relative to
  the answer since the worker's clock is not the store's, and `declared`, whether the
  rate is one a namespace admin declared for the source. A store that does not answer,
  and one whose writes conflicted past their attempts, grant `rps` 0 for one lease, so
  the worker waits and asks again no sooner than it renews a granted share. An exchange
  that sends no budget field reads nothing of the budget, but for the turn's last commit,
  which releases the turn's share with one read of the budget whether or not the worker
  paces: the claim may hold a share no later exchange renewed. A resend of `stored` or
  `commit` under the same idempotency key is answered the first call's answer, share
  included, when the budget may no longer hold that share: a worker takes no share from a
  resend's answer.

The worker paces its reader's steps, not each request. A step is one call of the reader,
a page of its listing, a fetch, or a removal or move check, and the worker counts it as
one of the share's `rps` calls a second. It spaces the steps `1/rps` apart, starts none
past the share's end without a renewal, renews at a random 60 to 80% of the share so
turns that started together do not renew together, and asks for 1.2 times its step rate
of the last minute, at least one step a second. A share of 0, or one whose next step
would fall past its end, as at a rate below one step per share, waits for its renewal
point rather than renew at once. A reader whose upstream answers no rate limit, the
table reader, paces only to a declared rate: at the unknown-limit rate a database read
would take hours with nothing to learn from. The readers keep their own delays, so the
slower of the two paces a turn.

Most steps send one request. A step that sends more sends the rest at the reader's own
pace, which the share does not count, so the upstream may see a short run of requests
faster than the share's rate, a declared one included:

- A reader's first step also reads what it checks once a turn: the sitemap reader's
  `robots.txt` and sitemap, the table reader's read-only setting and freshness, the
  mapped reader's tool list.
- A sitemap fetch may read the page's Markdown source before the page and, once a turn,
  the Markdown index; a fetch or move check of a page that redirects reads again at the
  path the redirect names.
- A removal check that finds a document gone asks again whether the scope answers before
  it says so: the sitemap reader reads the sitemap, the mapped reader its listing and,
  failing that, the document it read last.

A step may send none, too: a sitemap page whose entries come from a file already read.
A rate-limit answer of the upstream ends the turn, at a removal check as at any other
step, so no step of the turn follows it: the last commit reports the answer, and every
later share waits as the budget learned from it.

**Bucket arithmetic.** `renew` is in the `source.worker.poll` rate class, as `claim` and
`stored` are, so renewals never spend the `source.worker.write` bucket a turn's puts and
commits need. A turn renews at most once every 0.6 × the lease, 3 seconds at the default
5-second lease, so 0.33 a second at most, and only while no other exchange renewed it;
the share of 0 a store that does not answer grants lasts a lease too, so an outage of the
store renews no faster. A namespace's `source.worker.poll` bucket (2 a second, a burst
of 20) holds four turns of one namespace (1.33 a second) with room for their claims and
`stored` pages, and the org's (40 a second, a burst of 200) about 120 renewing turns.
Past that a renewal is answered 429: the worker calls nothing until the wait has passed
and renews again, so the turns slow down together and none calls without a share. An
operator who runs more turns of one namespace raises its `source.worker.poll` limit
(`POST /v1/admin/ratelimit.set`). `tests/unit/test_source_worker_renew_buckets.py` runs
four and eight turns of one namespace, each paced by the worker package's own pacer,
against the default limits, at the unknown-limit rate, at a declared rate below one step
per share and with the budget store down.

## Declared rates

A namespace admin may declare a source's rate (`rate_budget` on `knowledge.source.add`
and `update`): `declared_rps` for every method class of the kind's client, an optional
`burst`, and `classes`, a rate per method class the client sends. A declared rate replaces
the client's `documented` one for its class (`source_draw.declared_of`), and the budget
keeps the last declared rate a draw carried as its `declared_rps`, so every scope on the
source's budget carries it: a sync turn's, an op's, a live leg's and the renewal of its
hits, and an add's probes, at the rate the add stores. A `burst` with neither
`declared_rps` nor `classes` would shape no rate and is refused. A granted request moves
the budget's virtual time 1/rate seconds ahead, and a raised or cleared rate admits nothing
until the time the lowered one set has passed, up to burst/rate seconds. Both are bounded
by `rate_budget.HOLD_MAX_S`, 100 seconds: a declared rate is at least 0.01 requests a
second (`RPS_MIN`), and a burst at most 100 times the lowest rate it shapes
(`burst_max`), so a burst of 10,000 at 0.01 a second, which would hold a raised rate back
for days, is refused. The decision does not pull that time back under a faster limit, since a
connection's sources may declare different rates and the faster scope would let the
slower source's requests past its own rate. A source Loom reads with its own client keeps
it in its row. A source assigned to a worker keeps it in its sync detail, outside the
worker-format registration, written under the sources lease, and inspect shows it; each
turn's reservation carries it, so the worker paces its reader's steps to it
([remote holders](#remote-holders)). A crawl source takes none. A stored value that does
not read back is none: no draw runs at a rate nobody declared.

## Surfaces

`server/knowledge/app/sync_health.py` reads the budgets of a page of sources with one
`states_for` call per `MAX_BUDGETS` budgets, every method class of each source's kind,
and takes them together per source: the lowest declared, learned and current rate, the
latest pause and the throttles of 24 hours summed. Each surface shows it to a namespace
admin alone, as `rate`, formatting the pause to the second (`paused_text`, as a sync
turn's `paused_until`), so the same instant reads the same everywhere; a caller who is
not an admin causes no read. A connected source's budget is its account connection's,
drawn by every source on that connection in any namespace and by its owner's live
searches, so it shows only to an admin who owns the source, on the list and inspect, and
on no card. That owner alone sets its `rate_budget`: an admin who does not own it is
refused `CONNECTION_UNAVAILABLE`, as for the source's other owner-only changes, and is
shown neither the budget nor the declared rate, as of the source's other details:

| Surface                                            | Field                                                            |
| -------------------------------------------------- | ---------------------------------------------------------------- |
| `knowledge.source.list`, the Library's Rate column | each entry's `rate`                                              |
| `knowledge.source.inspect`                         | `rate`, and the stored `rate_budget`                             |
| `knowledge.catalog`                                | each card's `rate`, read unless `fields` is given without `rate` |

`rate.state` is `paused` while the pause runs, `throttled` after a rate-limit answer in
the last 24 hours, `ok` otherwise, and `unknown` before any draw. A store that does not
answer leaves `rate` out of a list entry and of inspect, and null on a card, notes
`rate_unread` on the operation's degraded notes, and fails nothing.

A source's health takes the pause too where its caller read the budget: `health_rows`
judges a page of sources from the sync states and pauses the caller holds, with no read
of its own, and a source whose pause runs reads `paused` with `paused_until`;
`health_of` reads both, then calls it, and reads a budget store that does not answer as
no pause. A read's coverage and the card's `state` pass no pause: a search never reads
the budget store, and the card shows the pause in `rate`, which only admins read. The
draws, throttles, unreadable headers and store events are metrics
([telemetry](../features/observability/telemetry.md#upstream-budgets)), and
[`LoomUpstreamThrottled`](../operations/alerts.md#loomupstreamthrottled) fires on an
upstream whose budget keeps stopping callers.

## Settings

| Setting                              | Default | What                                                                |
| ------------------------------------ | ------- | ------------------------------------------------------------------- |
| `LOOM_UPSTREAM_BUDGET_UNKNOWN_RPS`   | 5       | the rate of a budget with no declared, header or learned limit      |
| `LOOM_UPSTREAM_BUDGET_LEASE_SECONDS` | 5       | how long a reservation lasts without a renewal, and a grant's lease |
| `LOOM_UPSTREAM_BUDGET_SYNC_WEIGHT`   | 1.0     | the sync principal's weight in the fair share                       |
| `LOOM_UPSTREAM_BUDGET_FAIR_SHARE`    | on      | off: one GCRA per budget, no shares between principals              |

Each is live: a draw reads it, so a change applies at the next draw
([configuration](../reference/configuration.md)).

## Source entry points

- `server/core/gcra.py`: `decide`, `reserve`, `release`, `observe`, `parse_headers`.
- `server/core/upstream_budget.py`: `acquire`, `reserve`, `release`, `report`,
  `states_for`, `_PgBudgets`, `_KeeperBudgets`.
- `server/clients/upstream_draw.py`: `scope`, `step`, `draw`, `observed`, `credential_ref`,
  `denial`.
- `server/knowledge/app/source_draw.py`: `key_parts`, `sync_scope`, `live_scope`,
  `adding_scope`, `declared_of`, `check_rate_budget`.
- `server/knowledge/app/source_worker_budget.py`: `TurnBudget`, `WORKER_FEATURES`; the
  worker package's `loom_source_worker/budget.py`: `Pacer`, `observation`.
- `server/knowledge/app/sync_health.py`: `rate_states`, `rate_view`, `rate_views`,
  `paused_text`, `health_rows`, `health_of`.
- `server/live/app/broker.py`: `budget_prefix`, `budget_scope`.
- `schemas/pg_migrations/106_upstream_budgets.sql`,
  `schemas/migrations/269_upstream_budgets_km.sql`.

## Invariants

- A refusal never writes a grant; only a grant, a reservation and an observation that
  changes the state write durably.
- A decision uses the store's clock from its read.
- A store that cannot answer refuses the draw.
- No knowledge-source request is sent before its draw, and none outside a scope.
