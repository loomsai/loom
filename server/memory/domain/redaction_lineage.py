"""Which later versions of a memory's key a redaction scrubs with the one it names.

A copy writer (an entity pass, a lock, a touch), a delete and a restore each copy the
head they read, so the text of the redacted version lives on in the versions after it
until the key holds other text (a restatement of the same value is a copy too). Those
copies are scrubbed with it, so neither the history nor a restore of a deleted key
brings the text back. The key's live head is the memory's present and is left alone, as
the redacted version would be.

A version of a kind's key (a decision, requirement, hypothesis or experiment) has one
more copy: the typed record its record op writes from the same fields, under the same
key and writer. A record carries no memory version, so `records_of_versions` names the
records of the redacted versions by their stamps and their text.
"""

from __future__ import annotations

import json
from bisect import bisect_right
from collections.abc import Sequence
from typing import Any, NamedTuple

from server.core.hashing import sha256_value
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.record_kinds import row_text

REDACTED_VALUE = '"[REDACTED]"'  # a JSON string, as memory.set stores a string value


class Version(NamedTuple):
    version: int
    content_sha256: str


def later_copies(history: Sequence[Version], version: int, *, live: int | None) -> list[int]:
    """The versions right after `version` that carry its text, stopping at the first with
    other text and at the live head (`live`, None for none). A copy already redacted is
    named again, so a retry reaches every store a failed call left. `history` holds the
    key's versions from `version` on, ascending; a version read twice counts once."""
    seen: dict[int, Version] = {}
    for v in history:
        seen.setdefault(v.version, v)
    ordered = list(seen.values())
    if (
        not ordered
        or ordered[0].version != version
        or not is_content_hash(ordered[0].content_sha256)
    ):
        return []  # a row with no hash names no text to follow
    copies: list[int] = []
    for v in ordered[1:]:
        if live is not None and v.version >= live:
            break  # the live head, or a copy of it written since
        if v.content_sha256 != ordered[0].content_sha256:
            break  # other text
        copies.append(v.version)
    return copies


class RecordStamp(NamedTuple):
    """A kind's record of a key and writer: its id, the first version stamp it was
    written at, its stored fields and its schema, the kind's."""

    record_id: str
    first_version: int
    record_json: str
    schema: str


def records_of_versions(
    history: Sequence[Version],
    redacted: Sequence[int],
    records: Sequence[RecordStamp],
    *,
    live: int | None,
) -> list[str]:
    """The ids of the `records` that belong to the `redacted` versions of a kind's key
    (the named version and its later copies). `history` holds every version of the key
    and writer, in any order, and `records` that writer's records of the key. A record
    belongs to a redacted version by either rule:

    - written with it: the record's first stamp is at or after the version's and before
      the key's next version (no next version: no upper bound). One call stamps the row,
      then the record, so a record sits between its row and the next write of the key.
      A record that states the text of a version that is not redacted, and of no
      redacted one, is that version's whatever its stamp: the other call's record of
      two overlapping writes, or the head's when its row was stamped above a head from
      a faster clock and its record on the writer's own.
    - states it: the record's statement, as its record op builds the row's text from the
      same fields, has the version's content hash. Two overlapping writes of one key
      can land a record after the other call's row; its text still names its version.

    The live head (`live`, its version, None for none) is not redacted, and neither is
    its record. A pin, a touch or an entity pass copies the head without a new record,
    so the head's record is one first written at or after the first version of the
    head's unbroken run of copies. It stays, unless it states a redacted version's text
    and not the head's: that one is an overlapping write's late record or a copy a
    racing write left, never the head's own. The ids come back in the order of
    `records`, each once."""
    seen: dict[int, str] = {}
    for v in history:
        seen.setdefault(v.version, v.content_sha256)
    ordered = sorted(seen)
    named = set(redacted)
    spans = [(v, next((s for s in ordered if s > v), None)) for v in sorted(named)]
    hashes = {seen[v] for v in named if is_content_hash(seen.get(v, ""))}
    kept = {seen[v] for v in ordered if v not in named and is_content_hash(seen[v])}
    live_hash = seen.get(live, "") if live is not None else ""
    head_from = _run_start(ordered, seen, live)
    out: list[str] = []
    for r in records:
        stated = _statement_hashes(r.record_json, r.schema)
        states_redacted = bool(stated & hashes)
        if (
            head_from is not None
            and r.first_version >= head_from
            and not (states_redacted and is_content_hash(live_hash) and live_hash not in stated)
        ):
            continue  # the live head's record
        written_with = not stated & kept and any(
            low <= r.first_version and (high is None or r.first_version < high)
            for low, high in spans
        )
        if (written_with or states_redacted) and r.record_id not in out:
            out.append(r.record_id)
    return out


