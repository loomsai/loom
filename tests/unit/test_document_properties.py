"""Frontmatter properties: `knowledge.get` serves them from the document's text, a
`knowledge.list` row from its current parse record, and `property_equals` keeps the
documents whose current record holds every pair, matched by the text's hash (a legacy
record by version), so a metadata-only write keeps a document in the filter. The filter
reads parse records only; a mirrored copy is kept by its own record. A write answers the
values it did not serve as properties."""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY

import pydantic
import pytest

from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeListInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import document_effects, document_reads, source_listing
from server.knowledge.app import writes as kh
from server.knowledge.app.anchoring import AnchorOutcome
from server.knowledge.app.source_access import Admitted
from server.knowledge.domain.frontmatter import read_frontmatter
from server.knowledge.store import document_parses
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_knowledge_writes import _Store

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

AT = datetime(2026, 5, 17, 12, 0, 0)
ACCEPTED = {"status": "accepted", "owner": "payments"}
TEXT = "---\nstatus: accepted\nowner: payments\nreviewers: [ada]\n---\n# ADR 7\n"

# (source_uri, document version, document hash, record doc_version, record hash,
# record properties, record tombstoned)
DOCS: list[tuple[str, int, str, int, str, dict[str, str], bool]] = [
    # a tag write moved the version since the parse: the hash still matches
    ("adr/tagged", 9, "h-tagged", 4, "h-tagged", ACCEPTED, False),
    # an older build wrote new text: the record is behind
    ("adr/behind", 5, "h-new", 4, "h-old", ACCEPTED, False),
    # stored without a hash: current by version only
    ("adr/legacy", 6, "", 6, "", ACCEPTED, False),
    ("adr/legacy-moved", 7, "", 6, "", ACCEPTED, False),
    ("adr/no-owner", 3, "h-no-owner", 3, "h-no-owner", {"status": "accepted"}, False),
    ("adr/empty-owner", 3, "h-empty", 3, "h-empty", {**ACCEPTED, "owner": ""}, False),
    ("adr/deleted", 3, "h-deleted", 3, "h-deleted", ACCEPTED, True),
    ("adr/unparsed", 3, "h-unparsed", 0, "", {}, False),
]


def _map(props: dict[str, str]) -> str:
    return "map(" + ", ".join(f"'{k}', '{v}'" for k, v in props.items()) + ")"


def _setup(namespace: str = "docs") -> list[str]:
    statements = []
    for uri, version, sha, rec_version, rec_sha, props, gone in DOCS:
        statements.append(
            "INSERT INTO loom.documents (org, namespace, source_uri, content, version, "
            f"content_sha256, ingested_at) VALUES ('acme', '{namespace}', '{uri}', 'text', "
            f"{version}, '{sha}', toDateTime('2026-05-17 12:00:00', 'UTC'))"
        )
        if rec_version:
            statements.append(
                "INSERT INTO loom.document_parses (org, namespace, source_uri, doc_version, "
                f"content_sha256, properties, tombstoned_at, version) VALUES ('acme', "
                f"'{namespace}', '{uri}', {rec_version}, '{rec_sha}', {_map(props)}, "
                f"{'now64(3)' if gone else 'NULL'}, 1)"
            )
    return statements


