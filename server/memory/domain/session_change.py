"""The code state a session capture's memory holds for.

Most of what a coding session's capture keeps stays true once the session's own change
lands: how a behaviour is reached, what has to change together, an invariant and its
reason. Two kinds of fact do not. The cause of a bug the session then fixed is stated
"as it was BEFORE this session's edits", in the present tense, and the fix record says
what the session changed. Once that change is in a checkout such a fact describes code
that is no longer there, and served as it was written it reads as a defect the checkout
still has.

Which kind a fact is lies in what it claims, and the extractor is the one step that reads
the claim beside the session's change: it tags a claim the session's edits made untrue
`session-change` (the change rule of the coding-session prompt), and the cause of a fix
record that is not written keeps the tag (`fix_record.settle`). `mark` leaves the tag
where the session's tool calls bear it out, on a fact whose own text names a file the
session changed, puts it on the fix record, and adds `change:<commit>` when the capture's
client said which commit holds the session's change. A fact about a changed file that the
extractor did not tag is not marked. No read drops the row: a checkout is the caller's,
and only the caller can tell whether it holds a commit. `context.pack` labels the line
(`label`), says once what the label means (`NOTE`) and lists each such record's commit
and, for a fix record, what to state of it once the checkout holds the commit (`served`),
which is what a client that holds the checkout needs to leave the record out or to state
it as a past fix.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from server.memory.domain import fix_record
from server.memory.domain.context_layout import escape_data
from server.memory.domain.files import detect_value_files

# On a fact that states code as it was before a change its own session made to it.
TAG = fix_record.SESSION_CHANGE_TAG
# Beside it, when the capture's client named the commit that holds its session's change.
COMMIT_PREFIX = "change:"
_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
UNKNOWN = "unknown"
# A path the text gives from the root of the file system, as an edit tool is given one.
# `detect_value_files` reads no path that follows a slash.
_ROOTED = re.compile(r"(?<![\w./@~-])/(?:[\w.@-]+/)+[\w.@-]*\w")
# What a reply says once of the memories it serves under the label.
NOTE = (
    "A memory marked changed_in was written by a session that then changed the code it "
    "names, in that commit when one is given: it describes that code before the change"
)


def _tags(tags: Iterable[Any] | None) -> list[str]:
    return [str(t) for t in tags or []]


def commit_of(tags: Iterable[Any] | None) -> str:
    """The commit a row's `change:` tag names; '' without one, and for a tag that is no
    full commit id (a tag is a caller's text)."""
    for tag in _tags(tags):
        if tag.startswith(COMMIT_PREFIX) and _COMMIT.fullmatch(tag[len(COMMIT_PREFIX) :]):
            return tag[len(COMMIT_PREFIX) :]
    return ""


def changed_in(tags: Iterable[Any] | None) -> str:
    """What a read says of a row: '' for one without the `session-change` tag, else the
    commit that holds its session's change, or `unknown`."""
    held = _tags(tags)
    if TAG not in held:
        return ""
    return commit_of(held) or UNKNOWN


def label(state: str) -> str:
    """` changed_in=<commit>` for a line's labels (twelve characters of a commit); '' for
    a row that is not marked."""
    return f" changed_in={state[:12]}" if state else ""


def _names_changed(text: str, changed: Sequence[str]) -> bool:
    """Whether `text` names one of the `changed` files: by a path relative to the
    repository, as `fix_record.names_edit` compares one, or by the path from the root of
    the file system that the session's edit tool was given for it. A path from the root
    is compared whole: its tail alone would also name a file of the same name in any
    folder above it."""
    if fix_record.names_edit(detect_value_files(text), changed):
        return True
    rooted = set(_ROOTED.findall(text))
    return any(path.replace("\\", "/") in rooted for path in changed)


def mark(
    facts: Sequence[Mapping[str, Any]], changed: Sequence[str], commit: str = ""
) -> list[dict[str, Any]]:
    """`facts` with the `session-change` tag where it holds: on a fact the extractor
    tagged so, and on the fix record, when its text names one of the files its session
    `changed` (as `fix_record.session_changes` lists them), with `change:<commit>` beside
    it when the capture named the `commit` that holds the change. The text names a file
    by a path relative to the repository or by the one the session's edit tool was given
    (`_names_changed`). The tag is taken off a fact whose text names no such file: no
    tool call shows the change it claims. The fact's `files` are not read, since they
    also hold the paths of the turns it cites, which may name a changed file the claim
    is not about. A fact about a changed file that the extractor did not tag stays as it
    is, since it holds after the change too."""
    out: list[dict[str, Any]] = []
    for fact in facts:
        given = [str(t) for t in fact.get("tags") or []]
        tags = [t for t in given if t != TAG and not commit_of([t])]
        claimed = TAG in given or fix_record.is_fix_record(fact)
        if claimed and _names_changed(str(fact.get("value") or ""), changed):
            tags += [TAG, f"{COMMIT_PREFIX}{commit}"] if commit else [TAG]
        out.append({**fact, "tags": tags})
    return out


def served(
    tags: Iterable[Any] | None, value: str | None, excerpt: str = ""
) -> dict[str, str] | None:
    """What a reply lists for a marked row it serves: `commit`, the commit that holds its
    session's change ('' when the row names none), and `fixed`, what a client states of a
    fix record once its checkout holds that commit, escaped as the row's line is: the
    "Fixed in" clause of the stored `value` with the test commands that follow it, or the
    `excerpt` the line shows when that does not hold the whole value (`value` is None) or
    the value has no such clause, so a record always has something to state. '' for a
    row that is no fix record. None for a row that is not marked."""
    held = _tags(tags)
    if TAG not in held:
        return None
    fixed = ""
    if fix_record.FIX_RECORD_TAG in [t.lower() for t in held]:
        fixed = escape_data(fix_record.fixed_clause(value or "") or excerpt)
    return {"commit": commit_of(held), "fixed": fixed}
