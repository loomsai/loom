"""knowledge.source.remove with `delete_documents`: a removal for good of every copy, with
its reason and requester recorded on a change row written before the retired row, the
source's administrators told, and the field refused over MCP."""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import datetime
from typing import Any

import pytest

from server.core.errors import BadConfigError, OverloadedError
from server.erasure.domain.person_hash import person_hash
from server.knowledge.api.models_sources import KnowledgeSourceRemoveInput
from server.knowledge.app import sources as app
from server.knowledge.domain import sources as domain
from server.memory.app.provenance import writer_actor
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import mcp_call, mcp_op
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

NAME = "design-decks"


def _remove(**kw: Any) -> KnowledgeSourceRemoveInput:
    return KnowledgeSourceRemoveInput(org=ORG, namespace=NS, name=NAME, confirm=NAME, **kw)


def _ordered(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The writes of a remove, in order: the change row and each registry row."""
    order: list[str] = []
    insert_source, insert_changes = fake.insert_source, app.controls_store.insert_changes

    async def source(src: Any) -> None:
        order.append("retired row" if not src.active else "source row")
        await insert_source(src)

    async def changes(rows: list[dict[str, Any]]) -> None:
        order.append("change row")
        await insert_changes(rows)

    monkeypatch.setattr(fake, "insert_source", source)
    monkeypatch.setattr(app.controls_store, "insert_changes", changes)
    return order


def test_a_namespace_source_is_removed_for_good_with_its_reason_and_requester(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when the change is written after the retired row (a crash between them leaves a
    # request the worker retires restorably), or the requester, reason or count is lost.
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.documents[NAME] = 7
    fake.removed_now = 5  # what the request's bound removed itself
    order = _ordered(fake, monkeypatch)
    body = _remove(delete_documents=True, reason="legal", requester=" Ada@Example.COM ")
    out = asyncio.run(app.handle_knowledge_source_remove(body))
    assert order == ["change row", "retired row"]
    [change] = fake.changes
    assert (change["cause"], change["state"], change["documents"]) == (
        "source_removed",
        "applied",
        7,
    )
    assert (change["reason"], change["requester"]) == ("legal", "ada@example.com")
    assert change["change_id"] == "pc_7" == out.change_id
    assert (out.documents_pending, out.documents_withheld) == (2, False)
    row = fake.rows[(ORG, NS, NAME)]
    assert (row.active, row.pending_delete) == (False, True)
    [mail] = fake.mailed
    assert mail["args"] == (ORG, NS) and (mail["documents"], mail["reason"]) == (7, "legal")
    assert (mail["source"], mail["pending"], mail["withheld"]) == (NAME, 2, False)


def test_a_removal_for_good_defaults_to_privacy_and_the_caller(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    asyncio.run(app.handle_knowledge_source_remove(_remove(delete_documents=True)))
    [change] = fake.changes
    assert (change["reason"], change["requester"]) == ("privacy", writer_actor().casefold())


def test_a_mirrored_source_is_removed_for_good_from_the_mirror_with_its_count_withheld(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a mirrored source's copies are counted in its namespace (none live there),
    # its count reaches the caller or the administrators' mail, or its change is not
    # stamped with its queue entry's time, which binds the two.
    from server.knowledge.app import mirrors

    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, NAME)
    fake.rows[key] = dataclasses.replace(fake.rows[key], access=domain.MIRRORED_ACCESS)
    tag = domain.source_id_tag(fake.rows[key].source_id)
    counted: list[tuple[str, str]] = []
    stamps: list[str] = []

    async def mirror(org: str, namespace: str) -> str:
        return "acl-" + "b" * 24

    async def count(org: str, namespace: str, at: str) -> int:
        counted.append((namespace, at))
        return 5

    async def queued(src: Any, *, queued_at: str) -> str:
        stamps.append(queued_at)
        return "queued"

    monkeypatch.setattr(mirrors, "live_mirror", mirror)
    monkeypatch.setattr(app, "_queue_removal", queued)
    fake.count_documents = count  # type: ignore[method-assign]
    out = asyncio.run(app.handle_knowledge_source_remove(_remove(delete_documents=True)))
    assert counted == [("acl-" + "b" * 24, tag)]
    assert fake.changes[0]["documents"] == 5 and fake.rows[key].pending_delete
    [stamp] = stamps
    assert fake.changes[0]["changed_at"] == datetime.fromisoformat(stamp)
    assert datetime.fromisoformat(stamp).microsecond % 1000 == 0  # as the row keeps it
    assert (out.documents_pending, out.documents_withheld) == (0, True)
    assert fake.mailed[0]["withheld"] is True


@pytest.mark.parametrize("given", [{"reason": "privacy"}, {"requester": "ada@example.com"}])
def test_a_reason_or_requester_without_delete_documents_is_refused(
    fake: _Store, given: dict[str, Any]
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    with pytest.raises(BadConfigError) as e:
        asyncio.run(app.handle_knowledge_source_remove(_remove(**given)))
    assert e.value.extra["reason"] == "needs_delete_documents"
    assert fake.rows[(ORG, NS, NAME)].active and fake.changes == []


def test_a_requester_that_is_no_address_or_principal_is_refused(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    body = _remove(delete_documents=True, requester="the legal team")
    with pytest.raises(BadConfigError) as e:
        asyncio.run(app.handle_knowledge_source_remove(body))
    assert e.value.extra["reason"] == "requester_invalid"
    assert fake.rows[(ORG, NS, NAME)].active and fake.changes == []


def test_a_removal_for_good_waits_for_the_fleet_and_writes_nothing(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a replica that cannot read the change (it would retire restorably) is
    # left to serve the removal.
    from server.knowledge.app import source_rules

    async def behind() -> None:
        raise OverloadedError("rollout", retry_after_s=30, reason="rollout_incomplete")

    monkeypatch.setattr(source_rules, "require_privacy_fleet", behind)
    asyncio.run(app.handle_knowledge_source_add(_add()))
    with pytest.raises(OverloadedError):
        asyncio.run(app.handle_knowledge_source_remove(_remove(delete_documents=True)))
    assert fake.rows[(ORG, NS, NAME)].active and fake.changes == [] and fake.mailed == []
    # A removal that keeps the documents does not wait.
    asyncio.run(app.handle_knowledge_source_remove(_remove()))
    assert not fake.rows[(ORG, NS, NAME)].active and fake.changes == []


def test_the_audit_row_names_a_principal_and_only_the_hash_of_an_address() -> None:
    answer = {"name": NAME, "documents_pending": 3, "documents_on_hold": 1, "change_id": "pc_7"}
    kept = app.source_remove_audit_subject(_remove(), answer)
    assert kept == {"org": ORG, "namespace": NS, "name": NAME, "delete_documents": False}
    by_mail = app.source_remove_audit_subject(
        _remove(delete_documents=True, requester="Ada@Example.com"), answer
    )
    assert "requester" not in by_mail and by_mail["requester_person_sha256"] == (
        person_hash(ORG, "email", "ada@example.com")
    )
    assert by_mail["reason"] == "privacy" and by_mail["change_id"] == "pc_7"
    assert by_mail["documents_pending"] == 3 and by_mail["documents_on_hold"] == 1
    by_principal = app.source_remove_audit_subject(
        _remove(delete_documents=True, reason="legal", requester="user:u-1"),
        answer | {"documents_withheld": True},
    )
    assert by_principal["requester"] == "user:u-1" and by_principal["reason"] == "legal"
    assert by_principal["documents_pending"] is None  # a mirror's count is withheld
    # None sent: the caller asked, whom the row names as its actor, as on set_rules and
    # exclude.
    by_caller = app.source_remove_audit_subject(_remove(delete_documents=True), answer)
    assert "requester" not in by_caller and "requester_person_sha256" not in by_caller


@pytest.mark.parametrize(
    ("op_name", "body", "field", "words"),
    [
        (
            "knowledge.source.remove",
            {"name": NAME, "confirm": NAME, "delete_documents": True},
            "delete_documents",
            ("Remove its documents for good", "loom knowledge source remove"),
        ),
        (
            "knowledge.source.exclude",
            {"name": NAME, "mode": "privacy"},
            "mode",
            ("Exclude from its source", "loom sources rules add --name <source> --document"),
        ),
    ],
)
def test_a_removal_for_good_is_refused_over_mcp_and_names_where_a_person_makes_it(
    op_name: str, body: dict[str, Any], field: str, words: tuple[str, ...]
) -> None:
    # Fails when an agent's call reaches the handler with the field, or the refusal names an
    # op an agent could call to the same end.
    op = OPERATIONS_BY_NAME[op_name]
    given = op.input_model(org=ORG, namespace=NS, **body)
    refused = mcp_call._person_field_refusal(1, op, given, {}, "req-1")
    assert refused is not None
    shown = refused["result"]["structuredContent"]
    assert shown["code"] == "OP_NOT_ON_MCP" and shown["fields"] == [field]
    assert all(w in shown["instead"] for w in words)
    assert not any(name in shown["instead"] for name in OPERATIONS_BY_NAME), shown["instead"]
    # The same call without the field is served.
    plain = {k: v for k, v in body.items() if k not in ("delete_documents", "mode")}
    assert (
        mcp_call._person_field_refusal(
            1, op, op.input_model(org=ORG, namespace=NS, **plain), {}, "r"
        )
        is None
    )
    assert mcp_op.person_field_refusal(op_name, (field,))["instead"] == shown["instead"]
