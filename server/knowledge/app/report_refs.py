"""What a knowledge record's references point at, read as the caller would read it.

A reference is `<kind>:<identifier>`. A run is one of the namespace's runs, read as
`run.get` reads it. A reflection is the reflection memory at that key
(`reflection:<run_id>`), read under the record's identity tuple as `memory.get` would
serve it. A gap is in the namespace's latest gap build, and only its admins read one,
while `knowledge.gaps.list` shows them a build: a gap's samples are other people's
questions. A check result (`schema_check:<result id>`) is one of the report's own
target, read in the report's namespace. A report is read by its filer and the
namespace's admins, a memory as `memory.get_by_id` would serve it in this namespace,
and a document as the namespace's own document at that address; a per-reader copy of
a connected source is not a reference. Nothing a reference points at is served or
copied: a read answers the revision, the content hash and the person the record
belongs to.

A correction's stage inspects references: each is read the same way and kept as read,
missing or unreadable (`inspect_each`). A reader of the correction learns which of them
have another revision now from one grouped read (`revisions_now`).
"""

from __future__ import annotations

import asyncio
from typing import Any, NamedTuple

from server.core.background import gather_or_cancel
from server.core.ch import own_write_reads
from server.knowledge.app import copy_freshness, gaps
from server.knowledge.domain import corrections as correction_rules
from server.knowledge.store import documents as documents_store
from server.knowledge.store import gaps as gaps_store
from server.knowledge.store import reports as reports_store
from server.knowledge.store import schema_checks as schema_checks_store
from server.observability import degradations


class RefRead(NamedTuple):
    """A reference as the caller read it: its version or revision (0 for a kind with
    none), its `content_sha256` ('' for a kind with none) and the person the record
    belongs to: a report's filer, the user of a memory row or reflection stored in one
    user's scope, else ''."""

    revision: int
    sha256: str
    person: str


READS_AT_ONCE = 8  # not a setting: the reads one request holds open, not a capacity


class Inspected(NamedTuple):
    """A reference as a stage found it. `state` is `read`, with the revision, hash and
    person of a `RefRead`; `missing`, when no run or document is there; or `unreadable`,
    when nothing was read for the caller. The last two carry no revision and no hash."""

    state: str
    revision: int
    sha256: str
    person: str


_UNREADABLE = Inspected("unreadable", 0, "", "")
_MISSING = Inspected("missing", 0, "", "")


async def inspect_each(
    scope: dict[str, Any], refs: list[str], *, admin: bool, person: str | None
) -> list[Inspected]:
    """One entry per inspected reference in `refs`, in order, read under the caller's
    token with at most `READS_AT_ONCE` reads open. The arguments are `read_each`'s."""
    gate = asyncio.Semaphore(READS_AT_ONCE)

    async def one(ref: str) -> Inspected:
        async with gate:
            return await _inspect(scope, ref, admin=admin, person=person)

    return list(await asyncio.gather(*(one(ref) for ref in refs)))


async def _inspect(
    scope: dict[str, Any], ref: str, *, admin: bool, person: str | None
) -> Inspected:
    """An absent run or document is `missing`: every reader of the namespace reads
    those kinds. An absent record of any other kind and one the caller may not read are
    both `unreadable`, and so is a read that failed. A document named at a revision
    keeps that revision: with the head's hash when the head is that revision, with none
    when the head has moved on, and as `missing` when the head is below it."""
    plain, named = correction_rules.read_ref(ref)
    try:
        read = await _read(scope, plain, admin=admin, person=person)
    except Exception as e:  # noqa: BLE001 — a read that failed is stored as a gap, never as read
        degradations.partial("knowledge", "correction_reference_unread", e)
        return _UNREADABLE
    if read is None:
        kind = correction_rules.split_ref(ref)[0]
        return _MISSING if kind in correction_rules.SHARED_KINDS else _UNREADABLE
    if named is None or named == read.revision:
        return Inspected("read", *read)
    return _MISSING if named > read.revision else Inspected("read", named, "", "")


async def revisions_now(
    scope: dict[str, Any], refs: list[str], *, admin: bool, person: str | None
) -> dict[str, int | None]:
    """The revision each reference in `refs` has now as the caller reads it (0 for a
    kind with none), None where `read_each` would find nothing for them. The reports are
    read in one statement, the memory rows in one and the documents in one, and a run, a
    gap and a reflection one read each, with at most `READS_AT_ONCE` reads open. A
    document reference is read as the address after `document:`, whole. A read that
    fails stops the others before its error leaves."""
    org, namespace = scope["org"], scope["namespace"]
    idents: dict[str, list[str]] = {}
    for ref in dict.fromkeys(refs):
        kind, _, ident = ref.partition(":")
        idents.setdefault(kind, []).append(ident)
    gate = asyncio.Semaphore(READS_AT_ONCE)

    async def reports(ids: list[str]) -> dict[str, int]:
        found = await readable_reports(org, namespace, ids, admin=admin, person=person)
        return {f"report:{ident}": int(r["version"]) for ident, r in found.items()}

    async def memories(ids: list[str]) -> dict[str, int]:
        from server.memory.app.handlers import live_versions_by_ids

        found = await live_versions_by_ids(org, namespace, ids)
        return {f"memory:{ident}": version for ident, version in found.items()}

    async def documents(addresses: list[str]) -> dict[str, int]:
        # A withheld copy is not read: its reference answers as one that finds nothing.
        addresses = await copy_freshness.served(org, namespace, addresses)
        heads = await documents_store.revision_heads(org, namespace, addresses)
        return {f"document:{address}": head.revision for address, head in heads.items()}

    async def single(ref: str) -> dict[str, int]:
        read = await _read(scope, ref, admin=admin, person=person)
        return {} if read is None else {ref: read.revision}

    async def gated(read: Any) -> dict[str, int]:
        async with gate:
            return dict(await read)

    grouped = {"report": reports, "memory": memories, "document": documents}
    reads = [gated(grouped[kind](found)) for kind, found in idents.items() if kind in grouped]
    reads += [
        gated(single(f"{kind}:{ident}"))
        for kind, found in idents.items()
        if kind not in grouped
        for ident in found
    ]
    now: dict[str, int | None] = dict.fromkeys(refs)
    for found_now in await gather_or_cancel(*reads):
        now.update(found_now)
    return now


