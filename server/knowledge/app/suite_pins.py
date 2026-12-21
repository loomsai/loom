"""The reads behind a regression suite case's evidence pins: the current revision and
digest of each item a pin names, a publish's pin resolution, and the drifted cases of a
revision. The rules are in server/knowledge/domain/suite_pins.py.

Every read is in the suite's namespace only, and only of the namespace's own items: a
document of a user and a memory row of a user or a session are never pin targets, so a
pin's answer never depends on who asks, and a user's item reads as no item, as does a
copy of an assigned source nobody verified within the bound. Each read goes through the
store that serves the item, Postgres-aware where the item's store is, so a write
ClickHouse has not received yet does not read as drift. A memory row is read only to
find its version and the digest of its value: no value is kept, logged or served. A
drift read under ClickHouse fetches a pinned row's value only when the row is not at a
version its pins stored, or was redacted: a version row changes in place only by a
redaction.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from itertools import batched

from server.code.app import memory_links
from server.core.hashing import served_content_sha256
from server.core.naming import SENTINEL
from server.core.repo_base import _CHClient
from server.knowledge.app import document_reads, suite_stores
from server.knowledge.domain import suite_pins, suites
from server.knowledge.domain.suite_pins import Current, PinRef

# Items one statement names.
_BATCH = 200  # not a setting: a statement's bound, as `file_rows_for_paths` cuts paths
# Items by the name their store knows them by, each with the digest its pins stored at
# each revision they pinned: empty for a publish's resolution, which stores them.
Stored = Mapping[str, Mapping[str, str]]


async def _documents(org: str, namespace: str, stored: Stored) -> dict[str, Current]:
    heads = await document_reads.document_heads(org, namespace, list(stored))
    return {
        uri: Current(str(head.revision), head.content_sha256)
        for uri, head in heads.items()
        if head.user_id == SENTINEL
    }


async def _memories(org: str, namespace: str, stored: Stored) -> dict[str, Current]:
    """The current version and served digest of each key. Under ClickHouse, with stored
    pins, one statement of key columns finds the rows first: a row still at a version
    its pins stored, and not redacted, serves the value they hashed, so only the others'
    values are fetched. The Postgres authority reads whole heads either way, so there
    (`namespace_head_versions` answers None) one read of the rows serves every key."""
    # Imported here: the memory write path reads the suites through this module.
    from server.memory.app.handlers import namespace_head_versions, namespace_rows_by_keys

    current: dict[str, Current] = {}
    moved = list(stored)
    heads = await namespace_head_versions(org, namespace, moved) if any(stored.values()) else None
    if heads is not None:
        moved = []
        for key, (version, redacted) in heads.items():
            digest = None if redacted else stored[key].get(str(version))
            if digest is None:
                moved.append(key)
            else:
                current[key] = Current(str(version), digest)
    rows = await namespace_rows_by_keys(org, namespace, moved) if moved else []
    current.update(
        (row.memory_key, Current(str(row.version), served_content_sha256(row.value)))
        for row in rows
    )
    return current


async def _files(org: str, namespace: str, stored: Stored) -> dict[str, Current]:
    files = await memory_links.indexed_files(org, namespace, list(stored))
    return {path: Current(f.indexed_commit, f.blob_sha) for path, f in files.items()}


_READS = {"document_revision": _documents, "memory_version": _memories, "commit": _files}


def _name(item: PinRef) -> str:
    """What a ref names its item by in the item's store."""
    kind, key, path = item
    return path if suite_pins.named_by(kind) == "path" else key


async def current_of(
    org: str, namespace: str, refs: Mapping[PinRef, Mapping[str, str]]
) -> dict[PinRef, Current]:
    """The current revision and digest of each of `refs` in the suite's namespace; a
    ref that names no item of the namespace's own is absent. Each ref maps to the digest
    its pins stored at each revision (`suite_pins.pinned`), empty for a resolution. One
    read a kind and batch, one after another, and for a memory key with stored pins one
    more: a revision's pins hold up to 1,600 items, and the reads run inside a write's
    gate."""
    by_kind: dict[str, dict[str, PinRef]] = {}
    for item in refs:
        by_kind.setdefault(item[0], {})[_name(item)] = item
    current: dict[PinRef, Current] = {}
    for kind, items in by_kind.items():
        for part in batched(sorted(items), _BATCH):
            found = await _READS[kind](org, namespace, {name: refs[items[name]] for name in part})
            current.update((items[name], now) for name, now in found.items())
    return current


async def resolve(
    org: str, namespace: str, cases: Sequence[suites.Case], head_cases: Sequence[suites.Case]
) -> list[suites.Case]:
    """`cases` as the revision stores them, every pin kept as stored or resolved to its
    item's current revision and digest (`suite_pins.plan`, `current_of`,
    `suite_pins.resolved`): the one pin-resolution step of a publish. `head_cases` are
    the cases of the revision the publish edits. A refusal names the first pin, in case
    and pin order, that names no item or a revision that is not the current one."""
    planned, wanted = suite_pins.plan(cases, head_cases)
    asked: dict[PinRef, Mapping[str, str]] = {item: {} for _, _, item in wanted}
    current = await current_of(org, namespace, asked) if asked else {}
    by_id = {str(case["case_id"]): case for case in planned}
    for case_id, index, item in wanted:
        pins = by_id[case_id]["pins"]
        pins[index] = suite_pins.resolved(case_id, index, pins[index], current.get(item))
    return [suite_pins.stored(case) for case in planned]


async def drifted_ids(org: str, namespace: str, cases: Sequence[suites.Case]) -> list[str]:
    """The ids of one revision's cases whose pinned evidence drifted, sorted; no read
    when no case holds a pin."""
    items = suite_pins.pinned(cases)
    if not items:
        return []
    return suite_pins.drifted(cases, await current_of(org, namespace, items))


async def drift_by_suite(
    org: str, namespace: str, revisions: Mapping[str, int], *, ch: _CHClient | None = None
) -> dict[str, frozenset[str]]:
    """The drifted case ids of each suite of `revisions` at the revision named for it:
    one read of the pins those revisions hold, through `ch` under the ClickHouse
    authority, which answers no case text, then one `current_of` over every pin. A
    suite with no drifted case is absent."""
    held = await suite_stores.pinned_cases(org, namespace, dict(revisions), ch=ch)
    items = suite_pins.pinned(case for cases in held.values() for case in cases)
    if not items:
        return {}
    current = await current_of(org, namespace, items)
    drift = {suite: frozenset(suite_pins.drifted(cases, current)) for suite, cases in held.items()}
    return {suite: ids for suite, ids in drift.items() if ids}
