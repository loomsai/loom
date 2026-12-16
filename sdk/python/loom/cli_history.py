"""`loom history get`, `list`, `search`, `changes`, `versions`, `coverage`, `run`,
`revisions`, `compare`, `amend` and `restore`: read what one memory key, or a whole
namespace, held at another time, search it as it was, what changed between two times,
the revisions of one key, what a read at another time can answer for, what a run was
served, and the revisions of one item that reads were served, with two of them compared
by their runs; correct what a key says about a past period; and write an earlier
version of a key back.

  loom history get deploy_window --namespace team --known-as-of 2030-01-01T09:00:00Z
  loom history get deploy_window --namespace team --as-of 2029-06-01
  loom history get deploy_window --namespace team --version 1893456000000000000
  loom history get 6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b11 --id --known-as-of 2030-01-01
  loom history get deploy_window --namespace team --as-of 2029-06-01 --json --fail-incomplete
  loom history get --skill deploy-notes --namespace team --known-as-of 2030-01-01T09:00:00Z
  loom history get --guide --namespace team --known-as-of 2030-01-01T09:00:00Z
  loom history list --namespace team --known-as-of 2030-01-01T09:00:00Z --prefix deploy/
  loom history list --namespace team --as-of 2029-06-01 --all --json --fail-incomplete
  loom history list --records service_owner --namespace team --as-of 2029-06-01 \
      --filter tier=gold
  loom history list --definitions --namespace team --known-as-of 2030-01-01T09:00:00Z
  loom history search "deploy window" --namespace team --known-as-of 2030-01-01T09:00:00Z
  loom history search "who owns billing" --namespace team --as-of 2029-06-01 --answer
  loom history changes --namespace team --since 2030-01-01 --kind deleted --all
  loom history versions deploy_window --namespace team --since 2030-01-01
  loom history versions deploy_window --namespace team --diff 1893456000000000000 \
      1893542400000000000
  loom history restore deploy_window --namespace team --version 1893456000000000000
  loom history coverage --namespace team --known-as-of 2030-01-01T09:00:00Z
  loom history coverage --namespace team --since 2029-12-01 --fail-incomplete
  loom history amend oncall_owner --namespace team --from 2030-01-05 --to 2030-01-15 \
      --value "the on-call owner was B" --reason "roster fix"
  loom history run 7c1f0a9e --namespace team --content
  loom history run --request-id 01JAZ9 --namespace team --json --fail-incomplete
  loom history run --served-key deploy_window --namespace team
  loom history run 7c1f0a9e --namespace team --also-namespace alice-home
  loom history revisions deploy_window --namespace team
  loom history compare deploy_window 1893488400000000000 1893574800000000000 --namespace team

`--known-as-of` is a record time: the answer is what a read at that instant would have
returned. `--as-of` is a world time: the answer is what memory says held on that date.
Send both to ask what was believed at one about the other. `--version` names one
revision by its version stamp and takes neither. A time with no zone is read as UTC.
`--stated-only` makes an `--as-of` read count only versions whose writer stated a date.

The key is read under `--agent`, `--user-id` and `--session-id`; the default agent `*`
reads the key under whichever agent wrote it. With `--id` the argument is a memory id,
read with `memory.get_by_id`, and `--namespace` is not needed.

`loom history get` prints the coverage sentence first: which clock was read, whether
the answer is complete and what it leaves out. Then the verdict, and for a served
version its times and its text. `--json` prints the operation's answer instead.

`loom history get --skill NAME` reads the revision of a namespace's skill that was
published at `--known-as-of`, with `skill.get`, and `loom history get --guide` the
revision of the namespace's guide that was current then, with `namespace.guide_get`.
Both have a record time only. Each prints the revision, whether it has changed since
and when, its text, and the coverage sentence last. A skill's text is headed
"not served now" when the skill no longer serves that revision: read it, do not follow it.

`loom history list` lists the keys the namespace held then, in key order, with
`memory.list`: one line an entry (the key, when its version was recorded, what happened
to the key since, the start of its text) and the coverage sentence last. The default
lists the keys under no user and no session; `--user-id '*'` and `--session-id '*'`
list every user's and every session's. A page holds up to `--limit` keys; while the
list has not ended, the line before the coverage sentence gives the `--cursor` of the
next page, which is sent with the same times and filters. `--all` follows the cursor to
the end: every page reads the record time of the first, and each is printed as it
arrives, so a page the server refuses leaves those before it printed and the cursor to
resume from.
`--json` prints each page's answer on one line.

`loom history list --records SCHEMA` lists the typed records the schema held at
`--known-as-of`, or with `--as-of` the record that applied then for each key, with
`memory.record.query`: one line a record (its key, or its id when it has none, when its
version was recorded, what happened to the record since, the start of its fields), a
line when more records matched than `--limit`, and the coverage sentence last.
`--filter FIELD=VALUE` keeps the records whose field holds that text and may be repeated.

`loom history list --definitions` lists the definitions the namespace shared at
`--known-as-of`, with `memory.definitions.list`, which takes an administrator: one line
a definition (its key, its term, `governed` or `lapsed` with the reason, when it was
promoted), the count against the ceiling, and the coverage sentence last. Definitions
have a record time only. A definition whose text was deleted since is listed by its key
with no term.

`loom history search` searches what the namespace held then, with `memory.search`: one
line a hit (the key, when its version was recorded, `vector` or `words` for what matched
it, what happened to the key since, the start of its text) and the coverage sentence
last. Only this namespace is searched, and the ranking and the vectors are today's. The
default searches every agent's, every user's and every session's keys, and the copies
the namespace shared then, each marked `(shared)` after its key; `--shared` searches
those copies alone. `--answer` asks `memory.ask` instead and prints the answer, or that
it abstained, above the hits.

`loom history search --documents` searches the passages the namespace's documents
held at `--known-as-of`, with `knowledge.search`: one line a hit (the document, when
its ingestion was recorded, what happened to it since, the start of the passage) and
the coverage sentence last. Documents have a record time only.

`loom history document SOURCE_URI` reads a document as it was recorded at
`--known-as-of`, or at `--revision N`, with `knowledge.get`: its title, its marks
(`changed since`, `deleted since`, `may have been deleted then`), its text or the
passages an earlier ingestion wrote, and the coverage sentence last. The title and tags
of an answer made of passages are today's. `--revisions` lists the document's
ingestions instead, newest first, with `knowledge.inspect`: one line an ingestion (its
revision, when it was recorded, when it was retired, its passages).

`loom history changes` lists the keys that changed after `--since` and by `--until`
(now when it is not given), with `memory.changes`: the counts by kind for the whole
window first, then one line a change (the kind, the key, when it took effect, who wrote
it) and the coverage sentence last. No line carries a text. `--kind` keeps the lines to
that kind and may be repeated; the counts are not narrowed. The default lists every
agent's, user's and session's keys the token may read; `--agent`, `--user-id` and
`--session-id` keep it to one. `--all` follows the cursor to the end.

`loom history versions` lists the revisions of one key, newest first, with
`memory.history`: one line a revision (its version, when it was recorded, who wrote it,
its status, the world-time period it holds for with where its start came from,
`amended` for a correction of a past period, when and why it was redacted, why its text
is withheld, the record-time period it stood for and, for a rejected revision, the
reason given). `--since` and `--until` keep the revisions recorded in that period.
`--diff A B` reads the two versions with `memory.get`, prints who wrote each and when,
and a unified diff of the two texts, or says which side is redacted or withheld.

`loom history restore` writes an earlier version of a key back as a new version, with
`memory.update_by_id`. It prints what it would do and sends nothing until `--apply`:
`loom history restore --help` describes it.

`loom history coverage` says what a read of the namespace at another time can answer
for, with `namespace.history_coverage`, and reads no content: one line a kind of
content (the kind, the level it is answered at, when its history is retained from, and
why the level is not exact), what the answer would leave out, and the coverage
sentence last. `--known-as-of` and `--as-of` name one instant; with neither the
instant is now. `--since`, with `--until` (now when it is not given), names a period:
what is left out is listed for each end, then the counts of the keys that changed in
it by kind, then the sentence of the start and the sentence of the end.

`loom history amend` corrects what a key says about a past period, with
`memory.amend`: `--value`, or the text of `--value-file`, is recorded as what the key
held from `--from` up to, not including, `--to`. The key's current text is kept, and its
start moves to `--to` when the period ends after that start or the text has no known
start. It prints the versions of the correction and of the current text's new copy and,
when the start moved, the new start.
The key is resolved across the namespace unless `--agent`, `--user-id` or
`--session-id` narrows it. `--if-match` amends only while the current text carries that
content hash. It is a write: it prints no coverage sentence. Exit 1 when no live row
carries the key.

`loom history run RUN_ID` lists what a run was served, with `run.reliance`: one line an
item (its kind, its key, its state, the version its report named, the versions it was
served at, when it was last served, and with `--content` how the history names the
revision and what happened to the item since) and the coverage sentence last. A revision
every read of which carried a time field is marked `past-time read`. `--request-id ID`
lists what one request served instead of a run. `--content` prints under each revision
the text the run was served, where its history retains it, and under the item what it
says now when that differs; a revision that is not retained, removed or withheld says so
and prints no text. `--key` keeps the items with that key and may be repeated.
`--served-key KEY` lists the runs that were served one item instead, with `run.list`: a
memory key, or with `--kind` a document's source URI or a skill's name.
`--also-namespace NS` also lists what the run was served from another namespace you can
read, and may be repeated (`@me` is the end user's personal collection): an item another
namespace holds is marked `in NS` after its state. It goes with RUN_ID alone, not with
`--request-id`, `--served-key` or `--content`, and the command exits 1 when the server
did not read the namespaces.

`loom history revisions` lists the revisions of one item that reads were served, with
the runs that read each, and `loom history compare` compares two of them by their runs:
`loom history revisions --help` describes both.

What the server did not apply or could not read is printed on standard error after the
output; with `--json`, only when standard output does not hold the answer, which carries
both.

Exit 0 when the server answered for the time asked, whatever the verdict. Exit 1 when
the server refuses the call, its answer carries no coverage, or it names a bound in
`ignored_args`: it did not answer for the time asked. Exit 2 when no time is named:
`loom call memory.get`, `loom call memory.list` and `loom call memory.search` read
today's state, and a change list needs `--since`; `loom history coverage` with no time
reads now. Exit 3 with `--fail-incomplete` when the coverage of the answer, or of any
page of a list, is not complete, or it carries none; for a change list, when the last
page is not complete or
any page names a gap other than `cut`; for `coverage`, when the block of the instant,
or of either end of a period, is not complete. `loom history run` needs no time: it exits 1
when the answer carries no coverage and 3 with `--fail-incomplete` when its coverage is
not complete.
"""

