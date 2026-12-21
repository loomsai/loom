"""The claim on a knowledge source: one writer of a source's document rows at a time,
across every Loom process.

Every route that writes `loom.documents` rows of a source (text writes, metadata edits,
deletes, ingests, restores, moves, dataset approvals, source rewrites) holds
`knowledge-source:{org}:{namespace}:{source_uri}` from its re-read of the source's head to
the end of its inserts, and decides from that re-read alone. So no write of the source
lands between another's read and its insert, whoever wrote it, and a revision number is
taken once under either storage authority. Embedding and uploads run before the claim.
A claim is not re-entrant: a task that asks again for one it holds, or one the task that
started it holds, is a programming error (`ClaimNested`)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from server.core import leases
from server.core.errors import OverloadedError
from server.erasure.domain.scopes import ERASED, PERSON_COLUMNS
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from server.observability.otel import traced

# The claim's key TTL: the block it covers gets 24 s of it, each statement 9 s.
SOURCE_CLAIM_S = 60.0  # not a setting: bounds one publish's few statements
# How long a request waits for another writer's claim before it answers `source_busy`.
SOURCE_WAIT_S = 10.0  # not a setting: the wire contract states the wait
BUSY_RETRY_AFTER_S = 2  # not a setting: the `retry_after_s` the wire contract states
# The first pause between attempts on a busy claim, growing by half up to the cap; each
# pause is jittered, so writers that started together do not poll in step.
_POLL_S = 0.02  # not a setting: paces the polls inside SOURCE_WAIT_S
_POLL_MAX_S = 0.25  # not a setting: paces the polls inside SOURCE_WAIT_S
# Keys per lease-table insert when one write claims many sources.
_WAVE_MAX = 100  # not a setting: a bound on one statement's size


def claim_name(org: str, namespace: str, source_uri: str) -> str:
    """The key every build takes for the source."""
    return f"knowledge-source:{org}:{namespace}:{source_uri}"


class ClaimNested(RuntimeError):
    """A task asked for a source claim it (or the task that started it) already holds:
    waiting would wait for itself. Fix the caller: release the claim before calling a
    route that takes it."""


@dataclass(eq=False)
class _Hold:
    names: frozenset[str]
    active: bool = True


# The claims the current task holds; a child task starts with a copy.
_held: ContextVar[tuple[_Hold, ...]] = ContextVar("knowledge_source_claims", default=())


@asynccontextmanager
async def _holding(names: frozenset[str], wait_s: float) -> AsyncIterator[bool]:
    if nested := names & _active_names():
        raise ClaimNested(f"source claim taken twice: {min(nested)}")
    claim = leases.holding_all(
        sorted(names),
        ttl_s=SOURCE_CLAIM_S,
        wait_s=wait_s,
        settle_writes=True,
        poll_s=_POLL_S,
        poll_max_s=_POLL_MAX_S,
        jitter=True,
        wave_max=_WAVE_MAX,
    )
    with traced("knowledge.source_claim", sources=len(names)):
        async with claim as held:
            if not held:
                yield False
                return
            hold = _Hold(names)
            token = _held.set((*_held.get(), hold))
            try:
                yield True
            finally:
                hold.active = False  # a child task that outlives the block sees it released
                _held.reset(token)


def claim_source(
    org: str, namespace: str, source_uri: str, *, wait_s: float = SOURCE_WAIT_S
) -> AbstractAsyncContextManager[bool]:
    """The source's claim: `async with` it yields whether it is held, waiting up to
    `wait_s` for another holder. LeaseUnavailable when the store cannot answer (nothing
    is written then), ClaimExpired when the block outlasts its share of the claim,
    ClaimNested on a nested take."""
    return _holding(frozenset({claim_name(org, namespace, source_uri)}), wait_s)


def claim_sources(
    org: str, namespace: str, source_uris: Sequence[str], *, wait_s: float = SOURCE_WAIT_S
) -> AbstractAsyncContextManager[bool]:
    """The claims of every source of `source_uris` (sorted, each once) as one hold, or
    none: yields whether all are held, taken in waves of 100 keys. Empty: True."""
    return _holding(frozenset(claim_name(org, namespace, u) for u in source_uris), wait_s)


def claim_keys(
    org: str, keys: Sequence[tuple[str, str]], *, wait_s: float = SOURCE_WAIT_S
) -> AbstractAsyncContextManager[bool]:
    """`claim_sources` for documents of any namespaces of the org: `keys` are
    (namespace, source_uri), taken sorted as one hold."""
    return _holding(frozenset(claim_name(org, ns, u) for ns, u in keys), wait_s)


def _busy(what: str) -> OverloadedError:
    return OverloadedError(
        f"another write of {what} holds it; nothing was written. Retry in {BUSY_RETRY_AFTER_S} s.",
        retry_after_s=BUSY_RETRY_AFTER_S,
        reason="source_busy",
    )


@asynccontextmanager
async def holding_source(
    org: str, namespace: str, source_uri: str, *, wait_s: float = SOURCE_WAIT_S
) -> AsyncIterator[None]:
    """`claim_source`, raising 503 OVERLOADED (`reason: "source_busy"`, `retry_after_s`
    2) when another holder keeps it past `wait_s`; nothing is written then."""
    async with claim_source(org, namespace, source_uri, wait_s=wait_s) as held:
        if not held:
            raise _busy(source_uri)
        yield


@asynccontextmanager
async def holding_sources(
    org: str, namespace: str, source_uris: Sequence[str], *, wait_s: float = SOURCE_WAIT_S
) -> AsyncIterator[None]:
    """`claim_sources`, raising as `holding_source` does."""
    async with claim_sources(org, namespace, source_uris, wait_s=wait_s) as held:
        if not held:
            raise _busy(f"{len(set(source_uris))} documents")
        yield


@asynccontextmanager
async def claim_or_held(
    org: str, namespace: str, source_uri: str, *, wait_s: float = 0
) -> AsyncIterator[bool]:
    """For a side effect of a write on a document: True without a lease when a claim this
    task holds (or the task that started it) covers the document, else `claim_source`.
    A route never calls it, so a route that nests a take still raises ClaimNested."""
    if claim_name(org, namespace, source_uri) in _active_names():
        yield True
        return
    async with claim_source(org, namespace, source_uri, wait_s=wait_s) as held:
        yield held


def held_keys(org: str, keys: Collection[tuple[str, str]]) -> frozenset[tuple[str, str]]:
    """The (namespace, source_uri) of `keys` whose claim a hold of this task (or the
    task that started it) covers. No I/O."""
    names = _active_names()
    return frozenset(k for k in keys if claim_name(org, *k) in names)


def _active_names() -> set[str]:
    return {name for hold in _held.get() if hold.active for name in hold.names}


@dataclass(frozen=True)
class Heads:
    # Each source's newest row, a deleted one included; None for a source with no row.
    rows: dict[str, DocumentRow | None]
    # The sources whose newest row is at another version than the one the write read
    # before its claim. An erasure's rewrite of a name in place moves none.
    moved: frozenset[str]


def _names_person(row: DocumentRow | None) -> bool:
    """Whether a column of `row` names a person (`PERSON_COLUMNS`): a user erasure writes
    ERASED over such a name in place, so the row's version does not say it is as read."""
    return row is not None and any(getattr(row, c) not in ("", ERASED) for c in PERSON_COLUMNS)


