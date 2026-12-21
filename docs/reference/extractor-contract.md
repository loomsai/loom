# Extractor contract

An extractor is an HTTP service the Loom server sends an original file to and gets its extraction artifact back from.
This page is version 1 of the contract between them: what a service, Loom's reference extractor
(`extractor/loom_extractor/`) or one of an operator's own, must serve. Why the parsing runs outside the server, and how
the server reads a response, is in [document extraction](../architecture/document-extraction.md).

## Configuring the server

| Setting                                      | Meaning                                                                                                                                                                                                                                                                                         |
| -------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_DOCUMENT_EXTRACTOR_URL`                | the base URL a format goes to when no route names it                                                                                                                                                                                                                                            |
| `LOOM_DOCUMENT_EXTRACTORS_JSON`              | `{format or media type: base URL}`; a format's key wins over its media type's (which applies to that media type's format only), either over the URL above, which `audio` and `video` never fall back to; a key that names no format, or a second spelling of one media type, is refused at load |
| `LOOM_DOCUMENT_EXTRACTOR_TOKEN`              | the bearer token sent to a service with none of its own below                                                                                                                                                                                                                                   |
| `LOOM_DOCUMENT_EXTRACTOR_TOKENS_JSON`        | `{base URL: token}`: a service's own token, so no service holds the token another accepts; each URL must be one the two settings above name                                                                                                                                                     |
| `LOOM_DOCUMENT_EXTRACTOR_TIMEOUT_S`          | seconds one call may take as a whole: reading the capabilities, or sending the original and reading the response; a transcription call takes its own deadline instead                                                                                                                           |
| `LOOM_DOCUMENT_EXTRACTOR_MAX_ARTIFACT_BYTES` | the largest response the server reads; a longer one is refused as `resource_limit`                                                                                                                                                                                                              |

The format names are `markdown`, `html`, `text`, `sql`, `toml`, `pdf`, `docx`, `pptx`, `xlsx`, `csv` and `parquet`. For
example, to send PDFs to an operator's own service and everything else to the reference extractor:

```bash
LOOM_DOCUMENT_EXTRACTOR_URL=http://extractor:8790
LOOM_DOCUMENT_EXTRACTORS_JSON='{"pdf": "http://pdf-extractor:8080"}'
```

Audio and video go only to a [transcriber](#the-transcriber) named by a route of their own: the keys `audio` and
`video`, or a media type that names one (`audio/mpeg`, `audio/mp4`, `audio/x-m4a`, `audio/ogg`, `audio/wav`,
`audio/webm`, `audio/flac`, `video/mp4`, `video/webm`, `video/quicktime`). With no such route, nothing is transcribed:

```bash
LOOM_DOCUMENT_EXTRACTORS_JSON='{"audio": "http://transcriber:8790", "video": "http://transcriber:8790"}'
```

A build that does not read these keys refuses them at load, so set them only once every replica reads them, and remove
them before a rollback ([rolling upgrades](../architecture/rolling-upgrades.md#the-rules), rule 485).

## Endpoints

Every call carries `Authorization: Bearer <token>`. A service answers a missing or wrong token with `401`.

### `GET /v1/capabilities`

What the service extracts. The server extracts a format only when the service it is routed to lists it here, and reads
this again after a minute.

```json
{
  "contract_version": 1,
  "extractor": { "name": "loom-reference", "version": "1" },
  "max_bytes": 67108864,
  "hidden_text": true,
  "formats": [
    { "format": "markdown", "options": ["encoding"] },
    { "format": "sql", "options": ["encoding", "sql_dialect"] }
  ]
}
```

| Field              | Meaning                                                                                                                                                                                                                                     |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `contract_version` | `1`; the server treats a service of another version as unavailable                                                                                                                                                                          |
| `max_bytes`        | the largest original the service takes; the server does not send a larger one                                                                                                                                                               |
| `hidden_text`      | optional: `true` when every DOCX, HTML and PDF artifact the service writes marks the text the file hides from its reader and says in `attrs.hidden_checked` whether it checked the whole file; absent or anything but `true` reads as false |
| `formats`          | each format the service extracts and the options it takes                                                                                                                                                                                   |

### `POST /v1/extract`

The original's bytes are the body (`Content-Type: application/octet-stream`). The query names what the server asks for:

| Parameter     | Meaning                                                        |
| ------------- | -------------------------------------------------------------- |
| `format`      | the format the server routed the file as                       |
| `name`        | the file's name, which may be empty                            |
| `encoding`    | optional: a codec name for a text file that cannot say its own |
| `sql_dialect` | optional, SQL only: the dialect to parse with                  |

A service refuses an option it does not take (`invalid_option`). It checks the content against `format` and refuses a
file that is another format (`format_mismatch`) rather than reading it as the one asked for.

`200` carries the artifact JSON. The server sends `Accept-Encoding: identity`, and a service must not compress an
answer: the server treats a compressed one, whatever its status, as the service being unavailable. A source the service
cannot extract is a `422` with an error body:

```json
{ "error": { "code": "format_mismatch", "message": "the file is pdf, not markdown" } }
```

| Code                 | Meaning                                                 |
| -------------------- | ------------------------------------------------------- |
| `unsupported_format` | the file is a format no extractor supports              |
| `format_unavailable` | this service does not extract the format                |
| `format_mismatch`    | the content is another format than the one asked for    |
| `encoding`           | the text does not decode                                |
| `corrupt`            | the file is damaged, or the parser fails on it          |
| `invalid_option`     | an option is unknown or has a value the service refuses |
| `too_large`          | the original is over the service's `max_bytes`          |
| `timeout`            | the extraction took longer than the service allows      |
| `resource_limit`     | the extraction passed a memory or output limit          |

The server keeps a code of up to 40 lowercase letters and `_` as the failure's code and reads any other, or an error
body over 64 KiB, as `refused`. It treats `401`, `403`, `407`, `408`, `429`, any `5xx`, any other answer that is not
`200` or `4xx` (a redirect, a `204`), `format_unavailable` and a call past its timeout as the service being unavailable,
so the source can be tried again later, and any other `4xx` as the source refused. A `200` whose artifact breaks the
rules below is refused as `invalid_artifact`.

## The artifact

```json
{
  "schema_version": 1,
  "format": "toml",
  "parser": "loom-toml",
  "parser_version": "1+python3.12.13",
  "options": {},
  "attrs": {},
  "warnings": [],
  "coverage": {
    "unit": "keys",
    "total": 1,
    "extracted": 1,
    "failed": [],
    "lost": [],
    "complete": true
  },
  "blocks": [
    {
      "id": "b0",
      "type": "toml_table",
      "text": "[server]",
      "section_path": ["server"],
      "locator": { "line_start": 1, "line_end": 1, "key_path": "server" },
      "keys": ["server"]
    },
    {
      "id": "b1",
      "type": "toml_key",
      "text": "server.port = 7777",
      "parent": "b0",
      "section_path": ["server"],
      "locator": { "line_start": 2, "line_end": 2, "key_path": "server.port" },
      "keys": ["server.port"],
      "attrs": { "value": 7777, "value_type": "integer" }
    }
  ]
}
```

| Field                                  | Type                     | Rule                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| -------------------------------------- | ------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `schema_version`                       | integer                  | `1`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `format`                               | string                   | the `format` asked for                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `parser`, `parser_version`             | non-empty strings        | what made the artifact; a parser change makes a new version                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `options`, `attrs`                     | objects                  | nested at most 16 deep                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `warnings`                             | list of strings          |                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `coverage.unit`                        | non-empty string         | what the format is made of: `lines`, `statements`, `keys`, `chars`, `pages`, `paragraphs`, `slides`, `rows`, ...                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `coverage.total`, `coverage.extracted` | integers                 | `0 <= extracted <= total`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `coverage.failed`                      | list of `{unit, reason}` | each unit not extracted                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `coverage.lost`                        | list of strings          | capabilities the artifact cannot serve, such as `sql_structure`                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `coverage.complete`                    | boolean, optional        | if sent, equal to `extracted == total` with no failures and no losses                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `blocks`                               | list                     | in reading order                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `blocks[].id`                          | non-empty string         | unique in the artifact                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `blocks[].type`                        | string                   | `heading`, `paragraph`, `list`, `code`, `sql_statement`, `toml_table` or `toml_key`                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `blocks[].text`                        | string                   |                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `blocks[].parent`                      | string, optional         | the id of an earlier block that encloses it                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `blocks[].depth`                       | integer, optional        | `0` or more; a heading's level                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `blocks[].section_path`                | list of strings          | the headings above the block; at most 64, each at most 500 characters                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `blocks[].keys`                        | list of strings          | exact names the block can be looked up by; at most 10,000, each at most 1,024 characters                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `blocks[].attrs`                       | object                   | format facts (`table_id` on a row block: the id of the table its rows are from; `table` on a DOCX, PPTX or HTML table block: its `rows` and `columns`; `orientation` on a PDF block of text that runs in another direction than its page's; `ocr` on a block read from an image; `hidden` on every block of a PPTX hidden slide and of an XLSX hidden sheet, which are read and labelled, not hidden text)                                                                                                                              |
| `blocks[].locator`                     | object                   | `line_start`/`line_end` (1-based, both `0` or `1 <= start <= end`), `char_start`/`char_end` (offsets into the decoded text, both `-1` or `0 <= start <= end`), `key_path`, `page_start`/`page_end` (a PDF's pages or a deck's slides, 1-based, both `0` or `1 <= start <= end`), `sheet` (a workbook's sheet name, at most 500 characters), `row_start`/`row_end` (a sheet's or a CSV file's rows, the header counted, a Parquet file's rows from 1, or a PDF table's rows, its header row 1; 1-based, both `0` or `1 <= start <= end`) |

A tabular source (a CSV file, a workbook's sheets, a Parquet file) and a PDF that holds tables also carry `tables`, beside the row blocks they are searched by:

| Field                          | Type                   | Rule                                                                                                                                                                                                                                                                                                    |
| ------------------------------ | ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `tables`                       | list, optional         | each table of the source                                                                                                                                                                                                                                                                                |
| `tables[].id`, `tables[].name` | strings                | the id unique and not empty; the name: the sheet's, the file's, or a PDF table's page and place (`page 3 table 1`)                                                                                                                                                                                      |
| `tables[].columns`             | list of `{name, type}` | at most 16,384; a name at most 500 characters; a type `string`, `number`, `bool`, `date`, `datetime`, `time`, `duration` or `mixed` (what every value it holds is; dates and date-times together are `datetime`)                                                                                        |
| `tables[].rows`                | list of lists          | each as long as `columns`; each value a string, a number, a bool, null, or a cell error `{"error": "#DIV/0!"}`; a date or a time is ISO text, a duration `H:MM:SS` with hours past a day (`36:00:00`), a decimal, or an integer past signed 64 bits, in a `number` column its exact digits (`"12.345"`) |
| `tables[].header_rows`         | integer, optional      | `0` or more, `1` when left out: the rows above the values that named the columns; `0` for a source whose names are no row of it (a Parquet schema), whose rows then count from 1                                                                                                                        |
| `tables[].locator`             | object                 | as a block's: the sheet (or a PDF's pages) and the rows the table spans                                                                                                                                                                                                                                 |
| `tables[].attrs`               | object                 | format facts (`hidden` for a hidden sheet)                                                                                                                                                                                                                                                              |

A server that does not know `tables` drops it, as any field the contract does not name, and still publishes the row
blocks.

Every string is valid Unicode, and every number is JSON (no `NaN` or `Infinity`): an integer is signed 64-bit (-2^63 to
2^63-1, so not a `UInt64` past it), any other number within a double (not `1e999`). The server refuses an artifact that
breaks any rule, and drops a field the contract does not name, so a service can send one without a version change. A
change an older server cannot read raises `schema_version`. A block's keys and section path travel with every chunk cut
from it, so they are bounded by count and length as well as by the artifact's size; the reference extractor leaves out a
longer key, keeps the first 10,000 and the first 64 section entries cut to 500 characters, and marks the block
`attrs.keys_truncated` or `attrs.section_truncated` and the artifact's `coverage.lost` (`exact_keys`, `section_path`),
so it does not report itself complete. A character, here and in `char_start`/`char_end`, is a Unicode code point of the
decoded text (not a UTF-16 unit or a byte). A line or character range lies within the original: the server refuses an
artifact with a `char_end` past the original's size in bytes or a `line_end` past that size plus one, bounds that hold
in any encoding.

### Hidden text

A service that declares `hidden_text` marks the text a DOCX, HTML or PDF file hides from its reader with these attrs.
The server refuses an artifact that breaks one of these rules as it refuses any other (`invalid_artifact`, naming the
field and the rule), whatever the service declares: a mark it could not read would serve hidden text as visible text.

| Field                               | Type    | Rule                                                                                                                                                                                                                                                                                                                         |
| ----------------------------------- | ------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `attrs.hidden_checked`              | boolean | optional; `true` when the parser checked every unit of the file for hidden text, `false` when part of it could not be checked (and a warning names it); set on every DOCX, HTML and PDF artifact. Any other value is refused; an artifact without it reads as not checked                                                    |
| `blocks[].attrs.hidden_text`        | object  | optional; exactly `reason` and `place`, on a block that is not a `heading` (its text would title the sections under it)                                                                                                                                                                                                      |
| `blocks[].attrs.hidden_text.reason` | string  | why the original hides the block's text from its reader: one of `vanish`, `spec_vanish`, `web_hidden`, `low_contrast`, `tiny_font` (DOCX), `hidden_attribute`, `display_none`, `visibility_hidden`, `font_size_zero`, `opacity_zero`, `color_matches_background` (HTML), `render_mode_invisible` (PDF); any other is refused |
| `blocks[].attrs.hidden_text.place`  | string  | where a person finds the text in the original (`paragraph 12`, `table 2`, `footnote 3`, `line 40`, `page 3`), at most 200 characters                                                                                                                                                                                         |

The server leaves a marked block's text out of agent reads and serves it to a person who asks
([hidden text](../features/knowledge.md#hidden-text)). A block with the boolean `hidden` of a hidden slide or sheet is
served, labelled.

The reference extractor lifts hidden text out of the block it was in into a `paragraph` block of its own right after
it, so the block before it holds what the file shows, and gives it an `attrs.hidden_text` of its `reason` and `place`.
It never writes such a block as a `heading`, whose title would reach the section path of every block under it. How it
decides is in [document extraction](../architecture/document-extraction.md#hidden-text).

## The transcriber

The reference extractor started with `LOOM_EXTRACTOR_STT=on` (the image target `stt`) is a transcriber: it serves the
same endpoints for the formats `audio` and `video` alone, and turns speech into a transcript with speakers and word
times. How the transcriber runs a job is in
[document extraction](../architecture/document-extraction.md#the-transcriber).

It lists a format, and sets `speakers` and `word_times`, only when its qualification record passes the floors in
[transcriber qualification](../architecture/document-extraction.md#transcriber-qualification); with no record its
`formats` list is empty. Each format in its capabilities carries a `media` block of what its transcripts hold:

```json
{
  "format": "audio",
  "options": ["language", "diarize", "max_media_seconds", "deadline_factor"],
  "media": {
    "speakers": true,
    "word_times": true,
    "word_confidence": true,
    "languages": ["en", "de", "fr"],
    "max_media_seconds": 7200,
    "backend": "local",
    "model": "transducer-0.6b-int8",
    "profile": "cpu"
  }
}
```

| Field               | Meaning                                                                                                                                                         |
| ------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `speakers`          | turns are labelled by speaker (`Speaker 1`, `Speaker 2`, ...)                                                                                                   |
| `word_times`        | each word carries its start in seconds from the recording's start                                                                                               |
| `word_confidence`   | each word carries a confidence from 0 to 1                                                                                                                      |
| `languages`         | the languages it recognizes; `*` for any language tag                                                                                                           |
| `max_media_seconds` | the longest media it transcribes                                                                                                                                |
| `backend`, `model`  | where the recognition runs and the model it runs, both in `parser_version`: `local` runs the image's models, `openai_compatible` an endpoint the operator names |
| `profile`           | the transcriber's profile, `cpu`                                                                                                                                |

On the `openai_compatible` backend each format also lists `vocabulary`, `word_confidence` is `false`, and `languages`
and `model` are the operator's settings: the service posts each speech region to that endpoint and keeps the speaker
clustering ([the remote backend](../architecture/document-extraction.md#the-transcriber)).

`POST /v1/extract` takes the media in the body and these options in the query, each refused as `invalid_option` when it
is out of its bound or the format does not list it:

| Parameter           | Meaning                                                                                                                                                                                 |
| ------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `language`          | `auto` (the default) or one of `languages`, or any language tag when `languages` holds `*`                                                                                              |
| `diarize`           | `true` or `false`; `true` by default when the format has `speakers`, refused when it has none                                                                                           |
| `vocabulary`        | a JSON list of at most 100 terms of 1 to 64 characters with no control character, which an `openai_compatible` transcriber sends as the endpoint's prompt; listed by that backend alone |
| `max_media_seconds` | `1` to the format's `max_media_seconds`: longer media is refused as `too_long`                                                                                                          |
| `deadline_factor`   | `0.1` to `4.0`, `1` by default: the job's deadline is the media's length times this, plus 240 s                                                                                         |

The transcriber reads a request line and headers of up to 256 KiB, enough for the longest `vocabulary` however its
terms are escaped.

The artifact has no blocks. It carries the transcript in `transcript`, in the form of a
[transcript upload](../guides/transcript-uploads.md) (`turns`, each with `speaker`, `start`, `end`, `text`,
`confidence` and `words`, each word with `text`, `start` and `confidence`), and counts `coverage` in seconds: `total`
and `extracted` are both the decoded length rounded up. `coverage.lost` names what the transcript cannot serve:

| Lost              | When                                                                      |
| ----------------- | ------------------------------------------------------------------------- |
| `speakers`        | the call did not diarize, or the transcript holds fewer than two speakers |
| `word_times`      | a word has no time                                                        |
| `word_confidence` | no word is scored                                                         |
| `visual`          | the media is a video: its pictures are never decoded                      |

`attrs` holds `speech_seconds`, `speakers` and `repeats_dropped` (words dropped as a recognizer's repetition loop), and
`options` the `language` and `diarize` the job ran with. Besides the codes above, a transcriber answers:

| Status and code            | Meaning                                                                               |
| -------------------------- | ------------------------------------------------------------------------------------- |
| `422` `too_long`           | the media is longer than `max_media_seconds`                                          |
| `422` `no_speech`          | the media holds no audio stream, or no speech was found in it                         |
| `422` `unsupported_format` | the audio is in a codec it does not decode                                            |
| `422` `resource_limit`     | decoding or the model reached its CPU or memory limit                                 |
| `429` `busy`               | every job slot is taken; `Retry-After` gives the seconds to wait before trying again  |
| `503` `timeout`            | the job ran past its deadline                                                         |
| `503` `remote_unavailable` | an `openai_compatible` transcriber's endpoint gave no usable answer after its retries |

### What the server checks

No server path sends media to a transcriber: an uploaded audio or video file is read by its name as any other file. The
extraction client (`server/knowledge/app/extractors.py`) and the media rules (`server/knowledge/domain/media.py`) hold
what a caller of a transcriber uses.

The server takes `audio` or `video` as declared only when the format lists `max_media_seconds` among its options, so a
call can carry the bound in force, and its `media` block holds every field above within these bounds:

| Field                                       | Bound                                                                                                                                                                         |
| ------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `speakers`, `word_times`, `word_confidence` | `true` or `false`                                                                                                                                                             |
| `languages`                                 | a list of at least one entry, each `*` (any language) or a tag of 2 or 3 lowercase letters and up to three subtags of 2 to 8 letters or digits, joined by `-` (`en`, `pt-BR`) |
| `max_media_seconds`                         | an integer from 1 to 172,800                                                                                                                                                  |
| `backend`                                   | `local` or `openai_compatible`                                                                                                                                                |
| `model`                                     | 1 to 80 characters of letters, digits and `.` `_` `:` `/` `+` `-`                                                                                                             |
| `profile`                                   | 1 to 40 characters of lowercase letters, digits and `_`                                                                                                                       |

A format that breaks any of them, such as a `model` with a space or a language `en_US`, is not declared, nor is one
whose entry carries no `media` block. `media_route` returns what the route of a format declares for it.

`extract` sends a stream with its size as `Content-Length`. It raises `SourceSizeMismatch` when the stream gives more or
fewer bytes, and `SourceReadFailed` when reading the stream raises, so a failed download is never read as the
transcriber's failure. A caller can bound the call by a deadline of its own (`timeout_s`) in place of
`LOOM_DOCUMENT_EXTRACTOR_TIMEOUT_S`, as a transcriber answers only once the whole job is done. A `429` raises
`ExtractorBusy` with the whole seconds `Retry-After` names, from 1 to 300, or 30 when it names none; a `503` raises
`ExtractorUnavailable`; a `422` raises `ExtractionFailed` with the transcriber's code. The artifact is refused as
`invalid_artifact` unless `transcript` is an object, `blocks` is empty, there are no `tables`, `coverage.unit` is
`seconds` and `coverage.lost` names only the losses above.

`request_options` builds a call's query: only the options the format lists, `max_media_seconds` always, a language the
format does not list sent as `auto`, and `diarize` off where the format has no `speakers`. It also returns the names of
the options the format ignores.

`checked_transcript` reads the transcript with the [transcript upload](../guides/transcript-uploads.md) parser and its
bounds, and holds it to what a transcriber can know: each speaker is `Speaker N` (1 to 9999), or empty, and labelled
only on a call that diarized; no turn carries a `speaker_email`; there are no `participants`, `title`, `started_at` or
`recording_link`, which only the upload or the source sets; and no turn ends more than a second past `coverage.total`.
It raises `MediaArtifactInvalid` naming the first field it refuses. It counts the losses again from the transcript
itself, so a loss a transcriber leaves out of `coverage.lost` is still reported.
