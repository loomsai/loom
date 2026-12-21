"""knowledge.search and knowledge.list filter by a document's date and search can
require every tag or leave tagged documents out, against a running server and its
ClickHouse: the bounds are inclusive, a document without a source date is filtered by
its write time, a filtered search fills its page from the documents inside the range
or outside the excluded tags, an empty range is refused,
and while documents are rewritten across the boundary no search returns a chunk dated
outside what it asked for."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "docs"
SINCE = "2024-03-01T12:00:00+00:00"
UNTIL = "2024-03-31T12:00:00+00:00"
BEFORE = "2024-03-01T11:59:59+00:00"
AFTER = "2024-03-31T12:00:01+00:00"
INSIDE = "2024-03-15T00:00:00+00:00"

# Every chunk row of the org, live or retired: the revision it was written as and the
# date its statement term reads.
_CHUNK_DATES = (
    "SELECT source_uri, JSONExtractUInt(chunk_metadata, 'revision'), dated_at"
    " FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String}"
)


async def _post(c: httpx.AsyncClient, op: str, org: str, **body: Any) -> httpx.Response:
    return await c.post(f"/v1/{op}", json={"org": org, "namespace": NS, **body})


async def _op(c: httpx.AsyncClient, op: str, org: str, **body: Any) -> dict[str, Any]:
    r = await _post(c, op, org, **body)
    assert r.status_code == 200, r.text
    return dict(r.json())


def _entry(uri: str, **fields: Any) -> dict[str, Any]:
    text = f"The deploy window for service {uri} opens after the freeze."
    return {"source_uri": uri, "title": uri, "content": text, **fields}


async def _write(c: httpx.AsyncClient, org: str, entries: list[dict[str, Any]]) -> None:
    """Write or replace the documents in one call: one draw on the namespace's write
    bucket however many documents it carries."""
    answer = await _op(c, "knowledge.bulk_add", org, entries=entries, replace=True)
    assert "ignored_args" not in answer, answer["ignored_args"]


async def _search(c: httpx.AsyncClient, org: str, **body: Any) -> list[dict[str, Any]]:
    answer = await _op(
        c,
        "knowledge.search",
        org,
        query="deploy window after the freeze",
        namespace_scope="this",
        rerank="none",
        **body,
    )
    assert "ignored_args" not in answer, answer["ignored_args"]
    return list(answer["results"])


async def _listed(c: httpx.AsyncClient, org: str, **body: Any) -> set[str]:
    answer = await _op(c, "knowledge.list", org, fields=["source_uri"], **body)
    assert "ignored_args" not in answer, answer["ignored_args"]
    return {row["source_uri"] for row in answer["rows"]}


def _uris(hits: list[dict[str, Any]]) -> set[str]:
    return {hit["source_uri"] for hit in hits}


@pytest.mark.asyncio
async def test_search_and_list_keep_the_documents_dated_inside_the_range(
    control_plane_url: str,
) -> None:
    """Fails when a bound is exclusive, when a document without a source date is dropped
    or a dated one is judged by its write time, when a filtered search returns a short
    page because the filter ran after the ranking, or when a range that matches nothing
    is an error."""
    org = unique_org("date-filters")
    dated = {
        "before": BEFORE,
        "at-since": SINCE,
        "at-until": UNTIL,
        "after": AFTER,
        **{f"inside-{i}": INSIDE for i in range(4)},
        **{f"outside-{i}": "2019-01-01T00:00:00+00:00" for i in range(8)},
    }
    inside = {"at-since", "at-until", *(f"inside-{i}" for i in range(4))}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        started = datetime.now(UTC) - timedelta(seconds=5)
        await _write(
            c,
            org,
            [*(_entry(uri, source_modified_at=at) for uri, at in dated.items()), _entry("undated")],
        )
        bounds = {"since": SINCE, "until": UNTIL}

        # Six of seventeen documents are inside the range and a page of five is asked
        # for: every hit is inside it and the page is full.
        hits = await _search(c, org, top_k=5, **bounds)
        assert len(hits) == 5 and _uris(hits) <= inside
        assert _uris(await _search(c, org, top_k=20, **bounds)) == inside
        assert await _listed(c, org, **bounds) == inside
        # A page of the list is cut after the filter too.
        page = await _op(c, "knowledge.list", org, limit=4, **bounds)
        assert len(page["rows"]) == 4 and page["next_cursor"]
        rest = await _op(c, "knowledge.list", org, limit=4, cursor=page["next_cursor"], **bounds)
        both = {row["source_uri"] for row in [*page["rows"], *rest["rows"]]}
        assert both == inside and rest["next_cursor"] is None

        # One bound alone leaves the other side open, and an offset names an instant.
        assert await _listed(c, org, until=BEFORE) == {
            "before",
            *(f"outside-{i}" for i in range(8)),
        }
        assert await _listed(c, org, since="2024-03-31T14:00:01+02:00", until=AFTER) == {"after"}

        # The undated document is filtered by when Loom wrote it.
        written = {"since": started.isoformat()}
        assert await _listed(c, org, **written) == {"undated"}
        assert _uris(await _search(c, org, top_k=20, **written)) == {"undated"}
        # `since_seconds` reads the write time and `since` the document's date: both apply.
        assert _uris(await _search(c, org, top_k=20, since_seconds=3600, **bounds)) == inside
        assert await _search(c, org, top_k=20, since_seconds=3600, since=AFTER, until=AFTER) != []
        tomorrow = (datetime.now(UTC) + timedelta(days=1)).isoformat()
        assert await _search(c, org, since_seconds=3600, since=tomorrow) == []

        # A range that holds no document answers an empty page.
        empty = {"since": "2022-01-01T00:00:00Z", "until": "2022-12-31T00:00:00Z"}
        assert await _search(c, org, **empty) == []
        assert await _listed(c, org, **empty) == set()


@pytest.mark.asyncio
async def test_until_before_since_and_a_bound_without_an_offset_are_refused(
    control_plane_url: str,
) -> None:
    """Fails when a swapped range answers an empty page, which reads as "no document",
    or a time without an offset is read in some zone."""
    org = unique_org("date-range-refused")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        for op, body in (("knowledge.search", {"query": "deploy"}), ("knowledge.list", {})):
            swapped = await _post(c, op, org, since=UNTIL, until=SINCE, **body)
            assert swapped.status_code == 422, swapped.text
            detail = swapped.json()["detail"]
            assert detail["code"] == "DATE_RANGE_EMPTY" and "swap" in detail["message"]
            naive = await _post(c, op, org, since="2024-03-01T12:00:00", **body)
            assert naive.status_code == 422, naive.text
            assert naive.json()["detail"]["code"] == "VALIDATION_FAILED"
            # One instant is a range.
            assert (await _post(c, op, org, since=SINCE, until=SINCE, **body)).status_code == 200


@pytest.mark.asyncio
async def test_search_requires_every_tag_as_written(control_plane_url: str) -> None:
    """Fails when the switch keeps the any-tag match, or matches a tag in another case."""
    org = unique_org("tags-every")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _write(
            c,
            org,
            [
                _entry("both", tags=["billing", "open"]),
                _entry("one", tags=["billing"]),
                _entry("other-case", tags=["Billing", "open"]),
            ],
        )
        asked = {"tags": ["billing", "open"], "top_k": 20}
        assert _uris(await _search(c, org, **asked, tags_every=True)) == {"both"}
        assert _uris(await _search(c, org, **asked)) == {"both", "one", "other-case"}


@pytest.mark.asyncio
async def test_search_leaves_out_an_excluded_tag_as_written(control_plane_url: str) -> None:
    """Fails when an excluded tag is matched in another case, applied after the ranking
    so that a page comes back short, ignored beside `tags`, or left out of a search
    ordered by date or of a search at a past record time."""
    org = unique_org("exclude-tags")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _write(
            c,
            org,
            [
                *(_entry(f"draft-{i}", tags=["draft"]) for i in range(8)),
                _entry("billing-draft", tags=["billing", "draft"]),
                _entry("other-case", tags=["Draft"]),
                _entry("billing", tags=["billing"]),
                *(_entry(f"kept-{i}") for i in range(3)),
            ],
        )
        kept = {"other-case", "billing", *(f"kept-{i}" for i in range(3))}
        left_out = {"exclude_tags": ["draft"]}

        # Nine of fourteen documents carry the tag and a page of five is asked for.
        assert _uris(await _search(c, org, top_k=5, **left_out)) == kept
        assert _uris(await _search(c, org, top_k=20, **left_out)) == kept
        assert _uris(await _search(c, org, top_k=20, tags=["billing"], **left_out)) == {"billing"}
        recent = await _search(c, org, top_k=20, search_mode="lexical", order="recent", **left_out)
        assert _uris(recent) == kept

        # A record time a second after the write, which a past-time read takes as settled.
        await asyncio.sleep(1.1)
        at = datetime.now(UTC).isoformat()
        assert _uris(await _search(c, org, top_k=20, known_as_of=at, **left_out)) == kept


@pytest.mark.asyncio
async def test_eight_filtered_searches_during_a_rewrite_of_the_range(
    control_plane_url: str, ch_client: Any
) -> None:
    """Twelve documents are rewritten four times, each write moving every document
    across the range's boundary, while eight filtered searches start one after another
    beside the writes. Each hit names the revision its chunk was written as, and that
    chunk's date is read back from the table: fails when a hit's date is outside the
    requested range."""
    org = unique_org("date-rewrite")
    uris = [f"doc-{i:02d}" for i in range(12)]
    bounds = {"since": SINCE, "until": UNTIL, "top_k": 20}

    def entries(round_: int) -> list[dict[str, Any]]:
        """Half the documents are inside the range, and each round flips every one."""
        return [
            _entry(uri, source_modified_at=INSIDE if (i + round_) % 2 == 0 else AFTER)
            for i, uri in enumerate(uris)
        ]

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        await _write(c, org, entries(0))

        async def rewrite() -> None:
            for round_ in range(1, 5):
                await _write(c, org, entries(round_))

        async def search(nth: int) -> list[dict[str, Any]]:
            await asyncio.sleep(nth * 0.15)
            return await _search(c, org, **bounds)

        answers = await asyncio.gather(rewrite(), *(search(nth) for nth in range(8)))
        served = [hit for hits in answers[1:] for hit in hits]
        settled = await _search(c, org, **bounds)

    low = datetime.fromisoformat(SINCE).replace(tzinfo=None)
    high = datetime.fromisoformat(UNTIL).replace(tzinfo=None)
    dates = {
        (uri, int(revision)): at.replace(tzinfo=None)
        for uri, revision, at in ch_client.query(
            _CHUNK_DATES, parameters={"org": org, "ns": NS}
        ).result_rows
    }
    assert len(dates) == 12 * 5, "every write of every document left its own chunk row"
    assert served, "the searches beside the writes returned hits"
    outside = [
        (hit["source_uri"], hit["revision"])
        for hit in served
        if not low <= dates[(hit["source_uri"], hit["revision"])] <= high
    ]
    assert outside == []
    # After the last round the documents inside the range are exactly the ones found.
    assert _uris(settled) == {uri for i, uri in enumerate(uris) if i % 2 == 0}
