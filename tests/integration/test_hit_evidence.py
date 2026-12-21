# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""The evidence fields of a search hit, against a running server and its ClickHouse: every
`knowledge.search` hit and every document hit of `search.query` carries each field, no
served time is earlier than 1971, a hit says which legs matched it and what ranked it, a
reranked hit carries the reranker's score, a chat hit names the author of each passage it
cites, a copy a source's worker uploaded names its origin, an admin's grade of a source
shows on the next search without writing any chunk again, and a replaced document's or an
archived source's hit says so in its lifecycle. The reranker and archive cases run the
real router in this process (`tests/integration/_archived.py`)."""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration._archived import (  # noqa: F401 — fixture reuse
    OLD,
    archived,
    post,
    served,
    token,
)
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "docs"
FIELDS = {
    "ref",
    "created_at",
    "authority",
    "evidence",
    "matched_by",
    "text_range",
    "rerank_score",
    "ranked_by",
    "synced_from",
    "next",
}
ROTA = "The quillfeather lamp is trimmed at dusk by the keeper on watch."
TIDES = "The marrowgate sluice opens two hours before the spring tide."
EPOCH = "Nobody recorded when the bellstone ledger was first opened."
ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")


def _post(base: str, op: str, body: dict[str, Any], token: str = "") -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    r = httpx.post(f"{base}/v1/{op}", json=body, headers=headers, timeout=120)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


def _times(value: Any) -> Iterator[str]:
    """Every string in `value` that reads as an ISO 8601 time."""
    if isinstance(value, dict):
        for v in value.values():
            yield from _times(v)
    elif isinstance(value, list):
        for v in value:
            yield from _times(v)
    elif isinstance(value, str) and ISO.match(value):
        yield value


def _written(base: str, org: str) -> None:
    """Three documents of the caller's own: one whose source names when it was created,
    one whose source sent the epoch for that time, one that names none."""
    at = {"org": org, "namespace": NS}
    created = {"source_created_at": "2030-03-04T05:06:07Z"}
    _post(
        base,
        "knowledge.add",
        {**at, "source_uri": "docs/rota.md", "content": ROTA, "metadata": created},
    )
    epoch = {"source_created_at": "1970-01-01T00:00:00Z"}
    _post(
        base,
        "knowledge.add",
        {**at, "source_uri": "docs/ledger.md", "content": EPOCH, "metadata": epoch},
    )
    _post(base, "knowledge.add", {**at, "source_uri": "docs/tides.md", "content": TIDES})


def _hits(base: str, org: str, **body: Any) -> dict[str, dict[str, Any]]:
    request = {"org": org, "namespace": NS, "namespace_scope": "this", "top_k": 10, **body}
    found = _post(base, "knowledge.search", request)
    return {hit["source_uri"]: hit for hit in found["results"]}


def test_every_hit_carries_every_evidence_field(control_plane_url: str) -> None:
    """Fails when a hit lacks a field, when its ref changes between two searches, when
    `created_at` is not the source's time in UTC, when an epoch or anything before 1971
    is served as a time, when the range does not place the hit's text in what
    `knowledge.get` serves, or when `search.query`'s document hits drop the fields."""
    org = unique_org("hit-evidence")
    _written(control_plane_url, org)
    query = "quillfeather lamp bellstone ledger marrowgate sluice"
    hits = _hits(control_plane_url, org, query=query)
    assert set(hits) == {"docs/rota.md", "docs/ledger.md", "docs/tides.md"}
    for uri, hit in hits.items():
        assert FIELDS <= set(hit), (uri, sorted(FIELDS - set(hit)))
        assert hit["evidence"] == "discovery" and hit["authority"] == "unrated"
        assert hit["ref"].startswith("doc:") and hit["synced_from"] is None
        assert hit["next"] == {
            "op": "knowledge.get",
            "arguments": {"source_uri": uri, "namespace": NS},
        }
        assert hit["ranked_by"] == "fusion" and hit["rerank_score"] is None
        assert all(t >= "1971" for t in _times(hit)), (uri, list(_times(hit)))
        whole = _post(
            control_plane_url, "knowledge.get", {"org": org, "namespace": NS, "source_uri": uri}
        )
        span = hit["text_range"]
        assert whole["content"][span["char_start"] : span["char_end"]] == hit["content"]
        assert (span["line_start"], span["line_end"]) == (1, 1)
    created = {uri: hit["created_at"] for uri, hit in hits.items()}
    assert created == {
        "docs/rota.md": "2030-03-04T05:06:07+00:00",
        "docs/ledger.md": None,
        "docs/tides.md": None,
    }
    again = _hits(control_plane_url, org, query=query)
    assert {u: h["ref"] for u, h in again.items()} == {u: h["ref"] for u, h in hits.items()}

    both = _post(
        control_plane_url,
        "search.query",
        {"org": org, "namespace": NS, "query": query, "namespace_scope": "this"},
    )
    documents = both["knowledge"]["results"]
    assert documents and all(FIELDS <= set(hit) for hit in documents)
    assert {h["ref"] for h in documents} <= {h["ref"] for h in hits.values()}


