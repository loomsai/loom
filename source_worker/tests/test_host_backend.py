"""The backend and the run of a worker beside an account host, against a scripted host.

The host is two functions. They reach one upstream server, which is the reader
contract's scripted one, and Loom's op tool, behind which stands the engine tests'
scripted server: it checks every request against the wire fixture.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import Awaitable
from pathlib import Path
from typing import Any

import pytest
from conformance_fakes import outcome, qualified
from loom_source_worker import sync
from loom_source_worker.conformance.fixtures import fixtures_digest
from loom_source_worker.host import (
    LOOM_OP_TOOL,
    LOOM_REF,
    MAX_MAPPINGS,
    PUT_HEADROOM_BYTES,
    HostLimits,
    RunSummary,
    load_mappings,
    run_once,
)
from loom_source_worker.host_backend import HostBackend
from loom_source_worker.mapping import Mapping, definition_digest, digest, load
from loom_source_worker.mapping_budget import MappingRefused
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import ReaderError, ToolDefinition, ToolResult
from test_reader_contract import _mapping, _raw, _Upstream
from test_sync_engine import _NO_COUNTS, _Server

# What the host's gateway adds to a call; the worker is never given it.
_CREDENTIAL = "gateway-credential-0001"
_CREDENTIAL_KEYS = {"authorization", "token", "api_key", "password", "secret", "credential"}
_WAITING = {"namespace": "team", "name": "wiki", "status": "blocked", "reason": "x"}
_PAGES = [f"page-{n}" for n in range(1, 6)]


def _selected() -> dict[str, Any]:
    """The mapping without its listing: the source is its selected items."""
    raw = _raw()
    del raw["list"]
    return raw


_DIGEST = digest(_mapping())


class _Assigned(_Server):
    """The scripted server, whose one source is assigned as `source` says and is due
    for `due_turns` turns."""

    def __init__(self, **source: Any) -> None:
        super().__init__(selection=source.get("selection", "listed"))
        self.source = {"profile_digest": _DIGEST, **source}
        self.due_turns = 1

    def _claim(self, arguments: dict[str, Any]) -> ToolResult:
        answer = super()._claim(arguments)
        if answer.structured["status"] == "claimed":
            answer.structured["source"].update(self.source)
        return answer

    def _commit(self, arguments: dict[str, Any]) -> ToolResult:
        answer = super()._commit(arguments)
        if arguments["done"] and not answer.is_error:
            self.due_turns -= 1
            self.due = self.due_turns > 0
        return answer


class _Host:
    """An account host: its two functions reach the upstream server `docs` and Loom's op
    tool. Its gateway adds the credential of a call, so no argument carries one."""

    def __init__(self, server: _Server) -> None:
        self.server, self.upstream = server, _Upstream()
        # Every call of the two functions, as it was sent.
        self.received: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        # What the tool listing, and the fetch of a document, raise.
        self.listing_raises: BaseException | None = None
        self.fetch_raises: dict[str, BaseException] = {}

    def upstream_calls(self) -> list[tuple[str, ...]]:
        """The listings and calls that were sent for the upstream server, in order."""
        sent: list[tuple[str, ...]] = []
        for function, args, _ in self.received:
            if function == "list_tools":
                sent.append((function,))
            elif args[0] != LOOM_REF:
                sent.append((function, args[1], args[2].get("id", "")))
        return sent

    async def list_tools(self, *args: Any, **kwargs: Any) -> list[ToolDefinition]:
        self.received.append(("list_tools", args, kwargs))
        (ref,) = args
        assert ref == "docs"
        if self.listing_raises is not None:
            raise self.listing_raises
        return await self.upstream.list_tools()

    async def call_tool(self, *args: Any, **kwargs: Any) -> ToolResult:
        self.received.append(("call_tool", args, kwargs))
        ref, tool, arguments = args
        if ref == LOOM_REF:
            assert tool == LOOM_OP_TOOL
            return await self.server.call_tool(arguments)
        assert ref == "docs"
        raised = self.fetch_raises.get(arguments.get("id", ""))
        if raised is not None:
            raise raised
        return await self.upstream.call_tool(tool, arguments, deadline=0.0)


def _mappings(tmp_path: Path, raw: dict[str, Any] | None = None) -> Path:
    directory = tmp_path / "mappings"
    directory.mkdir(exist_ok=True)
    (directory / "docs.json").write_text(json.dumps(raw or _raw()))
    return directory


async def _run(
    host: _Host,
    tmp_path: Path,
    *,
    allowed: frozenset[str] = frozenset({"docs"}),
    limits: HostLimits | None = None,
    raw: dict[str, Any] | None = None,
) -> RunSummary:
    return await run_once(
        call_tool=host.call_tool,
        list_tools=host.list_tools,
        mappings_dir=_mappings(tmp_path, raw),
        allowed_refs=allowed,
        org="acme",
        home_namespace="team",
        limits=limits or HostLimits(),
    )


def _backend(
    host: _Host,
    *,
    allowed: frozenset[str] = frozenset({"docs"}),
    raw: dict[str, Any] | None = None,
) -> HostBackend:
    mapping = _mapping(raw)
    return HostBackend(
        host.call_tool,
        host.list_tools,
        mappings={digest(mapping): mapping},
        allowed_refs=allowed,
        home_namespace="team",
    )


def _binding(raw: dict[str, Any] | None = None, **changed: Any) -> SyncBinding:
    fields: dict[str, Any] = {
        "org": "acme",
        "namespace": "team",
        "name": "wiki",
        "source_id": "source-1",
        "reader": "mcp_mapped",
        "profile_digest": digest(_mapping(raw)),
        "ref": "docs",
        "generation": 3,
        "selection": "listed",
        "changed_since": False,
        "items": ("space",),
    }
    return SyncBinding(**{**fields, **changed})


async def _code(action: Any) -> str:
    with pytest.raises(ReaderError) as refused:
        await action
    return refused.value.code


def _keys(value: Any) -> set[str]:
    """Every object key in a JSON value, lower-cased."""
    if isinstance(value, dict):
        return {str(key).lower() for key in value}.union(*map(_keys, value.values()))
    if isinstance(value, list | tuple):
        return set().union(*map(_keys, value))
    return set()


@pytest.fixture(autouse=True)
def _no_unavailable_line_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync, "_unavailable_logged_at", None)


async def test_host_backend_never_sees_a_token(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    # Neither constructor has a place for a credential.
    assert list(inspect.signature(HostBackend).parameters) == [
        "call_tool",
        "list_tools",
        "mappings",
        "allowed_refs",
        "home_namespace",
    ]
    assert list(inspect.signature(run_once).parameters) == [
        "call_tool",
        "list_tools",
        "mappings_dir",
        "allowed_refs",
        "org",
        "home_namespace",
        "limits",
    ]
    server = _Assigned()
    server.due_turns = 2
    host = _Host(server)
    # A function of the host fails with its own text, which names what the gateway sent.
    host.fetch_raises["page-2"] = RuntimeError(f"401 for Authorization: Bearer {_CREDENTIAL}")

    failed = await _run(host, tmp_path, limits=HostLimits(turns=1))
    host.fetch_raises.clear()
    read = await _run(host, tmp_path)

    assert [turn.error for turn in failed.turns] == ["upstream_unavailable"]
    assert [turn.counts["uploaded"] for turn in read.turns] == [4]
    # Each function was given the connection, the tool and its arguments, and no more.
    assert {(name, len(args), len(kwargs)) for name, args, kwargs in host.received} == {
        ("list_tools", 1, 0),
        ("call_tool", 3, 0),
    }
    sent = [args for _, args, _ in host.received]
    assert not _keys(sent) & _CREDENTIAL_KEYS
    records = [record for record in caplog.records if record.name.startswith("loom_source")]
    logged = "\n".join(f"{record.getMessage()} {record.args!r}" for record in records)
    assert records and "RuntimeError" in logged
    # `caplog.text` is the formatted log: it holds a record's traceback, which the
    # record's message and arguments do not.
    for text in (json.dumps(sent), logged, caplog.text, repr(failed), repr(read)):
        assert _CREDENTIAL not in text and "Authorization" not in text
    # Nor does a log line hold a turn's claim or a document's text.
    assert "secret-claim" not in logged and "whole text" not in logged


@pytest.mark.parametrize("ref", ["wiki-2", LOOM_REF])
async def test_a_ref_outside_the_host_allowlist_is_refused_before_any_call(
    tmp_path: Path, ref: str
) -> None:
    server = _Assigned(ref=ref)
    host = _Host(server)

    # The route to Loom is no source, whatever the allow-list says.
    summary = await _run(host, tmp_path, allowed=frozenset({"docs", LOOM_REF}))

    assert [(turn.outcome, turn.error) for turn in summary.turns] == [("done", "tool_not_allowed")]
    # Nothing was read: not the upstream, and not what the source holds.
    assert [name for name, _ in server.requests] == ["claim", "commit", "claim"]
    assert host.upstream_calls() == []
    assert summary.attention == [_WAITING]


@pytest.mark.parametrize("ref", ["Docs", "-docs", "docs_1", "docs.1", "d" * 33, "", "docs\n"])
async def test_a_ref_that_fails_the_grammar_is_refused(ref: str) -> None:
    host = _Host(_Assigned())
    backend = _backend(host, allowed=frozenset({ref, "0-a", "d" * 32}))

    assert await _code(backend.bind(_binding(ref=ref))) == "tool_not_allowed"
    assert not await backend.still_bound(_binding(ref=ref))
    assert host.received == []
    # The bound is 32 characters, and a digit may lead.
    for allowed in ("0-a", "d" * 32):
        await backend.bind(_binding(ref=allowed))
        assert await backend.still_bound(_binding(ref=allowed))


async def test_a_host_worker_refuses_a_claim_for_another_namespace() -> None:
    host = _Host(_Assigned())
    backend = _backend(host)

    assert await _code(backend.bind(_binding(namespace="team-2"))) == "tool_not_allowed"
    assert host.received == []
    await backend.bind(_binding())


async def test_a_digest_the_host_does_not_hold_blocks_with_mapping_changed_and_retires_nothing(
    tmp_path: Path,
) -> None:
    server = _Assigned(profile_digest="e" * 64)
    host = _Host(server)
    server.hold("page-1", "r-1", "text")
    server.hold("page-9", "r-1", "text")

    summary = await _run(host, tmp_path)

    assert [(turn.outcome, turn.error, turn.retired) for turn in summary.turns] == [
        ("done", "mapping_changed", 0)
    ]
    assert [name for name, _ in server.requests] == ["claim", "commit", "claim"]
    assert sorted(server.copies) == ["page-1", "page-9"] and server.observed() == []
    assert host.upstream_calls() == []


@pytest.mark.parametrize(
    ("listing", "selection", "changed_since"),
    [
        (True, "selected", False),
        (False, "listed", False),
        (True, "listed", True),
        (False, "selected", True),
        (True, "all", False),
    ],
)
async def test_a_selection_the_held_mapping_does_not_serve_is_mapping_changed(
    listing: bool, selection: str, changed_since: bool
) -> None:
    host = _Host(_Assigned())
    raw = _raw() if listing else _selected()
    binding = _binding(raw, selection=selection, changed_since=changed_since)

    assert await _code(_backend(host, raw=raw).bind(binding)) == "mapping_changed"
    assert host.received == []


async def test_a_bound_reader_reads_the_claimed_scope_or_items_through_the_host() -> None:
    host = _Host(_Assigned())
    soon = asyncio.get_running_loop().time() + 30

    listed = await _backend(host).bind(_binding())
    pages = [page async for page in listed.list_since(None, full=True, deadline=soon)]
    assert [item.id for page in pages for item in page.items] == _PAGES
    assert host.received[:2] == [
        ("list_tools", ("docs",), {}),
        ("call_tool", ("docs", "list", {"space": "space"}), {}),
    ]

    chosen = _binding(_selected(), selection="selected", items=("page-2", "page-4"))
    selected = await _backend(host, raw=_selected()).bind(chosen)
    pages = [page async for page in selected.list_since(None, full=True, deadline=soon)]
    assert [item.id for page in pages for item in page.items] == ["page-2", "page-4"]
    assert (await selected.fetch("page-4", deadline=soon)).text == "The whole text of page 4."
    assert host.received[-1] == ("call_tool", ("docs", "get", {"id": "page-4"}), {})
    # A listed source names exactly one container.
    assert await _code(_backend(host).bind(_binding(items=("space", "other")))) == "protocol"


async def test_run_once_is_quiet_without_a_source_and_without_the_ops(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    server = _Assigned()
    host = _Host(server)

    # No mapping file: there is nothing to claim with, and nothing is sent.
    nothing = await run_once(
        call_tool=host.call_tool,
        list_tools=host.list_tools,
        mappings_dir=tmp_path / "absent",
        allowed_refs=frozenset({"docs"}),
        org="acme",
        home_namespace="team",
        limits=HostLimits(),
    )
    assert nothing == RunSummary() and host.received == []

    # No source is due: one claim, which names the sources that wait for a person.
    server.due = False
    assert await _run(host, tmp_path) == RunSummary(attention=[_WAITING])
    assert [name for name, _ in server.requests] == ["claim"]

    # A server without the ops: every run says so, and the engine logs one line.
    server.serves = False
    for _ in range(3):
        assert await _run(host, tmp_path) == RunSummary(served=False)
    assert len(host.received) == 4 and host.upstream_calls() == []
    assert len([r for r in caplog.records if r.name.startswith("loom_source")]) == 1


async def test_a_file_that_is_no_mapping_and_a_mapping_past_the_bound_stop_the_run(
    tmp_path: Path,
) -> None:
    host = _Host(_Assigned())
    directory = _mappings(tmp_path)

    stray = directory / "notes.json"
    stray.write_text(json.dumps({"version": 1}))
    with pytest.raises(ValueError, match="^mapping notes.json is refused: "):
        await _run(host, tmp_path)
    stray.unlink()

    # A claim names 64 digests at most: `docs.json` and 63 more are the bound.
    for n in range(1, MAX_MAPPINGS + 1):
        assert len(load_mappings(directory)) == n
        raw = _raw()
        raw["limits"]["max_text_bytes"] += n
        (directory / f"docs-{n}.json").write_text(json.dumps(raw))
    with pytest.raises(ValueError):
        await _run(host, tmp_path)
    # Neither run reached a function of the host.
    assert host.received == []


async def test_run_once_runs_turns_until_nothing_is_due_or_its_bound(tmp_path: Path) -> None:
    server = _Assigned()
    server.due_turns = 3
    host = _Host(server)

    bounded = await _run(host, tmp_path, limits=HostLimits(turns=2))
    assert [turn.outcome for turn in bounded.turns] == ["done", "done"]
    # The bound ended the run: no claim asked what waits.
    assert server.claims == 2 and bounded.attention == []

    rest = await _run(host, tmp_path)
    assert [turn.counts["unchanged"] for turn in rest.turns] == [5]
    assert rest.attention == [_WAITING] and server.claims == 3

    # A turn the server ended stops the run: the next one claims again.
    server.due = True
    server.scripted["stored"] = [ToolResult({"code": "CLAIM_LOST"}, ["refused"], True)]
    lost = await _run(host, tmp_path)
    assert [turn.outcome for turn in lost.turns] == ["lost"] and server.claims == 4


async def test_a_server_turned_off_blocks_and_keeps_the_copies(tmp_path: Path) -> None:
    server = _Assigned()
    server.due_turns = 2
    host = _Host(server)
    first = await _run(host, tmp_path, limits=HostLimits(turns=1))
    assert [turn.counts["uploaded"] for turn in first.turns] == [5]
    read = host.upstream_calls()

    # The host turned the server off: its ref left the allow-list.
    second = await _run(host, tmp_path, allowed=frozenset())

    assert [(turn.error, turn.retired) for turn in second.turns] == [("tool_not_allowed", 0)]
    assert server.commits[-1]["error"] == "tool_not_allowed" and server.commits[-1]["done"]
    assert sorted(server.copies) == _PAGES and server.observed() == []
    assert host.upstream_calls() == read


async def test_a_result_the_channel_refuses_for_size_is_too_large(tmp_path: Path) -> None:
    server = _Assigned()
    host = _Host(server)
    host.fetch_raises["page-2"] = ReaderError("too_large")

    (turn,) = (await _run(host, tmp_path)).turns

    assert (turn.outcome, turn.error, turn.listing) == ("done", "", "complete")
    assert turn.counts == {**_NO_COUNTS, "listed": 5, "uploaded": 4, "too_large": 1}
    assert sorted(server.copies) == [page for page in _PAGES if page != "page-2"]


async def test_a_put_over_the_channels_request_cap_is_counted_and_not_sent(
    tmp_path: Path,
) -> None:
    server = _Assigned()
    host = _Host(server)
    host.upstream.documents["page-3"] = "A long line of the third page. " * 100

    limits = HostLimits(request_bytes=PUT_HEADROOM_BYTES + 1_000)
    (turn,) = (await _run(host, tmp_path, limits=limits)).turns

    assert (turn.error, turn.listing) == ("", "complete")
    assert turn.counts == {**_NO_COUNTS, "listed": 5, "uploaded": 4, "too_large": 1}
    assert [put["document_id"] for put in server.sent("put")] == [
        page for page in _PAGES if page != "page-3"
    ]


_CHANNEL_CODES = (
    "reconnect_required",
    "access_revoked",
    "server_off",
    "tool_not_allowed",
    "rate_limited",
    "upstream_unavailable",
    "timeout",
)
# The codes the engine counts on one document, read from the engine: one it gains is a
# case here. A tool listing reads no document, so each of them ends the turn there.
_DOCUMENT_CODES = sorted(sync._ONE_DOCUMENT)
_REFUSALS = [
    *((code, "call", "listed") for code in (*_CHANNEL_CODES, "none of them")),
    *(
        (code, "listing", selection)
        for selection in ("listed", "selected")
        for code in (*_CHANNEL_CODES, *_DOCUMENT_CODES, "none of them")
    ),
]


@pytest.mark.parametrize(("code", "at", "selection"), _REFUSALS)
async def test_each_channel_refusal_has_its_code(
    tmp_path: Path, code: str, at: str, selection: str
) -> None:
    # A selected source lists the tools inside its first fetch, and holds its copies.
    chosen = _PAGES[:3] if selection == "selected" else []
    raw = _selected() if chosen else _raw()
    server = _Assigned(selection=selection, profile_digest=digest(_mapping(raw)))
    if chosen:
        server.source["items"] = [{"id": page} for page in chosen]
    for page in chosen:
        server.hold(page, "r-1", "text")
    host = _Host(server)
    # Anything a function raises besides the reader's error is `upstream_unavailable`,
    # and so is a listing refused with a code that concerns one document.
    known = code in _CHANNEL_CODES
    raised = KeyError("the gateway's own error") if code == "none of them" else ReaderError(code)
    committed = code if known else "upstream_unavailable"
    if at == "listing":
        host.listing_raises = raised
    else:
        host.fetch_raises["page-2"] = raised

    (turn,) = (await _run(host, tmp_path, raw=raw)).turns

    assert (turn.outcome, turn.error, turn.listing) == ("done", committed, "partial")
    last = server.commits[-1]
    assert (last["done"], last["error"]) == (True, committed) and server.observed() == []
    if at == "listing":
        # The tools are listed once and no tool is called after a listing that was
        # refused or failed: no document is counted, uploaded or retired.
        assert host.upstream_calls() == [("list_tools",)]
        assert turn.counts == {**_NO_COUNTS, "listed": len(chosen)}
        assert sorted(server.copies) == chosen
    else:
        assert host.upstream_calls()[-1] == ("call_tool", "get", "page-2")
        assert sorted(server.copies) == ["page-1"]


@pytest.mark.parametrize("at", ["listing", "call", "loom"])
async def test_what_a_host_function_raises_when_called_is_upstream_unavailable(
    tmp_path: Path, at: str
) -> None:
    server = _Assigned()
    host = _Host(server)

    # Plain functions, which may raise before they return their awaitable.
    def list_tools(ref: str) -> Awaitable[list[ToolDefinition]]:
        if at == "listing":
            raise KeyError("the gateway's own error")
        return host.list_tools(ref)

    def call_tool(ref: str, tool: str, arguments: dict[str, Any]) -> Awaitable[ToolResult]:
        if at == ("loom" if ref == LOOM_REF else "call"):
            raise KeyError("the gateway's own error")
        return host.call_tool(ref, tool, arguments)

    summary = await run_once(
        call_tool=call_tool,
        list_tools=list_tools,
        mappings_dir=_mappings(tmp_path),
        allowed_refs=frozenset({"docs"}),
        org="acme",
        home_namespace="team",
        limits=HostLimits(),
    )

    if at == "loom":
        # The claim did not reach Loom: no turn began.
        assert summary == RunSummary() and host.received == []
    else:
        assert [(turn.outcome, turn.error) for turn in summary.turns] == [
            ("done", "upstream_unavailable")
        ]
        assert server.commits[-1]["done"] and server.observed() == [] and server.copies == {}


def _follow_up(raw: dict[str, Any]) -> dict[str, Any]:
    """`raw` as version 2, with a follow-up this build does not run."""
    call = {"tool": "get", "definition_sha256": raw["fetch"]["definition_sha256"]}
    return {
        **raw,
        "version": 2,
        "fetch": {**raw["fetch"], "follow_ups": [{"name": "comments", "call": call}]},
    }


def test_a_mapping_with_a_feature_this_build_does_not_run_is_left_out(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a mapping with a follow-up is held, which would read its documents in
    part, when the warning does not name its file, or when the version 1 mapping beside
    it is left out too."""
    directory = _mappings(tmp_path)
    (directory / "comments.json").write_text(json.dumps(_follow_up(_raw())))
    with caplog.at_level(logging.WARNING, logger="loom_source_worker.host"):
        assert list(load_mappings(directory)) == [_DIGEST]
    (line,) = [r.getMessage() for r in caplog.records if r.name == "loom_source_worker.host"]
    assert line == "mapping comments.json is left out: this worker does not run follow_ups"


