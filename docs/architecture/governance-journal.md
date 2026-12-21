# Governance journal

A removal takes served rows out of a table that can hold memory content, at a caller's
request: a delete, a clear, a demote, a redaction, a source, collection or namespace
removal, an erasure, a background retirement. Each one writes a restrictive record to the governance
outbox before its first write, so a restore to a point after the record can take the
same rows out again. A change of a governance table (a grant, a namespace's access, a
revocation, a legal hold and the other tables that decide who reads what and how long rows
stay) writes a record of its effect the same way. This page covers the write rule, the
outbox, the quorum writes, the three classes of delete path, governance field changes and
the guard, the shape with no journal store, and what an erasure leaves in the outbox. The
code is `server/core/governance_journal.py` and `server/core/governance_fields.py`; the
tables of paths and governed fields are generated in the [governance journal
reference](../reference/governance-journal.md).

## The write rule

A removal runs inside `governance_journal.removal(path, ...)`:

1. Its record goes to the outbox first. When the write fails, the removal is refused
   with `BACKEND_UNAVAILABLE` and `reason: "governance_outbox_unavailable"`, which is
   retryable, and nothing is removed.
2. Its ClickHouse writes then run inside `ch.quorum_writes()` ([quorum
   writes](#quorum-writes)).
3. Under the Postgres memory authority, a removal whose head commits in Postgres
   (`memory.delete`, `memory.delete_version`, `memory.clear`, `memory.demote`,
   `knowledge.delete`, `knowledge.bulk_delete` and the source side of `knowledge.move`)
   writes its record in the head's own transaction (`commit_pending`, called by
   `pg_memory.commit_versions`, `pg_shared.commit` and `pg_documents.commit`), so the
   removal and its record commit together. A block that writes before that commit, or
   makes none, writes the record on its own first (`record_pending`): a `knowledge.delete`
   of a source with no live document, and a `knowledge.bulk_delete` that retires chunks
   of already-deleted or orphaned sources before its tombstones, or names no live
   document. When the block ends with no such commit, or raises, the record is written on
   the way out: a commit may have landed although its caller saw an error, and replaying
   a restrictive record only restricts. A block that knows it removed nothing drops the
   record instead (`removed_nothing`): a `knowledge.delete`, a `knowledge.bulk_delete`
   or the source side of a `knowledge.move` whose tombstone the document store refused
   before writing anything, because the head moved, an erasure removed the document, a
   legal hold was placed since the call's check or the holds could not be read; a
   `memory.demote` that found no live head; a `memory.delete_version` whose tombstone was
   refused and whose reconciliation of the key, inside the same removal, found it moved
   on or erased. A tombstone that reconciliation writes commits the record. A row per
   record id is kept, so a record written twice is stored once. A failed write on the way
   out never hides the block's own error.

A handler that reads before it writes enters its removal once the read found something to
remove and its preconditions held, so a refused removal writes no record:
`knowledge.delete` of a missing source, with a conflict on its revision, refused by the
document rules or under a legal hold; `knowledge.bulk_delete` refused by the rules or a
hold; `namespace.delete` of a held namespace, whose hold check and record both run under
the lock a hold's placement takes; a branch of `code.repo.remove` or
`code.repo.remove_all` that cannot be retired, is under a legal hold or is too close to
the call's write deadline, since each branch records its own removal under the same
locks once those checks pass; a ClickHouse `memory.demote` of a key with no live shared
row and a ClickHouse blacklist sweep that matched nothing. A connected account's stop
records once the stop is allowed, before its fence moves and before its row and its
sources stop. A removal whose read runs inside its own write records even when it finds
nothing: a working-memory block delete and a blacklist sweep's Postgres pages. An allowed
`knowledge.bulk_delete` records every source it names, found or not. Replaying such a
record removes nothing.

The identity columns of a record name the scope the removal was asked for. A
`memory.clear` stores `*` on each open axis, in its body and its identity columns alike:
the agent or user axis when it clears every agent or every user, and always the session
axis, since it clears every session's rows. `-` is the value of a row with no agent, user
or session.

A record body holds ids, offsets, filters and org-salted person hashes, never memory or
document text: `canonical` refuses a `content`, `text`, `title`, `summary`, `query` or
`prompt` key at any depth, a list of more than 500 items and a body over 16 KB. A removal
over a long list writes one record per page of at most 200 ids, fewer when long names
would take the page over 16 KB (`paged`). A document is named by
the SHA-256 of its address. A free-text value, an erasure's scope or a blacklist pattern,
is recorded as given up to 4 KB of JSON, else by its SHA-256 and length (`text_field`):
the erasure ledger and the pattern's row keep the whole text. An erasure's record has the
id `uuid5(OUTBOX_NS, "erasure:" + erasure_id)`, the same for every run of its saga.

`committed_at` is the store's clock, never the server's: ClickHouse's `now64(6)` or
Postgres's `clock_timestamp()`.

## The outbox

The outbox follows the memory authority, whatever table a removal touches:

| Memory authority | Outbox                                                                 |
| ---------------- | ---------------------------------------------------------------------- |
| ClickHouse       | `loom.governance_outbox`, a `MergeTree` by `(committed_at, record_id)` |
| Postgres         | Postgres `loom.governance_outbox`, keyed by `(org, record_id)`         |

The ClickHouse table is partitioned by day and takes no TTL, mutation or lightweight
delete, so rows leave only as whole day partitions; an org's deletion keeps its rows
(build N-1's excepted, see [rolling upgrades](#rolling-upgrades)).
Nothing reads or drops outbox rows yet. The default store (`''`) is on wherever originals
go to the document bucket or Postgres holds live memory, so those deployments write rows
from the upgrade on, with nothing set: one row per removal (one per page of ids), of
some 200 bytes plus a body of ids, usually under 1 KB. A deployment that serves ten
removals a second adds under a million rows, a few hundred MB before compression, a day.

`record_id`, `kind`, `effect` (`restrictive` for a removal), `filed_on` (`namespace`,
`org` or `deployment`), `change_id` (the request id), `actor` and the identity columns
`agent`, `user_id` and `session_id` sit beside `body`.

## Quorum writes

Inside `ch.quorum_writes()`:

- Each insert is a quorum insert: `insert_quorum = 'auto'`,
  `insert_quorum_parallel = 1` and `insert_quorum_timeout = 35000`, unless its caller set
  its own `insert_quorum`. The wait ends past Keeper's default session timeout, by when a
  replica that died without a clean shutdown has lost its active node. Parallel quorum
  inserts let two removals write one table at once.
- An insert refused with `TOO_FEW_LIVE_REPLICAS` (285), `UNKNOWN_STATUS_OF_INSERT` (319) or
  `TIMEOUT_EXCEEDED` (159) is retried once with `insert_quorum` set to the active replica
  count `system.replicas` reports, the same block under the same deduplication token. A
  second failure raises.
- A mutation sent with `mutations_sync = 2` that raises `UNFINISHED` (341) because some
  replicas are inactive answers as done: every active replica applied it, and the
  replicated log carries it to the inactive one when it returns. One warning per table a
  minute names the table and no replica. Any other `UNFINISHED` raises, and so does this
  one outside the scope.

## Three classes of delete path

Every path that deletes from a content table (the erasure census's `content_tables()`)
has an entry in `governance_journal.REMOVAL_PATHS`:

- **removal**: records before its first write, its kind is its path id. A removal that
  only calls another one names it in `through` and records nothing itself:
  `conversation.delete` opens a session erasure, `namespace.gc` erases idle bench
  namespaces through erasure requests, and `tracker.source.remove` removes each of its
  namespaces through `namespace.delete`.
- **replace**: a newer row serves in the removed row's place, so a restore keeps the
  version the recovery point held (a re-ingest, a move's source key, a consolidation's
  members).
- **housekeeping**: no reader is served the rows, or a recorded removal already reached
  them (purges, settled queues, retention sweeps, a cascade of a recorded removal).

A replace or housekeeping path runs inside `not_journalled(path)`, around its delete calls
or the worker pass that makes them, and an erasure saga's steps run inside
`journalled_by("erasure.request")`. `tests/unit/test_governance_removal_paths.py` finds
each function that deletes from a content table: through its own statements, the string
constants it names (its module's or imported ones, f-strings and tuples of table names
included), or a delete helper it calls with the table, as `redaction.delete_by_key`
takes one. A statement's `$n` or `{name:Type}` parameters say which store it runs on.
The test fails until the function's `DELETE_SITES` entry maps it to a path whose tables
hold every table it deletes from, and fails for a path that no `removal`,
`not_journalled` or `journalled_by` call names.

The scan does not follow a loop over a tuple of tables built at import, as the authority
migration's deletes are, so `tests/unit/test_authority_mover.py` and
`tests/unit/test_authority_copy.py` check the tables of the journal path each of them runs
inside: a scope's copy (`authority_mover.copy_scope`) runs on `authority.move` and a
namespace's removal from the pre-copy (`authority_copy._forget`) on `authority.copy_forget`,
the two paths naming exactly the tables they delete, `authority_copy.SCOPE_TABLES`, and an
org's removal from it (`authority_copy.forget_org`) on `org.delete`, whose tables are every
content table.

## Governance field changes

Every write of a governance table runs through `governance_journal.governed_write(table,
rows, write)`, which compares the stored row of each key with the row the write commits.
A column the committed row omits is compared as what the insert commits: its DEFAULT,
which the table's `TABLE_KEYS` entry names when it is not the type's empty value, and
which the Postgres heads commit as ClickHouse does. A new row reads any other column it
omits as its rule's default.
The inventory in `governance_fields.py` names every column of the 21 governance tables:
a **governed** field carries a rule that gives a change its effect, an **ordinary** one
the reason no access or retention reads it. `classify` returns the changed governed fields
by effect:

- a **restrictive** record (access or retention narrowed) is written before the write, as
  a removal's is, and the write runs as quorum writes. A refused record refuses the write
  with nothing changed;
- a **widening** record is written after the write returns, or in the transaction of the
  Postgres connection the caller passes, under a savepoint so that a refused insert does not
  abort that transaction. A widening record that fails, refused by the outbox or by the body
  bounds, leaves the change in place and is counted (`FAILED["widening_after_write"]`): the
  record it lacks is the audit event of a widening, which a restore never replays;
- a write that changes both writes both, and an ordinary change writes none.

Under the Postgres authority a caller whose Postgres write refuses text Postgres cannot
store (a NUL character or a lone surrogate, a 422) runs that refusal before
`governed_write`, so no restrictive record names a change that never commits. A write whose
record goes in the write's own transaction (`pg_conn`) needs no early refusal: the refusal
rolls the record back with the change. ClickHouse stores such text, so ClickHouse-only has
no such refusal.

One record covers one effect of one write in one filing place. Its body is always
`{"rows": [{"key": {...}, "fields": {...}}, ...]}`: one entry per changed row, naming the
row's key and each changed field, with the old and new value (a `presence` rule records only
whether the field is set), and a set difference only the members whose change has the
record's effect.
A body stays within the outbox's bounds by construction: a change too large for one body
is paged across records, each long member list in pages of its own, a row record carries a
long value (a person erasure's selection, say) as its SHA-256 and length, and so does a
field for an old or new value over `TEXT_RECORD_MAX` bytes of JSON or one that holds a
content key (`<part>_sha256`, `<part>_length`). Text with no UTF-8 form (a lone surrogate)
is written as its JSON escape, as a control character is. A rule files its record on the
row's namespace, its org or the deployment, and names the op or route that makes the change
again. The comparison of a new row is
against the columns' defaults, and records only what the row widens: a new private
namespace records nothing. A removed row records only what it restricts. A table whose
row itself grants or refuses (a legal hold, a revocation, an org admin, an invitation, a
source rule, a speaker suppression) has a rule for the row, which a created or removed
row records alone. A person erasure's keep-out entry carries its write-once columns and
the hashes of the documents it holds back (`added_sha256`) in its row record; a later
version of the entry without one of those hashes lets that document back, a widening of
that hash alone. A limit with no value is the unlimited end, and so is 0 where the limit
reads it as none (a namespace's cost caps and retention, a memories or documents quota);
a repository quota's 0 holds the org to no index, the tightest end. Two values a rule
cannot compare (a value of the wrong type, an override with no value in force to compare
with) record both effects, as does a value a `per_value` rule lists as `both` (a namespace's
`inherit` join policy, which its org's policy resolves). A value a `per_value` rule does not
list is a classification error: that field records nothing and the guard counts the value,
so the change that first writes a value of a governed field lists it with its effect. A
limit of several parts, a rate limit's capacity and rate, has each part's effect. A grant's
role counts only while the grant is live, an invitation's while it is open and a source
rule only for the rule kinds that exclude content: a field that stops counting restricts,
and one that starts widens. A runtime override is compared with the value in force without
it, which its route passes (`default`), so a first override or a clear records only what it
changes against that value.

Every write of a namespace's directory row, from an op, a route, a worker or a command,
goes through `server.auth.namespace_rows.write`, which writes the rows whole under either
authority inside `governed_write`. It sits beside `authz.identity_write` in the auth
package: a store module may import neither the auth package nor another plane's store, and
the identity, tracker and code planes, the sign-up paths and the CLI all write the row.

The stored rows are read at sequential consistency, from the Postgres head where one holds
the table, and only when a journal store is configured: without one nothing reads them and
nothing is recorded. A caller that holds the rows it just read passes them (`stored`), a
table whose Postgres head keys its rows otherwise passes the reader of its own head, and an
in-place update passes the columns it sets (`sets`) and the keys.

### Governed settings

A runtime override of a setting is ordinary unless `GOVERNED_SETTINGS` gives the setting a
rule, and the [reference](../reference/governance-journal.md#governed-fields) lists each
with its effect. Lowering `knowledge_source_permission_lag_max_seconds` restricts, since a
mirrored source's access lists are then trusted for less time after they were read, and
raising it widens. A rule may name a setting the catalog does not define yet:
`PENDING_SETTINGS` lists each such key with what adds it. The unit test fails for a governed
key in neither the catalog nor `PENDING_SETTINGS`, and for a listed key the catalog
defines, so the change that adds the setting takes its key out and its rule applies from
that change on.

## The guard

The ClickHouse client and the Postgres statement logger show every write to the guard,
which counts a write to a governance table outside `governed_write`, a removal from a
content table outside its removal path, and a field the inventory does not classify (one
missing from both lists, a write-once column changed in place, or a `per_value` field given
a value its rule does not list, which the entry names). It never refuses in
production, since a refused revocation would leave access open. It logs the first of each
at ERROR with the code site, request ID and a registered table name or `<unknown>`.
The `governance_journal_bypass` check in `ops.health` gives a platform admin the full
entries, including unclassified fields and values. The count is the answering process's own,
since it started: a bypass in a separate workers process or on another replica shows in
that process's answer alone. The integration suite fails when the server reports any, or
does not answer the check (`governance_bypass_none`), and the unit suite fails a
ClickHouse write site that runs outside `governed_write`
(`tests/unit/test_governance_write_sites.py`).

The two scopes are kept apart. A governance table is covered inside `governed_write` of
that table, inside `ungoverned`, and inside a removal path that names it
(`PathRule.governance`: an erasure, an org deletion and the erasure fence, whose writes
reach governance rows under their own record). A path over every content
table covers removals from the erasure census's tables and no governance write.

`ungoverned(reason)` writes governance rows with no record when the write changes no value:
a one-time step that copies rows between stores, a mirror of a Postgres head, the
deletion of revocations and invitations past their expiry. It covers governance tables
only: an instance import, which lands another instance's rows as its export held them,
runs inside both `ungoverned` and the `instance.import` housekeeping path.

The guard sees a removal by its statement (a delete, a truncate, a dropped partition) and
by the tombstone rows `TOMBSTONES` names: a document version stamped superseded. A
memory's tombstone or redaction is a version row that the memory write path writes for
several reasons (a delete or a redaction, and also a merge of duplicates, a resolved
conflict, a blacklist sweep, a decision's cascade), and its row does not say which, so the
guard leaves memory version rows out. Memory deletes and redactions record through
`removal()` on their paths (`memory.delete`, `memory.redact` and the others in
`REMOVAL_PATHS`).

The guard counts a tombstone row only on a table whose stamp only deletes write. The
other content tables that stamp `tombstoned_at`, `deleted` or `is_deleted` (the code index
tables, the conversation tables, the document side tables `document_anchors`,
`document_links`, `document_link_targets`, `document_open_marks` and `document_parses`,
memory's derived tables, tasks, coverage watches and knowledge mirrors) are left out as
memory version rows are: passes that remove nothing a reader is owed write the stamp too,
such as a code re-index or summary rebuild retiring a row it replaces, or a document mark
that closes or moves, and the row does not say which. Their removals record through
`removal()` on their paths, and the guard sees their deletes by statement.

## No journal store

`governance_journal_store` names the journal's store: `bucket` (needs
`document_object_store = s3`), `postgres` (needs the Postgres authority), or `''`, which
picks the bucket when originals go to S3, else Postgres under the Postgres authority,
else none. A store the deployment lacks stops the process at startup. With none, no
outbox row is written, and the write rule holds all the same: a removal's ClickHouse
writes are quorum writes.

## Erasure

The outbox holds no memory content, and is classified as such in the erasure census
(`NO_MEMORY_CONTENT` and `PG_NO_MEMORY_CONTENT`). An erasure leaves its rows: actor, user
and subject ids, an erasure's scope and a blacklist pattern stay plain in a row until the
row is journalled and sealed. Nothing journals, seals or drops outbox rows yet, and an
org's deletion keeps them, so an erased person's ids stay in the outbox with no bound.
Once rows are journalled, a row stays for at most the keep period (the longest backup
interval plus 7 days) after it, when its day leaves the outbox. The erasure saga's own
record goes to the outbox before the saga's first write.

## Rolling upgrades

The migrations add a table to each store; build N-1 never reads either
([rolling upgrades](rolling-upgrades.md)). A removal served by N-1 writes no record, so a
reader of the outbox counts on full coverage only once every server runs a build that
writes them (`machines.fleet_at` of `OUTBOX_MIGRATION`). N-1's org deletion lists the
ClickHouse tables with an `org` column and does not keep this one, so an org deletion N-1
runs deletes that org's outbox rows, the `org.delete` record N wrote among them. Nothing
reads the outbox yet, and a reader counts on its records only from that fleet check on,
when no N-1 runs: a record lost in the window is one more of the records N-1 never writes.

## Related

- [Storage layout](storage-layout.md)
- [Retention and erasure](../features/memory/retention-and-erasure.md)
- [Configuration](../reference/configuration.md)
