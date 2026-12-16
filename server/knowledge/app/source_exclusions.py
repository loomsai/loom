"""knowledge.source.exclude: the administrator of a document source names documents the
source must not hold, and an assigned source's turns store them no more.

A source brings in whole folders, spaces or tables, so deleting one copy does nothing:
the next turn uploads it again. The list is the refusal. It is one state row a source
(`domain.source_exclusions`, `store.source_exclusions`), written under the namespace's
sources lease like every other write of a source. A document is named by the address of
the source's copy, so nobody types an upstream id: the op reads the copy, keeps the
upstream's id and the title beside the address, and retires the copy before it answers.

It serves a source whose copies live in the namespace itself: one assigned to a worker
subject, and one every reader of the namespace reads. For an assigned source the turn
ops enforce the list: `knowledge.source.worker.put` stores nothing for a listed document
(`refuses`), and `knowledge.source.worker.claim` retires any copy of one before it
starts a turn (`retire_held`), which removes a copy written through a replica that does
not read the list, or by an upload that passed its check before the document was
listed. The claim answers the turn the upstream ids of the list, so the worker reads
none of them. A turn of a source the sync worker reads itself asks `refuses` before it
fetches or writes a document.

A row that cannot be decoded is never an empty list (`ExclusionsUnreadable`): the turn
ops start and store nothing for the source, and a call of this op writes the list again.
"""

from __future__ import annotations

import itertools
from typing import Any

from server.core.ch import sequential_reads
from server.core.errors import ValidationError
from server.knowledge.api.models_sources import (
    KnowledgeSourceExcludeInput,
    KnowledgeSourceExcludeOutput,
)
from server.knowledge.app import legal_holds, source_retirements
from server.knowledge.app import sources as source_ops
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import source_exclusions as exclusions
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import assigned_prefix
from server.knowledge.domain.source_exclusions import Exclusion, ExclusionsUnreadable
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import source_exclusions as store
from server.knowledge.store import source_retirements as queue
from server.knowledge.store import sources as source_store

# Why the audit row of a retirement this op, or a claim, made for the list says it
# happened.
EXCLUDED = "excluded"


async def held(src: KnowledgeSource) -> tuple[Exclusion, ...]:
    """The source's exclusion list, read fresh; () for a source with none.
    ExclusionsUnreadable for a row that does not decode."""
    with sequential_reads():  # a replica behind the op's write would say not listed
        stored = (await store.read(src.org, src.namespace, [src.name])).get(src.name)
    if stored is None:
        return ()
    return exclusions.of_source(src.source_id, stored.source_id, stored.detail)


async def refuses(src: KnowledgeSource, uri: str) -> bool:
    """Whether the source's list keeps the document at the address `uri` out.
    ExclusionsUnreadable as `held`."""
    return any(entry.source_uri == uri for entry in await held(src))


def _retirement(src: KnowledgeSource) -> queue.Retirement:
    return queue.Retirement(
        src.org, src.namespace, src.name, src.source_id, src.kind, src.namespace, reason=EXCLUDED
    )


async def retire_held(src: KnowledgeSource, listed: tuple[Exclusion, ...]) -> int:
    """Retire the live copies the assigned source `src` holds of the documents on its
    list `listed` (`held`), and answer how many: for a list that names any, one read of
    the addresses and one bulk delete for each 500 entries. Only an address in the
    source's own key range is looked at. The caller holds the source's turn lease."""
    prefix = assigned_prefix(src.source_id)
    uris = [entry.source_uri for entry in listed if entry.source_uri.startswith(prefix)]
    item = _retirement(src)
    retired = 0
    for page in itertools.batched(uris, source_retirements.ASSIGNED_PAGE):
        live = await source_retirements.copies_at(item, list(page))
        if live:
            await source_retirements.retire_listed(item, live)
            retired += len(live)
    return retired


def _addresses(input: KnowledgeSourceExcludeInput) -> tuple[list[str], list[str]]:
    """The addresses to exclude and to let back in, each once, in the order given."""
    add, remove = list(dict.fromkeys(input.add)), list(dict.fromkeys(input.remove))
    if not 1 <= len(add) + len(remove) <= exclusions.MAX_ADDRESSES:
        raise ValidationError(
            f"add, remove: 1 to {exclusions.MAX_ADDRESSES} addresses over both lists"
        )
    if "" in add or "" in remove:
        raise ValidationError("add, remove: an address is empty")
    if both := set(add) & set(remove):
        raise ValidationError(f"add, remove: {domain.shown(min(both))} is in both lists")
    return add, remove


