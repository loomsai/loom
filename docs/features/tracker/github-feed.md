# Maintain a GitHub tracker record

`loom tracker-feed` copies repository issues, pull requests, issue comments and inline
review comments into a team's dedicated ClickHouse database. Loom reads the resulting
views through a [read-only tracker source](record-contract.md). The team owns the copied
content, backups and erasure. The job makes no model or embedding calls.

## Prepare the record

Use an empty database with a stable database UUID, separate from the Loom deployment
database. Give a dedicated writer permission to create tables and views, to replace its
views, to add columns to its tables, and to read and insert rows in that database. Keep
its credentials separate from the tracker reader.

```sql
CREATE DATABASE team_feed;
CREATE USER feed_writer IDENTIFIED BY '…';
GRANT CREATE TABLE, CREATE VIEW, DROP VIEW, ALTER ADD COLUMN, SELECT, INSERT
  ON team_feed.* TO feed_writer;
GRANT SELECT ON system.columns TO feed_writer;
GRANT SELECT ON system.databases TO feed_writer;
GRANT SELECT ON system.tables TO feed_writer;
CREATE USER feed_reader IDENTIFIED BY '…' SETTINGS readonly = 2;
GRANT SELECT ON system.columns TO feed_reader;
```

Supply the writer password as `LOOM_TRACKER_FEED_WRITER_PASSWORD` through the scheduler's
secret facility. Run the CLI with the same Loom deployment configuration used by the
serving process, including its ClickHouse connection and secret root.
`--org` names the organization the record belongs to; a deployment whose tracker sources
are all in one organization may leave it out. The CLI verifies direct
writer grants before use and refuses roles, grant options and authority outside this
database, apart from those three system metadata tables.

```bash
loom tracker-feed init --org acme --host record.example --database team_feed \
  --writer-user feed_writer
```

