"""`knowledge.list protected`: the documents protected one by one and those under a
protected prefix of their namespace, read from the listed namespaces' rules; the statement
runs on clickhouse-local against the real table.

A defect these fail on: a prefix of one namespace keeping another namespace's documents,
the rules read on a list that did not ask, a mirrored copy under a prefix left out, or a
list of the documents agents must not write answered without the prefixes it could not
read."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import pytest

from server.core.errors import OverloadedError
from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.app import document_reads, document_rules
from server.knowledge.store import documents
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.review_rules
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

AT = datetime(2026, 12, 1)


@pytest.fixture
def rules(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    reads: list[list[str]] = []

    async def readable(org: str, namespace: str, more: Sequence[str]) -> list[str]:
        return [namespace, *more]

    async def read(org: str, namespaces: Sequence[str], **_: Any) -> dict[str, Any]:
        reads.append(sorted(namespaces))
        prefixes = [{"prefix": "rfc/", "set_by": "human:dana", "set_at": AT}]
        return {"team": {"protected_prefixes": prefixes, "document_review": "off"}}

    monkeypatch.setattr(document_reads, "readable_namespaces", readable)
    monkeypatch.setattr(document_rules.document_rules, "read", read)
    return reads


def _input(**fields: Any) -> KnowledgeListInput:
    return KnowledgeListInput(org="acme", namespace="team", namespaces=["ops"], **fields)


async def test_the_filter_keeps_each_namespaces_own_prefixes(rules: list[list[str]]) -> None:
    plain = await document_reads.resolve_list(_input())
    params: dict[str, Any] = {}
    assert plain.rules is None and plain.protected_term(params) == "" and rules == []

    request = await document_reads.resolve_list(_input(protected=True))
    assert rules == [["ops", "team"]]
    term = request.protected_term(params)
    assert term.startswith("(protected_by != '' OR arrayExists(p -> namespace = p.1")
    assert params == {"protected_prefixes": [("team", "rfc/")]}
    # a mirrored copy is kept by the same prefixes, under its own namespace's
    assert request.under_prefix("team", "rfc/001.md")
    assert not request.under_prefix("team", "notes/a.md")
    assert not request.under_prefix("ops", "rfc/001.md")


async def test_unread_rules_refuse_the_filter(
    rules: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(org: str, namespaces: Sequence[str], **_: Any) -> dict[str, Any]:
        raise ConnectionError("ch down")

    monkeypatch.setattr(document_rules.document_rules, "read", down)
    with pytest.raises(OverloadedError) as unread:
        await document_reads.resolve_list(_input(protected=True))
    assert unread.value.extra["reason"] == "rules_unread"


def test_the_term_binds_the_pairs() -> None:
    params: dict[str, Any] = {}
    term = documents.protected_term(params, [("b", ""), ("a", "x/"), ("a", "x/")])
    assert "{protected_prefixes:Array(Tuple(String, String))}" in term
    assert params["protected_prefixes"] == [("a", "x/"), ("b", "")]


def _doc(namespace: str, uri: str, *, by: str = "") -> str:
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version, "
        f"protected_by) VALUES ('o', '{namespace}', '{uri}', '{uri}', 'text', 1, '{by}')"
    )


@needs_clickhouse
def test_the_term_keeps_protected_documents_on_clickhouse() -> None:
    """A document protected one by one is kept wherever it is; one under a prefix only in
    the namespace that holds the prefix ('' covering all of it); a namespace with no
    prefix keeps only its documents protected one by one, and with no prefix anywhere the
    empty array binds. Fails when the lambda does not read the row's namespace, when ''
    covers nothing, or when an empty prefix list does not bind."""
    setup = [
        "SET enable_quantized_codec = 1",
        ddl("documents"),
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _doc("team", "rfc/001.md"),
        _doc("team", "notes/a.md"),
        _doc("team", "notes/kept.md", by="human:dana"),
        _doc("ops", "rfc/002.md"),
        _doc("ops", "runbook.md", by="human:lee"),
        _doc("all", "x.md"),
    ]

    def listed(pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
        rows = asyncio.run(
            documents.list_with_chunk_counts(
                "o",
                ["team", "ops", "all"],
                exclude=lambda params: documents.protected_term(params, pairs),
                ch=LocalCH(*setup),
            )
        )
        return {(r["namespace"], r["source_uri"]) for r in rows}

    assert listed([("team", "rfc/"), ("all", "")]) == {
        ("team", "rfc/001.md"),
        ("team", "notes/kept.md"),
        ("ops", "runbook.md"),
        ("all", "x.md"),
    }
    assert listed([]) == {("team", "notes/kept.md"), ("ops", "runbook.md")}
