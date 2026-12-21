"""`loom.chunks`' two text indexes through merges, on a live ClickHouse: with
`knowledge_text_index_merges` on, the text-index merge step of `loom migrate`
(`server.core.schema.chunks_text_index_merges`) lets merges keep both indexes, so a
literal filter and the ranked lexical leg's token guard skip the granules of a merged
part that hold none of their tokens; off, a merged part lacks both and both read all of
its granules. The ranked lexical leg answers the same page in both states, and no org's
search returns another's chunks of the merged part.

Destructive: it changes the shared table's setting, merges a partition with `OPTIMIZE`
and builds the indexes into every part out of band; the setting is restored at teardown.
The rows sit in a month of their own, so the merge rewrites only them. Skips without
LOOM_CH_HOST."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest

from scripts.ops import materialize_partitions
from server.core.schema import build_check
from server.core.schema import chunks_text_index_merges as step
from server.core.table_settings import ENGINE_SQL, engine_params
from server.knowledge.domain.docset import DocSetFilter, docset_sql
from server.knowledge.store import lexical
from tests.integration._resources import unique_org

pytestmark = pytest.mark.destructive

NS = "docs"
MODEL = "merge-fixture"
DIM = 3072
# The month the rows are written in, and its partition: no other test writes it.
CREATED_AT = "2001-02-10 00:00:00"
PARTITION = "200102"
ROWS = 2000
NEEDLE = "zebranarwhal"
# A literal whose one whole inner token is the needle, between the spaces around it.
LITERAL = f" {NEEDLE} "


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import CHClient

    client = CHClient()
    await client.connect()
    yield client
    await client.disconnect()


@pytest.fixture
def merges(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[bool], None]]:
    """Set `knowledge_text_index_merges` and run the step as `loom migrate` does; the
    table's own value comes back at teardown."""
    from server.settings import settings

    (engine,) = ch_client.query(ENGINE_SQL, parameters=engine_params(step.TABLE)).result_rows[0]
    before = step.current(str(engine))

    def set_merges(on: bool) -> None:
        monkeypatch.setattr(settings, "knowledge_text_index_merges", on)
        assert step.apply(ch_client, lambda stmt: {"alter_sync": 2}) == 0
        assert step.pending(ch_client) is None

    yield set_merges
    ch_client.command(step.statement(before), settings={"alter_sync": 2})


async def _write(ch: Any, org: str, batch: str, *, needle_rows: int) -> None:
    """`ROWS` chunks of one batch, one insert: one part. The first `needle_rows` by key
    hold the needle, so they sit in the first granule of the batch."""
    await ch.execute(
        f"""
        INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context,
            doc_version, embedding_model, embedding_dim, embedding, created_at)
        SELECT {{org:String}}, {{ns:String}},
            concat('kb://', {{batch:String}}, '/', leftPad(toString(number), 5, '0')), 0,
            concat('alpha ', if(number < {int(needle_rows)}, {{needle:String}}, 'hay'),
                   ' word', toString(number)),
            'Runbook', 1, {{model:String}}, {DIM},
            arrayWithConstant({DIM}, toBFloat16(0.1)), {{at:DateTime}}
        FROM numbers({ROWS})
        """,
        params={
            "org": org,
            "ns": NS,
            "batch": batch,
            "needle": NEEDLE,
            "model": MODEL,
            "at": CREATED_AT,
        },
        settings={"async_insert": 0},
    )


def _merge(ch_client: Any) -> None:
    """One part for the month."""
    ch_client.command(
        f"OPTIMIZE TABLE loom.chunks PARTITION ID '{PARTITION}' FINAL", settings={"alter_sync": 2}
    )
    parts = ch_client.query(
        "SELECT count() FROM system.parts WHERE active AND database = currentDatabase() "
        "AND table = 'chunks' AND partition_id = {p:String}",
        parameters={"p": PARTITION},
    ).result_rows[0][0]
    assert parts == 1


def _lacking(ch_client: Any, partition: str | None = PARTITION) -> dict[str, int]:
    """Index name -> the active parts of the month, or of the table with None, that lack
    it, by `build_check`'s probe."""
    out = {}
    for name, column in step.CHUNKS_TEXT_INDEXES.items():
        sql = build_check.index_probe_sql(step.TABLE, column, in_partition=partition is not None)
        bound = None if partition is None else {"partition": partition}
        rows = ch_client.query(sql, parameters=bound).result_rows
        out[name] = build_check.parts_lacking_index("\n".join(str(r[0]) for r in rows), name)
    return out


# The skip step that applies the AND and OR of every skip index's answer: the token
# guard's OR over two columns prunes there, where neither index step alone can.
COMBINED = "<Combined skip indexes>"


