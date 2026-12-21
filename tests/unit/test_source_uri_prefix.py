"""`uri_prefix` on the rows of knowledge.source.list and on knowledge.source.inspect: the
key range an assigned source's copies are stored under, which a search filters to and
whose address rule the docs state. A source of any other kind names none."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import knowledge_source as cli
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
)
from server.knowledge.app import source_access
from server.knowledge.app import source_worker_turns as writer
from server.knowledge.app import sources as source_ops
from server.knowledge.app.search import HybridSearchQuery, hybrid_search
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
)
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.store.sources import DirectoryRow
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.principals import acting_as, principal

ORG = "acme"
HOME = "fleet-scout"
SOURCE_ID = "11111111-2222-4333-8444-555555555555"
OTHER_ID = "99999999-2222-4333-8444-555555555555"
# A native source's document keeps the address its store gives it.
NATIVE_ADDRESS = "https://pages.example/handbook-1"
_KNOWLEDGE_PAGE = Path(__file__).resolve().parents[2] / "docs" / "features" / "knowledge.md"


def _assigned(name: str = "notes", source_id: str = SOURCE_ID) -> KnowledgeSource:
    return encode_assigned_source(
        org=ORG,
        namespace=HOME,
        name=name,
        source_id=source_id,
        worker_subject="sa:fleet:scout",
        registrant="sa:host-control",
        access=NAMESPACE_ACCESS,
        config=AssignedSourceConfig(
            version=1,
            reader="pages",
            ref="notes-1",
            generation=1,
            profile_digest="ab" * 32,
            selection="selected",
            changed_since=False,
            max_documents=2000,
            paused=False,
        ),
        items=(AssignedItem(id="page-1"),),
    )


def _native() -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG,
        namespace=HOME,
        name="handbook",
        kind="notion",
        source_id=OTHER_ID,
        items=[{"type": "page", "id": "a" * 32}],
        created_by="pat@example.com",
    )


class _Sources:
    """The registry's reads over the rows given, and the name of each read made."""

    def __init__(self, *rows: KnowledgeSource) -> None:
        self.rows = rows
        self.calls: list[str] = []

    async def list_sources(self, org: str, namespace: str) -> list[KnowledgeSource]:
        self.calls.append("list_sources")
        return [row for row in self.rows if (row.org, row.namespace) == (org, namespace)]

    async def get_source(self, org: str, namespace: str, name: str) -> KnowledgeSource | None:
        self.calls.append("get_source")
        at = (org, namespace, name)
        return next((row for row in self.rows if (row.org, row.namespace, row.name) == at), None)

    async def read_states(self, org: str, namespace: str, names: list[str]) -> dict[str, Any]:
        self.calls.append("read_states")
        return {}

    async def directory_row(self, org: str, namespace: str) -> DirectoryRow:
        self.calls.append("directory_row")
        return DirectoryRow(inactive=False, claimed_at_signup=False)

    async def source_documents(self, org: str, namespace: str, tag: str) -> list[dict[str, Any]]:
        self.calls.append("source_documents")
        return [{"source_uri": NATIVE_ADDRESS, "title": "Handbook"}]


@pytest.fixture
def sources(monkeypatch: pytest.MonkeyPatch) -> _Sources:
    fake = _Sources(_assigned(), _native())

    async def no_mirror_plan(org: str, namespaces: list[str]) -> source_access.ReadPlan:
        # The namespace holds no mirrored source, so a read binds no mirror.
        return source_access.ReadPlan(org)

    monkeypatch.setattr(source_ops, "store", fake)
    monkeypatch.setattr(source_access, "prepare", no_mirror_plan)
    return fake


def _listed(namespace: str = HOME) -> dict[str, Any]:
    """The namespace's entries by name, as a reader of it lists them."""

    async def call() -> Any:
        with acting_as(principal("viewer", subject="sa:reader", namespaces=(namespace,))):
            return await source_ops.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ORG, namespace=namespace)
            )

    return {entry.name: entry for entry in asyncio.run(call()).sources}


def _inspected(name: str) -> Any:
    async def call() -> Any:
        with acting_as(principal("viewer", subject="sa:reader", namespaces=(HOME,))):
            return await source_ops.handle_knowledge_source_inspect(
                KnowledgeSourceInspectInput(org=ORG, namespace=HOME, name=name)
            )

    return asyncio.run(call())


def test_an_assigned_source_names_the_prefix_its_copies_are_stored_under(
    sources: _Sources,
) -> None:
    """Fails when list or inspect names another range than the one the worker's upload
    writes into, or the list makes a read for it."""
    listed = _listed()["notes"]
    # The prefix comes from the row the list read: no read is added for it.
    assert sources.calls == ["list_sources", "read_states", "directory_row"]
    for shown in (listed, _inspected("notes")):
        assert shown.uri_prefix == f"source-doc:{SOURCE_ID}:"
        # Every address `knowledge.source.worker.put` writes for the source is the
        # prefix and the hash of the host's document id, nothing between or after.
        for document_id in ("page-1", "page/2 ü"):
            digest = hashlib.sha256(document_id.encode()).hexdigest()
            assert writer.assigned_uri(SOURCE_ID, document_id) == shown.uri_prefix + digest
    # Both answers declare the field, so every generated client carries it.
    for op in ("knowledge.source.list", "knowledge.source.inspect"):
        schema = json.dumps(OPERATIONS_BY_NAME[op].output_model.model_json_schema())
        assert '"uri_prefix"' in schema, op
    # A namespace that does not hold the source is shown no entry, so no prefix.
    assert _listed("fleet-other") == {}


