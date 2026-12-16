# Live connected-source search

`search.query(live=true)` adds an ephemeral section from the asker's own connected
Drive, Notion and Linear registrations. The default is false. Indexed retrieval,
ranking, withholding and paging keep their existing paths; provider results join
only the final response. No provider result becomes an indexed hit or an ingestion
request.

## Authority and publication

The leg requires authenticated operation, mirrored sources enabled, the caller's
existing session-protection promise, a bound request work bag and an active
required request tail. It marks the logical request and HTTP owner before private
account discovery. Account and provider work runs under private diagnostics. A
mark classifies the whole response, including an attempted read that times out;
it does not establish a client protection promise.

The canonical requester selects only active connected registrations in the
search's authorized content namespaces. Shared ingestion credentials and another
person's registrations are excluded. The connected-account resolver checks the
selected source identifier and retains its account generation, owner, corpus and
requester. Provider authorization uses its checked access object, without exposing
credential material to response assembly.

Each selected hit retains its original authority and native corpus membership.
Both are checked before assembly and through the existing request-tail publication
barrier after accounting. Revocation, source replacement, moved items or expired
evidence cannot authorize replacement results. A failed final publication check
refuses the response before its private bytes are sent. These are current read
checks, not an atomic lock on a remote document.

## Work bounds and coverage

One five-second deadline covers account discovery, credential checkout, native
search and final assembly. The leg considers at most three eligible registrations
in namespace/name order and returns at most ten hits in total. Each provider
response is capped at the smaller of 256 KiB and the configured source response
limit. There are no retries or pagination.

The `knowledge_live_search_*` settings can reduce the deadline, registration and
hit counts, response bytes, source item count and Notion ancestor count. Their
defaults are these ceilings; configuration cannot increase them.

Drive uses native full-text search constrained to registered folders, shared
drives or filters. At most four source items are searched. Folder searches cover
direct children even when a registration permits recursive ingestion; explicit
file items have no native file-id search predicate and do not widen the search.
Notion uses native title search and accepts pages only after checking registered
page or database membership, following at most three ancestors. Incomplete
coverage is not evidence that a document does not exist.

Linear uses native document search filtered to at most four registered project
identifiers. It excludes archived documents and comment matches, requests one
bounded page, and checks each document's returned project, archive and trash
state. Final membership checks fetch that document's current state without
replacing the retained title or URL. A missing project identifier never widens
the request to the workspace. Ingestion project slugs alone do not authorize a
live search; the registration must contain a project UUID.

Live search runs only on the first page, without tags, for queries of at most
1,000 characters. It ignores memory retrieval recipes. An unavailable or timed-out
leg contributes no live section and leaves indexed sections unchanged. Cancellation
or failure of indexed search cancels and joins its owned live task.

## Named sources on `knowledge.search`

`knowledge.search` takes `live_sources`: at most three `{namespace, name}` entries, each
named once. It searches those connected sources, in the order given, beside its indexed
search. The answer's `live` section holds `results`, each hit with the `source` the
request named, and `sources`, one outcome per entry in the request's order. A request
that names no source runs no live search, and its answer has no `live` key.
`search.query`'s `live` flag takes no selection; both operations run the same leg, with
the same gates, deadline, hit budget and publication checks.

A named source's namespace is one the request reads: the addressed namespace, an entry
of `namespaces`, or a namespace the fan-out covers. `@me` names the end user's personal
collection, and an outcome repeats the namespace as the request wrote it. The request is
refused with 422 `VALIDATION_FAILED` when its query is over 1,000 characters, or when it
sets a filter on stored chunks (`tags`, `since_seconds`, `since`, `until`, `uri_prefix`,
`session_ids`, `source_classes`, `formats`, `block_types`, `match: "all"`,
`contains`): a live source honours
neither. It is refused the same way when it names one source twice, an end user's `@me`
and the personal collection's own name included.

Each outcome has a `status`, a count of `hits` and a `reason`:

| `status`      | `reason`   | Meaning                                                                                                                                                                       |
| ------------- | ---------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `searched`    |            | The source answered. `hits` counts its results in the section; 0 means it had none.                                                                                           |
| `skipped`     | `kind`     | The source has no live search for this caller: a shared, crawled or worker source, a connection whose documents are not served per reader, or a kind without a native search. |
| `skipped`     | `owner`    | The source is another person's connection.                                                                                                                                    |
| `skipped`     | `inactive` | The caller's own registration is removed or no longer connected.                                                                                                              |
| `skipped`     | `limit`    | More searchable sources were named than `knowledge_live_search_max_sources` allows.                                                                                           |
| `cut_off`     | `hits`     | Earlier sources filled the hit budget, the smaller of `top_k` and `knowledge_live_search_max_hits`, so this one was not asked.                                                |
| `cut_off`     | `time`     | The deadline passed. The section holds no hit.                                                                                                                                |
| `unavailable` |            | The search could not be made, or its hits could not be confirmed. No cause is given.                                                                                          |
| `not_found`   |            | No active source has that name in a namespace the request reads.                                                                                                              |

Every name is classified before the first provider call, so a name that reads
`not_found` or `skipped` keeps that word when the budget or the deadline ends the
search. A source that fails before the deadline reads `unavailable`, and the next one is
asked. One source that never answers costs the request its live hits: at the deadline
the source in flight, every source not yet asked and every source that had answered read
`cut_off` with `time` and `hits: 0`. When the publication check fails before the
deadline, the section holds no hit and every `searched` source reads `unavailable`.

The section's `reason` is set when a gate refuses the whole request. Every outcome then
reads `unavailable`, no store is read and the request is not marked:

- `not_served`: the deployment, the token or the request cannot carry a live search.
  Authentication or mirrored sources are off, an answer token does not mirror, or the
  request has no required tail or work bag.
- `not_declared`: only the client's session protection declaration is missing. While
  mirrored sources are on, both transports refuse an undeclared `knowledge.search` with
  409 `SESSION_PROTECTION_REQUIRED` before the handler runs, so a served client does not
  read this value. The leg keeps its own check and fails closed without the transport.

When the caller's account, registry or session admission cannot be read, every outcome
reads `unavailable` and `reason` is empty.

What an outcome tells a caller is bounded by what the caller already reads.
`not_found` is the one answer, equal in every field, for a name that does not exist and
for a namespace the request does not read. `owner` and `kind` are answered only about a
source in a namespace the request reads, where `knowledge.source.list` already shows
that caller the source with its kind and credential mode. `unavailable` carries no
reason.

A request that names live sources records no unanswered-query row, and a live hit
writes no read receipt: it is in `live.results`, not in `results`, and it is not a
stored document. A request whose selection passes the gates is marked as a whole, so it
records no read receipt for the stored hits in `results` either, whatever its outcomes;
a request a gate refuses is not marked and records them as a request without a selection
does. A build that does not know the field ignores it, names `live_sources`
in `ignored_args` and answers no `live` section, as
[rolling upgrades](rolling-upgrades.md) describes for a request field a newer build
adds.

## Content boundary

The separate `live` section contains bounded identifiers, titles, URLs, provider
names and optional excerpts. On `search.query` the section and each hit carry
`live=true`, and `bodies=none` omits excerpts. On `knowledge.search` each hit carries
its `source`, and the section carries `sources` and `reason`. HTTP, SDK and MCP
responses retain the existing server-owned mirrored classification and
protected-client handling.

Provider data does not enter indexed rankers, search traces, page tokens, served
memory keys, gap contributions, learnings, snapshots, offloads or model prompts.
A live answer suppresses the unanswered-query contribution explicitly. Existing
numeric private request accounting remains required; it contains no live result
identifier, URL, title or content. The operation remains a read, so response replay
storage is not enabled. This path creates no table, stored content or erasure
substrate.

Connected-account authority and deployment protection follow
[document sources](document-sources.md). The user-visible response contract is in
[unified search](../features/unified-search.md).
