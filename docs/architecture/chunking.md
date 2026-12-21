# Document chunking

A knowledge document is cut into windows sized in the serving embedder's tokens, by the
document's content class, with each window's context counted in, so no window passes the
embedder's input limit and none is cut or refused when it is embedded. This page covers
how a document is classed, how a window is planned, the settings that size it and what
happens when the embedder changes.

## Content classes

A document's class is judged once per write from its discussion kind, its format, its
file name, its media type and the first 20,000 characters of its text
(`server/knowledge/domain/content_class.py`). The file name and media type are the ones
the version stores for its original, else its `source_uri` stands as the name, so a write,
an ingest, a re-cut and `namespace.tune` give one stored document the same class:

| Class        | A document is in it when                                                                                             |
| ------------ | -------------------------------------------------------------------------------------------------------------------- |
| `chat`       | its metadata names a chat thread                                                                                     |
| `transcript` | its metadata names a meeting transcript                                                                              |
| `tables`     | its format is CSV, XLSX or Parquet, or its text is JSON                                                              |
| `code`       | its format is SQL or TOML, its file name has a code extension (`.py`, `.ts`, `.go`, `.yaml`, …) or a code media type |
| `tables`     | at least 60% of two or more lines are table rows                                                                     |
| `prose`      | none of the above                                                                                                    |
| `cjk`        | at least 30% of the letters of its head are Chinese, Japanese or Korean                                              |

Of the rows above `cjk`, the first that matches decides, so a file declared as code is
code whatever its lines look like. A table row is a line that starts with `|`, holds two
or more tabs after its indentation, or holds two or more commas, as many as the first
line. A discussion is classed from its kind alone, without reading its turns.

**Mixed script.** CJK text in a structural class (a table of CJK cells, a CJK chat)
takes whichever of `cjk` and that class has the smaller window, the structural class on a
tie: a window that fits the denser text fits the other. CJK prose is `cjk`.

## Windows in the embedder's tokens

`window_plan` (`server/knowledge/domain/chunking.py`) cuts a text into windows that cover
it with no gap:

- **Budget.** A window holds at most its class's setting, and at most the embedder's
  input limit less 10% (`WINDOW_MARGIN`), as Loom's count and the provider's can differ by
  a few tokens. The budget is never under 32 tokens. An embedder that states no limit
  bounds nothing but the setting.
- **Context included.** A window is counted as it is embedded: its context (the
  document's title, its description, the section's heading path and, for a chat or a
  transcript, the speakers line) then a blank line, then its text. A context longer than
  half the budget is cut, with the truncation mark, to half, so every window has room for
  text; the cut context is the one stored and embedded.
- **The end.** The longest end that fits is found with a probe at the window's expected
  length (from the characters per token of the window before), a gallop away from it and
  a bisection. A count can drop as text grows (subword merges), so only an end a count
  proved to fit is taken. The end then steps back, within 15% of the window's length, to
  just past the last blank line there, else the last line end, sentence end, space or CJK
  comma, in that order.
- **The next start.** The next window starts `knowledge_window_stride_share` of this
  window's length later (0.82 by default; 1.0 leaves no overlap), moved past the word it
  would split when a space is within reach.