class _Chunks:
    """A chunk table that answers a search leg by the `startsWith(source_uri, ...)`
    ranges the statement carries: the rows whose address starts with a bound prefix."""

    def __init__(self, *addresses: str) -> None:
        self.addresses = addresses

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        bound = {name: value for name, value in (params or {}).items() if name.startswith("pfx")}
        for name in bound:
            assert f"startsWith(source_uri, {{{name}:String}})" in sql
        return [
            {
                "namespace": HOME,
                "source_uri": address,
                "chunk_idx": 0,
                "doc_version": 1,
                "content": "High water is at noon.",
                "context": "",
                "tags": [],
                "distance": 0.2,
            }
            for address in self.addresses
            if not bound or any(address.startswith(prefix) for prefix in bound.values())
        ]


def test_a_search_with_the_prefix_returns_only_that_sources_copies(sources: _Sources) -> None:
    """Fails when the prefix an entry names also selects another source's copies or a
    document at another address, or misses one of the source's own."""
    copies = [writer.assigned_uri(SOURCE_ID, f"page-{n}") for n in range(3)]
    chunks = _Chunks(
        *copies,
        # Another assigned source's copy, one of a source whose id only starts like
        # this one's, a native source's document and a member's own.
        writer.assigned_uri(OTHER_ID, "page-0"),
        writer.assigned_uri(SOURCE_ID + "0", "page-0"),
        NATIVE_ADDRESS,
        "docs/tides.md",
    )
    prefix = _listed()["notes"].uri_prefix
    # `knowledge.search` takes the prefix as the entry answers it.
    body = KnowledgeSearchInput(org=ORG, namespace=HOME, query="high water", uri_prefix=[prefix])
    assert body.uri_prefix == [prefix]

    def search(prefixes: list[str]) -> list[str]:
        query = HybridSearchQuery(
            org=ORG,
            namespaces=(HOME,),
            embedding_model="fake-ngram-1024",
            query_vec=[0.1] * 1024,
            top_k=10,
            uri_prefixes=prefixes,
        )
        return [hit.source_uri for hit in asyncio.run(hybrid_search(query, ch=chunks))]

    assert search(body.uri_prefix) == copies
    # The same search with no prefix reads every document of the namespace.
    assert len(search([])) == len(chunks.addresses)


def test_a_native_source_names_no_prefix(sources: _Sources) -> None:
    """Fails when a source whose documents keep their own addresses answers a prefix,
    which would search nothing or another source's range."""
    listed, seen = _listed()["handbook"], _inspected("handbook")
    assert listed.uri_prefix == "" and seen.uri_prefix == ""
    # Its documents are at the addresses its store gave them, under no shared start.
    assert [document.source_uri for document in seen.documents] == [NATIVE_ADDRESS]
    # A worker row that is no assignment names none either.
    for unassigned in (
        dataclasses.replace(_assigned(), worker_subject=""),
        dataclasses.replace(
            _assigned(), access=domain.MIRRORED_ACCESS, owner_subject="pat@example.com"
        ),
    ):
        sources.rows = (unassigned,)
        assert _listed()["notes"].uri_prefix == "" and _inspected("notes").uri_prefix == ""


def _documented(label: str) -> str:
    """The value the knowledge page's address example gives in the row `label`."""
    page = _KNOWLEDGE_PAGE.read_text(encoding="utf-8")
    found = re.findall(rf"^\| {re.escape(label)} +\| `([^`]+)` +\|$", page, flags=re.MULTILINE)
    assert len(found) == 1, label
    return str(found[0])


def test_the_documented_address_rule_is_the_one_the_writer_uses(sources: _Sources) -> None:
    """Fails when the docs' example address differs from the one the worker's upload
    writes for the same source and document id, or its prefix from the entry's."""
    prefix = _documented("The source's `uri_prefix`")
    document_id = _documented("The host's document id")
    address = _documented("The copy's `source_uri`")
    assert prefix == _listed()["notes"].uri_prefix
    # The function `knowledge.source.worker.put` builds a copy's address with.
    assert address == writer.assigned_uri(SOURCE_ID, document_id)
    assert address == prefix + hashlib.sha256(document_id.encode()).hexdigest()
    # The page states the rule in words, and its two calls use the example's values.
    page = _KNOWLEDGE_PAGE.read_text(encoding="utf-8")
    assert "`source-doc:<source id>:<sha256 hex of the document id>`" in page
    assert f"source_uri={address}" in page
    assert f"uri_prefix:='[\"{prefix}\"]'" in page


def test_the_sources_listing_prints_each_sources_prefix(
    sources: _Sources, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `loom knowledge source list` drops the field from what it prints, or
    prints a prefix for a source that has none."""
    answer = {"sources": [entry.model_dump(mode="json") for entry in _listed().values()]}
    monkeypatch.setattr(cli, "connect", lambda args: ("t", "flag"))
    monkeypatch.setattr(cli, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(cli, "post_op", lambda url, op, body, token: (200, answer))
    args = SimpleNamespace(token="t", org=ORG, namespace=HOME, server_url="http://loom.invalid")
    assert cli._cmd_list(args) == 0
    printed = {
        row["name"]: row["uri_prefix"] for row in json.loads(capsys.readouterr().out)["sources"]
    }
    assert printed == {"notes": f"source-doc:{SOURCE_ID}:", "handbook": ""}
