"""Reliance: one state for each item a run was served or its client reported.

The record is the run's read receipts: the items Loom's answers carried under the run,
with the revision each read held. The report is the run row's `memories_used`: the
memory keys the client named as relied on, as the run's last `run.complete` kept them,
each with the version the client named beside it in `used_versions`, where it named one.
The record is best effort and expires, so a reported item without one is `not_recorded`.
No state means a mismatch.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from datetime import datetime
from typing import Literal, NamedTuple

from server.memory.domain.read_receipts import MEMORY

RelianceState = Literal["returned", "reported", "reported_and_served", "not_recorded"]


class Served(NamedTuple):
    """One item of the run's receipts, with the (content hash, version, past time)
    triples as stored: an empty hash and a zero version are not recorded, and the third
    element says the read carried a time field. `namespace` holds the item."""

    namespace: str
    kind: str
    key: str
    seen: Sequence[tuple[str, int, bool]]
    last_served: datetime


class Reported(NamedTuple):
    """One entry of the report: a memory key, with the revision relied on where the
    client named one."""

    key: str
    version: int = 0
    sha256: str = ""


class Revision(NamedTuple):
    """One content the run was served. `versions` are the stored versions it was read
    under, ascending; empty when the record holds it by its hash alone. `past_time`
    says every receipt of it was left by a read that carried a time field: the run read
    it as recorded at another time, not as the revision current when it read."""

    sha256: str
    versions: tuple[int, ...]
    past_time: bool = False


class Reliance(NamedTuple):
    namespace: str
    kind: str
    key: str
    state: RelianceState
    revisions: tuple[Revision, ...]
    last_served: datetime | None
    # The version the report named for the item; 0 when it named none, and on an item
    # no report names.
    reported_version: int = 0


def reported_entries(keys: Sequence[str], versions: Sequence[int]) -> list[Reported]:
    """The report a run row stores: each key of `keys` (`memories_used`) with its version
    of `versions` (`used_versions`). The stored versions are empty or one for each key;
    lists of different lengths name no version, since no entry is known to be a key's."""
    if len(versions) != len(keys):
        return [Reported(str(key)) for key in keys]
    return [Reported(str(key), int(version)) for key, version in zip(keys, versions, strict=True)]


def revisions_of(seen: Iterable[tuple[str, int, bool]]) -> tuple[Revision, ...]:
    """The revisions `seen` names, highest version first and one held by hash alone last.

    One content is one revision under every stored version it was read at (a row and its
    search document are written at different versions), so triples group on the hash. A
    triple with no hash is the read of a stored row: it joins the revision that lists
    its version, and is a revision of its own when none does. A revision is `past_time`
    when every triple of it is."""
    by_hash: dict[str, set[int]] = {}
    hashless: dict[int, bool] = {}
    # Whether every triple of a hash, and of a version, was a read with a time field.
    marked: dict[str | int, bool] = {}
    for sha256, version, past_time in seen:
        if sha256:
            by_hash.setdefault(sha256, set()).update({version} - {0})
            marked[sha256] = marked.get(sha256, True) and past_time
        elif version:
            hashless[version] = hashless.get(version, True) and past_time
    revisions = [
        Revision(
            sha256,
            tuple(sorted(versions)),
            marked[sha256] and all(hashless.get(v, True) for v in versions),
        )
        for sha256, versions in by_hash.items()
    ]
    hashed: set[int] = set().union(*by_hash.values())
    revisions += [
        Revision("", (version,), past_time)
        for version, past_time in hashless.items()
        if version not in hashed
    ]
    return tuple(sorted(revisions, key=lambda r: (-max(r.versions, default=0), r.sha256)))


def _names(report: Reported, revisions: Iterable[Revision]) -> bool:
    """Whether the report names a revision the record holds. A zero version or an empty
    hash names none."""
    return any(
        (report.version and report.version in revision.versions)
        or (report.sha256 and report.sha256 == revision.sha256)
        for revision in revisions
    )


