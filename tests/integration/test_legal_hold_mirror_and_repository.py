"""A legal hold on a mirrored source and on a repository's document set, against a
running server, under either memory authority: `knowledge.legal_hold.place` stores both
kinds, the mirrored target answers `mirrored: true` with no count, the repository target
counts its document set and nothing that only carries the repository's tag, the hold
keeps the mirror's copy from a delete there, the repository leg's kept retirement is
recorded and counted on the hold, and a reader of the namespace learns nothing of the
hold.

The mirrored source, its mirror and its copy are installed as a sync leaves them
(`_mirrored_copy`); the repository's documents are written in this process as the code
ingest pass writes them, and its retirement runs in this process. Skips without
LOOM_CH_HOST.
"""

from __future__ import annotations

import uuid
from functools import partial
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.code.app.index import repo_documents as documents_leg
from server.code.app.index.pass_budget import CodeIngestResult
from server.code.domain.index.repo_documents import KIND_TAG, address
from server.core.errors import LegalHoldError
from server.knowledge.api.models_knowledge import KnowledgeDeleteInput, KnowledgeUpsertInput
from server.knowledge.app import document_removals, legal_holds, writes
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR
from server.memory.domain.provenance import pipeline_actor
from tests.integration import _mirrored_copy
from tests.integration._in_process import run
from tests.integration._resources import unique_org

RID = "0a1b2c3d4e"


class _Api:
    """Calls to the server under test with one token."""

    def __init__(self, url: str, token: str, org: str, ns: str) -> None:
        self.url, self.org, self.ns = url, org, ns
        self.headers = {"Authorization": f"Bearer {token}"}

    def call(self, op: str, **body: Any) -> httpx.Response:
        sent = {"org": self.org, "namespace": self.ns, **body}
        return httpx.post(f"{self.url}/v1/{op}", json=sent, headers=self.headers, timeout=60.0)

    def ok(self, op: str, **body: Any) -> dict[str, Any]:
        r = self.call(op, **body)
        assert r.status_code == 200, r.text[:400]
        return r.json()


async def _repository_document(org: str, ns: str, path: str) -> str:
    """A file's document as the code ingest pass writes it; its address."""
    uri = address(RID, path)
    with pipeline_actor(REPO_DOCUMENTS_ACTOR):
        out = await writes.handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=org,
                namespace=ns,
                source_uri=uri,
                content=f"# {path}\n\nHow the team ships.\n",
                title=path,
                tags=[KIND_TAG, f"repo:{RID}"],
                source_class="imported",
            ),
            duplicate_hints=False,
            review_route="internal:repo-documents",
        )
    assert out.written, out
    return uri


async def _setup(org: str, ns: str) -> tuple[_mirrored_copy.MirroredCopy, list[str]]:
    # The sync tags a mirrored copy with its source's name too.
    copy = await _mirrored_copy.install(
        org,
        ns,
        "Quarterly plan, as the folder holds it.",
        AccessList(owner="owner@example.com"),
        tags=("source:mirrored",),
    )
    docs = [await _repository_document(org, ns, p) for p in ("README.md", "docs/a.md")]
    linked = await _mirrored_copy.document(
        org, ns, "doc://links-the-repository", "Links it.", title="L", tags=(f"repo:{RID}",)
    )
    assert linked["source_uri"]
    return copy, docs


def test_a_hold_keeps_mirrored_copies_and_a_repositorys_documents(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org, tag = unique_org("lhmirror"), uuid.uuid4().hex[:6]
    ns = f"lhm-{tag}"
    admin = _Api(
        control_plane_url,
        mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ana@acme.com"),
        org,
        ns,
    )
    copy, (readme, doc_a) = run(lambda: _setup(org, ns))

    placed = admin.ok(
        "knowledge.legal_hold.place",
        reason="Matter 2026-14",
        targets=[
            {"kind": "source", "value": "mirrored"},
            {"kind": "repository", "value": f"repo:{RID}"},
        ],
    )
    hold = placed["hold"]
    assert placed["placed"] is True and hold["hold_id"] == "H-1"
    assert [(t["kind"], t["value"]) for t in hold["targets"]] == [
        ("source", "mirrored"),
        ("repository", RID),
    ]
    coverage = {c["target"]: (c["documents"], c["mirrored"]) for c in hold["coverage"]}
    assert coverage == {"source:mirrored": (0, True), f"repository:{RID}": (2, False)}
    assert hold["documents"] == 2  # the mirror's copy is kept, not counted

    # A repository named nowhere in the namespace is refused.
    unknown = admin.call(
        "knowledge.legal_hold.place",
        reason="Matter 2026-14",
        targets=[{"kind": "repository", "value": "repo:9999999999"}],
        dry_run=True,
    )
    assert unknown.status_code == 422 and unknown.json()["detail"]["reason"] == "unknown_repository"

    # The mirror's copy: a delete there is refused, naming no hold.
    async def delete_copy() -> Any:
        with pytest.raises(LegalHoldError) as e:
            await writes.handle_knowledge_delete(
                KnowledgeDeleteInput(org=org, namespace=copy.mirror, source_uri=copy.uri)
            )
        return e.value

    refused = run(delete_copy)
    assert refused.extra["held"] == [copy.uri] and "hold_ids" not in refused.extra
    assert run(lambda: legal_holds.held_set(org, copy.mirror)).sources == {"mirrored": (1,)}

    # The repository leg's retirement of a held document is kept and recorded, once over
    # two comparisons.
    cfg = SimpleNamespace(org=org, namespace=ns)
    for _ in range(2):
        keeps = documents_leg._Keeps(CodeIngestResult())
        assert run(partial(documents_leg._retire, cfg, ns, doc_a, keeps)) is False
        run(partial(keeps.record, cfg))
        assert keeps.result.repo_documents_deferred == 1 and not keeps.unread
    (record,) = run(lambda: document_removals.removals_where(org, ns, state="deferred", limit=10))
    assert (record.source_uri, record.cause, record.source_name, record.hold_ids) == (
        doc_a,
        "store_retired",
        f"repo:{RID}",
        (1,),
    )
    assert record.change_id == "retirement_queue"
    got = admin.ok("knowledge.legal_hold.get", hold_id="H-1", documents=True)
    assert got["hold"]["deferred_deletions"] == {"store_retired": 1}
    assert sorted(d["source_uri"] for d in got["documents"]) == sorted([readme, doc_a])

    # A reader of the namespace learns nothing of the hold.
    viewer = _Api(
        control_plane_url,
        mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic@acme.com"),
        org,
        ns,
    )
    doc = viewer.ok("knowledge.get", source_uri=doc_a)
    assert doc["found"] and "on_hold" not in doc and "hold_ids" not in doc
    assert viewer.call("knowledge.legal_hold.get", hold_id="H-1").status_code == 403
