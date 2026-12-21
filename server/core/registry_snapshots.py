"""Per-org snapshots of registry rows under the Postgres authority, patched by name.

A registry write's notice names its namespace (`grant_cache.on_namespace`): the snapshot of
that org marks the name pending, and its next use reads that row alone and patches it. A
read under way when a name arrives, whole or of pending names, keeps the name pending in its
result. A move that names nothing (a missed notice, a reconnect's read) drops the org's
snapshot whole. Order does not matter: a patch reads the current row. A cache of single
rows (`NamedEntries`) drops the entry a notice names instead.
docs/architecture/storage-layout.md#cache-generations.
"""

from __future__ import annotations

import contextlib
import random
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, NamedTuple, overload

from server.core import grant_cache, pg_listen
from server.core.ttl_cache import TtlCache
from server.settings import settings

# The lifetime of a snapshot nothing dropped while no verified listener hears notices.
SHORT_S = 30.0  # not a setting: main's registry caches' TTL


def listened_lifetime() -> float:
    """A snapshot's lifetime: under a verified listener, which patches it by name, up to
    `jwt_revocation_max_stale_seconds` less a jitter of up to a tenth, so processes do not
    read again in step; else `SHORT_S`."""
    if not pg_listen.listening():
        return SHORT_S
    return settings.jwt_revocation_max_stale_seconds * (1 - random.uniform(0, 0.1))


@dataclass
class Snapshot[V]:
    """An org's rows by namespace, from the whole read that began at `began` (monotonic)
    when the org's `namespaces` mark was `mark`, with the names heard of since."""

    rows: dict[str, V]
    began: float
    mark: int
    expires: float
    pending: set[str] = field(default_factory=set)

    def may_stand_in(self, org: str, namespace: str | None, max_age_s: float) -> bool:
        """Whether this snapshot may answer for a failed read of `namespace` (every name for
        None): no name asked of is pending, no `namespaces` move of the org was heard since
        its read began, and that read began under `max_age_s` ago."""
        named = namespace in self.pending if namespace is not None else bool(self.pending)
        return (
            not named
            and self.mark == grant_cache.mark(org, grant_cache.NAMESPACES)
            and time.monotonic() - self.began < max_age_s
        )


class _Heard:
    """The names heard while one read runs, and whether a move dropped it."""

    def __init__(self) -> None:
        self.names: set[str] = set()
        self.dropped = False


class OrgSnapshots[V]:
    """Snapshots of one registry cache: `whole(org)` reads every row it keeps of an org,
    `some(org, names)` the rows it keeps among `names`, and `lifetime()` is how long a
    snapshot answers once read."""

    def __init__(
        self,
        whole: Callable[[str], Awaitable[dict[str, V]]],
        some: Callable[[str, list[str]], Awaitable[dict[str, V]]],
        lifetime: Callable[[], float],
    ) -> None:
        self._whole = whole
        self._some = some
        self._lifetime = lifetime
        self._kept: dict[str, Snapshot[V]] = {}
        self._reading: dict[str, list[_Heard]] = {}
        grant_cache.on_namespace(self.heard)

    def clear(self) -> None:
        self._kept.clear()

    def kept(self, org: str) -> Snapshot[V] | None:
        """The org's snapshot, expired or not: what a failed read may serve."""
        return self._kept.get(org)

    def heard(self, org: str, namespace: str | None) -> None:
        """A change of `namespace` in `org` (None: of rows it does not name)."""
        if namespace is None:
            self._kept.pop(org, None)
        elif (hit := self._kept.get(org)) is not None:
            hit.pending.add(namespace)
        for reading in self._reading.get(org, []):
            if namespace is None:
                reading.dropped = True
            else:
                reading.names.add(namespace)

    async def snapshot(self, org: str) -> Snapshot[V]:
        """The org's snapshot: read whole when none is kept or it expired, then each
        pending name read again. Raises what a read raises, leaving the names pending."""
        hit = self._kept.get(org)
        if hit is None or hit.expires <= time.monotonic():
            hit = await self._read_whole(org)
        if hit.pending:
            names = sorted(hit.pending)
            with self._hearing(org) as heard:
                found = await self._some(org, names)
            for name in names:
                hit.rows.pop(name, None)
            hit.rows.update(found)
            # A name heard during the read is pending again, even if a later read cleared
            # it meanwhile: the row this read put back may predate the change.
            hit.pending.difference_update(names)
            hit.pending.update(heard.names)
        return hit

    @contextlib.contextmanager
    def _hearing(self, org: str) -> Iterator[_Heard]:
        """What `heard` takes of `org` while the block reads."""
        heard = _Heard()
        self._reading.setdefault(org, []).append(heard)
        try:
            yield heard
        finally:
            self._reading[org].remove(heard)
            if not self._reading[org]:
                del self._reading[org]

    async def _read_whole(self, org: str) -> Snapshot[V]:
        began = time.monotonic()
        mark = grant_cache.mark(org, grant_cache.NAMESPACES)
        with self._hearing(org) as heard:
            rows = await self._whole(org)
        out = Snapshot(rows, began, mark, time.monotonic() + self._lifetime(), heard.names)
        if not heard.dropped:  # else a move since it began voids it for the next caller
            self._kept[org] = out
        return out


