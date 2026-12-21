"""The mapped reader over a version 2 mapping: dates and authors read apart, a moved link
as a new revision, JSON paths, and the listing's lag."""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from loom_source_worker.mapping import definition_digest, load
from loom_source_worker.readers.mcp_mapped import MappedReader
from loom_source_worker.sync_types import Listed, SyncDocument, ToolDefinition, ToolResult

_LIST = ToolDefinition("list", {"type": "object"}, {"type": "object"}, True)
_GET = ToolDefinition("get", {"type": "object"}, {"type": "object"}, True)
_NOW = datetime(2026, 3, 5, 12, tzinfo=UTC)


class _Upstream:
    """A scripted server: one page of `items`, and a fetch that answers `pages[id]`.
    `listed` holds the arguments of each listing call."""

    def __init__(self) -> None:
        self.listed: list[dict[str, Any]] = []
        self.items: list[dict[str, Any]] = [
            {
                "id": "d1",
                "rev": "r1",
                "edited": "2026-03-02T09:30:00Z",
                "url": "https://docs.example.test/a",
            },
            {
                "id": "d2",
                "rev": "r1",
                "edited": "2026-03-01T08:00:00Z",
                "url": "https://docs.example.test/d2",
            },
        ]
        self.pages: dict[str, dict[str, Any]] = {
            "d1": {
                "id": "d1",
                "title": "Runbook",
                "body": "Roll the canary first.",
                "edited": "2026-03-02T09:30:00Z",
                "created": "2025-01-10T08:00:00+01:00",
                "owner": {"name": "Ana Example"},
                "labels": [{"name": "ops"}, {"name": "deploy"}],
            }
        }

    async def list_tools(self) -> list[ToolDefinition]:
        return [_LIST, _GET]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        if name == "list":
            self.listed.append(arguments)
            return ToolResult({"items": copy.deepcopy(self.items)}, [], False)
        return ToolResult(copy.deepcopy(self.pages[arguments["id"]]), [], False)


def _raw(**listing: Any) -> dict[str, Any]:
    return {
        "version": 2,
        "link_origins": ["https://docs.example.test"],
        "limits": {"max_result_bytes": 100_000, "max_text_bytes": 10_000, "max_pages_per_turn": 8},
        "fetch": {
            "tool": "get",
            "definition_sha256": definition_digest(_GET),
            "arguments": {"id": {"$value": "document_id"}},
            "result": "structured",
            "id_path": "$.id",
            "title_path": "$.title",
            "text_path": "$.body",
            "tags_path": "$.labels[*].name",
            "modified_path": "$.edited",
            "created_path": "$.created",
            "author_path": "$.owner.name",
        },
        "list": {
            "tool": "list",
            "definition_sha256": definition_digest(_LIST),
            "arguments": {"space": {"$value": "scope"}, "since": {"$value": "since"}},
            "result": "structured",
            "items_path": "$.items",
            "id_path": "$.id",
            "revision_path": "$.rev",
            "modified_path": "$.edited",
            "link_path": "$.url",
            "complete": True,
            "changed_since": True,
            **listing,
        },
        "removed": {"mode": "none"},
    }


def _reader(upstream: _Upstream, raw: dict[str, Any] | None = None) -> MappedReader:
    mapping = load(json.dumps(raw or _raw()).encode())
    return MappedReader(mapping, upstream, items=[], scope="space", now=lambda: _NOW)


def _deadline() -> float:
    return asyncio.get_running_loop().time() + 30


async def _listed(reader: MappedReader) -> tuple[dict[str, Listed], str]:
    """What one full listing names, by id, and the checkpoint it leaves."""
    pages = [page async for page in reader.list_since(None, full=True, deadline=_deadline())]
    return {item.id: item for page in pages for item in page.items}, pages[-1].checkpoint


