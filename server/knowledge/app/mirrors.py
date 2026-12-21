"""A namespace's mirrors: the erasure saga erases them with the namespace they belong to,
and the sync writes a mirrored source's documents into one
(docs/architecture/document-sources.md, The mirror)."""

import dataclasses
from collections.abc import Awaitable, Callable, Sequence

from server.auth.directory import directory
from server.core.ch import sequential_reads
from server.core.naming import new_mirror_name
from server.knowledge.app.sources import sources_lease
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store.mirrors import (
    add_mirror,
    forget_frozen,
    forget_mirrors,
    mirrors_of,
)


async def homed(src: KnowledgeSource) -> KnowledgeSource:
    """`src` naming its namespace's live mirror, where a mirrored source's copies live
    (`domain.home` reads it): a registry row stores none, and the sync sets it for a turn.
    Unchanged for any other source, and in a namespace with no mirror, which holds no copy
    of it."""
    if src.access != MIRRORED_ACCESS or src.mirror:
        return src
    mirror = await live_mirror(src.org, src.namespace)
    return dataclasses.replace(src, mirror=mirror) if mirror else src


async def assigned_home(src: KnowledgeSource) -> str:
    """Where the copies of `src`, a source assigned to a worker subject, live: its
    namespace, or for a mirrored one its namespace's live mirror, "" when it has none, so
    the source holds no copy. Never makes a mirror."""
    if src.access != MIRRORED_ACCESS:
        return src.namespace
    return await live_mirror(src.org, src.namespace)


async def assigned_homes(src: KnowledgeSource) -> list[str]:
    """Every place the copies of `src`, a source assigned to a worker subject, can live
    whatever its access now: its namespace, and its namespace's live mirror when it has
    one. A switch of its access leaves its copies at the previous home until they are
    retired, and restorable there after. Never makes a mirror."""
    mirror = await live_mirror(src.org, src.namespace)
    return [src.namespace, mirror] if mirror else [src.namespace]


async def live_mirror(org: str, namespace: str) -> str:
    """The namespace's live mirror, or "" when it has none."""
    return (await live_mirrors(org, [namespace])).get(namespace, "")


async def live_mirrors(org: str, namespaces: Sequence[str]) -> dict[str, str]:
    """Each of `namespaces` that has a live mirror -> that mirror, the first by name where
    it has several, in one read on every replica's writes, so a mirror another replica
    made is found."""
    with sequential_reads():
        live = await mirrors_of(org, list(namespaces), live_only=True)
    homes: dict[str, str] = {}
    for mirror, ns in live.items():  # in name order
        homes.setdefault(ns, mirror)
    return homes


async def ensure_mirror(
    org: str, namespace: str, *, still_current: Callable[[], Awaitable[object]]
) -> str:
    """The namespace's live mirror, made under its sources lease if it has none.
    `still_current` raises under the lease when an erasure removed the asking source
    meanwhile, so no mirror outlives its namespace (rolling-upgrade rules 52 and 54)."""
    if live := await live_mirror(org, namespace):
        return live
    async with sources_lease(org, namespace):
        if live := await live_mirror(org, namespace):
            return live  # another turn made it while this one waited for the lease
        await still_current()
        return await _register_mirror(org, namespace)


async def _register_mirror(org: str, namespace: str) -> str:
    mirror = new_mirror_name()
    while await directory().in_use(org, mirror):
        mirror = new_mirror_name()
    await add_mirror(org, namespace, mirror)
    return mirror


__all__ = [
    "assigned_home",
    "assigned_homes",
    "ensure_mirror",
    "forget_frozen",
    "forget_mirrors",
    "live_mirror",
    "live_mirrors",
    "mirrors_of",
]
