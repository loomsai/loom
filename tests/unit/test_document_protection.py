"""Who sets and removes a document's protection, what it writes
(`protection.protection_fields`, `knowledge.update_metadata`'s `protected`), and that
every write keeps it.

A defect these fail on: an agent token or an MCP call protecting or unprotecting a
document, protection turned on before every replica runs the migration that adds it, a
repository's document protected in Loom, a removal by someone who neither set it nor
administers the namespace, a removal refused as theirs when its setter or admin check
could not be read, a removal answered as an outage because an earlier read failed, a
refusal that names an erased protector, a call that sends the stored state rewriting the
row, a stored change without its audit row, or a route whose row drops the protection of
the row it replaces."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.auth import fail_closed
from server.code.domain.index.repo_documents import KIND_TAG
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    OverloadedError,
    PreconditionFailedError,
)
from server.core.pg_lease import PublicationPending
from server.erasure.domain.scopes import ERASED
from server.knowledge.api.models_knowledge import KnowledgeUpdateMetadataInput
from server.knowledge.app import document_rules, protection
from server.knowledge.app import writes as kh
from server.knowledge.domain.document_review import PROTECTION_MIGRATION
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from server.memory.app import provenance
from server.observability import invocation
from tests.unit.test_knowledge_delete_looks_again import URI, _bulk_add
from tests.unit.test_knowledge_write_claims import ROUTES, _Claimed, _metadata

ORG, NS = "acme", "docs"
PERSON, OTHER = "human:dana", "human:bo"
AT = datetime(2026, 1, 2, 3, 4, 5)


def _doc(uri: str = "a.md", **fields: Any) -> DocumentRow:
    base: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "source_uri": uri,
        "doc_id": "d",
        "content": "text",
        "version": 1,
        "ingested_at": AT,
    }
    return DocumentRow(**(base | fields))


def _input(protected: bool | None) -> KnowledgeUpdateMetadataInput:
    return KnowledgeUpdateMetadataInput(
        org=ORG, namespace=NS, source_uri="a.md", protected=protected
    )


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """An HTTP call on a server that requires sign-in and whose fleet runs protection;
    the caller administers nothing."""
    state: dict[str, Any] = {
        "transport": "http",
        "fleet": True,
        "admin": False,
        "asked": [],
        "aliases_unread": False,
    }

    async def fleet_at(_ch: Any, migration: int) -> bool:
        state["asked"].append(migration)
        return bool(state["fleet"])

    async def row_reach(_org: str, _ns: str, _role: Any) -> bool | None:
        return state["admin"]  # None: the grant could not be read

    async def subject_aliases(_org: str, subject: str) -> list[str]:
        if state["aliases_unread"]:  # as the directory read that fails: the subject alone
            fail_closed.note_unreadable()
            return [subject]
        spellings = ["dana", "dana@example.com"]
        return (
            [subject, *(s for s in spellings if s != subject)]
            if subject in spellings
            else [subject]
        )

    monkeypatch.setattr(document_rules.invocation, "call_transport", lambda: state["transport"])
    monkeypatch.setattr(document_rules, "fleet_at", fleet_at)
    monkeypatch.setattr(document_rules, "get_client", lambda: None)
    monkeypatch.setattr(type(document_rules.settings), "auth_actually_required", lambda _s: True)
    monkeypatch.setattr(document_rules, "repo_display_names", lambda _org: {})
    monkeypatch.setattr(protection.authz, "row_reach", row_reach)
    monkeypatch.setattr(protection.aliases, "subject_aliases", subject_aliases)
    monkeypatch.setattr(protection, "single_user_person", lambda: "")
    return state


async def _fields(protected: bool | None, doc: DocumentRow, actor: str = PERSON) -> Any:
    return await protection.protection_fields(
        _input(protected), doc, actor=actor, channel="http", at=AT
    )


async def test_a_person_protects_a_document(server: dict[str, Any]) -> None:
    assert await _fields(True, _doc()) == {
        "protected_by": PERSON,
        "protected_at": AT,
        "protected_channel": "http",
    }


async def test_no_field_and_the_stored_state_write_nothing(server: dict[str, Any]) -> None:
    assert await _fields(None, _doc(), actor="process:ci-bot") == {}
    assert await _fields(True, _doc(protected_by=OTHER)) == {}
    assert await _fields(False, _doc()) == {}


@pytest.mark.parametrize(("actor", "transport"), [("process:ci-bot", "http"), (PERSON, "mcp")])
async def test_agents_and_mcp_are_refused_person_only(
    server: dict[str, Any], actor: str, transport: str
) -> None:
    server["transport"] = transport
    for protected, doc in ((True, _doc()), (False, _doc(protected_by=PERSON))):
        with pytest.raises(AuthInsufficientError) as refused:
            await _fields(protected, doc, actor=actor)
        assert refused.value.extra["reason"] == "person_only"


async def test_protection_waits_for_the_rollout_of_its_migration(server: dict[str, Any]) -> None:
    server["fleet"] = False
    with pytest.raises(OverloadedError) as refused:
        await _fields(True, _doc())
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert server["asked"] == [PROTECTION_MIGRATION]


def test_the_protection_migration_is_the_one_adding_its_columns() -> None:
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    adds = [
        f.name
        for f in sorted(migrations.glob("*.sql"))
        if "ADD COLUMN IF NOT EXISTS `protected_by`" in f.read_text()
    ]
    assert adds == [f"{PROTECTION_MIGRATION:03d}_document_protection.sql"]


async def test_a_repository_document_is_protected_in_its_repository(
    server: dict[str, Any],
) -> None:
    repo_doc = _doc("repo-doc:r1:docs/a.md", tags=[KIND_TAG])
    with pytest.raises(PreconditionFailedError) as refused:
        await _fields(True, repo_doc)
    assert refused.value.extra | {"current_sha256": ""} == {
        "reason": "mirrored_from_repository",
        "repo": "r1",
        "repo_path": "docs/a.md",
        "current_sha256": "",
    }
    assert "protect docs/a.md in the repository instead" in refused.value.message


async def test_its_setter_under_any_spelling_or_an_admin_removes_it(
    server: dict[str, Any],
) -> None:
    unprotected = {"protected_by": "", "protected_at": None, "protected_channel": ""}
    assert await _fields(False, _doc(protected_by=PERSON)) == unprotected
    aliased = _doc(protected_by="human:dana@example.com")
    assert await _fields(False, aliased, actor="human:dana") == unprotected
    server["admin"] = True
    assert await _fields(False, _doc(protected_by=OTHER)) == unprotected


async def test_anyone_else_is_told_who_can_remove_it(server: dict[str, Any]) -> None:
    with pytest.raises(AuthInsufficientError) as refused:
        await _fields(False, _doc(protected_by=OTHER))
    assert refused.value.extra == {
        "reason": "protection_owner",
        "can_remove": [OTHER, f"admins of {NS}"],
    }
    assert refused.value.message == (
        "Only bo (person) or an admin of docs can remove this protection; ask them."
    )


async def test_an_unread_admin_check_answers_503_not_who_can_remove_it(
    server: dict[str, Any],
) -> None:
    server["admin"] = None
    with pytest.raises(BackendUnavailableError, match="could not be verified"):
        await _fields(False, _doc(protected_by=OTHER))


async def test_an_unread_alias_read_answers_503_to_its_setter_under_another_spelling(
    server: dict[str, Any],
) -> None:
    server["aliases_unread"] = True
    aliased = _doc(protected_by="human:dana@example.com")
    with pytest.raises(BackendUnavailableError, match="whether you set this protection"):
        await _fields(False, aliased, actor="human:dana")
    server["admin"] = True  # an admin removes it whoever set it
    assert (await _fields(False, aliased, actor="human:dana"))["protected_by"] == ""


async def test_a_failed_read_earlier_in_the_request_leaves_the_setter_check_its_own(
    server: dict[str, Any],
) -> None:
    """A batch's earlier entry may leave a failed read noted: the setter check counts only
    its own alias read, so a refusal here names who can remove it, not an outage."""
    fail_closed.note_unreadable()
    with pytest.raises(AuthInsufficientError) as refused:
        await _fields(False, _doc(protected_by=OTHER))
    assert refused.value.extra["reason"] == "protection_owner"


async def test_a_protection_whose_protector_was_erased_names_only_the_admins(
    server: dict[str, Any],
) -> None:
    with pytest.raises(AuthInsufficientError) as refused:
        await _fields(False, _doc(protected_by=ERASED))
    assert refused.value.extra == {"reason": "protection_owner", "can_remove": [f"admins of {NS}"]}
    assert refused.value.message == "Only an admin of docs can remove this protection; ask them."


async def test_the_single_user_removes_any_protection(
    server: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(protection, "single_user_person", lambda: "you")
    assert (await _fields(False, _doc(protected_by=OTHER), actor="human:you"))["protected_by"] == ""


def test_protection_is_hidden_from_mcp() -> None:
    from server.operations.base import MCP_HIDDEN

    field = KnowledgeUpdateMetadataInput.model_fields["protected"]
    assert field.json_schema_extra == MCP_HIDDEN


PROTECTED = {"protected_by": PERSON, "protected_at": AT, "protected_channel": "http"}


def _protected_store(monkeypatch: pytest.MonkeyPatch) -> _Claimed:
    """Two documents a person protected, in memory; the calls act as that person."""
    store = _Claimed(monkeypatch)
    asyncio.run(_bulk_add("first text"))
    for uri, doc in store.documents.items():
        store.documents[uri] = doc.model_copy(update=PROTECTED)
    monkeypatch.setattr(provenance, "acting_actor", lambda: PERSON)
    return store


# `dedup_resolve` retires chunks and writes no document row.
@pytest.mark.parametrize("route", [r for r in ROUTES if r != "dedup_resolve"])
def test_every_route_carries_protection(monkeypatch: pytest.MonkeyPatch, route: str) -> None:
    """FR-48: the row each route writes over a protected document keeps its protection: a
    text write through `carry_sticky`, any other from the row it rewrites whole; a
    person's write and delete included, the source sync and the mirror too."""
    store = _protected_store(monkeypatch)
    make, uris = ROUTES[route]
    write = make(store, monkeypatch)
    before = {u: store.documents[u].version for u in uris}
    asyncio.run(write())
    for uri in uris:
        row = store.documents[uri]
        assert row.version > before[uri], (route, uri)  # the route wrote a row
        assert {c: getattr(row, c) for c in PROTECTED} == PROTECTED, (route, uri)