async def heads_under_claim(
    org: str, namespace: str, read: Mapping[str, DocumentRow | None]
) -> Heads:
    """Each source's head, read under its claim as an own write (`own_write` of
    `documents.get_many_by_uris`), for a write that read `read` before the claim
    (source_uri -> the row it read, None for none): one narrow read of every source's
    version, without its text, and the whole row read again only for the sources whose
    version differs and for those whose row as read names a person (`_names_person`),
    so the write stores the names the source holds now. Any other source answers the row
    the caller read. A source read whole is moved when its version is not the one read."""
    # not served: a write's prior row; the write serves no text
    uris = list(read)
    versions = await documents_repo.document_heads(
        org, namespace, uris, deleted=True, own_write=True
    )
    whole = [
        u
        for u in uris
        if (versions[u].version if u in versions else 0) != documents_repo.version_of(read[u])
        or _names_person(read[u])
    ]
    fresh = await documents_repo.get_many_by_uris(
        org, namespace, whole, include_superseded=True, own_write=True
    )
    again = {d.source_uri: d for d in fresh}
    rows = {u: again.get(u) if u in whole else read[u] for u in uris}
    version_of = documents_repo.version_of
    return Heads(
        rows=rows,
        moved=frozenset(u for u in whole if version_of(rows[u]) != version_of(read[u])),
    )