Initialization creates `github_issues`, `github_prs`, `edges` and
[`documents`](#issue-documents) as definer views. Grant the reader access only to those
views:

```sql
GRANT SELECT ON team_feed.github_issues TO feed_reader;
GRANT SELECT ON team_feed.github_prs TO feed_reader;
GRANT SELECT ON team_feed.edges TO feed_reader;
GRANT SELECT ON team_feed.documents TO feed_reader;
```

[Register the tracker source](record-contract.md#adding-a-tracker-source) in views mode
using `feed_reader`. Include each repository in the source's namespace allowlist and
use restricted namespaces for private records. Register it in the same organization:
`configure`, `sync`, `documents` and `ignore` take a source of that organization by its
name. Source registration keeps its existing host, credential and
contract checks. HTTP and private addresses require the development private-host
setting; production connections use HTTPS.

## Configure and schedule a repository

The feed reads a repository with one of two credentials: an application key, from which
every run mints its own token, or a sealed read-only token. Copied repository identities
keep the spelling in the registered source's allowlist, so namespace filters match even
if API capitalization differs.

### With an application key

Create a GitHub App whose repository permissions are Metadata, Issues and Pull requests,
all read-only, and install it on the repository's owner. Mount its private key as a file
through the scheduler's secret facility, then configure one allowlisted repository and
schedule `sync` with the same three values:

```bash
loom tracker-feed configure --org acme --source widgets --repo acme/widgets \
  --writer-user feed_writer --max-pages 5 \
  --app-id 123456 --installation-id 7654321 --app-key-file /run/secrets/feed-app.pem
loom tracker-feed sync --org acme --source widgets --repo acme/widgets \
  --writer-user feed_writer \
  --app-id 123456 --installation-id 7654321 --app-key-file /run/secrets/feed-app.pem
```

`--app-id` is the application's id or client id and `--installation-id` the id of its
installation on the owner. Each value can come from its variable instead:
`LOOM_TRACKER_FEED_APP_ID`, `LOOM_TRACKER_FEED_INSTALLATION_ID` and
`LOOM_TRACKER_FEED_APP_KEY_FILE`. A flag wins over its variable.

At each run the job reads the key file, signs an assertion that lasts ten minutes and
asks for an [installation token](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-a-github-app-installation)
restricted to the configured repository. That token expires after one hour and a run
lasts at most 120 seconds, so nothing refreshes a token between runs. The key and the
token stay in the job's memory: neither is written to the record, to ClickHouse or to a
log. The record stores nothing about the application, and the repository's row holds no
sealed token.

- A token whose permissions include anything but read, or that states no permissions,
  is refused before any read. Remove the write permission from the application.
- A missing value among the three, or a key file that is missing, unreadable or empty,
  refuses the run before it connects to anything. Such a run hides nothing: the
  repository's rows stay visible until their visibility observation expires, as for
  any feed that stops.
- When GitHub refuses the token during a run, the run mints one more token and scans
  the interrupted stream again from its stored cursor. A second refusal fails the run.
- Given the three values, a run ignores a token sealed for the repository and says so in
  one line on standard error. Run `configure` with the three values to remove the
  sealed token. `configure` given a token as well, by `--read-only-token`, `--token-env`
  or a set token variable, seals none and names the variable it did not read in one
  line on standard error.
- A repository with no sealed token needs a record of schema version 3 or later. Run
  the same `init` command again to upgrade an older record, after every scheduled feed
  job runs a build that reads the current version, 7: an older job refuses the upgraded
  record.
- The three values apply to GitHub repositories. A [Linear team](linear-feed.md) given
  them is refused.

### With a sealed token

Create a read-only fine-grained token restricted to the repositories being copied. It
needs Metadata, Issues and Pull requests read permissions. `--read-only-token` is the
operator's permission attestation; the CLI cannot certify the absence of write grants
from a successful request or token prefix.

Supply that token as `LOOM_TRACKER_FEED_GITHUB_TOKEN` through the secret facility, then
configure one allowlisted repository:

```bash
loom tracker-feed configure --org acme --source widgets --repo acme/widgets \
  --writer-user feed_writer --read-only-token --max-pages 5
loom tracker-feed sync --org acme --source widgets --repo acme/widgets \
  --writer-user feed_writer
```

Configuration seals the token in the team's feed database. Sync needs the writer
password and deployment secret root; it does not need the token environment variable.
Use `--writer-password-env` or `--token-env` to select another credential variable.
During a root-secret rotation, successful metadata writes reseal credentials opened by
`LOOM_JWT_SECRET_PREVIOUS`. Complete a successful turn before retiring the previous root.

### Schedule

Schedule `sync` every five minutes or more frequently. Visibility observations expire
after 15 minutes, hiding the repository if checks stop succeeding. Each job has a
120-second limit and reads at most `--max-pages` pages per stream, with 100 items per
page and a budget of 2 to 100 pages. The final page's timestamp boundary is replayed;
the minimum leaves a preceding page from which to make progress.
A capacity error leaves the cursor unchanged; raise
the bounded page budget or shorten the repository's backlog before retrying. Counts
on standard output report processed rows, including replayed rows.

## Item ids

An item's `id` follows GitHub's node id (`node_id`), which a transfer to another
repository and a change of visibility keep, so the item keeps its id and Loom's links to
it ([item ids](record-contract.md#item-ids)). The item tables hold the node id as
`upstream_id`. A row written before the record held that column reads `''` there, and its
id follows its `source_id` until `sync` fetches the item again.

Item ids need a record of schema version 7. Once every scheduled feed job runs the
current build, grant the writer `DROP VIEW` and `ALTER ADD COLUMN` as above and run the
same `init` command once: it adds `upstream_id` to the item tables and replaces the item
views. A feed job of an earlier build refuses a writer that holds either grant, as it
refuses the upgraded record. Until `init` runs, `sync` writes items without the node id,
and their ids follow `source_id` in the older form.

## Visibility and erasure

Every stream verifies the repository's immutable identity and current visibility.
Failed checks hide its views. Each item and comment keeps the observation's privacy
classification with its content. The views use the most restrictive classification
from the repository, item and stored comments, including when those tables reach a
replica at different times. This is a polling observation with a bounded expiry,
rather than an instant permission mirror. Normal tracker privacy and direct grant
checks still apply.

When a repository becomes public, configuration or sync resets its stream cursors and
scheduled turns replay all streams within the same page budget. An item becomes public
after its row and stored comments have been refreshed under public observations.
Deleted upstream rows require erasure of the retained copies; replay cannot refresh them.

Bodies include up to 32,768 item characters and the 64 most recently updated comments,
with up to 2,048 characters per comment. Review requests and test evidence remain
unknown when the source does not provide that evidence.
The views' `updated_at` tracks item and comment publication in the record, so a comment
imported after its item remains visible to incremental tracker reads.

## Issue documents

The tracker views serve a cut of each issue: enough to answer which issue is like
another. The record also holds every issue whole. `feed_documents` has one row per
issue, and the `documents` view serves it:

| Column                        | Holds                                                                                             |
| ----------------------------- | ------------------------------------------------------------------------------------------------- |
| `item_id`                     | `<repository>#<number>`, the issue's one address                                                  |
| `repository`, `title`, `link` | the repository as the allowlist spells it, the title, the issue's page                            |
| `body`                        | five head lines, the whole body, then every comment under its author and time, oldest first       |
| `tags`                        | `repository:<repository>`, the labels, then `state:open` or `state:closed`                        |
| `created_at`, `updated_at`    | the issue's creation, and the latest change to it or to a comment                                 |
| `changed_at`                  | when the row was last written in the record; a reader lists by it                                 |
| `content_sha256`              | the SHA-256 of `body`; it changes when the text does and not otherwise                            |
| `is_private`                  | 1 when the repository, the issue or one of its comments was observed private                      |
| `deleted`                     | 1 for an issue retracted upstream or [ignored](#ignored-labels-and-logins), whose `body` is empty |
| `fresh_until`                 | the repository's visibility expiry; after it, the rows are stale                                  |

`repository:<repository>` comes first in `tags`, so an issue's labels cannot push it
past the 32 tags the document worker's `table` reader keeps of a row. That reader also
leaves out a tag over 64 characters, so a repository whose `owner/name` passes 53
characters has no `repository:` tag in its copies.

`sync` composes the documents of the issues it changed in the same run: the issues it
wrote and the issues whose comments it wrote. It makes no further request, because the
text comes from the rows the record already holds. A pull request is not a document. A
repository with no issue has no row.

Loom's issue composer writes the text: five head lines, then the body, then each
comment:

```text
#12 Crash on start
Repository: acme/widgets
State: closed (completed) · Labels: bug, ui
Author: octo
Opened: 2025-01-02

It crashes when the cache is empty.

release-bot commented at 2025-01-03T09:00:00Z:
Fixed in the next build.
```

A Linear team's issue is headed by its key and its team (`ENG-12 …`, `Team: acme/ENG`).
Outside fenced code, indented code and inline code spans, the composer removes what a
reader of the rendered issue never sees: HTML comments, such as an issue template's
prompts, and images and `<img>` tags, each replaced by its alt text unless that is
empty or `image`. A line emptied by a removal is dropped. Every other character is kept
as stored. A comment left with no text, such as a template that nobody filled in, is
left out.

The only bound is the size of one document. The head lines and the body are always kept
whole. When the text would pass 3,900,000 bytes, the earliest comments are left out,
one line before the comments says how many, and the row's `comments_omitted` holds
that count. An issue is never split over several documents.

A run that observes the repository private writes every document of that repository
that is still stored public again as private, with the time of the observation, so
`changed_at` moves for each. With none left it reads the documents' keys, no body, and
writes nothing. A hidden repository keeps its rows; their `fresh_until` is in the past.
When the repository is public again, a document stays private until a `sync` reads its
issue or one of its comments again. A rebuild writes a private document as private,
since it reads nothing from the provider.

`documents` reports on the rows and composes them again:

```bash
loom tracker-feed documents --org acme --source widgets --writer-user feed_writer
loom tracker-feed documents --org acme --source widgets --repo acme/widgets \
  --writer-user feed_writer --rebuild
```

The output names, for each configured repository of the source, the number of documents
that are not deleted and the rebuild cursor, with the record's schema version. Without
`--repo` it covers every configured repository in the source's allowlist. `--rebuild`
composes every document again from the stored rows, 500 issues at a time, and keeps
the last issue number it wrote as a cursor in the repository's row. A rebuild that is
cut resumes after that number on the next `--rebuild`. It repeats at most the last
batch, and a repeated document replaces itself. A finished rebuild removes the cursor.
A `sync` of a repository whose row holds a rebuild cursor also goes on with that
rebuild after its streams: it starts no batch after its 120-second limit and leaves
the rest to the next turn.

A rebuild and `sync` share the record's one writer lease, which a job takes without
waiting. A `sync` that fetched before a rebuild batch publishes after it. A `sync`
that publishes while a batch holds the lease is refused with `FenceUnavailableError`,
for any repository of the record: it writes nothing, keeps its cursor and repeats the
scan at its next turn. A rebuild that meets a publication is refused the same way and
resumes from its cursor on the next `--rebuild` or the repository's next `sync`. A
`sync` refused at a publication does not renew the repository's visibility, so a
repository whose every turn is refused for 15 minutes is hidden until its next turn
succeeds. A `sync` refused while it goes on with a rebuild has already published its
streams and renewed the visibility; the turn fails and the next one resumes. A rebuild
holds the lease for most of its run. On a large record, rebuild one repository at a
time with `--repo`, and check between rebuilds that `sync` succeeds.

The documents need a record of schema version 4 or later. Run the same `init` command
again to upgrade an older record, after every scheduled feed job runs a build that
reads the current version, and grant the reader the `documents` view. Until then
`sync` keeps writing the tracker rows and composes no document. An upgrade to version 6
sets every repository's rebuild cursor to its first issue, so each repository's next
`sync` composes its documents again with the head lines, the hygiene and the
`repository:` tag.

### Ignored labels and logins

Issues opened by automation, and issues under labels such as spam or duplicates, are
noise in a document search. `ignore` keeps three lists in the record, of labels, of
logins and of comment logins, and the documents leave out what they name:

```bash
loom tracker-feed ignore --org acme --source widgets --writer-user feed_writer \
  --label spam --label duplicate --login release-bot --comment-login ci-bot
loom tracker-feed ignore --org acme --source widgets --writer-user feed_writer \
  --remove-label duplicate
loom tracker-feed ignore --org acme --source widgets --writer-user feed_writer
```

- An issue that carries an ignored label, or whose author is an ignored login, is
  written with `deleted = 1`, an empty `title` and `body` and no label of the issue,
  only `repository:<repository>`. A reader takes it for a document that is gone.
- A comment by an ignored login is left out of the text of every other issue, so the
  document's `content_sha256` changes. The line that counts comments left out for size
  does not count it.
- A comment login drops comments only: its comments are left out as a login's are, and
  the issues it opened keep their documents. Use it for a bot that comments on issues
  people open and also opens issues worth reading.
- `--label`, `--login` and `--comment-login` put a value on its list, and
  `--remove-label`, `--remove-login` and `--remove-comment-login` take one off. Each
  flag repeats. A value matches a stored label or login whole and in the same case, and
  holds 1 to 256 characters. The three lists hold at most 1,000 values together.
- The lists belong to the record. They apply to every repository in it, of either
  provider. For a Linear team a login is the display name the record stores as the
  author of an issue or a comment.

Every run prints the lists as JSON, with the record's schema version. Beside each label
and login, `documents_hidden` is the number of stored issues that carry the label or
that the login wrote. Beside each comment login, `comments_hidden` is the number of
stored issue comments it wrote. A run with no list flag changes nothing and prints the
same report.

A change of any list writes no document. It sets the rebuild cursor of every
repository of the record to its first issue. The next `sync` of a repository, or
`documents --rebuild`, then composes that repository's documents again under the
changed lists. `documents` shows a `rebuild_cursor` until the repository is done. A
value taken off a list brings its documents back the same way. A run that names only
values already on their list, or already off it, changes nothing.

The lists reach the documents only. The tracker's own rows and views keep every issue
and comment, so tracker reads and their vectors are unchanged. The lists of labels and
logins need a record of schema version 5, and the comment logins version 6: run the
same `init` command again, after every scheduled feed job runs a build that reads the
current version. Until then the documents hold every issue, and `ignore` refuses a
comment login with `record predates comment ignore lists; rerun init`.

The feed needs a registered tracker source. A deployment that wants the documents and
not the tracker's own vectors sets `LOOM_TRACKER_EMBED_ENABLED=false`, which stops the
tracker embedding pass.

Incremental lists do not report deletions. To erase copied content, stop every scheduled
writer, erase the affected raw rows, comments, issue documents (`feed_documents`) and
repository configuration, cursors and provider marker (`feed_providers`), and exclude
the repository before restarting. `feed_documents` is the team's to erase: Loom's erasure
does not reach the record. The ignore lists (`feed_filters`) hold labels and logins,
which name accounts, and are the team's to erase with the rest.
Dropping a Loom namespace removes Loom's derived data; it does not erase the team's
database or backups. Initialization binds a record to one deployment and organization.
Use a separate record for another deployment.

The same record can also hold Linear teams; see the [Linear feed](linear-feed.md).
See the [feed architecture](../../architecture/github-feed.md) for cursor boundaries,
concurrency and ownership.
