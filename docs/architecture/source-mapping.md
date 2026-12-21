# Source read mapping

A read mapping is a JSON document that tells the source worker's mapped reader which
tools of a protocol server list a source's documents, fetch one and show that one was
removed. This page states the format, the three rules that set it apart from the live
read's tool mapping, what the reader answers in each case, the turn in which the sync
engine runs a reader, and how a server's results are recorded as test fixtures.

The reader and the engine are libraries of the worker package. No route of the
[source worker](mcp-source-worker.md) calls them: a live read uses the tool mapping of
the source worker's MCP client (`source_worker/loom_source_worker/mcp_client.py`), which
this format does not replace.

The engine runs a second reader beside the mapped one:
[the sitemap reader](#the-sitemap-reader) reads a public site over HTTPS, with no
mapping and no tool channel.

## Source entry points

- `source_worker/loom_source_worker/mapping.py`: the `Mapping` model, `load`, `digest`
  (the mapping's identity), `definition_digest` (the digest a tool is pinned by) and
  `fill` (an argument template with its values).
- `source_worker/loom_source_worker/mapping_budget.py` (`check`, `MappingRefused`): the
  [complexity budget](#the-complexity-budget) `load` holds a mapping to first.
- `source_worker/loom_source_worker/spec_check.py` (`check_mapping`,
  `check_profile`): the offline checks of `loom-source-sync spec-check` and
  `qualify`, which name each key the format, the budget or the credential rule refuses
  by its JSON path.
- `source_worker/loom_source_worker/jsonpath.py` (`parse`, `select`): the JSON paths of
  [version 2](#version-2).
- `source_worker/loom_source_worker/mapping_read.py`: how the reader reads a result
  through a mapping: its paths, its dates (`date_of`), the revision that carries a link
  (`effective_revision`) and what of a mapping this build runs (`unsupported`).
- `source_worker/loom_source_worker/link_pattern.py` (`check`, `link_id`): the
  `link_pattern` template ([ids, links and moves](#ids-links-and-moves)).
- `source_worker/loom_source_worker/readers/mcp_mapped.py` (`MappedReader`): lists,
  fetches and checks removals through a `ToolCaller`.
- `source_worker/loom_source_worker/readers/sitemap.py` (`SitemapSite`,
  `SitemapReader`): lists a site's sitemap and fetches its pages, and
  `readers/html_text.py` (`to_markdown`): a page's title and text.
- `source_worker/loom_source_worker/readers/table.py` (`TableSource`, `TableReader`):
  lists and fetches the rows of a table over ClickHouse's HTTP interface.
- `source_worker/loom_source_worker/sync_types.py`: `SourceReader`, `ToolCaller`, the
  values they exchange and `ReaderError` with its codes.
- `source_worker/loom_source_worker/sync.py` (`run_turn`, `SyncLimits`, `TurnReport`):
  the sync engine, one turn of one source a call.
- `source_worker/loom_source_worker/sync_binding.py`: `SyncBinding`, the source a claim
  answered, and `SyncBackend`, which supplies its reader.
- `source_worker/loom_source_worker/loom_client.py`: `LoomOps`, the five turn ops, and
  `ToolCallerLoom`, which sends them through the server's generic op tool.
- `source_worker/loom_source_worker/host_backend.py` (`HostBackend`) and `host.py`
  (`run_once`, `HostLimits`, `RunSummary`): the backend and the run of a worker beside
  an account host
  ([the host backend](mcp-source-worker-boundary.md#the-host-backend)).
- `source_worker/qualification/record_mapped.py`: the recorder, and `Replay`, which
  answers a reader from a recording.
- `source_worker/qualification/stand_in_channel.py` (`Channel`, `Stdio`): a stand-in for
  an account host's tool channel over a server started as a local process.
- `source_worker/mappings/wiki.json`: the reference mapping, for an open-source wiki's
  protocol server.

## Invariants

- The reader holds no credential and no organization. The `ToolCaller` it is given is
  its whole reach.
- A mapped tool that is missing from the server's tool list, lacks `readOnlyHint: true`
  or has another digest than the pinned one refuses with `mapping_changed` before any
  call. Nothing is listed or fetched.
- A document is never returned short. A result over a size bound, or one that holds the
  mapping's truncation marker, refuses with `too_large`.
- A result the mapping cannot read refuses with `protocol`. No value is guessed.
- Only values the mapping names reach a call: the document id, the cursor, the time and
  the scope, each at its placeholder.
- The reader reports no absence. A page's `gone` list is empty, and `complete` is true
  only on the last page of an unfiltered listing that the mapping declares complete and
  that one call read from its start.
- `removed` answers `gone` only for the mapped not-found answer, and only when the scope
  answered the same reader before that answer and answers it again after.
- The engine is the only caller of a reader and of the Loom client, and a reader imports
  neither. The engine acts only on the source its claim answered.
- The engine sends one op at a time, holds one document in memory, writes no file, keeps
  no sync state between turns and logs no claim, title or text.
- The engine reports no removal without evidence, and sends no op after a lost claim.

## The format

`load` holds the file to the [complexity budget](#the-complexity-budget), then parses
version 1 or [version 2](#version-2) and refuses a key the format does not name.
`digest` is the SHA-256 of the mapping's canonical JSON, so key order, whitespace and a
key written as `null` do not change it. A fetch without `tags_path` or an
`access_*_path` is hashed without that key, and a key version 2 added is hashed only
when it holds another value than its default, so every version 1 mapping keeps the
digest its sources are approved on, and a version 2 mapping keeps its own when it writes
a default out.

| Key            | Value                                                                                   |
| -------------- | --------------------------------------------------------------------------------------- |
| `version`      | `1` or `2`                                                                              |
| `link_origins` | The `https://host[:port]` origins a returned link may have                              |
| `limits`       | `max_result_bytes`, `max_text_bytes` (at most 4,000,000), `max_pages_per_turn`          |
| `fetch`        | The tool that reads one document                                                        |
| `list`         | The tool that lists the scope; without it the source is its selected items              |
| `removed`      | `mode` (`listing`, `fetch_not_found` or `none`) and, for `fetch_not_found`, `not_found` |
| `denied`       | The answer that means the connection may not read the document                          |

`fetch` and `list` both carry `tool`, `definition_sha256`, `arguments` and `result`.

| `fetch` key                                                                             | Meaning                                                                                            |
| --------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| `id_path`, `text_path`                                                                  | Required for a JSON result, `text_path` only without `fields`; the id must equal the requested one |
| `title_path`, `link_path`, `revision_path`                                              | Optional paths into a JSON result                                                                  |
| `tags_path`                                                                             | Optional path to the list of the document's tags in a JSON result                                  |
| `access_emails_path`, `access_groups_path`, `access_domains_path`, `access_anyone_path` | Optional paths to the document's access list in a JSON result                                      |
| `text_frame` (`start`, `end`)                                                           | In a `text` result, the document is the text between the two markers                               |
| `title_regex`                                                                           | In a `text` result, a pattern with one group for the title                                         |
| `link_template`                                                                         | A link with `{id}` once, used when no other link is known                                          |
| `truncated_marker`                                                                      | Text that marks a result the server cut short                                                      |

`truncated_marker` is searched in the result's text block as the server wrote it. In a
`structured` result it is searched in the canonical JSON of the structured content:
sorted keys, no space after `:` or `,`, and each string JSON-escaped. A flag is written
`"truncated":true`, and a quote inside a string value `\"`.

| `list` key                                                  | Meaning                                                            |
| ----------------------------------------------------------- | ------------------------------------------------------------------ |
| `items_path`                                                | The list of items in the result; empty when the result is the list |
| `id_path`                                                   | The id inside one item                                             |
| `revision_path`, `modified_path`, `title_path`, `link_path` | Optional paths inside one item                                     |
| `next_cursor_path`                                          | The cursor of the next page; no page follows without one           |
| `complete`                                                  | Whether a listing read to its end names every document             |
| `changed_since`                                             | Whether the tool can list only what changed since a time           |

A result that is itself the list has no place for a cursor, so `load` refuses
`next_cursor_path` beside an empty `items_path`.

An optional path of an item (`revision_path`, `modified_path`, `title_path`,
`link_path`) reads as empty when its last key is absent or `null`. A member above the
last key that is absent, `null` or not an object refuses with `protocol`, and so does a
value that is not a string.

`next_cursor_path` is optional along its whole length. A member that is absent or
`null` at any depth means that no page follows, and so does an empty cursor: a server
may leave out the whole member that holds its cursor on a listing's last page. A member
that is present and is not an object where the path goes on, and a cursor that is not a
string, refuse with `protocol`.

A path is a list of object keys, or under version 2 a JSON path. `not_found` and
`denied` are matchers: `is_error` and `text_prefix`. A result matches when its error
flag equals `is_error` and its one text block starts with `text_prefix`. `load` refuses
a mapping whose two matchers could match the same result, so a denial never reads as a
removal.

## The three rules

**A tool is pinned by digest.** `definition_sha256` is the SHA-256 of the canonical JSON
of `{name, inputSchema, outputSchema, readOnlyHint}` as the server's tool list advertises
them. The reader never interprets the schema, so a tool may use any JSON Schema keyword.
The description is left out: it changes without changing the call.

**Arguments are a template.** `arguments` is a JSON object in which a member
`{"$value": "document_id"}`, `"cursor"`, `"since"` or `"scope"` is replaced by that
value, at any depth. A placeholder with no value drops its key. A fetch names
`document_id` and may name `scope`; a listing may name `cursor`, `since` and `scope`.
Version 2 adds `parent`, the item a listing level lists the items of, and `offset`,
`page` and `page_size` for its pagination styles; a live operation names its parameters
as `{"$param": name}`, and a follow-up may name a value of the fetch or the listing as
`{"$from": {"call": "fetch", "path": "$.id"}}`. Nothing else in a call comes from the
upstream or from the registration.

**A result may be plain text.** `result` is `structured` (the result's structured
content), `json_text` (exactly one text block that parses as JSON) or `text` (exactly
one text block, which is the document). A listing is never `text`.

## Version 2

A version 2 mapping (`"version": 2`) needs a worker of the release that added it: an
earlier worker refuses the file, and a host that holds it stops its run. Every version 1
mapping keeps its digest, and loads unless it is over 65,536 bytes or writes a key
twice ([the complexity budget](#the-complexity-budget)). Version 2 adds these keys:

| Key                                                                                                       | Value                                                                                                                                                                                                        |
| --------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `fetch.http`, `list.http`                                                                                 | An HTTP request to the upstream's origin in place of a tool: `method` (`GET`, `HEAD` or `POST`), `path` parts, `query`, `headers`, `body`, `read_post`, `graphql` and `result`. No header names a credential |
| `fetch.modified_path`, `fetch.created_path`, `fetch.author_path`, `list.created_path`, `list.author_path` | The document's dates and author ([dates and authors](#dates-and-authors))                                                                                                                                    |
| `fetch.date_format`, `list.date_format`                                                                   | `iso8601` (the default), `epoch_s` or `epoch_ms`                                                                                                                                                             |
| `fetch.media_type`                                                                                        | `text/plain` (the default), `text/markdown` or `text/html`                                                                                                                                                   |
| `fetch.follow_ups`                                                                                        | Up to 16 calls made for each fetched document, each one hop from the fetch or the listing                                                                                                                    |
| `fetch.tombstone`, `list.tombstone`                                                                       | An item marked removed: the value at `path` equals one of `equals`                                                                                                                                           |
| `list.pagination`                                                                                         | `style` (`cursor`, `offset`, `page_number`, `link_header` or `next_url`), `page_size` (1 to 1,000, 100 by default) and, for `next_url`, `next_url_path`                                                      |
| `list.levels`                                                                                             | Up to two listing levels below the listing, each naming the `parent` it lists                                                                                                                                |
| `list.expired_cursor`                                                                                     | The answer that says a cursor expired                                                                                                                                                                        |
| `list.lag_s`                                                                                              | How many seconds before the newest time the next listing by time starts: 0 to 3,600, 60 by default ([listing](#listing))                                                                                     |
| `error_states`                                                                                            | Up to 16 answers that end a turn as `needs_reconnect`, `rate_limited` or `upstream_disabled`; only `upstream_disabled` names an `action`, of at most 200 characters                                          |
| `link_pattern`                                                                                            | A link with one `{id}` that names the document a link points at ([ids, links and moves](#ids-links-and-moves))                                                                                               |
| `live_ops`                                                                                                | Up to 32 named reads a live query runs, each with its parameter schema and the parameters of a run that must answer (`golden`)                                                                               |
| `pacing`                                                                                                  | The upstream's own rate: `requests_per_second` and `concurrency`                                                                                                                                             |
| `conformance`                                                                                             | The capability words the mapping claims and the recording they are judged on ([qualification](source-contract.md#qualification))                                                                             |
| `fields`                                                                                                  | The field profile each fetched record is read through: `keep` paths and `redact` forms ([field profiles](mcp-source-worker.md#field-profiles))                                                               |

A path is a list of object keys, as in version 1, or a JSON path: `$` followed by at
most 16 segments, each `.name`, `['name']`, `[n]` or `[*]`. Filters, recursion (`..`),
slices, unions and scripts are refused, so reading a path evaluates nothing the upstream
wrote. A JSON path reaches nothing through an absent member or `null`, and a member of
another type where the path goes on refuses with `protocol`. `[*]` reads every member of
an array, as `$.labels[*].name` reads the names of an issue's labels as its tags. Only
the paths that read a list of strings, `tags_path`, `access_emails_path`,
`access_groups_path` and `access_domains_path`, may hold it; the budget refuses `[*]` in
every other path, since each reads one value.

The mapped reader of this release runs the dates and authors, `date_format`, `lag_s`,
the `text/plain` and `text/markdown` media types, JSON paths, the revision a moved link
makes and live operations that call a tool. `mapping_read.unsupported` names each other
feature a mapping uses: `http` (an HTTP call of the fetch, the listing or a live
operation), `follow_ups`, `levels`, `pagination`, `tombstone`, `error_states`,
`expired_cursor`, `pacing` and `text/html`. A host leaves such a mapping out with a
warning that names its file and those features, so no claim names its digest and its
source waits as one with no worker does; the mapped reader refuses it as well, so no
document is read in part. A file the budget or the format refuses stops the host's
run, and the error names the file.

A mapping with `fields` reads each fetched record through its field profile before any
path of the fetch reads it, and a record the profile cannot be applied to refuses with
`profile_refused`, which costs that document and not the turn. `load` refuses a profile
around which the fetch reads: a `text` result, a path of the fetch outside `keep`, and a
redaction at, above or inside a path whose value is read as the upstream holds it: the
`id_path`, the `revision_path`, whose revision would read the same after every edit, so
no edit would be sent, the `modified_path` and `created_path`, and the access paths,
whose list would name `masked` or a bare domain as a reader. The refusal names the
fetch key, as `fetch.modified_path is redacted`. Under a profile `text_path` is optional:
without one the document's text is the profiled record's rendering, one `path: value`
line per kept value, and its media type `text/plain`. A rendering that would write NaN
or an infinity, which a `json_text` result may hold as the token `NaN` or as an
exponent past the float range such as `1e999`, refuses with `protocol`, which costs
that document. The listing gives the document only its id, revision and modified time,
since a listed title, link, author or creation time did not pass the profile. A mapping
without `fields` keeps its digest.
`loom-source-sync spec-check` and `qualify` check the profile as `load` does, and a
refused entry is named `keep[<n>]` or `redact[<n>]`, never by its path. The credential
rules do not read `fields`, in a mapping or a table profile: no request of a mapping
carries its paths, and a table profile's statement carries a kept name only as a column
name, a plain identifier with no space or dash, which can neither hold a scheme and its
token nor start a PEM block. A field named like a credential, which a redaction is for,
is no credential.

A mapping's `conformance` block is qualified by the host backend, over the recording the
block pins, with a reader of the mapping and the credential mode `connected`.
`loom-source-sync qualify --offline --mapping FILE` builds the same subject over the
recording alone, before a host loads the file. A file that loads and holds no
`conformance` block, as every version 1 file does, claims no word: the command exits 0
and prints `spec <digest>  the mapping loads, and holds no conformance block to qualify`
(with `--json`, `{"conformance": null, "spec_digest": "<digest>"}`), and a host loads
the file. A mapping with `fields` prints, after its report, the first record its
recording lists as it would leave the worker: the put's title, link, tags and text, and
what the profile dropped and redacted, or the code that refused it. For a file it cannot
qualify it exits 2 and prints why:

- a line for each key `loom-source-sync spec-check` refuses, which names the file, the
  key's JSON path, the reason and a code
  ([draft and check a spec](../guides/document-worker-as-a-service.md#draft-and-check-a-spec)):
  `budget:<rule>` or `too_large` for the complexity budget, `missing` or `invalid` for
  the format (a key written twice is `$.<key path>: a key written twice (invalid)`),
  and a host's run stops on each of these; `credential_inline` for a credential written
  in the file;
- `this worker does not run <features>`: a host leaves the file out.

`--live` takes no mapping, since a mapping qualifies live on its host's turn. The golden
run of a live operation fills its parameters into the call's `{"$param": name}`
placeholders, and calls the tool only while the upstream advertises it read-only under
the definition the operation pins: otherwise the `live_ops` word fails
`reader:mapping_changed`. The result is read as `result` says, at `result_path` when the
operation names one (a `text` result names none), under the mapping's `limits` and
`denied`, and `result_schema` checks it. In a turn's live stage each run is a step of
the turn's share, as each call of a live reader is.

## The complexity budget

`mapping_budget.check` holds the file to the budget before the model is built. It runs
the rules in this order and raises `MappingRefused` at the first one the file breaks. Its
message names the rule and the key path and never a value, since a file may hold a token
pasted by mistake.

| Rule              | Refuses                                                                                                                                                                                                                                                                                                                                                                                                                               |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `size`            | A file over 65,536 bytes, in either version                                                                                                                                                                                                                                                                                                                                                                                           |
| `version`         | A version 1 file that holds a key, a JSON path or a placeholder version 2 added                                                                                                                                                                                                                                                                                                                                                       |
| `expressions`     | A path outside the JSON path subset, or a `[*]` in a path that reads one value; template syntax (`{{`, `${`, `#{` or `<%`) in a call; a `$` key that is not a placeholder the call may name; a `link_template` without exactly one `{id}`; a `link_pattern` its rules refuse; a parameter schema other than an object of at most 16 bounded properties, or a result schema with a keyword that evaluates, such as `pattern` or `$ref` |
| `read_only`       | A `POST` without `read_post`, a `graphql` call with no query, or a GraphQL document that defines a `mutation` or a `subscription`                                                                                                                                                                                                                                                                                                     |
| `pinned_tools`    | A tool without `definition_sha256`                                                                                                                                                                                                                                                                                                                                                                                                    |
| `follow_up_count` | More than 16 follow-ups                                                                                                                                                                                                                                                                                                                                                                                                               |
| `follow_up_hops`  | A follow-up whose `$from` names a call other than `fetch` or `listing`                                                                                                                                                                                                                                                                                                                                                                |
| `listing_levels`  | More than three listing levels: the listing and two `levels`                                                                                                                                                                                                                                                                                                                                                                          |

A version 1 file is held only to `size`, `version` and unique keys, and the rules after
`version` hold a version 2 file only. A key written twice is refused right after `size`,
as `a key written twice at <key path>`, such as `a key written twice at fetch.arguments.q`.
Under `fields` the key path stops at the object that holds the key, `fields.keep`,
`fields.redact` or `fields`, since a key there is a path of the upstream record; a table
profile's `fields` is named the same way, and so is a key beside `keep` and `redact`,
refused at `fields` as `a field profile holds only keep and redact`.
The GraphQL rule reads the keyword of each operation the document defines at its top
level, after it drops strings, block strings and comments, a comment ending at a line
feed or a carriage return: `query { items(filter: "mutation") { id } }` is a read. This
listing is refused:

```json
"list": {
  "http": {
    "method": "POST",
    "path": ["graphql"],
    "read_post": true,
    "graphql": true,
    "body": { "query": "mutation { delete(id: 1) { ok } }" }
  }
}
```

with `mapping refused by the read_only rule at list.http.body.query`. Each rule refuses
a file like these, which is otherwise a valid version 2 mapping, with the text beside it:

| Rule              | The file holds                                                                                                                             | Refusal                                                                                  |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------- |
| `size`            | 66,560 bytes                                                                                                                               | `mapping refused by the size rule at $`                                                  |
| `version`         | `"version": 1` and `"list": {"created_path": ["created"], ...}`                                                                            | `mapping refused by the version rule at list.created_path`                               |
| `expressions`     | `"list": {"id_path": "$..id", ...}`                                                                                                        | `mapping refused by the expressions rule at list.id_path`                                |
| `expressions`     | `"list": {"id_path": "$.ids[*]", ...}`                                                                                                     | `mapping refused by the expressions rule at list.id_path`                                |
| `expressions`     | `"fetch": {"arguments": {"q": "{{doc}}"}, ...}`                                                                                            | `mapping refused by the expressions rule at fetch.arguments.q`                           |
| `read_only`       | `"list": {"http": {"method": "POST", "path": ["graphql"], ...}}` with no `read_post`                                                       | `mapping refused by the read_only rule at list.http.method`                              |
| `pinned_tools`    | `"fetch": {"follow_ups": [{"name": "comments", "call": {"tool": "get-comments", "arguments": {"page": {"$value": "document_id"}}}}], ...}` | `mapping refused by the pinned_tools rule at fetch.follow_ups[0].call.definition_sha256` |
| `follow_up_count` | 17 entries in `fetch.follow_ups`                                                                                                           | `mapping refused by the follow_up_count rule at fetch.follow_ups`                        |
| `follow_up_hops`  | a second follow-up whose argument `page` is `{"$from": {"call": "first", "path": "$.id"}}`, where `first` is the first follow-up           | `mapping refused by the follow_up_hops rule at fetch.follow_ups[1].call.arguments.page`  |
| `listing_levels`  | three entries in `list.levels`                                                                                                             | `mapping refused by the listing_levels rule at list.levels`                              |

## Ids, links and moves

A document's id is the id the mapping reads, scoped by its source: the same id under two
sources names two documents, each at its own address. Under version 2, when the listing
maps `link_path`, a listed revision carries the item's link as
`<revision>~<the first 16 hex digits of the link's SHA-256>`, and the fetched document's
revision is folded the same way, so the listing and the fetch name one revision. A link
that moved while nothing else changed is then a new revision at the same address: `put`
finds the copy's title, text and tags unchanged and writes its document row alone, with
the new link, and embeds nothing
([what a turn uploads](document-sources.md#a-worker-subjects-turn)). A link off
`link_origins` is no link and moves nothing. A revision that would pass 2,048 bytes with
the link is replaced by its own SHA-256 first. A version 1 mapping's revisions carry no
link.

`link_pattern` is the reverse of `link_template`: a link with one `{id}` that names the
document a link points at. Its rules, in order: at most 512 characters (`size`); an
`http://` or `https://` scheme (`scheme`); exactly one `{id}`, outside the host and its
port, which it may follow directly (`id`); a host and no user name (`host`); no other
brace (`brace`); no `#` (`fragment`). A link names an id when its scheme and host match
in any case and the rest starts with what the pattern holds before `{id}` and ends with
what it holds after. The link's fragment is dropped, and so is its query when the
pattern has no `?`. When `{id}` follows the host directly, the id is the link's path and
query. `source_worker/tests/fixtures/link_pattern_cases.json` holds the cases every copy
of these rules is held to.

## Dates and authors

A document carries its modified time, its creation time and its author apart: no date
fills another, and an absent one stays empty. Under version 2 the fetch reads
`modified_path`, `created_path` and `author_path` first and falls back on the listing's
values. `date_format` says how a date is written: an `iso8601` date is kept as sent and
must carry an offset; `epoch_s` and `epoch_ms` take a whole number, or a string of
digits, and read as ISO 8601 in UTC with `Z`. An absent value, `null`, `""`, `0` and the
epoch instant are no date. A fetched value that is not a date refuses the document with
`protocol`, and a listed modified time that is not one fails the listing, since `since`
is read from it. A listed creation time or author that does not read is empty, since
neither drives the walk, and the fetch's own value stands.

A `put` carries the creation time as `created_at` and the author as `source_author`,
and only to a server whose claim answer lists `put_dates` in `server_features`. The
server stores them in the copy's metadata as `source_created_at` and `source_author`
([what a turn uploads](document-sources.md#a-worker-subjects-turn)). A server whose
claim answer lists no `put_dates` is sent neither; a put such a server serves anyway
names both in `ignored_args`, and the copy gets them at the document's next revision,
since the worker puts nothing for an unchanged document.

## Listing

`list_since(checkpoint, full)` yields pages until the cursor runs out or
`max_pages_per_turn` pages were read. A page's `more` is true while a cursor is pending,
so the last page of a call that stopped at that bound says that more is left. The scope
is the registration's one item, sent through the `scope` placeholder, so one mapping
serves every container of a server. Without `list`, the reader yields the registration's
items as one page that is not complete.

Each page carries a checkpoint: JSON of at most 4,096 bytes that holds the pending
cursor and the listing's times, and no document text. A later call with that checkpoint
resumes the listing at its cursor. Its pages name only the rest of the listing, so its
last page is not `complete`. A cursor too long for the checkpoint refuses with
`protocol`.

When a listing ends and the mapping sets `changed_since`, the checkpoint's `since` is
the newest modified time the listing saw, less the listing's `lag_s` (60 seconds unless
a version 2 mapping sets it): an upstream may list a change a little after the time it
stamps on it. `since` is never later than the time the listing started, less `lag_s`.
The reader reads the wall clock when a listing starts without a cursor and carries that
time in the checkpoint while a cursor is pending. The cap covers two cases:

- A document that is edited after its page was listed, while the listing still runs or
  waits for its next turn. Its new time is after the listing's start, so the next
  listing by time names it.
- An item stamped in the future. It would otherwise move `since` past every later edit.

A newest modified time with no `lag_s` before it, such as a zero time sent for a time
that is not set, refuses with `protocol`. Under version 2 a listed time is read in the
listing's `date_format`, and the epoch instant is no time.

A call with `full` false sends `since` through the `since` placeholder, written in the
listing's `date_format`: a string in ISO 8601 in UTC to the second, or the epoch seconds
or milliseconds as a JSON number. The checkpoint keeps it in ISO 8601. A listing
filtered by time is never `complete`. A call with `full` true lists without the filter
and restarts a filtered listing that was pending.

## Fetch

In a JSON result the id is read at `id_path` and must equal the requested id. In a
`text` result the id is the requested one. The other values fall back in order:

| Value    | Order                                                                                   |
| -------- | --------------------------------------------------------------------------------------- |
| Title    | `title_path`, or `title_regex` on the first 4,096 bytes; the listing; the id            |
| Link     | `link_path`; the listing; `link_template`                                               |
| Revision | `revision_path`; the listing; the SHA-256 of the text                                   |
| Modified | `modified_path` (version 2); the listing                                                |
| Created  | `created_path` (version 2); the listing's `created_path`                                |
| Author   | `author_path` (version 2); the listing's `author_path`                                  |
| Tags     | `tags_path`                                                                             |
| Access   | `access_emails_path`, `access_groups_path`, `access_domains_path`, `access_anyone_path` |

A link that is not `https`, or whose origin is not in `link_origins`, is dropped: the
document has an empty link.

`tags_path` names a list of strings, such as an issue's labels. The document carries
them in the list's order as its tags. A path that is absent at any depth, and a value
that is not a list of strings, give the document no tags and refuse nothing. The reader
does not filter the list: [`put`](document-sources.md#a-worker-subjects-turn) refuses
the document for more than 32 tags, a tag that is empty or over 64 characters, and a
tag that starts with `source:`, `source-id:` or `source-kind:`.

The four access paths read who may open the document upstream: the addresses, the
upstream's group names and the mail domains, each a list of strings, and a boolean for
every signed-in reader. A mapping that names one of them gives each document an access
list, with the time of the fetch that read it as its `checked_at`; a path it leaves out
reads as an empty list, or as `false` for `access_anyone_path`. Unlike `tags_path`, a
named path is required: a value that is absent at any depth, `null`, or of another type
fails the document with `protocol`, so no document is read without its list. The reader
cuts no list: `put` answers `access_missing` with `reason: too_many_entries` for one
past the server's bound. A `text` result names no access path.

```json
"fetch": {
  "tool": "get-page",
  "definition_sha256": "<sha256>",
  "arguments": { "id": { "$value": "document_id" } },
  "result": "structured",
  "id_path": ["id"],
  "text_path": ["body"],
  "access_emails_path": ["sharing", "people"],
  "access_groups_path": ["sharing", "teams"],
  "access_anyone_path": ["sharing", "public"]
}
```

What the engine does with the list is in [access lists](#access-lists).

## Removal

`removed` answers `gone`, `present` or `unknown` and raises nothing. With
`fetch_not_found` it fetches the id: the `not_found` answer is `gone`, a readable
document is `present`. A denial, a timeout, any other error and an unreadable result are
`unknown`, and so is every id under the modes `listing` and `none`, which make no call.

`gone` also needs evidence that the scope still reads, taken after the not-found answer.
A server may answer for what a connection can no longer see as for what is not there,
and a connection may lose the scope in the middle of a turn. The reader reads again what
the scope already gave it:

- When its listing named an item, it calls the listing again, without a cursor or a
  time, and the first page must name an item.
- Otherwise, or when that fails, it fetches the document it read last, through `fetch`
  or a `present` answer, and that document must still read. When that is the document
  asked about, the answer is `unknown`: the reader tries no earlier document.

A reader that has neither listed an item nor read a document answers `unknown`, and so
does one whose evidence no longer reads. A `gone` answer takes at least one call after
the fetch.

## Failure codes

`ReaderError` carries one code and no upstream text.

| Code              | Raised by the reader when                                                      |
| ----------------- | ------------------------------------------------------------------------------ |
| `mapping_changed` | A mapped tool is missing, not read-only or differs from its pinned digest      |
| `too_large`       | A result or text is over its bound, or holds the truncation marker             |
| `denied`          | A result matches `denied`                                                      |
| `protocol`        | Any other error result, a not-found answer to `fetch`, or an unreadable result |
| `timeout`         | A call did not answer by its deadline                                          |

A `ToolCaller` raises the same error for its own failures, with one of the remaining
codes: `reconnect_required`, `access_revoked`, `tool_not_allowed`, `server_off`,
`rate_limited` or `upstream_unavailable`. A caller over an account host's channel also
raises `timeout` for a call the channel timed out and `too_large` for a result the
channel refused for its size
([the host backend](mcp-source-worker-boundary.md#the-host-backend)).

## The sitemap reader

`SitemapReader` reads a public documentation site: the listing is the site's sitemap, a
document is one HTML page or its Markdown source, and the reach is one `https` origin.
It needs no mapping and no `ToolCaller`. `SitemapSite` is its reader class in the
service worker's `READERS`, under the name `sitemap`: it admits a profile and answers a
new `SitemapReader` for each turn. The profile's keys, the network rules and what the
reader does not read are in the
[guide](../guides/document-worker-as-a-service.md#a-public-documentation-site-from-its-sitemap).

**Listing.** `list_since` reads `/robots.txt` and the sitemap, follows a sitemap index
one level, and yields a `Page` for each sitemap file and for each 100 entries of one.
An item is a `<loc>` on the profile's origin that the profile's prefixes and
`robots.txt` leave to the reader: its id is the URL's path and query, its revision the
`<lastmod>`, and its modified time that `<lastmod>` with an offset. Every call lists the
whole sitemap, so `full` changes nothing, and a source of this reader is assigned with
`changed_since` left false. One call reads 50 sitemap files at most and leaves `more`
true on its last page when files are left, so an index of more files is never
`complete`. A sitemap file is a path `robots.txt` must leave to the reader, as a page
is: a disallowed sitemap path raises `protocol` before a request, and a disallowed
file of an index is left unread, as one on another origin is.

The checkpoint is three numbers: the sitemap file, the entry in it and the pages listed
so far. A call that goes on from one reads no file before it, counts `max_pages` from
the number it holds, and is never `complete`. A checkpoint the reader did not write
starts the listing over.

The last page is `complete` when one call read every file from the first, each file
answered 200, parsed to its end, stayed under the reader's bounds and named a page, no
file was left unread, and the listing named fewer than `max_pages` pages. A `gone` list
is always empty.

**Fetch.** With `markdown_alternate`, the page's Markdown source first: one GET with a
Markdown `Accept`, of the page's path with `root_document` or `suffix` added. A 200 in
a Markdown media type within `max_page_bytes` is the document, its text as sent and its
title the first level-one heading outside a fence; every other answer that does not end
the turn, a 500, a redirect and a compressed answer included, leaves the page to be
read. In `llms_txt` mode the index is read once a turn, for the sources it links on the
origin: a page whose source in its own form the index does not link, but whose source
in the other form it does (`<page>/<root_document>` for a page that does not end in
`/`, `<page><suffix>` without the closing `/` for one that does), reads that one. No
page is listed from the index, and an index that is not found or fails, a 5xx included,
links nothing. Then one GET of the page. With `follow_redirects: same_origin`, a 301,
302, 303, 307 or 308 whose `Location` resolves to a path of the origin that the
profile's prefixes and `robots.txt` admit is read as a listed page is, its Markdown
source first, at the same pinned address; the document's id and link are that path. The
reader is then a `FollowsMoves`: `follows_moves` answers true, and `moved_to` answers
the path a page's followed redirect named, also when the page failed there, unless
that path answered 404 or 410 or redirected again. `locate` follows a page's redirect
the same way from the page's own answers alone: one GET that reads no body, one more
at the path a redirect names, and no Markdown source. A redirect
to another origin, to a path not admitted, or to a second redirect refuses with
`protocol`, as does every redirect under `never`. A status other
than 200, a 500 included, a body that is not `text/html` and a `Content-Type` character
set other than UTF-8, US-ASCII, ISO-8859-1 or Windows-1252 refuse with `protocol`; a
body over `max_page_bytes` refuses with `too_large`. `to_markdown` gives the title and
the text. With `drop_leading_blockquote_prefix`, a quoted block at the top of a
Markdown source, after blank lines and one level-one heading, whose first line starts
with the prefix is removed with the blank lines after it, before the revision is taken.
The conversion writes no `>` for a quote, so the rule never reads a page's HTML, and
`_Config` refuses the prefix without `markdown_alternate`. A list
item is indented by the lists around it, eight levels at most, so the text stays within
a small multiple of the page's size. The revision is the listed `<lastmod>`, and the
SHA-256 of the text when the listing gave none. The document's media type is
`text/markdown`. Its tags are `path:<segment>` for each of the first `path_tag_segments`
segments of its path, in lower case, without a segment whose tag would be over 64
characters: none at the profile's default of 0.

**Report.** `options` answers the profile's options a person reads on the source, the
prefix lists and the note's text left out, and `counters` the turn's counts above 0:
Markdown sources read and fallen back from, index links to another origin and an
index not read, redirects followed and refused by cause, pages `locate` was asked
about and leading notes removed. A reader with both
methods is a `ReportsOptions`, and the engine sends what they answer with the turn's
last commit.

**Removal.** `removed` answers `gone` for a page that answers 404 or 410, when this
reader's listing read the sitemap before that answer and the sitemap answers again
after it. A reader that listed nothing, any other status and every failure but a rate
limit answer `unknown`, and a 200 answers `present`. A rate limit of the page or of the
sitemap raises `rate_limited`, which ends the turn as at any step.

**Failures.** A 429, or a 503 with `Retry-After`, raises `rate_limited`. Any other 5xx
but a page's or a Markdown source's 500 and any of the index's, a connection that fails,
a name that resolves to no public address and a sitemap path that serves no sitemap
raise `upstream_unavailable`. A page's 500
is that page's failure: `fetch` raises `protocol`, which the engine counts against the
page, so a page that fails on every turn does not hold the pages after it. A sitemap
with a document type declaration or an entity declaration, and a `robots.txt` that
redirects or is over its bound, raise `protocol`.

**Construction.** `SitemapSite(profile)` is what the worker calls, and it is called
with nothing else: requests go through a transport that reads no proxy setting, the
name is resolved by `resolve_public_address`, which answers only when every address of
the name is public, and the delay is the event loop's sleep. The keyword arguments
`transport`, `resolve`, `sleep` and `files_per_call` replace those for a test. No
profile key, setting or environment variable reaches them, and the reader checks the
resolved address itself, so a resolver that answers a private address is refused too.
The class builds its transport on the first turn, and `SitemapSite.aclose`, which the
service backend awaits when it closes, closes that transport; one passed in stays
open.

## The table reader

`TableReader` reads a table or a view of a ClickHouse that a team runs itself, over
that server's HTTP interface: a document is one row, and the reach is one origin, one
table and the columns the profile maps. It needs no mapping and no `ToolCaller`.
`TableSource` is its reader class in the service worker's `READERS`, under the name
`table`: it admits a profile and answers a new `TableReader` for each turn. The
profile's keys and the reader's rules are in the
[guide](../guides/document-worker-as-a-service.md#a-table-of-documents-in-a-teams-own-clickhouse).

One reader over a table serves every source a team can write into a table, so no
vendor needs a connector of its own. The team's job owns the upstream's API, its
credential and its schedule; the reader owns only the copy.

**Binding.** A profile names the namespaces it serves and, with a `container` column,
the values of that column it serves; both are inside the digest an administrator
approves. `TableSource.reader` raises `tool_not_allowed` before any request for a
binding in another namespace, for one whose single item is not one of those values,
and for a `selected` source. Without a `container` column the only item is `*`. The
assignment alone therefore cannot point an approved profile at another namespace or
another container.

**Statements.** The statements are built once, when the profile is loaded, from the
profile's database, table and column names, each of which matches
`^[A-Za-z_][A-Za-z0-9_]*$`. A column is written with its database and table, so a
column named as one of a statement's aliases still reads as the column. Every value is
a query parameter that the ClickHouse server parses by its declared type
(`{id:String}`), sent escaped beside the statement and never written into it. Each
request that reads the table sets `max_execution_time`, `max_result_rows` and
`max_result_bytes` with the overflow modes `throw`. Every request asks for
`FORMAT JSON`, whose answer parses only when it was written to its end and whose
`rows` must equal the rows it holds.

**Session.** A turn's first statement reads the session's `readonly` setting. 2 is the
only value that goes on: 0 is a user that can write, and 1 is a user that cannot set
the limits above. That statement sets none of them, so a session at 1 answers it and
is refused with `tool_not_allowed`. The password is read from the profile's file
before that statement and sent in the `X-ClickHouse-Key` header.

**Listing.** With a `fresh_until` column, `list_since` first asks whether the newest
value among the item's rows has passed by the server's clock, and raises
`upstream_unavailable` when it has. It then yields a `Page` for each statement:

```sql
SELECT <id>, <updated_at> [, <revision>, <deleted>, <private>]
FROM <database>.<table> [FINAL]
WHERE (<updated_at>, <id>) > ({at:DateTime64(3)}, {id:String}) [AND <container> = {item:String}]
ORDER BY <updated_at>, <id> LIMIT {page_rows:UInt32}
```

The statement also keeps only rows whose id is 1 to 2,048 bytes. The cursor is the
pair, so rows that share one time are each listed once. Its time is sent as seconds
since 1970 with a fraction, which reads the same in every time zone. A row marked
deleted, or marked private under a profile without `allow_private`, is in the page's
`gone` list and not among its items, so the engine never fetches it and retires the
copy it holds. A private mark that is `NULL` reads as private. An item's revision is
the `revision` column, and the row's time when the profile maps none. A revision that
is not UTF-8 is listed as none, so the engine fetches the row and the fetch refuses it.

The checkpoint is a time, an id and two flags: whether the listing has pages left, and
whether it began at the table's start. The id is held in base64, so the checkpoint of
an id of 2,048 bytes fits a commit whatever characters the id holds. A listed row
without a time or an id raises `upstream_unavailable`, because no cursor can pass it. A
`full` call starts at the table's start,
unless its checkpoint is an unfinished listing that began there, which it goes on
with. Any other call goes on with an unfinished listing, or starts 60 seconds before
the time of a finished one. The last page is `complete` only when one call read the
listing from the table's start to a page shorter than `page_rows`. One call lists 1,000
pages at most and leaves `more` true on its last page when rows are left. A row that
sorts before the cursor, as a time column finer than a millisecond causes, raises
`protocol`: the cursor holds milliseconds, so no later page would name that row. A
full page that does not move the cursor raises `protocol` too.

**Fetch.** One statement by the row's id, with the container predicate repeated, which
reads the deleted and private marks again: no row, a row that is marked and a row whose
body is `NULL` refuse with `protocol`, which costs the one document. A row whose text
or revision, or the title, link or a tag the reader keeps, holds half of a surrogate
pair is not UTF-8 and refuses with `protocol` too. A title, link, date or revision that
is `NULL`, and a date before 1970, read as none. The statement answers an empty body
for a row over 4,000,000 bytes, and `fetch` raises `too_large`. The document's date is
the `date` column, and the row's time when the profile maps none; its media type
follows `body_format`. Its tags are the row's, without a tag over 64 characters, a tag
that starts with a prefix the put sets itself, and any tag after the 32nd.

**Field profile.** A profile with `fields` reads a row as the record of the columns its
keep paths name, each a plain column name: the fetch statement selects those columns
and no other content column, and reads the row's time, date, revision and marks as a
profile without `fields` does. The record goes through the
[field profile](mcp-source-worker.md#field-profiles), and the copy's title, link, tags
and text are its columns of the names the profile maps, after the redactions. The text
is the record's rendering when the body column is not kept as text. A row the profile
cannot be applied to raises `profile_refused`, which costs the one document.
`loom-source-sync spec-check --profile` checks the field profile as the reader does.

**Removal.** `removed` answers `gone` for a row the table marks deleted or private,
when this reader's listing read a page before it. A row that is absent by its id
answers `unknown`: only a complete listing shows absence. Every failure but a rate
limit answers `unknown`; a rate limit raises `rate_limited`, which ends the turn as at
any step.

**Failures.** A 429, or a 503 with `Retry-After`, raises `rate_limited`. A connection
that fails, any other status that is not 200, a redirect, a compressed answer, an
answer that does not parse to its end or carries an exception, a name that resolves to
no address the profile allows, and an `http` origin at an address that is not this
machine's raise `upstream_unavailable`. A password file that cannot be read raises
`reconnect_required`. None of these retires a copy.

**Construction.** `TableSource(profile)` is what the worker calls. Statements go
through a transport that reads no proxy setting. The name is resolved by
`resolve_public_address`, or by the system's resolver when the profile sets
`allow_private_address`, and the reader checks the resolved address against the
profile itself. The keyword arguments `transport`, `resolve` and `pages_per_call`
replace those for a test. The reader keeps nothing on the worker's disk: its
checkpoint is the turn's state in Loom.

## The engine's turn

`run_turn(loom, backend, readers=..., digests=..., limits=..., now=...)` runs one turn of
one source and answers a `TurnReport`. It uses the four turn ops:
[`knowledge.source.worker.claim`](../reference/operations/knowledge.md#knowledgesourceworkerclaim),
[`.stored`](../reference/operations/knowledge.md#knowledgesourceworkerstored),
[`.put`](../reference/operations/knowledge.md#knowledgesourceworkerput) and
[`.commit`](../reference/operations/knowledge.md#knowledgesourceworkercommit).

- `loom` is a `LoomOps`. `ToolCallerLoom` sends each op as `{"op": ..., "arguments": ...}`
  through the server's generic op tool, so a worker beside an account host reaches Loom
  through the host's tool channel alone. That tool leaves an empty string or list out of
  an answer, so the engine reads a missing one as empty.
- `ToolCallerLoom` is given `call_tool`, which answers the tool's result. The server
  answers a refusal as an error result, and a failure it names, such as
  `MODEL_CALL_DEFERRED`, as a JSON-RPC error whose `data` holds the `code` and
  `retry_after_s`. `call_tool` answers that JSON-RPC error as an error result with the
  `data` as its structured content, so both reach the client in one shape. It raises
  `ReaderError` for any other failure of the channel.
- `backend` is a `SyncBackend`: it holds the connection and gives the engine a reader.
- `now` reads the clock the readers' deadlines are measured on.
- `wall` reads the time of day, `time.time` by default, which the age of a stored
  access list is measured on.

A turn, in order:

1. **Claim.** `claim` names the readers and the profile digests the worker holds. An
   answer of `none` ends the call with the wait and the sources that wait for a person.
   A server that does not serve the ops ends it with `unavailable`: no other op is sent,
   and the engine logs one line a day in a process.
2. **Bind.** `backend.bind` is given a `SyncBinding` built from the claimed source. A
   refusal is committed as the turn's `error` with `done`, and nothing is read.
3. **Stored.** The engine reads every page of `stored`: per document id, the copy's
   revision, whether it is searchable and when its access list was read.
4. **List.** `list_since` is given the claim's checkpoint and `full`. A listed document
   whose copy is searchable and has the listed revision is skipped, unless a mirrored
   source's list is due again ([access lists](#access-lists)). Any other is
   fetched, and uploaded with `put` unless its copy is searchable and has the fetched
   revision. A document the reader fetched under another id, a page that redirected, is
   compared with the copy at that id and never with the listed id's; once the source
   holds it at its revision, the listed id's copy is reported `gone`, and the full
   listing's absence check counts the new id as listed. A new id on the exclusion list
   is not uploaded, and the listed id's copy is reported `gone` at once. A text over
   64 KiB is sent as one gzip member. A `put` declares the document's `mime_type`,
   `text/plain` unless the reader set `text/markdown`, and carries the document's
   `tags`. A `put` the server refuses for the one document, as for a tag it does not
   store, is counted `failed`. Before each `put` the engine asks `backend.still_bound`;
   `false` ends the turn with `reconnect_required`. After each page, one `commit`
   carries the next `seq`, the page's checkpoint and the counts so far.
5. **Bounds.** The turn stops reading after `SyncLimits.documents_per_turn` uploads (40),
   or 30 seconds before the claim ends, also when that time cuts a reader's request
   after a commit of the turn landed. The page that was cut is not committed, so the
   next turn lists it again, and the turn ends with `listing: partial`. A reader that
   stops at its own bound leaves `more` true on its last page. That page is committed,
   and the turn ends with `listing: partial` too, so the source is due again at once and
   the next turn goes on from the cursor. Time that ends once the listing's last page
   is committed cuts no page: the listing is complete, and only the absence check that
   follows it is cut.
6. **Removals.** A page's observations ride its commits, at most 40 a commit, and the
   page's checkpoint is committed with the last of them. A commit that fails moves no
   cursor: the last commit carries the checkpoint of the last commit that landed, so the
   next turn lists that page, and reports its removals, again. `absent` observations
   follow the last page.
7. **Done.** The last commit is `done`, with `listing: complete` when the listing reached
   its end and, when the turn failed, its `error`. From a bound reader that is a
   `ReportsOptions` it also carries `reader_options` and `reader_stats`, and it carries
   `absence_cut` when the turn's time cut the absence check and `absence_checked` when
   that check ran to its end; a server that does not read them names them in
   `ignored_args` and records the rest.

The engine reports a removal only for a copy the source holds, and only on evidence:

| Observation | Evidence                                                                                                                                                                     |
| ----------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `gone`      | A page's `gone` list names the id, its fetch failed with `protocol` and `removed` answered so, or its fetch answered the document under another id that the source now holds |
| `denied`    | Its fetch failed with `denied`                                                                                                                                               |
| `absent`    | A listing that this turn read whole, of a `listed` source in a `full` turn, did not name the id                                                                              |

A reader that is a `FollowsMoves`, and whose `follows_moves` answers true, may fetch a
listed document under an id the listing does not name, and only the upstream tells
which. The absence check counts each id a fetch named as listed, and a fetch that
failed after the move still names the id through `moved_to`. After `over_cap` or
`over_budget` a listed document that holds no copy is not fetched. When a full listing
leaves a copy unnamed, the engine asks the reader's `locate` about those documents, one
at a time in listing order, and counts each id it names as listed, until no unnamed
copy is left. A document that `over_cap` kept out and that lives at such an id also
counts `over_cap_moved`: the copy there stays as it was made.

The absence check, the read of every copy and those questions, follows what the source
holds and lists and not what the turn stores, so the turn's deadline bounds it. A turn
whose time ends before the check reported a copy reports no `absent` and still ends
`complete`, whether the time ended by the commit of the listing's last page, inside the
read or at a question. The listing named every document, and a turn due again at once
would list the source from its start and run out of time at the same place. Its last
commit carries `absence_cut`, so the server reads the listing as no evidence about the
copies it did not name: a retirement the share guard holds stays held, and the source's
`sync.cut_reason` is `absence_check`. The turn still answers its request, an acceptance
included, and the source waits its interval: a request kept for the next turn would
start it at once, to be cut at the same place. The commit op refuses `absence_cut` on a
commit that is not `done`, on a listing that runs no absence check (one an `absent`
observation is refused on), and on a turn that reported a copy `absent`.

A listing is read whole when one call of `list_since` read it from its start to its
end, its last page is `complete` and it named at least one document. A time-out, a
listing that was cut, a listing that is not `complete` and an empty listing report
nothing. A turn that goes on from a pending cursor reports no absence either: its pages
name only the rest of the listing, and the engine keeps nothing of the turn before it.
Only a turn whose check ran to its end says so on its last commit (`absence_checked`),
so the server takes no other complete listing as one that judged every copy it did not
name.
A `full` turn that starts from the checkpoint a finished listing left starts the listing
over, so each such turn can read it whole.

A `listed` source whose full listing does not fit one turn therefore reports no
`absent`: a document that left its listing keeps its copy until a full turn reads the
listing in one call.

What is counted and what ends the turn:

| Event                                                                                                          | Result                                                                                           |
| -------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------ |
| A fetch fails with `protocol` or `denied`, or `put` is refused with `SOURCE_ADDRESS_TAKEN` or as invalid input | `failed` counts the document and the turn goes on                                                |
| A fetch fails with `too_large`, `put` answers `too_large`, or the `put` is over `SyncLimits.max_put_bytes`     | `too_large` counts the document and the turn goes on; a `put` over the bound is not sent         |
| `put` answers `over_cap`                                                                                       | `over_cap` counts it and each later document with no copy, which is not fetched and gets no put  |
| `put` answers `over_budget`                                                                                    | `over_budget` counts it and each later document that needs an upload; no `put` is sent           |
| `put` answers `access_missing`                                                                                 | `access_missing` counts it and the turn goes on                                                  |
| A fetched document carries an access list and the claim answer does not list `access_lists`                    | `withheld_n1` counts it and no `put` is sent                                                     |
| `bind`, the listing or a fetch fails with any other code that a commit's `error` can name                      | The turn ends with that `error` and `listing: partial`                                           |
| `bind` or the listing fails with `too_large` or `denied`                                                       | The turn ends with `protocol`                                                                    |
| An op answers what the engine does not know, or is refused with another code                                   | The turn ends with `internal`                                                                    |
| An op is answered `RATE_LIMITED`, or a `put` is answered `MODEL_CALL_DEFERRED`                                 | The client waits `retry_after_s` once; a second answer, or a wait over 60 seconds, ends the turn |
| An op is answered `CLAIM_LOST`                                                                                 | No further op is sent                                                                            |
| An op after the claim is answered `UNKNOWN_OP`                                                                 | No further op is sent, the turn's last commit included; the claim ends by its age                |

A `timeout` at or past the turn's deadline, once a commit of the turn landed, is the
bound of step 5, not a failure. Before any commit it ends the turn with `timeout`, so a
request that never answers backs the source off instead of cutting every turn at the
same place.
A fetched text that is not UTF-8 also counts its document `failed`. After `over_cap` and
`over_budget` the turn still updates what it can, reports removals and ends without an
error. When an answer that asks for a wait ends the turn, the last commit has
`listing: partial` and no error, so the next claim goes on from the checkpoint. While
builds are replaced, one build may serve the claim and an older one answer a later op
as unknown. That says nothing about the source, so the turn stops without its last
commit and the source keeps its status.
`SyncLimits.max_put_bytes` is the longest `put` the backend's channel carries, measured
as the JSON of the op's arguments; a backend with no cap leaves it unset.

The engine keeps nothing between turns. A turn that stops anywhere, a killed process
included, is resumed by the next claim from the last committed checkpoint. A document
uploaded before the stop is skipped from `stored`, or its `put` answers `unchanged`.

### Access lists

A reader may fetch a document with its upstream's access list (`SyncDocument.access`):
the mapped reader does when its mapping names an access path. Where the list goes
depends on two words of the claim: `access_lists` among the claim answer's
`server_features`, which a server lists once it stores the list a `put` carries, and
the turn's `access`
([access lists on worker uploads](access-lists.md)).

| `server_features` | Turn's `access` | A document with a list          | A document without        |
| ----------------- | --------------- | ------------------------------- | ------------------------- |
| no `access_lists` | any             | not sent, counted `withheld_n1` | uploaded                  |
| `access_lists`    | `namespace`     | uploaded without its list       | uploaded                  |
| `access_lists`    | `mirrored`      | uploaded with its list          | answered `access_missing` |

A server that stores no list would keep the copy for every reader of the namespace, so
the engine never sends it a document that carries one: the document is counted once a
turn and nothing is stored. The engine reads the word from the claim answer's one list
and from nothing else; an answer without the list, from an older server, lists nothing.
A namespace source's readers are the namespace's, as its namespace admin chose, so its
uploads carry no list. A `put` of a mirrored source carries every field of the list,
and the list counts toward `SyncLimits.max_put_bytes`.

A mirrored source's copy is trusted only while its list is younger than the turn's
`permission_lag_bound_s`, and every mirrored turn lists every document. A copy whose
list was read more than half the bound ago, by the `wall` clock, or that `stored`
answers with no `access_checked_at`, is not skipped at the listed revision: the
document is fetched and sent again, and the server writes the new list to the copy
alone and answers `unchanged`. On a mirrored turn such an answer spends none of
`documents_per_turn`, so refreshing the lists of a large source is bounded by the turn's
time and not by its upload count. A namespace turn skips a copy at the listed revision
whatever its list's age.

`source_worker/tests/test_sync_engine.py` runs the engine against a scripted reader and a
scripted server, which checks every request against
`source_worker/tests/fixtures/worker_ops.json`: the JSON Schemas of the five ops.
`tests/unit/test_source_worker_wire_fixture.py` fails when that file differs from the op
models, and rewrites it when run with `LOOM_UPDATE_WORKER_OPS_FIXTURE=1`.

## Recording fixtures

`source_worker/qualification/record_mapped.py` records a server through a `ToolCaller`,
so a person runs it where the connection lives and no credential leaves that place. CI
never runs it.

```bash
python source_worker/qualification/record_mapped.py \
  --caller package.module:factory --mapping mapping.json \
  --out source_worker/tests/fixtures/mapped/<server id> \
  --scope <id> --empty-scope <id> --document <id> --missing <id> --truncated <id> \
  --denied <id> --name "<a workspace or person name>"
```

`factory()` returns the `ToolCaller`. The mapping is one the mapped reader runs: the
recorder records tool calls, so a mapping with an HTTP call or another feature
`unsupported` names is refused. The scope must list in exactly two pages, and the
listing of what changed since must fit one page: the recorder stops otherwise, because
a recording holds one call of that listing. The recorder writes the mapped tools'
definitions (`tools.json`), one file a call (`list_first`, `list_second`,
`list_changed`, `list_empty`, `fetch`, `fetch_missing`, `fetch_truncated`,
`fetch_denied`), each with the call's name, arguments and result, and `expected.json`:
per document its id, title, link, revision, modified time and, for the fetched one, the
SHA-256 of its text.

Before anything is written, every upstream id, every cursor and every name given with
`--name` is replaced by a neutral value such as `doc-0001`, the same wherever it recurs.
A UUID is found in either spelling. Any other value is replaced as written and as a
link spells it: with `_` for a space, percent-encoded, or both. A number is never
replaced, so a server that names its rows by number is recorded from a workspace made
for the recording. The recorder stops when a call still holds one of the values in one
of those spellings. Tool
definitions are written as advertised, parameter descriptions included and without the
tool's own description, because their digest is what a mapping pins. Run `make format`
on the written files before committing them.

**Conformance fixtures.** The conformance harness
([qualification](source-contract.md#qualification)) replays a fixtures directory: a
`manifest.json` and one directory an epoch, `e0` for the upstream before a few seeded
changes and `e1` after them. `--epoch e0 --epoch e1` records the epochs in turn into
`<out>/<epoch>/`, waiting for Enter after `e0` while the changes are made, and replaces
values once for the whole run: a document keeps its neutral value in `e1` when one
listed before it was deleted, so the manifest's `expect` (the listed ids, the edited,
deleted and unchanged documents, the grants) names each document by one value. The
harness reads every `{name, arguments, result}` file of an epoch and answers a call by
its tool name and canonical arguments; `tools.json` and `expected.json` are not
exchanges. An HTTP reader's fixtures hold one `{"request": {"method", "path", "query",
"body"}, "response": {"status", "headers", "body"}}` file an exchange instead, answered
by method, path, sorted query and body.
`loom-source-sync qualify --fixtures-digest <dir>` prints the digest the block pins.

`source_worker/tests/test_mapping_proof.py` replays two recordings through `Replay`,
which refuses a call the recording does not hold:

- `source_worker/tests/fixtures/mapped/example/` is built by hand for a made-up server.
- `source_worker/tests/fixtures/mapped/wiki/` holds what an open-source wiki's protocol
  server answered for a wiki of made-up pages. `source_worker/mappings/wiki.json`, the
  reference mapping, reads it. The directory's `README.md` says how to repeat the
  recording.

`source_worker/qualification/stand_in_channel.py` is the `ToolCaller` of the second
recording. `Channel` stands between the reader and a server as an account host's
channel does: it lists the server's tools as advertised, and it raises `too_large` for
a result over its cap, `reconnect_required` when the account needs a sign-in,
`server_off` when the server is not enabled and `tool_not_allowed` for a tool the
host's policy refuses. `Stdio` starts the server as a local process. The proof test
puts `Channel` in each of those states over the recording, and the reader raises the
channel's code unchanged. The package never imports the module.

`source_worker/tests/test_reader_contract.py` holds the rules every reader keeps.

## Related

- [MCP source worker](mcp-source-worker.md)
- [Document sources](document-sources.md)