@pytest.mark.parametrize("after_row", ["publication owed", "effects fail"])
def test_a_stored_protection_change_leaves_its_audit_row(
    server: dict[str, Any], monkeypatch: pytest.MonkeyPatch, after_row: str
) -> None:
    """Once the row is committed the change is audited: under the Postgres authority with
    its publication still owed, and when the row's effects fail after it."""
    store = _protected_store(monkeypatch)
    store.documents[URI] = store.documents[URI].model_copy(
        update={"protected_by": "", "protected_at": None, "protected_channel": ""}
    )
    rows: list[tuple[str, dict[str, Any]]] = []

    async def emit(event: str, **kw: Any) -> str:
        rows.append((event, kw))
        return "hash"

    monkeypatch.setattr(kh.audit, "emit", emit)
    if after_row == "publication owed":
        insert_many = documents_repo.insert_many

        async def committed(written: list[Any], **kw: Any) -> int:
            await insert_many(written, **kw)
            raise PublicationPending()

        monkeypatch.setattr(documents_repo, "insert_many", committed)
        failure: type[Exception] = PublicationPending
    else:

        async def effects_fail(_ctx: Any) -> None:
            raise RuntimeError("the effects failed")

        monkeypatch.setattr(kh.document_effects, "after_publish", effects_fail)
        failure = RuntimeError
    with invocation.http_call({}, "knowledge.update_metadata"), pytest.raises(failure):
        asyncio.run(_metadata(protected=True))
    assert store.documents[URI].protected_by == PERSON
    assert [(event, kw["actor"], kw["subject"]) for event, kw in rows] == [
        (
            "knowledge.protection",
            PERSON,
            {"source_uri": URI, "from": False, "to": True, "channel": "http"},
        )
    ]
