"""The stored row of one document anchor (`loom.document_anchors`) and its builders.

Its follow columns are `FollowRow`'s, the names and meanings of a memory's code link, so
one engine follows both. Rows are versioned like documents: a new version lands past the
one its writer read, so the latest decision wins under ReplacingMergeTree.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, cast, get_origin, get_type_hints

from server.code.domain.anchor_rows import FollowRow


class AnchorRow(FollowRow):
    namespace: str
    source_uri: str
    anchor_key: str
    agent: str
    user_id: str
    session_id: str
    actor: str
    section_key: str
    section_path: list[str]
    section_sha256: str
    channel: str
    declared_in: str
    kind: str
    declared: str
    repo_id: str
    resolvable: int
    reason: str
    tracks: int
    cited_names: list[str]
    checked_at: datetime
    sig_hash: str
    checked_sig_hash: str
    change_kind: str
    glob_class: str
    glob_key: str
    glob_re2: str
    glob_rank: int
    def_kind: str
    doc_blind_hash: str
    checked_doc_blind_hash: str
    own_hash: str
    checked_own_hash: str
    pending_since: datetime | None
    mark_id: str
    muted_at: datetime | None
    muted_by: str
    tombstoned_at: datetime | None


KEY = ("org", "code_namespace", "path", "qualified_name", "namespace", "source_uri", "anchor_key")

# the columns whose schema default is not their type's empty value (an Enum without a
# DEFAULT takes its first value)
_DEFAULTS: dict[str, Any] = {
    "agent": "-",
    "user_id": "-",
    "session_id": "-",
    "resolvable": 1,
    "state": "fresh",
    "channel": "frontmatter",
    "kind": "symbol",
}


def _empty(hint: Any) -> Any:
    return [] if get_origin(hint) is list else {str: "", int: 0}.get(hint)


ANCHOR_COLS: dict[str, Any] = {
    name: _DEFAULTS.get(name, _empty(hint)) for name, hint in get_type_hints(AnchorRow).items()
}


def version_ns(at: datetime) -> int:
    """`at` (naive UTC or aware) in nanoseconds: the clock a version is taken from."""
    aware = at if at.tzinfo is not None else at.replace(tzinfo=UTC)
    return int(aware.timestamp() * 1_000_000) * 1_000


def version_after(version: int, at: datetime) -> int:
    """A version taken at `at` and past `version`, so it wins even over a writer whose
    clock runs ahead of this one."""
    return max(version_ns(at), version + 1)


def anchor_row(base: Mapping[str, Any] | None = None, *, version: int, **fields: Any) -> AnchorRow:
    """A full anchor row: `base` (a row read back) with `fields` over it, at `version`.
    TypeError for a column the table does not have."""
    if unknown := fields.keys() - ANCHOR_COLS.keys():
        raise TypeError(f"no such anchor column: {', '.join(sorted(unknown))}")
    read: Mapping[str, Any] = base or {}
    row = {k: read.get(k, d) for k, d in ANCHOR_COLS.items()} | fields
    row["version"] = version
    return cast(AnchorRow, row)


def tombstones(rows: Sequence[AnchorRow], at: datetime, *, actor: str) -> list[AnchorRow]:
    """A tombstone version of each of `rows` written by `actor`, past the version it was
    read at."""
    return [
        anchor_row(r, version=version_after(r["version"], at), actor=actor, tombstoned_at=at)
        for r in rows
    ]


def is_companion(row: Mapping[str, Any]) -> bool:
    """A per-section row of a frontmatter file anchor: its document-level row raises the
    move or the removal, once."""
    return bool(
        row["channel"] == "frontmatter" and row["kind"] == "file" and row["section_key"] != ""
    )


def full_key(row: Mapping[str, Any]) -> tuple[str, ...]:
    """The row's sort key: one anchor at one place of the code."""
    return tuple(str(row[k]) for k in KEY)
