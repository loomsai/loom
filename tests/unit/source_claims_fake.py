"""Source claims held in process memory, for unit tests of the knowledge write routes:
`FakeLeases.install(monkeypatch)` stands in for `leases.holding_all`, which every
`source_claims` take goes through, records each take, can hold names for another writer
(`busy`) or answer as a lease store that is down (`down`), and reads each source's head
under the claim from the test's own document reads (`documents.get_one`). A test world
that writes documents installs it where it is built; a module whose tests write without
one imports the autouse `claims` fixture (`from tests.unit.source_claims_fake import
claims as claims`)."""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import AsyncIterator, Coroutine, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.core import leases
from server.knowledge.store import documents as documents_repo


@dataclass(frozen=True)
class Take:
    names: list[str]
    settle_writes: bool
    wait_s: float
    jitter: bool


@dataclass
class FakeLeases:
    # Every take, in order.
    takes: list[Take] = field(default_factory=list)
    # The names this process holds now.
    held: set[str] = field(default_factory=set)
    # Names another writer holds: a take of any answers busy.
    busy: set[str] = field(default_factory=set)
    # The lease store does not answer.
    down: bool = False
    # How many releases ran.
    released: int = 0

    @classmethod
    def install(cls, monkeypatch: pytest.MonkeyPatch, *, heads: bool = True) -> FakeLeases:
        """Claims in memory, or the fake this test installed already, so a world and the
        `claims` fixture share one; with `heads`, each source's head under the claim is
        the row the test's `documents.get_one` answers, so a source no other write moved
        reads as it was read before the claim."""
        installed = getattr(leases.holding_all, "__self__", None)
        if isinstance(installed, cls):  # monkeypatch undoes it when the test ends
            return installed
        fake = cls()
        monkeypatch.setattr(leases, "holding_all", fake.holding_all)
        if heads:
            monkeypatch.setattr(documents_repo, "document_heads", heads_from_reads)
        return fake

    @asynccontextmanager
    async def holding_all(
        self,
        names: Sequence[str],
        *,
        ttl_s: float,
        wait_s: float = 0.0,
        settle_writes: bool = False,
        jitter: bool = False,
        **_: Any,
    ) -> AsyncIterator[bool]:
        ordered = sorted(set(names))
        self.takes.append(Take(ordered, settle_writes, wait_s, jitter))
        if self.down:
            raise leases.LeaseUnavailable("the lease store did not answer", operation=ordered[0])
        if self.busy.intersection(ordered):
            yield False
            return
        self.held.update(ordered)
        try:
            yield True
        finally:
            self.held.difference_update(ordered)
            self.released += 1

    def taken(self) -> list[list[str]]:
        """The names of each take, in order."""
        return [t.names for t in self.takes]


@pytest.fixture(autouse=True)
def claims(monkeypatch: pytest.MonkeyPatch) -> FakeLeases:
    """Source claims in memory for every test of the module that imports it: each
    document write takes its sources'."""
    return FakeLeases.install(monkeypatch)


async def heads_from_reads(
    org: str, namespace: str, source_uris: list[str], *, deleted: bool = False, **_: Any
) -> dict[str, documents_repo.DocumentHead]:
    """`documents.document_heads` as the test's `documents.get_one` answers each source
    (a stand-in row may carry no more than its version)."""
    heads = {}
    for uri in source_uris:
        row = await documents_repo.get_one(org, namespace, uri, include_superseded=True)
        gone = getattr(row, "superseded_at", None) is not None
        if row is not None and (deleted or not gone):
            heads[uri] = documents_repo.DocumentHead(
                row.version,
                getattr(row, "content_sha256", ""),
                getattr(row, "user_id", "-"),
                getattr(row, "revision", 0),
                gone,
            )
    return heads


async def from_another_request[T](write: Coroutine[Any, Any, T]) -> T:
    """`write` run as a separate request runs it, in a context of its own: no claim the
    calling task holds is its. A test's stand-in for a write that holds no claim (an
    older build's) landing in the middle of another."""
    return await asyncio.create_task(write, context=contextvars.Context())