class _Local(LocalCH):
    """clickhouse-local prints a `DateTime` as text; the server's client answers one."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        rows = await super().query_all(sql, params)
        for row in rows:
            for column in ("ingested_at", "dated_at"):
                if column in row:
                    row[column] = AT
        return rows


def _local() -> _Local:
    return _Local(
        "SET enable_quantized_codec = 1",
        ddl("documents"),
        ddl("chunks"),
        ddl("chunk_supersessions"),
        ddl("document_parses"),
        *_setup(),
        *_setup("other"),
    )


@needs_clickhouse
async def test_the_filter_keeps_documents_whose_current_record_holds_every_pair() -> None:
    """Fails when the filter matches on the document's version (the tagged document
    drops out), matches a record behind the text, reads a missing key as an empty value,
    or reaches a namespace the list did not name."""
    ch = _local()
    rows = await documents_repo.list_with_chunk_counts(
        "acme", ["docs"], property_equals=ACCEPTED, ch=ch
    )
    assert sorted(r["source_uri"] for r in rows) == ["adr/legacy", "adr/tagged"]
    assert {r["namespace"] for r in rows} == {"docs"}
    empty = await documents_repo.list_with_chunk_counts(
        "acme", ["docs"], property_equals={"owner": ""}, ch=ch
    )
    assert [r["source_uri"] for r in empty] == ["adr/empty-owner"]


@needs_clickhouse
@pytest.mark.document_anchors  # the real read, which the unit fixture stubs elsewhere
async def test_a_page_serves_the_properties_of_current_records_only() -> None:
    """Fails when a record behind the text, a tombstoned one or a legacy record of
    another version serves its properties."""
    heads = {("docs", uri): (sha, version) for uri, version, sha, *_ in DOCS}
    got = await document_parses.page_parses("acme", heads, warnings=False, ch=_local())
    assert got.properties == {
        ("docs", "adr/tagged"): ACCEPTED,
        ("docs", "adr/legacy"): ACCEPTED,
        ("docs", "adr/no-owner"): {"status": "accepted"},
        ("docs", "adr/empty-owner"): {**ACCEPTED, "owner": ""},
    }


async def test_the_list_statement_binds_the_pairs_and_reads_no_text() -> None:
    """Fails when a pair is written into the SQL, the filter reads the document's text,
    or the page stops selecting what makes its rows' records current."""
    ch = RecordingCH().on("FROM loom.documents FINAL", []).on("FROM loom.chunks", [])
    await documents_repo.list_with_chunk_counts(
        "acme", ["docs"], property_equals={"status": "it's'; DROP", "owner": "payments"}, ch=ch
    )
    [call] = ch.calls
    assert "DROP" not in call.sql and "payments" not in call.sql
    assert {call.params[k] for k in ("pk0", "pv0", "pk1", "pv1")} == {
        "owner",
        "payments",
        "status",
        "it's'; DROP",
    }
    assert (call.params["parsed_org"], call.params["parsed_ns"]) == ("acme", ["docs"])
    assert call.sql.count("mapContains(properties") == 4  # two pairs, in each arm
    selected = call.sql.split("FROM loom.documents")[0]
    items = {item.strip() for item in selected.split("SELECT", 1)[1].split(",")}
    assert {"version", "content_sha256"} <= items and "content" not in items
    assert "content" not in call.sql.split("WHERE", 1)[1].replace("content_sha256", "")


def test_a_list_names_at_most_four_pairs_within_the_bounds() -> None:
    KnowledgeListInput(org="o", namespace="n", property_equals={f"k{i}": "v" for i in range(4)})
    for refused in (
        {f"k{i}": "v" for i in range(5)},
        {"k" * 65: "v"},
        {"k": "v" * 257},
        {"": "v"},
        {"k": ""},
    ):
        with pytest.raises(pydantic.ValidationError):
            KnowledgeListInput(org="o", namespace="n", property_equals=refused)


def _doc(content: str = TEXT) -> DocumentRow:
    return DocumentRow(
        org="acme",
        namespace="docs",
        source_uri="adr/7",
        doc_id="d",
        content=content,
        version=3,
        ingested_at=AT,
    )


def test_get_serves_the_properties_of_the_text_it_returns() -> None:
    """Fails when get serves another revision's properties, a value that is no scalar,
    or properties for a mirrored copy."""
    out = document_reads._get_output(_doc(), "adr/7")
    assert out.properties == ACCEPTED
    assert document_reads._get_output(_doc("# No frontmatter\n"), "adr/7").properties == {}
    assert document_reads._get_output(_doc(), "adr/7", mirrored=True).properties is None
    assert document_reads._get_output(None, "adr/7").properties is None


def _row(uri: str, *, deleted: bool = False) -> dict[str, Any]:
    return {
        "namespace": "docs",
        "source_uri": uri,
        "title": uri,
        "tags": [],
        "ingested_at": AT,
        "chunk_count": 1,
        "superseded_at": AT if deleted else None,
        "version": 9,
        "content_sha256": f"h-{uri}",
    }