async def read_each(
    scope: dict[str, Any], refs: list[str], *, admin: bool, person: str | None
) -> list[RefRead | None]:
    """One entry per reference in `refs`, in order: None for a record that is absent or
    that this caller may not read, never told apart. `scope` holds the org, the namespace
    and the identity tuple; `admin` is whether the caller administers the namespace;
    `person` is the caller's folded person; '' and None match no filer. At most
    `READS_AT_ONCE` reads are open."""
    gate = asyncio.Semaphore(READS_AT_ONCE)

    async def one(ref: str) -> RefRead | None:
        async with gate:
            return await _read(scope, ref, admin=admin, person=person)

    return list(await asyncio.gather(*(one(ref) for ref in refs)))


async def readable(
    row: dict[str, Any], refs: list[str], *, admin: bool, person: str | None = None
) -> list[str]:
    """The references in `refs` the caller reads now, in their order. `row` holds the
    record's org, namespace and identity tuple."""
    found = await read_each(row, refs, admin=admin, person=person)
    return [ref for ref, read in zip(refs, found, strict=True) if read is not None]


def _owner(user_id: str) -> str:
    """The user a memory row is stored for, '' for the shared scope."""
    return "" if user_id == "-" else user_id


def _checked_target(report: dict[str, Any]) -> tuple[str, str, str] | None:
    """The item of a report a schema check can be attached to, as the check's rows key
    it (target_kind, target_key, agent): the shared memory row the report is about, or
    the namespace's own document, stored under agent '-'. None for a report with no
    target, one about a user's or a session's memory, and one about a mirrored copy."""
    kind, key = report["target_kind"], report["target_key"]
    if kind == "memory" and (report["user_id"], report["session_id"]) == ("-", "-"):
        return ("memory", key, report["agent"])
    if kind == "document" and not report["target_copy"]:
        return ("document", key, "-")
    return None


async def _read(
    scope: dict[str, Any], ref: str, *, admin: bool, person: str | None
) -> RefRead | None:
    kind, _, ident = ref.partition(":")
    org, namespace = scope["org"], scope["namespace"]
    if kind == "run":
        from server.tasks.app.run import run_exists

        return RefRead(0, "", "") if await run_exists(org, namespace, ident) else None
    if kind == "reflection":
        from server.memory.api.models_crud import MemoryGetInput
        from server.memory.app.handlers import readable_version

        lookup = MemoryGetInput(
            org=org,
            namespace=namespace,
            agent=scope["agent"],
            user_id=scope["user_id"],
            session_id=scope["session_id"],
            memory_key=ref,
        )
        found = await readable_version(lookup)
        if found is None:
            return None
        return RefRead(found.version, found.content_sha256, _owner(found.user_id))
    if kind == "gap":
        listed = (
            admin
            and gaps.listed()
            and await gaps_store.gap_for_draft(org, namespace, ident) is not None
        )
        return RefRead(0, "", "") if listed else None
    if kind == "schema_check":
        target = _checked_target(scope)
        if target is None:
            return None
        with own_write_reads():  # a report may cite a result another replica just stored
            stored = await schema_checks_store.result_exists(org, namespace, *target, ident)
        return RefRead(0, "", "") if stored else None
    if kind == "report":
        return await _read_report(org, namespace, ident, admin=admin, person=person)
    if kind == "memory":
        from server.memory.app.handlers import readable_by_id

        row = await readable_by_id(org, namespace, ident)
        if row is None:
            return None
        return RefRead(row.version, row.content_sha256, _owner(row.user_id))
    if kind == "document":
        from server.knowledge.app.document_reads import document_copy

        # The copy "" is the namespace's own document: a mirrored copy never stands in.
        read = await document_copy(org, namespace, ident, "", publish=False)
        return None if read is None else RefRead(read[0].revision, read[0].content_sha256, "")
    return None


def _reads_report(row: dict[str, Any], *, admin: bool, person: str | None) -> bool:
    """Whether the caller reads the report `row`: its filer or an admin. A caller no
    person stands behind is no report's filer: with auth off the caller reads as an
    admin."""
    return admin or (bool(person) and row["reporter"] == person)


async def readable_reports(
    org: str, namespace: str, report_ids: list[str], *, admin: bool, person: str | None
) -> dict[str, dict[str, Any]]:
    """The reports among `report_ids` the caller reads, each as it is stored, by id, from
    one statement; one that is absent and one the caller may not read are both left out."""
    rows = await reports_store.latest_many(org, namespace, report_ids)
    return {str(r["report_id"]): r for r in rows if _reads_report(r, admin=admin, person=person)}


async def _read_report(
    org: str, namespace: str, report_id: str, *, admin: bool, person: str | None
) -> RefRead | None:
    """A report as its filer or an admin reads it."""
    row = await reports_store.latest(org, namespace, report_id)
    if row is None or not _reads_report(row, admin=admin, person=person):
        return None
    return RefRead(int(row["version"]), "", row["reporter"])
