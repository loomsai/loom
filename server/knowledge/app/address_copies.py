"""The stored documents a pipeline that keeps one document a file compares with its
source: the documents of one address range, the pipeline's own documents under a
wider range outside the prefix it keeps, which of them no legal hold covers and no
erasure waits on, and the live documents at a file's addresses. Its caller is the code
plane's repository documents leg (`server.code.app.index.repo_documents`).

Every read is sequentially consistent: a replica behind the pipeline's own write would
answer that the address is free, and the pipeline would write the document again.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from server.core.ch import sequential_reads
from server.core.errors import HoldsUnreadableError
from server.knowledge.app import legal_holds
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.store import documents
from server.knowledge.store.documents import DocumentRow, StoredCopy

log = logging.getLogger(__name__)


async def page(org: str, namespace: str, prefix: str, after: str, limit: int) -> list[StoredCopy]:
    """One page of the live documents under `prefix`, whoever wrote them, in address
    order past `after` (`documents.copies_under`)."""
    with sequential_reads():
        return await documents.copies_under(org, namespace, prefix, after, limit)


async def outside(
    org: str, namespace: str, prefix: str, keep: str, actor: str, after: str, limit: int
) -> list[str]:
    """One page of the addresses of the live documents `actor` wrote under `prefix` and
    not under `keep` ('' keeps nothing), in address order past `after`
    (`documents.written_outside`)."""
    with sequential_reads():
        return await documents.written_outside(org, namespace, prefix, keep, actor, after, limit)


async def held(org: str, namespace: str, uri: str) -> DocumentRow | None:
    """The live document at `uri`, None when the address is free. Under the Postgres
    authority the source's head answers for a commit ClickHouse does not hold yet."""
    # not served: whether the address is held
    with sequential_reads():
        return await documents.get_one(org, namespace, uri)


async def held_at(org: str, namespace: str, uris: Sequence[str]) -> dict[str, DocumentRow]:
    """The live documents at `uris`, by address, in one statement; a free address has
    none. Under the Postgres authority a source's head answers for a commit ClickHouse
    does not hold yet."""
    # not served: whether each address is held, and the settings its document holds
    with sequential_reads():
        found = await documents.get_many_by_uris(org, namespace, list(uris))
    return {doc.source_uri: doc for doc in found}


async def unheld(org: str, namespace: str, uris: Sequence[str]) -> list[str]:
    """The ones of `uris` that no legal hold of the namespace covers and no erasure
    waits on, in their order (`legal_holds.held_documents`, `legal_holds.erasure_owed`:
    one read of the holds, one of the waiting erasures). An erasure waits on a document
    a hold covered when it ran, until the release leg has run it there, whether or not
    the hold is released. An empty list when either cannot be read: every document then
    counts as held."""
    try:
        kept = set(await legal_holds.held_documents(org, namespace, uris))
        kept |= await legal_holds.erasure_owed(org, [namespace], uris)
    except HoldsUnreadable:
        log.info("documents of %s/%s held: %s", org, namespace, HoldsUnreadableError.code)
        return []
    return [uri for uri in uris if uri not in kept]


async def owed(org: str, namespace: str, prefix: str, actor: str) -> bool:
    """Whether a commit `actor` wrote under `prefix`, a tombstone included, still waits
    on its publication to ClickHouse under the Postgres authority; never under the
    ClickHouse authority. A page read while one waits does not hold it."""
    return bool(await documents.copies_owed(org, namespace, prefix, actor, "", 1, tombstones=True))
