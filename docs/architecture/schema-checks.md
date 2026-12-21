# Schema checks

A schema check records which databases, tables, columns and types of a registered
ClickHouse source a shared memory or a document depends on. A namespace admin writes the
list; no model reads or extends it. A run compares the list with the source and stores
what it saw. The group has four experimental operations, and the dashboard calls each
([in the dashboard](#in-the-dashboard)):

| Operation                      | Role   | What it does                                                    |
| ------------------------------ | ------ | --------------------------------------------------------------- |
| `knowledge.schema_checks.set`  | admin  | Attaches, changes and detaches a check; audited.                |
| `knowledge.schema_checks.run`  | writer | Runs a target's check against its source and stores the result. |
| `knowledge.schema_checks.get`  | viewer | Reads one target's check, its state and its results.            |
| `knowledge.schema_checks.list` | viewer | Reads every attached check of the namespace, each with a state. |

The run and the two reads are on every SDK and print whole through `loom call`, as in
`loom call knowledge.schema_checks.run target_kind=document target_key=<source_uri>`,
`loom call knowledge.schema_checks.get target_kind=document target_key=<source_uri>`
and `loom call knowledge.schema_checks.list`. `loom knowledge schema-checks` has five
commands. `list` prints the list one line a check. `run` runs one check or every check
of a namespace ([scheduling](#scheduling)). `show` prints one check with its declared
columns, its results and the id of each result. `set` attaches a check from a JSON file
that holds `source` and `objects`, or replaces the one attached: the command reads the
hash of the content through `memory.get` or `knowledge.get` and binds the check to it.
`detach` ends a check. `set` and `detach` are a dry run until `--apply`.

A check is evidence about a source, kept beside the content it was written for. It
changes no content and no review: no read, rank, expiry, pin, stewardship or
authorization path of the content reads a check, and attaching or running one writes
nothing to the target. A run makes no model call.

## What a definition binds

A definition binds three things:

- **The content hash.** The call carries `if_match_sha256`, the `content_sha256` served
  with the content the admin read. A target whose hash differs is refused with 409
  `PRECONDITION_FAILED`, and the answer carries the current hash. The row stores the
  hash and the target's version, so a reader can tell a check written for the current
  content from one written for an earlier version.
- **The registration's name.** `source` names a live query-history registration of the
  namespace. The check stores that name and nothing else of the registration: the host,
  the account and the sealed password stay in the registration.
- **The declared objects.** Each entry of `objects` is a `database`, a `table`, a
  `column` and an optional `type`. An empty `type` declares that the column exists; a
  type is stored without a `Nullable` or `LowCardinality` wrapper.

The target is a shared memory, addressed by its key and agent, or a document, addressed
by its `source_uri`. The head is read by the readers [stewardship](stewardship.md) uses,
so a check and a review bind the same hash and refuse the same targets: a missing
target answers 404, and a sensitive memory, a memory over 16,384 bytes and a document
stored without a content hash are refused with 422.

The declaration is stored in a canonical form: sorted by database, table and column, as
compact JSON. The same objects sent in another order are one definition. A call that
declares what the target's check already holds, for the same source and the same
content hash, writes nothing and answers `changed: false` with the stored check. A call
with an empty `objects` detaches the check; it reads no head, so a check whose target
is gone can be detached, and with no check attached it writes nothing.

## The source

A check names a registration that `knowledge.query_history.add` stored
([definition drafts](definition-drafts.md#evidence-and-access)). A registration has two
forms:

- With `query_log` true, the default, the worker reads the source's query log to draft
  definitions. The add needs the deployment's drafting switch and a credential that
  reads `system.query_log`.
- With `query_log` false, the source is registered for schema checks only. The add
  needs neither the switch nor the query-log grant, names no cluster, and the worker
  never reads the source.

Both forms pass the same host checks and the same read-only grant review, and both
count toward the namespace's ceiling of registrations. A check may name either form.
Every declared database must be in the registration's database allowlist.

## Running a check

A writer of the namespace runs an attached check with `knowledge.schema_checks.run`,
addressed as `get` addresses the target. The run reads the source once, judges each
declared object and appends one result row. The answer carries the check (`item`) and
the result, and is given only after the row is stored. A run that answers `drift` is a
successful call: the outcome is in `result.outcome`, not in the status. On the command
line, `loom knowledge schema-checks run <target_key> --kind <kind> --namespace <namespace>`
runs one target and exits with the code of its outcome ([scheduling](#scheduling)).

A run refuses, in this order, and a refusal writes nothing and contacts no source:

| Refusal                                        | Answer                                         |
| ---------------------------------------------- | ---------------------------------------------- |
| An empty `target_key`                          | 422                                            |
| A live replica older than the table            | 503 `OVERLOADED`, retry in 30 seconds          |
| No check attached to the target                | 422 `VALIDATION_FAILED`                        |
| The check is attached to earlier content       | 409 `PRECONDITION_FAILED`                      |
| The target has no content to check             | 409 `PRECONDITION_FAILED`                      |
| Another run of the target is under way         | 503 `OVERLOADED`, retry in 1 second            |
| The target ran less than 10 seconds ago        | 503 `OVERLOADED`, `retry_after_s` 1 to 10      |
| An erasure reached the namespace or the runner | 422 `VALIDATION_FAILED`, after the source read |

Neither 409 carries a hash. After a 409 a namespace admin attaches the check to the
current content, detaches it, or restores the item.

A `set` that lands while a run is under way does not fail the run: the result names
the definition it evaluated and reads as history under the new one. The operation is
not audited: the result row is the record of a run, with the runner as its `actor`.

## Outcomes

A result has one of three outcomes:

| Outcome  | Meaning                                                                 |
| -------- | ----------------------------------------------------------------------- |
| `passed` | Every declared object is granted, present and of its declared type.     |
| `drift`  | A declared table or column is gone, or a declared type no longer holds. |
| `unable` | The run could not judge the declaration, and `reason` says why.         |

`reason` is set only on `unable`:

| Reason               | Meaning                                                               |
| -------------------- | --------------------------------------------------------------------- |
| `source_removed`     | The registration the check names is not live.                         |
| `source_unavailable` | The source could not be reached, or a metadata read failed.           |
| `access_refused`     | The source refused the account, a metadata read, or a declared table. |
| `grants_unreadable`  | A grant check failed or answered neither granted nor refused.         |
| `timeout`            | The source read passed its deadline.                                  |

With no live registration the run contacts nothing and answers `source_removed`. A
registration removed and added again under the same name is the live one and is used.
When the source read fails, the run is `unable` with that reason and judges no object:
a partial list would read as a judgement.

Otherwise each declared object gets the first finding that applies:

1. `not_granted`: its database is outside the registration's allowlist, or the
   credential may not read every declared column of its table.
2. `table_missing`: the source holds no such table.
3. `column_missing`: the table holds no such column. A renamed column reads
   `column_missing`; no new name is suggested.
4. `type_changed`: the live type does not satisfy the declared one. A `Nullable` or
   `LowCardinality` wrapper is ignored on both types, at the top and around the element
   of an array, so a declared `Array(Nullable(String))` is satisfied by
   `Array(Nullable(String))` and by `Array(String)`. A declared family (`String`,
   `UInt`, `Int`, `Float`, `DateTime`, `UUID`, `JSON`, `Array(X)`) accepts its members,
   any other declared type is compared exactly, and an empty declared type asks only
   that the column exists.
5. Otherwise the object is as declared.

The outcome is `drift` when any finding is `table_missing`, `column_missing` or
`type_changed`; else `unable` with `access_refused` when any is `not_granted`; else
`passed`. So drift on a table the grants cover is reported beside a refused table, and
`passed` needs every declared object granted and present.

A result keeps the findings of the objects that are not as declared, sorted by
database, table and column, each with the declared type as `expected` and, on
`type_changed`, the live type cut to 128 characters. `ok_count` counts the rest.

## What the source receives

A run sends the source one grant check for each declared table inside the
registration's allowlist, at most 20, before it reads any metadata:

```sql
CHECK GRANT SELECT(`<column>`, ...) ON `<database>`.`<table>`
```

A grant check takes no bound parameter, so each name is matched against the pattern a
declaration accepts once more and written in backticks. Then, for the granted tables
only, the run reads `system.tables` and `system.columns` once each, filtered to the
declared tables and columns with bound parameters. That is at most 22 statements. With
no declared table inside the allowlist the source is not contacted, and with no
granted table no metadata is read.

Asking for grants first is what keeps a table the credential can no longer see from
reading as a dropped one. No data table is selected, no statement stored in the
content is executed, and nothing is written to the source.

One deadline, `knowledge_query_history_read_timeout_s`, covers the connection and
every statement, and nothing is retried: the result is what one attempt saw. The
connection is the registration's: the vetted host, the sealed credential, a read-only
session. A run reads and writes no circuit state of the drafting worker, so two
replicas store the same outcome for the same source state.

No host, account, credential or driver text is stored, answered or logged. A failure
is logged once with its stage, the error's type and ClickHouse's code. A result's
`source_id` is an opaque id of the registration the run used: two results with the
same id used the same registration, and it is empty when none was live.

## Scheduling

Loom runs no schedule. A scheduler runs one command, with a writer token of the
namespace in `LOOM_API_KEY` and the server's URL in `LOOM_BASE_URL`:

```bash
loom knowledge schema-checks run --all --namespace <namespace>
```

The command is in the server package's `loom`, as `loom knowledge source` is. It reads
`knowledge.schema_checks.list` once and calls `knowledge.schema_checks.run` for each
listed target, one call at a time in the list's order. It sends every listed target, a
`missing` or `out_of_date` one included: the server decides what can run. It exits with
the highest code any target gave:

| Code | Meaning                                                                                                                            |
| ---- | ---------------------------------------------------------------------------------------------------------------------------------- |
| 0    | Every check answered `passed`, or the namespace has none attached.                                                                 |
| 1    | The command stopped before the end, or the list could not be read.                                                                 |
| 2    | The command line is wrong, the token names no org and `--org` is not given, or an agent identity has no token. No request is sent. |
| 3    | A check answered `unable`.                                                                                                         |
| 4    | A check was not run, or its answer carried no outcome the command knows.                                                           |
| 5    | A check answered `drift`.                                                                                                          |

What the loop does with the answer of a run:

| Answer                                | The loop                                                                                                                                                                                                                                                                         |
| ------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 200                                   | Prints the outcome and goes on.                                                                                                                                                                                                                                                  |
| 409                                   | Reports the target as not run and goes on. A namespace admin attaches the check again or detaches it.                                                                                                                                                                            |
| 422                                   | Reports the target as not run and goes on: the check was detached after the list was read, or an erasure reached the namespace.                                                                                                                                                  |
| 503 or 429 that names `retry_after_s` | Waits the seconds named, at least one, and sends the call once more. The second answer stands: a second refusal is reported as not run, and the loop goes on.                                                                                                                    |
| Any other answer                      | Stops. No Loom answer, 401, 403, 404 from a build without the operation and a 503 or 429 that names no wait are about the caller or the deployment, not about one target. The target the loop stopped at and every target after it are not called and are counted as unanswered. |

One command sleeps at most 120 seconds in total. A wait that does not fit in what is
left is not taken and the refusal stands, so a fleet that refuses every run with a
30-second retry costs four waits, not one for each target.

`run` is not idempotent, and its 503 carries `retryable: false`. The command sends the
call again after the wait all the same: a run appends one result row and changes nothing
else, and a target stores at most one result in 10 seconds.

The loop runs one check at a time, so a source receives one check at a time from one
command. A check lasts as long as its source read: at 2 seconds a check, 500 checks
take about 17 minutes. While a source accepts connections and does not answer, each
check ends at `knowledge_query_history_read_timeout_s`, 30 seconds by default, which is
about 4 hours for 500 checks. Two commands running at once are safe: the claim on a
target and the 10-second interval refuse the second caller with a 503, which it waits
out once and then reports as not run.

The command prints one tab-separated line for each target as its answer arrives: the
word `passed`, `unable`, `drift` or `not_run`, the target's kind, key and agent, and a
detail, which is the count of objects as declared, the reason, the number of findings or
the refusal. The line of a target that ran ends with the id of its result, which a
report cites as `schema_check:<result id>`. Under a `drift` or an `unable` line it
prints one line for each finding:
the finding, the column as `database.table.column`, the declared type and the live
type. The last line counts the targets listed, passed, unable, not run, drifted and
unanswered. An answer that stops the loop is printed on the error stream with the
target it stopped at and the number of targets never called. A character that is not
printable is shown escaped, so a key stays on one line. The output holds what a viewer
of the namespace reads through the operations, and no token. The command writes no
file and keeps nothing between two runs.

## Limits

- A view is checked as the object it is, not through to its base tables.
- A view granted without its base table reads `passed` while the account's own select
  from the view is refused: 1 of the 10 [measured](#measured) grant cases.
- A name outside the pattern cannot be declared.
- A source build that has no `CHECK GRANT` for a column list answers
  `grants_unreadable`; grants are asked no other way.
- A result lists what is not as declared and counts what is.
- Results are kept until erasure; nothing expires them.
- A target runs at most once in 10 seconds, so it stores at most 8,640 results a day.
  The interval is not a setting.

## States

A read derives the state of an attached check from the target's live head, the
definition and the target's newest result:

| State         | Meaning                                                                          |
| ------------- | -------------------------------------------------------------------------------- |
| `missing`     | The target holds no content a check can bind.                                    |
| `out_of_date` | The target's content changed after the definition was written.                   |
| `passed`      | The newest result is of the current content and definition, and passed.          |
| `drift`       | The newest result is of the current content and definition, and drifted.         |
| `unable`      | The newest result is of the current content and definition, and could not judge. |
| `never_run`   | The definition is of the current content and no such result exists.              |

`missing` and `out_of_date` come first. A result of other content, or of another
definition, is history: it is served with `of_current_content` or
`of_current_definition` false and gives no state. A newest result whose outcome or
reason a build does not know reads `never_run`, never `passed`, and that build serves
no such result. `get` also leaves out a result that holds a finding the build does not
know.

A target is `missing` when it was deleted or superseded, when it is one user's memory or
document, when it is a document stored without a content hash, and when it is a memory
whose hash is withheld (a sensitive memory, or one over 16,384 bytes). Those are the
targets `set` refuses a definition for, and the remedy is the same for each: detach the
check, or restore the content. `of_current_content` is false for a `missing` and an
`out_of_date` check.

The state is derived on every read and stored nowhere, and it changes no read, rank,
approval or review of the target. A memory revised while its head is read, or one
ClickHouse does not hold yet under the Postgres memory authority, answers 503 with a
one-second retry, never a state.

`get` answers `found: false` for a target with no check and for a detached one, and
reads no head for either. For an attached check it also answers `results`, the
target's results newest first, each with its findings. `limit` (1 to 100, default 20)
bounds a page and `before` reads the results checked before a time; `next_before` is
the `before` of the next page and is null on the last one. Results of one target are
stamped in strictly rising time, so paging neither skips nor repeats one. The item's
state comes from the target's newest result whatever page is read. A detached check
serves no result; its results stay stored.

`list` answers the attached checks ordered by target kind, key and agent. Its `state`
filter takes a list of states and keeps the checks in any of them; `counts.total` and
`counts.by_state` cover every attached check whatever the filter. A list item carries
no `objects`, no `defined_by` and no findings: `get` serves them.

The item of `get`, `set` and `run`, and a list item, carry `last_result`: the id,
outcome, reason and time of the target's newest result and whether it is of the
current content and definition, or null for a target never run.

## Who reads a check

Whoever holds the viewer role on the namespace reads its checks: the target, the
declared objects, who declared them, the registration's name and the results with
their findings. Neither read touches the registration row, so its host, port, account,
database allowlist and credential reach no answer; a result carries the opaque id of
the registration its run used. No answer carries a content hash: the stored hash is
compared with the live one on the server and is never served.

A token narrowed to one user or one session reads no check: a check is the namespace's
record about content the namespace shares. A caller without the viewer role on the
namespace gets the refusal every operation gives.

## In the dashboard

The dashboard shows a check beside the content it was written for, in a **Schema
check** section in two places: a document's preview on the Documents page, and the drawer of a
memory the whole namespace shares. One user's or one session's memory and a sensitive
memory show no section, as no check binds them.

The section is closed until a person opens it, and a closed section reads nothing, so
opening a document or a memory costs no request for a check. Whether it is kept open is
remembered for the browser session, for both places. Open, it calls
`knowledge.schema_checks.get` in the namespace the item was read in, with the caller's
role, and reads again when the content on screen changes. It shows:

- the state in words, and for `unable` the reason;
- the registration's name, and when and by whom the newest result was checked;
- each declared object that was not as declared, with what was found, and a count of the
  objects that were;
- what the check declares: the count of its columns, which opens to each column and its
  declared type, for every role that reads the check;
- who attached the check and when, for every role that reads the check;
- **History**: the earlier results, each marked when it is of earlier content or of an
  earlier definition, with **Load older** while the server has an older page.

Every value is the server's: the dashboard derives no state, and prints names and types
from the source as text. A target with no check reads "No schema check is attached.", a
failed read shows the failure with **Retry**, and a server that does not serve the
operation gets its own line.

**Run check** calls `knowledge.schema_checks.run`. It stays in view for every role: a
caller below writer sees it unavailable with the role it needs, and a check in state
`out_of_date` offers no run, because the server refuses one until a namespace admin
attaches the check to the current content. After a 503 the section shows the server's
words and counts down the seconds the answer names before the button is available
again. The section offers no write to the content.

In state `drift` the section offers **Report this result…**, which opens the
[report dialog](knowledge-reports.md#dashboard) for the item with the newest result as
its evidence, and which a role below writer sees unavailable with the role it needs.

A namespace admin attaches, changes, keeps and detaches the check from the same section,
through `knowledge.schema_checks.set`. Each control stays in view for every role: a
caller below admin sees it unavailable with the role it needs.

- **Attach check**, on a target with no check, and **Change check**, on one with a check,
  open a dialog. It reads the namespace's registrations once
  (`knowledge.query_history.list`) and offers them by name, with one that serves checks
  only marked as such. Each row declares one column: a database picked from the chosen
  registration's allowlist, a table, a column and an optional type. A namespace with no
  registration gets a line that points to the Documents page's Query history panel and no form,
  and a stored source that is no longer registered is said, with none selected. The
  dialog checks only that a source is chosen and that every row names its database, table
  and column: the name pattern, the limits and the allowlist are the server's.
- The save carries the hash of the content on screen as `if_match_sha256`, never one read
  for the purpose, so a check binds only content its admin looked at. A 409 says that the
  content changed and to reload the item; a 422 that names a row (`objects[<n>]`) is
  shown beside that row and any other over the rows; a 404 says that the item takes no
  check. Every refusal keeps the rows as typed, and closing the dialog drops them.
  Content served without a hash takes no check, so the three controls that bind content
  are unavailable for it.
- **Keep these objects for the current content** is offered in state `out_of_date`. One
  click sends the stored source and the stored objects with the hash on screen, which
  attaches the same declaration to the content as it is now; the state is then
  `never_run`.
- **Detach** asks first, then sends an empty `objects` with no hash and no source. Results
  already recorded are kept. A check in state `missing` offers Detach alone.

The source's name is shown to every reader of the item, which the dialog says above its
buttons. The dialog shows a registration's name and databases and sends its name: the
host, the account and the password stay on the server.

### The Schema checks tab

The Review queue's **Schema checks** tab, at `/admin/review_queue?tab=schema_checks`,
lists every check attached in the namespace, so a check that drifted, could not run or
was left on earlier content is seen without opening its item. Every role that reads the
namespace sees the tab. Nothing is read until it opens; it then calls
`knowledge.schema_checks.list` for the page's namespace with the caller's role, and
again when the filter changes and after a detach.

- Above the list, the number of attached checks (`counts.total`) and one chip for each
  state with its number from `counts.by_state`, in the order `drift`, `unable`,
  `out_of_date`, `missing`, `never_run`, `passed`. The numbers cover the whole
  namespace whatever the filter, as the operation answers them.
- A chip filters the list to its state, and several may be chosen. The choice is sent as
  the operation's `state` list and kept in the address as `check_state`, the states
  joined by commas (`?tab=schema_checks&check_state=drift,unable`); a value that is no
  state is dropped. Opening another tab or switching namespace removes it.
- A row shows the target's key (a **Document** badge for a document, the agent for a
  memory that has one), the registration's name, the state in the section's words with
  the reason for `unable`, and when the newest result was checked, marked when it is of
  earlier content or of an earlier definition.
- A row opens its document's preview or its memory's drawer with the Schema check
  section open, where the check is run, changed or detached.
- A check in state `missing` has nothing to open, so its row offers **Detach**. It stays
  in view for every role, unavailable below admin with the role it needs. It asks first,
  sends an empty `objects` through `knowledge.schema_checks.set` and reads the list
  again; a refusal is said and the row stays. Results already recorded are kept.

The list is whole, at most 500 rows, and the tab draws 50 at a time. A namespace with no
check says where one is attached, a filter that matches none offers to clear it, a failed
read shows the failure with **Retry**, and a server that does not serve the operation
gets its own line. The tab counts and derives nothing, and it adds nothing to the Review
queue's count in the rail.

## From a failed check to a report

A [knowledge report](knowledge-reports.md) about the checked memory or document cites a
result as evidence with the reference `schema_check:<result id>`, the `result_id` that
`knowledge.schema_checks.run` and `knowledge.schema_checks.get` serve:

```bash
loom call knowledge.reports.submit kind=outdated target_kind=memory \
  target_key=<memory key> agent=<agent> problem=<text> \
  evidence:='["schema_check:<result id>"]'
```

Whoever files the report cites the result: a writer of the namespace, a person or an
agent. No report is filed when a check fails. Any result of the target is evidence,
whatever its outcome and whether or not it is of the current content or of a check that
is still attached: the result says what it evaluated.

A reference resolves only as a result of the report's own target, read in the report's
namespace (`result_exists` in `server/knowledge/store/schema_checks.py`). A result of
another item or of another namespace, and a result cited by a report about one user's
memory, about a mirrored copy of a document or with no target, is refused as not found,
the answer a missing result gets.

The report holds the reference and no copy of the result or its findings. Its reporter
and the namespace's maintainers read the reference while the result exists; after an
erasure removed the result, the report reads without it.

## In the weekly reminder

The [weekly reminder](stewardship.md#reminders) of a namespace that named a reminder
inbox counts the attached checks whose state is `drift`, `unable` or `out_of_date`, in
the `schema_checks_failing` key of the task's `waiting` map. One or more causes the
week's task, with nothing else waiting. A check in `missing` is not counted: a check
whose target is gone asks for no investigation of the content, and
`knowledge.schema_checks.list` serves it in that state. The count (`failing_count` in
`server/knowledge/app/schema_checks.py`) is derived by the function the list derives its
items with, so it equals the sum of the three states in the list's `counts.by_state` at
that moment, and it costs the list's one statement on the table and its head reads once
for each namespace the pass derives. The task holds the number alone. The key is left
out while a live replica is older than the table, and a count that cannot be read ends
the namespace's turn in that pass with nothing posted.

Without opening its item, a failing check is seen in two places: this count in the week's
task, and [the Schema checks tab](#the-schema-checks-tab) of the Review queue, which names
each check and its state.

## Bounds

| Bound                                   | Value |
| --------------------------------------- | ----- |
| Entries in one declaration              | 200   |
| Distinct tables in one declaration      | 20    |
| Characters in a declared type           | 128   |
| Characters in a database, table, column | 128   |
| Attached checks in a namespace          | 500   |

A name is a letter or an underscore followed by letters, digits or underscores, so a
declared name needs no quoting and is never read as two. A refusal names the entry and
the field, as in `objects[3].database`. The ceiling is checked only for a target that
has no check: changing an attached check is always admitted. None of the bounds is a
setting.

## The size the list is designed for

The list is designed for a namespace at the ceiling whose checks run hourly for a year:
500 attached checks over 4,380,000 rows. It is one statement over the namespace's range
of the sort key, grouped by target, that keeps the targets whose newest `define` or
`remove` row is a `define` and reads each one's newest result beside it. The result rows
are most of that range, so the statement aggregates in the order of the sort key instead
of hashing every row, and it picks a target's newest result by `at` alone, which no two
results of one target share. The statement reads neither `objects` nor `evidence`, the
two wide columns, and returns at most 501 rows; the heads of the listed targets are two
more reads, one for the memories and one for the documents. The list is whole: it has
no page and no cursor, and a result that reaches the statement's bound fails the call
instead of being served as the whole list.

Past the designed size the list slows in proportion to the namespace's rows. No row is
deleted to keep it fast.

## The row

`loom.knowledge_schema_checks` is an append-only `MergeTree` table ordered by
`(org, namespace, target_kind, target_key, agent, at)`. Each write appends one row:

- A `define` row carries a fresh `definition_id`, the target's `target_sha256` and
  `target_version`, the `source_name` and the canonical `objects`.
- A `remove` row carries the `definition_id` it ends and no hash, source or objects.
- A `result` row carries a fresh `event_id` (the result's id), the `definition_id` it
  evaluated, the `target_sha256` and `target_version` the run read, the `source_name`,
  the `source_id` of the registration used (the zero UUID when none was live), the
  `outcome`, the `reason`, the `ok_count` and the findings as `evidence`.

The newest `define` or `remove` row of a target says whether a check is attached, and a
row is stamped at least one millisecond after the newest row of its kind its call read,
so the order of a target's rows is the order of its writes. `target_kind`, `event`,
`outcome` and `reason` are plain strings, and the `outcome`, `reason`, `ok_count` and
`evidence` columns are empty on a `define` and a `remove` row. Every row carries the
identity tuple, the caller as `actor` and a `source_class`: `derived` on a result. A
document's row has agent `-`.

A healthy result is about 300 bytes; one with 200 findings is about 25 KB before
compression.

The audit row of a call keeps the target's kind, key and agent and a hash of the
declared objects.

## The lease and the fence

A set runs in this order: the request's shape, the fleet, the namespace's lease, the
registration and its allowlist, the target's head and the hash, the target's newest
row, the ceiling, the write.

- **The namespace's lease** `schema_checks.set/{org}/{namespace}` is held for 30 seconds
  at most and covers every read and the write. One call at a time changes a namespace's
  checks, so the equal-definition answer and the ceiling are exact under concurrent
  calls. A call that finds the lease held answers 503 with a one-second retry and has
  read nothing.
- **The write fence** `schema_checks.writer/{org}` is the durable lease the insert and
  both erasure steps take. Under it the write reads whether an erasure of the namespace
  or of the caller started since the call began, and refuses with 422 if one did. A
  definition refuses at once when the fence is busy; a result waits up to 5 seconds for
  it, because its run has already spent the source's time.
- **A run's claim** `schema_checks.run/{org}/{namespace}/{digest}` covers one run of one
  target, where the digest is a hash of the target's kind, key and agent. Its lifetime
  follows the source deadline, so a process that dies holding it blocks that one target
  for a bounded time. A run never takes the namespace's lease, so it does not wait
  behind an admin's change. The 10-second interval is read under the claim from the
  target's newest result. The claim, the interval and every result are rows in the
  store; no process holds state that decides an outcome.

Every statement on the table runs with sequential consistency, so a call that lands on
another replica than the last write still reads it.

## Erasure

The table has a census row and two steps:

- `schema_checks.delete` deletes a namespace's rows in a namespace erasure.
- `schema_checks.scrub` replaces the erased user as `actor` in a user erasure. The rows
  stay: the check belongs to the namespace's content, not to the admin who wrote it.

Both steps hold the write fence, so no row is written into a scope while its erasure
runs. Results have no retention: they leave through these two steps and no other way.
Removing a registration, detaching a check or deleting its target deletes no result. A
check that names a removed registration stays attached until an admin changes or
detaches it, and its runs answer `unable` with `source_removed`.

## Under the Postgres authority

Under the Postgres authority the definitions live in Postgres
`loom.knowledge_schema_checks`: one row per attached target, keyed by
`(org, namespace, target_kind, target_key, agent)`, holding its definition. A detach
deletes the row. A set, a run and both reads take the definitions from there. The results
stay appended to the ClickHouse table, written as described above, and a run's interval
and the newest results are read there with sequential consistency.

- A set reads the target's row and the namespace's count against its ceiling and writes
  the new row in one Postgres transaction. The transaction holds two advisory locks, the
  namespace's and the org's, the second shared, and both end with it. A set that finds
  either held answers 503 with a one-second retry and has written nothing. Under the
  locks an attach reads whether an erasure of the namespace or of the caller started
  since the call began, and refuses with 422 if one did. It reads the ledger, and while
  a user erasure is open the caller's spellings in the directory, on the transaction's
  connection, so a set holds one pooled connection; a ledger or directory it cannot read
  refuses the set with 422 too. A detach reads no erasure: it writes nothing an erasure
  would have to reach.
- Text Postgres cannot store, a NUL character or a lone surrogate, is refused with 422
  on a set: in the row's key, the source and the actor before any read, in the objects
  once the registration and the target's head are read. A read that names it finds no
  check.
- The Postgres step `pg_schema_checks.erase` deletes a namespace's rows, or rewrites an
  erased user as `actor`, holding the org's lock exclusive, so a set commits wholly
  before it or reads the erasure after it. It runs after `schema_checks.delete` and
  `schema_checks.scrub`, which still reach the results, and a Postgres restore runs it
  again from the erasure ledger. The residue census and `loom reconcile` count a user's
  definitions as the step finds them, by the user's spellings as `actor` whatever the
  user id, through a bitmap read of the index on `(org, actor)`.
- The first boot copies each attached target's newest ClickHouse definition into
  Postgres before the process serves, a page of 1,000 rows at a time read with
  sequential reads (step `heads_copied:knowledge_schema_checks`,
  [how a table moves](storage-layout.md#how-a-table-moves)). The ClickHouse definitions
  stay, frozen: no request reads them, and the two ClickHouse steps keep reaching them.
  A target whose newest definition holds text Postgres cannot store is left out; the log
  names each such target and counts them at the end of the walk.

Under ClickHouse-only every statement runs on the ClickHouse table, as the sections
above describe.

## What fails closed

- A live replica whose schema version is below the table's migration, or a fleet whose
  heartbeats cannot be read, refuses a set and a run with 503 and a 30-second retry. A
  set reads the fleet before the lease and again under it; a run reads it before
  anything stored.
- A token narrowed to read scopes cannot call any of the four operations.
- Every failure to reach the source or to read its grants is `unable`:
  `grants_unreadable` is never `drift` or `passed`, and `passed` needs every declared
  object granted and present.
- A result that was not stored is not answered: a failed or refused insert fails the
  call.
- A newest result whose outcome or reason a build does not know reads `never_run`.
- A head that cannot be read refuses the read with 503; a list that reaches its bound
  fails.
- A registration that is missing or removed, a database outside its allowlist, a
  malformed or repeated entry and a declaration over a bound are refused with 422 and
  store nothing.
- A changed target is refused with 409, never bound to the hash the caller sent.
- Under the Postgres memory authority the head readers wait for ClickHouse to hold what
  was committed, and answer 503 past the wait.

## Measured

`tests/integration/test_schema_check_measurements.py` runs checks against a live source
and compares each result with what the account itself meets: its own
`SELECT <declared columns> FROM <table> LIMIT 0`, in a session of its own, succeeds or
is refused with access denied. Only the test selects from a data table; the check never
does. The tables below are what the test read on ClickHouse 26.11.14.9, one node. Each
account is read-only (`readonly = 2`) and registered as a source for schema checks only.
Each check is attached to a shared memory of its own and run once: one for each account
and grant case, and one for each of the two views. The test fails on a build that reads
a case differently. To measure another build, run that test file against a ClickHouse of
that build.

A result is wrong in one of three ways:

- Wrong `access_refused`: the run answers `unable` with `access_refused` and the
  account's select succeeds.
- Wrong `drift`: the run answers `drift` and every declared object exists with its
  declared type.
- Wrong `passed`: the run answers `passed` and the account's select is refused.

### What the source shows by grant

The table is `t (a UInt64, b String, c DateTime)` and the check declares `a` as `UInt`
and `b` as `String`. `no_grant` holds no grant on `t`, `select_table` holds
`SELECT ON t`, `select_column` holds `SELECT(a) ON t` and `show_columns` holds
`SHOW COLUMNS ON t` alone. Each account reads the system tables and asks the grant
checks itself.

| Account         | `system.tables` shows `t` | `system.columns` shows | `CHECK GRANT SELECT(a)` | `CHECK GRANT SELECT(a, b)` | The check                  |
| --------------- | ------------------------- | ---------------------- | ----------------------- | -------------------------- | -------------------------- |
| `no_grant`      | no                        | none                   | refused                 | refused                    | `unable`, `access_refused` |
| `select_table`  | yes                       | `a`, `b`, `c`          | granted                 | granted                    | `passed`                   |
| `select_column` | yes                       | `a`                    | granted                 | refused                    | `unable`, `access_refused` |
| `show_columns`  | yes                       | `a`, `b`, `c`          | refused                 | refused                    | `unable`, `access_refused` |

`system.columns` shows an account the columns it may select or show, so a column hidden
by grant is absent there as a dropped one is. No hidden column read as drift: the grant
check of a table is asked for its declared columns together, and a refused one reads
every declared column of the table as `not_granted`, `a` of `select_column` included,
before any metadata is read.

### Grant cases

The table is `t (a UInt64, b String)` and the view is `v AS SELECT a, b FROM t`. The
check declares `a` as `UInt` and `b` as `String`, of `v` in the two view cases and of
`t` in the others.

| Case                | Grants                                                 | The check                  | The account's own select | Wrong          |
| ------------------- | ------------------------------------------------------ | -------------------------- | ------------------------ | -------------- |
| `direct`            | `SELECT ON t`                                          | `passed`                   | succeeds                 | no             |
| `default_role`      | A role that holds `SELECT ON t`, a default role        | `passed`                   | succeeds                 | no             |
| `non_default_role`  | The same role, then `ALTER USER ... DEFAULT ROLE NONE` | `unable`, `access_refused` | access denied            | no             |
| `database_wide`     | `SELECT ON <database>.*`                               | `passed`                   | succeeds                 | no             |
| `columns_cover`     | `SELECT(a, b) ON t`                                    | `passed`                   | succeeds                 | no             |
| `columns_short`     | `SELECT(a) ON t`                                       | `unable`, `access_refused` | access denied            | no             |
| `table_revoked`     | `SELECT ON <database>.*`, then `REVOKE SELECT ON t`    | `unable`, `access_refused` | access denied            | no             |
| `column_revoked`    | `SELECT ON t`, then `REVOKE SELECT(b) ON t`            | `unable`, `access_refused` | access denied            | no             |
| `view_without_base` | `SELECT ON v` only                                     | `passed`                   | access denied            | wrong `passed` |
| `view_with_base`    | `SELECT ON v` and `ON t`                               | `passed`                   | succeeds                 | no             |

`non_default_role` takes the role out of the account's default roles after the account
registered, because a registration refuses an account that holds a role outside its
default roles.

`view_without_base` is the one wrong result. The source answers the grant check of `v`
as granted and shows `v` and its columns with their types, so the run answers `passed`.
The account's select from `v` is refused for the missing `SELECT ON t`: a view created
with the source's defaults reads its base table with the grants of the account that
selects.

### Computed columns of a view

The table is
`src (n UInt32, i Int32, f Float32, d Decimal(18, 2), s String, ts DateTime, flag UInt8)`.
The view `totals` selects the aggregates over it and the view `each_row` the row
expressions. Each column is declared with the family a maintainer reads from its
expression; the decimal sum is declared with its exact type, because the comparison has
no decimal family. The account holds `SELECT` on both views and on `src`.

| Column          | Expression                                     | Declared         | Live type          | Finding     |
| --------------- | ---------------------------------------------- | ---------------- | ------------------ | ----------- |
| `sum_n`         | `sum(n)`                                       | `UInt`           | `UInt64`           | as declared |
| `sum_i`         | `sum(i)`                                       | `Int`            | `Int64`            | as declared |
| `sum_f`         | `sum(f)`                                       | `Float`          | `Float64`          | as declared |
| `sum_d`         | `sum(d)`                                       | `Decimal(38, 2)` | `Decimal(38, 2)`   | as declared |
| `count_all`     | `count()`                                      | `UInt`           | `UInt64`           | as declared |
| `count_flagged` | `countIf(flag = 1)`                            | `UInt`           | `UInt64`           | as declared |
| `uniq_s`        | `uniqExact(s)`                                 | `UInt`           | `UInt64`           | as declared |
| `avg_n`         | `avg(n)`                                       | `Float`          | `Float64`          | as declared |
| `n_plus`        | `n + 1`                                        | `UInt`           | `UInt64`           | as declared |
| `n_minus`       | `n - 1`                                        | `Int`            | `Int64`            | as declared |
| `n_times`       | `n * 2`                                        | `UInt`           | `UInt64`           | as declared |
| `n_divided`     | `n / 2`                                        | `Float`          | `Float64`          | as declared |
| `n_int_div`     | `intDiv(n, 2)`                                 | `UInt`           | `UInt32`           | as declared |
| `if_string`     | `if(flag = 1, s, '')`                          | `String`         | `String`           | as declared |
| `if_number`     | `if(flag = 1, n, 0)`                           | `UInt`           | `UInt32`           | as declared |
| `multi_if`      | `multiIf(n > 10, 'high', n > 1, 'mid', 'low')` | `String`         | `String`           | as declared |
| `if_null`       | `if(flag = 1, n, NULL)`                        | `UInt`           | `Nullable(UInt32)` | as declared |
| `to_date`       | `toDate(ts)`                                   | `DateTime`       | `Date`             | as declared |
| `start_of_hour` | `toStartOfHour(ts)`                            | `DateTime`       | `DateTime`         | as declared |
| `yyyymm`        | `toYYYYMM(ts)`                                 | `UInt`           | `UInt32`           | as declared |
| `date_diff`     | `dateDiff('day', ts, now())`                   | `Int`            | `Int64`            | as declared |

Where `optimize_if_transform_const_strings_to_lowcardinality` is on, ClickHouse's default
from 26.12, `multi_if` reads `LowCardinality(String)`. The comparison ignores the
wrapper, so its finding is the same.

### Counts

| Count                                              | Value   |
| -------------------------------------------------- | ------- |
| Declared columns hidden by grant and read as drift | 0 of 8  |
| Grant cases that read a wrong `access_refused`     | 0 of 10 |
| Grant cases that read a wrong `drift`              | 0 of 10 |
| Grant cases that read a wrong `passed`             | 1 of 10 |
| Computed columns that read a wrong `drift`         | 0 of 21 |

## Rolling upgrades

A build without the table has no erasure step for it and answers the operation as an
unknown one. So `knowledge.schema_checks.set` and `knowledge.schema_checks.run` refuse
while any live replica's schema version is below the table's migration, or no heartbeat
has been read (`require_fleet`, `SCHEMA_CHECKS_MIGRATION`), and no row exists before
every replica can erase it
([rolling upgrades](rolling-upgrades.md), rule 135). After a rollback, an erasure the
older build runs leaves the rows; the
[rollback note](../operations/upgrades.md#rollback) says what to run again.

A build without the `query_log` column registers every source for drafting, so a
registration for schema checks only waits for the fleet in the same way (rule 136).

The two reads write nothing and have no fleet gate: a replica that serves them has the
table, and a build without them answers them as unknown operations. A build that has
the reads and not the run serves every check as `never_run`, `out_of_date` or
`missing`, never `passed`.

A build that does not know the `schema_check:` evidence reference refuses it on a
report, serves a report that holds one without it, and refuses more evidence on that
report; nothing is gated (rule 145).

The definitions move to Postgres under the Postgres authority only in a release whose
upgrade is a full stop, so no build that writes them to ClickHouse runs beside one that
reads them from Postgres (rule 380).

## Alternatives considered

- **A tracker source.** A tracker source is an entry of the organization's source map,
  added by a writer or set in the operator's configuration, with one database mapped
  onto an issue tracker's tables. A check needs a source that a namespace admin
  registers with a database allowlist and that the namespace's erasure deletes, which
  the query-history registration already is.
- **A table for definitions and one for results.** Two tables need two erasure steps,
  two census rows and a join on every read. One append-only table keyed by target holds
  both kinds of event, and the newest row of each kind is one aggregate.
- **A separate operation to detach.** Detaching is the declaration of no objects, so
  `set` with an empty list covers it with the same lease, fence and audit.
- **Binding the registration's id.** An id changes when a registration is removed and
  added again, as an admin does to rotate a credential or to change its form. Binding
  the name keeps the check attached through that.

## Source entry points

- `server/knowledge/domain/schema_checks.py` — the vocabulary, the bounds, the
  canonical form of a declaration, `evaluate` and `state_of`.
- `server/knowledge/app/schema_checks.py` — the four handlers, `require_fleet`, and
  `failing_count`, which the reminder pass (`server/memory/app/reminders.py`) calls.
- `server/knowledge/store/schema_checks.py` — every statement on the ClickHouse table.
- `server/knowledge/store/pg_schema_checks.py` — the definitions under the Postgres
  authority, and `server/knowledge/app/schema_checks_boot.py`, the first boot's copy.
- `server/knowledge/store/schema_check_remote.py` — the read of a source: the grant
  checks and the two metadata reads.
- `server/knowledge/api/ops_schema_checks.py`,
  `server/knowledge/api/models_schema_checks.py` — the operations and their wire
  models.
- `server/knowledge/app/report_refs.py` — the read of a `schema_check:` reference a
  report cites.
- `server/cli/knowledge_schema_checks.py` — `loom knowledge schema-checks`: the list,
  the loop over its targets, the waits and the exit code, and the commands that read,
  attach and detach one check.
- `server/knowledge/app/query_history_sources.py` — the registration and its two forms.
- `server/memory/app/stewardship.py`, `server/knowledge/app/document_reads.py` — the
  head readers.
- `server/erasure/store/steps_ledgers.py` — `delete_schema_checks_by_namespace`,
  `scrub_schema_checks_by_user`; `server/erasure/store/steps_pg.py` —
  `delete_pg_schema_checks_by_namespace`, `scrub_pg_schema_checks_by_user`.

## Invariants

- A check changes no content, review or rank, and no read of its target depends on one.
- A report cites a result by reference and holds no copy: the one read outside the
  operation group asks whether a result of the report's target exists.
- A definition binds the hash its caller read.
- A check stores the registration's name and no credential, host or account.
- No model writes or extends a declaration.
- Every write waits for a fleet whose erasure covers the table.
- A state is derived from the live head and the newest result on the read and is
  stored nowhere.
- A read serves the registration's name and no content hash.
- A result is evidence about a source: it changes no belief and no state of its target.
- The weekly reminder counts failing checks by the list's derivation and holds the
  number alone; an unread count posts nothing and an unfinished rollout sends no number.
- The source receives grant checks and two metadata reads built from validated names,
  and no statement on a data table.
- An unstored result is never answered.

## Related

- [Definition drafts](definition-drafts.md) — the registration a check names.
- [Stewardship](stewardship.md) — the head readers and the targets they refuse.
- [Knowledge reports](knowledge-reports.md) — the report that cites a result.
- [Rolling upgrades](rolling-upgrades.md) — rules 135, 136 and 145.
