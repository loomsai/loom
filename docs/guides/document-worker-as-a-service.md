# A document worker as a service

A team's shared index has no agent and no person whose machine could sync it. An
operator runs the document worker as a service instead: one process with a service
account's token for Loom and, for each reader, the origin and the credential file its
profile names. This guide deploys it: write a profile, mint the token, assign the
source, start the process and read the status.

The worker is `loom-source-sync`, an entry point of the `loom-source-worker` package
([source worker](../../source_worker/README.md#running-the-sync-worker)). It claims the
sources assigned to its service account, one turn at a time, over `POST /v1/{op}`. It
opens no listener, writes no file and keeps no state: Loom holds each source's
checkpoint and status. What it holds and what it is trusted with are in the
[worker boundary](../architecture/mcp-source-worker-boundary.md#the-sync-worker).

## 1. Write a profile and print its digest

A profile is a JSON file: the reader to run and that reader's configuration.

```json
{
  "reader": "pages",
  "origin": "https://docs.example.com",
  "credential_file": "/run/loom-source-sync/credentials/docs-token"
}
```

- `reader` names a reader class the worker runs. A reader is registered under its name
  in `READERS` (`source_worker/loom_source_worker/service_backend.py`). The package
  registers `sitemap`, for
  [a public documentation site](#a-public-documentation-site-from-its-sitemap), and
  `table`, for [a table of documents](#a-table-of-documents-in-a-teams-own-clickhouse); a
  deployment adds its own there, as `pages` is here. The other keys are the reader's.
  A reader class is called with the profile and the keywords `transport`, `resolve` and
  `sleep`: what it sends every request with, resolves the origin's name with and waits
  any delay between requests with. [Qualification](#qualify-a-profile) replays a
  recording through them, so a class that takes only the profile fails `harness_error`
  on each claimed word whose check reads through a reader.
- `origin` and `credential_file` are the same for every reader: the upstream's
  `https://host[:port]`, and a file that holds its bearer credential. The worker sends
  the credential only to `origin` and follows no redirect. Leave both out for a reader
  that needs neither. An `http` origin is admitted only at a loopback address written
  as a literal, such as `http://127.0.0.1:8123`, and never beside a `credential_file`.

Put the file in the directory the settings name as `profiles_dir`, then print its
digest with the worker version that will run:

```bash
LOOM_SOURCE_SYNC_CONFIG=/etc/loom-source-sync/settings/config.json loom-source-sync --check
```

Each line is a profile's digest and its file name. `--check` parses the settings and
every profile, sends no request and needs no token. The digest is the SHA-256 of the
profile's canonical JSON, so it changes with any value and not with spacing or key
order. The worker claims only a source whose `profile_digest` is the digest of a file
there, so a profile nobody mounted reads nothing.

## 2. Mint the service account's token

The worker calls Loom as a service account: only a service account calling as itself
is answered a turn. Give its token the `writer` role on each namespace it syncs and no
role elsewhere ([tokens and grants](tokens-and-grants.md)):

```bash
loom mint-token --service-account --subject sa:docs-sync --org acme \
  --namespaces team-docs --roles writer --ttl-days 30
```

Store the token in the secret store that mounts it as the settings' `loom_token_file`:
a regular file owned by root or the worker's user, with mode `0400` or `0440`. The
worker reads the file before each request, so replacing the file rotates the token
without a restart.

## 3. Assign the source

A namespace administrator, not the service account, assigns the source to the service
account's subject with `knowledge.source.worker_assign`
([a service account's source in a shared namespace](../features/knowledge.md#a-service-accounts-source-in-a-shared-namespace)):

```bash
loom knowledge source assign --namespace team-docs --name handbook \
  --worker-subject sa:docs-sync --reader pages --ref docs --generation 1 \
  --profile-digest <the digest of step 1> --selection listed --item <the container's id>
```

| Field            | For a service                                                                                               |
| ---------------- | ----------------------------------------------------------------------------------------------------------- |
| `namespace`      | A shared namespace: every reader of it reads every copy, so assign only what all of them may read upstream. |
| `worker_subject` | The subject of the token of step 2.                                                                         |
| `reader`         | The profile's `reader`. A source approved on a profile for another reader ends `blocked`.                   |
| `profile_digest` | The digest of step 1.                                                                                       |
| `ref`, items     | Names a person reads in Loom. The reader's origin and credential come from the profile, never from these.   |

## 4. Start the worker

The settings file, named by `LOOM_SOURCE_SYNC_CONFIG`:

```json
{
  "loom_origin": "https://loom.example.com",
  "loom_token_file": "/run/loom-source-sync/credentials/loom-token",
  "org": "acme",
  "profiles_dir": "/etc/loom-source-sync/profiles",
  "poll_seconds": 60,
  "documents_per_turn": 40
}
```

`loom_ca_file` names PEM roots for a Loom served under a private CA. An unknown key, a
`loom_origin` that is not `https://host[:port]`, a `profiles_dir` that cannot be listed,
a file that is not a profile, a profile its reader does not admit and a token file that
cannot be read stop the process when it starts, with a message that names no value
([settings](../../source_worker/README.md#running-the-sync-worker)).

Run `loom-source-sync`, or the `source-sync` profile of `source_worker/compose.yaml`,
or the chart's second Deployment
([the sync deployment](../../source_worker/chart/README.md#the-sync-deployment)):

```bash
helm upgrade --install docs-sync source_worker/chart -f sync-values.yaml
```

The Pod has no Service and no ingress rule, and its egress is limited to the DNS servers
and HTTPS destinations the values list: Loom and each profile's origin.

One process runs one turn at a time. A second process under the same subject only
claims what the first left; for more throughput run more processes under more service
accounts, each with its own assignments. A subject is offered 2,000 sources at most.

## How the worker runs

- After a turn that ended, the next claim follows at once. When nothing is due the
  worker waits what the claim answered, `poll_seconds` at most. A turn that a rate limit
  of Loom ended is followed by the wait that answer asked, `poll_seconds` at most.
- A turn uploads `documents_per_turn` documents at most and ends `importing` when more
  are left; the next turn goes on from the checkpoint.
- A document whose upload is over the request cap of Loom (`LOOM_MAX_REQUEST_BYTES`) or
  of a proxy in front of it is counted `too_large`, and the turn goes on.
- An upload carries the document's text, its media type (`text/plain` or
  `text/markdown`) and the reader's tags for it. Loom stores the tags after the three
  that mark the copy as its source's (`source-kind:design_doc`, `source:<name>`,
  `source-id:<id>`), and they filter the Documents list and a search as any document tag does.
  An upload with more than 32 tags, a tag over 64 characters or a tag that starts with
  `source:`, `source-id:` or `source-kind:` is refused: the document is counted
  `failed`, and the turn goes on.
- A new revision of a document whose title, text and tags did not change costs one
  fetch and one document row. Loom embeds nothing, writes no chunk and retires no
  version: the copy takes the upload's revision and link, keeps the date its text last
  changed, and the turn counts the document `unchanged`. An edit to spacing, line
  breaks or compatibility characters alone is a change of text: the copy is stored
  again whole, with the text as the source has it. The next turn finds the revision on
  the copy and does not fetch the document. A deploy that changes every revision of a
  site and no text therefore costs one row a page.
- A document on the source's exclusion list is not stored and costs no fetch. Each
  claimed turn names the listed documents, and the worker drops them from the listing:
  one is not read, not uploaded, in none of the turn's counts and takes none of
  `documents_per_turn`. The worker keeps no list, so a change holds from the source's
  next turn with no restart. A worker that does not read the claim's list still reads
  the document when a listing names it: Loom answers the upload `unchanged` and writes
  nothing, and the turn counts it `unchanged` and goes on.
  `loom knowledge source exclude` puts a document on the list and takes it off
  ([excluding documents from a source](../features/knowledge.md#excluding-documents-from-a-source)).
- A full turn whose listing no longer names more than a tenth of the source's copies
  (`LOOM_KNOWLEDGE_SOURCE_ABSENT_SHARE_MAX`) retires none of them: Loom answers the
  commit with the number it held, and the worker reports no further absent document in
  that turn. The turn still ends `ok`, and its uploads go on
  ([a held retirement](#a-held-retirement)).
- Upgrade Loom before the worker. A Loom one release behind the worker ignores an
  upload's `tags`, so a copy written through it carries its source's three tags alone
  until the document's next revision is uploaded. It also holds no retirement: a turn
  through it retires every copy the listing no longer names.
- `SIGTERM` stops the process. A request to Loom in flight is awaited to its answer and
  none is sent after it; a wait a rate limit asked for ends at once. A turn that is
  reading its upstream goes on until its next request to Loom, within the turn's lease,
  and is cut with the process when that outlasts the grace period: a read holds no
  write. The turn's lease ends by its age
  (`LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS`, 600 at the default), and the next
  claim resumes the source from the committed checkpoint.
- A call to Loom that fails during a turn, as it does while Loom restarts, ends the
  turn. When the turn's last commit still lands, as on another replica, the source shows
  `failed` with the reason `internal` and is retried after its wait. When it does not
  land, the turn's lease ends by its age. In both cases the next turn resumes from the
  committed checkpoint.
- A Loom that does not serve the turn ops is asked again every `poll_seconds`.
- A turn paces its reader's steps (a page of the listing, a fetch, a removal or move
  check) to the share of the connection's rate Loom answers it, renews that share while
  its reader reads, and reports the upstream's rate-limit answers so every caller of the
  connection waits as asked
  ([pacing](../architecture/document-sources.md#a-worker-subjects-turn)). A Loom one
  release behind answers no share, and the turn paces as its reader does. A table
  source is paced only to a rate a namespace admin declared for it.
- The log has one line a turn: the source's namespace and name, the outcome and the
  counts, and for a turn a share paced a second,
  `budget: rps=<r> renewals=<n> paused=<s>s`. No claim, title, text or header value is
  logged, and the process has no health endpoint.

How old a copy can be, and when Loom retires the copies of a source no turn verified,
is the same as beside a host
([how old a copy can be](document-worker-beside-a-host.md#how-old-a-copy-can-be)).

## Read the status

`knowledge.source.list` shows the source's `sync.status` to every reader of the
namespace, and the dashboard's source row shows the same
([every status](../features/knowledge.md#a-source-assigned-to-a-worker-subject)). For a
service:

| `status`          | `reason`                                                                  | For a service                                                                                         | Remedy                                                                                      |
| ----------------- | ------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| `ok`, `importing` |                                                                           | The worker reads the source; `importing` goes on with the next turn.                                  | None.                                                                                       |
| `needs_reconnect` |                                                                           | The profile's credential or password file could not be read, or the upstream refused the credential.  | Replace the credential in the secret store, then run `sync_now`.                            |
| `blocked`         | `mapping_changed`                                                         | The assignment's `reader` is not the reader of the profile with its digest, or the reader refused it. | Correct the assignment, or mount the changed profile and assign the source with its digest. |
| `blocked`         | `tool_not_allowed`                                                        | The worker holds the profile and has no reader class of that name.                                    | Run a worker build that registers the reader, then run `sync_now`.                          |
| `blocked`         | `tool_not_allowed`                                                        | A `table` profile does not name the source's namespace or item, or its user is not read-only.         | See [what ends a table turn](#what-ends-a-table-turn-and-what-is-counted).                  |
| `failed`          | `rate_limited`, `upstream_unavailable`, `timeout`, `protocol`, `internal` | Loom, the upstream or the reader failed.                                                              | None: the turn is retried by itself, each wait twice the last up to six hours.              |
| `revoked`         |                                                                           | The reader reported that access was withdrawn; Loom retired the source's copies.                      | Assign the source again.                                                                    |

A document whose text a [required regression suite](../features/regression-suites.md#a-document)
holds is counted `failed` by the worker, and its turn goes on. The source's status
lists it in `sync.checks_held` with its address and the hash to record results for, and
counts it in `sync.checks_held_total`
([turns](../features/knowledge.md#a-source-assigned-to-a-worker-subject)).

A source that shows no status and no `sync.last_synced_at` was never claimed. The
worker is not running, its token does not hold the writer role on the namespace or is
not a service account's own, its subject is not the assignment's `worker_subject`, or
no file in `profiles_dir` has the assignment's `profile_digest`: `loom-source-sync
--check` prints the digests the worker holds.

A worker whose claim fails syncs nothing and shows no status either. Its log has the
line `source claim failed: code=<CODE>`, once a day for each code: `AUTH_INVALID` for a
token Loom does not accept, such as one that expired, `UNAVAILABLE` when Loom cannot be
reached or the token file cannot be read, and `UNREADABLE` for an answer that is not
Loom's, such as a proxy's error page. Any other code is the error code Loom answered
the claim with.

### A held retirement

A listing that comes back short, as after a filter changed at the upstream or the
account lost a section, would retire every copy it no longer names. Loom holds that
retirement when it is more than a tenth of a source of 20 copies or more: the source
stays `ok`, every copy is still served, and its `sync` shows the count.

```bash
loom knowledge source list --namespace team-docs
```

```text
HELD handbook: 500 of 1000 documents are no longer listed and were not retired. Check the source, then accept the loss: loom knowledge source sync-now --namespace team-docs --name handbook --accept-absent
```

The line is printed on standard error, beside the JSON answer, whose entry carries
`sync.absent_held` (500), `sync.copies` (1000) and `sync.last_full_at`, when the last
full listing completed.

1. Check the upstream: the profile's filter, the credential's reach, the section the
   documents were in. When the listing recovers, the next full turn clears the count
   and nothing is retired. A count that clears after a listing that took more than one
   turn says nothing yet: read it again after the next full turn.
2. When the documents did leave the source, accept the loss as the subject that assigned
   the source, or as a platform admin:

   ```bash
   loom knowledge source sync-now --namespace team-docs --name handbook --accept-absent
   ```

   The worker's next turn is full and retires every copy its listing no longer names.
   The acceptance holds for that one turn, also when the turn's time ends before its
   worker found which copies the listing no longer names
   ([a page that moved](#a-page-that-moved)): the turn then retires nothing, the count
   stays, `sync.cut_reason` reads `absence_check` and the `HELD` line says that the last
   turn ran out of time. Send the acceptance again: its turn runs the check again.
   When that turn ends with `absence_check` too, the check does not fit in one turn.
   Narrow the profile's filter so the listing names fewer documents (`include_prefixes`
   and `exclude_prefixes` for the `sitemap` reader), raise the source's `max_documents`
   when the source is at its limit, or give a turn more time
   (`LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS`), then send it again.

`LOOM_KNOWLEDGE_SOURCE_ABSENT_SHARE_MAX` sets the share for the deployment, between 0
and 1; at 1 no retirement is held
([configuration](../reference/configuration.md)).

## Draft and check a spec

The `loom-source-spec` skill of the coding-agent plugins
(`/clickhouse-loom:loom-source-spec` under Claude Code, `$loom-source-spec` under Codex)
drafts a read mapping from the API reference you give it. The readers a service runs
read no mapping, so it writes a profile only for a reader you name that your worker
runs. It maps read calls only, writes a credential only as the path of a file you
mount, and runs `spec-check` until the files pass, at most three rounds. It calls no
upstream: recording fixtures and qualifying on them stay with you, where the credential
is, and the skill only checks that your worker runs the mapping
(`qualify --offline --mapping`).

`spec-check` reads a mapping, a profile or both, offline:

```bash
loom-source-sync spec-check mapping.json --profile profile.json
loom-source-sync spec-check --profile /etc/loom-source-sync/profiles/docs.json
```

It reads only the files it is given: no settings file, no connection, and never the
credential file a profile names, which is held to be an absolute path and not opened.
When both files pass, it prints each one's digest, the value a source is assigned:

```text
ok 0089bcb117000e0cc2cd0fe3349e763da4b9f3fe480e229b0f54bb3902f8a7e0  mapping.json
ok d34bce3602eac7f89290867918809f64e3475b949c37ff2726510d6a805d65ea  profile.json
```

Otherwise each line names the file, the JSON path of the key at fault, the reason and
a code, one line for each key:

```text
mapping.json: $.fetch.http: a call names no credential header: the worker adds it (invalid)
mapping.json: $.fetch.http.headers.Authorization: a credential's value: name a file the operator mounts instead (credential_inline)
mapping.json: $.list.items_path: Field required (missing)
mapping.json: $.removed: Field required (missing)
```

| Code                | The key at the path                                                                                                                                                                                                                                                                                |
| ------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `missing`           | is required and absent                                                                                                                                                                                                                                                                             |
| `invalid`           | is not of the format: an unknown key, a wrong type, a rule of the format or of the profile's reader                                                                                                                                                                                                |
| `credential_inline` | holds a credential: a key named like a secret, token, password, private, access or API key, credential or authorization with a value written in the file, a value that starts `-----BEGIN`, or a value a request may carry that starts `Bearer ` or `Basic ` and a token; either start in any case |
| `budget:<rule>`     | breaks a rule of the mapping's [complexity budget](../architecture/source-mapping.md#the-complexity-budget)                                                                                                                                                                                        |
| `too_large`         | the file is over its size bound and is not parsed                                                                                                                                                                                                                                                  |

Every value is read for a PEM block. Only a value a request may carry is read for a
scheme: one in a call's `path`, `query`, `headers`, `body` or `arguments`, in a live
operation's `golden` parameters or a parameter's `enum`, which fill its call, or in a
profile's reader keys other than `drop_leading_blockquote_prefix`. Free text, such as a
matcher's `text_prefix` or a live operation's `description`, may start with `Bearer` or
`Basic`.

A line never shows a value, since a spec may hold a token pasted by mistake. The
command exits 0 when nothing is found, 1 with a finding, and 2 for a usage error or a
file that cannot be read. `qualify` runs the same checks on its `--mapping` or
`--profile` before it builds a reader, and exits 2 with the same lines on standard
error.

## Qualify a profile

A source's mode rises only on the capability words a qualification proved
([qualification](../architecture/source-contract.md#qualification)). A profile claims
its words in a `conformance` block and names the fixtures they are judged on:

```json
{
  "reader": "pages",
  "origin": "https://docs.example.com",
  "credential_file": "/run/loom-source-sync/credentials/docs-token",
  "conformance": {
    "words": ["listing", "revisions", "removal_evidence"],
    "fixtures": "/etc/loom-source-sync/fixtures/docs",
    "fixtures_sha256": "<the digest of the fixtures directory>",
    "scopes": ["pages:read"]
  }
}
```

- `words`: the words the reader claims, each once.
- `fixtures`: an absolute directory recorded from the upstream: a `manifest.json` that
  says what each word's check expects, and the exchanges of epoch `e0`, before a few
  seeded changes, and `e1`, after them
  ([conformance fixtures](../architecture/source-mapping.md#recording-fixtures)).
- `fixtures_sha256`: the directory's digest, which `--fixtures-digest` prints. Fixtures
  that do not match it fail every claimed word. The block is part of the profile, so
  pinning other fixtures changes the profile's digest, and the source must be assigned
  the new one.
- `scopes`: the scopes the profile's credential was granted, for `service_auth`.

Print the digest, then qualify the profile on its fixtures, and then against its
upstream with its own credential:

```bash
loom-source-sync qualify --fixtures-digest /etc/loom-source-sync/fixtures/docs
loom-source-sync qualify --offline --profile /etc/loom-source-sync/profiles/docs.json
loom-source-sync qualify --live --profile /etc/loom-source-sync/profiles/docs.json
```

Both stages first build the profile's reader class over each recorded epoch with the
`transport`, `resolve` and `sleep` [a reader class
takes](#1-write-a-profile-and-print-its-digest): the recording answers every request, and
no delay between requests is waited. The profile the class is given sends through the
recording too, so a reader that sends its credential through the profile's `upstream`
reaches no origin. `--live` then reads the upstream with the reader the worker runs.

The profile is read as the source it will serve. A reader that serves only the
namespaces and items its profile names, as the `table` reader does, needs them named as
the assignment will: `--namespace team-docs --item acme/widgets`, or `--item '*'` for a
table without a `container` column. A recording whose manifest names a `scope` is read as
that item. Without them such a reader fails each word `reader:tool_not_allowed`.

Each claimed word prints a line: the word, `proven` or `failed`, and for a failure the
rule it broke, a code such as `transient_gone:rate_limited` or `fixture_miss`. `--json`
prints the report instead. The command reads no settings file and calls no Loom op. It
exits 0 when every claimed word is proven, 1 when one failed, and 2 for a usage error, a
profile that cannot be read, one [`spec-check`](#draft-and-check-a-spec) refuses, or one
with no `conformance` block.

The worker runs the same check on the source: once the source is assigned the
profile's digest, Loom asks its turns to qualify until a report for that digest is
stored, at most once a day, and the turn's last commit carries the report. The check
runs before the turn's listing, within 300 seconds. Each request of its live checks
waits for the turn's share of the upstream budget as the listing's do, and a rate limit
the upstream answers ends the turn. A report that failed a word on what a later run may
not meet, such as a live check the upstream answered with a rate limit, is asked for
again a day later. A report whose time ran out is asked for once more, and after a
second in a row not again until the profile's digest changes: the live checks of a
`sitemap` profile wait its `delay_ms` about nine times, so one above 30,000 may not
finish them. The catalogue shows each word declared and proven, and to a namespace admin
the reason a word is not.

## A public documentation site from its sitemap

The `sitemap` reader keeps a searchable copy of a public documentation site. It needs
no credential: it lists the pages the site's sitemap names and reads each page as any
visitor of the site would. The copy is ranked with everything else in the namespace and
answers while the site is down.

### The profile

```json
{
  "reader": "sitemap",
  "origin": "https://docs.example.com",
  "sitemap_path": "/sitemap.xml",
  "include_prefixes": ["/guide/", "/reference/"],
  "exclude_prefixes": ["/guide/archive/"],
  "max_pages": 5000,
  "max_page_bytes": 1000000,
  "delay_ms": 200,
  "path_tag_segments": 1
}
```

| Key                              | Value                                                                                                                      |
| -------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| `origin`                         | The site's `https://host[:port]`. Required. A profile with a `credential_file` is refused.                                 |
| `sitemap_path`                   | The path of the sitemap or of the sitemap index. Default `/sitemap.xml`.                                                   |
| `include_prefixes`               | A page is listed when its path starts with one of these. Default `["/"]`.                                                  |
| `exclude_prefixes`               | A page whose path starts with one of these is not listed. Default none.                                                    |
| `max_pages`                      | The pages one listing names at most, 1 to 50,000. Required.                                                                |
| `max_page_bytes`                 | The bytes read of one page, 1 to 4,000,000. Required.                                                                      |
| `delay_ms`                       | The wait before each request after a turn's first, 200 to 60,000 milliseconds. Default 200.                                |
| `path_tag_segments`              | The leading path segments [a page is tagged with](#search-one-section-of-the-site), 0 to 3. Default 0, which sends no tag. |
| `markdown_alternate`             | Where a page's [Markdown source](#markdown-sources) is read first. Default none: every page is read as HTML.               |
| `follow_redirects`               | `never`, or `same_origin` to follow [one redirect on the origin](#a-page-that-moved). Default `never`.                     |
| `drop_leading_blockquote_prefix` | The start of a [Markdown source's leading note](#a-leading-note) left out of its copy, 1 to 100 characters. Default none.  |

Every path starts with one `/`. An unknown key, a value outside its range and a missing
bound stop the process when it starts, as for any profile its reader does not admit.

Print the profile's digest as in step 1, then assign the source with one item, the
origin, which is the name a person reads in Loom. The reader asks the profile's origin,
never the item:

```bash
loom knowledge source assign --namespace team-docs --name product-docs \
  --worker-subject sa:docs-sync --reader sitemap --ref docs --generation 1 \
  --profile-digest <the digest> --selection listed --item https://docs.example.com
```

### What a turn does

- **It lists the sitemap.** The reader reads `/robots.txt`, then the file at
  `sitemap_path`. A sitemap index is followed one level. Each `<loc>` is one document
  when it is on the profile's origin, under an include prefix and no exclude prefix,
  and left to the reader by `robots.txt`. The document's id is the URL's path and query,
  its link is the URL, and its revision is its `<lastmod>`.
- **It reads what changed.** A page whose copy has the listed `<lastmod>` is not
  requested. Any other page is fetched with one GET, converted to Markdown text and
  uploaded as `text/markdown`, with the tags `path_tag_segments` asks for. A page with
  a [Markdown source](#markdown-sources) is stored as that source. Otherwise the title is
  the page's `<title>`. The text is that of `<main>`, of the `<article>` elements in a
  page without `<main>`, and of the body otherwise, without scripts, styles,
  navigation, page headers and footers, asides and forms. Headings, lists, code blocks,
  table rows and link texts are kept. A page without a `<lastmod>`, or with one that is
  not a date, is fetched every turn and uploaded when the SHA-256 of its text changed.
- **It retires what the site removed.** A copy is retired when its page answers 404 or
  410 while the sitemap answers before and after that answer, or when a sitemap that
  one turn read whole no longer names the page. A sitemap file that answered an error,
  ended before its last tag, was cut at a bound or names no page is not read whole, and
  neither is a listing that reached `max_pages` or took more than one turn. A turn
  reads 50 files of a sitemap index at most, so an index of more files is never read
  whole: a page it no longer names keeps its copy, and a copy is retired only when a
  page the index still names answers 404 or 410. A fetch that failed retires nothing.

The first import uploads `documents_per_turn` pages a turn and goes on from the
checkpoint, which holds a position in the sitemap and no address or text. Each turn
asks Loom only for the copies of the pages it lists, so a turn sends the same calls at
the start of an import and at its end. The import is paced by the namespace's write
rate, one upload every two seconds at the default: about 43,000 uploads a day, so
50,000 pages, the most a profile lists, take a little over a day.

A sitemap source is listed whole each turn. Assigned as above, without
`changed_since`, it is due once every
`LOOM_KNOWLEDGE_SOURCE_SYNC_FULL_INTERVAL_SECONDS` (a day at the default). To copy a
change sooner, call `knowledge.source.sync_now` from the job that deploys the site.

### Search one section of the site

A site's sections are its paths: `/guide/...`, `/reference/...`. With
`path_tag_segments` set to 1, 2 or 3, a page's upload carries one tag for each of that
many leading segments of its path, `path:<segment>`:

| Page                       | `path_tag_segments: 1` | `path_tag_segments: 2`       |
| -------------------------- | ---------------------- | ---------------------------- |
| `/guide/install/linux`     | `path:guide`           | `path:guide`, `path:install` |
| `/Reference/api?version=2` | `path:reference`       | `path:reference`, `path:api` |
| `/changelog`               | `path:changelog`       | `path:changelog`             |
| `/`, the site's root       | none                   | none                         |

- A segment is tagged as the URL writes it, percent-encoding included, in lower case.
  The query is no segment, and two segments of one name give one tag.
- A segment over 59 characters is left out, because a tag holds 64 characters at most.
  The page is uploaded with its other tags.
- A copy keeps the tags of its last upload. A page whose revision did not change is
  not uploaded again, in a full listing too, so it takes its tags with its next change.
  On a source that already holds copies, a `path:` filter finds only the pages uploaded
  since the option was set.

The tags filter a search and the Documents list as any document tag does:

```bash
loom call knowledge.search --namespace team-docs query="rotate a token" \
  tags:='["path:reference"]'
```

`path_tag_segments` is part of the profile's digest, as every key is: set or change it,
print the digest again and assign each source with the digest `--check` prints.

### Markdown sources

A site that publishes the Markdown each page is built from gives a better copy than its
HTML: code blocks, tables and headings as their author wrote them. With
`markdown_alternate`, the reader asks for a page's Markdown source before the page:

```json
"markdown_alternate": {"mode": "suffix", "suffix": ".md", "root_document": "index.md"}
```

| Key             | Value                                                                                                                                                    |
| --------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `mode`          | `suffix`, or `llms_txt` to read the site's index as well, which picks the form of a page's source (below). Required.                                     |
| `suffix`        | Added to a page's path to name its source: `/guide/install` reads `/guide/install.md`. A `.` and up to 15 lower-case letters or digits. Default `.md`.   |
| `root_document` | Added to a path that ends in `/`: `/docs/` reads `/docs/index.md`. Up to 64 letters, digits, `.`, `_` or `-`, not starting with `.`. Default `index.md`. |
| `index_path`    | The index `llms_txt` reads. Default `/llms.txt`.                                                                                                         |

- **A source is stored as written.** It is requested with
  `Accept: text/markdown, text/x-markdown` and read up to `max_page_bytes`. An answer
  of 200 in one of those media types is the page's document, its text byte for byte:
  the page's id, link, revision and tags, and as its title the first level-one heading
  outside a fenced code block, else the page's path.
- **Any other answer reads the page.** A source that is not found, redirects, answers
  500 or another media type, is compressed, is over `max_page_bytes` or names a
  character set the reader does not decode leaves the page to be read as HTML, as
  without the option. A page with a query has no source, and a source `robots.txt`
  disallows is not requested. A 429, a 503 with `Retry-After` or another 5xx ends the
  turn, as for a page.
- **`llms_txt` reads the index once a turn**, up to 1,000,000 bytes, for its Markdown
  links on the origin, a relative link read against `index_path`, and counts its links
  to another origin, by `http` or `https`. An index that is not found, fails, is
  compressed or that `robots.txt` disallows is counted as not read, and every page's
  source is then named by the `suffix` rule. Only a 429 or a 503 with `Retry-After` ends
  the turn: the index decides no page.
- **The index picks the form of a source.** Many sites serve a page at `/guide` and at
  `/guide/`, and publish its source as `/guide.md` or as `/guide/index.md`. A page whose
  source by the `suffix` rule the index does not link, but whose source in the other
  form it does, is read from the linked one: `/guide/` from `/guide.md`, `/guide` from
  `/guide/index.md`. Every other page is read as in `suffix` mode, and the index lists
  no page: the sitemap does.
- **A copy changes with its page.** A page with a `<lastmod>` is not read again until
  that changes, in a full listing too. On a source that already holds copies, such a
  page keeps its HTML conversion until its next change.

### A page that moved

With `follow_redirects: same_origin`, a page that answers 301, 302, 303, 307 or 308 is
read once more, at the path its `Location` names. That path must be on the profile's
origin, under an include prefix and no exclude prefix, and left to the reader by
`robots.txt`, and its answer must not redirect again; any other redirect counts the
page in `sync.unconverted`, as every redirect does under `never`.

The page is stored under the path it was read at, linked there, and read there as a
listed page is: with `markdown_alternate`, from its Markdown source first. A page
reached through a redirect and the same page listed itself so give one copy. Once that
copy is stored, or was already current, the copy at the listed path is retired, so a
search finds the page once. When the path the page moved to is on the source's
[exclusion list](../features/knowledge.md#excluding-documents-from-a-source), nothing
is uploaded and the copy at the listed path is retired all the same. The listed path
then holds no copy, so each turn requests it, follows the redirect and compares the
revision with the stored copy. A sitemap that names the new path in place of the old
one saves those requests.

Only the page's own answer tells where it moved. A page that fails at the path its
redirect names, such as a PDF, still names that path, and a full listing keeps the copy
there. A path that answers 404 or 410, or redirects again, names nothing, so a full
listing retires a copy there that the sitemap does not name.

After a put answered `over_cap` or `over_budget`, the turn reads no listed page that
holds no copy, since it would store none. When its full listing then leaves a copy
unnamed, the turn asks where those pages live before it retires anything: one request a
page and one more for a page that redirects, with no body and no Markdown source read,
until every unnamed copy is found where a listed page leads. Each copy no listed page
leads to is retired, as without the option, and `moves_checked` counts the pages asked
about. Each request waits `delay_ms`, and a turn reads for
`LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS` less 30 seconds: 2,850 requests at the
defaults of 600 seconds and 200 ms, less those the turn made before. A turn whose time
ends first retires no unnamed copy, still ends `complete` and leaves `sync.cut_reason`
`absence_check`, so the source waits its interval before the next full listing asks
again. It keeps a
[held retirement](#a-held-retirement) held, and it answers an `--accept-absent` it
started with as any turn does: `sync.requested_at` is empty again, and
`sync.absent_held` and the `HELD` line stay. So a source at its limit whose sitemap
names more pages without a copy than one turn can ask about keeps the copies of pages
the sitemap no longer names, also after an `--accept-absent`, until its
`max_documents` is raised or its prefixes list fewer pages. Send the acceptance again
after that change.

As for a [Markdown source](#markdown-sources), a copy stored at the listed path before
the option was set stays until the page's `<lastmod>` changes.

### A leading note

Some sites open each page's Markdown source with a quoted note for its readers, such
as `> Note: this page is generated from the API definition.` With
`drop_leading_blockquote_prefix` set to `Note:`, the copy leaves it out. The note is the
first block of the source, after blank lines and at most one level-one heading, whose
first line starts with `>` and, after `>` and one optional space, with the prefix. Its
lines up to the next blank line, and the blank lines after them, are removed; every
other byte is kept, and a quote further down is never touched. The rule reads only a
[Markdown source](#markdown-sources), so a profile that sets it without
`markdown_alternate` is refused: a page read as HTML keeps its whole text, since the
conversion writes no `>` for a quote. A page without a `<lastmod>` takes its revision
from the text without the note. On a source that already holds copies, a copy loses its
note when its page's `<lastmod>` changes, as for a
[Markdown source](#markdown-sources).

### The reader's report

The last commit of each turn that reads the source reports the reader's options and
what it counted, which `knowledge.source.list` and `inspect` show as the source's
`reader_options` and `sync.reader_stats`
([the reader's report](../features/knowledge.md#the-readers-report)).
The options are `sitemap_path`, `max_pages`, `delay_ms`, `path_tag_segments`,
`follow_redirects`, `markdown_alternate`, without `index_path` in `suffix` mode, and
`drop_leading_blockquote_prefix` as `true` or `false`: the prefix lists and the note's
text stay in the profile. A counter is reported when the turn counted it:

| Counter                          | Counts                                                                                                                           |
| -------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| `markdown_stored`                | Pages read from their Markdown source.                                                                                           |
| `markdown_fallback`              | Pages read as HTML because their Markdown source was not read.                                                                   |
| `index_foreign`                  | Links of the index to another origin, by `http` or `https`, which are not used.                                                  |
| `index_unread`                   | An index that was not read: `robots.txt` disallows it, it answered anything but 200 that asks for no wait, or it was compressed. |
| `redirects_followed`             | Redirects followed: the path each named was requested.                                                                           |
| `redirects_refused_other_origin` | Redirects to another origin.                                                                                                     |
| `redirects_refused_excluded`     | Redirects to a path that the prefixes or `robots.txt` leave out.                                                                 |
| `redirects_refused_second_hop`   | Redirects whose target redirected again.                                                                                         |
| `moves_checked`                  | Pages without a copy asked where they live, in a turn at the source's limit ([a page that moved](#a-page-that-moved)).           |
| `leading_notes_stripped`         | Pages whose leading note was removed.                                                                                            |

### The reader's network rules

These hold for every profile. No profile key, setting or environment variable relaxes
one, and a test in `source_worker/tests/test_sitemap_reader.py` fails for each when it
does not hold.

- **One origin.** Every request goes to the profile's `https` origin. A `<loc>` on
  another host, scheme or port is not listed, and a path that names another host or
  holds a `..` segment is refused before a request. A redirect is followed only with
  `follow_redirects: same_origin`, one hop to a page of the origin that the reader may
  read ([a page that moved](#a-page-that-moved)); any other redirect counts the page as
  unconverted. A Markdown source that redirects is not followed.
- **One public address a turn.** The origin's name is resolved once a turn, every
  request of the turn goes to that address, and the certificate is verified for the
  origin's name. An origin with a private, loopback or link-local address is not asked:
  the turn ends `failed` with `upstream_unavailable`.
- **One request at a time.** The next request waits `delay_ms`, and no profile sets
  less than 200.
- **Bounded reads.** A page is read up to `max_page_bytes`, `robots.txt` up to 500 KiB,
  and a sitemap file up to 50 MiB and 50,000 entries. The reader stops at the bound: a
  longer page is not copied, and a longer sitemap file is not read whole. A turn reads
  50 files of a sitemap index at most, and the next turn goes on from the checkpoint.
  A compressed answer is refused, so each bound counts the bytes that are parsed.
- **No declarations in XML.** A sitemap with a document type declaration or an entity
  declaration ends the turn at the declaration, before the parser reads what it
  declares.
- **`robots.txt` is honoured.** The reader follows the group that names
  `loom-source-worker`, even one that sets no rule, or the `*` group when none does.
  The longest matching `Allow` or `Disallow` decides, with `*` and a closing `$` read
  as wildcards. A page the rules disallow is neither listed nor fetched, and a sitemap
  file they disallow is not requested: a disallowed `sitemap_path` ends the turn, and
  a disallowed file of a sitemap index is left unread. A `robots.txt` that answers a
  4xx status other than 429 sets no rule; one that fails, redirects or is over its
  bound ends the turn.
- **No identity.** A request carries `User-Agent: loom-source-worker`, and no
  credential and no cookie.

### What the reader does not read

- A page the sitemap does not name. The reader follows no link, the index's included:
  the index names the source of a listed page, never a page to list.
- A page behind a sign-in. The reader sends no credential and follows no redirect to
  another origin. A profile that follows redirects on a site whose sign-in page is on
  the origin leaves its path out with `exclude_prefixes`.
- A PDF, or any other answer that is not `text/html`, or, for a Markdown source,
  `text/markdown` or `text/x-markdown`.
- A page whose `Content-Type` header names a character set other than UTF-8, US-ASCII,
  ISO-8859-1 or Windows-1252. A page whose header names none is read as UTF-8, whatever
  its `<meta charset>` says.
- A compressed sitemap file such as `sitemap.xml.gz`, a sitemap file on another origin,
  a sitemap file `robots.txt` disallows, and a sitemap index below the first. A listing
  that leaves a file unread retires nothing.

### What ends a turn and what is counted

| At the origin                                                                                             | Result                                                                                        |
| --------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------- |
| 429, or 503 with `Retry-After`                                                                            | The turn ends `failed` with `rate_limited`.                                                   |
| 500 from `robots.txt` or a sitemap file, another 5xx but the Markdown index's, or a connection that fails | The turn ends `failed` with `upstream_unavailable`.                                           |
| A Markdown index that is not found or fails                                                               | The index is counted in `index_unread`, and each page's source is named by the `suffix` rule. |
| No sitemap at `sitemap_path`                                                                              | Every turn ends `failed` with `upstream_unavailable`.                                         |
| A `sitemap_path` that `robots.txt` disallows                                                              | Every turn ends `failed` with `protocol`.                                                     |
| A page that answers 500, a redirect the reader does not follow, or is not `text/html`                     | The page is counted in `sync.unconverted` and the turn goes on.                               |
| A page over `max_page_bytes`                                                                              | The page is counted in `sync.unconverted_reasons.too_large`.                                  |
| A file of a sitemap index that is not found                                                               | The other files are listed, and the listing retires nothing.                                  |

A turn that failed retires no copy. It is retried from the committed checkpoint, after
six hours at the default full-listing interval.

A page whose text a required regression suite holds is counted `failed` and the turn
goes on; the source's status lists the page with its hash
([read the status](#read-the-status)).

## A table of documents in a team's own ClickHouse

The `table` reader makes a table or a view of a ClickHouse that a team runs itself a
document source: one row is one document. The team fills the table however it likes,
from a feed, an export or a job of its own, and the reader reads it over ClickHouse's
HTTP interface. It writes nothing there, and Loom holds no credential for it: the
password stays in a file on the worker.

The example below reads the [`documents` view](../features/tracker/github-feed.md#issue-documents)
that the tracker feed keeps, so each issue of a repository becomes one searchable
document with its whole text.

### The table

| Column        | Type                                           | Holds                                                                                                                                                                          |
| ------------- | ---------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `id`          | `String`, 1 to 2,048 bytes                     | The document's address within the table, or within its container. A row whose id is empty or longer is not listed and gets no copy.                                            |
| `title`       | `String`                                       | The title. An empty one is replaced by the id.                                                                                                                                 |
| `body`        | `String`                                       | The whole text, plain or Markdown as `body_format` says.                                                                                                                       |
| `link`        | `String`                                       | An `https` link to the document, or `''`. Any other link, and one with a user name, a space or a backslash, is left out.                                                       |
| `updated_at`  | `DateTime` or `DateTime64`, to the millisecond | When the row was last written. The reader lists by it.                                                                                                                         |
| `date`        | a time; optional                               | The document's own date. Without it, `updated_at`.                                                                                                                             |
| `revision`    | `String`; optional                             | What names everything the copy holds, such as a hash of the title, body, link, date and tags: a row whose revision did not change is not read again. Without it, `updated_at`. |
| `tags`        | `Array(String)`; optional                      | The document's tags.                                                                                                                                                           |
| `deleted`     | a number; optional                             | Not 0 for a row whose document is gone.                                                                                                                                        |
| `private`     | a number; optional                             | Not 0 for a row only a restricted audience may read; a `NULL` reads as private.                                                                                                |
| `fresh_until` | a time; optional                               | After the newest of these has passed, the rows are stale.                                                                                                                      |
| `container`   | `String`; optional                             | What splits the table into the items of its sources, such as a repository.                                                                                                     |

The left column is the profile's name for the column; the table names it as it likes.
Every write of a row must move `updated_at` forward, or the edit is listed in the past
and missed until the next full listing. On a `ReplacingMergeTree`, map `updated_at` to
the version column and set `final`.

Each listing statement orders the item's rows by `(updated_at, id)`, and each read
finds one row by its id. A large table needs a sort key or a projection that serves
both, such as `ORDER BY (container, updated_at, id)` with a projection ordered by
`(container, id)`. Without one every statement scans the item's rows, and a statement
that takes 30 seconds ends the turn `failed` with `timeout` or `upstream_unavailable`.

Create a ClickHouse user for the reader that can only read, with `SELECT` on the one
table or view:

```sql
CREATE USER docs_reader IDENTIFIED WITH sha256_password BY '<password>' SETTINGS readonly = 2;
GRANT SELECT ON feed.documents TO docs_reader;
```

`readonly = 2` is required: the user cannot write, and it can still set the limits the
reader puts on each statement. A turn through any other session reads nothing.

### The table profile

```json
{
  "reader": "table",
  "origin": "https://clickhouse.example.com:8443",
  "database": "feed",
  "table": "documents",
  "user": "docs_reader",
  "password_file": "/run/loom-source-sync/credentials/clickhouse-password",
  "namespaces": ["team-docs"],
  "items": ["acme/widgets", "acme/gadgets"],
  "columns": {
    "id": "item_id",
    "title": "title",
    "body": "body",
    "link": "link",
    "updated_at": "changed_at",
    "date": "updated_at",
    "revision": "content_sha256",
    "tags": "tags",
    "deleted": "deleted",
    "private": "is_private",
    "fresh_until": "fresh_until",
    "container": "repository"
  },
  "body_format": "text"
}
```

| Key                     | Value                                                                                                                                           |
| ----------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| `origin`                | The HTTP interface of the ClickHouse, `https://host[:port]`. Required. A profile with a `credential_file` is refused.                           |
| `database`, `table`     | The table or view to read. Required.                                                                                                            |
| `final`                 | Read the table with `FINAL`. Default `false`.                                                                                                   |
| `user`, `password_file` | The ClickHouse user, and an absolute path to a file that holds its password: mode `0400` or `0440`, visible ASCII. Required.                    |
| `namespaces`            | The namespaces a source of this profile may be assigned in. Required.                                                                           |
| `items`                 | The values of the `container` column a source of this profile may read, 1,000 at most. Required with a `container` column, refused without one. |
| `columns`               | The table's column for each name of [the table](#the-table). `id`, `title`, `body`, `link` and `updated_at` are required.                       |
| `body_format`           | `text` or `markdown`: the media type of the upload. Default `text`.                                                                             |
| `allow_private`         | Copy rows marked private. Default `false`.                                                                                                      |
| `allow_private_address` | Ask an origin whose address is private, loopback or link-local. Default `false`.                                                                |
| `page_rows`             | The rows one listing statement names, 1 to 10,000. Default 1,000.                                                                               |

A database, table or column name matches `^[A-Za-z_][A-Za-z0-9_]*$`. A name outside
that pattern, an unknown key and a value outside its range stop the process when it
starts. A profile holds no SQL.

Every key is inside the digest, so the administrator who assigns a source approves the
table, the user, the namespaces, the items and both `allow_` switches with it. A source
is served only in a namespace `namespaces` lists and for an item `items` lists: one
approved profile cannot be pointed at another namespace or another container.

Print the digest as in step 1, then assign one source for each container, with the
container's value as its one item and `--changed-since`, so that it is due every
`LOOM_KNOWLEDGE_SOURCE_SYNC_INTERVAL_SECONDS`:

```bash
loom knowledge source assign --namespace team-docs --name widgets-issues \
  --worker-subject sa:docs-sync --reader table --ref feed --generation 1 \
  --profile-digest <the digest> --selection listed --item acme/widgets --changed-since
```

A profile without a `container` column has one item, `*`: the whole table.

To copy a change at once, call `knowledge.source.sync_now` from the job that fills the
table, after each run. For the tracker feed that is after each `loom tracker-feed sync`.

### What a table turn does

- **It checks the session.** The reader reads the password file, resolves the origin's
  name and reads the session's `readonly` setting. Any value but 2 ends the turn.
- **It checks the table's freshness.** With a `fresh_until` column, the turn ends when
  the newest value among the item's rows has passed, by the clock of the table's
  ClickHouse. What fills the table has stopped, so the rows prove nothing about the
  documents now: nothing is listed and no copy is retired. The worker's log has the
  line `table source is stale` with the source and that newest value. An item with no
  row is not stale.
- **It lists what changed.** Rows are listed in the order of `(updated_at, id)`,
  `page_rows` a statement. A listing by time starts 60 seconds before the newest row an
  earlier listing named, so a row written slightly out of order is not missed. A full
  listing starts at the table's first row. A listing that a turn's end or a failure cut
  goes on from its checkpoint, which holds a time and an id and no text.
- **It reads what changed.** A row whose copy has the row's revision is not read. Any
  other row is read by its id, with the container's value again, and uploaded with its
  title, link, date and tags.
- **It retires what the table marks.** A row marked deleted is reported gone and its
  copy is retired. So is a row marked private, unless the profile sets `allow_private`:
  it is never read, it is not counted as a failure, and the copy of a row that turned
  private is retired by the turn that lists it. A row that is no longer in the table
  loses its copy when a full listing that one turn read from the table's first row to
  its last no longer names it. A listing that took more than one turn retires nothing
  by absence, so a table too large to list in one turn must mark its deleted rows.

A tag of a row is left out of the upload when it is over 64 characters, starts with
`source:`, `source-id:` or `source-kind:` in any case, or comes after the row's 32nd
tag. The row is uploaded with its other tags, and the worker's log counts what was
left out in the line `table source left out tags`.

### The table reader's rules

A test in `source_worker/tests/test_table_reader.py` fails for each of these when it
does not hold.

- **One origin, one address a turn.** Every statement goes to the profile's origin. Its
  name is resolved once a turn, every statement of the turn goes to that address, the
  certificate is verified for the origin's name, and no redirect is followed. An origin
  with a private, loopback or link-local address is not asked unless the profile sets
  `allow_private_address`.
- **Encrypted, except on this machine.** The origin is `https`. An `http` origin is
  admitted only when it is written with a loopback address, and it needs
  `allow_private_address` as any loopback address does.
- **Read-only.** Every statement is a `SELECT` that the reader builds from the
  profile's names. The session is refused unless its `readonly` setting is 2.
- **Values are parameters.** An id, an item and a cursor are sent as query parameters
  that the ClickHouse server parses by their declared type. None is written into a
  statement.
- **Bounded statements.** Each statement that reads the table runs 30 seconds at most
  and answers 64 MiB at most, with overflow mode `throw`. A body over 4,000,000 bytes
  is not read into the worker.
- **The password stays in its file.** It is read at each turn, so replacing the file
  rotates it without a restart, and it is sent in a header, never in a URL.

### What ends a table turn and what is counted

| At the table's ClickHouse                                                                                                                                  | Result                                                                                                        |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| The source's namespace or item is not in the profile                                                                                                       | The turn ends `blocked` with `tool_not_allowed`, before any request. Assign it on a profile that names them.  |
| A session whose `readonly` setting is not 2                                                                                                                | The turn ends `blocked` with `tool_not_allowed`. Set `readonly = 2` on the user, then run `sync_now`.         |
| A password file that cannot be read                                                                                                                        | The turn ends `needs_reconnect`.                                                                              |
| 429, or 503 with `Retry-After`                                                                                                                             | The turn ends `failed` with `rate_limited`.                                                                   |
| A connection that fails, a private address the profile does not allow, any other status that is not 200, an answer that was cut or that an exception ended | The turn ends `failed` with `upstream_unavailable`.                                                           |
| A stale table                                                                                                                                              | The turn ends `failed` with `upstream_unavailable`, and no copy is retired.                                   |
| A wrong password, a missing grant, a column that does not exist                                                                                            | ClickHouse answers an exception: the turn ends `failed` with `upstream_unavailable`.                          |
| An `updated_at` column finer than a millisecond                                                                                                            | The turn ends `failed` with `protocol` at the first row that sorts before the cursor, and no copy is retired. |
| A row whose body is over 4,000,000 bytes                                                                                                                   | The row is counted in `sync.unconverted_reasons.too_large`, and the turn goes on.                             |
| A row whose body is `NULL`                                                                                                                                 | The row is counted in `sync.unconverted`, and the turn goes on.                                               |
| A row whose title, link, date or revision is `NULL`                                                                                                        | The row is imported without that value.                                                                       |

A turn that failed retires no copy and is retried from the committed checkpoint.

## Related

- [Document sources: a source a worker syncs for an agent](../architecture/document-sources.md#a-source-a-worker-syncs-for-an-agent)
- [Document source worker boundary: the sync worker](../architecture/mcp-source-worker-boundary.md#the-sync-worker)
- [A document worker beside an account host](document-worker-beside-a-host.md)
