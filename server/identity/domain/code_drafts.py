"""Entity type drafts from a code index's domain types: which definitions qualify, the name
each drafts, how they group and rank, and the description a doc comment gives
(docs/features/namespaces-and-sharing.md#drafts-from-code).

A table, view or model, any type a schema file defines, and a struct or record qualify
as they are; a class, enum, type or interface qualifies once `CLASS_FAN_IN_MIN`
definitions outside tests use it, since most classes are machinery, not domain terms.
Definitions are grouped by the name they draft, the vocabulary's fold (`customers`, the
`Customer` model and the `Customer` message all draft `customer`), and each group is one
draft whose members become its code refs.

Pure: no I/O.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Set
from dataclasses import dataclass
from typing import Final

from server.identity.domain.code_refs import REF_TEXT_MAX, RefSyntax, parse_ref, stored_ref
from server.identity.domain.vocabulary import CODE_REFS_MAX, DESCRIPTION_CHARS
from server.identity.domain.vocabulary_fold import key_text

# Paths whose definitions are not the team's domain: tests and fixtures, vendored and
# generated code, build output. A regular expression in the syntax ClickHouse's `match`
# and Python's `re` read alike; the reads filter by it in SQL.
EXCLUDED_PATHS: Final = (
    r"(^|/)(tests?|__tests__|spec|specs|testdata|fixtures?|mocks?|vendor|third_party"
    r"|node_modules|external|deps|gen|generated|__generated__|build|dist|out)/"
    r"|(_test|\.test|\.spec|_spec)\.[^/]+$|(^|/)test_[^/]+$|\.pb\.go$|_pb2(_grpc)?\.py$"
    r"|\.generated\.|\.g\.dart$"
)
# Infrastructure names: a client, a request or an error names how the code works, not
# what the team's words mean.
EXCLUDED_NAMES: Final = re.compile(
    r"(Config|Client|Request|Response|Error|Exception|Mixin|Factory|Test|Tests|Mock|Stub"
    r"|Fake)$|^(Base|Abstract|Test|Mock|Fake|Stub)[A-Z_]|^_"
)
# The files whose every definition is a schema: SQL, proto, Thrift, GraphQL, Prisma.
SCHEMA_FILES: Final = re.compile(r"\.(sql|proto|thrift|graphql|gql|prisma)$")
# The index's kinds of a domain type, by weight: a SQL table or view and a Prisma or dbt
# model; a proto message, a Thrift struct and a GraphQL type (indexed as `struct`) and a
# record; and the kinds that qualify only when used.
SCHEMA_KINDS: Final = ("table", "view", "model")
RECORD_KINDS: Final = ("struct", "record")
USED_KINDS: Final = ("class", "enum", "type", "interface")
KINDS: Final = (*SCHEMA_KINDS, *RECORD_KINDS, *USED_KINDS)
# The definitions outside tests that must use a class, enum, type or interface.
CLASS_FAN_IN_MIN: Final = 5
# not a setting: the members of one draft that come from one file, so a schema file
# defining a table and its history table keeps room for the model and the message
SAME_FILE_MAX: Final = 2
# not a setting: the longest name `namespace.register_ontology` takes
_NAME_MAX: Final = 200
_EXCLUDED: Final = re.compile(EXCLUDED_PATHS)


@dataclass(frozen=True, slots=True)
class Candidate:
    symbol_id: str
    kind: str
    name: str
    qualified_name: str
    path: str
    uses: int
    repo_id: str
    repo_name: str  # owner/name


@dataclass(frozen=True, slots=True)
class Group:
    name: str  # the drafted name: `key_text`, singular snake_case
    members: tuple[Candidate, ...]  # at most CODE_REFS_MAX, best first
    score: float


def draft_name(symbol_name: str) -> str | None:
    """The entity type name a definition drafts, in the vocabulary's comparison space
    (`key_text`): 'customers' -> 'customer', 'CustomerAccount' -> 'customer_account',
    'HTTPRoute' -> 'http_route'. None for an infrastructure name (`EXCLUDED_NAMES`), and
    for one that folds to nothing or past the register's 200 characters."""
    if EXCLUDED_NAMES.search(symbol_name):
        return None
    name = key_text(symbol_name)
    return name if 0 < len(name) <= _NAME_MAX else None