The windows of each section are planned on their own, so no window mixes two sections;
a document with no headings is windowed over its whole text, and an empty document is one
empty chunk that carries its context. A passage the original file hid is windowed on its
own, so a chunk is wholly hidden or wholly visible
([hidden text](document-extraction.md#hidden-text)).

**Extracted files.** An ingested file's blocks are packed by the same budget
(`chunk_artifact`, [structural chunks](document-extraction.md#structural-chunks)):
consecutive blocks under one parent pack while their text and context fit, a block of
its own (a SQL statement, a heading with no text) stays alone, and a block longer than a
window is planned with `window_plan`.

**What a chunk records.** Each chunk stores its context and text apart, and its
`chunk_metadata` carries its `content_class` and its `tokens` (the count of its context
and text), beside its section path, depth and ordinal, and for a chat or a transcript the
`speakers` it holds. `loom.knowledge.windows` counts the windows of each stored document
version, by `content_class`, once its row is in
([telemetry](../features/observability/telemetry.md)).

## Turn-snapped windows

A chat or a meeting transcript with a turn map
([discussion contract](discussion-contract.md#items-and-turns)) is windowed in whole
turns instead of at text boundaries:

- **Units.** Each section, and each passage apart, is cut at its turns' starts: a turn
  with the text after it up to the next turn's start (the blank lines or a date line
  between two turns), and the text before the first turn as a unit with no speaker. A
  turn that crosses a section's or a passage's edge is clipped to it, so a chat rendered
  under day headings snaps inside each day. A window therefore starts at a turn's start,
  or at the section's or passage's, and ends at the next turn's start, a turn's end or
  the section's end.
- **The end.** A window takes as many whole units as fit its budget, found with the same
  probe, gallop and bisection as text windows, counted in units.
- **The next start.** The next window starts `knowledge_window_stride_share` of this
  window's units later, at least one unit: 0.5 over six turns steps three, and 1.0 shares
  no turn. A window that would end where the last one did is skipped.
- **A long turn.** A unit that does not fit a window alone is cut into text windows as
  above, each one naming that turn's speaker.
- **The speakers line.** Each window's context ends with `Speakers: A, B`: the labels of
  the turns it holds, as the text shows them, in the order they first speak, an empty
  label left out and two spellings of one name (case, spacing) named once, in the first,
  as a search hit names them; at most 8 and then `and N more`. The line counts toward
  the budget, so a range that fits without a new speaker can stop fitting with one. A
  context longer than half the budget is cut before the line, which is cut only when it
  alone is longer. Speakers are never resolved to emails for the line.

The map comes from the write: a source sync hands each item's map to its write; a write of
a discussion head's own text again (a reindex, `loom rechunk`, a bulk add of the same
text) carries the head's map, read once before the source's claim; an uploaded
transcript's ingest snaps to the map it converted; a hidden-text recheck that cuts a
synced document again reads its live map; `namespace.tune` cuts sampled chats and
uploaded transcripts at their maps, in one read. A document whose map write was deferred
is windowed without snapping until its next write.

## Settings

| Setting                              | Sizes                                                           |
| ------------------------------------ | --------------------------------------------------------------- |
| `knowledge_window_tokens_prose`      | a window of prose                                               |
| `knowledge_window_tokens_code`       | a window of code, SQL or a configuration file                   |
| `knowledge_window_tokens_tables`     | a window of a table, JSON or table rows                         |
| `knowledge_window_tokens_chat`       | a window of a chat thread                                       |
| `knowledge_window_tokens_transcript` | a window of a meeting transcript                                |
| `knowledge_window_tokens_cjk`        | a window of CJK text                                            |
| `knowledge_window_stride_share`      | the share of a window from its start to the next window's start |

Each is live: `settings.set` changes it for every replica and the next write uses it
([configuration](../reference/configuration.md#chunking)). A window setting is at least
32; `settings.set` refuses a value past the serving embedder's limit less 10% (422,
reason `past_embedder_limit`, with `setting`, `limit` and `embedder`), and any value when
the embedder cannot be built to read its limit (`embedder_unavailable`). `namespace.tune`
drafts a larger window for the class with the most documents when the window cuts too
many of their sections ([document drafts](../features/namespaces-and-sharing.md#document-drafts)).

### Defaults

Each class's window defaults to 400 tokens. A class's default moves only to the size
`bench/window_classes.py` chooses for it: of the sizes no more than 3 points worse than the
1,500-character windows of the release before token windows, on nDCG@10 and on recall@10
over the class's queries by the paired bootstrap's lower bound, the one with the best
nDCG@10. A class with fewer than 300 queries, or with no such size, keeps its default, and
the chosen sizes must keep `loom_search` replies within 10% of their length at the character
windows ([running it](../benchmarks/running.md#windows-per-content-class)).

## Changing the embedder

A value stored under one embedder can be past a later one's bound. Such a value is used
at the bound, and the server logs one warning per setting at startup naming the setting,
the embedder and the bound in force. A default past a small embedder's bound (400 tokens
against a 256-token local model) is used at the bound without a warning, since no one set
it. Stored documents keep the windows they were cut with until they are
[re-chunked](#re-chunking). A search narrows a hit to a sentence window of a stored
chunk, which a chunk cut under another embedder can pass; that window is cut to the
limit, counted as `loom.embed.inputs_cut{path="span"}`
([input limits](llm-architecture.md#input-limits)).

During a rolling upgrade a build a release behind keeps cutting windows its own way, and
a chunk it writes carries no `content_class` or `tokens` in its metadata; both builds read
either kind of row, and each document version is cut one way. A chat or a transcript that
build writes keeps windows that do not snap to its turns until its next write or a
re-chunk. That build knows none of the window settings and refuses `settings.set` of one
("no setting is named"), so set them once the rollout is done.

## Re-chunking

`loom rechunk --org <org> --namespace <namespace> --apply` (`--source <name>` for one
source, `--source-uri <uri>` for one document) cuts stored documents again from their
text through the current settings and embedder
([re-chunking](../features/knowledge.md#re-chunking-stored-documents)). It plans each
document's windows as a write of the same text would, with the head's hidden passages
and turn map, and compares their embedding-input digests, in order, with those of the
document's live chunks under the serving model that hold a vector of its size, read in
one statement for a page of documents that reads no text. Equal digests leave the
document as it is: no embedding call, no write. Otherwise the document is written again
through `knowledge.upsert` over the version read, keeping its access list, and each
window whose digest a live chunk of the namespace holds keeps that chunk's vector
([vector cost](failure-and-recovery.md#vector-cost)). A dry run counts as re-embedded
every planned window whose digest the document's own chunks lack, so it is an upper
bound. A file `knowledge.ingest` stored is skipped and its address printed, since its
windows come from the file's extracted artifact: only a new ingest of its original cuts
or embeds it again.

The run pages the documents newest first, reading only their addresses and write times,
so a rewritten document moves above the page and is not read again. Before the first page,
and before each page that follows one that spent, it flushes the spend it booked and reads
the daily spend cap of the namespace the documents live in, failing closed: over the cap,
or with the cap unread, it stops and exits 3, past the cap by at most one page's spend.
The spend of a mirror's documents goes to the private ledger, as every private pass's
does, and is held at the mirror's cap, which falls back to `default_daily_cost_cap_usd`
as any namespace's does. A run on a mirror writes only its end row in
`loom.worker_status`, which carries the state alone; any other writes a row as it starts,
one about every minute and its end. A run that raises ends its row as `failed`, or
`cancelled` when interrupted, with its counts and spend as they stood then.

## Limits

- CJK text holds more tokens per character, so a CJK document makes more windows than
  prose of the same length and reaches `knowledge_ingest_max_chunks` sooner. A text
  write and an ingest job stop planning at the first chunk past that cap and refuse the
  source (422 or a failed job, `too_large`), so a source that cannot be stored costs no
  more counting.
- A window fits by Loom's count with the embedder's tokenizer, or by the count a hosted
  embedder is sized with ([input limits](llm-architecture.md#input-limits)); the 10%
  margin and that embedder's own margin cover the difference. Without the tokenizer
  library a hosted embedder's count falls back to four characters a token, which counts
  CJK text at about a quarter of its tokens, so a CJK window set near the bound can pass
  the provider's limit and be refused.
- A word longer than the reach of a window's step, or text with no space or punctuation,
  can be split at a window's edge.

## Invariants

- No window's embedded text, its context included, passes the serving embedder's limit
  by the embedder's own count when it is written.
- The windows of a text cover it with no gap, and no window crosses a section or a
  hidden passage's edge.
- A chat's or a transcript's window holds whole turns, or is a part of one turn, and its
  context names exactly the speakers it holds, up to the line's limit, unless the line
  alone is longer than half the budget.
- A document's windows are sized by one class, judged from the document itself.

## Source entry points

| What                        | Where                                                                                          |
| --------------------------- | ---------------------------------------------------------------------------------------------- |
| Content classes             | `server/knowledge/domain/content_class.py` (`content_class`, `structural_class`)               |
| Window planning             | `server/knowledge/domain/chunking.py` (`window_plan`, `chunk_document`, `fit_header`)          |
| Turn spans and speakers     | `server/knowledge/domain/chunking.py` (`turn_spans`, `window_plan`)                            |
| Carried turn maps           | `server/knowledge/app/discussion_writes.py` (`carried_maps`, `head_maps`)                      |
| Extracted files             | `server/knowledge/domain/extract/structural.py` (`chunk_artifact`)                             |
| Settings and their bound    | `server/knowledge/app/window_settings.py` (`window_spec`, `stored_shape`, `refuse_past_limit`) |
| Text writes                 | `server/knowledge/app/writes.py` (`chunk_text`, `plan_text`, `rewrite_plan`)                   |
| Re-chunking                 | `server/cli/ops.py` (`rechunk_documents`), `server/knowledge/store/chunks.py` (`live_inputs`)  |
| Ingest                      | `server/knowledge/app/ingest_run.py`                                                           |
| The refusal at settings.set | `server/insights/app/settings_changes.py` (`change`)                                           |
| The window draft            | `server/knowledge/app/tune.py`                                                                 |
