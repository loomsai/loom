"""The retired-version purge against a live Loom and ClickHouse: a namespace of 2,000
imported documents, each with two retired versions and a live one, is purged while
searches read it.

The documents are copies of one document the server wrote, made in ClickHouse, so every
chunk carries that document's vector and a search for its text finds each of them at
distance 0. A search scoped to one address therefore returns every chunk of it a
reader counts as live: a retired version that became live and a live chunk that went
both change its answer. Eight searches run after the chunk delete of every list of
versions and eight before the delete of its retirement rows, where the other order of
the deletes shows retired versions as live, and eight more after the pass. The view
wrote the copies' postings: the pass removes those of the versions it deletes.

The pass is driven by calling it, on the test's own organization: its walk reads every
organization's retired versions, and the client it is given drops the others' rows.
"""

from __future__ import annotations

import asyncio
import sys
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.core.datetimes import naive_utc_now  # noqa: E402
from server.knowledge.domain.live_chunks import live_chunk_sql  # noqa: E402
from server.knowledge.store import retired_purge as store  # noqa: E402
from server.knowledge.workers import retired_purge as worker  # noqa: E402
from tests.integration._resources import past_rate_limit, unique_org  # noqa: E402

ORG = unique_org("kpurge")
DOCS = 2000
SEARCHES = 8
WINDOW_S = 7 * 86400
SEED, TEXT = "seed/handbook.md", "Teal giraffes graze the north ridge at dawn."


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


def _load(ch_client: Any, ns: str) -> int:
    """Copy the seed document into `DOCS` imported documents written an hour ago, each
    with a live version (the seed's own stamp) and two retired 30 days ago; the live
    stamp."""
    params = {"org": ORG, "ns": ns, "seed": SEED, "docs": DOCS}
    seed = "org = {org:String} AND namespace = {ns:String} AND source_uri = {seed:String}"
    uri = "concat('doc/', leftPad(toString(d), 5, '0'))"
    live = int(
        ch_client.query(
            f"SELECT max(doc_version) FROM loom.chunks WHERE {seed}", parameters=params
        ).result_rows[0][0]
    )
    # A copy's row is stamped an hour before the seed's: a pass leaves the versions of a
    # document written in its last minutes, which a restore may have made live.
    ch_client.command(
        f"INSERT INTO loom.documents SELECT s.* REPLACE ({uri} AS source_uri, "
        "generateUUIDv4() AS doc_id, 'imported' AS source_class, "
        "toUInt64(s.version - 3600000000000) AS version) "
        f"FROM (SELECT * FROM loom.documents FINAL WHERE {seed}) AS s "
        "CROSS JOIN (SELECT number AS d FROM numbers({docs:UInt32})) AS n",
        parameters=params,
    )
    ch_client.command(
        f"INSERT INTO loom.chunks SELECT s.* REPLACE ({uri} AS source_uri, "
        "'imported' AS source_class, toUInt64(v) AS doc_version, "
        "if(v = {live:UInt64}, 'live', 'retired') AS content) "
        f"FROM (SELECT * FROM loom.chunks WHERE {seed} AND doc_version = {{live:UInt64}}) AS s "
        "CROSS JOIN (SELECT number AS d FROM numbers({docs:UInt32})) AS n "
        "CROSS JOIN (SELECT arrayJoin([{live:UInt64} - 2, {live:UInt64} - 1, {live:UInt64}]) "
        "AS v) AS versions",
        parameters={**params, "live": live},
    )
    ch_client.command(
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        "doc_version, superseded_at) SELECT DISTINCT org, namespace, embedding_model, "
        "source_uri, doc_version, now() - toIntervalDay(30) FROM loom.chunks "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND startsWith(source_uri, 'doc/') AND doc_version < {live:UInt64}",
        parameters={**params, "live": live},
    )
    return live


