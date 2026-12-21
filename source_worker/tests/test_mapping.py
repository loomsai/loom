"""The mapping format: what `load` admits, and how an argument template is filled."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from loom_source_worker.mapping import definition_digest, digest, fill, load
from loom_source_worker.readers.mcp_mapped import MappedReader
from loom_source_worker.sync_types import ReaderError, SyncAccess, ToolDefinition, ToolResult

_EXAMPLE = Path(__file__).parent / "fixtures" / "mapped" / "example" / "mapping.json"
# The digest the example mapping's sources are approved on.
_APPROVED = "235cfe53eb9275eb506ae3a73ae5c781893d76da41b838af5320b95756aedd58"
_ACCESS_KEYS = (
    "access_emails_path",
    "access_groups_path",
    "access_domains_path",
    "access_anyone_path",
)


def test_a_placeholder_with_no_value_drops_its_key() -> None:
    template = {
        "data": {
            "source": {"$value": "scope"},
            "start_cursor": {"$value": "cursor"},
            "sorts": [{"by": "edited"}, {"$value": "since"}],
            "page_size": 2,
        },
        "id": {"$value": "document_id"},
    }
    assert fill(template, {"scope": "space", "since": "2026-01-01T00:00:00Z"}) == {
        "data": {
            "source": "space",
            "sorts": [{"by": "edited"}, "2026-01-01T00:00:00Z"],
            "page_size": 2,
        }
    }
    assert fill(template, {}) == {"data": {"sorts": [{"by": "edited"}], "page_size": 2}}
    # The template itself is left as written.
    assert template["id"] == {"$value": "document_id"}


def test_a_tool_is_pinned_by_what_a_call_depends_on() -> None:
    tool = ToolDefinition("get", {"type": "object", "properties": {}}, None, True)
    same = ToolDefinition("get", {"properties": {}, "type": "object"}, None, True)
    assert definition_digest(tool) == definition_digest(same)
    for other in (
        ToolDefinition("got", tool.input_schema, None, True),
        ToolDefinition("get", {"type": "object"}, None, True),
        ToolDefinition("get", tool.input_schema, {"type": "object"}, True),
        ToolDefinition("get", tool.input_schema, None, False),
    ):
        assert definition_digest(other) != definition_digest(tool)


_DROP = object()


def _set(path: str, value: Any) -> Callable[[dict[str, Any]], None]:
    """A change to the example mapping: the key at a dotted path set, or dropped."""

    def apply(raw: dict[str, Any]) -> None:
        *parents, last = path.split(".")
        for key in parents:
            raw = raw[key]
        if value is _DROP:
            del raw[last]
        else:
            raw[last] = value

    return apply


_REFUSED: dict[str, Callable[[dict[str, Any]], None]] = {
    "a key the format does not name": _set("retries", 3),
    "a key the fetch does not name": _set("fetch.cache", True),
    "another version": _set("version", 3),
    "an origin that is not https": _set("link_origins", ["http://docs.example.test"]),
    "an origin with a path": _set("link_origins", ["https://docs.example.test/pages"]),
    "a text bound over the ceiling": _set("limits.max_text_bytes", 4_000_001),
    "a digest that is no sha256": _set("fetch.definition_sha256", "abc"),
    "a placeholder the format does not name": _set("fetch.arguments", {"id": {"$value": "user"}}),
    "a placeholder with a sibling key": _set(
        "fetch.arguments", {"id": {"$value": "document_id", "default": "x"}}
    ),
    "a fetch that names no document": _set("fetch.arguments", {"id": "fixed"}),
    "a fetch paged by a cursor": _set(
        "fetch.arguments", {"id": {"$value": "document_id"}, "after": {"$value": "cursor"}}
    ),
    "a listing that is text": _set("list.result", "text"),
    "a listing that names a document": _set(
        "list.arguments", {"data": {"id": {"$value": "document_id"}}}
    ),
    "a cursor path with no cursor placeholder": _set("list.arguments.data.start_cursor", _DROP),
    "a cursor path in a result that is the list": _set("list.items_path", []),
    "a time filter the listing does not declare": _set("list.changed_since", False),
    "a time filter with no modified time": _set("list.modified_path", _DROP),
    "an empty field path": _set("list.id_path", []),
    "a path into a text result": _set("fetch.id_path", ["id"]),
    "a structured fetch without its paths": _set("fetch.result", "structured"),
    "a title pattern with two groups": _set("fetch.title_regex", "<(h1|title)>(.*)<"),
    "a title pattern that does not compile": _set("fetch.title_regex", "<title>(.*"),
    "a link template without the id": _set("fetch.link_template", "https://docs.example.test/"),
    "a not-found check with no matcher": _set("removed", {"mode": "fetch_not_found"}),
    "a matcher on a mode that asks nothing": _set(
        "removed", {"mode": "none", "not_found": {"is_error": True, "text_prefix": "Not found:"}}
    ),
    "a denial that reads as not found": _set(
        "denied", {"is_error": True, "text_prefix": "Not found: no access"}
    ),
    "removal by a listing that is not complete": _set("list.complete", False),
}


@pytest.mark.parametrize("case", sorted(_REFUSED))
def test_load_refuses_a_mapping_outside_the_format(case: str) -> None:
    raw = json.loads(_EXAMPLE.read_text())
    if case == "removal by a listing that is not complete":
        raw["removed"] = {"mode": "listing"}
    load(json.dumps(raw).encode())
    _REFUSED[case](raw)
    with pytest.raises(ValueError):
        load(json.dumps(raw).encode())


_GET = ToolDefinition("get", {"type": "object"}, {"type": "object"}, True)


class _Issues:
    """A server with one tool, which answers the scripted value for any id."""

    def __init__(self) -> None:
        self.value: dict[str, Any] = {}

    async def list_tools(self) -> list[ToolDefinition]:
        return [_GET]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        value = {"id": arguments["id"], "body": "The text.", **self.value}
        return ToolResult(None, [json.dumps(value)], False)


def _tagged(tags_path: list[str] | None) -> dict[str, Any]:
    fetch = {
        "tool": "get",
        "definition_sha256": definition_digest(_GET),
        "arguments": {"id": {"$value": "document_id"}},
        "result": "json_text",
        "id_path": ["id"],
        "text_path": ["body"],
    }
    if tags_path is not None:
        fetch["tags_path"] = tags_path
    return {
        "version": 1,
        "link_origins": [],
        "limits": {"max_result_bytes": 100_000, "max_text_bytes": 10_000, "max_pages_per_turn": 8},
        "fetch": fetch,
        "removed": {"mode": "none"},
    }


async def test_a_mapping_may_name_a_tags_field() -> None:
    """Fails when a mapping cannot name the list of a fetched document's tags, a value
    that is not a list of strings becomes tags or costs the document, a text result
    takes the path, or a mapping that names none changes its digest."""
    upstream = _Issues()
    mapping = load(json.dumps(_tagged(["fields", "labels"])).encode())
    reader = MappedReader(mapping, upstream, items=["issue-1"], scope="")

    async def tags() -> tuple[str, ...]:
        deadline = asyncio.get_running_loop().time() + 30
        document = await reader.fetch("issue-1", deadline=deadline)
        assert document.text == "The text."
        return document.tags

    upstream.value = {"fields": {"labels": ["label:tides", "state:open"]}}
    assert await tags() == ("label:tides", "state:open")
    for odd in (
        {},
        {"fields": None},
        {"fields": "labels"},
        {"fields": {}},
        {"fields": {"labels": None}},
        {"fields": {"labels": "label:tides"}},
        {"fields": {"labels": ["label:tides", 7]}},
        {"fields": {"labels": [["label:tides"]]}},
        {"fields": {"labels": {"label:tides": True}}},
        {"fields": {"labels": ["label:tides", "\ud800"]}},
    ):
        upstream.value = odd
        assert await tags() == (), odd
    # A mapping that names no tags reads none, whatever the result holds.
    plain = load(json.dumps(_tagged(None)).encode())
    upstream.value = {"fields": {"labels": ["label:tides"]}}
    unmapped = MappedReader(plain, upstream, items=["issue-1"], scope="")
    fetched = await unmapped.fetch("issue-1", deadline=asyncio.get_running_loop().time() + 30)
    assert fetched.tags == ()

    # A text result has no paths, and a path is at least one key.
    raw = json.loads(_EXAMPLE.read_text())
    for bad in (["labels"], []):
        raw["fetch"]["tags_path"] = bad
        with pytest.raises(ValueError):
            load(json.dumps(raw).encode())
    for bad_path in ("labels", [7]):
        raw = _tagged(None)
        raw["fetch"]["tags_path"] = bad_path
        with pytest.raises(ValueError):
            load(json.dumps(raw).encode())

    # The digest a source is approved on: unchanged for a mapping that names no tags
    # field, written out or left out, and another one for a mapping that names one.
    assert digest(load(_EXAMPLE.read_bytes())) == _APPROVED
    assert digest(plain) != digest(mapping)
    null = _tagged(None)
    null["fetch"]["tags_path"] = None
    assert digest(load(json.dumps(null).encode())) == digest(plain)


def test_digest_is_unchanged_without_access_paths() -> None:
    """Fails when a mapping that names no access path, with the keys left out or written
    as null, changes the digest its sources are approved on, or when one that names a
    path keeps the digest of one that does not."""
    raw = json.loads(_EXAMPLE.read_text())
    raw["fetch"].update(dict.fromkeys(_ACCESS_KEYS))
    assert digest(load(json.dumps(raw).encode())) == _APPROVED
    plain = _tagged(None)
    named = {**plain, "fetch": {**plain["fetch"], "access_anyone_path": ["public"]}}
    assert digest(load(json.dumps(named).encode())) != digest(load(json.dumps(plain).encode()))


@pytest.mark.parametrize("key", _ACCESS_KEYS)
def test_a_text_result_names_no_access_path(key: str) -> None:
    raw = json.loads(_EXAMPLE.read_text())
    raw["fetch"][key] = ["sharing"]
    with pytest.raises(ValueError):
        load(json.dumps(raw).encode())


_FETCHED_AT = datetime(2026, 6, 1, 12, tzinfo=UTC)
_SHARING = {
    "people": ["ana@example.com"],
    "teams": ["eng"],
    "domains": ["example.com"],
    "public": False,
}
_PATHS = {
    "access_emails_path": ["sharing", "people"],
    "access_groups_path": ["sharing", "teams"],
    "access_domains_path": ["sharing", "domains"],
    "access_anyone_path": ["sharing", "public"],
}


async def _access(upstream: _Issues, paths: dict[str, list[str]]) -> SyncAccess | None:
    """The access list of `issue-1` as a mapping with `paths` reads it."""
    raw = _tagged(None)
    raw["fetch"].update(paths)
    reader = MappedReader(
        load(json.dumps(raw).encode()),
        upstream,
        items=["issue-1"],
        scope="",
        now=lambda: _FETCHED_AT,
    )
    document = await reader.fetch("issue-1", deadline=asyncio.get_running_loop().time() + 30)
    return document.access


async def test_access_paths_build_the_list() -> None:
    """Fails when the access paths do not give the document the lists and the flag the
    result holds there, read at the time of the fetch, when a path the mapping leaves
    out reads other than empty, or when a mapping without one gives the document a
    list."""
    upstream = _Issues()
    upstream.value = {"sharing": dict(_SHARING)}
    at = "2026-06-01T12:00:00+00:00"

    assert await _access(upstream, _PATHS) == SyncAccess(
        emails=("ana@example.com",),
        groups=("eng",),
        domains=("example.com",),
        anyone=False,
        checked_at=at,
    )
    upstream.value = {"sharing": {"public": True, "people": []}}
    only = {key: _PATHS[key] for key in ("access_emails_path", "access_anyone_path")}
    assert await _access(upstream, only) == SyncAccess(anyone=True, checked_at=at)
    assert await _access(upstream, {}) is None


@pytest.mark.parametrize(
    "sharing",
    [
        None,
        {**_SHARING, "people": None},
        {**_SHARING, "people": "ana@example.com"},
        {**_SHARING, "people": ["ana@example.com", 7]},
        {**_SHARING, "people": ["\ud800"]},
        {key: value for key, value in _SHARING.items() if key != "teams"},
        {**_SHARING, "domains": {"example.com": True}},
        {**_SHARING, "public": None},
        {**_SHARING, "public": "true"},
        {**_SHARING, "public": 1},
    ],
)
async def test_a_missing_access_value_fails_the_document(sharing: Any) -> None:
    """Fails when a result without a list, or with a value of another type, at a path
    the mapping names gives a document rather than failing it with `protocol`: a
    document is never read without its list."""
    upstream = _Issues()
    upstream.value = {} if sharing is None else {"sharing": sharing}
    with pytest.raises(ReaderError) as refused:
        await _access(upstream, _PATHS)
    assert refused.value.code == "protocol"