from __future__ import annotations

import argparse
import asyncio
import difflib
import json
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from loom import cli_history_restore, cli_history_served
from loom.cli_curator import _line, _session, _session_options
from loom.cli_output import notes, print_note_lines, print_notes
from loom.cli_runs import status_text
from loom.cli_skill import _text
from loom.errors import PastTimeNotAnswered

GET_OP = "memory.get"
GET_BY_ID_OP = "memory.get_by_id"
LIST_OP = "memory.list"
SEARCH_OP = "memory.search"
# The agent a hit of a shared copy carries.
_SHARED_AGENT = "_shared"
ASK_OP = "memory.ask"
CHANGES_OP = "memory.changes"
VERSIONS_OP = "memory.history"
COVERAGE_OP = "namespace.history_coverage"
AMEND_OP = "memory.amend"
SKILL_OP = "skill.get"
RECORDS_OP = "memory.record.query"
DEFINITIONS_OP = "memory.definitions.list"
DOCUMENT_OP = "knowledge.get"
DOCUMENT_SEARCH_OP = "knowledge.search"
INSPECT_OP = "knowledge.inspect"
GUIDE_OP = "namespace.guide_get"
CHANGE_KINDS = ("added", "revised", "retired", "deleted", "restored")
# The characters of an entry's text one line of `loom history list` shows.
_TEXT_CHARS = 80