def weight(c: Candidate) -> float:
    """3 for a schema type (a table, view or model, or any type in a schema file), 2 for
    a struct or record, 1 for a class, enum, type or interface that `CLASS_FAN_IN_MIN`
    definitions use, else 0: not a domain type."""
    if c.kind in SCHEMA_KINDS or (c.kind in KINDS and SCHEMA_FILES.search(c.path)):
        return 3.0
    if c.kind in RECORD_KINDS:
        return 2.0
    if c.kind in USED_KINDS and c.uses >= CLASS_FAN_IN_MIN:
        return 1.0
    return 0.0


def qualifies(c: Candidate) -> bool:
    """Whether `c` can be a draft's member: a domain type (`weight`) outside the excluded
    paths, with a name that drafts, that a code ref can name: its id form parses back to
    its path and symbol and fits the register's bound (a path holding `:` or `#` does
    not)."""
    if weight(c) == 0 or _EXCLUDED.search(c.path) or draft_name(c.name) is None:
        return False
    ref = stored_ref(c.repo_id, c.path, c.qualified_name)
    try:
        parsed = parse_ref(ref)
    except RefSyntax:
        return False
    return len(ref) <= REF_TEXT_MAX and (parsed.path, parsed.symbol) == (c.path, c.qualified_name)


def group(cands: Iterable[Candidate], *, taken: Set[str]) -> list[Group]:
    """The qualifying candidates grouped by `draft_name`, leaving out the names in
    `taken`. A group's members are ordered by weight, uses, then path descending (the
    newest migration first), at most `SAME_FILE_MAX` from one file and `CODE_REFS_MAX`
    in all; its score is its best member's weight times log2(2 + uses). Groups are
    ordered by score, then name, so the order is the same on every read."""
    by_name: dict[str, list[Candidate]] = {}
    for c in cands:
        name = draft_name(c.name)
        if name is not None and name not in taken and qualifies(c):
            by_name.setdefault(name, []).append(c)
    groups: list[Group] = []
    for name, found in by_name.items():
        # Two stable sorts: path descending, then weight and uses descending.
        found.sort(key=lambda c: (c.path, c.qualified_name, c.repo_id), reverse=True)
        found.sort(key=lambda c: (-weight(c), -c.uses))
        members: list[Candidate] = []
        per_file: dict[tuple[str, str], int] = {}
        for c in found:
            file = (c.repo_id, c.path)
            if per_file.get(file, 0) < SAME_FILE_MAX:
                per_file[file] = per_file.get(file, 0) + 1
                members.append(c)
                if len(members) == CODE_REFS_MAX:
                    break
        score = max(weight(c) * math.log2(2 + c.uses) for c in members)
        groups.append(Group(name, tuple(members), score))
    groups.sort(key=lambda g: (-g.score, g.name))
    return groups


# A comment's markers at a line's start (`///`, `//`, `/**`, `*`, `#`, `--`, quotes) and
# end (`*/`, quotes).
_LEAD: Final = re.compile(r"^\s*(?:/\*+|\*+(?!/)|//+!?|#+|--+|\"\"\"|''')")
_TAIL: Final = re.compile(r"(?:\*+/|\"\"\"|''')\s*$")


def first_sentence(doc: str) -> str:
    """A doc comment's first sentence, as a drafted description: its comment markers
    taken off, its whitespace collapsed, cut after the first '.' that ends a sentence,
    then at a word boundary within `DESCRIPTION_CHARS`. '' for text that is not
    printable ASCII, so a description never carries a character a reader cannot see."""
    lines = (_TAIL.sub("", _LEAD.sub("", line)) for line in doc.splitlines())
    text = " ".join(" ".join(lines).split())
    if (end := text.find(". ")) >= 0:
        text = text[: end + 1]
    if not text.isascii() or not text.isprintable():
        return ""
    if len(text) > DESCRIPTION_CHARS:
        cut = text[: DESCRIPTION_CHARS + 1]
        text = cut[: cut.rfind(" ")] if " " in cut else text[:DESCRIPTION_CHARS]
    return text.rstrip()