def versions_of_records(
    history: Sequence[Version], records: Sequence[RecordStamp]
) -> dict[str, tuple[int, ...]]:
    """The memory versions of a kind's key and writer that hold each record's text, by
    `records_of_versions`' two rules read the other way: every version whose content hash
    is the record's statement (a pin, a touch or a delete copies the head's text), and the
    version a record was written with, when no record's statement is that version's text
    (the first record stamped at or after it and before the key's next version; one call
    stamps the row, then the record, so a record stamped later in the span, a version
    written apart from its row, has none by this rule). A version holding a record's text
    goes to every record that states that text, and never by its stamp to another record:
    a copy belongs to the records whose statement it holds, not to a record stamped after
    it. Each record's versions ascend; a record that holds none maps to ()."""
    seen: dict[int, str] = {}
    for held in history:
        seen.setdefault(held.version, held.content_sha256)
    ordered = sorted(seen)
    by_hash: dict[str, list[int]] = {}
    for v in ordered:
        if is_content_hash(seen[v]):
            by_hash.setdefault(seen[v], []).append(v)
    stated = {r.record_id: _statement_hashes(r.record_json, r.schema) for r in records}
    claimed = set().union(*stated.values())
    # Each version no record states goes to its first record: the earliest stamped in
    # its span.
    first: dict[int, RecordStamp] = {}
    for r in records:
        at = bisect_right(ordered, r.first_version) - 1
        if at < 0 or seen[ordered[at]] in claimed:
            continue
        if ordered[at] not in first or r.first_version < first[ordered[at]].first_version:
            first[ordered[at]] = r
    out: dict[str, set[int]] = {r.record_id: set() for r in records}
    for v, r in first.items():
        out[r.record_id].add(v)
    for r in records:
        for h in stated[r.record_id]:
            out[r.record_id].update(by_hash.get(h, ()))
    return {rid: tuple(sorted(vs)) for rid, vs in out.items()}


def _run_start(ordered: Sequence[int], hashes: dict[int, str], live: int | None) -> int | None:
    """The first version of the live head's unbroken run of copies: the head's own when
    the version before it holds other text, or the head has no content hash."""
    if live is None:
        return None
    start = live
    if is_content_hash(hashes.get(live, "")):
        for v in reversed([s for s in ordered if s < live]):
            if hashes[v] != hashes[live]:
                break
            start = v
    return start


def _statement_hashes(record_json: str, schema: str) -> set[str]:
    """The content hashes a row of the `schema` kind written from the record's fields can
    carry, hashed as `memory.set` hashes a value: a decision's statement as decided and as
    proposed (the stage is on the row's tag, not the record), another kind's `row_text`.
    Empty for a record that is not a JSON object."""
    try:
        fields: Any = json.loads(record_json or "{}")
    except ValueError:
        return set()
    if not isinstance(fields, dict):
        return set()
    if schema == SCHEMA_NAME:
        return {sha256_value(memory_value(fields, proposed=p)) for p in (False, True)}
    return {sha256_value(row_text(schema, fields))}


def is_content_hash(value: str) -> bool:
    """A real content hash, not the placeholder of a row written before hashes."""
    return len(value) == 64 and all(c in "0123456789abcdef" for c in value)
