"""`order` on knowledge.list against a running server and its ClickHouse: `recent`
lists by the document's date and the default by write time, each pages by its own
cursor, a cursor of the other order is refused with its code, and eight pagers beside a
writer are served no document twice."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration._resources import past_rate_limit, unique_org

NS = "docs"
OTHER = "docs-b"


async def _post(c: httpx.AsyncClient, op: str, org: str, **body: Any) -> httpx.Response:
    """The answer to `op`, sent again after a rate limit: these tests are about the order
    of a listing, not the pace of the calls."""
    return await past_rate_limit(
        lambda: c.post(f"/v1/{op}", json={"org": org, "namespace": NS, **body})
    )


async def _op(c: httpx.AsyncClient, op: str, org: str, **body: Any) -> dict[str, Any]:
    r = await _post(c, op, org, **body)
    assert r.status_code == 200, r.text
    answer = dict(r.json())
    assert "ignored_args" not in answer, answer["ignored_args"]
    return answer


def _day(n: int) -> str:
    return f"2024-03-{n:02d}T09:00:00+00:00"


def _entry(uri: str, at: str | None, text: str = "") -> dict[str, Any]:
    """A document dated `at` by its source (None: by its write time)."""
    entry: dict[str, Any] = {
        "source_uri": uri,
        "title": uri,
        "content": text or f"The harbour master assigns vessel {uri} a berth.",
    }
    if at is not None:
        entry["source_modified_at"] = at
    return entry


async def _write(
    c: httpx.AsyncClient, org: str, entries: list[dict[str, Any]], **body: Any
) -> None:
    await _op(c, "knowledge.bulk_add", org, entries=entries, replace=True, **body)


async def _pages(c: httpx.AsyncClient, org: str, **body: Any) -> list[dict[str, Any]]:
    """Every row of a list read page by page through its cursor."""
    rows: list[dict[str, Any]] = []
    cursor = None
    for _ in range(200):
        page = await _op(c, "knowledge.list", org, **body, **({"cursor": cursor} if cursor else {}))
        rows += page["rows"]
        cursor = page["next_cursor"]
        if not cursor:
            return rows
    raise AssertionError("the list did not end in 200 pages")


def _at(text: str) -> datetime:
    """A served time as naive UTC: `ingested_at` has no offset, a source date has one."""
    at = datetime.fromisoformat(text)
    return at.replace(tzinfo=None) if at.tzinfo is None else at.astimezone(UTC).replace(tzinfo=None)


def _addresses(rows: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [(row["namespace"], row["source_uri"]) for row in rows]


async def test_recent_lists_by_the_documents_date_and_each_order_pages_by_its_cursor(
    control_plane_url: str,
) -> None:
    """Five documents written oldest source first, two of one source date in two
    namespaces and one with no source date. `recent` lists them by date, ties by
    namespace then address descending, and the default by write time; two a page, each
    order serves every document once. Fails when `recent` sorts by the write time, when
    the default order changes, or when a page boundary inside equal dates drops a row."""
    org = unique_org("list-order")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        # Written in this order, a call each, so the write time orders them the other way.
        await _write(c, org, [_entry("d-newest", _day(20))])
        await _write(c, org, [_entry("d-tied", _day(10))])
        await _write(c, org, [_entry("d-tied", _day(10))], namespace=OTHER)
        await _write(c, org, [_entry("d-oldest", _day(1))])
        await _write(c, org, [_entry("d-undated", None)])
        both = {"namespaces": [OTHER]}

        recent = await _op(c, "knowledge.list", org, order="recent", **both)
        assert _addresses(recent["rows"]) == [
            (NS, "d-undated"),  # dated by its write time, after every source date here
            (NS, "d-newest"),
            (OTHER, "d-tied"),
            (NS, "d-tied"),
            (NS, "d-oldest"),
        ]
        assert recent["next_cursor"] is None

        default = await _op(c, "knowledge.list", org, **both)
        written = [
            (_at(r["ingested_at"]), r["namespace"], r["source_uri"]) for r in default["rows"]
        ]
        assert written == sorted(written, reverse=True)
        assert {uri for _, uri in _addresses(default["rows"])} == {
            "d-newest",
            "d-tied",
            "d-oldest",
            "d-undated",
        }
        named = await _op(c, "knowledge.list", org, order="ingested", **both)
        assert _addresses(named["rows"]) == _addresses(default["rows"])

        for order, whole in (("recent", recent), ("ingested", default)):
            paged = await _pages(c, org, order=order, limit=2, **both)
            assert _addresses(paged) == _addresses(whole["rows"]), order
            alone = await _pages(c, org, order=order, limit=2)
            assert _addresses(alone) == [a for a in _addresses(whole["rows"]) if a[0] == NS], order


@pytest.mark.parametrize("namespaces", [[], [OTHER]])
async def test_a_cursor_of_the_other_order_is_refused_with_its_code(
    control_plane_url: str, namespaces: list[str]
) -> None:
    """A cursor made by a list in one order, sent with the other, is a 422 with
    `CURSOR_ORDER_CHANGED` and the fix first, for one namespace and for several. Fails
    when the server reads a position by date as one by write time, or the reverse, and
    answers a page of another list."""
    org = unique_org("list-order-cursor")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        await _write(c, org, [_entry(f"d-{i}", _day(1 + i)) for i in range(3)])
        scope = {"namespaces": namespaces} if namespaces else {}
        for made_in, sent_with in (("recent", "ingested"), ("ingested", "recent")):
            first = await _op(c, "knowledge.list", org, order=made_in, limit=1, **scope)
            cursor = first["next_cursor"]
            assert cursor
            again = await _op(
                c, "knowledge.list", org, order=made_in, limit=1, cursor=cursor, **scope
            )
            assert _addresses(again["rows"]) != _addresses(first["rows"])
            refused = await _post(
                c, "knowledge.list", org, order=sent_with, limit=1, cursor=cursor, **scope
            )
            assert refused.status_code == 422, refused.text
            error = refused.json()["detail"]
            assert error["code"] == "CURSOR_ORDER_CHANGED", error
            assert error["message"].startswith("Start again without a cursor"), error
        # A cursor sent without `order` is read in the default order.
        unnamed = await _post(c, "knowledge.list", org, limit=1, cursor=cursor, **scope)
        assert unnamed.status_code == 200, unnamed.text


async def test_eight_pagers_and_a_writer_see_no_document_twice(control_plane_url: str) -> None:
    """Thirty documents of two namespaces, many of one source date, are read four a
    page by eight pagers, four in each order, while a writer adds twelve newer
    documents and writes six of the thirty again with their source dates kept. Fails
    when a pager is served an address twice, when its rows are out of its order, or
    when a pager by date misses one of the thirty, each of which keeps its place in
    that order through the writes."""
    org = unique_org("list-order-pagers")
    seeded = {(NS if i % 3 else OTHER, f"vessel-{i:02d}"): _day(1 + i % 6) for i in range(30)}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        for namespace in (NS, OTHER):
            await _write(
                c,
                org,
                [_entry(uri, at) for (ns, uri), at in seeded.items() if ns == namespace],
                namespace=namespace,
            )

        async def write() -> None:
            for n in range(12):
                await _write(
                    c, org, [_entry(f"arrival-{n:02d}", f"2024-04-{n + 1:02d}T09:00:00+00:00")]
                )
                if n % 2 == 0:  # a new text under the same source date
                    uri = f"vessel-{(1, 2, 4, 5, 7, 8)[n // 2]:02d}"
                    await _write(c, org, [_entry(uri, seeded[(NS, uri)], f"Vessel {uri} left.")])

        async def page(nth: int) -> list[dict[str, Any]]:
            await asyncio.sleep(nth * 0.1)
            order = "recent" if nth % 2 == 0 else "ingested"
            return await _pages(c, org, order=order, limit=4, namespaces=[OTHER])

        _, *lists = await asyncio.gather(write(), *(page(nth) for nth in range(8)))

    for nth, rows in enumerate(lists):
        addresses = _addresses(rows)
        assert len(addresses) == len(set(addresses)), (nth, addresses)
        if nth % 2 == 0:
            keys = [(_at(r["source_modified_at"]), r["namespace"], r["source_uri"]) for r in rows]
            assert set(seeded) <= set(addresses), (nth, sorted(set(seeded) - set(addresses)))
        else:
            keys = [(_at(r["ingested_at"]), r["namespace"], r["source_uri"]) for r in rows]
        assert keys == sorted(keys, reverse=True), (nth, keys)
