"""knowledge.search's exact-key leg against the single statement it replaces, on a live
ClickHouse: the leg ranks by the number of query keys a chunk holds without reading a
vector, and orders the group at the page's cut by distance
(`server.knowledge.app.lexical_leg.keys_page`); the single statement reads the vector of
every chunk that holds a query key (`tests/keys_leg_reference.py`).
Skips without LOOM_CH_HOST."""

from __future__ import annotations

import secrets
from typing import Any

import pytest

from tests import keys_leg_reference
from tests.integration._resources import unique_org
from tests.integration.test_lexical_ranked_parity_ch import (
    DIM,
    NS,
    _chunk_columns,
    _cost,
    _logged,
    _vector,
    _vector_sql,
    ch,  # noqa: F401 — the fixture
    server_group_order,  # noqa: F401 — the fixture
)

pytestmark = pytest.mark.oldest_clickhouse

# The chunks that hold the one key of `test_a_group_of_5000_chunks_...`, and the centres
# their vectors are around.
GROUP, CENTRES = 5000, 5
# The rows the leg of a search with the default page fetches (`search_legs.fused_rows`).
LEG_ROWS = 20
# Chunks of the namespace `test_the_ranking_reads_no_vector_column` measures.
MEASURED_CHUNKS = 4096


@pytest.fixture
def resolutions(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """How the leg ordered the tie group of each page it ranked, as its counter names it."""
    from server.knowledge.app import lexical_leg

    seen: list[str] = []
    monkeypatch.setattr(lexical_leg, "_count_keys", seen.append)
    return seen


async def _seed(ch: Any, org: str, model: str, *, uri: str, keys: str, vector: str, n: int) -> None:  # noqa: F811
    """`n` embedded chunks, one a document, whose address, keys and vector are SQL over
    `number`."""
    await ch.execute(
        f"""
        INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context,
            doc_version, embedding_model, embedding_dim, embedding, keys)
        SELECT {{org:String}}, {{ns:String}}, {uri}, 0,
            concat('CREATE TABLE t', toString(number), ' (id UInt64)'), 'Schema', 1,
            {{model:String}}, {DIM}, {vector}, {keys}
        FROM numbers({int(n)})
        """,
        params={"org": org, "ns": NS, "model": model},
        settings={"async_insert": 0},
    )


def _query(org: str, model: str, keys: list[str], *, vector: list[float], top_k: int) -> Any:
    from server.knowledge.app.search import HybridSearchQuery

    return HybridSearchQuery(
        org=org,
        namespaces=(NS,),
        embedding_model=model,
        query_vec=vector,
        top_k=top_k,
        keys=keys,
    )


async def test_a_group_of_5000_chunks_keeps_recall_0_99_at_the_limit(
    ch: Any,  # noqa: F811
    server_group_order: None,  # noqa: F811
    resolutions: list[str],
) -> None:
    """5,000 chunks hold the query's one key, with distinct vectors of 3,072 dimensions
    around five centres, and three more hold a second key of the query. The group
    statement runs as the server sends it: on a ClickHouse with the compact-code read,
    through that read's short list. Fails when fewer than 0.99 of the page's rows are
    the nearest of the group, for a group that fills the whole page of the leg and for
    one that fills the places three chunks above it leave; when those three do not lead
    the page; or when the group's rows are not in the leg's order. Prints the recall."""
    from server.core.ch import set_query_tag
    from server.knowledge.app import lexical_leg

    org, model = unique_org("keys-group"), "group-fixture"
    set_query_tag("test.keys_leg.group")
    await _seed(
        ch,
        org,
        model,
        uri="concat('repo://group/', leftPad(toString(number), 4, '0'))",
        keys="['orders_daily']",
        vector=_vector_sql("number", clusters=CENTRES),
        n=GROUP,
    )
    await _seed(
        ch,
        org,
        model,
        uri="concat('repo://both/', toString(number))",
        keys="['orders_daily', 'orders_hourly']",
        vector=_vector_sql("number + 7000"),
        n=3,
    )
    for name, keys, head in (
        ("the whole page", ["orders_daily"], 0),
        ("the places under three chunks", ["orders_daily", "orders_hourly"], 3),
    ):
        found = wanted = 0
        for cluster in range(CENTRES):
            for phase in (0.3, 1.1, 2.9, 4.4):
                vector = _vector(phase, cluster=cluster)
                q = _query(org, model, keys, vector=vector, top_k=LEG_ROWS)
                page = await lexical_leg.keys_page(q, ch=ch)
                nearest = await keys_leg_reference.page(q, ch=ch)
                assert page.shortlisted and resolutions[-1] == "shortlist"
                assert len(page.hits) == LEG_ROWS
                assert page.hits == sorted(page.hits, key=keys_leg_reference.page_order)
                # The chunks above the group are read at their keys: exact.
                assert page.hits[:head] == nearest[:head]
                assert all(len(h.keys_matched) == 2 for h in page.hits[:head])
                group = {h.source_uri for h in page.hits[head:]}
                found += len(group & {h.source_uri for h in nearest[head:]})
                wanted += LEG_ROWS - head
        print(f"\n{name}: {found} of {wanted} rows are the nearest of {GROUP}")
        assert found / wanted >= 0.99, (name, found, wanted)


async def test_the_ranking_reads_no_vector_column(
    ch: Any,  # noqa: F811
    server_group_order: None,  # noqa: F811
    resolutions: list[str],
) -> None:
    """A namespace of `MEASURED_CHUNKS` chunks that each hold one of two keys of the
    query. Fails when the ranking statement reads the vector or the text of a chunk, or
    more than 200 B a chunk, or when a search sends a second ranking or a second group
    statement. Prints what each statement of the leg and the single statement read: the
    namespace is a few granules, so a read at the page's keys reads them all here."""
    from server.core.ch import set_query_tag
    from server.knowledge.app import lexical_leg

    org, model, run = unique_org("keys-cost"), "cost-fixture", secrets.token_hex(4)
    set_query_tag("test.keys_leg.seed")
    await _seed(
        ch,
        org,
        model,
        uri="concat('repo://cost/', leftPad(toString(number), 5, '0'))",
        keys="[if(number % 2 = 0, 'orders_daily', 'orders_hourly'), 'other']",
        vector=_vector_sql("number"),
        n=MEASURED_CHUNKS,
    )
    q = _query(org, model, ["orders_daily", "orders_hourly"], vector=_vector(1.7), top_k=LEG_ROWS)
    runs = 3
    for _ in range(runs):
        set_query_tag(f"test.keys_leg.{run}.leg")
        page = await lexical_leg.keys_page(q, ch=ch)
        set_query_tag(f"test.keys_leg.{run}.single")
        single = await keys_leg_reference.hits(q, ch=ch, limit=LEG_ROWS)
        assert len(page.hits) == len(single) == LEG_ROWS
    set_query_tag("")
    leg = await _logged(ch, f"test.keys_leg.{run}.leg")
    ranking = [s for s in leg if "AS matched_n" in s["query"]]
    group = [s for s in leg if "ORDER BY distance ASC" in s["query"]]
    rows = [s for s in leg if s not in ranking and s not in group]
    # One ranking and one group statement a search, and the rows of one page.
    assert (len(ranking), len(group), len(rows)) == (runs, runs, runs)
    for statement in ranking:
        columns = _chunk_columns(statement)
        assert not columns & {"embedding", "content", "context", "content_lc", "context_lc"}
        assert not columns & {"chunk_metadata", "tags"}
        assert {"keys", "source_uri", "chunk_idx", "doc_version"} <= columns
        # By the rows read: a granule at the namespace's edge holds its neighbours'.
        assert int(statement["read_rows"]) >= MEASURED_CHUNKS
        assert int(statement["read_bytes"]) / int(statement["read_rows"]) <= 200
    assert all("embedding" in _chunk_columns(statement) for statement in [*group, *rows])
    logged = await _logged(ch, f"test.keys_leg.{run}.single")
    assert len(logged) == runs and "embedding" in _chunk_columns(logged[0])
    print(
        f"\n{MEASURED_CHUNKS} chunks, tie group: {resolutions[-1]}\n"
        f"  ranking: {_cost(ranking, runs)}, columns {sorted(_chunk_columns(ranking[0]))}\n"
        f"  group statement: {_cost(group, runs)}\n  row read: {_cost(rows, runs)}\n"
        f"  single statement: {_cost(logged, runs)}"
    )