async def test_a_bound_mapping_this_build_does_not_run_is_refused_before_any_call() -> None:
    """Fails when a backend given a mapping that `load_mappings` leaves out reads it in
    part instead of refusing it before any call of the host."""
    host = _Host(_Assigned())
    raw = _follow_up(_raw())
    backend = _holding(host, load(json.dumps(raw).encode()))
    with pytest.raises(ValueError, match="^the mapped reader does not run follow_ups$"):
        await backend.bind(_binding(raw))
    assert host.received == []


def test_a_mapping_over_the_budget_stops_the_run(tmp_path: Path) -> None:
    directory = _mappings(tmp_path)
    over = {**_raw(), "version": 2}
    over["list"] = {**over["list"], "id_path": "$..id"}
    (directory / "over.json").write_text(json.dumps(over))
    with pytest.raises(MappingRefused) as refused:
        load_mappings(directory)
    assert (refused.value.rule, refused.value.where) == ("expressions", "over.json:list.id_path")


_EXAMPLE = Path(__file__).parent / "fixtures" / "mapped" / "example"
_COUNT_INPUT = {
    "type": "object",
    "properties": {"collection_id": {"type": "string"}},
    "required": ["collection_id"],
    "additionalProperties": False,
}
# A live operation of the example mapping: how many pages a collection holds.
_PAGE_COUNT = {
    "name": "page_count",
    "description": "How many pages a collection holds.",
    "call": {
        "tool": "count-pages",
        "definition_sha256": definition_digest(
            ToolDefinition("count-pages", _COUNT_INPUT, None, True)
        ),
        "arguments": {"collection_id": {"$param": "collection"}},
    },
    "parameters": {
        "type": "object",
        "properties": {"collection": {"type": "string", "maxLength": 64}},
        "required": ["collection"],
        "additionalProperties": False,
    },
    "result_path": "$.pages",
    "result_schema": {"type": "integer", "minimum": 0},
    "golden": {"collection": "scope-0001"},
}


