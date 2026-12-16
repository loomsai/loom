"""Document protection, in process against ClickHouse: a person protects a document over
HTTP; an agent's write, delete, bulk delete and restore of it, its rebuild of a page
built from other documents and a write whose `replaces` names it are refused before
anything is stored, while the person's own write keeps the protection; a namespace's
protected prefix refuses an agent's create under it, and the reads say what is
protected. On a single-user server a call without a token is the person from this
machine over HTTP and their agent over MCP, and every row records which."""

from __future__ import annotations

import sys
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.integration._resources import unique_org  # noqa: E402

pytestmark = pytest.mark.asyncio

ORG = unique_org("kprotect")
PERSON, AGENT = "it@example.com", "ci-bot"


@contextmanager
def acting(subject: str, namespace: str, *, http: bool = True) -> Iterator[None]:
    """In-process calls in this block act as `subject`'s writer token on `namespace`:
    a person's, or a service account's for AGENT; over HTTP unless `http` is off."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.observability import invocation
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject=subject,
            org=ORG,
            namespaces=(namespace,),
            roles=(Role.WRITER,),
            is_service_account=subject == AGENT,
        )
    )
    try:
        if http:
            with invocation.http_call({}, "knowledge.update_metadata"):
                yield
        else:
            yield
    finally:
        set_current_auth(before)


@contextmanager
def you(transport: str) -> Iterator[None]:
    """In-process calls in this block come without a token, as the transport binds them:
    over HTTP from this machine (`http`) or over MCP (`mcp`)."""
    from server.observability import invocation
    from tests.unit.single_user import from_peer

    if transport == "mcp":
        with invocation.mcp_call({}, {}, "knowledge.upsert"):
            yield
    else:
        with from_peer(), invocation.http_call({}, "knowledge.upsert"):
            yield


async def _fresh_namespace(monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh namespace on the store, whose fleet runs this build."""
    from server.core.ch import get_client
    from server.knowledge.app import document_rules

    await get_client().connect()

    async def fleet_at(_ch: Any, _migration: int) -> bool:
        return True

    monkeypatch.setattr(document_rules, "fleet_at", fleet_at)
    return f"protect-{uuid.uuid4().hex[:8]}"


