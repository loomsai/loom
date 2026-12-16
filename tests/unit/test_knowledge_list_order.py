"""`order` on `knowledge.list`: the statement over `loom.documents`, run on
clickhouse-local against the real table, the same order over the copies a mirrored
source admits and over the merge of the two, and the cursor that names its order.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from loom import Agent

from server.core.cursors import (
    decode_bound_cursor,
    decode_cursor,
    encode_bound_cursor,
    encode_cursor,
)
from server.core.errors import CursorOrderChangedError, ValidationError
from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.app import document_reads, source_listing
from server.knowledge.app.source_access import Admitted
from server.knowledge.domain import list_order
from server.knowledge.domain.serving import Serving
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import source_documents
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORDERS = ("ingested", "recent")
AT = datetime(2026, 5, 17, 12, 0, 0)
SIDS = {"a": "11111111-1111-4111-8111-111111111111", "b": "22222222-2222-4222-8222-222222222222"}
MIRRORS = {"a": "acl-" + "1" * 24, "b": "acl-" + "2" * 24}

# One table for the statement, the mirrored selection and the merge: namespace, address,
# the source's date (None for a document without one) and when Loom wrote it. Two
# documents share a source date across namespaces, two share one inside a namespace, and
# the undated one is dated by its write time, between the others.
TABLE: list[tuple[str, str, str | None, str]] = [
    ("a", "doc://one", "2024-03-01 00:00:00", "2025-01-05 00:00:00"),
    ("a", "doc://two", "2024-03-02 00:00:00", "2025-01-04 00:00:00"),
    ("b", "doc://one", "2024-03-02 00:00:00", "2025-01-03 00:00:00"),
    ("b", "doc://two", "2024-03-02 00:00:00", "2025-01-03 00:00:00"),
    ("a", "doc://undated", None, "2024-03-01 12:00:00"),
    ("b", "doc://old", "2021-06-01 00:00:00", "2025-01-06 00:00:00"),
]
EXPECTED = {
    "ingested": [
        ("b", "doc://old"),
        ("a", "doc://one"),
        ("a", "doc://two"),
        ("b", "doc://two"),
        ("b", "doc://one"),
        ("a", "doc://undated"),
    ],
    "recent": [
        ("b", "doc://two"),
        ("b", "doc://one"),
        ("a", "doc://two"),
        ("a", "doc://undated"),
        ("a", "doc://one"),
        ("b", "doc://old"),
    ],
}


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _insert(namespace: str, uri: str, source_date: str | None, written: str) -> str:
    metadata = (
        "{}"
        if source_date is None
        else json.dumps({"source_modified_at": _at(source_date).replace(tzinfo=UTC).isoformat()})
    )
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, metadata, "
        f"version, ingested_at) VALUES ('o', '{namespace}', '{uri}', '{uri}', 'text', "
        f"'{metadata}', 1, toDateTime('{written}', 'UTC'))"
    )


class _Stored(LocalCH):
    """clickhouse-local prints a `DateTime` as text; the server's client answers a
    datetime, which the cursor and the position are made from."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        rows = await super().query_all(sql, params)
        for row in rows:
            for column in ("ingested_at", "dated_at"):
                if column in row:
                    row[column] = _at(row[column])
        return rows


def _stored(table: list[tuple[str, str, str | None, str]]) -> LocalCH:
    return _Stored(
        "SET enable_quantized_codec = 1",
        ddl("documents"),
        ddl("chunks"),
        ddl("chunk_supersessions"),
        *(_insert(*row) for row in table),
    )


def _row(namespace: str, uri: str, source_date: str | None, written: str) -> Any:
    """The list row of one line of the table, as the statement and a mirror answer it."""
    return {
        "namespace": namespace,
        "source_uri": uri,
        "title": uri,
        "tags": [],
        "ingested_at": _at(written),
        "dated_at": _at(source_date or written),
        "superseded_at": None,
        "chunk_count": 0,
    }


def _addresses(rows: Any) -> list[tuple[str, str]]:
    return [(row["namespace"], row["source_uri"]) for row in rows]


@needs_clickhouse
def test_recent_orders_by_dated_at_and_ingested_stays_the_default() -> None:
    """`recent` lists by the document's date and a call without `order` by the write
    time, as before; where no document has a source date both orders are the same.
    Fails when the default order changes, when `recent` sorts by the write time, or when
    a document without a source date is not dated by its write time."""
    assert KnowledgeListInput(org="o", namespace="a").order == "ingested"
    ch = _stored(TABLE)
    both = ["a", "b"]
    default = asyncio.run(documents_repo.list_with_chunk_counts("o", both, ch=ch))
    recent = asyncio.run(documents_repo.list_with_chunk_counts("o", both, order="recent", ch=ch))
    assert _addresses(default) == EXPECTED["ingested"]
    assert _addresses(recent) == EXPECTED["recent"]

    undated = _stored([(ns, uri, None, written) for ns, uri, _, written in TABLE])
    by_order = [
        _addresses(
            asyncio.run(documents_repo.list_with_chunk_counts("o", both, order=order, ch=undated))
        )
        for order in ORDERS
    ]
    assert by_order[0] == by_order[1] == EXPECTED["ingested"]