def reliance(
    served: Iterable[Served], reported: Iterable[Reported], run_namespace: str
) -> list[Reliance]:
    """One item per reported key in the order reported, then the served items no report
    names in the order given. A report is of memory keys of the run's own namespace, so
    it matches a memory item of `run_namespace` only: another namespace's item with a
    reported key is `returned`. A key reported twice counts as its first entry."""
    record = list(served)

    def reportable(item: Served) -> bool:
        return item.kind == MEMORY and item.namespace == run_namespace

    memories = {item.key: item for item in record if reportable(item)}
    out: dict[str, Reliance] = {}
    for report in reported:
        if report.key in out:
            continue
        item = memories.get(report.key)
        if item is None:
            out[report.key] = Reliance(
                run_namespace, MEMORY, report.key, "not_recorded", (), None, report.version
            )
            continue
        revisions = revisions_of(item.seen)
        state: RelianceState = "reported_and_served" if _names(report, revisions) else "reported"
        out[report.key] = Reliance(
            run_namespace, MEMORY, item.key, state, revisions, item.last_served, report.version
        )
    return [
        *out.values(),
        *(
            Reliance(
                item.namespace,
                item.kind,
                item.key,
                "returned",
                revisions_of(item.seen),
                item.last_served,
            )
            for item in record
            if not reportable(item) or item.key not in out
        ),
    ]


def unrecorded(items: Iterable[Reliance]) -> int:
    """How many of `items` the client reported with no read on record."""
    return sum(item.state == "not_recorded" for item in items)


Match = Literal["hash", "version", "nearest_version", "none"]


class Held(NamedTuple):
    """One version the history holds of a key, without its text: the identity tuple it
    is written under, its version stamp and its stored content hash."""

    identity: tuple[str, str, str]
    version: int
    sha256: str


class Resolved(NamedTuple):
    """Which held version stands for one revision the run was served, and by which rung."""

    match: Match
    held: Held | None = None
    # The version of the key's shared copy that stands for it; 0 when a version of the
    # memory history does, or none.
    shared: int = 0


def resolve(
    revision: Revision, held: Sequence[Held], shared: Collection[int] = (), floor: int = 0
) -> Resolved:
    """The version of `held` (the versions the history lists of the item's key) that
    `revision` names, by the first rung that holds:

    1. `hash`: a version with the revision's content hash; among several, the one at a
       version the revision was read under, else the newest.
    2. `version`: the version at the highest version the revision was read under; when
       `held` has none there, the shared copy of the key at that version (`shared`:
       the versions the history of shared copies holds of the key). A read of a shared
       copy leaves the copy's version on its receipt.
    3. `nearest_version`: the newest version at or below that, only when every version
       of the key at or below it lies under one identity tuple. A receipt names the
       namespace and the key, not the writer, so two writers' rows under one key are
       not told apart, and a wrong text is worse than none.
    4. `none`: a revision with no hash and no version too.

    A rung never answers with a neighbour of a version the history lost: rung 3 holds
    only when the history never held the version named. `floor` is the lowest version
    listed of a list of the key that holds more versions than it lists (0 when none
    does). A version named below it may be one the list left out, so below it only
    rung 1 answers: a hash names the text whichever version holds it."""
    if revision.sha256:
        same = [h for h in held if h.sha256 == revision.sha256]
        if same:
            at = [h for h in same if h.version in revision.versions]
            return Resolved("hash", max(at or same, key=lambda h: h.version))
    version = max(revision.versions, default=0)
    if not version or version < floor:
        return Resolved("none")
    exact = [h for h in held if h.version == version]
    if len(exact) == 1:
        return Resolved("version", exact[0])
    if not exact and version in shared:
        return Resolved("version", shared=version)
    below = [h for h in held if h.version <= version]
    if exact or not below or len({h.identity for h in below}) != 1:
        return Resolved("none")
    return Resolved("nearest_version", max(below, key=lambda h: h.version))