def _recording(tmp_path: Path, expect: dict[str, Any], *, count_read_only: bool = True) -> Path:
    """The example recording as the one epoch of a fixture set, with a recorded call of
    `count-pages`, which the epoch advertises read-only when `count_read_only`."""
    fixtures = tmp_path / "fixtures"
    epoch = fixtures / "e0"
    epoch.mkdir(parents=True)
    for recorded in _EXAMPLE.glob("*.json"):
        if recorded.name != "mapping.json":
            (epoch / recorded.name).write_bytes(recorded.read_bytes())
    count = {
        "name": "count-pages",
        "inputSchema": _COUNT_INPUT,
        "annotations": {"readOnlyHint": count_read_only},
    }
    tools = json.loads((_EXAMPLE / "tools.json").read_text())
    (epoch / "tools.json").write_text(json.dumps([*tools, count]))
    counted = {
        "name": "count-pages",
        "arguments": {"collection_id": "scope-0001"},
        "result": {
            "content": [{"type": "text", "text": '{"pages":4}'}],
            "isError": False,
            "structuredContent": {"pages": 4},
        },
    }
    (epoch / "count.json").write_text(json.dumps(counted))
    manifest = {"version": 1, "transport": "mcp", "scope": "scope-0001", "epochs": ["e0"]}
    (fixtures / "manifest.json").write_text(json.dumps({**manifest, "expect": expect}))
    return fixtures