@pytest.mark.parametrize("namespaces", [["a"], ["a", "b"]])
@pytest.mark.parametrize("order", ORDERS)
def test_a_cursor_names_its_order_and_the_other_order_refuses_it(
    namespaces: list[str], order: str
) -> None:
    """A cursor reads back under the order it was made in, and the other order refuses
    it with its own code and the fix first. Fails when a position in one order is read
    as a position in the other, which would skip or repeat documents."""
    other = ORDERS[1 - ORDERS.index(order)]
    last = _row("a", "doc://one", "2024-03-01 00:00:00", "2025-01-05 00:00:00")
    cursor = document_reads._list_cursor(last, "o", namespaces, order)
    assert document_reads._list_position(cursor, "o", namespaces, order) == list_order.position(
        order, last, "a", "doc://one"
    )
    with pytest.raises(CursorOrderChangedError) as refused:
        document_reads._list_position(cursor, "o", namespaces, other)
    assert refused.value.code == "CURSOR_ORDER_CHANGED"
    assert refused.value.status_code == 422
    assert str(refused.value) == "Start again without a cursor to change the order."


def test_a_cursor_without_an_order_is_read_as_ingested() -> None:
    """The two cursor forms a build without `order` issues name no order: each reads
    back as a position by write time, and `recent` refuses it. Fails when the default
    order's cursor changes its wire form, which would break a page across a rolling
    upgrade."""
    one = encode_cursor(AT, "doc://one")
    several = encode_bound_cursor(
        ["knowledge.list", "o", "a", "b"], AT, json.dumps(["b", "doc://one"])
    )
    row = {"ingested_at": AT, "namespace": "b", "source_uri": "doc://one"}
    assert document_reads._list_cursor({**row, "namespace": "a"}, "o", ["a"], "ingested") == one
    assert document_reads._list_cursor(row, "o", ["a", "b"], "ingested") == several
    assert document_reads._list_position(one, "o", ["a"], "ingested") == (AT, "a", "doc://one")
    assert document_reads._list_position(several, "o", ["b", "a"], "ingested") == (
        AT,
        "b",
        "doc://one",
    )
    for cursor, namespaces in ((one, ["a"]), (several, ["a", "b"])):
        with pytest.raises(CursorOrderChangedError):
            document_reads._list_position(cursor, "o", namespaces, "recent")