def test_a_hit_says_which_legs_matched_it_and_what_ranked_it(control_plane_url: str) -> None:
    """Fails when a word match claims its meaning matched or the other way round, when a
    literal request does not list `literal` first, when a hit ranked without a reranker
    names one, or when a search ordered by date claims a ranking."""
    org = unique_org("hit-matched-by")
    _written(control_plane_url, org)
    words = _hits(control_plane_url, org, query="quillfeather", search_mode="lexical")
    assert words["docs/rota.md"]["matched_by"] == ["words"]
    meaning = _hits(control_plane_url, org, query=ROTA, search_mode="semantic")
    assert meaning["docs/rota.md"]["matched_by"] == ["meaning"]
    literal = _hits(control_plane_url, org, query="quillfeather", contains="trimmed at dusk")
    assert set(literal) == {"docs/rota.md"}
    assert literal["docs/rota.md"]["matched_by"][0] == "literal"
    plain = _hits(control_plane_url, org, query="sluice spring tide", rerank="none")
    assert plain and {h["ranked_by"] for h in plain.values()} == {"fusion"}
    dated = _hits(control_plane_url, org, query="sluice", order="recent", search_mode="lexical")
    assert set(dated) == {"docs/tides.md"}
    assert (dated["docs/tides.md"]["ranked_by"], dated["docs/tides.md"]["matched_by"]) == (
        None,
        ["words"],
    )


def test_a_replaced_document_s_hit_names_its_replacer_and_reads_superseded(
    control_plane_url: str,
) -> None:
    """Fails when the hit of a document a live document replaces does not name the
    replacer, or its lifecycle does not read `superseded`."""
    org = unique_org("hit-replaced")
    at = {"org": org, "namespace": NS}
    old, new = "docs/rota-2029.md", "docs/rota.md"
    _post(control_plane_url, "knowledge.upsert", {**at, "source_uri": old, "content": ROTA})
    rewritten = ROTA.replace("at dusk", "an hour after dusk")
    replacing = {**at, "source_uri": new, "content": rewritten, "replaces": [old]}
    _post(control_plane_url, "knowledge.upsert", replacing)
    hits = _hits(control_plane_url, org, query="quillfeather lamp keeper")
    assert FIELDS <= set(hits[old])
    assert hits[old]["replaced_by"]["source_uri"] == new
    assert hits[old]["use_guidance"]["lifecycle"]["status"] == "superseded"
    assert hits[new]["use_guidance"]["lifecycle"]["status"] == "current"


async def test_an_archived_source_s_hit_says_so_in_its_lifecycle_alone(
    served: Any, mint_test_token: Any
) -> None:
    """Fails when the hit of an archived source's document does not read `archived` in
    its lifecycle, or carries an `archived` field of its own beside it."""
    world = await archived(served, mint_test_token, "hit-archived")
    reader = token(mint_test_token, world.org, [world.a], "viewer")
    body = {"org": world.org, "namespace": world.a, "query": f"{world.word} runbook"}
    r = await post(served, reader, "knowledge.search", body)
    assert r.status_code == 200, r.text[:500]
    (hit,) = [h for h in r.json()["results"] if h["source_uri"].endswith(f"/{OLD}")]
    assert FIELDS <= set(hit)
    assert hit["use_guidance"]["lifecycle"]["status"] == "archived"
    assert "archived" not in hit


