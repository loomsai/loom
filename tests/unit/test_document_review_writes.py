"""New text for a repository's own document is refused on every text write route: the
review (`document_rules.judge`) runs before the write embeds, from the row it read, and
again under its source's claim, from the head read there. `knowledge.add` and
`knowledge.upsert` answer 423 `mirrored_from_repository` and store nothing;
`knowledge.bulk_add` refuses only that entry. A `knowledge.bulk_delete` the review refuses
writes no governance record. An ingest job's review is in `test_knowledge_ingest.py`."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.domain.index.repo_documents import KIND_TAG
from server.core.errors import DocumentLockedError
from server.core.store import governance_outbox
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeBulkDeleteInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import document_gate
from server.knowledge.app import writes as kh
from server.settings import settings
from tests.unit.test_knowledge_write_claims import _Claimed

MIRRORED = "repo-doc:r1:docs/billing.md"  # the repository's own document
PLAIN = "repo-doc:r1:docs/plans.md"  # a writer's document the mirror takes over later
MIRROR_TAGS = [KIND_TAG, "repo:r1"]


def _write(op: str, uri: str, content: str) -> Any:
    body = {"org": "o", "namespace": "n", "source_uri": uri, "content": content, "title": "T"}
    if op == "add":
        return asyncio.run(kh.handle_knowledge_add(KnowledgeAddInput(**body)))
    return asyncio.run(kh.handle_knowledge_upsert(KnowledgeUpsertInput(**body)))


def _bulk(*entries: tuple[str, str]) -> Any:
    rows = [{"source_uri": uri, "content": content, "title": "T"} for uri, content in entries]
    body = KnowledgeBulkAddInput(org="o", namespace="n", entries=rows)
    return asyncio.run(kh.handle_knowledge_bulk_add(body))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Claimed:
    """MIRRORED as the repository's mirror wrote it, and PLAIN as a writer wrote it."""
    store = _Claimed(monkeypatch)
    mirror = KnowledgeUpsertInput(
        org="o", namespace="n", source_uri=MIRRORED, content="mirror text", tags=MIRROR_TAGS
    )
    asyncio.run(kh.handle_knowledge_upsert(mirror, review_route="internal:repo-documents"))
    _write("upsert", PLAIN, "plan text")
    return store


def _mirror_takes_over_while_embedding(store: _Claimed) -> None:
    """The mirror writes PLAIN as the repository's document once the next write has read
    it and while that write embeds."""
    embed_many = store.embedder.embed_many

    async def mirrored(texts: list[str]) -> list[list[float]]:
        held = store.documents[PLAIN]
        if KIND_TAG not in held.tags:
            store.documents[PLAIN] = held.model_copy(
                update={
                    "version": held.version + 100,
                    "revision": held.revision + 1,
                    "content": "mirror text",
                    "tags": MIRROR_TAGS,
                }
            )
        return await embed_many(texts)

    store.embedder.embed_many = mirrored  # type: ignore[method-assign]


def _stored(store: _Claimed) -> tuple[int, int, int]:
    return store.document_inserts, len(store.chunks), len(store.embedder.texts)


@pytest.mark.parametrize("op", ["add", "upsert"])
def test_a_text_write_to_a_repositorys_document_is_refused_before_it_embeds(
    store: _Claimed, op: str
) -> None:
    before = _stored(store)
    with pytest.raises(DocumentLockedError) as e:
        _write(op, MIRRORED, "writer text")
    assert (e.value.status_code, e.value.code) == (423, "LOCKED")
    assert (e.value.extra["reason"], e.value.extra["repo"], e.value.extra["repo_path"]) == (
        "mirrored_from_repository",
        "r1",
        "docs/billing.md",
    )
    assert _stored(store) == before
    assert store.documents[MIRRORED].content == "mirror text"


def test_a_head_the_mirror_took_while_the_write_embedded_refuses_it_under_the_claim(
    store: _Claimed,
) -> None:
    """Fails when `commit_text` stores over a head that became a repository's document
    after `prepare_text` judged the row it read."""
    _mirror_takes_over_while_embedding(store)
    inserts, chunks = store.document_inserts, len(store.chunks)
    with pytest.raises(DocumentLockedError):
        _write("upsert", PLAIN, "writer text")
    assert store.at_embed and (store.document_inserts, len(store.chunks)) == (inserts, chunks)
    assert store.documents[PLAIN].content == "mirror text"