@pytest.fixture
def mirror(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A plan over one mirrored source of each namespace of the table, every line of
    the table a copy in it, each admitted."""
    docs: dict[tuple[str, str], dict[str, Any]] = {}
    for namespace, uri, source_date, written in TABLE:
        stored = f"{uri}#{SIDS[namespace]}"
        docs[(MIRRORS[namespace], stored)] = {
            "org": "o",
            "namespace": MIRRORS[namespace],
            "source_uri": stored,
            "version": 10,
            "revision": 0,
            "title": uri,
            "tags": [],
            "ingested_at": _at(written).replace(tzinfo=UTC),
            "dated_at": _at(source_date or written),
            "superseded_at": None,
        }
    public = {mirror: namespace for namespace, mirror in MIRRORS.items()}
    plan = SimpleNamespace(
        org="o",
        marked=True,
        failed=False,
        unread=False,
        discovery_sources={(MIRRORS[ns], SIDS[ns]): ns for ns in MIRRORS},
        discovery_reader=None,
        current=lambda _item: True,
    )

    async def check(candidates: list[dict[str, Any]], *, chunks: bool = False) -> list[Admitted]:
        return [
            Admitted(
                public[c["namespace"]],
                c,
                dict(docs[(c["namespace"], c["source_uri"])]),
                serving=Serving(False, 0, 0, 9),
            )
            for c in candidates
        ]

    @asynccontextmanager
    async def discovery(org: str, selected: Any, coarse: Any) -> Any:
        async def rows() -> Any:
            for ns, stored in sorted(docs, key=lambda key: (public[key[0]], key[1])):
                yield {
                    "namespace": ns,
                    "source_uri": stored,
                    "public_namespace": public[ns],
                    "public_uri": stored.rsplit("#", 1)[0],
                }

        yield rows()

    plan.check = AsyncMock(side_effect=check)
    monkeypatch.setattr(source_documents.pg, "enabled", lambda: False)
    monkeypatch.setattr(source_documents, "list_candidates", discovery)
    monkeypatch.setattr(source_documents, "ordinary_families", AsyncMock(return_value=set()))
    return plan


@needs_clickhouse
@pytest.mark.parametrize("order", ORDERS)
async def test_the_position_is_one_rule_in_the_statement_the_mirror_and_the_renderer(
    mirror: Any, order: str
) -> None:
    """One table of documents through the three places a list is ordered: the statement
    over stored documents, the selection of a mirrored source's copies, and the merge of
    the two into a page. Each answers the same order, ties on the date included, and a
    page cut from the mirrored copies after a position holds what the statement holds
    after it. Fails when any of the three sorts by another key or breaks a tie another
    way, which would repeat or drop a document where their rows meet."""
    both = ["a", "b"]
    input = KnowledgeListInput(org="o", namespace="a", namespaces=["b"], order=order)
    stored = await documents_repo.list_with_chunk_counts("o", both, order=order, ch=_stored(TABLE))
    assert _addresses(stored) == EXPECTED[order]

    copies = await source_listing.select(mirror, input, None, namespaces=both)
    assert [source_listing._family(item) for item in copies] == EXPECTED[order]

    rows = [_row(*line) for line in TABLE]
    renderer = document_reads._ListRenderer(document_reads.ListRequest(input, ("a", "b"), None))
    assert _addresses(renderer.selected(rows[::2], rows[1::2])) == EXPECTED[order]

    # After the third document: the statement and the mirror continue with the same three.
    third = stored[2]
    after = list_order.position(order, third, third["namespace"], third["source_uri"])
    rest = await documents_repo.list_with_chunk_counts(
        "o", both, order=order, cursor=after, ch=_stored(TABLE)
    )
    assert _addresses(rest) == EXPECTED[order][3:]
    later = await source_listing.select(mirror, input, after, namespaces=both)
    assert [source_listing._family(item) for item in later] == EXPECTED[order][3:]


@needs_clickhouse
@pytest.mark.parametrize("order", ORDERS)
async def test_pages_cover_a_namespace_once_with_equal_dates(
    monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    """Seven documents of two namespaces, five of one source date and written in one
    second, read two a page through the op and its cursor: every document is served
    once, in the order of one unpaged read. Fails when the keyset compares the date
    alone, or the date and the address without the namespace, so that a page that ends
    inside a run of equal dates skips or repeats the rest of the run."""
    same = ("2024-03-02 00:00:00", "2025-01-03 00:00:00")
    table = [
        *((ns, f"doc://same/{i}", *same) for i, ns in enumerate("abaab")),
        ("a", "doc://newer", "2024-04-01 00:00:00", "2025-01-04 00:00:00"),
        ("b", "doc://older", "2024-02-01 00:00:00", "2025-01-02 00:00:00"),
    ]
    ch = _stored(table)

    async def named(org: str, namespace: str, names: list[str]) -> list[str]:
        return [namespace, *names]

    async def unmirrored(org: str, namespaces: list[str]) -> Any:
        return SimpleNamespace(org=org, marked=False)

    from server.knowledge.app import source_access

    monkeypatch.setattr(document_reads, "readable_namespaces", named)
    monkeypatch.setattr(source_access, "prepare", unmirrored)
    monkeypatch.setattr(documents_repo, "_default_client", lambda: ch)

    whole = await documents_repo.list_with_chunk_counts("o", ["a", "b"], order=order, ch=ch)
    seen: list[tuple[str, str]] = []
    cursor = None
    for _ in range(len(table)):
        page = await document_reads.handle_knowledge_list(
            KnowledgeListInput(
                org="o", namespace="a", namespaces=["b"], order=order, limit=2, cursor=cursor
            )
        )
        seen += [(row.namespace, row.source_uri) for row in page.rows]
        cursor = page.next_cursor
        if cursor is None:
            break
    assert cursor is None
    assert len(seen) == len(set(seen)) == len(table)
    assert seen == _addresses(whole)


@pytest.mark.parametrize(("order", "sent"), [("recent", "recent"), ("ingested", None)])
def test_the_python_client_sends_the_order(order: str, sent: str | None) -> None:
    """`KnowledgeClient.list` sends `order` when it is not the default, and no key for
    the default, so a call that leaves it off is the request it was. Fails when the
    client drops the order and the caller reads a list by write time as one by date."""
    agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://x")
    payloads: list[dict[str, Any]] = []

    async def fake_post(op_path: str, payload: dict[str, Any], *_: Any, **__: Any) -> Any:
        assert op_path == "/v1/knowledge.list"
        payloads.append(payload)
        return {"rows": [], "next_cursor": None}

    agent.transport.post = fake_post  # type: ignore[method-assign]
    try:
        asyncio.run(agent.knowledge.list(order=order))  # type: ignore[arg-type]
    finally:
        asyncio.run(agent.close())
    assert payloads[0].get("order") == sent


@pytest.mark.parametrize("namespaces", [["a"], ["a", "b"]])
def test_a_build_without_order_refuses_a_cursor_by_date(namespaces: list[str]) -> None:
    """A build without `order` reads a cursor with the plain form for one namespace and
    the bound form of the default order for several. Both refuse a cursor made by date.
    Fails when such a cursor reads as a position by write time on the older build, which
    would answer a page of another list during a rolling upgrade."""
    last = _row("a", "doc://one", "2024-03-01 00:00:00", "2025-01-05 00:00:00")
    cursor = document_reads._list_cursor(last, "o", namespaces, "recent")
    with pytest.raises(ValidationError):
        decode_cursor(cursor)
    with pytest.raises(ValidationError):
        decode_bound_cursor(cursor, ["knowledge.list", "o", *sorted(namespaces)])
