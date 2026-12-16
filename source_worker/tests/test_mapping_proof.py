"""The mapped reader on a recording: one server's tool definitions and results,
replayed through a scripted tool channel that refuses every call it did not record.

`example` is built by hand for a made-up server. `wiki` holds what an open-source
wiki's protocol server answered, and is read with the reference mapping."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from loom_source_worker.mapping import Mapping, definition_digest, fill, load
from loom_source_worker.readers.mcp_mapped import MappedReader
from loom_source_worker.sync_types import (
    Page,
    ReaderError,
    ToolCaller,
    ToolDefinition,
    ToolResult,
)
from record_mapped import CALLS, NEUTRAL, Replay, expected, placed, upstream_ids
from stand_in_channel import Channel

_DIR = Path(__file__).parent / "fixtures" / "mapped" / "example"
_WIKI = _DIR.parent / "wiki"
_REFERENCE = Path(__file__).parents[1] / "mappings" / "wiki.json"
_SCOPE = "scope-0001"


def _soon() -> float:
    return asyncio.get_running_loop().time() + 30


def _mapping(change: Callable[[dict[str, Any]], Any] | None = None) -> Mapping:
    raw = json.loads((_DIR / "mapping.json").read_text())
    if change is not None:
        change(raw)
    return load(json.dumps(raw).encode())


def _expected(directory: Path = _DIR) -> dict[str, dict[str, str]]:
    documents = json.loads((directory / "expected.json").read_text())["documents"]
    return {document["id"]: document for document in documents}


def _reader(mapping: Mapping, caller: ToolCaller, scope: str = _SCOPE) -> MappedReader:
    return MappedReader(mapping, caller, items=[], scope=scope)


async def _pages(
    reader: MappedReader, checkpoint: str | None = None, *, full: bool = True
) -> list[Page]:
    return [page async for page in reader.list_since(checkpoint, full=full, deadline=_soon())]


async def _code(action: Any) -> str:
    with pytest.raises(ReaderError) as refused:
        await action
    return refused.value.code


def _set_text(replay: Replay, call: str, text: str) -> None:
    replay.recorded[call]["result"]["content"][0]["text"] = text


def _listing_text(replay: Replay, call: str) -> dict[str, Any]:
    value: dict[str, Any] = json.loads(replay.recorded[call]["result"]["content"][0]["text"])
    return value


@pytest.fixture
def mapping() -> Mapping:
    return _mapping()


@pytest.fixture
def replay() -> Replay:
    return Replay(_DIR)


async def test_the_recorded_definitions_match_the_mapping(mapping: Mapping, replay: Replay) -> None:
    assert mapping.listing is not None
    digests = {tool.name: definition_digest(tool) for tool in replay.tools}
    assert digests[mapping.fetch.tool] == mapping.fetch.definition_sha256
    assert digests[mapping.listing.tool] == mapping.listing.definition_sha256

    # A mapping that pins a tool without the read-only hint is still refused.
    replay.tools = [replace(tool, read_only=False) for tool in replay.tools]
    unhinted = {tool.name: definition_digest(tool) for tool in replay.tools}

    def repin(raw: dict[str, Any]) -> None:
        for part in ("fetch", "list"):
            raw[part]["definition_sha256"] = unhinted[raw[part]["tool"]]

    assert await _code(_pages(_reader(_mapping(repin), replay))) == "mapping_changed"
    assert replay.calls == []


async def test_a_full_listing_yields_every_recorded_id_across_pages(
    mapping: Mapping, replay: Replay
) -> None:
    assert mapping.listing is not None
    pages = await _pages(_reader(mapping, replay))
    expected = _expected()
    listed = [item for page in pages for item in page.items]
    assert [item.id for item in listed] == list(expected)
    for item in listed:
        want = expected[item.id]
        assert (item.revision, item.modified_at) == (want["revision"], want["modified_at"])
        assert (item.title, item.link) == (want["title"], want["link"])

    first, second = replay.recorded["list_first"], replay.recorded["list_second"]
    assert replay.calls == [
        (first["name"], first["arguments"]),
        (second["name"], second["arguments"]),
    ]
    cursor = _listing_text(replay, "list_first")["next_cursor"]
    assert placed(mapping.listing.arguments, replay.calls[1][1])["cursor"] == cursor
    assert [page.complete for page in pages] == [False, True]
    assert [page.more for page in pages] == [True, False]
    assert [page.gone for page in pages] == [[], []]

    # A turn that stops at its page bound says more is left. The next turn resumes it,
    # ends the listing and is not complete: it named only the rest.
    bounded = _mapping(lambda raw: raw["limits"].update(max_pages_per_turn=1))
    (only,) = await _pages(_reader(bounded, replay))
    assert only.more and not only.complete
    (rest,) = await _pages(_reader(bounded, replay), only.checkpoint)
    assert not rest.more and not rest.complete
    assert [item.id for item in only.items + rest.items] == list(expected)
    assert rest.checkpoint == pages[-1].checkpoint


async def test_the_checkpoint_the_cursor_and_the_scope_reach_a_call_only_at_their_placeholder(
    mapping: Mapping, replay: Replay
) -> None:
    assert mapping.listing is not None
    reader = _reader(mapping, replay)
    pages = await _pages(reader)
    changed = await _pages(reader, pages[-1].checkpoint, full=False)

    recorded = _listing_text(replay, "list_changed")["results"]
    assert [item.id for page in changed for item in page.items] == [row["id"] for row in recorded]
    # A listing filtered by time never names every document of the scope.
    assert not any(page.complete for page in changed)

    since = placed(mapping.listing.arguments, replay.recorded["list_changed"]["arguments"])["since"]
    cursor = _listing_text(replay, "list_first")["next_cursor"]
    assert [placed(mapping.listing.arguments, arguments) for _, arguments in replay.calls] == [
        {"scope": _SCOPE},
        {"scope": _SCOPE, "cursor": cursor},
        {"scope": _SCOPE, "since": since},
    ]
    for _, arguments in replay.calls:
        at = placed(mapping.listing.arguments, arguments)
        # The call is the template with those values and nothing else.
        assert fill(mapping.listing.arguments, at) == arguments
        for value in at.values():
            assert json.dumps(arguments).count(value) == 1


async def test_a_fetch_returns_the_recorded_document(mapping: Mapping, replay: Replay) -> None:
    reader = _reader(mapping, replay)
    await _pages(reader)
    document = await reader.fetch("doc-0001", deadline=_soon())
    want = _expected()["doc-0001"]
    assert document.id == "doc-0001"
    assert document.title == want["title"]
    assert hashlib.sha256(document.text.encode()).hexdigest() == want["text_sha256"]
    assert document.link == want["link"]
    assert document.revision == want["revision"]
    assert document.modified_at == want["modified_at"]

    # With no approved origin for it, a link is dropped: from the listing, and from the
    # template of a document fetched without its listing, whose revision is its text's hash.
    elsewhere = _mapping(lambda raw: raw.update(link_origins=["https://other.example.test"]))
    listed = await _pages(_reader(elsewhere, Replay(_DIR)))
    assert [item.link for page in listed for item in page.items] == ["", "", "", ""]
    alone = await _reader(elsewhere, Replay(_DIR)).fetch("doc-0001", deadline=_soon())
    assert (alone.link, alone.title) == ("", want["title"])
    assert (alone.revision, alone.modified_at) == (want["text_sha256"], "")


class _Stalled(Replay):
    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        await asyncio.sleep(3600)
        raise AssertionError("the reader waited past its deadline")


async def test_a_missing_id_is_gone_and_any_other_failure_is_unknown(
    mapping: Mapping, replay: Replay
) -> None:
    reader = _reader(mapping, replay)
    await _pages(reader)
    assert await reader.removed("doc-0005", deadline=_soon()) == "gone"
    assert await reader.removed("doc-0001", deadline=_soon()) == "present"
    # The recorded denial, and a document cut short.
    assert await reader.removed("doc-0006", deadline=_soon()) == "unknown"
    assert await reader.removed("doc-0003", deadline=_soon()) == "unknown"
    # Another error than the mapped not-found, and the same text without the error flag.
    _set_text(replay, "fetch_missing", "Internal error: try again later.")
    assert await reader.removed("doc-0005", deadline=_soon()) == "unknown"
    replay = Replay(_DIR)
    replay.recorded["fetch_missing"]["result"]["isError"] = False
    reader = _reader(mapping, replay)
    await _pages(reader)
    assert await reader.removed("doc-0005", deadline=_soon()) == "unknown"

    # A call that does not answer by the deadline.
    stalled = _reader(mapping, _Stalled(_DIR))
    assert (
        await stalled.removed("doc-0005", deadline=asyncio.get_running_loop().time()) == "unknown"
    )
    assert await _code(stalled.fetch("doc-0005", deadline=asyncio.get_running_loop().time())) == (
        "timeout"
    )

    # A mapping with no removal check asks nothing.
    unchecked, silent = _mapping(lambda raw: raw.update(removed={"mode": "none"})), Replay(_DIR)
    assert await _reader(unchecked, silent).removed("doc-0005", deadline=_soon()) == "unknown"
    assert silent.calls == []


_CHANGES: dict[str, Callable[[ToolDefinition], ToolDefinition]] = {
    "name": lambda tool: replace(tool, name=tool.name + "-v2"),
    "input schema": lambda tool: replace(tool, input_schema={**tool.input_schema, "required": []}),
    "output schema": lambda tool: replace(tool, output_schema={"type": "object"}),
    "read-only hint": lambda tool: replace(tool, read_only=False),
}


@pytest.mark.parametrize("changed", ["fetch-page", "query-collection"])
@pytest.mark.parametrize("change", sorted(_CHANGES))
async def test_a_changed_tool_definition_stops_the_reader_before_any_call(
    mapping: Mapping, replay: Replay, change: str, changed: str
) -> None:
    replay.tools = [
        _CHANGES[change](tool) if tool.name == changed else tool for tool in replay.tools
    ]
    reader = _reader(mapping, replay)
    assert await _code(_pages(reader)) == "mapping_changed"
    assert await _code(reader.fetch("doc-0001", deadline=_soon())) == "mapping_changed"
    assert await reader.removed("doc-0005", deadline=_soon()) == "unknown"
    assert replay.calls == []


async def test_a_document_cut_short_is_refused(mapping: Mapping, replay: Replay) -> None:
    assert await _code(_reader(mapping, replay).fetch("doc-0003", deadline=_soon())) == "too_large"
    for limit in ({"max_text_bytes": 16}, {"max_result_bytes": 64}):
        small = _mapping(lambda raw, limit=limit: raw["limits"].update(limit))
        assert (
            await _code(_reader(small, replay).fetch("doc-0001", deadline=_soon())) == "too_large"
        )


def _second_block(result: dict[str, Any]) -> None:
    result["content"].append({"type": "text", "text": "One more block."})


def _listing(change: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], None]:
    def apply(result: dict[str, Any]) -> None:
        value = json.loads(result["content"][0]["text"])
        change(value)
        result["content"][0]["text"] = json.dumps(value)

    return apply


def _prose(result: dict[str, Any]) -> None:
    result["content"][0]["text"] = "Here are the pages of the collection."


def _one_page_at(time: str) -> Callable[[dict[str, Any]], None]:
    """A listing that ends on its first page, each item modified at one time."""

    def change(value: dict[str, Any]) -> None:
        value.update(next_cursor=None)
        for row in value["results"]:
            row.update(last_edited_time=time)

    return _listing(change)


_UNREADABLE: dict[str, tuple[str, Callable[[dict[str, Any]], Any]]] = {
    "a second block on a fetch": ("fetch", _second_block),
    "a fetch without its text frame": ("fetch", _prose),
    "a second block on a listing": ("list_first", _second_block),
    "prose where a listing is JSON": ("list_first", _prose),
    "items that are no list": ("list_first", _listing(lambda value: value.update(results={}))),
    "an id that is a number": (
        "list_first",
        _listing(lambda value: value["results"][0].update(id=7)),
    ),
    "an item without its id": ("list_first", _listing(lambda value: value["results"][1].pop("id"))),
    "a time that is no time": (
        "list_first",
        _listing(lambda value: value["results"][0].update(last_edited_time="yesterday")),
    ),
    "a cursor that is no string": (
        "list_first",
        _listing(lambda value: value.update(next_cursor=3)),
    ),
    # The zero time some servers send for a time that is not set.
    "times with no minute before them": ("list_first", _one_page_at("0001-01-01T00:00:00Z")),
    "times that are out of range in UTC": ("list_first", _one_page_at("0001-01-01T00:30:00+01:00")),
}


@pytest.mark.parametrize("case", sorted(_UNREADABLE))
async def test_a_result_the_mapping_cannot_read_is_refused(
    mapping: Mapping, replay: Replay, case: str
) -> None:
    call, change = _UNREADABLE[case]
    change(replay.recorded[call]["result"])
    reader = _reader(mapping, replay)
    if call == "fetch":
        assert await _code(reader.fetch("doc-0001", deadline=_soon())) == "protocol"
    else:
        assert await _code(_pages(reader)) == "protocol"


async def test_an_error_result_that_matches_no_matcher_is_protocol(
    mapping: Mapping, replay: Replay
) -> None:
    _set_text(replay, "fetch_missing", "Internal error: try again later.")
    reader = _reader(mapping, replay)
    await _pages(reader)
    # One document fails; the code is none that ends a turn, and the id is not reported gone.
    assert await _code(reader.fetch("doc-0005", deadline=_soon())) == "protocol"
    assert await reader.removed("doc-0005", deadline=_soon()) == "unknown"
    # The mapped denial keeps its own code.
    assert await _code(reader.fetch("doc-0006", deadline=_soon())) == "denied"


async def test_an_empty_listing_yields_one_empty_page(mapping: Mapping, replay: Replay) -> None:
    (page,) = await _pages(_reader(mapping, replay, scope="scope-0002"))
    assert (page.items, page.gone, page.complete) == ([], [], True)


def _nested_cursor(raw: dict[str, Any]) -> None:
    """The cursor two members down, as a server that reports it inside a paging member."""
    raw["list"]["next_cursor_path"] = ["paging", "next", "value"]


def _paging(replay: Replay, call: str, **member: Any) -> None:
    """The recorded listing with its cursor left out, or with `paging` as given."""

    def change(value: dict[str, Any]) -> None:
        del value["next_cursor"]
        value.update(member)

    _listing(change)(replay.recorded[call]["result"])


_LAST_PAGE: dict[str, dict[str, Any]] = {
    "the member is absent": {},
    "the member is null": {"paging": None},
    "the member holds nothing": {"paging": {}},
    "the member under it is null": {"paging": {"next": None}},
    "the member under it holds nothing": {"paging": {"next": {}}},
    "the cursor is null": {"paging": {"next": {"value": None}}},
    "the cursor is empty": {"paging": {"next": {"value": ""}}},
}


@pytest.mark.parametrize("case", sorted(_LAST_PAGE))
async def test_a_listing_ends_when_the_cursor_member_is_absent(replay: Replay, case: str) -> None:
    nested = _mapping(_nested_cursor)
    _paging(replay, "list_first", paging={"next": {"value": "cursor-0001"}})
    _paging(replay, "list_second", **_LAST_PAGE[case])
    pages = await _pages(_reader(nested, replay))
    assert [item.id for page in pages for item in page.items] == list(_expected())
    assert [page.more for page in pages] == [True, False]
    assert json.loads(pages[-1].checkpoint)["cursor"] is None

    # A scope that lists nothing has no such member either.
    _paging(replay, "list_empty", **_LAST_PAGE[case])
    (page,) = await _pages(_reader(nested, replay, scope="scope-0002"))
    assert (page.items, page.more) == ([], False)


# Each value is falsy, so a reader that took any empty value for an absent member
# would end the listing here and drop the pages after it.
_WRONG_TYPE: dict[str, Any] = {
    "a string where the member is an object": "",
    "a list where the member is an object": [],
    "a number where the member is an object": 0,
    "a string where the member under it is an object": {"next": ""},
    "a list where the member under it is an object": {"next": []},
    "a number where the member under it is an object": {"next": 0},
    "a number as the cursor": {"next": {"value": 0}},
}


@pytest.mark.parametrize("case", sorted(_WRONG_TYPE))
async def test_a_cursor_member_of_the_wrong_type_still_refuses(replay: Replay, case: str) -> None:
    _paging(replay, "list_first", paging=_WRONG_TYPE[case])
    assert await _code(_pages(_reader(_mapping(_nested_cursor), replay))) == "protocol"


async def test_an_item_field_keeps_the_last_key_rule(replay: Replay) -> None:
    nested = _mapping(lambda raw: raw["list"].update(title_path=["properties", "title"]))

    def under_properties(value: dict[str, Any]) -> None:
        for row in value["results"]:
            row["properties"] = {"title": row.pop("title")}

    for call in ("list_first", "list_second"):
        _listing(under_properties)(replay.recorded[call]["result"])
    expected = _expected()
    titles = [item.title for page in await _pages(_reader(nested, replay)) for item in page.items]
    assert titles == [document["title"] for document in expected.values()]

    # The last key may be absent: the item has no title.
    _listing(lambda value: value["results"][0]["properties"].clear())(
        replay.recorded["list_first"]["result"]
    )
    (first, _), _ = [page.items for page in await _pages(_reader(nested, replay))]
    assert (first.id, first.title) == ("doc-0001", "")

    # The member that holds it may not: null, or left out.
    for change in (
        lambda value: value["results"][0].update(properties=None),
        lambda value: value["results"][0].pop("properties"),
    ):
        _listing(change)(replay.recorded["list_first"]["result"])
        assert await _code(_pages(_reader(nested, replay))) == "protocol"


def _reference() -> Mapping:
    return load(_REFERENCE.read_bytes())


def _structured(replay: Replay, call: str) -> dict[str, Any]:
    value: dict[str, Any] = replay.recorded[call]["result"]["structuredContent"]
    return value


def _asked(mapping: Mapping, replay: Replay, call: str) -> str:
    """The document a recorded fetch asked for."""
    asked: str = placed(mapping.fetch.arguments, replay.recorded[call]["arguments"])["document_id"]
    return asked


_RECORDINGS: dict[str, tuple[Path, Callable[[], Mapping]]] = {
    "example": (_DIR, _mapping),
    "wiki": (_WIKI, _reference),
}
_URL = re.compile(r"https?://[^\s\"\\]+")


@pytest.mark.parametrize("recording", sorted(_RECORDINGS))
async def test_no_fixture_holds_an_upstream_id_or_name(recording: str) -> None:
    directory, load_mapping = _RECORDINGS[recording]
    mapping, replay = load_mapping(), Replay(directory)
    assert mapping.listing is not None
    # The wiki had no page its reader may not read, so that recording holds no denial.
    assert set(CALLS) - set(replay.recorded) == ({"fetch_denied"} if recording == "wiki" else set())
    # The definitions are written as advertised, so only an id is looked for in them.
    assert upstream_ids((directory / "tools.json").read_text()) == []
    for name in (*replay.recorded, "expected"):
        text = (directory / f"{name}.json").read_text()
        assert upstream_ids(text) == [], name
        for url in _URL.findall(text):
            link = urlsplit(url)
            # A link is on the made-up origin the mapping approves and ends in a neutral
            # value: no file names a real host or spells a document's name in a link.
            assert f"{link.scheme}://{link.netloc}" in mapping.link_origins, (name, url)
            assert NEUTRAL.fullmatch(link.path.rpartition("/")[2]), (name, url)
    assert upstream_ids(
        "the page 0b9f6a52-3c1d-4e7a-9f20-6d5c4b3a2e1f, also 0B9F6A523C1D4E7A9F206D5C4B3A2E1F"
    )

    ids = [item.id for page in await _pages(_reader(mapping, replay)) for item in page.items]
    # A listing of changes names a page once a change; the expected file holds it once.
    assert list(dict.fromkeys(ids)) == list(_expected(directory))
    for call in replay.recorded.values():
        part = mapping.fetch if call["name"] == mapping.fetch.tool else mapping.listing
        at = placed(part.arguments, call["arguments"])
        ids += [at[name] for name in ("document_id", "scope", "cursor") if name in at]
    if recording == "example":
        ids.append(_listing_text(replay, "list_first")["next_cursor"])
    else:
        ids.append(_structured(replay, "list_first")["truncation"]["continueWith"]["value"])
        # The server names the page and the user of every change, and its wiki.
        for call in ("list_first", "list_second", "list_changed"):
            for change in _structured(replay, call)["changes"]:
                ids += [change["title"], change["user"]]
        results = [call["result"] for call in replay.recorded.values()]
        hosts = {
            result["structuredContent"]["wiki"]
            for result in results
            if "structuredContent" in result
        }
        assert hosts == {urlsplit(origin).netloc for origin in mapping.link_origins}
    assert all(NEUTRAL.fullmatch(value) for value in ids), ids


async def test_the_reference_mapping_pins_the_recorded_definitions() -> None:
    mapping, replay = _reference(), Replay(_WIKI)
    assert mapping.listing is not None
    assert {tool.name: definition_digest(tool) for tool in replay.tools} == {
        mapping.fetch.tool: mapping.fetch.definition_sha256,
        mapping.listing.tool: mapping.listing.definition_sha256,
    }
    assert all(tool.read_only for tool in replay.tools)


async def test_the_reference_mapping_reads_what_the_recording_expects() -> None:
    mapping, replay = _reference(), Replay(_WIKI)
    asked = _asked(mapping, replay, "fetch")
    # The recorder reads the directory again as it did when it wrote the file.
    assert await expected(mapping, _WIKI, _SCOPE, asked) == json.loads(
        (_WIKI / "expected.json").read_text()
    )
    document = await _reader(mapping, replay).fetch(asked, deadline=_soon())
    # The server spells a link with the page's name, which the recording replaced.
    assert document.link == f"{mapping.link_origins[0]}/index.php/{document.id}"


async def test_a_page_changed_twice_is_two_items_and_is_fetched_with_the_older_time() -> None:
    mapping, replay = _reference(), Replay(_WIKI)
    reader = _reader(mapping, replay)
    listed = [item for page in await _pages(reader) for item in page.items]
    asked = _asked(mapping, replay, "fetch")
    # The server lists every change of a page, newest first, and one page was changed
    # twice: it is two items with one id.
    ids = [item.id for item in listed]
    assert {key for key in ids if ids.count(key) > 1} == {asked}
    newer, older = (item for item in listed if item.id == asked)
    assert datetime.fromisoformat(newer.revision) > datetime.fromisoformat(older.revision)
    assert (older.revision, newer.revision) == (older.modified_at, newer.modified_at)
    # A fetch reads the newest revision. Its modified time is that of the item listed
    # last for the page, which is the older change.
    document = await reader.fetch(asked, deadline=_soon())
    assert (document.revision, document.modified_at) == (newer.revision, older.modified_at)


async def test_the_recorded_listing_ends_where_the_server_leaves_its_cursor_member_out() -> None:
    mapping, replay = _reference(), Replay(_WIKI)
    assert mapping.listing is not None
    # The server holds the cursor two members down, and only while a page follows.
    cursor = _structured(replay, "list_first")["truncation"]["continueWith"]["value"]
    for call in ("list_second", "list_changed", "list_empty"):
        assert "truncation" not in _structured(replay, call), call

    # The recorded listing by time was asked from the newest change, so the clock is
    # one that is past it.
    after = datetime(2027, 1, 1, tzinfo=UTC)
    reader = MappedReader(mapping, replay, items=[], scope=_SCOPE, now=lambda: after)
    pages = await _pages(reader)
    assert [len(page.items) for page in pages] == [50, 5]
    assert [page.more for page in pages] == [True, False]
    first, second = replay.recorded["list_first"], replay.recorded["list_second"]
    assert replay.calls == [
        (first["name"], first["arguments"]),
        (second["name"], second["arguments"]),
    ]
    assert placed(mapping.listing.arguments, replay.calls[1][1])["cursor"] == cursor
    # An item is a change, not a page: the listing never names every page of the scope.
    assert not any(page.complete for page in pages)

    changed = await _pages(reader, pages[-1].checkpoint, full=False)
    recorded = [change["title"] for change in _structured(replay, "list_changed")["changes"]]
    assert [item.id for page in changed for item in page.items] == recorded != []
    (nothing,) = await _pages(_reader(mapping, replay, scope="scope-0002"))
    assert (nothing.items, nothing.more) == ([], False)


async def test_the_recorded_missing_page_is_gone_and_the_cut_page_is_too_large() -> None:
    mapping, replay = _reference(), Replay(_WIKI)
    reader = _reader(mapping, replay)
    await _pages(reader)
    missing, cut = (_asked(mapping, replay, call) for call in ("fetch_missing", "fetch_truncated"))
    assert await _code(reader.fetch(missing, deadline=_soon())) == "protocol"
    assert await reader.removed(missing, deadline=_soon()) == "gone"
    # The server cut the page at its own cap and says so in a member the mapping names.
    assert "truncation" in _structured(replay, "fetch_truncated")
    assert await _code(reader.fetch(cut, deadline=_soon())) == "too_large"
    assert await reader.removed(cut, deadline=_soon()) == "unknown"
    assert await reader.removed(_asked(mapping, replay, "fetch"), deadline=_soon()) == "present"


# What a channel refuses, and the code the worker's status table reads: a sign-in asks
# for a reconnect, a server or a tool that is off blocks the source, and a result over
# the cap counts its one document.
_REFUSALS: dict[str, tuple[dict[str, Any], str]] = {
    "the account needs a sign-in": ({"signed_in": False}, "reconnect_required"),
    "the server is not enabled": ({"enabled": False}, "server_off"),
    "the fetch tool is not allowed": (
        {"refused_tools": frozenset({"get-page"})},
        "tool_not_allowed",
    ),
    "a result is over the channel's cap": ({"max_result_bytes": 512}, "too_large"),
}


@pytest.mark.parametrize("case", sorted(_REFUSALS))
async def test_a_refusal_of_the_channel_reaches_the_engine_by_its_code(case: str) -> None:
    state, code = _REFUSALS[case]
    mapping, replay = _reference(), Replay(_WIKI)
    reader = _reader(mapping, Channel(replay, **state))
    document = _asked(mapping, replay, "fetch")
    assert await _code(reader.fetch(document, deadline=_soon())) == code
    # A refusal is no evidence that the page is gone.
    assert await reader.removed(document, deadline=_soon()) == "unknown"
    assert await reader.removed(_asked(mapping, replay, "fetch_missing"), deadline=_soon()) == (
        "unknown"
    )
    # Only a result's size is judged after the call: every other refusal sends nothing.
    sent = [name for name, _ in replay.calls]
    assert (mapping.fetch.tool in sent) == (code == "too_large")
    if code == "tool_not_allowed":
        # The other tool still answers, so the listing reads to its end.
        assert [page.more for page in await _pages(reader)] == [True, False]
    else:
        assert await _code(_pages(reader)) == code
