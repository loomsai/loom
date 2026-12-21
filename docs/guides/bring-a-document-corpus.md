# Bring a document corpus from another search system

A team that answers questions from a search service over its documents can move that
corpus into Loom one source at a time. This guide says which piece of Loom serves each
kind of source, what to store with every document so callers keep what they had, how to
search the corpus the way the other system was searched, how to keep it clean, and how
to check the result before cut-over.

The examples read the server and the token from `LOOM_BASE_URL` and `LOOM_API_KEY`
([tokens and grants](tokens-and-grants.md)), and name the org `acme` and the shared
namespace `team-docs`. Each task is shown as its operation, its `loom` command or
`loom call`, and its dashboard control where one exists.

## Choose the path for each source

| The source                                                                                                   | Path                                                                       | What keeps it current                                               |
| ------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------- | ------------------------------------------------------------------- |
| A table or a view the team already fills                                                                     | A `table` source of the document worker                                    | The worker's turns, and a sync request after each run that fills it |
| A public documentation site                                                                                  | A `sitemap` source of the document worker                                  | A full listing a day, and a sync request from the deploy job        |
| Issues on a code host                                                                                        | The tracker feed's `documents` view, read by a `table` source              | `loom tracker-feed sync`, then a sync request                       |
| Markdown files in a repository                                                                               | `code.repo.set_documents`                                                  | The code ingest pass                                                |
| Named public channels of a chat workspace                                                                    | A [chat source](slack-channels.md)                                         | The source sync worker                                              |
| A shared folder of files, pages of a page store, a project tracker's documents, a meeting store's recordings | A [document source](../features/knowledge.md#document-sources) of its kind | The source sync worker                                              |
| Anything else, and history that will not change                                                              | The team's own script over `knowledge.bulk_add` with `replace`             | The script's next run                                               |

**A table or a site.** The document worker runs as a service with a service account's
token ([a document worker as a service](document-worker-as-a-service.md)). Write one
profile for each reader, a `table` profile for
[a table of documents](document-worker-as-a-service.md#a-table-of-documents-in-a-teams-own-clickhouse)
and a `sitemap` profile for
[a public documentation site](document-worker-as-a-service.md#a-public-documentation-site-from-its-sitemap),
then print each profile's digest:

```bash
LOOM_SOURCE_SYNC_CONFIG=/etc/loom-source-sync/settings/config.json loom-source-sync --check
```

```text
8492b82ab952fc18788d64e7a2ae4fa97e48e1abf8bb3081f25e48e254a4e89e  issues-table.json
e7b7bd09e0de9b07774eff0dfb663b99c3ab61bdf91d5d5a10f2ea4a1bec0578  product-docs.json
```

A namespace administrator assigns each source to the service account's subject with
`knowledge.source.worker_assign`, the digest naming the profile it approves:

```bash
loom knowledge source assign --org acme --namespace team-docs --name widgets-issues \
  --worker-subject sa:docs-sync --reader table --ref feed --generation 1 \
  --profile-digest 8492b82ab952fc18788d64e7a2ae4fa97e48e1abf8bb3081f25e48e254a4e89e \
  --selection listed --item acme/widgets --changed-since
loom knowledge source assign --org acme --namespace team-docs --name product-docs \
  --worker-subject sa:docs-sync --reader sitemap --ref docs --generation 1 \
  --profile-digest e7b7bd09e0de9b07774eff0dfb663b99c3ab61bdf91d5d5a10f2ea4a1bec0578 \
  --selection listed --item https://docs.example.com
```

```json
{
  "changed": true,
  "created": true,
  "name": "widgets-issues",
  "source_id": "7b0f9eb1-8ac4-4bd3-80fa-303fbc1cf49d"
}
```

On the dashboard, the Documents page's **Sources** → **Add a source** takes the same
assignment for a worker subject's connection. A table of exported chat threads, an export
of another store or a feed of the team's own is a `table` source like any other: one row
is one document.

**Issues on a code host.** The tracker feed keeps one row for each issue, whole, in its
[`documents` view](../features/tracker/github-feed.md#issue-documents): the body, every
comment, the labels and the state as tags. A `table` source reads that view, as the
first assignment above does. Run the feed, then ask for a sync:

```bash
loom tracker-feed sync --org acme --source widgets --repo acme/widgets \
  --writer-user feed_writer
loom knowledge source sync-now --org acme --namespace team-docs --name widgets-issues
```

**Markdown in a repository.** `code.repo.set_documents` keeps one document for each
selected file of an indexed repository, with its link and the date of the commit that
last changed it
([Markdown files as documents](../features/code-index/repositories.md#markdown-files-as-documents)).
From a terminal, `loom docs enable --repo <remote>` turns it on for an admin of the
repository. On the dashboard, **Repositories** → a repository → **Markdown files as
documents** holds the switch, the paths and the link template. The operation takes the
globs on the repository's trunk code namespace, and its `link_template` gives each
document its link to the code host or the documentation site. Every call stores
`link_template` as sent, and a call without it writes the documents with no link, so
send it each time:

```bash
loom call code.repo.set_documents --org acme --namespace code-widgets enabled:=true \
  paths:='["docs/**/*.md","README.md"]' \
  link_template='https://code.example.com/acme/widgets/blob/{commit}/{path}'
```

**Anything else.** A source with no reader, and history that will not change, is loaded
by a script of the team's own. It sends batches of up to 500 documents to
`knowledge.bulk_add` with `replace: true`, and runs again when a load was cut off or the
source changed ([reloading a corpus](../features/knowledge.md#reloading-a-corpus)). The
next section shows a batch.

## Keep what callers stored

Callers of the other system got a link to open and a date to sort by. Send both with
every write, and give each source one address prefix:

```json
{
  "replace": true,
  "source_class": "imported",
  "entries": [
    {
      "source_uri": "handbook/deploy/rollback",
      "title": "Roll back a deploy",
      "content": "# Roll back a deploy\n\nA rollback restores the last release that passed its checks. ...",
      "tags": ["section:deploy", "label:runbook", "state:published"],
      "source_link": "https://handbook.example.com/deploy/rollback",
      "source_modified_at": "2024-03-04T10:15:00Z"
    }
  ]
}
```

```bash
loom call knowledge.bulk_add --org acme --namespace team-docs --data @batch.json \
  | jq -c '{written: (.written | length), unchanged}'
```

The first run of a batch of four documents writes each one. The same batch sent again
writes nothing and names every address in `unchanged`:

```text
{"written":0,"unchanged":["handbook/deploy/rollback","handbook/deploy/window","handbook/oncall/replica-lag","handbook/oncall/handover"]}
```

- **`source_link` and `source_modified_at`** are fields of `knowledge.add`,
  `knowledge.upsert`, each `knowledge.bulk_add` entry and `knowledge.ingest`. A write
  replaces a document's metadata whole, so send both with every write of a document that
  has them ([source link and source date](../features/knowledge.md#source-link-and-source-date)).
  A document the worker syncs carries the link and the date its reader reports. Each
  search hit, `knowledge.get` and each `knowledge.list` row answer both:

  ```bash
  loom call knowledge.get --org acme --namespace team-docs \
    source_uri=handbook/deploy/rollback | jq -c '{title, source_link, source_modified_at, tags}'
  ```

  ```text
  {"title":"Roll back a deploy","source_link":"https://handbook.example.com/deploy/rollback","source_modified_at":"2024-03-04T10:15:00+00:00","tags":["section:deploy","label:runbook","state:published"]}
  ```

- **Addresses.** A script chooses its documents' addresses: one prefix for each source,
  such as `handbook/`, so `uri_prefix` selects the source as a primary-key range. A
  worker source's copy lives at `source-doc:<source_id>:<sha256 hex of the document id>`,
  where the document id is the one its reader gives it, such as a site page's path. A
  caller that stored that id computes the address and reads the copy with
  `knowledge.get`, with no search
  ([reading a copy by its id](../features/knowledge.md#searching-one-source-and-reading-a-copy-by-its-id)):

  ```bash
  printf '%s' page-1 | sha256sum
  loom knowledge source list --org acme --namespace team-docs \
    | jq -c '.sources[] | {name, uri_prefix}'
  ```

  ```text
  0eb236e50de35c59c03b63629624351af778cc33fbc55a92254e3c29e58e6255  -
  {"name":"product-docs","uri_prefix":"source-doc:22140fb9-23d0-41e5-875c-db60e6d3e575:"}
  {"name":"widgets-issues","uri_prefix":"source-doc:7b0f9eb1-8ac4-4bd3-80fa-303fbc1cf49d:"}
  ```

- **Tags** carry what the other system filtered on: a label, a state, a section. Write
  them as `label:runbook`, `state:published`, `section:deploy`. The tracker feed's rows
  carry `repository:<repository>`, the issue's labels and `state:open` or `state:closed`;
  a `sitemap` profile with `path_tag_segments` tags each page `path:<segment>`.

## Search it the way the other system was searched

| The other system                  | Field of `knowledge.search`                     | Also on `knowledge.list`         |
| --------------------------------- | ----------------------------------------------- | -------------------------------- |
| A date range                      | `since`, `until`                                | Yes                              |
| Any of several labels             | `tags`                                          | Yes                              |
| Every one of several labels       | `tags` with `tags_every: true`                  | Yes                              |
| Leave a label out                 | `exclude_tags`                                  | `tags_none`                      |
| Newest first, page by page        | `order: "recent"` with `search_mode: "lexical"` | `order: "recent"`, with a cursor |
| Every word of the query           | `match: "all"`                                  | No                               |
| An exact string, such as an error | `contains`                                      | No                               |
| One source                        | `uri_prefix`                                    | Yes                              |

```bash
loom call knowledge.search --org acme --namespace team-docs query="deploy" \
  namespace_scope=this since=2024-03-01T00:00:00Z until=2024-03-31T23:59:59Z \
  | jq -c '.results[] | {source_uri, source_modified_at}'
loom call knowledge.search --org acme --namespace team-docs query="deploy" \
  namespace_scope=this tags:='["section:oncall","state:published"]' tags_every:=true \
  | jq -c '.results[] | {source_uri, tags}'
loom call knowledge.search --org acme --namespace team-docs query="replica lag alert" \
  namespace_scope=this match=all search_mode=lexical | jq -c '[.results[].source_uri]'
loom call knowledge.search --org acme --namespace team-docs query="rollback job" \
  namespace_scope=this contains=ERR_ROLLBACK_LOCKED | jq -c '[.results[] | [.source_uri, .section]]'
loom call knowledge.search --org acme --namespace team-docs query="open alert" \
  namespace_scope=this uri_prefix:='["handbook/oncall/"]' | jq -c '[.results[].source_uri]'
```

The exact string finds the one passage that holds it, with its section:

```text
[["handbook/deploy/rollback","Roll back a deploy > Steps"]]
```

A search ordered by date answers one hit a document and a `next_cursor`; send it back as
`cursor` with the same query and filters until it is `null`
([paging](../features/knowledge.md#paging-a-search-ordered-by-date)):

```bash
loom call knowledge.search --org acme --namespace team-docs query="deploy" \
  namespace_scope=this search_mode=lexical order=recent top_k=2 \
  | jq -c '{hits: [.results[] | [.source_uri, .source_modified_at]], next_cursor}'
loom call knowledge.search --org acme --namespace team-docs query="deploy" \
  namespace_scope=this search_mode=lexical order=recent top_k=2 cursor=<next_cursor> \
  | jq -c '{hits: [.results[] | [.source_uri, .source_modified_at]], next_cursor}'
```

```text
{"hits":[["handbook/oncall/replica-lag","2024-03-19T16:40:00+00:00"],["handbook/deploy/rollback","2024-03-04T10:15:00+00:00"]],"next_cursor":"eyJhdCI6MTcwOTU0NzMwMCwi..."}
{"hits":[["handbook/deploy/window","2024-02-11T08:00:00+00:00"],["handbook/oncall/handover","2023-11-30T09:30:00+00:00"]],"next_cursor":null}
```

The date compared and ordered by is the document's `source_modified_at`, or its write
time when the writer sent none ([filtering by date](../features/knowledge.md#filtering-by-date),
[ordering by date](../features/knowledge.md#ordering-by-date),
[exact matches](../features/knowledge.md#matching-every-word-or-an-exact-string)).

**From a terminal.** `loom docs search` has flags for the tags, the date range, a
folder, an exact text and the order, and `loom docs ls --order recent` lists the
documents newest first:

```bash
loom docs search 'deploy' --org acme --namespace team-docs --all-tags section:deploy \
  --all-tags state:published --since 2024-03-01 --order recent
```

**On the dashboard.** The Documents page's **Dates** button holds the list's date range,
its sort offers **Newest at the source**, and **Find a passage** has one row with the
date range, every tag, the order by date, every word and an exact text.

**Over MCP.** A toolset decides which fields a tool lists
([toolsets](../reference/mcp.md#toolsets)):

| Toolset                        | Tool                    | Lists                                                              |
| ------------------------------ | ----------------------- | ------------------------------------------------------------------ |
| `assistant`, `all`, `readonly` | `loom_knowledge_search` | Every field of the table above                                     |
| `assistant`, `all`, `readonly` | `loom_knowledge_list`   | `since`, `until`, `tags`, `uri_prefix`, `order`, `cursor`          |
| `core`, `all`, `readonly`      | `loom_search`           | `tags`, `tags_every`, `exclude_tags`, `since`, `until`, `contains` |
| `tasks`                        | `loom_search`           | `tags`, `since`, `until`, `contains`                               |
| `coding`                       | `loom_search`           | `tags`, `contains`                                                 |

On every toolset but `assistant`, an agent reaches the other fields through `loom_op`,
which takes the operation and its arguments:

```json
{
  "op": "knowledge.search",
  "arguments": {
    "org": "acme",
    "namespace": "team-docs",
    "namespace_scope": "this",
    "query": "deploy",
    "search_mode": "lexical",
    "order": "recent",
    "since": "2024-03-01T00:00:00Z"
  }
}
```

**Counts by tag and month.** `insights.query` answers a count in SQL over the tables
`insights.catalog` lists, held to the token's org and namespace
([the analysis op](../architecture/assistant.md#the-analysis-op)). Its `documents` table
has one row for each live document, with `tags` and `dated_at`:

```bash
loom call insights.query --org acme --namespace team-docs \
  sql="SELECT tag, toStartOfMonth(dated_at) AS month, count() AS documents FROM documents ARRAY JOIN tags AS tag WHERE tag LIKE 'section:%' GROUP BY tag, month ORDER BY month, tag" \
  | jq -c '.rows[]'
```

```text
["section:oncall","2023-11-01",1]
["section:deploy","2024-02-01",1]
["section:deploy","2024-03-01",1]
["section:oncall","2024-03-01",1]
```

## Keep it clean

**Exclude one document.** Deleting the copy of a document a source syncs does not keep
it out: the next turn uploads it again. `knowledge.source.exclude` puts the document on
the source's exclusion list, retires its copy and keeps every later turn from storing
it. The document is named by its copy's `source_uri`, as a search hit shows it, and
`--remove` lets it back in
([excluding documents from a source](../features/knowledge.md#excluding-documents-from-a-source)):

```bash
loom knowledge source exclude --org acme --namespace team-docs --name widgets-issues \
  --id source-doc:7b0f9eb1-8ac4-4bd3-80fa-303fbc1cf49d:0eb236e50de35c59c03b63629624351af778cc33fbc55a92254e3c29e58e6255
```

An address that is no live copy of the source is refused with 422 and nothing is
written. On the dashboard, a copy's row menu on the Documents page has **Exclude from
its source…**. A document a script loaded is removed with `knowledge.delete` and left
out of the script's next batch: a reload touches only the addresses a batch names.

**A held retirement.** A listing that comes back short, as after a filter changed at
the source, would retire every copy it no longer names. Loom holds that retirement when
it is more than a tenth of a source of 20 copies or more: every copy is still served,
and `loom knowledge source list` prints the count on standard error, with the command
that accepts the loss:

```text
HELD widgets-issues: 500 of 1000 documents are no longer listed and were not retired. Check the source, then accept the loss: loom knowledge source sync-now --namespace team-docs --name widgets-issues --accept-absent
```

Check the source first. When its listing recovers, the next full turn clears the count
and nothing is retired. When the documents did leave the source, accept the loss as the
subject that assigned the source, or on the dashboard with the source's **Accept the
loss…**; the next full turn retires every copy the listing no longer names
([a held retirement](document-worker-as-a-service.md#a-held-retirement)):

```bash
loom knowledge source sync-now --org acme --namespace team-docs --name widgets-issues \
  --accept-absent
```

**Replaced versions.** Each reload and each synced change replaces a version. For a
document of the class `imported`, which a synced copy has and a load declares with
`source_class: "imported"`, the replaced versions are deleted
`LOOM_KNOWLEDGE_RETIRED_VERSION_PURGE_SECONDS` after each was replaced, seven days by
default, and those of a deleted document 90 days after its delete. A document of any
other class keeps its replaced versions until an erasure or an opt-in retention TTL
removes them
([how long a replaced version is kept](../features/knowledge.md#how-long-a-replaced-version-is-kept)).

**Sync after each feed run or deploy.** A table source is due on an interval and a
sitemap source once a day by default. To copy a change at once, call `knowledge.source.sync_now`
from the job that fills the table or deploys the site, after each run; the dashboard's
control is the source's **Sync now**:

```bash
loom call knowledge.source.sync_now --org acme --namespace team-docs name=widgets-issues \
  | jq -c .
```

```text
{"name":"widgets-issues","enabled":true,"starts_after":"","copies":"kept"}
```

## Check it before cut-over

Keep a fixed list of questions, each with the documents the other system ranked for it,
and replay it against Loom. `loom parity run` reads a recording of those questions and
an id map that gives each of the other system's documents its Loom address, sends
`knowledge.get` and `knowledge.search` under a viewer token, writes nothing and calls no
model ([parity replay](../benchmarks/running.md#parity-replay)).

Each question is read at its `recorded_at`, so a document Loom stored after that time is
not found. Record the questions once the corpus is loaded, or pass `--as-of` with a time
after the load. Run the replay with a viewer service account's token in `LOOM_API_KEY`: a
token that holds any other role is refused before the first query.

```bash
loom parity run --recording recording.jsonl --map idmap.csv \
  --server "$LOOM_BASE_URL" --out ./parity
```

```text
parity: phase 1: 2 of 2 queries
parity: phase 2: 2 of 2 queries
parity: pass
  parity/parity-report.json
  parity/parity-report.md
```

- **Phase 1** reads each mapped address and counts the documents that are present,
  missing and unmapped: a document the other system returned and Loom lacks shows here,
  before any ranking is compared.
- **Phase 2** runs each question and compares Loom's first documents with the recorded
  ranking: recall, overlap and, for a question that asks for an identifier, each
  expected document Loom missed.
- **Per source.** Keep one recording for each source and replay each: a report counts
  by principal and class, so a source whose filter or reach is wrong fails in its own
  report.
- The exit code is 0 when every gate passes and 1 when one fails, so the replay runs as
  a job.

Run the same recording again 90 days after cut-over. `--as-of` takes the time of that
run, ISO 8601 with an offset, so every question reads the corpus as it is then and not
as it was when the question was recorded:

```bash
loom parity run --recording recording.jsonl --map idmap.csv \
  --server "$LOOM_BASE_URL" --as-of <time> --out ./parity-later
```

## What Loom does not read

- **Chat history outside named public channels.** A chat source reads the public
  channels it names. Private channels, direct messages, group messages and file contents
  are never read ([what is read](slack-channels.md#what-is-read)).
- **Pull request discussions as documents.** The tracker feed composes one document for
  each issue and none for a pull request.
- **A whole page-store workspace as one source.** A source of a page store names the
  pages and databases it reads, each shared with the source's integration
  ([document sources](../features/knowledge.md#document-sources)).
- **Pages behind a sign-in.** The `sitemap` reader sends no credential and reads only
  the pages the sitemap names
  ([what the reader does not read](document-worker-as-a-service.md#what-the-reader-does-not-read)).

## Related

- [Knowledge documents](../features/knowledge.md)
- [A document worker as a service](document-worker-as-a-service.md)
- [Maintain a tracker record of a code host's issues](../features/tracker/github-feed.md)
- [Unified search: tag filters](../features/unified-search.md#tag-filters)
- [The assistant toolset](../reference/mcp.md#the-assistant-toolset)