async def test_a_reranked_hit_carries_its_score_and_names_its_reranker(
    served: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a hit the reranker ordered does not carry the score the reranker gave it
    or name the reranker, or when a hit past the reranker's head claims either."""
    from server.memory.app import rerank as rerank_mod
    from server.settings import settings

    async def scored(url: str, body: dict[str, Any], headers: Any) -> httpx.Response:
        """The reranker: the candidates in reverse, each scored by its place."""
        ranked = [
            {"memory_key": c["memory_key"], "namespace": c["namespace"], "rank_score": float(i)}
            for i, c in enumerate(body["candidates"])
        ]
        return httpx.Response(
            200, json={"ranked": ranked[::-1]}, request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(
        type(settings), "rerank_endpoint_map", lambda self: {"acme": "https://rerank.example"}
    )
    monkeypatch.setattr(settings, "knowledge_search_rerank_top", 2)
    monkeypatch.setattr(rerank_mod, "_post", scored)
    org, ns = unique_org("hit-rerank"), f"hr-{uuid.uuid4().hex[:8]}"
    writer = token(mint_test_token, org, [ns], "writer")
    for uri, text in (("docs/rota.md", ROTA), ("docs/tides.md", TIDES), ("docs/ledger.md", EPOCH)):
        body = {"org": org, "namespace": ns, "source_uri": uri, "content": text}
        added = await post(served, writer, "knowledge.add", body)
        assert added.status_code == 200, added.text[:300]
    reader = token(mint_test_token, org, [ns], "viewer")
    search = {
        "org": org,
        "namespace": ns,
        "namespace_scope": "this",
        "query": "quillfeather lamp marrowgate sluice bellstone ledger",
        "rerank": "acme",
    }
    r = await post(served, reader, "knowledge.search", search)
    assert r.status_code == 200, r.text[:500]
    found = r.json()
    assert found["reranked_by"] == "acme"
    assert [(h["ranked_by"], h["rerank_score"]) for h in found["results"]] == [
        ("rerank:acme", 1.0),
        ("rerank:acme", 0.0),
        ("fusion", None),
    ]


@pytest.mark.asyncio
async def test_a_chat_hit_names_the_author_of_each_passage_it_cites(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a hit of a thread two members wrote does not name each passage's
    author, when it was said and its message link, or does not count them; or when the
    thread's hit does not name the chat source and kind it was synced from."""
    from tests.integration._in_process import stores
    from tests.integration.test_discussion_turns import _write_alert

    org, ns = unique_org("hit-authors"), f"ha-{uuid.uuid4().hex[:8]}"
    async with stores():
        uri = await _write_alert(org, ns)
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic")
    search = {"org": org, "namespace": ns, "query": "disk usage looking into it"}
    found = _post(control_plane_url, "knowledge.search", search, viewer)
    (hit,) = [h for h in found["results"] if h["source_uri"] == uri]
    authors = hit["locator"]["authors"]
    assert [a["name"] for a in authors] == ["Monitor", "Ana Lima"]
    assert hit["locator"]["authors_total"] == 2
    said = [datetime.fromisoformat(a["at"]) for a in authors]
    assert said == [
        datetime(2026, 12, 3, 14, 2, tzinfo=UTC),
        datetime(2026, 12, 3, 14, 9, tzinfo=UTC),
    ]
    links = [t["permalink"] for t in hit["discussion"]["turns"]]
    assert [a["permalink"] for a in authors] == links and all(links)
    assert (hit["synced_from"]["name"], hit["synced_from"]["kind"]) == ("chat", "slack")
    assert hit["synced_from"]["synced_at"] == ""


def test_a_worker_copy_names_its_origin_and_its_grade_shows_on_the_next_search(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a copy a source's worker uploaded does not name its source, the reader
    that read it, the host's id and the time its source was last verified; or when an
    admin's grade of the source does not show on the next search, or costs any chunk or
    vector row written again."""
    from tests.integration.test_source_worker_turn_ch import (
        HOME,
        HOST,
        _assigned,
        _claimed,
        _hit,
        _shown,
        _upload,
    )
    from tests.integration.test_source_worker_turn_ch import _post as post

    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "hit-origin"
    )
    member = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": HOME}
    turn = _claimed(control_plane_url, worker, org)
    mine = {**at, "name": "notes", "claim": turn["claim"]}
    text = "# Tide tables\n\nThe marrowgate sluice opens two hours before the spring tide."
    put = post(
        control_plane_url,
        worker,
        "knowledge.source.worker.put",
        {**mine, **_upload("page-1", text)},
    )
    assert put.status_code == 200, put.text[:300]
    uri = put.json()["source_uri"]
    done = {**mine, "seq": 1, "done": True, "listing": "complete", "counts": {"listed": 1}}
    committed = post(control_plane_url, worker, "knowledge.source.worker.commit", done)
    assert committed.status_code == 200, committed.text[:300]
    verified = _shown(control_plane_url, member, org)["verified_at"]
    query = "marrowgate sluice spring tide"
    hit = _hit(control_plane_url, member, org, query, uri)
    assert hit["synced_from"]["kind"] == "pages"
    assert (hit["synced_from"]["document_id"], hit["synced_from"]["synced_at"]) == (
        "page-1",
        verified,
    )
    assert hit["authority"] == "unrated"

    def rows(table: str) -> int:
        statement = (
            f"SELECT count() FROM {table} WHERE org = {{org:String}} AND namespace = {{ns:String}}"
        )
        return int(
            ch_client.query(statement, parameters={"org": org, "ns": HOME}).result_rows[0][0]
        )

    before = (rows("loom.chunks"), rows("loom.chunk_vectors"))
    admin = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    graded = post(
        control_plane_url,
        admin,
        "knowledge.source.update",
        {**at, "name": "notes", "authority": "primary"},
    )
    assert graded.status_code == 200, graded.text[:300]
    assert _hit(control_plane_url, member, org, query, uri)["authority"] == "primary"
    assert (rows("loom.chunks"), rows("loom.chunk_vectors")) == before
