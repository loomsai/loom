"""A mirrored copy of one source document, installed as a source's sync leaves it: an
active mirrored source of the namespace, its mirror with a current listing, and the
copy's row and chunk in the mirror under an access list. `document` writes one row and
its chunk, which is also how a test stores an ordinary document beside the copy. The
caller holds a connected `get_client()`."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

# The stamp the copy's row and chunk are written at: older than any time a test asks for.
_VERSION = 10


@dataclass
class MirroredCopy:
    """The copy: `public_uri` is the address a reader of `namespace` names, `uri` the
    address it is stored at in `mirror`."""

    org: str
    namespace: str
    mirror: str
    source: str
    content: str
    public_uri: str = "gdrive:mirrored-copy"
    row: dict[str, Any] = field(default_factory=dict)

    @property
    def uri(self) -> str:
        return f"{self.public_uri}#{self.source}"


async def document(
    org: str,
    namespace: str,
    uri: str,
    content: str,
    *,
    title: str,
    embed: str = "",
    access_json: str = "",
    tags: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Write a document's row and its one chunk, published, and answer the row. The
    chunk is embedded as `embed`, or as its own text, so a search for that text finds it."""
    from server.core import pg
    from server.core.ch import get_client
    from server.embedding import get_embedder
    from server.knowledge.store import pg_documents

    embedder = get_embedder()
    assert embedder.model_name.startswith("fake-"), "This fixture uses only fake embeddings"
    row = {
        "org": org,
        "namespace": namespace,
        "source_uri": uri,
        "doc_id": str(uuid4()),
        "content": content,
        "title": title,
        "metadata": "{}",
        "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "tags": list(tags),
        "version": _VERSION,
        "revision": 0,
        "superseded_at": None,
        "ingested_at": datetime.now(UTC).replace(microsecond=0),
        "access_json": access_json,
    }
    ch = get_client()
    vector = await embedder.embed(embed or content)
    await ch.insert("loom.documents", [row])
    await ch.insert(
        "loom.chunks",
        [
            {
                "org": org,
                "namespace": namespace,
                "source_uri": uri,
                "chunk_idx": 0,
                "content": content,
                "doc_version": _VERSION,
                "chunk_metadata": json.dumps({"revision": 0}),
                "embedding_model": embedder.model_name,
                "embedding_dim": len(vector),
                "embedding": vector,
                "tags": list(tags),
            }
        ],
    )
    if pg.enabled():
        await pg_documents.commit([row], over={}, targets={uri: 1}, chunked={uri})
    return row


async def install(
    org: str, namespace: str, content: str, access: Any, *, embed: str = ""
) -> MirroredCopy:
    """Register the source and its mirror and write the copy under `access`, embedded
    as `embed`, or as its own text."""
    from server.core.naming import new_mirror_name
    from server.knowledge.domain.access_list import to_json
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import mirrors, sources

    copy = MirroredCopy(org, namespace, new_mirror_name(), str(uuid4()), content)
    now = datetime.now(UTC).replace(microsecond=0)
    await sources.insert_source(
        KnowledgeSource(
            org=org,
            namespace=namespace,
            name="mirrored",
            kind="gdrive",
            source_id=copy.source,
            created_at=now,
            items=[{"type": "file", "id": "synthetic-file"}],
            access="mirrored",
            active=True,
        )
    )
    await mirrors.add_mirror(org, namespace, copy.mirror)
    await mirrors.record_listing(org, copy.mirror, copy.source, "mirrored", now)
    copy.row = await document(
        org,
        copy.mirror,
        copy.uri,
        content,
        title="Mirrored copy",
        embed=embed,
        access_json=to_json(access),
        tags=("source-id:" + copy.source,),
    )
    return copy


async def set_access(copy: MirroredCopy, access: Any) -> None:
    """Write the copy's row again under `access`, as a sync that read a changed list."""
    from server.core import pg
    from server.core.ch import get_client
    from server.knowledge.domain.access_list import to_json
    from server.knowledge.store import pg_documents

    before = copy.row
    copy.row = {**before, "version": before["version"] + 1, "access_json": to_json(access)}
    if pg.enabled():
        await pg_documents.commit(
            [copy.row], over={copy.uri: before["version"]}, targets={copy.uri: 1}
        )
    else:
        await get_client().insert("loom.documents", [copy.row])
