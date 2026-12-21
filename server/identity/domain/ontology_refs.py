"""The pure rules of a vocabulary entry's code refs as the follow sees them: whether a
change is material (`material_change`), what kind it is, what readers are told
(`shown_state`), and how stale refs group per entry for the worklist
(docs/architecture/team-vocabulary.md#the-quiet-change-rule).

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.code.domain.anchor import Definition, bare_name
from server.code.domain.declaration import has_grammar
from server.code.domain.symbol_prints import Prints, clean, clean_lines, direct_children

# The constant print of a file ref: a file ref follows its file's place, never its text.
FILE_REF_PRINT: Final = "file"
# The index's kinds of a data definition: a SQL table or view, a Prisma or dbt model, a
# type alias. A proto message, a Thrift struct and a GraphQL type are indexed as
# `struct`, a container (declaration.CONTAINER_KINDS).
DATA_LEAF_KINDS: Final = frozenset({"table", "view", "model", "type"})
# The display states that flag an entry as possibly stale, worst first.
STALE_SHOWN: Final = ("missing", "changed", "renamed")
# not settings: what a reviewer reads of a container's members or a table's columns
MEMBERS_MAX: Final = 30
MEMBER_CHARS: Final = 120

_SHOWN: Final = {
    "fresh": "current",
    "changed": "changed",
    "missing": "missing",
    "unresolved": "unresolved",
    "pending": "pending",
}


def material_change(symbol_kind: str, def_kind: str, base: Prints, now: Prints) -> bool:
    """Whether a definition the follow found changed changed in a way that can make the
    entry's text wrong. A change of docstrings or comments alone is never material. A
    container changed when its head, its own statements or its direct members' names and
    heads did, not when only a member's body did; a data leaf (a table's columns, a
    model's fields) changed with its text; any other leaf only with its head. A file ref
    never changes: its print is constant."""
    if def_kind == "file" or base.doc_blind == now.doc_blind:
        return False
    if def_kind == "container":
        return base.sig != now.sig or base.own != now.own or base.members_sig != now.members_sig
    if symbol_kind in DATA_LEAF_KINDS:
        return True
    return base.sig != now.sig


def change_kind(symbol_kind: str, base: Prints, now: Prints) -> str:
    """The kind of a material change: its head, else a table's or view's columns, else a
    container's members or a data leaf's fields. A method body edit is never material,
    so no "body" is answered."""
    if base.sig != now.sig:
        return "signature"
    return "columns" if symbol_kind in ("table", "view") else "members"


def settled_state(
    symbol_kind: str, def_kind: str, base: Prints, now: Prints, *, at_anchored_place: bool
) -> str:
    """The follow state of a row printed again under new rules: changed when the change
    is material under them, else fresh at its anchored place or moved."""
    if material_change(symbol_kind, def_kind, base, now):
        return "changed"
    return "fresh" if at_anchored_place else "moved"


def shown_state(state: str, *, qualified_name: str, anchored_name: str) -> str:
    """What readers are told of a follow state: a move under the same bare name is
    current (the code only moved file), one under another name renamed."""
    if state == "moved":
        same = bare_name(qualified_name) == bare_name(anchored_name)
        return "current" if same else "renamed"
    return _SHOWN.get(state, "unresolved")


def carried_since(old_shown: str, new_shown: str, old_since: datetime, at: datetime) -> datetime:
    """When the display state took its value: kept while it stays, `at` when it moves."""
    return old_since if old_shown == new_shown else at


def worst(states: Iterable[str]) -> str:
    """The worst stale state among `states` (missing, then changed, then renamed); '' when
    none is stale."""
    found = set(states)
    return next((s for s in STALE_SHOWN if s in found), "")


@dataclass(frozen=True, slots=True)
class Stale:
    """One possibly stale entry: its worst state, and since when its oldest stale ref has
    been flagged."""

    worst: str
    since: datetime


def by_entry(rows: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], Stale]:
    """Stale ref rows grouped by entry (kind, name): the worklist's grouping."""
    states: dict[tuple[str, str], list[str]] = {}
    since: dict[tuple[str, str], datetime] = {}
    for r in rows:
        key = (str(r["kind"]), str(r["name"]))
        states.setdefault(key, []).append(str(r["shown_state"]))
        at = r["state_since"]
        since[key] = min(since.get(key, at), at)
    return {k: Stale(worst(v), since[k]) for k, v in states.items() if worst(v)}


def direct_members(
    d: Definition, defs: Sequence[Definition], lines: Sequence[str], language: str
) -> list[str]:
    """The line naming each direct member of `d` (a container's members, a table's
    columns, a model's fields), stripped, each cut at MEMBER_CHARS, at most MEMBERS_MAX,
    in source order: what a reviewer compares when the members changed and the head did
    not. Where the path's language has a grammar, every member tree-sitter finds
    (`Definition.member_lines`, fields included); else the first line of each definition
    directly inside `d`, or, for one with none (a proto message, a Prisma model), the
    lines of its own text without comments."""
    if has_grammar(d.path):
        found = list(d.member_lines)
    elif children := direct_children(d, defs):
        found = [clean(lines[c.start_line - 1], language) for c in children]
    else:
        # the lines after its head, comments removed from its whole text (a block comment
        # spans lines); a closing brace names nothing and is dropped below
        found = clean_lines("\n".join(lines[d.start_line - 1 : d.end_line]), language)[1:]
    shown = [line.strip()[:MEMBER_CHARS] for line in found]
    return [line for line in shown if any(ch.isalnum() for ch in line)][:MEMBERS_MAX]


def stale_phrase(shown: str, change_kind: str, name: str, *, confirmed: bool) -> str:
    """What an agent is told of a stale ref of the entry `name`: its signature changed,
    it changed, or it was removed, since the entry was accepted or, for a ref a confirm
    re-baselined, last confirmed; '' for any other state (a rename shows the new place
    and needs no marker)."""
    when = "this was last confirmed" if confirmed else "this was accepted"
    if shown == "missing":
        return f"{name} was removed since {when}"
    if shown != "changed":
        return ""
    if change_kind == "signature":
        return f"{name}'s signature changed since {when}"
    return f"{name} changed since {when}"
