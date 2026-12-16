"""The stored documents of one address range, as a pipeline that keeps one document a
file compares them with its source: the code plane's repository documents leg
(`server.code.app.index.repo_documents`).

Every read is sequentially consistent: a replica behind the pipeline's own write would
answer that the address is free, and the pipeline would write the document again.
"""

from __future__ import annotations

from server.core.ch import sequential_reads
from server.knowledge.store import documents
from server.knowledge.store.documents import DocumentRow, StoredCopy


async def page(org: str, namespace: str, prefix: str, after: str, limit: int) -> list[StoredCopy]:
    """One page of the live documents under `prefix`, whoever wrote them, in address
    order past `after` (`documents.copies_under`)."""
    with sequential_reads():
        return await documents.copies_under(org, namespace, prefix, after, limit)


async def held(org: str, namespace: str, uri: str) -> DocumentRow | None:
    """The live document at `uri`, None when the address is free. Under the Postgres
    authority the source's head answers for a commit ClickHouse does not hold yet."""
    # not served: whether the address is held
    with sequential_reads():
        return await documents.get_one(org, namespace, uri)


async def owed(org: str, namespace: str, prefix: str, actor: str) -> bool:
    """Whether a commit `actor` wrote under `prefix`, a tombstone included, still waits
    on its publication to ClickHouse under the Postgres authority; never under the
    ClickHouse authority. A page read while one waits does not hold it."""
    return bool(await documents.copies_owed(org, namespace, prefix, actor, "", 1, tombstones=True))
