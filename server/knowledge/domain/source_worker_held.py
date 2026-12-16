"""The puts a required regression suite holds for a source assigned to a worker subject,
as the source's sync state records them. Pure: no I/O.

`knowledge.source.worker.put` refuses new text under an address a required suite covers,
and the worker keeps nothing of the refusal. The source's sync state records each held
put under `checks_held`, in the mapping a synced source's held file has
(`document_gate.held_record`), so the source's status lists the address and the hash
results are recorded under. An entry is keyed by the 64 hex characters that end the
copy's address, never by the document's id, and holds no upstream revision: the worker
decides what it sends, so nothing reads one, and either may be 2,048 bytes.

An entry leaves the record when a later put of the document is admitted (`admit`), when
a commit reports the document gone, denied or absent (`observed`), when a full listing
completes without a held put of it (`swept`), and with every other entry when access is
revoked (`cleared`). A full listing spans turns, so no turn id says which entries it
saw: a held put of a full turn marks its entry `listed`, and the sweep keeps the marked
entries and clears their marks.

The record holds CHECKS_HELD_RECORDED entries. Past them a held put of a full turn is
counted under `checks_held_over_pending`, and the sweep serves that count as
`checks_held_over`: exact after a full listing that completed without starting over, an
estimate until then.

Every function answers a new detail and leaves no empty record and no zero count in
it. A stored `checks_held` that is no object, and an entry that is none, read as
absent."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from server.knowledge.domain.document_gate import HeldDocument, held_record
from server.knowledge.domain.sources import CHECKS_HELD_RECORDED

HELD = "checks_held"
OVER = "checks_held_over"
PENDING = "checks_held_over_pending"
# Whether a put of a full turn held the entry since the last completed full listing.
LISTED = "listed"


def _key(source_uri: str) -> str:
    """The end of a copy's address: the hash of the document's id."""
    return source_uri.rpartition(":")[2]


def _entries(detail: dict[str, Any]) -> dict[str, dict[str, Any]]:
    held = detail.get(HELD)
    if not isinstance(held, dict):
        return {}
    return {key: entry for key, entry in held.items() if isinstance(entry, dict)}


def _count(detail: dict[str, Any], key: str) -> int:
    value = detail.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _with(
    detail: dict[str, Any], entries: dict[str, dict[str, Any]], *, over: int, pending: int
) -> dict[str, Any]:
    """`detail` with the record `entries` and its two counts."""
    after = {key: value for key, value in detail.items() if key not in (HELD, OVER, PENDING)}
    if entries:
        after[HELD] = entries
    if over:
        after[OVER] = over
    if pending:
        after[PENDING] = pending
    return after


def _kept(detail: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """`detail` with the record `entries` and the counts it holds."""
    return _with(detail, entries, over=_count(detail, OVER), pending=_count(detail, PENDING))


def hold(detail: dict[str, Any], entry: HeldDocument, *, full: bool) -> dict[str, Any] | None:
    """The detail after a put the suite held as `entry`, in a turn that lists everything
    (`full`) or not; None when it equals `detail`. The document's entry is replaced when
    a field differs and keeps a mark it has. At the bound a document the record does not
    hold is counted by a full turn and changes nothing in any other."""
    entries = _entries(detail)
    key = _key(entry.source_uri)
    stored = entries.get(key)
    if stored is None and len(entries) >= CHECKS_HELD_RECORDED:
        if not full:
            return None
        return _with(
            detail, entries, over=_count(detail, OVER), pending=_count(detail, PENDING) + 1
        )
    listed = full or (stored is not None and stored.get(LISTED) is True)
    record = {**held_record(entry, revision=""), LISTED: listed}
    if record == stored:
        return None
    return _kept(detail, {**entries, key: record})


def admit(detail: dict[str, Any], source_uri: str) -> dict[str, Any] | None:
    """The detail without the entry of the document at `source_uri`, whose put was
    admitted; None when the record holds none."""
    entries = _entries(detail)
    if entries.pop(_key(source_uri), None) is None:
        return None
    return _kept(detail, entries)


def observed(detail: dict[str, Any], source_uris: Iterable[str]) -> dict[str, Any]:
    """The detail without the entries of the documents at `source_uris`, which a commit
    reports gone, denied or absent."""
    gone = {_key(uri) for uri in source_uris}
    return _kept(detail, {k: v for k, v in _entries(detail).items() if k not in gone})


def swept(detail: dict[str, Any]) -> dict[str, Any]:
    """The detail a completed full listing leaves: the entries its puts held, their
    marks cleared, and the puts it counted past the bound."""
    held = {
        key: {**entry, LISTED: False}
        for key, entry in _entries(detail).items()
        if entry.get(LISTED) is True
    }
    return _with(detail, held, over=_count(detail, PENDING), pending=0)


def cleared(detail: dict[str, Any]) -> dict[str, Any]:
    """The detail without the record and its counts."""
    return _with(detail, {}, over=0, pending=0)


__all__ = ["HELD", "LISTED", "OVER", "PENDING", "admit", "cleared", "hold", "observed", "swept"]