def _counts(ch_client: Any, ns: str) -> dict[str, int]:
    """The copies' chunk rows, the ones a reader counts as live, and their retirement
    rows."""
    scope = "org = {org:String} AND namespace = {ns:String} AND startsWith(source_uri, 'doc/')"
    params = {"org": ORG, "ns": ns}

    def one(sql: str) -> int:
        return int(ch_client.query(sql, parameters=params).result_rows[0][0])

    return {
        "chunks": one(f"SELECT count() FROM loom.chunks WHERE {scope}"),
        "live": one(
            f"SELECT count() FROM loom.chunks WHERE {scope} AND {live_chunk_sql(namespace='ns')}"
        ),
        "retired": one(f"SELECT count() FROM loom.chunk_supersessions FINAL WHERE {scope}"),
        # The chunk rows of the copies' postings, one a chunk.
        "postings": one(f"SELECT count() FROM loom.chunk_terms FINAL WHERE {scope} AND term = ''"),
    }


class _OwnOrg:
    """The server's client for a pass over one organization, this file's unless `org`
    names another: the walk's rows of other organizations are dropped, and `between`
    runs after the chunk delete of each list of versions and again after the last
    delete of its postings, before the delete of its retirement rows."""

    def __init__(self, ch: Any, between: Any, org: str = ORG) -> None:
        self._ch, self._between, self._org = ch, between, org
        self.deletes: list[str] = []
        self._uris: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ch, name)

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await self._ch.query_all(sql, params=params, **kw)
        if "FROM loom.chunk_supersessions FINAL" in sql:
            return [r for r in rows if r["org"] == self._org]
        return rows

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        assert params is not None and params["org"] == self._org
        await self._ch.execute(sql, params=params, **kw)
        table = sql.split()[2]
        self.deletes.append(table)
        if table == "loom.chunks":
            self._uris = [uri for _, uri, _ in params["rows"]]
        # The postings' second delete is the one that is not waited for.
        if table == "loom.chunks" or "lightweight_deletes_sync = 0" in sql:
            await self._between(self._uris)


async def _settled(ch: Any, deadline_s: float = 120.0) -> None:
    """Wait until no mutation of the chunks, their postings or the retirement rows is
    unfinished: another test's, or the pass's own last delete of postings, which it does
    not wait for."""
    end = time.monotonic() + deadline_s
    while await store.unfinished_mutations(ch):
        assert time.monotonic() < end, "a mutation of the purged tables stays unfinished"
        await asyncio.sleep(0.5)


async def _purge(ch: Any) -> worker.Purged:
    """One pass from the organization's first key; a pass that another test's mutation
    of the purged tables ended is run again once that mutation is done."""
    result = worker.Purged(after=(ORG, "", "", "", 0))
    for _ in range(20):
        result = await worker.purge(ch, now=naive_utc_now(), window_s=WINDOW_S, after=result.after)
        if result.stopped != "mutation":
            break
        await _settled(ch)
    await _settled(ch)
    return result


