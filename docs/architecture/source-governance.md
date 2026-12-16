# Source governance

A namespace admin sets how long a source's documents live: its retention, in days after
each item's own time (a meeting's start, a document's last change). A change that deletes
stored documents is previewed, confirmed with the source's name, and waits one hour as a
pending change anyone with the admin role can cancel. Once it applies, the documents past
retention are deleted for good with the decisions mined only from them, and the source
never fetches them again.

This page covers the controls and change tables, the preview and its hash, the pending
change, the sync gate that keeps items out before a fetch, the governance pass, the
blocked sync state, the rolling-upgrade gate, both memory authorities and what removing a
source does. The documents a removal leaves and how they are purged is
[decision lineage](decision-lineage.md#purge); legal holds are
[legal holds](legal-holds.md).

## Tables

| Table                         | Key                                                                 | Holds                                                                                                                                                                 |
| ----------------------------- | ------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `knowledge_source_controls`   | `(org, namespace, source_name)`, RMT(version)                       | a served source's retention, its scope, the explicit scope the person sent, a recording source's `recording_links` switch, and the source id it was written for       |
| `knowledge_source_changes`    | `(org, namespace, source_name, change_id)`, RMT(version)            | each confirmed change: its cause, state (`pending`, `cancelled`, `applied`), when it applies, the values it sets and keeps, its counts by item type, who confirmed it |
| `knowledge_source_kept_items` | `(org, namespace, source_name, item_id)`, RMT(version), TTL 90 days | items a gdrive source fetched once, recognized as past retention and kept out, with their item time, so the next full listing does not fetch them again               |

The controls are their own tables and not fields of the source's `options_json`. Every
writer of a source row rewrites `options_json` whole, and a build a release behind would
write back a row without fields it does not know, dropping a retention the newer build
set. A table no older build reads cannot lose a value that way. All three tables are
retired with the source's other rows by the erasure step `knowledge_sources.retire`.

The governance pass keeps one row per governed source in `loom.code_index_state` under
the key `knowledge_source_governance:<source name>`: when the source was last governed,
its counts (`retention_pending`, `retention_unknown_time`), and the ids of changes whose
candidate records are not settled yet. The prefix is not `knowledge_source:`, so no sync
state read finds it.

## Retention and its scope

A source's retention reaches its items by scope. On `recording` every item is a meeting
transcript; on `gdrive` the default scope is `discussions` (Meet transcripts) and `all`
reaches every document; `notion` and `linear` hold no transcripts and take `all`, sent
explicitly. Slack sources take no retention in this build. Each item's time is its own:
a meeting's start, a page's or file's last change. A document with no item time is
never deleted by retention and is counted as `retention_unknown_time`.

The retention that deletes a source's documents first is answered as
`effective_retention`: the source's own (counted from item time), or its namespace's or
org's (counted from when Loom stored the copy).

Only a source whose copies live in the namespace takes retention (a shared-credential
source). A connected, crawl or worker source keeps its copies elsewhere: `set_retention`
and an add with `retention` refuse it with `BAD_CONFIG` (`not_governable`).

## Recording links

A recording source's controls row also holds its `recording_links` switch: whether a
citation of its transcripts carries the meeting's Zoom share link, kept with no
passcode. `knowledge.source.add` writes it with `recording_links` in the controls row it
writes before the source row, and `knowledge.source.update` changes it under the sources
lease, from the row as it is then and after every other refusal of the update, so a
refused update leaves it as it was; turning it on needs `confirm` equal to the source's
name (`CONFIRM_REQUIRED` with the number of transcripts otherwise), turning it off needs
nothing. Another kind refuses the field with `BAD_CONFIG`, and an update whose controls
row does not decode answers 409 `PRECONDITION_FAILED` with `reason`
`retention_unreadable`. Every discussion read checks the switch
(`discussion_hits.links_allowed`): search hits, `knowledge.get`, citation checks,
synthesized answers, `context.pack` and decision quotes serve a stored link only while a
live recording source of that name has a controls row of its own source id with the
switch on. No row, a row of another source id, a row that does not decode or a failed
read serves none. The source's sync turn then makes storage follow
([knowledge](../features/knowledge.md)).

## Preview, confirm and the pending hour

`knowledge.source.set_retention` is a partial update. A change that deletes nothing (a
longer retention, turning it off) is in force at once and answers `previous`. A change
that deletes stored documents takes three calls:

1. A dry run answers `would_delete`: documents by item type, the mined decisions deleted
   with them and those a person kept, the documents in scope with no item time, the held
   documents (admins), and a `preview_sha256`.
2. The confirm sends the source's name in `confirm` and the hash. Without the name it
   answers `CONFIRM_REQUIRED` with the counts in `detail.would_delete`. A hash that no
   longer matches answers `PRECONDITION_FAILED` (`preview_stale`) with fresh counts.
3. The change waits one hour as a pending change. `cancel_pending` with its id, sent
   alone, cancels it and answers `restored`, a sentence of what stays.

The hash covers the change's values and the addresses it deletes, as of a 5-minute
bucket. The confirm recomputes the plan for each bucket of the last hour and accepts the
one that matches, so a confirm a few minutes after the preview is answered as the person
saw it; one an hour later, or after documents changed, is refused with the new counts.
The hash is never stored.

While a retention change is pending, another change of that source answers
`PRECONDITION_FAILED` (`change_pending`, with the change). A cancel of a change that
already applied answers `change_applied`; an id the source does not hold answers
`RESOURCE_NOT_FOUND` with `detail.reason` `change_not_found`. A change row this build
cannot decode answers `change_unreadable` with `change_ids`; cancelling each id clears
it.

### Lease discipline

Every write of controls, changes and governance rows, and of the sync state's `blocked`
key, is made under the namespace's sources lease after a re-read, so a confirm and a
pass never write over each other. Plans and counts are read outside the lease. Inside
it, the confirm compares the state it planned against with a fresh read (controls,
changes, source id) and refuses with the current counts when it moved. Statements under
the lease are bounded: a confirm that deletes nothing takes at most 7, one that opens a
change at most 8 (10 when it also rewrites an unreadable controls row), a cancel 7.
Governance takes the source's turn lease first, then the sources lease, the same order a
sync turn takes them.

The change's candidate records (`document_removals`, one per document it deletes) are
written after the lease. The pass applies a change only once its hour has passed, and
deletes only documents still due on their head, so a candidate record the cancel left is
cancelled by the next pass's settle step.

## The sync gate

A sync turn of a served source, Slack's included, opens a gate before it lists: it reads
the controls and the acting change rows, and the namespace's held set. When either cannot
be read the turn lists nothing and the source shows `blocked` (below). A Slack source
takes no retention, so its gate keeps no item out; it still blocks the turn on unreadable
holds, and on a controls row this build cannot read, such as a retention a later build
set. With the gate open, each listed item
is checked right after its address and before any fetch:

- An item past the source's retention is kept out: never fetched, never written, none of
  the pass bound. The turn records its id in the sync state's `kept_out` by reason, at
  most 500 per reason and 2,000 in all; a full complete turn drops ids no longer listed.
- `recording` and `gdrive` describe an item's type only after the fetch (a Drive export
  may be a Meet transcript). A gdrive item under `discussions` is fetched once, recognized
  and not written, and recorded in `knowledge_source_kept_items` with its modified time.
  The next full listing reads those rows and skips an item whose time is unchanged; a
  changed time fetches it again.