async def _read(upstream: _Upstream, raw: dict[str, Any] | None = None) -> SyncDocument:
    reader = _reader(upstream, raw)
    await _listed(reader)
    return await reader.fetch("d1", deadline=_deadline())


async def test_the_fetch_reads_its_dates_and_author_apart() -> None:
    """Fails when the modified and created times are not the fetched values, one fills
    the other, or an absent or epoch creation time becomes a date."""
    upstream = _Upstream()
    document = await _read(upstream)
    assert document.modified_at == "2026-03-02T09:30:00Z"
    assert document.created_at == "2025-01-10T08:00:00+01:00"
    assert document.author == "Ana Example"
    assert document.tags == ("ops", "deploy")
    for absent in ({"created": None}, {"created": "1970-01-01T00:00:00Z"}, {}):
        page = upstream.pages["d1"]
        page.pop("created", None)
        page.update(absent)
        assert (await _read(upstream)).created_at == "", absent


async def test_an_epoch_listing_reads_its_dates_in_utc() -> None:
    upstream = _Upstream()
    upstream.items[0]["edited"] = 1772443800000
    upstream.items[1]["edited"] = 1772352000000
    upstream.items[0]["created"] = 0
    raw = _raw(date_format="epoch_ms", created_path="$.created")
    listed, _ = await _listed(_reader(upstream, raw))
    assert listed["d1"].modified_at == "2026-03-02T09:30:00Z"
    assert listed["d1"].created_at == listed["d2"].created_at == ""


async def test_a_listed_creation_time_or_author_that_does_not_read_is_empty() -> None:
    """Fails when a listed creation time or author that does not read fails the listing,
    which would end every turn of the source, or when the fetch's own values do not
    stand."""
    upstream = _Upstream()
    upstream.items[0].update(created="2025-01-10", owner={"name": "Bo Example"})
    reader = _reader(upstream, _raw(created_path="$.created", author_path="$.owner"))
    listed, _ = await _listed(reader)
    assert (listed["d1"].created_at, listed["d1"].author) == ("", "")
    document = await reader.fetch("d1", deadline=_deadline())
    assert (document.created_at, document.author) == ("2025-01-10T08:00:00+01:00", "Ana Example")


class _Texts(_Upstream):
    """The scripted server, each of its answers written as one JSON text block."""

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        result = await super().call_tool(name, arguments, deadline=deadline)
        return ToolResult(None, [json.dumps(result.structured)], False)


async def test_a_json_text_result_with_nan_where_no_path_reads_is_read() -> None:
    """Fails when NaN in a JSON text listing or fetch, in a field no path of the mapping
    reads, refuses the result: a listing page refused so would stop every turn of the
    source there."""
    upstream = _Texts()
    for value in (*upstream.items, *upstream.pages.values()):
        value["score"] = float("nan")
    raw = _raw()
    raw["list"]["result"] = raw["fetch"]["result"] = "json_text"
    reader = _reader(upstream, raw)
    listed, _ = await _listed(reader)
    assert sorted(listed) == ["d1", "d2"]
    document = await reader.fetch("d1", deadline=_deadline())
    assert document.text == "Roll the canary first."


async def test_a_fetch_without_a_date_falls_back_on_the_listing() -> None:
    upstream = _Upstream()
    upstream.items[0].update(created="2025-02-01T00:00:00Z", owner="Bo Example")
    raw = _raw(created_path="$.created", author_path="$.owner")
    for key in ("modified_path", "created_path", "author_path"):
        del raw["fetch"][key]
    document = await _read(upstream, raw)
    assert (document.modified_at, document.created_at, document.author) == (
        "2026-03-02T09:30:00Z",
        "2025-02-01T00:00:00Z",
        "Bo Example",
    )