def test_a_guarded_write_over_a_head_the_mirror_took_is_refused_not_settled(
    store: _Claimed,
) -> None:
    """Fails when the review under the claim comes after the settle: a guarded write
    whose revision the mirror's version replaced would answer `conflict`, and a resend of
    the revision it names would then be refused, where the review before the claim
    refuses whatever revision the write names."""
    _mirror_takes_over_while_embedding(store)
    body = KnowledgeUpsertInput(
        org="o", namespace="n", source_uri=PLAIN, content="writer text", expected_revision=1
    )
    with pytest.raises(DocumentLockedError):
        asyncio.run(kh.handle_knowledge_upsert(body))
    assert store.documents[PLAIN].content == "mirror text"


def test_bulk_add_refuses_only_the_repositorys_document(
    store: _Claimed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the refused entry stops the others, is embedded or stored, or is also
    judged by the regression suites."""
    admitted: list[str] = []
    admit = document_gate.admit

    async def recorded(org: str, ns: str, pairs: Any) -> Any:
        pairs = list(pairs)
        admitted.extend(uri for uri, _ in pairs)
        return await admit(org, ns, pairs)

    monkeypatch.setattr(document_gate, "admit", recorded)
    out = _bulk((MIRRORED, "writer text"), ("b", "b text"))
    refused, published = out.outcomes
    assert (refused.source_uri, refused.outcome, refused.revision, refused.written) == (
        MIRRORED,
        "refused",
        1,
        False,
    )
    assert refused.refused is not None
    assert (refused.refused.code, refused.refused.reason) == ("LOCKED", "mirrored_from_repository")
    assert (published.source_uri, published.outcome, published.revision) == ("b", "published", 1)
    assert [w.source_uri for w in out.written] == ["b"] and out.skipped_checks_required == []
    assert admitted == ["b"]
    assert not any("writer text" in t for t in store.embedder.texts)
    assert store.documents[MIRRORED].content == "mirror text"
    assert store.documents["b"].content == "b text"


def test_a_bulk_entry_whose_head_the_mirror_took_is_refused_under_the_claims(
    store: _Claimed,
) -> None:
    """Fails when an entry whose head became a repository's document while the batch
    embedded is stored, or its refusal stops the rest."""
    _mirror_takes_over_while_embedding(store)
    out = _bulk((PLAIN, "writer text"), ("b", "b text"))
    assert [(o.source_uri, o.outcome, o.revision) for o in out.outcomes] == [
        (PLAIN, "refused", 2),
        ("b", "published", 1),
    ]
    refusal = out.outcomes[0].refused
    assert refusal is not None and refusal.reason == "mirrored_from_repository"
    assert [w.source_uri for w in out.written] == ["b"]
    assert store.documents[PLAIN].content == "mirror text"
    assert "writer text" not in store.live_text(PLAIN)


def test_a_bulk_delete_the_review_refuses_writes_no_governance_record(
    store: _Claimed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a bulk delete records its removal before the review refused it whole:
    replaying the record would delete the documents the call kept."""
    monkeypatch.setattr(settings, "document_object_store", "s3")  # a journal store
    recorded: list[str] = []

    async def insert_ch(rows: list[dict[str, Any]], **_: Any) -> None:
        recorded.extend(r["kind"] for r in rows)

    async def refuse(*_a: Any, **_k: Any) -> None:
        raise DocumentLockedError("protected", reason="document_protected")

    async def allow(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(governance_outbox, "insert_ch", insert_ch)
    monkeypatch.setattr(kh.document_rules, "judge_all", refuse)
    body = KnowledgeBulkDeleteInput(org="o", namespace="n", source_uris=[PLAIN, "absent"])
    with pytest.raises(DocumentLockedError):
        asyncio.run(kh.handle_knowledge_bulk_delete(body))
    assert recorded == [] and store.documents[PLAIN].superseded_at is None
    monkeypatch.setattr(kh.document_rules, "judge_all", allow)
    asyncio.run(kh.handle_knowledge_bulk_delete(body))
    assert recorded == ["knowledge.bulk_delete"]
    assert store.documents[PLAIN].superseded_at is not None