class ReadStamp(NamedTuple):
    """Taken just before a read of an org's registry rows (`NamedEntries.before_read`) and
    handed to `NamedEntries.put` with what the read found."""

    heard: int  # the org's notice count: a notice during the read voids what it read
    generation: int  # the cache's drop count: a drop here during the read voids it too
    started: float  # when the read began: the TTL of what it read counts from here


class NamedEntries[V]:
    """A cache of registry values keyed (org, namespace) that notices keep current: a
    notice drops the entry it names, and a move that names nothing every entry of the
    org. An entry holds the count of its org's whole drops when it was put, and the cache
    treats it as expired once that count moved (`TtlCache.is_voided`), so a whole drop
    visits no entry and the entries it voided leave like expired ones, not counted as
    evictions.
    `put` keeps nothing read while a notice of its org arrived, or while this process
    dropped an entry of the cache (`TtlCache.put`'s `generation`): the read may have begun
    before that change committed. Under ClickHouse-only no notice arrives: an entry lives
    its TTL unless this process drops it."""

    def __init__(self, cache: TtlCache[tuple[str, str], tuple[int, V]]) -> None:
        self._cache = cache
        self._heard: dict[str, int] = {}
        self._dropped: dict[str, int] = {}
        cache.is_voided = self._is_voided
        grant_cache.on_namespace(self._drop)

    def before_read(self, org: str) -> ReadStamp:
        """The stamp to take just before reading `org`'s rows and to hand to `put`."""
        return ReadStamp(self._heard.get(org, 0), self._cache.generation, time.monotonic())

    @overload
    def get(self, key: tuple[str, str]) -> V | None: ...
    @overload
    def get[D](self, key: tuple[str, str], default: D) -> V | D: ...
    def get(self, key: tuple[str, str], default: Any = None) -> Any:
        hit = self._cache.get(key)
        return default if hit is None else hit[1]

    def put(self, key: tuple[str, str], value: V, before: ReadStamp) -> None:
        """Keep `value` for the TTL from `before.started`, unless a notice of its org arrived
        or an entry was dropped here since `before` was taken."""
        org = key[0]
        if self._heard.get(org, 0) == before.heard:
            entry = (self._dropped.get(org, 0), value)
            self._cache.put(key, entry, started=before.started, generation=before.generation)

    def pop(self, key: tuple[str, str]) -> None:
        self._cache.pop(key)

    def clear(self) -> None:
        self._cache.clear()

    def __len__(self) -> int:
        return len(self._cache)

    def _is_voided(self, key: tuple[str, str], hit: tuple[int, V]) -> bool:
        return hit[0] != self._dropped.get(key[0], 0)

    def _drop(self, org: str, namespace: str | None) -> None:
        self._heard[org] = self._heard.get(org, 0) + 1
        if namespace is None:
            self._dropped[org] = self._dropped.get(org, 0) + 1
        else:
            self._cache.pop((org, namespace))