async def test_a_moved_link_is_a_new_revision_of_the_same_document() -> None:
    """Fails when changing only a listed link keeps the listed revision, the fetched
    document's revision differs from the listed one, or nothing changed and the
    revision moved."""
    upstream = _Upstream()
    reader = _reader(upstream)
    first, _ = await _listed(reader)
    fetched = await reader.fetch("d1", deadline=_deadline())
    assert first["d1"].revision.startswith("r1~") and fetched.revision == first["d1"].revision
    assert fetched.link == "https://docs.example.test/a"

    again, _ = await _listed(_reader(upstream))
    assert again["d1"].revision == first["d1"].revision

    upstream.items[0]["url"] = "https://docs.example.test/b"
    reader = _reader(upstream)
    moved, _ = await _listed(reader)
    assert moved["d1"].revision != first["d1"].revision
    assert moved["d2"].revision == first["d2"].revision
    document = await reader.fetch("d1", deadline=_deadline())
    assert (document.revision, document.link) == (
        moved["d1"].revision,
        "https://docs.example.test/b",
    )
    # A link off the mapping's origins is no link, and moves nothing.
    upstream.items[0]["url"] = "https://elsewhere.example.com/a"
    off, _ = await _listed(_reader(upstream))
    assert off["d1"].revision == "r1"


async def test_a_version_1_listing_keeps_its_revision_when_a_link_moves() -> None:
    upstream = _Upstream()
    raw = _raw()
    raw["version"] = 1
    raw["list"].update(
        items_path=["items"], id_path=["id"], revision_path=["rev"], modified_path=["edited"]
    )
    raw["list"]["link_path"] = ["url"]
    raw["fetch"] = {
        key: value
        for key, value in raw["fetch"].items()
        if key not in ("modified_path", "created_path", "author_path")
    }
    raw["fetch"].update(id_path=["id"], title_path=["title"], text_path=["body"], tags_path=None)
    listed, _ = await _listed(_reader(upstream, raw))
    assert listed["d1"].revision == "r1"


@pytest.mark.parametrize(
    ("lag_s", "since"), [(0, "2026-03-02T09:30:00Z"), (90, "2026-03-02T09:28:30Z")]
)
async def test_the_next_listing_starts_lag_s_before_the_newest_time(lag_s: int, since: str) -> None:
    """Fails when the next listing by time does not start `lag_s` seconds before the
    newest modified time the listing saw: `lag_s: 0` starts at that time itself."""
    _, checkpoint = await _listed(_reader(_Upstream(), _raw(lag_s=lag_s)))
    assert json.loads(checkpoint)["since"] == since


@pytest.mark.parametrize(
    ("date_format", "edited", "since"),
    [
        ("iso8601", "2026-03-02T09:30:00Z", "2026-03-02T09:29:00Z"),
        ("epoch_s", 1772443800, 1772443740),
        ("epoch_ms", 1772443800000, 1772443740000),
    ],
)
async def test_since_is_sent_as_the_listing_writes_its_dates(
    date_format: str, edited: str | int, since: str | int
) -> None:
    """Fails when a listing by time sends `since` in another form than the listing's
    `date_format`, so an upstream that writes epoch numbers is sent a filter it cannot
    read (a string of digits where its schema declares a number), or when the
    checkpoint stops holding it in ISO 8601."""
    upstream = _Upstream()
    for item in upstream.items:
        item["edited"] = edited
    reader = _reader(upstream, _raw(date_format=date_format))
    _, checkpoint = await _listed(reader)
    assert json.loads(checkpoint)["since"] == "2026-03-02T09:29:00Z"
    assert "since" not in upstream.listed[-1]
    pages = reader.list_since(checkpoint, full=False, deadline=_deadline())
    assert [page.complete async for page in pages] == [False]
    assert upstream.listed[-1]["since"] == since


def test_a_mapping_with_a_feature_the_reader_does_not_run_is_refused() -> None:
    raw = _raw()
    raw["pacing"] = {"requests_per_second": 1}
    with pytest.raises(ValueError, match="pacing"):
        _reader(_Upstream(), raw)