@pytest.fixture
async def ns(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh namespace on a server that requires sign-in, whose fleet runs this build."""
    from server.settings import settings

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _s: True)
    return await _fresh_namespace(monkeypatch)


@pytest.fixture
async def local_ns(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh namespace on a single-user server only this machine reaches, whose fleet
    runs this build."""
    from tests.unit.single_user import serve

    serve(monkeypatch)
    return await _fresh_namespace(monkeypatch)


async def _write(ns: str, uri: str, text: str) -> Any:
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    return await handle_knowledge_upsert(
        KnowledgeUpsertInput(org=ORG, namespace=ns, source_uri=uri, content=text, title="Plan")
    )


async def _protect(ns: str, uri: str, protected: bool = True) -> Any:
    from server.knowledge.api.models_knowledge import KnowledgeUpdateMetadataInput
    from server.knowledge.app.writes import handle_knowledge_update_metadata

    return await handle_knowledge_update_metadata(
        KnowledgeUpdateMetadataInput(org=ORG, namespace=ns, source_uri=uri, protected=protected)
    )


async def _get(ns: str, uri: str) -> Any:
    from server.knowledge.api.models_knowledge import KnowledgeGetInput
    from server.knowledge.app.document_reads import handle_knowledge_get

    return await handle_knowledge_get(KnowledgeGetInput(org=ORG, namespace=ns, source_uri=uri))


async def _protected_doc(ns: str) -> str:
    uri = "policies/retention.md"
    with acting(PERSON, ns):
        await _write(ns, uri, "# Retention\n\nKeep invoices for ten years.\n")
        out = await _protect(ns, uri)
    assert (out.protected, out.protected_by) == (True, f"human:{PERSON}")
    return uri


async def test_an_agents_changes_of_a_protected_document_are_refused(ns: str) -> None:
    """AC 39: the agent's upsert, delete and bulk delete answer 423 with who protected
    the document, and the text and the live row stay as the person left them."""
    from server.core.errors import DocumentLockedError
    from server.knowledge.api.models_knowledge import (
        KnowledgeBulkDeleteInput,
        KnowledgeDeleteInput,
    )
    from server.knowledge.app.writes import handle_knowledge_bulk_delete, handle_knowledge_delete

    uri = await _protected_doc(ns)
    with acting(PERSON, ns):
        await _write(ns, "notes.md", "# Notes\n")
    with acting(AGENT, ns, http=False):
        with pytest.raises(DocumentLockedError) as upsert:
            await _write(ns, uri, "# Retention\n\nKeep nothing.\n")
        with pytest.raises(DocumentLockedError) as delete:
            await handle_knowledge_delete(
                KnowledgeDeleteInput(org=ORG, namespace=ns, source_uri=uri)
            )
        with pytest.raises(DocumentLockedError) as bulk:
            await handle_knowledge_bulk_delete(
                KnowledgeBulkDeleteInput(org=ORG, namespace=ns, source_uris=["notes.md", uri])
            )
    assert upsert.value.extra["reason"] == "document_protected"
    assert upsert.value.extra["protected_by"] == f"human:{PERSON}"
    assert upsert.value.extra["refused_action"] == "upsert"
    assert "only a person can change it" in upsert.value.message
    assert delete.value.extra["refused_action"] == "delete"
    assert bulk.value.extra["source_uris"] == [uri]
    with acting(PERSON, ns):
        got, notes = await _get(ns, uri), await _get(ns, "notes.md")
    assert "ten years" in (got.content or "") and notes.found
    assert (got.protected, got.protected_by, got.protected_prefix) == (
        True,
        f"human:{PERSON}",
        None,
    )


async def test_protection_holds_through_a_persons_write_and_a_delete(ns: str) -> None:
    """AC 46: the person's new text keeps the protection; after the person deletes the
    document, the agent cannot write at its address."""
    from server.core.errors import DocumentLockedError
    from server.knowledge.api.models_knowledge import KnowledgeDeleteInput
    from server.knowledge.app.writes import handle_knowledge_delete

    uri = await _protected_doc(ns)
    with acting(PERSON, ns):
        await _write(ns, uri, "# Retention\n\nKeep invoices for eleven years.\n")
        assert (await _get(ns, uri)).protected is True
        await handle_knowledge_delete(KnowledgeDeleteInput(org=ORG, namespace=ns, source_uri=uri))
    with acting(AGENT, ns, http=False), pytest.raises(DocumentLockedError) as refused:
        await _write(ns, uri, "# Retention\n\nAnything.\n")
    assert refused.value.extra["protected_by"] == f"human:{PERSON}"


async def test_protection_is_a_persons_act_over_http(ns: str) -> None:
    """AC 40: an agent's token, and a person's token over MCP, cannot set or remove it;
    the person who set it removes it."""
    from server.core.errors import AuthInsufficientError

    uri = await _protected_doc(ns)
    with acting(AGENT, ns), pytest.raises(AuthInsufficientError) as agent:
        await _protect(ns, uri, protected=False)
    with acting(PERSON, ns, http=False), pytest.raises(AuthInsufficientError) as mcp:
        await _protect(ns, uri, protected=False)
    assert agent.value.extra["reason"] == mcp.value.extra["reason"] == "person_only"
    with acting(PERSON, ns):
        out = await _protect(ns, uri, protected=False)
    assert (out.protected, out.protected_by) == (False, "")


async def test_a_prefix_refuses_an_agents_create_under_it(ns: str) -> None:
    """AC 47 and 48: a person's prefix covers a new address; the agent's create answers
    the prefix and its setter, an address outside it is written, and the reads say so."""
    from server.core.errors import DocumentLockedError
    from server.knowledge.app import document_rules

    with acting(PERSON, ns):
        change = await document_rules.rules_change(
            ORG, document_repo=None, document_auto_anchors=None, protected_prefixes=["policies/"]
        )
        assert change is not None
        rules = await document_rules.set_namespace_rules(
            ORG, ns, change, actor=document_rules.review_setter(), channel="http"
        )
    assert [p.prefix for p in rules.protected_prefixes] == ["policies/"]
    with acting(AGENT, ns, http=False):
        with pytest.raises(DocumentLockedError) as refused:
            await _write(ns, "policies/new.md", "# New\n")
        await _write(ns, "drafts/new.md", "# Draft\n")
    assert refused.value.extra["prefix"] == "policies/"
    assert refused.value.message.startswith("Not created: documents under policies/")
    with acting(PERSON, ns):
        await _write(ns, "policies/new.md", "# New\n")
        got = await _get(ns, "policies/new.md")
    assert (got.protected, got.protected_by, got.protected_prefix) == (True, "", "policies/")


_SOURCE = "notes/source.md"


def _page(uri: str, revision: int) -> dict[str, Any]:
    """A page's fields: the same text each time, built from the source at `revision`."""
    return {
        "source_uri": uri,
        "content": "# Summary\n\nInvoices are kept.\n",
        "title": "Plan",
        "derived_from": [{"source_uri": _SOURCE, "revision": revision}],
    }


async def test_an_agents_rebuild_of_a_page_protected_since_its_first_look_is_refused(
    ns: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rebuild stores no text but changes the page's sources, so the review judges it
    again inside the source's claim: a person who protects the page after the agent's
    write was first judged refuses the rebuild of a single write and of a bulk entry, and
    the page stays built from the first revision of its source, its source mark open."""
    from server.core.errors import DocumentLockedError
    from server.knowledge.api.models_knowledge import (
        KnowledgeBulkAddInput,
        KnowledgeUpsertInput,
        _KnowledgeBulkEntry,
    )
    from server.knowledge.app import writes

    page, entry = "summaries/page.md", "summaries/entry.md"
    with acting(PERSON, ns):
        await _write(ns, _SOURCE, "# Source\n\nKeep invoices for ten years.\n")
        for uri in (page, entry):
            await writes.handle_knowledge_upsert(
                KnowledgeUpsertInput(org=ORG, namespace=ns, **_page(uri, 1))
            )
        await _write(ns, _SOURCE, "# Source\n\nKeep invoices for eleven years.\n")

    def protect_after(
        uri: str, step: Callable[..., Awaitable[Any]]
    ) -> Callable[..., Awaitable[Any]]:
        async def step_then_protect(*args: Any, **kwargs: Any) -> Any:
            out = await step(*args, **kwargs)
            with acting(PERSON, ns):
                await _protect(ns, uri)
            return out

        return step_then_protect

    # Each step runs after the write's first judgement and before the source's claim.
    monkeypatch.setattr(writes, "prepare_text", protect_after(page, writes.prepare_text))
    monkeypatch.setattr(writes, "_embed_entries", protect_after(entry, writes._embed_entries))
    with acting(AGENT, ns, http=False):
        with pytest.raises(DocumentLockedError) as single:
            await writes.handle_knowledge_upsert(
                KnowledgeUpsertInput(org=ORG, namespace=ns, **_page(page, 2))
            )
        bulk = await writes.handle_knowledge_bulk_add(
            KnowledgeBulkAddInput(
                org=ORG, namespace=ns, entries=[_KnowledgeBulkEntry(**_page(entry, 2))]
            )
        )
    assert single.value.extra["refused_action"] == "upsert"
    (outcome,) = bulk.outcomes
    assert outcome.outcome == "refused" and outcome.refused is not None
    assert (outcome.refused.reason, outcome.refused.refused_action) == (
        "document_protected",
        "bulk_add",
    )
    assert bulk.sources_linked == 0
    with acting(PERSON, ns):
        for uri in (page, entry):
            got = await _get(ns, uri)
            assert got.protected is True
            assert [(s.state, s.revision) for s in got.derived_from or []] == [("revised", 1)]
            assert [m.cause for m in got.stale_sections or []] == ["source"]


async def test_an_agents_replaces_naming_a_protected_document_is_refused(
    ns: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FR-49: naming a document in `replaces` closes its marks and serves it as replaced,
    so an agent's upsert, bulk add entry and metadata edit naming a protected one answer
    423 `replaces` and link nothing, the entry naming the document as sent, while the bulk
    add's other entry is stored and can be replaced; a document protected after the
    write's first look refuses it inside the claim; the person's own write links it, and
    an agent's write that sends that page's `replaces` again keeps it replaced."""
    from server.core.errors import DocumentLockedError
    from server.knowledge.api.models_knowledge import (
        KnowledgeBulkAddInput,
        KnowledgeUpdateMetadataInput,
        KnowledgeUpsertInput,
        _KnowledgeBulkEntry,
    )
    from server.knowledge.app import writes

    uri, later = await _protected_doc(ns), "policies/later.md"
    with acting(PERSON, ns):
        await _write(ns, later, "# Later\n\nProtected after the agent's first look.\n")

    def doc(source_uri: str, *replaces: str) -> dict[str, Any]:
        return {"source_uri": source_uri, "content": "# New\n", "replaces": list(replaces)}

    with acting(AGENT, ns, http=False):
        with pytest.raises(DocumentLockedError) as upsert:
            await writes.handle_knowledge_upsert(
                KnowledgeUpsertInput(org=ORG, namespace=ns, **doc("notes/new.md", uri))
            )
        bulk = await writes.handle_knowledge_bulk_add(
            KnowledgeBulkAddInput(
                org=ORG,
                namespace=ns,
                entries=[
                    _KnowledgeBulkEntry(**doc("notes/one.md", uri)),
                    _KnowledgeBulkEntry(**doc("notes/two.md")),
                ],
            )
        )
        await _write(ns, "notes/edit.md", "# Edit\n")
        with pytest.raises(DocumentLockedError) as edit:
            await writes.handle_knowledge_update_metadata(
                KnowledgeUpdateMetadataInput(
                    org=ORG, namespace=ns, source_uri="notes/edit.md", replaces=[uri]
                )
            )
        free = await writes.handle_knowledge_update_metadata(
            KnowledgeUpdateMetadataInput(
                org=ORG, namespace=ns, source_uri="notes/edit.md", replaces=["notes/two.md"]
            )
        )
    assert free.updated
    assert upsert.value.extra["refused_action"] == edit.value.extra["refused_action"] == "replaces"
    assert upsert.value.extra["protected_by"] == f"human:{PERSON}"
    assert upsert.value.message.startswith(f"knowledge.upsert refused: {uri} is protected by")
    refused, stored = bulk.outcomes
    assert (stored.outcome, stored.refused) == ("published", None)
    assert refused.outcome == "refused" and refused.refused is not None
    said = refused.refused
    assert (said.code, said.reason, said.refused_action, said.declared) == (
        "LOCKED",
        "document_protected",
        "replaces",
        uri,
    )
    assert bulk.replaces_linked == 0

    async def protect_then_prepare(*args: Any, **kwargs: Any) -> Any:
        out = await prepare(*args, **kwargs)  # after the write's first judgement
        with acting(PERSON, ns):
            await _protect(ns, later)
        return out

    prepare = writes.prepare_text
    monkeypatch.setattr(writes, "prepare_text", protect_then_prepare)
    with acting(AGENT, ns, http=False), pytest.raises(DocumentLockedError) as claimed:
        await writes.handle_knowledge_upsert(
            KnowledgeUpsertInput(org=ORG, namespace=ns, **doc("notes/later.md", later))
        )
    monkeypatch.setattr(writes, "prepare_text", prepare)
    assert claimed.value.extra["refused_action"] == "replaces"
    with acting(PERSON, ns):
        for refused in ("notes/new.md", "notes/one.md", "notes/later.md"):
            assert not (await _get(ns, refused)).found
        assert (await _get(ns, uri)).replaced_by is None
        out = await writes.handle_knowledge_upsert(
            KnowledgeUpsertInput(org=ORG, namespace=ns, **doc("notes/new.md", uri))
        )
        assert out.outcome == "published"
        assert (await _get(ns, uri)).replaced_by is not None
    # The page replaces it already: its stored list sent again closes none of its marks.
    again = {**doc("notes/new.md", uri), "content": "# Newer\n"}
    with acting(AGENT, ns, http=False):
        out = await writes.handle_knowledge_upsert(
            KnowledgeUpsertInput(org=ORG, namespace=ns, **again)
        )
        assert out.outcome == "published"
        edited = await writes.handle_knowledge_update_metadata(
            KnowledgeUpdateMetadataInput(
                org=ORG, namespace=ns, source_uri="notes/new.md", title="Kept", replaces=[uri]
            )
        )
        assert edited.updated
    with acting(PERSON, ns):
        assert (await _get(ns, uri)).replaced_by is not None


async def _upload(ns: str, name: str, data: bytes) -> str:
    """`POST /v1/knowledge.upload` from this machine without a token; the upload's id."""
    import httpx
    from fastapi import FastAPI

    from server.knowledge.app import upload_routes

    app = FastAPI()
    upload_routes.attach(app)
    loopback = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(transport=loopback, base_url="http://test") as c:
        r = await c.post(
            "/v1/knowledge.upload",
            params={"org": ORG, "namespace": ns, "filename": name},
            content=data,
        )
    assert r.status_code == 201, r.text
    return str(r.json()["upload_id"])


@pytest.mark.usefixtures("reference_extractor")
async def test_single_user_tokenless_writes_stamp_the_acting_actor(local_ns: str) -> None:
    """D-43 and AC 47 on a single-user server: from this machine over HTTP the user is the
    person (`human:you`), so their upload and the ingest naming it agree and the
    document the job publishes is theirs, and they protect a document; over MCP the call
    is their agent (`process:you`), whose write is stamped so and refused on that
    document while the person's passes and keeps the protection."""
    from server.core.errors import DocumentLockedError
    from server.knowledge.api.models_knowledge import KnowledgeIngestInput
    from server.knowledge.app import ingest_run
    from server.knowledge.app.ingest import handle_knowledge_ingest
    from server.knowledge.store import documents as documents_repo
    from server.knowledge.store import ingestions

    ns, person, agent = local_ns, "human:you", "process:you"
    upload_id = await _upload(ns, "plan.md", b"# Plan\n\nKeep raw events for 30 days.\n")
    with you("http"):
        job = await handle_knowledge_ingest(
            KnowledgeIngestInput(org=ORG, namespace=ns, upload_id=upload_id, source_uri="plan.md")
        )
    queued = await ingestions.get_ingestion(ORG, ns, job.ingestion_id)
    assert queued is not None
    assert await ingest_run.take_and_run(queued) == "ready"
    upload = await ingestions.get_upload(ORG, ns, upload_id)
    published = await documents_repo.get_one(ORG, ns, "plan.md")
    assert upload is not None and published is not None
    assert (upload["actor"], queued["actor"], published.actor) == (person, person, person)

    with you("mcp"):
        await _write(ns, "notes.md", "# Notes\n")
    assert (await documents_repo.get_one(ORG, ns, "notes.md")).actor == agent  # type: ignore[union-attr]
    with you("http"):
        out = await _protect(ns, "notes.md")
    assert (out.protected, out.protected_by) == (True, person)
    with you("mcp"), pytest.raises(DocumentLockedError) as refused:
        await _write(ns, "notes.md", "# Notes\n\nAn agent's line.\n")
    assert refused.value.extra["protected_by"] == person
    with you("http"):
        await _write(ns, "notes.md", "# Notes\n\nThe person's line.\n")
        got = await _get(ns, "notes.md")
    stored = await documents_repo.get_one(ORG, ns, "notes.md")
    assert stored is not None and "person's line" in stored.content
    assert (stored.actor, got.protected, got.protected_by) == (person, True, person)
