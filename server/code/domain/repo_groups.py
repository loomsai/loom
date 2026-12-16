"""Repository groups: named sets of 2 to 16 code namespaces of one org, which the
cross-repository code ops take as `repo_group`. Pure: the record, member lists, versions,
the refusal wording and an edit's audit row as a reader gets it. The table is written in
server/code/store/repo_groups.py."""

from __future__ import annotations

import json
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

# Lowercase letters, digits and hyphens, starting with a letter or digit, at most 63.
GROUP_NAME_RE = r"^[a-z0-9][a-z0-9-]{0,62}$"
MIN_GROUP_MEMBERS = 2
MAX_GROUP_MEMBERS = 16  # not a setting: the op's schema, which every SDK is generated from
# not a setting: the group cache and the list read hold an org's whole list
MAX_GROUPS_PER_ORG = 200
MAX_MEMBER_CHARS = 200  # not a setting: the op's schema bounds each member with it
MAX_DESCRIPTION_CHARS = 280  # not a setting: the op's schema bounds the description with it
# The ops whose refusal suggests the readable members as `namespaces=[…]`.
_TAKES_NAMESPACES = frozenset({"code.search", "code.grep"})
# The read ops that draw the group itself: without `repo_group` they have nothing to draw.
_GROUP_ONLY = frozenset({"code.diagram"})
# The edits, each audited under its op name.
SET_OP = "code.repo_group.set"
DELETE_OP = "code.repo_group.delete"
EDIT_OPS = frozenset({SET_OP, DELETE_OP})
# The fields of an edit's audit subject that name members.
_MEMBER_FIELDS = ("members", "added", "removed")


@dataclass(frozen=True)
class GroupRecord:
    """One stored version of a group; a delete is a version with `is_deleted`."""

    org: str
    repo_group: str
    members: tuple[str, ...]  # stored order, unique, non-empty
    description: str
    created_at: datetime
    updated_at: datetime
    is_deleted: bool
    version: int


def normalise_members(raw: Sequence[str]) -> list[str]:
    """Each member stripped, empty ones dropped, the first of each kept, in order."""
    return list(dict.fromkeys(name for m in raw if (name := m.strip())))


def member_diff(old: Sequence[str], new: Sequence[str]) -> tuple[list[str], list[str]]:
    """(added, removed), each in the order of the list it came from."""
    was, now = set(old), set(new)
    return [m for m in new if m not in was], [m for m in old if m not in now]


def next_version(stored: int, now_us: int) -> int:
    """The version of the next write: the clock in microseconds, or one above the stored
    version when the clock is behind it, so a later write always wins under FINAL.
    Microseconds stay within 2**53 - 1, the largest integer a JavaScript client reads
    exactly, so the dashboard sends back as `if_version` the version it read."""
    return max(now_us, stored + 1)


def _repositories(n: int) -> str:
    return "1 repository" if n == 1 else f"{n} repositories"


def refusal_text(
    op: str,
    verb: str,
    group: str,
    named: Sequence[str],
    hidden: int,
    readable: Sequence[str] = (),
) -> str:
    """Why `op` refuses `group`: `verb` "read" for a read op given the group, whose caller
    cannot read some members, or "maintain" for an edit by a caller who does not
    administer some members. It names `named` in stored order and counts the `hidden`
    members, never naming them, then says what to do: a read refusal suggests a call
    without the group, except for code.diagram, which draws the group itself. For
    code.search and code.grep it also suggests `readable`, the members the caller reads
    that one call takes, as `namespaces=[…]`."""
    hidden_clause = f"; and {_repositories(hidden)} you cannot see" if hidden else ""
    if verb == "maintain":
        if named:
            head = (
                f"{op}: you do not maintain these members of repository group {group!r}: "
                f"{', '.join(named)}{hidden_clause}"
            )
        else:
            head = (
                f"{op}: you do not maintain {_repositories(hidden)} of repository group "
                f"{group!r} that you cannot see"
            )
        return f"{head}; ask a maintainer of those repositories to make the change"
    if named:
        head = (
            f"{op}: repository group {group!r} has members you cannot read: "
            f"{', '.join(named)}{hidden_clause}"
        )
    else:
        head = f"{op}: repository group {group!r} has {_repositories(hidden)} you cannot see"
    text = f"{head}; ask a maintainer of those repositories for access"
    if op not in _GROUP_ONLY:
        text += ", or call again without repo_group"
    if op in _TAKES_NAMESPACES and readable:
        text += f" (namespaces=[{', '.join(readable)}] searches the members you can read)"
    return text


def _audit_object(subject: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(subject)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _names(subject: dict[str, Any], field: str) -> list[str]:
    value = subject.get(field)
    return [m for m in value if isinstance(m, str)] if isinstance(value, list) else []


def _members(subject: dict[str, Any]) -> set[str]:
    return {m for field in _MEMBER_FIELDS for m in _names(subject, field)}


def audit_members(subject: str) -> set[str]:
    """Every member an edit's audit subject names: its members, added and removed."""
    return _members(_audit_object(subject) or {})


def scoped_audit_subject(subject: str, listed: Collection[str]) -> str:
    """An edit's audit subject for a reader to whom `code.repos` lists `listed`: as
    stored, byte for byte, when it names no other member; otherwise each member list
    keeps only `listed` and `hidden_members` counts the members left out, as
    `code.repo_group.list` counts them. A subject that is not a JSON object is
    withheld whole."""
    parsed = _audit_object(subject)
    if parsed is None:
        return "{}"
    hidden = _members(parsed).difference(listed)
    if not hidden:
        return subject
    cut = {
        f: [m for m in _names(parsed, f) if m not in hidden] for f in _MEMBER_FIELDS if f in parsed
    }
    return json.dumps(parsed | cut | {"hidden_members": len(hidden)}, sort_keys=True)
