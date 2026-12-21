"""Archive import rows seeded as their writers write them: a job row and a decision row
through `server.knowledge.store.archive_imports`, a document an import wrote, the sync
worker's copy under a source's tag carrying the job in `source_import_job`, and a chat
source to import into. The caller of a `seed_*` holds a connected `get_client()`.
`upload_part` sends one part of an export through `knowledge.upload`."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx

from server.knowledge.domain.sources import SYNC_WORKER_ACTOR

SOURCE_ID = "11111111-2222-4333-8444-555555555555"
# The stamp a seeded document row is written at.
_VERSION = 10


async def seed_job(
    org: str,
    ns: str,
    source: str,
    *,
    state: str,
    parts: Sequence[str] = (),
    changed_at: datetime,
    expires_at: datetime | None = None,
    job_id: str = "",
    checkpoint: str = "{}",
) -> str:
    """Write a job row last changed at `changed_at`, holding `parts`; its job id, a new
    one unless `job_id` names it."""
    from server.knowledge.domain.archive_jobs import JobRow, new_job_id
    from server.knowledge.store import archive_imports

    job_id = job_id or new_job_id()
    await archive_imports.insert_job(
        JobRow(
            org=org,
            namespace=ns,
            source_name=source,
            source_id=SOURCE_ID,
            job_id=job_id,
            state=state,
            created_at=changed_at,
            changed_at=changed_at,
            part_sha256=tuple(parts),
            expires_at=expires_at,
            checkpoint=checkpoint,
        )
    )
    return job_id


async def seed_decision(
    org: str,
    ns: str,
    source: str,
    job_id: str,
    kind: str,
    *,
    by: str,
    created_at: datetime,
    reason: str = "",
) -> None:
    """Write a decision of `kind` on the job, made by the principal `by`."""
    from server.knowledge.domain.archive_jobs import DecisionRow
    from server.knowledge.store import archive_imports

    await archive_imports.insert_decision(
        DecisionRow(
            org=org,
            namespace=ns,
            source_name=source,
            source_id=SOURCE_ID,
            job_id=job_id,
            row_kind=kind,
            decided_by=by,
            created_at=created_at,
            reason=reason,
        )
    )


def imported_document(
    org: str,
    ns: str,
    tag: str,
    uri: str,
    job_id: str,
    *,
    actor: str = SYNC_WORKER_ACTOR,
    revision: int = 1,
    version: int = _VERSION,
    superseded_at: datetime | None = None,
) -> dict[str, Any]:
    """A document row at `uri` as an archive import's write leaves it, by `actor`."""
    content = f"archived thread at {uri}"
    return {
        "org": org,
        "namespace": ns,
        "source_uri": uri,
        "doc_id": str(uuid4()),
        "content": content,
        "title": "thread",
        "metadata": json.dumps({"source_import_job": job_id}),
        "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "tags": [tag],
        "actor": actor,
        "version": version,
        "revision": revision,
        "superseded_at": superseded_at,
        "ingested_at": datetime.now(UTC).replace(microsecond=0),
    }


async def seed_imported_document(
    org: str, ns: str, tag: str, uri: str, job_id: str, **over: Any
) -> dict[str, Any]:
    """Write `imported_document(...)`; the row."""
    from server.core.ch import get_client

    row = imported_document(org, ns, tag, uri, job_id, **over)
    await get_client().insert("loom.documents", [row])
    return row


async def seed_chat_source(org: str, ns: str, name: str) -> str:
    """Register a chat source as `knowledge.source.add` stores one; its source id."""
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources as sources_store

    src = KnowledgeSource(
        org=org,
        namespace=ns,
        name=name,
        kind="slack",
        source_id=str(uuid4()),
        config={"team_id": "T0123ABCD", "backfill_days": 30},
        items=[{"type": "channel", "id": "C0123ABCD", "read_from": "2026-12-01T00:00:00Z"}],
    )
    await sources_store.insert_source(src)
    return src.source_id


def upload_part(base: str, token: str, org: str, ns: str, data: bytes) -> str:
    """Upload `data` as one part of an export with `token`; its upload id."""
    r = httpx.post(
        f"{base}/v1/knowledge.upload",
        params={
            "org": org,
            "namespace": ns,
            "filename": "export.zip",
            "sha256": hashlib.sha256(data).hexdigest(),
        },
        content=data,
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )
    assert r.status_code == 201, r.text[:300]
    return str(r.json()["upload_id"])