def _claiming(fixtures: Path, words: list[str], **keys: Any) -> dict[str, Any]:
    """The example mapping as version 2 with `keys`, claiming `words` on `fixtures`."""
    raw: dict[str, Any] = json.loads((_EXAMPLE / "mapping.json").read_text())
    block = {
        "words": words,
        "fixtures": str(fixtures),
        "fixtures_sha256": fixtures_digest(fixtures),
    }
    return {**raw, "version": 2, "conformance": block, **keys}


def _holding(host: _Host, mapping: Mapping) -> HostBackend:
    return HostBackend(
        host.call_tool,
        host.list_tools,
        mappings={digest(mapping): mapping},
        allowed_refs=frozenset({"docs"}),
        home_namespace="team",
    )


async def test_a_mapping_that_claims_words_is_qualified_on_its_recording(tmp_path: Path) -> None:
    """Fails when a mapping's `conformance` block yields no plan, or the plan's reader
    does not read the recording the block pins through the mapping."""
    ids = [f"doc-000{n}" for n in range(1, 5)]
    raw = _claiming(_recording(tmp_path, {"ids": ids}), ["listing"])
    mapping = load(json.dumps(raw).encode())
    host = _Host(_Assigned())
    plan = _holding(host, mapping).qualification_plan(_binding(raw, items=("scope-0001",)))
    assert plan is not None
    assert (plan.spec_digest, plan.credential_mode) == (digest(mapping), "connected")
    assert outcome(await qualified(plan), "listing") == ("proven", "")
    # A mapping without the block claims nothing.
    assert _backend(host).qualification_plan(_binding()) is None


@pytest.mark.parametrize(
    ("read_only", "expected"),
    [(True, ("proven", "")), (False, ("failed", "reader:mapping_changed"))],
)
async def test_a_live_operation_is_qualified_on_its_recording(
    tmp_path: Path, read_only: bool, expected: tuple[str, str]
) -> None:
    """Fails when a mapping's live operation does not run on the recording with its
    golden parameters in its call and its result read at its path, which the result
    schema checks, or when it calls a tool the recording does not advertise read-only
    under the pinned definition."""
    fixtures = _recording(tmp_path, {"live_ops": ["page_count"]}, count_read_only=read_only)
    raw = _claiming(fixtures, ["live_ops"], live_ops=[_PAGE_COUNT])
    mapping = load(json.dumps(raw).encode())
    host = _Host(_Assigned())
    plan = _holding(host, mapping).qualification_plan(_binding(raw, items=("scope-0001",)))
    assert plan is not None and [op.name for op in plan.live_ops] == ["page_count"]
    assert outcome(await qualified(plan), "live_ops") == expected
    assert host.received == []