The gate keeps a past-retention item out whether or not a legal hold covers it: a hold
keeps the copy already stored and defers only its removal, in the pass, which runs every
removal through the document funnel.

## The governance pass

The `knowledge_source_governance` worker (every 15 minutes, a pass of at most 10 minutes)
runs the sources leg first, then the release leg (what released legal holds let go). A
failed sources leg is noted on the pass and the release leg still runs. Four
deployment-wide reads (the active sources, the governance rows, the controls that can
delete, the due changes) decide which sources a pass takes, and why:

- work, every pass: a source with no governance row or one written for another source id,
  a due pending change, `unsettled` ids, removals the last visit left, or `blocked`
  reasons;
- a recheck: a source whose controls can delete, last governed 14 minutes ago or more;
- a recount: any other source, last governed 6 hours ago or more.

Work comes first, then rechecks, then recounts, each least recently governed first. A
source with none of these is not visited, and an idle namespace costs no statement.

For each source, under its turn lease:

1. Apply the due pending changes: the controls take the change's `next` values and the
   change becomes `applied`.
2. Remove the documents past retention, in pages of 500, at most 1,000 per source per
   pass, each decided on the document's head (`_still_due`) and removed through
   `document_removals.privacy_remove`. A held document is deferred, not removed. Every
   removal of one call shares one pass id.