@pytest.mark.asyncio
async def test_a_search_during_a_purge_serves_only_live_versions(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, ch: Any
) -> None:
    ns = f"kp-{uuid.uuid4().hex[:6]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject="writer")
    headers = {"Authorization": f"Bearer {token}"}
    base = {"org": ORG, "namespace": ns}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        r = await c.post(
            "/v1/knowledge.add",
            json={**base, "source_uri": SEED, "content": TEXT},
            headers=headers,
        )
        assert r.status_code == 200, r.text[:400]
        live = _load(ch_client, ns)
        assert _counts(ch_client, ns) == {
            "chunks": 3 * DOCS,
            "live": DOCS,
            "retired": 2 * DOCS,
            "postings": 3 * DOCS,
        }

        async def served(uri: str) -> list[str]:
            """What a search for the shared text returns of one address."""
            body = {
                **base,
                "query": TEXT,
                "uri_prefix": [uri],
                "search_mode": "semantic",
                "namespace_scope": "this",
                "collapse_sections": False,
                "top_k": 10,
            }
            r = await past_rate_limit(
                lambda: c.post("/v1/knowledge.search", json=body, headers=headers)
            )
            assert r.status_code == 200, r.text[:400]
            return [h["content"] for h in r.json()["results"] if h["source_uri"] == uri]

        searched: list[str] = []

        async def search(uris: list[str]) -> None:
            """Eight searches at once, at addresses spread over `uris`."""
            picked = [uris[i * len(uris) // SEARCHES] for i in range(SEARCHES)]
            answers = await asyncio.gather(*(served(uri) for uri in picked))
            searched.extend(picked)
            # Each address serves its live chunk and nothing else: no retired version,
            # and the live chunk is not gone.
            assert dict(zip(picked, answers, strict=True)) == {uri: ["live"] for uri in picked}

        own = _OwnOrg(ch, search)
        result = await _purge(own)

        every = [f"doc/{d:05d}" for d in range(DOCS)]
        await search(every)

    assert (result.stopped, result.swept, result.purged) == ("", True, 2 * DOCS)
    assert result.postings_kept == 0
    # Each list of versions: its chunks, its postings (term rows, then every row), its
    # retirement rows. The searches ran after the first and before the last.
    part = ["loom.chunks", "loom.chunk_terms", "loom.chunk_terms", "loom.chunk_supersessions"]
    assert own.deletes == part * result.deletes
    assert 1 <= result.deletes <= worker.MAX_DELETES
    assert len(searched) == SEARCHES * (2 * result.deletes + 1)
    assert _counts(ch_client, ns) == {"chunks": DOCS, "live": DOCS, "retired": 0, "postings": DOCS}
    # The caller's own document, written through the API, keeps its chunk.
    seed = ch_client.query(
        "SELECT count() FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String}"
        " AND source_uri = {seed:String} AND doc_version = {live:UInt64}",
        parameters={"org": ORG, "ns": ns, "seed": SEED, "live": live},
    ).result_rows[0][0]
    assert seed >= 1


@pytest.mark.asyncio
async def test_a_document_inside_the_window_or_a_callers_keeps_its_versions(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, ch: Any
) -> None:
    """The rules of the purge's two reads on the server's ClickHouse: a caller's document
    replaced long ago, an imported one replaced inside the window, and an imported one
    deleted 89 days ago keep every chunk; one deleted 91 days ago loses them."""
    ns = f"kp-{uuid.uuid4().hex[:6]}"
    now = naive_utc_now().replace(microsecond=0)
    old = now - timedelta(days=30)
    cases = {
        # address: (class, the document's delete time, when version 1 was retired, kept)
        "caller": ("asserted", None, old, True),
        "young": ("imported", None, now - timedelta(days=6), True),
        "restorable": ("imported", now - timedelta(days=89), now - timedelta(days=89), True),
        "deleted": ("imported", now - timedelta(days=91), now - timedelta(days=91), False),
        "replaced": ("imported", None, old, False),
    }
    await ch.insert(
        "loom.documents",
        [
            dict(
                org=ORG,
                namespace=ns,
                source_uri=uri,
                content="text",
                tags=[],
                version=2,
                superseded_at=deleted,
                source_class=cls,
            )
            for uri, (cls, deleted, _, _) in cases.items()
        ],
    )
    ch_client.command(
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, tags, "
        "embedding_model, doc_version, embedding) SELECT {org:String}, {ns:String}, uri, 0, "
        "'v1', [], 'embed-a', 1, arrayWithConstant(3072, 0.1) "
        "FROM (SELECT arrayJoin({uris:Array(String)}) AS uri)",
        parameters={"org": ORG, "ns": ns, "uris": list(cases)},
    )
    await ch.insert(
        "loom.chunk_supersessions",
        [
            dict(
                org=ORG,
                namespace=ns,
                embedding_model="embed-a",
                source_uri=uri,
                doc_version=1,
                superseded_at=retired,
            )
            for uri, (_, _, retired, _) in cases.items()
        ],
    )

    async def nothing(uris: list[str]) -> None:
        return None

    result = await _purge(_OwnOrg(ch, nothing))

    assert (result.swept, result.purged, result.kept) == (True, 2, 2)
    stored = {
        table: {
            row[0]
            for row in ch_client.query(
                f"SELECT source_uri FROM loom.{table} WHERE org = {{org:String}} "
                "AND namespace = {ns:String}",
                parameters={"org": ORG, "ns": ns},
            ).result_rows
        }
        for table in ("chunks", "chunk_supersessions")
    }
    kept = {uri for uri, case in cases.items() if case[3]}
    assert stored == {"chunks": kept, "chunk_supersessions": kept}