def _granules(rows: list[dict[str, Any]], index: str) -> tuple[int, int]:
    """(initial, selected) granules of the skip step named `index` in the plan an
    `EXPLAIN json = 1, indexes = 1` answered with `rows`."""
    stack = [p["Plan"] for p in json.loads("\n".join(str(v) for r in rows for v in r.values()))]
    while stack:
        node = stack.pop()
        for found in node.get("Indexes") or []:
            if found.get("Type") == "Skip" and found.get("Name") == index:
                return int(found["Initial Granules"]), int(found["Selected Granules"])
        stack.extend(node.get("Plans") or [])
    raise AssertionError(f"the plan reads no {index} step")


async def _literal_granules(ch: Any, org: str) -> tuple[int, int]:
    """(initial, selected) granules of the `content_text` step in the plan of the
    literal filter `contains: LITERAL` over the org's namespace."""
    terms, params = docset_sql(DocSetFilter(contains=LITERAL))
    where = " AND ".join(["org = {org:String}", "namespace = {ns:String}", *terms])
    rows = await ch.query_all(
        f"EXPLAIN json = 1, indexes = 1 SELECT source_uri FROM loom.chunks WHERE {where}",
        {**params, "org": org, "ns": NS},
    )
    return _granules(rows, "content_text")


class _Explained:
    """A client that sends each statement as `EXPLAIN json = 1, indexes = 1` and keeps
    its plan."""

    def __init__(self, ch: Any) -> None:
        self.ch = ch
        self.plans: list[list[dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> list[dict[str, Any]]:
        explain = f"EXPLAIN json = 1, indexes = 1 {sql}"
        self.plans.append(await self.ch.query_all(explain, params, settings=settings))
        return []


async def _guard_granules(ch: Any, org: str) -> tuple[int, int]:
    """(initial, selected) granules of the combined skip step in the plan of the ranked
    lexical statement for the needle over the org's namespace, which only the token
    guard names a text index in."""
    where = [
        "org = {org:String}",
        "namespace IN {nss:Array(String)}",
        "embedding_model = {model:String}",
    ]
    params = {
        "org": org,
        "nss": [NS],
        "model": MODEL,
        "toks": [NEEDLE],
        "idfs": [1.0],
        "avgdl": 4.0,
    }
    explained = _Explained(ch)
    await lexical.ranked(explained, where, params, window=50)
    (plan,) = explained.plans
    return _granules(plan, COMBINED)


async def _page(ch: Any, org: str) -> list[str]:
    """The addresses of the ranked lexical leg's page for the needle, under the literal
    and `match: "all"`, in its order."""
    from server.knowledge.app import bm25 as knowledge_bm25
    from server.knowledge.app import lexical_leg
    from server.knowledge.app.search import HybridSearchQuery

    tokens = [NEEDLE]
    avgdl, idfs = await knowledge_bm25.lexical_stats(
        ch, org=org, namespaces=[NS], embedding_model=MODEL, tokens=tokens
    )
    q = HybridSearchQuery(
        org=org,
        namespaces=(NS,),
        embedding_model=MODEL,
        query_vec=[0.1] * DIM,
        top_k=50,
        tokens=tokens,
        idfs=idfs,
        avgdl=avgdl,
        every_token=["alpha"],
        docset=DocSetFilter(contains=LITERAL),
    )
    page = await lexical_leg.rank(q, ch=ch)
    return [h.source_uri for h in page.hits]


async def test_merges_keep_both_indexes_only_with_the_setting_on(
    ch: Any, ch_client: Any, merges: Callable[[bool], None]
) -> None:
    """Fails when a merge with the setting on leaves out an index, when a literal filter
    or the ranking's token guard reads every granule of the merged part there, when the
    setting off leaves an index on a merged part, or when the ranked page differs between
    the two states or holds another org's chunk."""
    org, other = unique_org("text-merges"), unique_org("text-merges-other")
    merges(True)
    for batch in ("b0", "b1", "b2"):
        await _write(ch, org, batch, needle_rows=20 if batch == "b0" else 0)
    await _write(ch, other, "other", needle_rows=ROWS)
    _merge(ch_client)
    assert _lacking(ch_client) == {"content_text": 0, "context_text": 0}
    for granules in (_literal_granules, _guard_granules):
        initial, selected = await granules(ch, org)
        assert 0 < selected < initial, granules.__name__
    # The turn-on procedure's builds, for the parts merged before the change.
    args = ["--table", "chunks", "--poll-s", "0.2", "--yes"]
    for index in step.CHUNKS_TEXT_INDEXES:
        assert materialize_partitions.main([*args, "--index", index], ch=ch_client) == 0
    assert _lacking(ch_client, None) == {"content_text": 0, "context_text": 0}
    kept = await _page(ch, org)
    assert len(kept) == 20 and all(uri.startswith("kb://b0/") for uri in kept)

    merges(False)
    await _write(ch, org, "b3", needle_rows=0)
    _merge(ch_client)
    assert _lacking(ch_client) == {"content_text": 1, "context_text": 1}
    for granules in (_literal_granules, _guard_granules):
        initial, selected = await granules(ch, org)
        assert selected == initial, granules.__name__
    assert await _page(ch, org) == kept
    theirs = await _page(ch, other)
    assert len(theirs) == 50 and all(uri.startswith("kb://other/") for uri in theirs)