3. Settle each of the row's `unsettled` ids: an applied change once the retention leg has
   finished (a short page, or no retention to apply) or once it is more than 8 days old;
   a cancelled change, or an id whose change row no longer reads, at once. Its candidate
   records are cancelled once, by the change id (a Zoom store check's by its check id),
   and the id leaves the row. A change still pending is left.
4. Write the counts, and clear or set `blocked`.

A source the pass cannot finish (its budget ran out) is first in the next pass. The
pass's public counts are `removed`, `deferred`, `candidates_cancelled`, `sources` and
`blocked`; the counters `loom.knowledge.governance.removed` and `.deferred` carry the
source kind and the cause ([telemetry](../features/observability/telemetry.md)).

### Released holds

A legal hold defers a removal; when the hold is released, the worker's release leg asks
the evaluator registered for the deferral's cause. The `("*", "retention")` evaluator
answers `remove` for a document still past its source's retention, `cancel` for one that
is not (retention shortened away, the source gone, the head changed), and `keep` when
the controls or the head cannot be read.

A hold's answers carry `conflicts.past_retention`: how many documents the hold keeps
that their source's retention would delete. The dashboard and the CLI warn with it
before a hold is placed.

### Audit rows and pass ids

Each document a pass removes or defers leaves one `knowledge.document.removed` or
`knowledge.document.deferred` audit row with the sha256 of its address
(`address_sha256`), its item time and type, the cause, the source's name and the pass id;
the purge worker's `knowledge.document.purged` row carries `address_sha256`,
`purge_cause` and the purge's own pass id. No row holds a title, an address or an
upstream id. The release leg's `knowledge.delete` row names its documents by their hashes
in `address_sha256s`, with reason `legal_hold_released` and its pass id, and so do a
source retirement's `knowledge.delete` row and a `knowledge.source.exclude` row
(`address_sha256s` for the addresses excluded, `released_sha256s` for those let back in).

The Events tab of the audit log draws the rows of one pass as one line, grouped by
namespace, event type and pass id, and for a removal or a deferral by cause too: one pass
id covers one `govern_source` call, whose retention, follow-the-store and rule legs each
remove, and one line names one cause. The client builds the groups from the rows it has
loaded and reads a pass back when it is expanded; nothing is stored for a group.

`audit.list` with `document` (an address, or a Drive or Slack link) matches the address's
forms against these hashes and the clear addresses of person deletes, moves and restores,
on the `(org, namespace, event_type)` prefix for ten event types; with `document_source`
and `document_day` it first reads the hashes of that source's `.removed` and `.deferred`
rows whose item time falls on the day, from the day's start less an hour, since no such
row is older than its meeting
([checking a document](../features/memory/retention-and-erasure.md#checking-whether-a-document-was-deleted)).
Both need a namespace admin.

## Blocked sources

A served source whose governed state cannot be read is `blocked`: its sync state's
`blocked` key lists the reasons, and `sync.status` reads `blocked` with the first reason
as `sync.reason`. Nothing is listed, fetched, written or deleted for it until the state
reads again.

| Reason                       | Cause                                                      | Remedy                                                               |
| ---------------------------- | ---------------------------------------------------------- | -------------------------------------------------------------------- |
| `retention_unreadable`       | the controls row, or an acting change row, does not decode | set the retention again, on or off, or cancel each unreadable change |
| `holds_unreadable`           | the namespace's legal holds could not be read              | check again (a sync request)                                         |
| `exclusion_rules_unreadable` | reserved for exclusion rules                               | —                                                                    |
| `suppression_unreadable`     | reserved for the words kept out after erasures             | —                                                                    |

A sync turn and a pass both write the reasons they checked and found, so a reason clears
at the first turn or pass that reads the state.

## In the dashboard

A namespace admin opens **Privacy and retention…** from a source's row menu, before
**Retire**, or from the source's details. On a source whose copies live elsewhere the
item stays in the menu, unavailable, and says that retention applies to a source whose
copies live in the namespace. The dialog reads the source with `knowledge.source.inspect`
as it opens and names it by its name. Its Retention section moves through these steps:

| Step        | What it shows                                                                                                                                                                                                                  | What it sends                                                                                                                                         |
| ----------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| loading     | a loading line, no field                                                                                                                                                                                                       | nothing                                                                                                                                               |
| load failed | the error and **Try again**                                                                                                                                                                                                    | the read again                                                                                                                                        |
| unreadable  | a warning that the values are defaults, not what was saved; **Delete automatically** as **On** and **Off** with neither picked, and on gdrive a scope with neither picked; **Save** stays off until one is                     | **On**: a dry run of the days (and scope) picked; **Off**: the turning-off step                                                                       |
| editing     | **Delete automatically**, the days inside the kind's sentence, **Applies to** on gdrive, the namespace's or org's retention when it deletes first; a pending change that does not decode adds **Cancel the unreadable change** | **Save**: a dry run of the fields that changed (notion and linear always name `all`); the unreadable change's dry run, then a `cancel_pending` per id |
| quiet       | the dry run deletes nothing now: "No meeting transcript is older than 30 days."                                                                                                                                                | **Save**: the change, with no confirm                                                                                                                 |
| confirming  | the counts of the dry run, never a clock time (the hour starts at the confirm), and "Type _name_ to confirm"; **Delete and save** stays off until the name is typed                                                            | the change with `confirm` and the dry run's hash; `preview_stale` previews again and says the documents changed                                       |
| turning off | what keeps the documents without retention, by kind                                                                                                                                                                            | `retention_days: 0`, with no dry run                                                                                                                  |
| waiting     | a retention change already pending, when it applies, **Stop the deletion** and **Keep it**                                                                                                                                     | `cancel_pending`, or nothing                                                                                                                          |

A recording source's dialog adds a Links section: turning **Recording links** on asks for
the source's name under the number of transcripts the server counted; turning them off
sends at once. The row of a served source with no retention and no pending deletion says
what keeps its documents ("No retention: kept while Drive has them"), as `loom sources
show` does, and Source details summarise the
retention, the pending deletions and what removals did to the decisions mined from the
source. The add form's **Delete automatically** sends `retention` with a shared
credential; an answer whose `ignored_args` names it says that the server can't apply
retention yet. Retiring a source without its documents says that its retention ends and
that its pending deletions are cancelled.

## Rolling upgrades and the fleet gate

Migration 254 adds the three tables. A build a release behind reads neither and never
rewrites them, so it cannot drop a retention set here, and it never fetches by them. So
that no such build syncs an item past a retention it does not read, every write of
source controls (`set_retention` that writes, an add with `retention` or
`recording_links`, an update of `recording_links`) answers `OVERLOADED` with
`retry_after_s` 30 until every live replica runs migration 254; a dry run is answered.
The governance worker runs on the leader only. The rule is
[rolling upgrades](rolling-upgrades.md) rule 334.

## Memory authorities

Under the Postgres memory authority document lifetimes are bounded by source retention
and namespace retention, never by table TTLs: governance removes through the document
funnel (`knowledge_heads` first), and the purge worker finishes. The three tables and the
governance rows stay in ClickHouse in both modes, placed with `knowledge_sources` for the
move to Postgres ([storage authority](storage-authority.md)).

## Removing a source

Retiring or deactivating a source, under the sources lease, writes its pending changes
`cancelled`, writes its controls back to the defaults (so a governance leg that is running
stops before its next batch), and resets its governance row, keeping the `unsettled` ids
and adding the changes just cancelled. A removal cancels those ids' candidate records
after the lease; what it could not finish, and the ids of sources retired with their
namespace or repository, the next governance pass settles while the namespace is active.
A source added again under the name reads none of it: every row names the source id it
was written for. Erasing the namespace deletes the three tables' rows once every sync
turn and governance visit of its sources has ended.

## Every action on every surface

| Action                                        | Op                                                        | MCP | Python SDK                                    | TypeScript SDK                                   | CLI                                                                 | Dashboard                                                                  |
| --------------------------------------------- | --------------------------------------------------------- | --- | --------------------------------------------- | ------------------------------------------------ | ------------------------------------------------------------------- | -------------------------------------------------------------------------- |
| Read retention, pending changes, counts       | `knowledge.source.list`, `knowledge.source.inspect`       | yes | `agent.client.knowledge.source_inspect`       | `loom.call("knowledge.source.inspect", …)`       | `loom sources show`; `loom knowledge source list`, `inspect`        | the source's row; Source details' **Privacy and retention**                |
| Preview, confirm, cancel                      | `knowledge.source.set_retention`                          | no  | `agent.client.knowledge.source_set_retention` | `loom.call("knowledge.source.set_retention", …)` | `loom sources retention`                                            | **Privacy and retention…**; the row's **Cancel**                           |
| Set retention when adding                     | `knowledge.source.add` `retention`                        | yes | `agent.client.knowledge.source_add`           | `loom.call("knowledge.source.add", …)`           | `loom knowledge source add --retention-days`, `--retention-scope`   | the add form's **Delete automatically**                                    |
| Turn recording links on or off                | `knowledge.source.add`, `update` `recording_links`        | yes | `agent.client.knowledge.source_update`        | `loom.call("knowledge.source.update", …)`        | `loom sources links`; `loom knowledge source add --recording-links` | the Zoom add form's **Recording links** switch; **Privacy and retention…** |
| Warn of documents a hold keeps past retention | `knowledge.legal_hold.place`, `get`, `list` (`conflicts`) | yes | `agent.client.knowledge.legal_hold_place`     | `loom.call("knowledge.legal_hold.place", …)`     | `loom holds`                                                        | the hold dialog and the hold page                                          |
| Recently deleted past retention               | `knowledge.list` `deleted_only` (`past_retention`)        | yes | `agent.client.knowledge.list`                 | `loom.call("knowledge.list", …)`                 | `loom docs deleted`                                                 | Recently deleted (Restore unavailable)                                     |
| Check whether a document was deleted          | `audit.list` `document` or `document_day`                 | yes | `agent.audit.list(document=…)`                | `loom.call("audit.list", …)`                     | `loom audit document`                                               | Audit log, **Check a document**                                            |

`set_retention` is not served on MCP: it deletes documents for good, and only a person
decides that, at a surface that shows the counts and asks for the source's name. An agent
reads the retention through `knowledge.source.inspect`.
