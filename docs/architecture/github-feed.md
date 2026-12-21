# Tracker feed

The tracker feed maintains a team's tracker record in the team's ClickHouse database,
from GitHub repositories and [Linear teams](#providers). Loom's serving processes read
that record through the existing [read-only tracker
source](../features/tracker/record-contract.md). The feed does not put issue bodies,
comments or pull requests in Loom's deployment tables.

## Ownership and credentials

An operator runs the feed as a bounded CLI job, scheduled by the team's job runner.
Before reading the registered endpoint or opening the record, the CLI checks its
actual deployment's storage authority and whether its cell holds the feed organization.
The external connection repeats that deployment gate; it never treats the record's
metadata as deployment authority. The job closes both clients and the deployment's
Postgres pool on exit.
Initialization creates feed tables and contract views in an empty, dedicated database;
it refuses existing objects. The operator then registers that database as a tracker
source with a separate read-only credential. Configuration and sync require that
registered endpoint and its repository allowlist. A separately supplied writer
credential can write only the team's feed database; the reader credential is never
upgraded or reused for writes.

The source credential of a GitHub repository is a sealed read-only fine-grained token,
or an [application key](#application-key) from which every run mints its own token.
Either is restricted to the configured repositories: Metadata, Issues and Pull requests,
all read-only. For Linear it is a shared read-only API key restricted to the configured
teams, sealed under its own purpose; a connected Linear account is not used, since its
credential is bound to one knowledge source and its owner. A sealed token's permissions
are operator-attested configuration: a successful GET, token prefix or
endpoint-permission header cannot certify absence of write grants.
An unidentified host token is not eligible for a read-only live probe. The token is
sealed with the existing secret-root mechanism in the team's
feed configuration table. `loom secrets reseal` cannot reach that table: each write of
the repository row seals the token again under the current root, so after a root-secret
rotation a feed's token opens without the previous root once a turn has written its row.
No token appears in arguments, output or contract views.
The CLI receives the database writer password through a named environment variable;
it does not persist that password. GitHub requests use GET, and one POST that mints an
installation token, on the fixed `https://api.github.com` origin. They refuse redirects,
construct paths from validated repository names and numeric ids, and never follow
response URLs.

### Application key

`configure` and `sync` take an application's id, the id of its installation and the
path of its private key file, each as a flag or an environment value. The CLI reads the
key file before it connects to anything. A missing value or a key file that is missing,
unreadable or empty therefore refuses the run with nothing read and nothing written.
Before the first read the run signs an RS256 assertion that lasts ten minutes and asks
the API for an installation token restricted to the configured repository.

What is stored: nothing. The key, the assertion and the token live in the job's memory
for one run and reach no record row, ClickHouse statement, log line, error message or
output. The record holds nothing about the application, and a repository configured
this way has an empty `token_enc`. The job keeps no state on its disk: the key file is
the operator's secret mount, read at each run.

The feed asks for no narrower permissions than the application has. A token whose
stated permissions hold anything but read, or that states none, is refused before any
read, so a mounted key that could mint a write token never runs.

A run that fails before its first read hides nothing: a key that cannot sign, a mint
the API refuses and a token that can write have observed nothing about the repository,
whose visibility then expires after its bounded interval as for any feed that stops.
After the first read, a failure hides the repository as any rejected scan does.

When the API answers 401 during a run, the token expired or was revoked. The run mints
one more token and publishes nothing from the refused token's observation: it observes
the repository again and scans the stream again from its stored cursor. If the mint or
the second observation fails, the refused token's observation still counts for hiding,
as for any rejected scan: a private observation hides a public record even when another
turn replaced it. Streams the run already published are not read again. A second 401
fails the run.

Given both a sealed token and the application values, a run uses the application key,
leaves the sealed token in the record unread and says so in one line. Configuring the
repository with the application values removes the sealed token. A Linear team given
the application values is refused before any request.

The team owns the copied record, its backup retention and erasure. To erase copied
content, the team stops its scheduled writer and removes the affected feed rows,
comments, issue documents (`feed_documents`), checkpoints and provider marker
(`feed_providers`) before restarting with an exclusion or removing the source
repository. Deleting a Loom namespace retires Loom's derived data and grants; it does
not delete the team's record. This is the same boundary as any registered tracker
database. The record-writer credential cannot address Loom's own database; copied
content is never written there. In the deployment's store the feed holds its lease and,
after each `sync`, one `loom.code_index_state` row per source with the provider, the
time and a result code. That row carries no repository, host, token or copied content.

## Record and progress

Raw items and comments are versioned in the team's database with the identity tuple,
process actor and imported source class. Contract views expose the latest item version,
contract UUIDs and effective visibility. Issue and pull-request comments are
kept separately and included in the corresponding item's searchable body. Unsupported
triage fields use the contract's typed defaults; edges are empty until evidence exists.
Contract `updated_at` is the latest persisted publication timestamp across the item
and its comments, so late imports and comment edits advance incremental tracker reads.
Publication versions use whole milliseconds to match tracker cursors. Under the record's
writer lease, each content batch receives the later of the record clock and one millisecond
beyond every persisted content version for its organization, across all repositories.
This ordering also covers namespaces that read multiple repositories through one cursor.
Repository control writes likewise advance beyond the persisted version for their exact
organization and repository, even when the receiving clock moves backward. Visibility
revocation, credential rotation and cursor checkpoints therefore replace the prior control
row rather than losing to its timestamp.
Raw upstream timestamps remain separate and drive API cursors. No model or embedding
call is required. Repository identities retain the registered allowlist's spelling,
including when the API returns different capitalization.

Owner, repository revision and publication watermark reads request
`select_sequential_consistency = 1`; the writer lease alone does not make a replica
current. Feed writers require SharedMergeTree storage or a single self-hosted server,
following the [read-your-writes guarantees](clickhouse.md#read-your-writes).
The setting alone does not cover acknowledged writes on self-hosted replicated tables.
Writer validation accepts only `ReplacingMergeTree` and `SharedReplacingMergeTree`
for every feed table in the connected record database. Replicated, distributed
and unrecognized table engines are refused before the job can publish.

Each GitHub repository has independent item, issue-comment and review-comment cursors; a
Linear team has item and comment windows ([Providers](#providers)). The [issues
endpoint](https://docs.github.com/en/rest/issues/issues#list-repository-issues) lists
issues and pull requests together; pull requests are hydrated through their numeric
endpoint. The [issue comments
endpoint](https://docs.github.com/en/rest/issues/comments#list-issue-comments-for-a-repository)
and [review comments
endpoint](https://docs.github.com/en/rest/pulls/comments#list-review-comments-in-a-repository)
have separate updated-time scans. Each uses ascending `updated_at`, bounded pages,
response bytes and request time. Cursor advancement follows acknowledged writes only,
through a complete timestamp boundary. Requests lower the saved timestamp by one second
because `since` is exclusive. A full page budget saves the earliest timestamp on its
final page; the next turn replays that boundary. The budget is 2 to 100 pages: a
preceding page permits progress while the final page retains an incomplete timestamp
boundary. If one timestamp fills the entire configured page budget, the job reports a
capacity error and keeps the checkpoint rather than skipping rows or claiming progress.
The operator can raise the bounded page budget for that repository. Replayed rows
replace the same identity. The API is a changing collection, not a snapshot; overlapping
scans reduce pagination races without claiming transactional upstream reads.

Every turn verifies repository identity and visibility before copying content. An
unavailable, moved or mismatched repository first hides that repository's contract rows
and then refuses the turn. Contract views also require a recent successful visibility
observation, expiring after a bounded interval if the scheduler stops. Each item and
comment publication stores the observation's privacy classification in the same row as
its content. Views use the most restrictive classification from the repository, item
and stored comments for `is_private`. A replica that learns new content before
repository metadata therefore cannot label a private publication public. No
classification enters the contract UUID: it follows the item's upstream id, else its
`source_id` ([Item ids](#item-ids)), so a change of visibility keeps it. The standard
tracker's existing predicate excludes those rows. Restricted namespaces retain their
live direct-grant check. Visibility is a polling observation, not an instant permission
mirror.
A validated identity mismatch or private observation can hide the current record even
when another turn changed its revision; this preserves current credentials and cursors.
Generic failures from an older credential retain the revision check. Stale public
observations cannot widen access.

When a repository becomes public, configuration or sync resets its existing stream
cursors before publishing public metadata. Bounded scans replay the items and comments
and stamp each with the public observation. An item remains restricted until its own
row and its stored comments have been replayed. Repeated scheduled turns continue a
backlog under the same page and timestamp-boundary limits. Deleted upstream rows cannot
be replayed; the team must erase those retained copies to clear their private
classification.

Incremental API lists do not report a hard deletion, a GitHub issue's transfer to another
repository or a Linear issue's move to another team. The team handles those erasures
explicitly; the feed does not claim deletion detection, beyond the Linear trash and
archive it sees in a scan ([Providers](#providers)). Configuration, sealed credentials and
cursors stay with the team's record, so CLI restarts depend on no local state; an
application key file is the operator's mount and is read at each run.
Initialization binds the record to one Loom deployment's database UUID; configuration and
sync refuse any other deployment. Concurrent jobs in that deployment use one publication
lease keyed by the record database UUID, independent of source aliases and repository
renames. Provider fetches happen outside that lease; initialization, configuration and
publication share it so concurrent first-time identity observations cannot bypass
serialization. An uncertain database write retains its claim through the bounded server
send window. Record erasure requires the team to stop all writers first.

## Item ids

An item row stores the provider's own id of the item as `upstream_id`: GitHub's
`node_id`, which a transfer to another repository and a change of visibility keep, and
the Linear issue's id, which a move to another team keeps. The item views derive the
contract UUID as `item_ids.item_id` over `upstream_id`, else `source_id`, so a
transferred or moved item's new row has the id of its old one and Loom's links to the
item hold. A row stored before its record held the column reads `''` there and keeps the
`source_id` form until a scan fetches the item again. The record's `edges` view is
empty, so no edge end needs another form.

## Providers

The record holds GitHub repositories and [Linear teams](../features/tracker/linear-feed.md)
under one engine: ownership, the writer lease, visibility expiry, publication versions and
the contract views are shared. A provider supplies its repository-name check, its
visibility observation, its streams and their scans, its secret purpose and its process
actor (`process:tracker-github-feed`, `process:tracker-linear-feed`).

The `feed_providers` table names each repository's provider. A repository without a row
is a GitHub one, which covers every repository configured before the table existed.
Schema version 2 marks a record that has the table ([Record version](#record-version)),
so a build that reads only version 1 refuses the record rather than misreading a Linear
row. Serving reads only the views and is unaffected. Configuration refuses a provider
other than the stored one before any provider request, and writes the marker before the
repository row under the writer lease. Sync reads the marker and has no provider choice.

A Linear team is stored as the repository `<workspace>/<TEAM>`, so `source_id`, the
tracker's repository filter and contract UUIDs need no change. Its `repository_id` and
each comment's `comment_id` are 64-bit folds of the Linear UUID through SHA-256, under
separate prefixes. They are compared only for equality; two ids collide with odds near
2^-64 per pair. Every Linear row is private, so the public-reset path never runs, and
configuration refuses a team listed in a standard namespace. The visibility check reads
the workspace URL key and the teams with the configured key in one request and passes
only for exactly one unarchived team whose workspace URL key matches ignoring case and
whose team key matches exactly. It sends the team key as the allowlist spells it, which
`configure` stored, whatever `--repo` spelling a turn is given.

Linear scans filter by team id and an inclusive `updatedAt` window and list newest first;
a scan whose stamps increase is refused rather than skipping rows. Each issue and comment
row must name the configured team; a row that names another team, or none, refuses the
turn and hides the team. Each stream's cursor is `{"since"}`, with `until` and `next`
added during a backfill. A complete scan moves `since` to its newest stamp. A spent page
budget sets `until` to the lowest stamp read, replayed inclusively on the next turn, and
keeps the first turn's newest stamp as `next`; the backfill continues downward until a
complete scan sets `since` to `next`. A budget filled by one stamp is a capacity error, as
for GitHub. Without a backfill the upper bound is a fixed far-future stamp, so the query
text and its variables' types never vary. Requests use POST on the fixed API origin,
refuse redirects and non-2xx answers, send ids only as variables and report failures by
error class, never by response text.

When a Linear scan sees a trashed issue, its publication also reads that issue's stored
comments that still carry text or an author back from the team's record and writes them
again without either, so the view stops serving them whether or not a comment scan sees
them again. Each turn rewrites at most `MAX_RETRACTED_COMMENTS` (10,000) of them; with
more left it keeps the items cursor, so the next turn repeats the scan and the read
skips the comments already rewritten. A comment archived on its own, or before its issue
was, is taken as deleted and written the same way; one archived with its issue keeps its
text.

## Issue documents

`feed_documents` holds one row per issue: `ReplacingMergeTree(version)` ordered by
`(org, repository, number)`, with no partition and no TTL. Beside the identity columns
and `version` it has `repository`, `number`, `item_id` (the stored
`<repository>#<number>`), `title`, `body`, `link`, `labels`, `state`, `created_at`,
`updated_at`, `content_sha256`, `comments_omitted`, `is_private`,
`visibility_checked_at` and `deleted`. A pull request has no row.

`document_row` builds a row from the issue row and the issue comments the record
already stores, with no request to the provider, and hands them to `compose_issue`, the
one issue composer every tracker uses. The text is five head lines (the number and
title, `Repository:` or `Team:`, the state with its labels, the author, the day it was
opened), the body, then every comment that still carries text under its author and time,
oldest first. A GitHub issue is numbered `#<number>`; a Linear issue takes its team key,
`<TEAM>-<number>`. The body and the comments pass through one Markdown hygiene outside
code: HTML comments are removed, and an image or `<img>` tag becomes its alt text, or
nothing when the alt is empty or `image`. Fenced and indented code and code spans keep
every byte, and so does all other text. A comment left with no text is not composed.
The tracker view's cut does not apply. The one bound is `DOCUMENT_MAX_BYTES`
(3,900,000) of cleaned text, under the 4,000,000 bytes one document may hold: past it
the composer keeps the head, the body and the most recent comments that fit, writes one
line that counts the earlier ones and stores the count in `comments_omitted`. An issue
keeps one address and is never split. `content_sha256` is the SHA-256 of the composed
text. An issue whose stored row holds no title, body or author was retracted upstream,
as a trashed Linear issue is: its row is `deleted = 1` with an empty body. Every row's
`labels` start with `repository:<repository>`, which a deleted row keeps, so a reader
that keeps only a row's first tags keeps it whatever the labels. The document worker's
`table` reader keeps a row's first 32 tags of at most 64 characters each, so a
repository whose `owner/name` passes 53 characters has no `repository:` tag in its
copies, and the worker's log counts the tag left out.

The composer also returns the issue's turns, for a reader that cites one comment: the
body is one turn, cited by the issue's link, and each comment the text holds is one
more, in code points of the text. Their map is the `chat` kind with `source_item_type`
`issue_thread` ([discussion contract](discussion-contract.md)).

A publication composes, under the same writer lease and before the stream's cursor, the
documents of the issues it wrote and of the issues whose comments it wrote. A turn cut
before the cursor replays the scan and composes them again. Rows are written in batches
of 500 issues. Each batch takes the later of the record clock and one millisecond
beyond every stored document of the organization as its version, so the versions of an
organization's documents only rise.

A batch reads its issue rows by key and then their conversation comments. `item_number`
is outside the sort key of `feed_comments`, so a filter on it does not narrow what a
`FINAL` read takes from disk. The batch therefore first reads the keys of those
comments, a read that names no body and takes the key columns of every conversation
comment of the repository. It then reads the rows by key in ascending order, 500 keys
in one statement whose filter is in `PREWHERE`. The bodies read are those of the
granules that can hold the keys: in each part whose key range covers a key, at most
one granule for each comment and one more for each statement after the first. Each
insert writes a part and an edited comment is a second version of its key in a later
part, so a record that is being synced holds several until they merge. A granule holds
at most 8,192 rows or about 10 MB of rows by the ClickHouse defaults. An issue whose
comments were written together reads one or two granules of each such part. An issue
whose comments are spread through a repository of few granules reads most of them, as
a batch of a rebuild does. With no comment on the batch's issues the key read is the
whole cost.

A row's `is_private` is the most restrictive of the turn's observation, the issue row
and its comments, and `visibility_checked_at` is the time of that observation. A turn
that observes the repository private also writes every document of the repository that
is still stored public again as private, inside the record, so each gets a later
version. `is_private` is outside the table's sort key, so a filter on it does not
narrow what a `FINAL` read takes from disk. The turn therefore first reads the keys of
the public documents, a read that names no body, and then writes those keys again, 500
in one statement that reads the bodies of the granules holding them. With no public
document left, which is every turn of a Linear team, the key read is the whole cost
and nothing is written. After a repository becomes public, the replay of its streams
composes each issue again. A document stays private until a publication composes it
from an issue row and comments that all carry a public observation: only a
publication, which composes under its turn's observation the documents of the issues
it wrote and of the issues whose comments it wrote, makes a document public.

The definer view `documents` serves `item_id`, `repository`, `title`, `body`, `link`,
`tags` (`repository:<repository>`, the labels, then `state:<state>`),
`created_at`, `updated_at`, `changed_at` (the
row's `version`, the key a reader lists by), `content_sha256`, `is_private` (the more
restrictive of the row's and the repository's), `deleted` and `fresh_until` (the
repository's `visible_until`). It does not filter on visibility: a hidden or expired
repository keeps its rows and a `fresh_until` in the past, which a reader takes for a
stale table. The tracker views are unchanged.

`loom tracker-feed documents --rebuild` composes every row again, one batch of 500
issues under each lease. The last issue number written is kept under the `documents`
key of the repository's `cursors`, beside the stream cursors, and leaves the row with
the last batch. A cut rebuild resumes after that number and repeats at most the batch
whose cursor was not written; a repeated document replaces itself. A rebuild makes no
request: it takes the repository's stored privacy and the time of its last
observation.

A rebuild observes nothing, so it publishes nothing. Each batch of a repository
stored public reads which of its issues have a document stored private and writes
those documents private again, whatever the issue rows and the comments carry. The
read filters on the sort key in `PREWHERE` for the batch's numbers and names no body.
A batch of a repository stored private, which is every batch of a Linear team, writes
every document private and makes no such read. An issue row keeps the classification
of the turn that wrote it, so a row stored while the repository was public still says
public after the repository was private; the mark of the private turn is on the
document, and a rebuild keeps it. An issue that has no document yet takes the
classification of its stored rows and of the repository.

A private-to-public reset clears the stream cursors and keeps the rebuild cursor, so a
rebuild that waits or was cut still finishes, including for an issue the replay does
not return, and in the turn that first observes the repository public. The rebuild
runs before the replay has returned most issues. Their documents take the text the
current lists leave and stay private until the replay returns the issue or one of its
conversation comments and that publication composes the document again. The result is
public once the issue row and every stored comment carry a public classification. A
document stays private when the replay returns neither its issue nor any of its
comments.

A `sync` whose repository row holds a rebuild cursor after its streams goes on with
that rebuild, batch by batch under the same lease. It starts no batch once the turn's
120 seconds have passed and leaves the cursor for the next turn, so a turn runs at
most one batch past its limit. A turn resumes a rebuild and never begins one: with no
cursor in the row it composes only the issues it changed.

A batch writes its cursor into the repository row it read under the lease and keeps
that row's revision. The revision guards the credential, the visibility and the stream
cursors, none of which a rebuild changes, so a publication fetched before a batch is
not refused after it; the publication writes the row it reads under the lease and so
keeps the rebuild cursor. The lease itself is taken without waiting: a publication
that arrives while a batch holds it, for any repository of the record, fails with
`FenceUnavailableError` before it writes, keeps its stream cursor and repeats its scan
at the next turn, and a batch that arrives during a publication cuts the rebuild the
same way. A refused turn does not renew `visible_until`. A rebuild holds the lease for
most of its run, so a repository whose turns are all refused for the visibility
interval of 15 minutes is hidden until its next turn succeeds. The operator bounds
this by rebuilding one repository at a time (`--repo`).

### Ignore lists

`feed_filters` holds the record's three ignore lists, one row per value:
`ReplacingMergeTree(version)` ordered by `(org, kind, value)`, with no partition and
no TTL. Beside the identity columns and `version` it has `kind` (`label`, `login` or
`comment_login`),
`value` and `deleted`. A value taken off its list is written again with `deleted = 1`
under a later version, so the last write of a key decides. The lists hold at most
`MAX_FILTERS` (1,000) values together, which one read takes.

`document_row` applies the lists. An issue that carries a listed label, or whose
stored author is a listed login, is composed as a retracted issue is: `deleted = 1`
with an empty title and body and no label of the issue, only `repository:<repository>`.
A comment whose stored author is a listed login or a listed comment login is left out
of the text before the size bound is applied, so the count of comments left out for
size does not include it and the hash is that of the text without it. A comment login
keeps the issues its owner opened, which a login does not, so an automation account's
status comments leave the text while its reports stay. A value matches whole and in its
stored case. The row's `is_private` still takes the classification of every stored
comment. The issue rows, the comment rows and the tracker views are not read through
the lists and keep everything.

`loom tracker-feed ignore` changes the lists under the record's writer lease. It
compares the request with the stored lists and writes only the values that change, so
a repeated command writes nothing. A change first writes every repository row of the
organization again with its `documents` cursor at 0 and its revision kept, as a
rebuild batch keeps it, and then writes the list rows. A run cut between the two
leaves the lists as they were, so its repeat is a change again and sets every cursor.
The command writes no document.

Every publication and every rebuild batch reads the lists under its lease, before it
composes. A change therefore reaches every document: a rebuild that was running reads
the cursor at 0 at its next batch and goes back over the rows it composed before the
change, and with no rebuild running the cursor waits for the repository's next `sync`
or `documents --rebuild`. A document a turn composes between the change and the
rebuild is already composed under the changed lists.

The list read filters on `org` in `PREWHERE` and takes `kind`, `value` and `deleted`
of the organization's rows. The report counts, for each value, the stored issues that
carry the label or that the login wrote: two reads of `feed_issues` under `FINAL` with
`org` in `PREWHERE`, which take the key columns and `labels` or `author` of every
issue of the organization and no title or body. For each comment login it counts, as
`comments_hidden`, the stored issue comments the login wrote: a read of
`feed_comments` under `FINAL` with `org` and the conversation flag in `PREWHERE`,
limited to the numbers of the organization's issues, which takes the key columns and
`author` of every conversation comment and no body.

The record is the team's. `feed_documents` and `feed_filters` are outside Loom's
stores, erasure and census, and the team erases them with the rest of the record. A
reader of the `documents` view takes a row the lists mark deleted for a document that
is gone, because the team's row says so.

## Record version

The owner row carries the record's schema version. Version 2 marks a record that has
`feed_providers`. Version 3 marks a record that may hold a repository with no sealed
token, which an [application key](#application-key) syncs. Version 4 marks a record
that has `feed_documents` and the `documents` view. Version 5 marks a record that has
`feed_filters`. Version 6 marks a record whose documents are composed by the issue
composer and whose ignore lists may hold comment logins. Version 7 marks a record whose
item tables hold `upstream_id` and whose item views derive ids from it. A build reads
every version from 1 to its own and refuses a record ahead of it.

Rerunning `init` upgrades an older record: it creates every missing table and view,
adds `upstream_id` to the item tables, replaces the item views, and then writes the
owner row of the current version, 7. The writer therefore needs `ALTER ADD COLUMN` and
`DROP VIEW` on the record, which `CREATE OR REPLACE VIEW` asks for. A build that reads
only version 6 or earlier refuses a writer that holds either grant, so the grants follow
the upgrade of every scheduled feed job and precede the rerun of `init`. An upgrade from
a version below 6 first writes every repository row of the organization again with its
`documents` cursor at 0, so the next `sync` of each repository composes its documents
again with the head lines, the hygiene and the repository tag. A cut upgrade therefore
leaves the older marker and the next `init` repeats it. Configuration writes a
repository with no sealed token only into a record of version 3 or later, a
publication composes documents only in a record of version 4 or later, the composer
reads the ignore lists only in a record of version 5 or later, comment logins only in a
record of version 6 or later, and a publication writes `upstream_id` only in a record of
version 7.

A feed job one version behind refuses a newer record at its first read, before any
request and any write. It therefore never takes a repository with no sealed token for
one whose token was revoked, which it would hide, never publishes an issue without
its document, never composes a document without the ignore lists, and never composes
one in the earlier text beside documents of the current text. Its
repositories' visibility expires after the bounded interval until the job runs the
current build, so every scheduled feed job is upgraded before `init` is rerun. An
older record keeps working under the current build: a version-2 record with sealed
tokens, a version-3 record without documents, and a version-4 record whose documents
hold every issue and whose `ignore` command is refused until `init` is rerun, a
version-5 record whose `ignore` command refuses a comment login with `record predates
comment ignore lists; rerun init`, and a version-6 record whose items are published
without `upstream_id`, their ids in the earlier `source_id` form, until `init` is
rerun.

## Validation and rollout

Fakes cover pagination ties, partial responses, rate limits, retries, visibility changes,
redirects and credential redaction. A scripted API and a key generated in the test cover
the token mint, a token that can write, a missing key file and a token refused in the
middle of a scan. A private ClickHouse verifies the contract, current
views, replay, interrupted cursor publication, the issue documents as a reader's
credential reads them, the upgrade of a version-4 record with the ignore lists
applied by the next turn, and a comment login that hides an issue's comments and
keeps the issue. A read-only token, when available,
checks a bounded public-repository slice; a write-capable CLI token is never substituted.
The feed adds no Loom wire operation or automatic worker. Existing deployments and
registered trackers are unchanged until an operator initializes and schedules a feed.

## Source entry points

- [CLI](../../server/cli/tracker_feed.py): `register_tracker_feed` and `_run` select the
  owned record and its separate writer credential; `_validate_writer` checks grants
  and supported table engines; `_application` reads the application values and the key
  file; `_report` records how a `sync` ended on its source's state row, which
  `tracker.source.list` answers as `feed`.
- [Feed application](../../server/tracker/app/github_feed.py): `initialize`, `configure`,
  `sync` and `_publish` enforce ownership, stamp publication privacy and fence writes;
  `_scan` observes and scans one stream and mints the run's one further token;
  `_compose` writes the documents of changed issues, `documents` reports and
  rebuilds them, and `ignore` changes and reports the ignore lists.
- [Record store](../../server/tracker/store/github_feed.py): `statements` defines the
  contract views and `document_view` the `documents` view; `repository`,
  `put_repository` and `put_items` read publication state consistently;
  `document_sources`, `put_documents`, `mark_documents_private` and
  `private_documents` read and write the issue documents; `filters`, `put_filters`,
  `hidden_counts` and `hidden_comment_counts` read and write the ignore lists.
- [API client](../../server/clients/github_feed.py): `pages` bounds upstream scans and
  `installation_token` mints a repository's token and refuses one that can write;
  [domain rules](../../server/tracker/domain/github_feed.py) validate identities,
  choose replay boundaries through `next_cursor` and compose a document through
  `document_row`, over the [issue composer](../../server/knowledge/domain/kinds/issues.py)
  `compose_issue`.
- [Linear provider](../../server/tracker/app/linear_feed.py): `observe` and `fetch`, over
  the [Linear client](../../server/clients/linear_feed.py) and the
  [Linear domain rules](../../server/tracker/domain/linear_feed.py), whose `next_window`
  chooses each stream's window.

## Invariants

- Copied content stays in the team's registered record, with team-owned erasure.
- Repository identity, visibility and revision checks precede content publication;
  control reads include acknowledged record writes on the supported storage topology.
- Content and its privacy classification share one raw row version. Contract privacy
  includes every stored component's classification, even when tables lag
  independently. A contract UUID follows the item's upstream id, else its `source_id`,
  and no classification.
- A private-to-public transition resets stream cursors before public publication, so retries
  replay retained content without dropping its private classification prematurely.
- The record-wide writer lease covers publication and checkpoint writes. An uncertain
  send retains its claim until it settles; a cursor advances only after acknowledged writes.
- A repository keeps the provider its marker names; the marker lands before the
  repository's configuration, and a version-1 record holds only GitHub repositories.
- An application key, its assertion and the token it mints are never stored or logged.
  A token that can write reads nothing, and a repository with no sealed token exists
  only in a record of version 3 or later, which a build that reads only version 2
  refuses.
- Whole-millisecond content versions increase across every repository in the record,
  so combined item/comment bodies remain visible to existing tracker cursors.
- An issue is one document at one address, composed only from stored rows. Its privacy
  is the most restrictive of the repository, the issue and its comments, and a private
  observation gives every document of the repository still stored public a later
  version. A rebuild writes a document stored private as private: only a publication
  under a public observation, of the issue or of one of its conversation comments,
  makes a document public.
- The ignore lists reach the documents only: the issue rows, the comment rows and the
  tracker views keep everything. A list change and every composition share the writer
  lease, and the change sets every rebuild cursor before it writes the lists, so no
  document composed under the earlier lists outlasts the rebuild.
- The marker of a record version follows the tables and views that version needs.