def _require_own_copies(src: KnowledgeSource) -> None:
    """The op serves a source whose copies live in the namespace itself. A source
    worker's registration is refused as its other operations refuse it; a mirrored
    source's copies live in a mirror, where each reader's own access decides."""
    if domain.is_assigned(src) or domain.served(src):
        return
    source_ops._require_native(src)
    raise ValidationError(
        f"source {src.name!r} keeps its copies in a mirror, where each reader's own access "
        "decides what is read; it has no exclusion list"
    )


async def _copies(src: KnowledgeSource, uris: list[str]) -> dict[str, Exclusion]:
    """The entry of each address among `uris` that holds a live copy of `src`: the
    upstream's id from the copy's metadata, the address where it names none, and the
    copy's title."""
    owned: dict[str, Any] = (
        {"prefix": assigned_prefix(src.source_id)}
        if domain.is_assigned(src)
        else {"tag": domain.source_tag(src.name)}
    )
    with sequential_reads():  # a replica behind an upload would say not held
        found = await source_store.copies_named(src.org, src.namespace, uris, **owned)
    return {
        uri: Exclusion(uri, found[uri][1] or uri, found[uri][0]) for uri in uris if uri in found
    }


def _encoded(src: KnowledgeSource, entries: tuple[Exclusion, ...]) -> str:
    """The row's `detail` for `entries`, or the refusal of a list past either bound."""
    try:
        return exclusions.encode(entries)
    except exclusions.ExclusionsFull:
        raise ValidationError(
            f"the exclusion list of source {src.name!r} holds at most "
            f"{exclusions.MAX_ENTRIES} documents and {exclusions.MAX_BYTES // 1024} KiB. "
            "Remove entries first.",
            reason="list_full",
        ) from None


async def handle_knowledge_source_exclude(
    input: KnowledgeSourceExcludeInput,
) -> KnowledgeSourceExcludeOutput:
    name = domain.normalize_name(input.name)
    add, remove = _addresses(input)
    async with source_ops.sources_lease(input.org, input.namespace):
        with sequential_reads():
            src = await source_ops._source_or_404(input.org, input.namespace, name)
            await source_ops.require_manager(src)
        _require_own_copies(src)
        try:
            before: tuple[Exclusion, ...] | None = await held(src)
        except ExclusionsUnreadable:
            before = None  # this call writes the list again, from `add` alone
        listed = {entry.source_uri for entry in before or ()}
        copies = await _copies(src, add)
        if strangers := [uri for uri in add if uri not in copies and uri not in listed]:
            more = f" and {len(strangers) - 1} more" if len(strangers) > 1 else ""
            raise ValidationError(
                f"add: {domain.shown(strangers[0])}{more} is not the address of a live "
                f"copy of source {src.name!r}",
                reason="not_a_copy",
            )
        after = exclusions.changed(before or (), copies.values(), remove)
        detail = _encoded(src, after)  # a list past a bound is refused before any write
        # An excluded copy is deleted: one under legal hold refuses the call, which
        # writes nothing.
        await legal_holds.assert_not_held(src.org, src.namespace, list(copies), verb="delete")
        if listed.intersection(remove):
            # Before the list is written: a call that fails between the two writes is
            # sent again, and only a list that still holds the entries asks for the
            # turn. An upload reads the list when it arrives, so a turn claimed between
            # the two writes stores the documents.
            await source_ops.request_full_turn(src)
        if after != before:
            # Before the copies go: an upload that reads the list from here on stores
            # nothing, and one that read it earlier is retired by the next claim.
            await store.write(
                src.org, src.namespace, src.name, source_id=src.source_id, detail=detail
            )
        retired = list(copies)
        if retired:
            await source_retirements.retire_listed(_retirement(src), retired)
    return KnowledgeSourceExcludeOutput(name=src.name, excluded=len(after), retired=retired)


def exclude_audit_subject(input: KnowledgeSourceExcludeInput, response: Any) -> dict[str, Any]:
    """Which source's list was changed and by how much: counts, and the sha256 of each
    address excluded or let back in (what a document check matches), never an address,
    an upstream id or a title."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "name": response["name"],
        "add": len(set(input.add)),
        "remove": len(set(input.remove)),
        "excluded": response["excluded"],
        "retired": len(response["retired"]),
        "address_sha256s": sorted(map(address_sha256, set(input.add))),
        "released_sha256s": sorted(map(address_sha256, set(input.remove))),
    }


__all__ = [
    "EXCLUDED",
    "exclude_audit_subject",
    "handle_knowledge_source_exclude",
    "held",
    "refuses",
    "retire_held",
]