# The item fields printed for a served version, in order, with their labels.
_TIMES = (
    ("recorded_at", "recorded"),
    ("superseded_at", "superseded"),
    ("valid_from", "holds from"),
    ("redacted_at", "redacted"),
)


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "history",
        help="read what a memory key or a namespace held at another time, or what a run "
        "was served, with what the answer covers",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    get = actions.add_parser(
        "get",
        help="one key at a record time, about a world time, or at one version",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    get.add_argument(
        "key", metavar="MEMORY_KEY", nargs="?", help="the key, or with --id the memory id"
    )
    get.add_argument(
        "--skill", metavar="NAME", help="read this skill of the namespace, not a memory key"
    )
    get.add_argument(
        "--guide", action="store_true", help="read the namespace's guide, not a memory key"
    )
    get.add_argument("--namespace", help="the key's namespace (not needed with --id)")
    get.add_argument("--agent", default="*", help="the agent the key is under (default: any)")
    get.add_argument("--user-id", help="the user the key is under (default: none)")
    get.add_argument("--session-id", help="the session the key is under (default: none)")
    get.add_argument("--id", action="store_true", help="MEMORY_KEY is a memory id")
    get.add_argument(
        "--version", type=int, metavar="STAMP", help="the revision with this version stamp"
    )
    _shared_options(get)
    listed = actions.add_parser(
        "list",
        help="the keys a namespace held at a record time or about a world time",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    listed.add_argument("--namespace", required=True, help="the namespace to list")
    listed.add_argument("--agent", default="*", help="only this agent's keys (default: any)")
    listed.add_argument(
        "--user-id",
        help="only this user's keys, or '*' for every user's (default: keys under no user)",
    )
    listed.add_argument(
        "--session-id",
        help="only this session's keys, or '*' for every session's "
        "(default: keys under no session)",
    )
    listed.add_argument("--prefix", help="only keys that start with this text")
    listed.add_argument("--type", dest="memory_type", help="only this memory type")
    listed.add_argument(
        "--tag", action="append", default=[], help="only entries with this tag (repeatable)"
    )
    listed.add_argument(
        "--records",
        metavar="SCHEMA",
        help="list this schema's typed records, not memory keys",
    )
    listed.add_argument(
        "--filter",
        action="append",
        default=[],
        metavar="FIELD=VALUE",
        help="with --records, only records whose field holds this text (repeatable)",
    )
    listed.add_argument(
        "--definitions",
        action="store_true",
        help="list the namespace's shared definitions, not memory keys",
    )
    listed.add_argument("--limit", type=int, default=100, help="keys a page (default: 100)")
    listed.add_argument("--cursor", help="the next-page cursor a previous page printed")
    listed.add_argument("--all", action="store_true", help="follow the cursor to the last page")
    _shared_options(listed)
    changes = actions.add_parser(
        "changes",
        help="the keys that changed between two record times, without their text",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    changes.add_argument("--namespace", required=True, help="the namespace to read")
    changes.add_argument("--since", metavar="TIME", help="record time the window opens after")
    changes.add_argument("--until", metavar="TIME", help="record time it closes at (default: now)")
    changes.add_argument("--agent", help="only this agent's keys (default: every agent's)")
    changes.add_argument("--user-id", help="only this user's keys (default: every user's)")
    changes.add_argument("--session-id", help="only this session's keys (default: every one's)")
    changes.add_argument(
        "--kind",
        action="append",
        default=[],
        choices=CHANGE_KINDS,
        help="only changes of this kind (repeatable); the counts are not narrowed",
    )
    changes.add_argument("--limit", type=int, default=500, help="changes a page (default: 500)")
    changes.add_argument("--cursor", help="the next-page cursor a previous page printed")
    changes.add_argument("--all", action="store_true", help="follow the cursor to the last page")
    changes.add_argument("--json", action="store_true", help="print each page's answer")
    changes.add_argument(
        "--fail-incomplete",
        action="store_true",
        help="exit 3 when the last page is not complete, or a page names a gap other than cut",
    )
    _session_options(changes)
    _add_search(actions)
    _add_versions(actions)
    _add_coverage(actions)
    _add_document(actions)
    _add_amend(actions)
    _add_run(actions)
    cli_history_restore.add_restore(actions)
    cli_history_served.add_parsers(actions)


def _add_search(actions: Any) -> None:
    """The `search` command: the hits of a search at another time, or an answer."""
    search = actions.add_parser(
        "search",
        help="search what a namespace held at a record time or about a world time",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    search.add_argument("query", metavar="QUERY", help="the words or the question")
    search.add_argument("--namespace", required=True, help="the namespace to search")
    search.add_argument("--agent", default="*", help="only this agent's keys (default: any)")
    search.add_argument("--user-id", help="only this user's keys (default: every user's)")
    search.add_argument("--session-id", help="only this session's keys (default: every session's)")
    search.add_argument("--type", dest="memory_type", help="only this memory type")
    search.add_argument(
        "--tag", action="append", default=[], help="only hits with this tag (repeatable)"
    )
    search.add_argument("--top-k", type=int, default=5, help="hits to return (default: 5)")
    search.add_argument(
        "--answer",
        action="store_true",
        help="ask memory.ask and print its answer above the hits it read",
    )
    search.add_argument(
        "--shared",
        action="store_true",
        help="search only the copies the namespace shared then (not with --answer or --documents)",
    )
    search.add_argument(
        "--documents",
        action="store_true",
        help="search the namespace's documents with knowledge.search (needs --known-as-of)",
    )
    _shared_options(search)


def _add_document(actions: Any) -> None:
    """The `document` command: a document as recorded at a time or at a revision, or
    the list of its ingestions."""
    document = actions.add_parser(
        "document",
        help="read a document as it was recorded at a time or at a revision",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    document.add_argument("source_uri", metavar="SOURCE_URI", help="the document to read")
    document.add_argument("--namespace", required=True, help="the document's namespace")
    document.add_argument(
        "--known-as-of", metavar="TIME", help="record time: the document as recorded then"
    )
    document.add_argument("--revision", type=int, help="the document at this revision")
    document.add_argument(
        "--revisions", action="store_true", help="list the document's ingestions instead"
    )
    document.add_argument("--json", action="store_true", help="print the operation's answer")
    document.add_argument(
        "--fail-incomplete",
        action="store_true",
        help="exit 3 when the answer's coverage is not complete, or it carries none",
    )
    _session_options(document)


def _add_versions(actions: Any) -> None:
    """The `versions` command: the revisions of one key, or a diff of two."""
    versions = actions.add_parser(
        "versions",
        help="the revisions of one key, or a diff of two of them",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    versions.add_argument("key", metavar="MEMORY_KEY", help="the key whose revisions are listed")
    versions.add_argument("--namespace", required=True, help="the key's namespace")
    versions.add_argument("--agent", default="*", help="the agent the key is under (default: any)")
    versions.add_argument("--user-id", help="the user the key is under (default: none)")
    versions.add_argument("--session-id", help="the session the key is under (default: none)")
    versions.add_argument("--since", metavar="TIME", help="only revisions recorded after it")
    versions.add_argument("--until", metavar="TIME", help="only revisions recorded by it")
    versions.add_argument("--limit", type=int, default=50, help="revisions a page (default: 50)")
    versions.add_argument("--cursor", help="the next-page cursor a previous page printed")
    versions.add_argument("--json", action="store_true", help="print the operation's answer")
    versions.add_argument(
        "--diff",
        nargs=2,
        type=int,
        metavar=("A", "B"),
        help="compare the texts of the revisions with these two version stamps",
    )
    _session_options(versions)


def _add_coverage(actions: Any) -> None:
    """The `coverage` command: one instant, a period, or neither for now."""
    coverage = actions.add_parser(
        "coverage",
        help="what a read of a namespace at another time can answer for, with no content",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    coverage.add_argument("--namespace", required=True, help="the namespace asked about")
    coverage.add_argument(
        "--known-as-of", metavar="TIME", help="record time of the instant (default: now)"
    )
    coverage.add_argument("--as-of", metavar="TIME", help="world time of the instant")
    coverage.add_argument(
        "--since", metavar="TIME", help="record time a period opens after, in place of an instant"
    )
    coverage.add_argument(
        "--until", metavar="TIME", help="record time the period closes at (default: now)"
    )
    coverage.add_argument("--json", action="store_true", help="print the operation's answer")
    coverage.add_argument(
        "--fail-incomplete",
        action="store_true",
        help="exit 3 when the block, or either block of a period, is not complete",
    )
    _session_options(coverage)


def _add_run(actions: Any) -> None:
    """The `run` command: what a run or a request was served, or the runs an item was
    served to."""
    run = actions.add_parser(
        "run",
        help="what a run was served, as it was then beside what it says now",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    run.add_argument("run_id", metavar="RUN_ID", nargs="?", help="the run")
    run.add_argument("--namespace", required=True, help="the run's namespace")
    run.add_argument(
        "--request-id", metavar="ID", help="list what this one request served, not a run"
    )
    run.add_argument(
        "--content",
        action="store_true",
        help="print the text each revision was served with, and what the item says now",
    )
    run.add_argument(
        "--key", action="append", default=[], metavar="KEY", help="only this item; repeatable"
    )
    run.add_argument(
        "--also-namespace",
        dest="also_namespace",
        action="append",
        default=[],
        metavar="NS",
        help="also list what the run was served from this namespace; repeatable, "
        "@me is the end user's personal collection",
    )
    run.add_argument(
        "--served-key", metavar="KEY", help="list the runs that were served this item instead"
    )
    run.add_argument(
        "--kind",
        choices=("memory", "document", "skill"),
        default="memory",
        help="what --served-key names (default: memory)",
    )
    run.add_argument("--json", action="store_true", help="print the operation's answer")
    run.add_argument(
        "--fail-incomplete",
        action="store_true",
        help="exit 3 when the answer's coverage is not complete, or it carries none",
    )
    _session_options(run)


def _add_amend(actions: Any) -> None:
    """The `amend` command: the corrected text of one key for a past period."""
    amend = actions.add_parser(
        "amend",
        help="correct what one key says about a past period, keeping its current text",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    amend.add_argument("key", metavar="MEMORY_KEY", help="the key to correct")
    amend.add_argument("--namespace", required=True, help="the key's namespace")
    amend.add_argument(
        "--from", dest="valid_from", required=True, metavar="TIME", help="start of the period"
    )
    amend.add_argument(
        "--to", dest="valid_to", required=True, metavar="TIME", help="end of the period, exclusive"
    )
    text = amend.add_mutually_exclusive_group(required=True)
    text.add_argument("--value", help="the corrected text")
    text.add_argument("--value-file", metavar="PATH", help="a file holding the corrected text")
    amend.add_argument(
        "--agent", default="*", help="narrow the key to this agent's rows (default: any)"
    )
    amend.add_argument("--user-id", help="narrow the key to this user's rows")
    amend.add_argument("--session-id", help="narrow the key to this session's rows")
    amend.add_argument("--reason", help="why the period is corrected, for the audit row")
    amend.add_argument(
        "--if-match", metavar="SHA256", help="amend only while the current text has this hash"
    )
    amend.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(amend)


def _shared_options(p: argparse.ArgumentParser) -> None:
    """The flags `get`, `list` and `search` share: the times, the output and the
    session."""
    p.add_argument(
        "--known-as-of", metavar="TIME", help="record time: answer as a read then would have"
    )
    p.add_argument("--as-of", metavar="TIME", help="world time: answer what held on that date")
    p.add_argument(
        "--stated-only",
        action="store_true",
        help="with --as-of, count only versions whose writer stated a date",
    )
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    p.add_argument(
        "--fail-incomplete",
        action="store_true",
        help="exit 3 when the answer's coverage is not complete, or it carries none",
    )
    _session_options(p)


def request(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    """The operation and its arguments for `loom history get`."""
    body: dict[str, Any] = {}
    if args.id:
        op = GET_BY_ID_OP
        body["memory_id"] = args.key
    else:
        op = GET_OP
        body.update(memory_key=args.key, agent=args.agent)
        if args.user_id:
            body["user_id"] = args.user_id
        if args.session_id:
            body["session_id"] = args.session_id
        if args.version is not None:
            body["version"] = args.version
    if args.known_as_of:
        body["known_as_of"] = args.known_as_of
    if args.as_of:
        body["as_of"] = args.as_of
    if args.stated_only:
        body["stated_dates_only"] = True
    return op, body


def _gap_lines(coverage: Mapping[str, Any]) -> list[str]:
    lines = []
    for gap in coverage.get("gaps") or []:
        count = f" ({gap['count']})" if gap.get("count") is not None else ""
        lines.append(f"  not covered: {_line(gap.get('reason'))}{count}")
    return lines


def render(answer: Mapping[str, Any]) -> str:
    """The answer as lines: the coverage sentence, each gap, the verdict, the served
    version's times and its text."""
    coverage = answer.get("coverage") or {}
    lines = [_line(coverage.get("summary") or ""), *_gap_lines(coverage)]
    verdict = str(answer.get("verdict") or "")
    head = f"verdict: {_line(verdict)}"
    if answer.get("version") is not None:
        head += f"  version {answer['version']}"
    if answer.get("since"):
        head += f"  since: {_line(answer['since'])}"
    if answer.get("status") and verdict == "withdrawn":
        head += f"  status: {_line(answer['status'])}"
    lines.append(head)
    for field, label in _TIMES:
        if answer.get(field):
            basis = f" ({_line(answer['valid_basis'])})" if field == "valid_from" else ""
            lines.append(f"  {label}: {_line(answer[field])}{basis}")
    if answer.get("redaction_reason"):
        lines.append(f"  redaction reason: {_line(answer['redaction_reason'])}")
    if answer.get("withheld"):
        lines.append(f"  text withheld: {_line(answer['withheld'])}")
    elif verdict == "value" and answer.get("value") is not None:
        value = answer["value"]
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        lines += ["", _text(text)]
    return "\n".join(lines)


async def _read(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    op, body = request(args)
    args.namespace = args.namespace or ""
    async with _session(args, base_url) as agent:
        answer: dict[str, Any] = await agent.call(op, body)
        return answer


def list_request(args: argparse.Namespace, cursor: str | None) -> dict[str, Any]:
    """The arguments of one page of `loom history list`."""
    body: dict[str, Any] = {"agent": args.agent, "limit": args.limit}
    for name in ("user_id", "session_id", "prefix", "memory_type", "known_as_of", "as_of"):
        if getattr(args, name):
            body[name] = getattr(args, name)
    if args.tag:
        body["tags"] = list(args.tag)
    if args.stated_only:
        body["stated_dates_only"] = True
    if cursor:
        body["cursor"] = cursor
    return body


def render_entry(entry: Mapping[str, Any]) -> str:
    """One entry on one line: the key, when its version was recorded, what happened to
    the key since, and the start of its text or why it has none."""
    if entry.get("withheld"):
        text = f"(text withheld: {_line(entry['withheld'])})"
    elif entry.get("verdict") == "redacted":
        text = "(redacted)"
    elif entry.get("value") is None:
        text = "(no text listed)"
    else:
        value = entry["value"]
        whole = value if isinstance(value, str) else json.dumps(value, default=str)
        text = _line(whole[:_TEXT_CHARS]) + ("…" if len(whole) > _TEXT_CHARS else "")
    parts = (entry.get("memory_key"), entry.get("recorded_at") or "", entry.get("since") or "")
    return "  ".join((*(_line(part) for part in parts), text))


async def _list(args: argparse.Namespace, base_url: str | None) -> tuple[bool, str, list[str]]:
    """Prints the page asked for, or with `--all` every page to the last, each as it
    arrives: its entries and its gaps, or with `--json` its answer on one line. Returns
    whether any page was incomplete, the coverage sentence to end on (that of the last
    page that is not complete, else of the last page) and the notes of the pages printed
    as text. Nothing else is kept of a page once it is printed, and a page that fails
    leaves the cursor it was asked with, then the notes of the pages before it."""
    incomplete, sentence = False, ""
    said: list[str] = []
    cursor = args.cursor
    async with _session(args, base_url) as agent:
        while True:
            try:
                page: dict[str, Any] = await agent.call(LIST_OP, list_request(args, cursor))
            except Exception:
                if cursor != args.cursor and not args.json:
                    print(f"more: --cursor {cursor}", flush=True)
                    print_note_lines(said)
                raise
            coverage = page["coverage"]
            cursor = page.get("next_cursor")
            more = bool(args.all and cursor)
            if args.json:
                print(json.dumps(page, default=str), flush=True)
            else:
                for entry in page.get("entries") or []:
                    print(render_entry(entry))
                if not coverage.get("complete"):
                    print("\n".join(_gap_lines(coverage)), flush=True)
                if cursor and not more:
                    print(f"more: --cursor {cursor}")
                said += notes(page)
            if not coverage.get("complete"):
                incomplete, sentence = True, str(coverage.get("summary") or "")
            elif not incomplete:
                sentence = str(coverage.get("summary") or "")
            if not more:
                return incomplete, sentence, said


def search_request(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    """The operation and its arguments for `loom history search`."""
    body: dict[str, Any] = {"query": args.query, "agent": args.agent, "top_k": args.top_k}
    for name in ("user_id", "session_id", "memory_type", "known_as_of", "as_of"):
        if getattr(args, name):
            body[name] = getattr(args, name)
    if args.tag:
        body["tags"] = list(args.tag)
    if args.stated_only:
        body["stated_dates_only"] = True
    if args.shared:
        body["scope"] = "shared"
    return (ASK_OP if args.answer else SEARCH_OP), body


def render_hit(hit: Mapping[str, Any]) -> str:
    """One hit on one line: the key, when its version was recorded, what matched it,
    what happened to the key since, and the start of its text or why it has none."""
    if hit.get("withheld"):
        text = f"(text withheld: {_line(hit['withheld'])})"
    else:
        whole = str(hit.get("content_excerpt") or "")
        text = _line(whole[:_TEXT_CHARS]) + ("…" if len(whole) > _TEXT_CHARS else "")
    key = _line(hit.get("memory_key") or "")
    if hit.get("agent") == _SHARED_AGENT:
        key += " (shared)"
    names = ("recorded_at", "matched_on", "since")
    return "  ".join((key, *(_line(hit.get(name) or "") for name in names), text))


def render_search(answer: Mapping[str, Any], asked: bool) -> str:
    """The answer of `loom history search` as lines: with `--answer` the answer or that
    it abstained, then the hits, the gaps and the coverage sentence last."""
    coverage = answer.get("coverage") or {}
    lines: list[str] = []
    if asked:
        if answer.get("abstain"):
            reason = _line(answer.get("abstain_reason") or "nothing recorded then answers it")
            lines += [f"no answer: {reason}", ""]
        else:
            lines += [_text(str(answer.get("answer") or "")), ""]
    lines += [render_hit(hit) for hit in answer.get("results") or []]
    if not coverage.get("complete"):
        lines += _gap_lines(coverage)
    return "\n".join([*lines, _line(coverage.get("summary") or "")])


async def _search(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    op, body = search_request(args)
    async with _session(args, base_url) as agent:
        answer: dict[str, Any] = await agent.call(op, body)
        return answer


# What a document says about what happened to it since the time asked.
_DOCUMENT_MARKS = {"changed": "changed since", "deleted": "deleted since"}


def _document_marks(answer: Mapping[str, Any]) -> list[str]:
    marks = [_DOCUMENT_MARKS[s] for s in (answer.get("since"),) if s in _DOCUMENT_MARKS]
    if answer.get("restored_since"):
        marks.append("may have been deleted then")
    return marks


def render_document_hit(hit: Mapping[str, Any]) -> str:
    """One document hit on one line: the document, when its ingestion was recorded,
    its marks and the start of the passage."""
    whole = str(hit.get("content") or "")
    text = _line(whole[:_TEXT_CHARS]) + ("…" if len(whole) > _TEXT_CHARS else "")
    marks = ", ".join(_document_marks(hit)) or "current"
    return "  ".join(
        (_line(hit.get("source_uri") or ""), _line(hit.get("recorded_at") or ""), marks, text)
    )


def render_document_search(answer: Mapping[str, Any]) -> str:
    """The answer of `loom history search --documents` as lines: the hits, the gaps and
    the coverage sentence last."""
    return _sentence_last(answer, [render_document_hit(hit) for hit in answer.get("results") or []])


def render_document(answer: Mapping[str, Any]) -> str:
    """A document as recorded at the time or revision asked: its title, its marks, its
    text or its passages, and the coverage sentence last."""
    block = {"coverage": answer.get("history_coverage") or {}}
    if not answer.get("found"):
        return _sentence_last(block, ["no document"])
    head = f"{_line(answer.get('title') or '(no title)')}  revision {answer.get('revision')}"
    marks = _document_marks(answer)
    lines = [head + (f"  [{', '.join(marks)}]" if marks else ""), *_marks(answer, "recorded_at")]
    if answer.get("as_recorded") == "identified":
        if answer.get("title") is not None:
            lines.append("  the title and tags are today's")
        for passage in answer.get("passages") or []:
            lines += [
                "",
                f"passage {passage.get('chunk_idx')}:",
                _text(str(passage.get("content") or "")),
            ]
    else:
        lines += ["", _text(str(answer.get("content") or ""))]
    return _sentence_last(block, lines)


def render_revisions(report: Mapping[str, Any]) -> str:
    """A document's ingestions, newest first, one a line."""
    listed = report.get("listed") or []
    if not listed:
        return "no document"
    doc = listed[0]
    if doc.get("revisions") is None:
        return "the revisions could not be read: " + "; ".join(report.get("skipped") or [])
    state = f"deleted {_line(doc['deleted_at'])}" if doc.get("deleted_at") else "live"
    lines = [f"{_line(doc.get('title') or '(no title)')}  {state}"]
    for r in doc["revisions"]:
        retired = f"retired {_line(r['retired_at'])}" if r.get("retired_at") else "live"
        lines.append(
            f"  revision {r.get('revision')}  recorded {_line(r.get('recorded_at'))}  "
            f"{retired}  {r.get('passages')} passages"
        )
    return "\n".join(lines)


async def _document(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    async with _session(args, base_url) as agent:
        body: dict[str, Any] = {
            "org": agent.org,
            "namespace": args.namespace,
            "source_uri": args.source_uri,
        }
        if args.revisions:
            report: dict[str, Any] = await agent.transport.post(f"/v1/{INSPECT_OP}", body)
            return report
        if args.known_as_of:
            body["known_as_of"] = args.known_as_of
        else:
            body["revision"] = args.revision
        answer: dict[str, Any] = await agent.transport.post(f"/v1/{DOCUMENT_OP}", body)
        return answer


def run_document(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom history document`."""
    named = [bool(args.known_as_of), args.revision is not None, bool(args.revisions)]
    if sum(named) != 1:
        print(
            "loom history document: name one of --known-as-of, --revision and --revisions "
            "(`loom docs cat` reads today's state)",
            file=sys.stderr,
        )
        return 2
    try:
        answer = asyncio.run(_document(args, base_url))
    except PastTimeNotAnswered:
        return _not_answered("document", args.fail_incomplete)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        print(render_revisions(answer) if args.revisions else render_document(answer))
        _print_notes(answer)
    if args.revisions:
        return 0
    coverage = answer.get("history_coverage") or {}
    return 3 if args.fail_incomplete and not coverage.get("complete") else 0


async def _search_documents(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    async with _session(args, base_url) as agent:
        body = {
            "org": agent.org,
            "namespace": args.namespace,
            "query": args.query,
            "top_k": args.top_k,
            "known_as_of": args.known_as_of,
        }
        if args.tag:
            body["tags"] = list(args.tag)
        answer: dict[str, Any] = await agent.transport.post(f"/v1/{DOCUMENT_SEARCH_OP}", body)
        return answer


def run_document_search(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom history search --documents`: documents are read on the record clock
    alone, in one namespace."""
    other = [
        flag
        for flag, given in (
            ("--as-of", args.as_of),
            ("--stated-only", args.stated_only),
            ("--answer", args.answer),
            ("--shared", args.shared),
            ("--user-id", args.user_id),
            ("--session-id", args.session_id),
            ("--type", args.memory_type),
        )
        if given
    ]
    if other or not args.known_as_of:
        print(
            "loom history search --documents: send --known-as-of"
            + (f", without {', '.join(other)}" if other else "")
            + " (documents have a record time only)",
            file=sys.stderr,
        )
        return 2
    try:
        answer = asyncio.run(_search_documents(args, base_url))
    except PastTimeNotAnswered:
        return _not_answered("search", args.fail_incomplete)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        print(render_document_search(answer))
        _print_notes(answer)
    coverage = answer.get("coverage") or {}
    return 3 if args.fail_incomplete and not coverage.get("complete") else 0


def run_search(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom history search`."""
    if args.documents:
        return run_document_search(args, base_url)
    if args.shared and args.answer:
        print(
            "loom history search: --shared searches the shared copies alone and --answer "
            "asks memory.ask, which has no scope; send one of them",
            file=sys.stderr,
        )
        return 2
    if not args.known_as_of and not args.as_of:
        print(
            "loom history search: name a time with --known-as-of or --as-of "
            "(`loom call memory.search` reads today's state)",
            file=sys.stderr,
        )
        return 2
    try:
        answer = asyncio.run(_search(args, base_url))
    except PastTimeNotAnswered:
        return _not_answered("search", args.fail_incomplete)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        print(render_search(answer, args.answer))
        _print_notes(answer)
    if args.fail_incomplete and not answer["coverage"].get("complete"):
        return 3
    return 0


def _print_notes(answer: Mapping[str, Any]) -> None:
    """After a command's text, on standard error: what the server did not apply and
    what the answer is missing. A script reads the text alone."""
    print_notes(answer)


def _not_answered(action: str, fail_incomplete: bool) -> int:
    print(
        f"loom history {action}: the server's answer carries no coverage, so it is not an "
        "answer for the time asked (a server that does not read memory at another "
        "time answers today's state)",
        file=sys.stderr,
    )
    return 3 if fail_incomplete else 1


def records_request(args: argparse.Namespace) -> dict[str, Any]:
    """The arguments of `loom history list --records`."""
    filters = dict(pair.split("=", 1) for pair in args.filter)
    body: dict[str, Any] = {"schema_name": args.records, "limit": args.limit}
    if filters:
        body["filters"] = filters
    for name in ("known_as_of", "as_of"):
        if getattr(args, name):
            body[name] = getattr(args, name)
    return body


def render_record(row: Mapping[str, Any]) -> str:
    """One typed record on one line: its key, or its id when it has none, when its
    version was recorded, what happened to the record since, and the start of its
    fields."""
    whole = json.dumps(row.get("record") or {}, default=str, sort_keys=True)
    text = _line(whole[:_TEXT_CHARS]) + ("…" if len(whole) > _TEXT_CHARS else "")
    parts = (
        row.get("memory_key") or row.get("record_id"),
        row.get("recorded_at") or "",
        row.get("since") or "",
    )
    return "  ".join((*(_line(part) for part in parts), text))


def render_records(answer: Mapping[str, Any]) -> str:
    """The records of the answer, one a line, and the coverage sentence last."""
    lines = [render_record(row) for row in answer.get("rows") or []]
    if answer.get("truncated"):
        lines.append("more records matched than --limit")
    return _sentence_last(answer, lines)


def render_definition(entry: Mapping[str, Any]) -> str:
    """One shared definition on one line: its key, its term, whether it is governed, and
    when it was promoted. An entry past the ceiling, and one whose text was deleted
    since, has no term."""
    if entry.get("capped"):
        term, verdict = "(over the ceiling)", ""
    elif entry.get("verdict") is None:
        term, verdict = "(text withheld)", ""
    else:
        term = _line(entry.get("term") or "(no term)")
        reason = entry.get("lapse_reason")
        verdict = _line(entry["verdict"]) + (f" ({_line(reason)})" if reason else "")
    parts = (_line(entry.get("memory_key")), term, verdict, _line(entry.get("promoted_at") or ""))
    return "  ".join(parts)


def render_definitions(answer: Mapping[str, Any]) -> str:
    """The definitions of the answer, one a line, their count against the ceiling, and
    the coverage sentence last."""
    lines = [render_definition(entry) for entry in answer.get("definitions") or []]
    lines.append(f"{answer.get('count', 0)} of at most {answer.get('ceiling', 0)}")
    return _sentence_last(answer, lines)


async def _list_kind(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    if args.records:
        op, named = RECORDS_OP, records_request(args)
    else:
        op, named = DEFINITIONS_OP, {"known_as_of": args.known_as_of}
    async with _session(args, base_url) as agent:
        body = {"org": agent.org, "namespace": args.namespace, **named}
        answer: dict[str, Any] = await agent.transport.post(f"/v1/{op}", body)
        return answer


def run_list_kind(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom history list --records SCHEMA` or `--definitions`: one page of one
    namespace, with none of the flags that select memory keys."""
    what = "--records" if args.records else "--definitions"
    other = [
        flag
        for flag, given in (
            ("--definitions", args.records and args.definitions),
            ("--filter", args.definitions and args.filter),
            ("--as-of", args.definitions and args.as_of),
            ("--user-id", args.user_id),
            ("--session-id", args.session_id),
            ("--prefix", args.prefix),
            ("--type", args.memory_type),
            ("--tag", args.tag),
            ("--cursor", args.cursor),
            ("--all", args.all),
            ("--stated-only", args.stated_only),
        )
        if given
    ]
    timed = args.known_as_of or (args.records and args.as_of)
    unpaired = [pair for pair in args.filter if "=" not in pair]
    if other or not timed or unpaired:
        times = "--known-as-of or --as-of" if args.records else "--known-as-of"
        print(
            f"loom history list {what}: name a time with {times}"
            + (f", without {', '.join(other)}" if other else "")
            + (f"; --filter takes FIELD=VALUE, not {', '.join(unpaired)}" if unpaired else ""),
            file=sys.stderr,
        )
        return 2
    try:
        answer = asyncio.run(_list_kind(args, base_url))
    except PastTimeNotAnswered:
        return _not_answered("list", args.fail_incomplete)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        print(render_records(answer) if args.records else render_definitions(answer))
        _print_notes(answer)
    return 3 if args.fail_incomplete and not answer["coverage"].get("complete") else 0


def run_list(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom history list`."""
    if args.records or args.definitions:
        return run_list_kind(args, base_url)
    if args.filter:
        print("loom history list: --filter selects typed records, with --records", file=sys.stderr)
        return 2
    if not args.known_as_of and not args.as_of:
        print(
            "loom history list: name a time with --known-as-of or --as-of "
            "(`loom call memory.list` reads today's state)",
            file=sys.stderr,
        )
        return 2
    try:
        incomplete, sentence, said = asyncio.run(_list(args, base_url))
    except PastTimeNotAnswered:
        return _not_answered("list", args.fail_incomplete)
    if not args.json:
        print(_line(sentence))
        print_note_lines(said)
    return 3 if args.fail_incomplete and incomplete else 0


class _NotRead(Exception):
    """The server answered, but not for the bounds asked."""


def _ignored(answer: Mapping[str, Any], sent: Mapping[str, Any]) -> None:
    """Refuse an answer that names a bound, a filter or a list of namespaces the
    request sent in `ignored_args`: the server read something other than what was
    asked."""
    names = ("since", "until", "cursor", "kinds", "agent", "user_id", "session_id", "namespaces")
    ignored = [f for f in names if f in sent and f in (answer.get("ignored_args") or ())]
    if ignored:
        raise _NotRead(
            f"the server did not read {', '.join(ignored)}, so this is not an answer "
            "for what was asked"
        )


def changes_request(args: argparse.Namespace, cursor: str | None) -> dict[str, Any]:
    """The arguments of one page of `loom history changes`. An axis that is not given
    is left out: the list then holds every agent's, user's and session's keys."""
    body: dict[str, Any] = {"since": args.since, "limit": args.limit}
    for name in ("until", "agent", "user_id", "session_id"):
        if getattr(args, name):
            body[name] = getattr(args, name)
    if args.kind:
        body["kinds"] = list(args.kind)
    if cursor:
        body["cursor"] = cursor
    return body


def render_counts(counts: Mapping[str, Any]) -> str:
    """The counts by kind on one line, a kind with none included."""
    return "  ".join(f"{kind}: {int(counts.get(kind) or 0)}" for kind in CHANGE_KINDS)


def render_change(change: Mapping[str, Any]) -> str:
    """One change on one line: the kind, the key, when it took effect, who wrote it."""
    parts = (change.get("kind"), change.get("memory_key"), change.get("changed_at"))
    return "  ".join((*(_line(part or "") for part in parts), _line(change.get("actor") or "-")))


async def _changes(args: argparse.Namespace, base_url: str | None) -> tuple[bool, str, list[str]]:
    """Prints the page asked for, or with `--all` every page to the last, each as it
    arrives: the counts before the first page's lines, then one line a change. Returns
    whether the read is incomplete (the last page is not complete, or a page named a
    gap other than `cut`), the last page's coverage sentence and the notes of the pages
    printed as text."""
    incomplete, sentence = False, ""
    said: list[str] = []
    cursor = args.cursor
    async with _session(args, base_url) as agent:
        scope = {"org": agent.org, "namespace": args.namespace}
        first = True
        while True:
            body = {**scope, **changes_request(args, cursor)}
            page: dict[str, Any] = await agent.transport.post(f"/v1/{CHANGES_OP}", body)
            _ignored(page, body)
            coverage = page.get("coverage")
            if not isinstance(coverage, Mapping):
                raise _NotRead("the server's answer carries no coverage")
            cursor = page.get("next_cursor")
            more = bool(args.all and cursor)
            if args.json:
                print(json.dumps(page, default=str), flush=True)
            else:
                if first:
                    print(render_counts(page.get("counts") or {}))
                for change in page.get("changes") or []:
                    print(render_change(change))
                # `cut` says more pages follow: with `--all` only the last page's counts.
                gaps = [g for g in coverage.get("gaps") or [] if not more or g["reason"] != "cut"]
                for line in _gap_lines({"gaps": gaps}):
                    print(line, flush=True)
                if cursor and not more:
                    print(f"more: --cursor {cursor}")
                said += notes(page)
            first = False
            if any(gap.get("reason") != "cut" for gap in coverage.get("gaps") or []):
                incomplete = True
            sentence = str(coverage.get("summary") or "")
            if not more:
                return incomplete or not coverage.get("complete"), sentence, said


def run_changes(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom history changes`."""
    if not args.since:
        print(
            "loom history changes: name the time the window opens after with --since",
            file=sys.stderr,
        )
        return 2
    try:
        incomplete, sentence, said = asyncio.run(_changes(args, base_url))
    except _NotRead as e:
        print(f"loom history changes: {e}", file=sys.stderr)
        return 1
    if not args.json:
        print(_line(sentence))
        print_note_lines(said)
    return 3 if args.fail_incomplete and incomplete else 0


def versions_request(args: argparse.Namespace) -> dict[str, Any]:
    """The arguments of `loom history versions`."""
    body: dict[str, Any] = {"memory_key": args.key, "agent": args.agent, "limit": args.limit}
    for name in ("user_id", "session_id", "since", "until", "cursor"):
        if getattr(args, name):
            body[name] = getattr(args, name)
    return body


def render_version(row: Mapping[str, Any]) -> str:
    """One revision on one line: its version, when it was recorded, who wrote it, its
    status, the marks it has (its world-time period, an amended period, a redaction,
    withheld text), the record-time period it stood for and, where the server answers
    one, why it was rejected."""
    held = row.get("held_for") or {}
    period = f"held {_line(held.get('start') or '')} to {_line(held.get('end') or 'now')}"
    status = "deleted" if row.get("tombstoned_at") else row.get("status") or ""
    parts = (row.get("version_text") or row.get("version"), row.get("written_at") or "")
    reason = row.get("rejection_reason")
    return "  ".join(
        (
            *(_line(p) for p in parts),
            _line(row.get("actor") or "-"),
            _line(status),
            *cli_history_restore.version_marks(row),
            period,
            # Named: a delete of a rejected key copies the reason onto its own line.
            *([f"rejection reason: {_line(reason)}"] if reason else []),
        )
    )


def _side(answer: Mapping[str, Any], version: int) -> tuple[str, str | None]:
    """One side of a diff: the line that says who wrote the revision and when, and its
    text, or None with the reason on the line when the read serves none."""
    head = f"version {version}"
    if not answer.get("found"):
        return f"{head}: no such revision", None
    recorded, actor = answer.get("recorded_at") or "", answer.get("actor") or "-"
    head += f"  recorded {_line(recorded)}  by {_line(actor)}"
    if answer.get("withheld"):
        return f"{head}  (text withheld: {_line(answer['withheld'])})", None
    if answer.get("verdict") == "redacted":
        return f"{head}  (redacted)", None
    value = answer.get("value")
    return head, value if isinstance(value, str) else json.dumps(value, indent=2, default=str)


def render_diff(a: Mapping[str, Any], b: Mapping[str, Any], versions: tuple[int, int]) -> str:
    """Who wrote each of two revisions and when, then a unified diff of their texts.
    A side with no text to serve says why, and no diff is printed."""
    (head_a, text_a), (head_b, text_b) = _side(a, versions[0]), _side(b, versions[1])
    lines = [head_a, head_b]
    if text_a is None or text_b is None:
        return "\n".join(lines)
    diff = difflib.unified_diff(
        text_a.splitlines(),
        text_b.splitlines(),
        fromfile=f"version {versions[0]}",
        tofile=f"version {versions[1]}",
        lineterm="",
    )
    return "\n".join([*lines, *(_line(line) for line in diff)])


async def _versions(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    """The answer of `memory.history`, or with `--diff` the two reads by version."""
    async with _session(args, base_url) as agent:
        if not args.diff:
            sent = versions_request(args)
            answer: dict[str, Any] = await agent.call(VERSIONS_OP, sent)
            _ignored(answer, sent)
            return answer
        body: dict[str, Any] = {"memory_key": args.key, "agent": args.agent}
        for name in ("user_id", "session_id"):
            if getattr(args, name):
                body[name] = getattr(args, name)
        a = await agent.call(GET_OP, {**body, "version": args.diff[0]})
        b = await agent.call(GET_OP, {**body, "version": args.diff[1]})
        return {"a": a, "b": b}


def run_versions(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom history versions`."""
    try:
        answer = asyncio.run(_versions(args, base_url))
    except _NotRead as e:
        print(f"loom history versions: {e}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    elif args.diff:
        print(render_diff(answer["a"], answer["b"], (args.diff[0], args.diff[1])))
        print_notes(answer["a"], answer["b"])
    else:
        for row in answer.get("rows") or []:
            print(render_version(row))
        if answer.get("next_cursor"):
            print(f"more: --cursor {answer['next_cursor']}")
        _print_notes(answer)
    return 0


def coverage_request(args: argparse.Namespace) -> dict[str, Any]:
    """The arguments of `loom history coverage`: the time fields given, and none for
    the instant now."""
    names = ("known_as_of", "as_of", "since", "until")
    return {name: getattr(args, name) for name in names if getattr(args, name)}


def render_kind(kind: Mapping[str, Any]) -> str:
    """One kind on one line: the kind, its level, when its history is retained from
    and why the level is not exact; `-` for what the answer does not state."""
    parts = (kind.get("kind"), kind.get("level"), kind.get("retained_from"), kind.get("reason"))
    return "  ".join(_line(part or "-") for part in parts)


def render_coverage(answer: Mapping[str, Any]) -> str:
    """The answer as lines: one a kind, what each end leaves out, the counts of a
    period, and the coverage sentence last, after the start's for a period."""
    end = answer.get("coverage") or {}
    start = answer.get("coverage_start")
    lines = [render_kind(kind) for kind in end.get("kinds") or []]
    if isinstance(start, Mapping):
        lines += [line.replace(":", " at the start:", 1) for line in _gap_lines(start)]
    lines += _gap_lines(end)
    if isinstance(answer.get("changes"), Mapping):
        lines.append(render_counts(answer["changes"]))
    if isinstance(start, Mapping):
        lines.append(_line(start.get("summary") or ""))
    lines.append(_line(end.get("summary") or ""))
    return "\n".join(lines)


async def _coverage(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    async with _session(args, base_url) as agent:
        body = {"org": agent.org, "namespace": args.namespace, **coverage_request(args)}
        answer: dict[str, Any] = await agent.transport.post(f"/v1/{COVERAGE_OP}", body)
        return answer


def run_coverage(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom history coverage`."""
    answer = asyncio.run(_coverage(args, base_url))
    blocks = [answer.get("coverage"), answer.get("coverage_start")]
    if not isinstance(blocks[0], Mapping):
        # Nothing of the answer is printed here, so its notes are, in both modes.
        _print_notes(answer)
        print(
            "loom history coverage: the server's answer carries no coverage, so it does "
            "not say what a read at the time asked can answer for",
            file=sys.stderr,
        )
        return 1
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        print(render_coverage(answer))
        _print_notes(answer)
    incomplete = any(isinstance(b, Mapping) and not b.get("complete") for b in blocks)
    return 3 if args.fail_incomplete and incomplete else 0


def amend_request(args: argparse.Namespace) -> dict[str, Any]:
    """The arguments of `loom history amend`."""
    value = args.value
    if value is None:
        with open(args.value_file, encoding="utf-8") as f:
            value = f.read()
    body: dict[str, Any] = {
        "memory_key": args.key,
        "value": value,
        "valid_from": args.valid_from,
        "valid_to": args.valid_to,
    }
    for name in ("agent", "user_id", "session_id", "reason"):
        if getattr(args, name):
            body[name] = getattr(args, name)
    if args.if_match:
        body["if_match_sha256"] = args.if_match
    return body


def _instant(text: Any) -> datetime | None:
    """`text` as an aware UTC instant to the second; None when it is not a time."""
    try:
        at = datetime.fromisoformat(str(text))
    except ValueError:
        return None
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(UTC).replace(microsecond=0)


def render_amend(answer: Mapping[str, Any], valid_to: str) -> str:
    """The two versions an amend wrote and, when the current text's start moved to the
    end of the period, the new start."""
    lines = [
        f"amended {_line(str(answer.get('memory_key') or ''))}",
        f"  correction: version {answer.get('correction_version')}",
        f"  current text: version {answer.get('head_version')}",
    ]
    start = _instant(answer.get("head_valid_from"))
    if start is not None and start == _instant(valid_to):
        lines.append(f"  current text now holds from: {answer['head_valid_from']}")
    return "\n".join(lines)


async def _amend(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    async with _session(args, base_url) as agent:
        sent = amend_request(args)
        answer: dict[str, Any] = await agent.call(AMEND_OP, sent)
        return answer


def run_amend(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom history amend`."""
    answer = asyncio.run(_amend(args, base_url))
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        if answer.get("amended"):
            print(render_amend(answer, args.valid_to))
        _print_notes(answer)
    if not answer.get("amended"):
        print(
            f"loom history amend: no live row carries {args.key!r} in {args.namespace!r}",
            file=sys.stderr,
        )
        return 1
    return 0


def _marks(answer: Mapping[str, Any], written: str) -> list[str]:
    """The times of a revision read at a record time, one a line."""
    times = ((written, "recorded"), ("superseded_at", "superseded"))
    return [f"  {label}: {_line(answer[field])}" for field, label in times if answer.get(field)]


def _sentence_last(answer: Mapping[str, Any], lines: list[str]) -> str:
    coverage = answer.get("coverage") or {}
    return "\n".join([*lines, *_gap_lines(coverage), _line(coverage.get("summary") or "")])


def render_skill(answer: Mapping[str, Any]) -> str:
    """The revision of a skill that was published at the time asked: its number and
    marks, its text, and the coverage sentence last. Text the skill no longer serves is
    headed "not served now": it is there to read, never to follow."""
    if not answer.get("found"):
        deleted = answer.get("since") == "deleted"
        head = "the revision published then was deleted since" if deleted else "nothing published"
        return _sentence_last(answer, [head, *_marks(answer, "recorded_at")])
    head = (
        f"revision {answer.get('revision')}  since: {_line(answer.get('since'))}  "
        f"state now: {_line(answer.get('revision_state'))}"
    )
    lines = [head, *_marks(answer, "recorded_at")]
    if answer.get("unserved_content"):
        lines += ["", "not served now:", _text(str(answer["unserved_content"]))]
    elif answer.get("content"):
        lines += ["", _text(str(answer["content"]))]
    return _sentence_last(answer, lines)


def render_guide(answer: Mapping[str, Any]) -> str:
    """The revision of a guide that was current at the time asked: its number and
    marks, its text, and the coverage sentence last."""
    if not answer.get("revision"):
        return _sentence_last(answer, ["no guide"])
    head = f"revision {answer['revision']}  since: {_line(answer.get('since'))}"
    lines = [head, *_marks(answer, "updated_at")]
    if answer.get("found"):
        lines += ["", _text(str(answer.get("content") or ""))]
    else:
        lines.append("  this revision cleared the guide")
    return _sentence_last(answer, lines)


async def _read_kind(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    op, named = (SKILL_OP, {"name": args.skill}) if args.skill else (GUIDE_OP, {})
    async with _session(args, base_url) as agent:
        body = {"org": agent.org, "namespace": args.namespace, **named}
        body["known_as_of"] = args.known_as_of
        answer: dict[str, Any] = await agent.transport.post(f"/v1/{op}", body)
        return answer


def run_kind(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom history get --skill NAME` or `--guide`: both are read on the record
    clock alone, in one namespace."""
    what = "--skill" if args.skill else "--guide"
    other = [
        flag
        for flag, given in (
            ("MEMORY_KEY", args.key),
            ("--guide", args.skill and args.guide),
            ("--id", args.id),
            ("--version", args.version is not None),
            ("--as-of", args.as_of),
            ("--stated-only", args.stated_only),
        )
        if given
    ]
    if other or not args.known_as_of or not args.namespace:
        print(
            f"loom history get {what}: send --namespace and --known-as-of"
            + (f", without {', '.join(other)}" if other else "")
            + " (a skill and a guide have a record time only)",
            file=sys.stderr,
        )
        return 2
    try:
        answer = asyncio.run(_read_kind(args, base_url))
    except PastTimeNotAnswered:
        return _not_answered("get", args.fail_incomplete)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        print(render_skill(answer) if args.skill else render_guide(answer))
        _print_notes(answer)
    return 3 if args.fail_incomplete and not answer["coverage"].get("complete") else 0


def _served_text(served: Mapping[str, Any]) -> list[str]:
    """The lines under one revision: its marker when the text is not returned, else the
    text it was served with."""
    if served.get("redacted_at"):
        reason = served.get("redaction_reason") or "no reason recorded"
        return [f"      redacted {served['redacted_at']} ({reason})"]
    if served.get("withheld") == "refused":
        return ["      withheld: the text matches a deletion"]
    if served.get("withheld") == "high":
        return ["      withheld: high sensitivity; read it with `loom history get --version`"]
    lines: list[str] = []
    if served.get("whole_document"):
        lines.append("      the whole document; read it with `loom history document --revision`")
    for passage in served.get("passages") or []:
        lines.append(f"      passage {passage['chunk_idx']}: {_line(str(passage['text']))}")
    if served.get("value") is not None:
        value = served["value"]
        lines.append("      " + _line(value if isinstance(value, str) else json.dumps(value)))
    return lines


_MATCH_WORDS = {
    "hash": "as served",
    "version": "as served",
    "nearest_version": "nearest retained version",
    "none": "not retained",
}


def render_run(answer: Mapping[str, Any], *, content: bool, namespace: str = "") -> str:
    """What a run was served: one line an item, with `content` each revision's match,
    what happened since and its text, then the coverage sentence. An item that a
    namespace other than `namespace`, the run's, holds says which."""
    if not answer.get("found"):
        return _sentence_last(answer, ["no run or request with this id in the namespace"])
    lines: list[str] = []
    for item in answer.get("items") or []:
        revisions = item.get("revisions") or []
        versions = ", ".join(
            "+".join(
                r.get("versions") or ["not recorded" if r.get("match") == "none" else "by hash"]
            )
            + (" (past-time read)" if r.get("past_time") else "")
            for r in revisions
        )
        head = f"{item['kind']}  {item['key']}  {item['state']}"
        if item.get("namespace") and item["namespace"] != namespace:
            head += f"  in {_line(item['namespace'])}"
        if item.get("reported_version"):
            head += f"  reported version {item['reported_version']}"
        if versions:
            head += f"  versions {versions}"
        if item.get("last_served_at"):
            head += f"  last served {item['last_served_at']}"
        if content:
            marks = [
                _MATCH_WORDS.get(str(r.get("match")), "")
                + (
                    f", {r['served']['since']} since"
                    if (r.get("served") or {}).get("since")
                    else ""
                )
                for r in revisions
            ]
            if marks:
                head += "  " + "; ".join(marks)
        lines.append(head)
        if not content:
            continue
        for r in revisions:
            if r.get("served"):
                lines += _served_text(r["served"])
        now = item.get("now") or {}
        if now.get("withheld") == "high":
            lines.append("    now: withheld (high sensitivity)")
        elif now.get("value") is not None:
            value = now["value"]
            lines.append(
                "    now: " + _line(value if isinstance(value, str) else json.dumps(value))
            )
        elif revisions and not now.get("found"):
            lines.append("    now: not served")
    if answer.get("truncated"):
        lines.append("the list is cut; name an item with --key to reach it")
    return _sentence_last(answer, lines)


def _runs_not_shown(answer: Mapping[str, Any]) -> int:
    """How many runs the item was served to beyond the ones the answer lists."""
    return max(0, int(answer.get("total") or 0) - len(answer.get("runs") or []))


def render_served_runs(answer: Mapping[str, Any]) -> str:
    """The runs an item was served to: one line a run, how many more the answer does
    not list, then the coverage sentence."""
    lines = [
        f"{run['run_id']}  {status_text(run)}  {run.get('started_at') or ''}  "
        f"{_line(str(run.get('goal') or ''))}"
        for run in answer.get("runs") or []
    ]
    more = _runs_not_shown(answer)
    if more:
        lines.append(f"{more} more run{'' if more == 1 else 's'} not shown")
    return _sentence_last(answer, lines or ["no run was served this item"])


async def _read_run(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    async with _session(args, base_url) as agent:
        if args.served_key:
            listed: dict[str, Any] = await agent.run.list(
                served_key=args.served_key, served_kind=args.kind, limit=200
            )
            return listed
        answer: dict[str, Any] = await agent.run.reliance(
            args.run_id,
            namespaces=args.also_namespace,
            request_id=args.request_id,
            include_content=args.content,
            keys=args.key,
        )
        if args.also_namespace:
            # A list made without the namespaces named holds the run's own alone, and
            # nothing in it says so.
            _ignored(answer, {"namespaces": args.also_namespace})
        return answer


def run_run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom history run`: what a run or a request was served, or with
    `--served-key` the runs an item was served to."""
    named = [
        flag
        for flag, given in (
            ("RUN_ID", args.run_id),
            ("--request-id", args.request_id),
            ("--served-key", args.served_key),
        )
        if given
    ]
    if len(named) != 1:
        print(
            "loom history run: name exactly one of RUN_ID, --request-id and --served-key",
            file=sys.stderr,
        )
        return 2
    if args.also_namespace and (args.request_id or args.served_key or args.content):
        # The op refuses the first and the last, and `run.list` has no such field.
        print(
            "loom history run: --also-namespace goes with RUN_ID alone, not with "
            "--request-id, --served-key or --content",
            file=sys.stderr,
        )
        return 2
    try:
        answer = asyncio.run(_read_run(args, base_url))
    except PastTimeNotAnswered:
        return _not_answered("run", args.fail_incomplete)
    except _NotRead as e:
        print(f"loom history run: {e}", file=sys.stderr)
        return 1
    coverage = answer.get("coverage")
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    elif args.served_key:
        print(render_served_runs(answer))
    else:
        # The run's namespace as the server resolved it: `--namespace @me` is an alias,
        # and an item carries the name it stands for.
        held = (coverage or {}).get("namespace") or args.namespace
        print(render_run(answer, content=args.content, namespace=held).rstrip("\n"))
    if not args.json:
        _print_notes(answer)
    if coverage is None:
        # Only a run id alone gets here: the client refuses an answer with no block to
        # every other call. A server one release behind answers it with the whole list.
        print(
            "loom history run: the server's answer carries no coverage, so nothing says "
            "what the list leaves out (a server one release behind sends none)",
            file=sys.stderr,
        )
        return 3 if args.fail_incomplete else 0
    # A list that leaves runs out is not the whole answer, whatever its coverage says.
    partial = not coverage.get("complete") or bool(args.served_key and _runs_not_shown(answer))
    return 3 if args.fail_incomplete and partial else 0


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run a `loom history` command; a request the server refuses raises, as every
    command's does, and the caller exits 1."""
    if args.action == "coverage":
        return run_coverage(args, base_url)
    if args.action == "list":
        return run_list(args, base_url)
    if args.action == "search":
        return run_search(args, base_url)
    if args.action == "changes":
        return run_changes(args, base_url)
    if args.action == "versions":
        return run_versions(args, base_url)
    if args.action == "document":
        return run_document(args, base_url)
    if args.action == "amend":
        return run_amend(args, base_url)
    if args.action == "run":
        return run_run(args, base_url)
    if args.action == "restore":
        return cli_history_restore.run_restore(args, base_url)
    if args.action in cli_history_served.ACTIONS:
        return cli_history_served.run(args, base_url)
    if args.skill or args.guide:
        return run_kind(args, base_url)
    if not args.key:
        print("loom history get: name a MEMORY_KEY, --skill NAME or --guide", file=sys.stderr)
        return 2
    if args.version is None and not args.known_as_of and not args.as_of:
        print(
            "loom history get: name a time with --known-as-of, --as-of or --version "
            "(`loom call memory.get` reads today's state)",
            file=sys.stderr,
        )
        return 2
    if args.id and args.version is not None:
        print("loom history get: --version reads a key, not an id", file=sys.stderr)
        return 2
    if not args.id and not args.namespace:
        print("loom history get: --namespace is needed to read a key", file=sys.stderr)
        return 2
    try:
        answer = asyncio.run(_read(args, base_url))
    except PastTimeNotAnswered:
        return _not_answered("get", args.fail_incomplete)
    print(json.dumps(answer, indent=2, default=str) if args.json else render(answer))
    if not args.json:
        _print_notes(answer)
    if args.fail_incomplete and not answer["coverage"].get("complete"):
        return 3
    return 0