async def test_list_rows_serve_their_records_properties_whatever_fields_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the list stops passing `property_equals` to the statement, looks up a
    deleted row's record, asks for a record by anything but the row's hash and version,
    leaves the anchor warnings uncounted, or drops a row's properties when `fields` does
    not name them."""
    seen: dict[str, Any] = {}

    async def page(org: str, namespaces: list[str], **kw: Any) -> list[dict[str, Any]]:
        seen["filter"] = kw["property_equals"]
        return [_row("adr/7"), _row("adr/8"), _row("adr/old", deleted=True)]

    async def page_parses(org: str, heads: Any, *, warnings: bool) -> document_parses.PageParses:
        seen["heads"], seen["warnings"] = dict(heads), warnings
        return document_parses.PageParses(properties={("docs", "adr/7"): ACCEPTED})

    async def named(org: str, namespace: str, names: list[str]) -> list[str]:
        return [namespace]

    monkeypatch.setattr(documents_repo, "list_with_chunk_counts", page)
    monkeypatch.setattr(document_parses, "page_parses", page_parses)
    monkeypatch.setattr(document_reads, "readable_namespaces", named)
    out = await document_reads.handle_knowledge_list(
        KnowledgeListInput(
            org="acme", namespace="docs", property_equals={"status": "accepted"}, fields=["title"]
        )
    )
    assert seen["filter"] == {"status": "accepted"}
    assert seen["heads"] == {("docs", "adr/7"): ("h-adr/7", 9), ("docs", "adr/8"): ("h-adr/8", 9)}
    assert seen["warnings"] is True  # counted whatever `fields` names
    rows = out.model_dump(mode="json")["rows"]
    assert rows[0] == {
        "namespace": "docs",
        "source_uri": "adr/7",
        "title": "adr/7",
        "properties": ACCEPTED,
        "text_owner": ANY,
    }
    # Not parsed yet, or deleted: no key on a projected row, null on a whole one.
    assert [set(r) for r in rows[1:]] == [{"namespace", "source_uri", "title", "text_owner"}] * 2
    assert out.rows[1].properties is None


def _copy(uri: str, version: int) -> Admitted:
    return Admitted(
        "docs",
        {"namespace": "acl-1", "source_uri": f"{uri}#s1"},
        {"version": version, "content_sha256": f"h-{uri}"},
    )


async def test_a_mirrored_copy_is_kept_by_its_own_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the selection keeps a copy whose record lacks a pair, reads records by
    the served address instead of the copy's own, or reads them with no filter set."""
    asked: list[Any] = []

    async def page_parses(org: str, heads: Any, *, warnings: bool) -> document_parses.PageParses:
        asked.append(dict(heads))
        held = {("acl-1", "adr/7#s1"): ACCEPTED, ("acl-1", "adr/8#s1"): {"status": "draft"}}
        return document_parses.PageParses(properties=held)

    monkeypatch.setattr(document_parses, "page_parses", page_parses)
    plan: Any = SimpleNamespace(org="acme")
    batch = [_copy("adr/7", 4), _copy("adr/8", 5), _copy("adr/9", 6)]
    filtered = source_listing._Selection(
        plan, KnowledgeListInput(org="acme", namespace="docs", property_equals=ACCEPTED), None, {}
    )
    assert await filtered._matching_property_filter(batch) == batch[:1]
    assert asked == [
        {
            ("acl-1", "adr/7#s1"): ("h-adr/7", 4),
            ("acl-1", "adr/8#s1"): ("h-adr/8", 5),
            ("acl-1", "adr/9#s1"): ("h-adr/9", 6),
        }
    ]
    unfiltered = source_listing._Selection(
        plan, KnowledgeListInput(org="acme", namespace="docs"), None, {}
    )
    assert await unfiltered._matching_property_filter(batch) == batch
    assert len(asked) == 1


def _skipped_from_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """Anchoring answers what the stored row's frontmatter left out, as `plan_revision`
    reads it."""

    async def recorded(ctxs: Any) -> list[AnchorOutcome]:
        return [
            AnchorOutcome(properties_skipped=list(read_frontmatter(c.row.content).skipped))
            for c in ctxs
        ]

    monkeypatch.setattr(document_effects, "after_publish_many", recorded)


@pytest.mark.parametrize(
    ("model", "handler"),
    [
        (KnowledgeAddInput, kh.handle_knowledge_add),
        (KnowledgeUpsertInput, kh.handle_knowledge_upsert),
    ],
    ids=["add", "upsert"],
)
def test_a_write_answers_the_values_it_left_out_and_is_stored(
    monkeypatch: pytest.MonkeyPatch, model: Any, handler: Any
) -> None:
    """Fails when a write is refused over its properties, or answers no skip."""
    store = _Store(monkeypatch)
    _skipped_from_text(monkeypatch)
    body = {"org": "acme", "namespace": "docs", "source_uri": "adr/7", "content": TEXT}
    out = asyncio.run(handler(model(**body)))
    assert out.outcome == "published" and store.documents
    assert out.properties_skipped == ["reviewers: not a single value"]


def test_each_bulk_entry_answers_its_own_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    _Store(monkeypatch)
    _skipped_from_text(monkeypatch)
    entries = [
        {"source_uri": "adr/7", "content": TEXT},
        {"source_uri": "adr/8", "content": "# No frontmatter\n"},
    ]
    out = asyncio.run(
        kh.handle_knowledge_bulk_add(
            KnowledgeBulkAddInput(org="acme", namespace="docs", entries=entries)
        )
    )
    skipped = {o.source_uri: o.properties_skipped for o in out.outcomes or []}
    assert skipped == {"adr/7": ["reviewers: not a single value"], "adr/8": []}
