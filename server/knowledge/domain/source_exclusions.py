"""A document source's exclusion list: the documents its administrator keeps out of it.

The list is one state row a source, keyed by the source's name; its `detail` is a JSON
list of `{source_uri, document_id, title}`. `source_uri` is the address of the copy that
was excluded, `document_id` the upstream's id of that document (for a source that reads
the upstream itself, the address), and `title` the copy's title when it was excluded, so
a person reading the list knows what each entry is. A mirrored source's entry keeps the
address alone, both other fields empty: a mirrored copy's title and upstream id are for
the readers its access admits.

A row that does not decode to such a list is unreadable (`ExclusionsUnreadable`), never
empty: a reader that took it for empty would store the documents the list refuses.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable
from typing import NamedTuple

from server.knowledge.domain.assigned_source import assigned_uri

STATE_KEY_PREFIX = "knowledge_source_exclusions:"
MAX_ENTRIES = 1000  # not a setting: the exclude op's wire contract
MAX_BYTES = 256 * 1024  # not a setting: the bound of one state row's detail
MAX_ADDRESSES = 100  # not a setting: the exclude op's wire contract, over both lists
# Why the sync block of a source whose list cannot be decoded reads `blocked`.
UNREADABLE = "exclusions_unreadable"
_FIELDS = ("source_uri", "document_id", "title")


class Exclusion(NamedTuple):
    source_uri: str
    document_id: str
    title: str


class ExclusionsUnreadable(ValueError):
    """The stored list is not a list this build reads."""


class ExclusionsFull(ValueError):
    """The list would pass MAX_ENTRIES entries or MAX_BYTES bytes."""


def state_key(name: str) -> str:
    return STATE_KEY_PREFIX + name


def decode(detail: str) -> tuple[Exclusion, ...]:
    """The entries of a stored `detail`, in stored order; () for an empty one.
    ExclusionsUnreadable for anything that is not a list `encode` writes: other JSON,
    an entry with a missing, extra or non-text field or no address, two entries at one
    address, or a list past either bound."""
    if not detail:
        return ()
    if len(detail.encode("utf-8")) > MAX_BYTES:
        raise ExclusionsUnreadable("over the byte bound")
    try:
        raw = json.loads(detail)
    except ValueError:
        raise ExclusionsUnreadable("not JSON") from None
    if not isinstance(raw, list) or len(raw) > MAX_ENTRIES:
        raise ExclusionsUnreadable("not a list within the entry bound")
    entries: list[Exclusion] = []
    for one in raw:
        if (
            not isinstance(one, dict)
            or set(one) != set(_FIELDS)
            or not all(isinstance(one[field], str) for field in _FIELDS)
            or not one["source_uri"]
        ):
            raise ExclusionsUnreadable("an entry is not {source_uri, document_id, title}")
        entries.append(Exclusion(*(one[field] for field in _FIELDS)))
    if len({entry.source_uri for entry in entries}) != len(entries):
        raise ExclusionsUnreadable("two entries share an address")
    return tuple(entries)


def of_source(source_id: str, stored_source_id: str, detail: str) -> tuple[Exclusion, ...]:
    """The entries the source `source_id` reads from the row under its name, written for
    `stored_source_id`: () for a row another source left, so a source added under a
    removed one's name starts with no list. ExclusionsUnreadable as `decode`, and for a
    list that names no source, which no writer leaves."""
    if stored_source_id == source_id:
        return decode(detail)
    if detail and not stored_source_id:
        raise ExclusionsUnreadable("a list names no source")
    return ()


def upstream_ids(source_id: str, entries: Iterable[Exclusion]) -> list[str]:
    """The upstream ids a turn of the assigned source `source_id` skips: the id of each
    entry whose address is the one the source stores that id at. An entry at any other
    address (another source's, or one whose copy named no upstream id) is left out, so
    a turn skips only a document whose upload would store nothing."""
    return [
        entry.document_id
        for entry in entries
        if entry.source_uri == assigned_uri(source_id, entry.document_id)
    ]


def encode(entries: Iterable[Exclusion]) -> str:
    """The `detail` that stores `entries`, '' for none. ExclusionsFull past
    MAX_ENTRIES entries or MAX_BYTES bytes."""
    listed = [entry._asdict() for entry in entries]
    if not listed:
        return ""
    detail = json.dumps(listed, sort_keys=True)
    if len(listed) > MAX_ENTRIES or len(detail.encode("utf-8")) > MAX_BYTES:
        raise ExclusionsFull("the list is full")
    return detail


def changed(
    held: Iterable[Exclusion], add: Iterable[Exclusion], remove: Collection[str]
) -> tuple[Exclusion, ...]:
    """`held` without the entries at the addresses `remove` names, then with each entry
    of `add` whose address the list does not hold yet. An address already on the list
    keeps the entry it has."""
    after = [entry for entry in held if entry.source_uri not in remove]
    listed = {entry.source_uri for entry in after}
    for entry in add:
        if entry.source_uri not in listed:
            listed.add(entry.source_uri)
            after.append(entry)
    return tuple(after)


__all__ = [
    "MAX_ADDRESSES",
    "MAX_BYTES",
    "MAX_ENTRIES",
    "STATE_KEY_PREFIX",
    "UNREADABLE",
    "Exclusion",
    "ExclusionsFull",
    "ExclusionsUnreadable",
    "changed",
    "decode",
    "encode",
    "of_source",
    "state_key",
    "upstream_ids",
]
