"""The listing route against two scripted upstreams: one with resources, one with a
mapped search tool."""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from loom_source_worker import direct_backend, mcp_client
from loom_source_worker.credential_store import CredentialRecord
from loom_source_worker.direct_backend import ApprovedProfile, DirectBackend
from loom_source_worker.field_profile import FieldsSpec
from loom_source_worker.http_service import create_app
from loom_source_worker.mcp_client import (
    MCPBearer,
    MCPLimits,
    MCPSearchMapping,
    MCPSourceConfig,
    MCPToolMapping,
)
from loom_source_worker.protocol import (
    AccountBinding,
    AccountGrant,
    ConnectionBinding,
    ReadBinding,
    ReadGrant,
    issue_account_grant,
    issue_read_grant,
    worker_audience,
)
from loom_source_worker.read_service import ReadLimits, ReadService
from pydantic import SecretStr, ValidationError

_ENDPOINT = "https://source.example.test/mcp"
_TOKEN = "synthetic-alice-token"
_MARKER = "PLANTED-UPSTREAM-TEXT"
_INPUT = {
    "type": "object",
    "properties": {
        "q": {"type": "string"},
        "cursor": {"type": "string"},
        "kind": {"type": "string"},
    },
    "required": ["q", "kind"],
    "additionalProperties": False,
}
_OUTPUT = {
    "type": "object",
    "properties": {"results": {"type": "array"}, "next": {"type": ["string", "null"]}},
    "required": ["results"],
}
_SEARCH = MCPSearchMapping(
    name="search",
    input_schema=_INPUT,
    output_schema=_OUTPUT,
    argument_name="q",
    items_path=("results",),
    fixed_arguments={"kind": "page"},
    cursor_argument="cursor",
    next_cursor_path=("next",),
)
_SEARCH_TOOL = {"name": "search", "inputSchema": _INPUT, "outputSchema": _OUTPUT}
_OTHER_TOOL = {"name": "delete_everything", "inputSchema": {"type": "object"}}


def _reply(request_id: int, result: dict[str, Any]) -> httpx.Response:
    content = json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}).encode()
    return httpx.Response(200, content=content, headers={"content-type": "application/json"})


class _Upstream(httpx.MockTransport):
    """A scripted MCP server. A test gives one handler per JSON-RPC method; every method
    sent is recorded, a tool call with its tool's name."""

    def __init__(self, *, resources: bool = True) -> None:
        super().__init__(self._respond)
        # What the server advertises when a session opens; a test may replace it.
        self.capabilities: dict[str, Any] = {"resources": {}} if resources else {"tools": {}}
        self.sent: list[str] = []
        self.params: list[dict[str, Any]] = []
        self.handlers: dict[str, Callable[[dict[str, Any]], Any]] = {
            "tools/list": lambda params: {"tools": [_OTHER_TOOL, _SEARCH_TOOL]}
        }

    async def _respond(self, request: httpx.Request) -> httpx.Response:
        if request.method != "POST":
            return httpx.Response(405)
        assert request.headers["authorization"] == "Bearer " + _TOKEN
        body = json.loads(request.content)
        method, params = body["method"], body.get("params") or {}
        self.sent.append(method + (":" + params["name"] if method == "tools/call" else ""))
        if method == "initialize":
            result = {
                "protocolVersion": params["protocolVersion"],
                "capabilities": self.capabilities,
                "serverInfo": {"name": "scripted", "version": "1"},
            }
            return _reply(body["id"], result)
        if method == "notifications/initialized":
            return httpx.Response(202)
        self.params.append(params)
        answer = self.handlers[method](params)
        if inspect.isawaitable(answer):
            answer = await answer
        if isinstance(answer, httpx.Response):
            return answer
        if isinstance(answer, list):
            # Server-sent frames: notifications, then the result.
            frames = [*answer[:-1], {"jsonrpc": "2.0", "id": body["id"], "result": answer[-1]}]
            content = "".join(f"event: message\ndata: {json.dumps(item)}\n\n" for item in frames)
            return httpx.Response(
                200, content=content.encode(), headers={"content-type": "text/event-stream"}
            )
        return _reply(body["id"], answer)

    def calls(self, method: str) -> int:
        return sum(sent.partition(":")[0] == method for sent in self.sent)


def _found(results: list[Any], **more: Any) -> dict[str, Any]:
    return {"content": [], "structuredContent": {"results": results, **more}}


class _Worker:
    """The worker's HTTP application over one account, whose upstream is scripted."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        upstream: _Upstream,
        config: MCPSourceConfig,
        limits: ReadLimits | None = None,
    ) -> None:
        async def pin(host: str) -> ipaddress.IPv6Address:
            return ipaddress.IPv6Address("2600::10")

        def routed(config: Any, credential: Any, *, validate_access: Any, deadline: float) -> Any:
            return mcp_client.MCPSourceClient(
                config,
                credential,
                validate_access=validate_access,
                deadline=deadline,
                _transport=upstream,
            )

        monkeypatch.setattr(mcp_client, "resolve_public_address", pin)
        monkeypatch.setattr(direct_backend, "MCPSourceClient", routed)
        profile = ApprovedProfile(config, ("org",))
        self.key = Ed25519PrivateKey.generate()
        self.binding = AccountBinding(
            worker_id=uuid4(),
            org="org",
            namespace="team",
            requester="alice",
            connection_id=uuid4(),
            connection_generation=1,
            profile_digest=profile.digest,
        )
        self.record = CredentialRecord(
            binding=ConnectionBinding(
                worker_id=self.binding.worker_id,
                org="org",
                owner="alice",
                connection_id=self.binding.connection_id,
                generation=1,
                profile_digest=profile.digest,
            ),
            auth="bearer",
            state="active",
            audience=_ENDPOINT,
            token=SecretStr(_TOKEN),
            expires_at=int(time.time()) + 60,
        )
        self.service = ReadService(
            worker_id=self.binding.worker_id,
            issuer="loom",
            verifier=self.key.public_key(),
            backend=DirectBackend(self, (profile,)),
            limits=limits
            or ReadLimits(
                concurrent=4, concurrent_per_org=4, timeout_seconds=5, content_bytes=2048
            ),
        )
        self.app = create_app(self.service)

    async def get(self, connection_id: UUID) -> CredentialRecord:
        assert connection_id == self.binding.connection_id
        return self.record

    def reconnect_elsewhere(self) -> None:
        """A newer generation replaces the connection the grant names."""
        newer = self.record.binding.model_copy(update={"generation": 2})
        self.record = self.record.model_copy(update={"binding": newer})

    def grant(self, query: str = "", cursor: str | None = None, *, lifetime: int = 10) -> str:
        grant = AccountGrant(
            request_id=uuid4(),
            operation="search" if query else "list",
            binding=self.binding,
            query=query,
            cursor=cursor,
        )
        return issue_account_grant(grant, issuer="loom", key=self.key, lifetime_seconds=lifetime)

    def signed(self, *, expires_in: int = 10, **grant: Any) -> str:
        """A grant signed by Loom's key whose claims the grant model never checked."""
        now = int(time.time())
        fields = {
            "version": 1,
            "request_id": str(uuid4()),
            "operation": "list",
            "binding": self.binding.model_dump(mode="json"),
            "query": "",
            "cursor": None,
            **grant,
        }
        claims = {
            "iss": "loom",
            "aud": worker_audience(self.binding.worker_id),
            "iat": now + min(expires_in, 0) - 10,
            "exp": now + expires_in,
            "grant": fields,
        }
        return jwt.encode(claims, self.key, algorithm="EdDSA")

    async def post(self, token: str, path: str = "/v1/list", **request: Any) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(base_url="http://worker.test", transport=transport) as loom:
            return await loom.post(path, headers={"Authorization": "Bearer " + token}, **request)

    async def page(self, query: str = "", cursor: str | None = None) -> httpx.Response:
        return await self.post(self.grant(query, cursor))


def _config(**fields: Any) -> MCPSourceConfig:
    return MCPSourceConfig(endpoint=_ENDPOINT, bearer_audience=_ENDPOINT, **fields)


@pytest.fixture
def resources(monkeypatch: pytest.MonkeyPatch) -> tuple[_Worker, _Upstream]:
    upstream = _Upstream()
    return _Worker(monkeypatch, upstream, _config()), upstream


@pytest.fixture
def tools(monkeypatch: pytest.MonkeyPatch) -> tuple[_Worker, _Upstream]:
    upstream = _Upstream(resources=False)
    return _Worker(monkeypatch, upstream, _config(search=_SEARCH)), upstream


def _refused(response: httpx.Response, status: int, code: str) -> None:
    assert (response.status_code, response.json()) == (status, {"status": code})
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.asyncio
async def test_a_resource_server_lists_ids_and_titles_page_by_page(
    resources: tuple[_Worker, _Upstream],
) -> None:
    worker, upstream = resources
    pages = {
        None: {
            "resources": [
                {"uri": "urn:fixture:Doc%20One", "name": "one", "title": "First"},
                {"uri": "https://docs.example.test/Two?rev=1", "name": "Named"},
                {"uri": "urn:fixture:three", "name": "Fallback", "title": ""},
                {"uri": "urn:fixture:four", "name": "four", "title": "bell\x07"},
                {"uri": "urn:fixture:five", "name": "five", "title": 5},
            ],
            "nextCursor": "page-2",
        },
        "page-2": {"resources": [{"uri": "urn:fixture:six", "name": "x" * 2049}]},
    }
    upstream.handlers["resources/list"] = lambda params: pages[params.get("cursor")]

    first = await worker.page()
    assert first.status_code == 200 and first.headers["Cache-Control"] == "no-store"
    assert set(first.json()) == {"status", "request_id", "items", "next_cursor", "complete"}
    assert first.json()["items"] == [
        {"id": "urn:fixture:Doc%20One", "title": "First"},
        {"id": "https://docs.example.test/Two?rev=1", "title": "Named"},
        {"id": "urn:fixture:three", "title": "Fallback"},
        # A title that cannot be shown is replaced by the id.
        {"id": "urn:fixture:four", "title": "urn:fixture:four"},
        {"id": "urn:fixture:five", "title": "urn:fixture:five"},
    ]
    assert (first.json()["next_cursor"], first.json()["complete"]) == ("page-2", False)

    second = await worker.page(cursor=first.json()["next_cursor"])
    assert second.json()["items"] == [{"id": "urn:fixture:six", "title": "urn:fixture:six"}]
    assert (second.json()["next_cursor"], second.json()["complete"]) == (None, True)
    assert upstream.params == [{}, {"cursor": "page-2"}]


@pytest.mark.asyncio
async def test_a_server_with_no_resource_answers_an_empty_complete_page(
    resources: tuple[_Worker, _Upstream],
) -> None:
    worker, upstream = resources
    upstream.handlers["resources/list"] = lambda params: {"resources": []}
    answer = (await worker.page()).json()
    assert (answer["items"], answer["next_cursor"], answer["complete"]) == ([], None, True)


@pytest.mark.asyncio
async def test_a_tool_server_searches_and_follows_its_cursor(
    tools: tuple[_Worker, _Upstream],
) -> None:
    worker, upstream = tools

    def search(params: dict[str, Any]) -> dict[str, Any]:
        if params["arguments"]["q"] == "nothing":
            return _found([])
        if "cursor" not in params["arguments"]:
            return _found([{"id": "doc-1", "title": "One"}, {"id": "doc-2"}], next="after-2")
        return _found([{"id": "doc-3", "title": None}], next=None)

    upstream.handlers["tools/call"] = search

    first = (await worker.page("alpha")).json()
    assert first["items"] == [{"id": "doc-1", "title": "One"}, {"id": "doc-2", "title": "doc-2"}]
    assert (first["next_cursor"], first["complete"]) == ("after-2", False)
    second = (await worker.page("alpha", first["next_cursor"])).json()
    assert second["items"] == [{"id": "doc-3", "title": "doc-3"}]
    assert (second["next_cursor"], second["complete"]) == (None, True)
    calls = [params for params in upstream.params if "name" in params]
    assert calls == [
        {"name": "search", "arguments": {"kind": "page", "q": "alpha"}},
        {"name": "search", "arguments": {"kind": "page", "q": "alpha", "cursor": "after-2"}},
    ]
    empty = (await worker.page("nothing")).json()
    assert (empty["items"], empty["next_cursor"], empty["complete"]) == ([], None, True)


@pytest.mark.asyncio
async def test_a_search_through_a_mapping_without_a_cursor_is_never_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream = _Upstream(resources=False)
    mapping = replace(_SEARCH, cursor_argument=None, next_cursor_path=None)
    worker = _Worker(monkeypatch, upstream, _config(search=mapping))
    upstream.handlers["tools/call"] = lambda params: _found([{"id": "doc-1"}])
    answer = (await worker.page("alpha")).json()
    assert (answer["items"], answer["complete"]) == ([{"id": "doc-1", "title": "doc-1"}], False)
    # Nothing in the mapping could send the cursor.
    _refused(await worker.page("alpha", "invented"), 422, "unsupported")
    assert upstream.calls("tools/call") == 1


@pytest.mark.asyncio
async def test_a_search_beside_a_read_field_profile_answers_each_row_by_its_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a search row's title, which no field profile reads, leaves the worker
    while the profile's read mapping keeps what may leave of a document."""
    upstream = _Upstream(resources=False)
    read_input = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    read_tool = {"name": "read", "inputSchema": read_input, "outputSchema": {"type": "object"}}
    upstream.handlers["tools/list"] = lambda params: {"tools": [_SEARCH_TOOL, read_tool]}
    fields = FieldsSpec.model_validate_json(json.dumps({"keep": ["id", "text", "title", "uri"]}))
    read = MCPToolMapping("read", read_input, {"type": "object"}, "id", fields=fields)
    worker = _Worker(monkeypatch, upstream, _config(search=_SEARCH, read=read))
    rows = [{"id": "doc-1", "title": _MARKER}, {"id": "doc-2"}]
    upstream.handlers["tools/call"] = lambda params: _found(rows, next=None)
    answer = (await worker.page("alpha")).json()
    assert answer["items"] == [{"id": "doc-1", "title": "doc-1"}, {"id": "doc-2", "title": "doc-2"}]


@pytest.mark.asyncio
async def test_no_resources_and_no_search_mapping_are_unsupported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream = _Upstream(resources=False)
    worker = _Worker(monkeypatch, upstream, _config())
    _refused(await worker.page(), 422, "unsupported")
    assert upstream.calls("resources/list") == 0
    sent = list(upstream.sent)
    _refused(await worker.page("alpha"), 422, "unsupported")
    assert upstream.sent == sent  # a profile without the mapping opens no session


@pytest.mark.asyncio
async def test_a_listing_on_a_profile_that_reads_by_a_tool_is_unsupported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream = _Upstream()
    read = MCPToolMapping(
        name="read",
        input_schema={"type": "object", "properties": {"id": {"type": "string"}}},
        output_schema={"type": "object"},
        argument_name="id",
    )
    worker = _Worker(monkeypatch, upstream, _config(read=read, search=_SEARCH))
    _refused(await worker.page(), 422, "unsupported")
    assert upstream.sent == []
    upstream.handlers["tools/call"] = lambda params: _found([{"id": "doc-1"}])
    assert (await worker.page("alpha")).status_code == 200


@pytest.mark.asyncio
async def test_text_is_never_in_a_listing_answer(
    resources: tuple[_Worker, _Upstream], monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, upstream = resources
    row = {
        "uri": "urn:fixture:doc",
        "name": "Listed",
        "description": _MARKER,
        "mimeType": _MARKER,
        "annotations": {"audience": [_MARKER]},
        "_meta": {"text": _MARKER},
        "text": _MARKER,
    }
    upstream.handlers["resources/list"] = lambda params: {
        "resources": [row],
        "_meta": {"note": _MARKER},
        "instructions": _MARKER,
    }
    listed = await worker.page()
    assert listed.json()["items"] == [{"id": "urn:fixture:doc", "title": "Listed"}]
    assert _MARKER not in listed.text

    searched_upstream = _Upstream(resources=False)
    searcher = _Worker(monkeypatch, searched_upstream, _config(search=_SEARCH))
    item = {"id": "doc-1", "title": "Found", "text": _MARKER, "uri": _MARKER, "rev": _MARKER}
    searched_upstream.handlers["tools/call"] = lambda params: {
        "content": [{"type": "text", "text": _MARKER}],
        "structuredContent": {"results": [item], "summary": _MARKER},
        "_meta": {"note": _MARKER},
    }
    searched = await searcher.page("alpha")
    assert searched.json()["items"] == [{"id": "doc-1", "title": "Found"}]
    assert _MARKER not in searched.text
    assert set(searched.json()) == {"status", "request_id", "items", "next_cursor", "complete"}


@pytest.mark.asyncio
async def test_a_read_grant_is_refused_by_the_listing_route_and_the_reverse(
    resources: tuple[_Worker, _Upstream],
) -> None:
    worker, upstream = resources
    upstream.handlers["resources/list"] = lambda params: {"resources": []}
    read = ReadBinding(
        **worker.binding.model_dump(),
        source_id=uuid4(),
        selection_generation=1,
        resource_id="urn:fixture:doc",
    )
    for operation in ("live", "check_access"):
        grant = ReadGrant(request_id=uuid4(), operation=operation, binding=read)
        token = issue_read_grant(grant, issuer="loom", key=worker.key, lifetime_seconds=10)
        _refused(await worker.post(token), 403, "denied")
    for path in ("/v1/live", "/v1/check-access"):
        _refused(await worker.post(worker.grant(), path), 403, "denied")
    assert upstream.sent == []
    assert (await worker.page()).status_code == 200


@pytest.mark.asyncio
async def test_a_query_or_cursor_over_its_bound_is_refused(
    tools: tuple[_Worker, _Upstream],
) -> None:
    worker, upstream = tools
    upstream.handlers["tools/call"] = lambda params: _found([])
    refused = (
        {"operation": "search", "query": "q" * 4001},
        {"operation": "search", "query": "é" * 2001},  # 4,002 bytes
        {"operation": "search", "query": "line\nbreak"},
        {"operation": "search", "query": "c1\u0085"},
        {"cursor": "c" * 2049},
        {"cursor": ""},
        {"cursor": "tab\tbed"},
    )
    for fields in refused:
        with pytest.raises(ValidationError):
            AccountGrant.model_validate(
                {"request_id": uuid4(), "operation": "list", "query": "", "cursor": None}
                | fields
                | {"binding": worker.binding}
            )
        _refused(await worker.post(worker.signed(**fields)), 403, "denied")
    assert upstream.sent == []
    # At the bound the grant is served.
    assert (await worker.page("q" * 4000, "c" * 2048)).status_code == 200


@pytest.mark.asyncio
async def test_a_list_grant_with_a_query_and_a_search_grant_without_one_are_refused(
    tools: tuple[_Worker, _Upstream],
) -> None:
    worker, upstream = tools
    for fields in ({"operation": "list", "query": "alpha"}, {"operation": "search", "query": ""}):
        with pytest.raises(ValidationError):
            AccountGrant(request_id=uuid4(), binding=worker.binding, cursor=None, **fields)
        _refused(await worker.post(worker.signed(**fields)), 403, "denied")
    _refused(await worker.post(worker.signed(operation="live")), 403, "denied")
    assert upstream.sent == []


@pytest.mark.asyncio
async def test_a_request_with_a_body_is_refused(resources: tuple[_Worker, _Upstream]) -> None:
    worker, upstream = resources
    upstream.handlers["resources/list"] = lambda params: {"resources": []}
    _refused(await worker.post(worker.grant(), content=b"{}"), 400, "invalid")
    _refused(await worker.post(worker.grant(), params={"cursor": "page-2"}), 400, "invalid")
    assert upstream.sent == []
    assert (await worker.page()).status_code == 200


@pytest.mark.asyncio
async def test_an_expired_grant_is_refused_and_a_grant_reads_only_its_own_query_and_cursor(
    tools: tuple[_Worker, _Upstream],
) -> None:
    worker, upstream = tools
    upstream.handlers["tools/call"] = lambda params: _found(
        [{"id": "for-" + params["arguments"]["q"] + "-" + params["arguments"]["cursor"]}]
    )
    expired = worker.signed(expires_in=-1, operation="search", query="alpha", cursor="c1")
    _refused(await worker.post(expired), 403, "denied")
    assert upstream.sent == []

    token = worker.grant("alpha", "c1")
    first, second = await worker.post(token), await worker.post(token)
    assert first.json() == second.json()
    assert first.json()["items"] == [{"id": "for-alpha-c1", "title": "for-alpha-c1"}]
    sent = [params["arguments"] for params in upstream.params if "name" in params]
    assert sent == [{"kind": "page", "q": "alpha", "cursor": "c1"}] * 2


@pytest.mark.asyncio
async def test_a_repeated_cursor_is_refused(
    resources: tuple[_Worker, _Upstream], monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, upstream = resources
    row = {"uri": "urn:fixture:doc", "name": "Doc"}
    upstream.handlers["resources/list"] = lambda params: {"resources": [row], "nextCursor": "c1"}
    assert (await worker.page()).json()["next_cursor"] == "c1"
    _refused(await worker.page(cursor="c1"), 422, "unsupported")
    # A cursor no later grant could carry is refused too.
    upstream.handlers["resources/list"] = lambda params: {
        "resources": [row],
        "nextCursor": "c" * 2049,
    }
    _refused(await worker.page(), 422, "unsupported")

    searched = _Upstream(resources=False)
    searcher = _Worker(monkeypatch, searched, _config(search=_SEARCH))
    searched.handlers["tools/call"] = lambda params: _found([{"id": "doc-1"}], next="c1")
    assert (await searcher.page("alpha")).json()["next_cursor"] == "c1"
    _refused(await searcher.page("alpha", "c1"), 422, "unsupported")


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", [17, "", True, ["c1"], "c1\x00", "c" * 2049])
async def test_a_next_cursor_the_worker_cannot_carry_is_refused(
    cursor: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = _Upstream()
    lister = _Worker(monkeypatch, listed, _config())
    row = {"uri": "urn:fixture:doc", "name": "Doc"}
    listed.handlers["resources/list"] = lambda params: {"resources": [row], "nextCursor": cursor}
    _refused(await lister.page(), 422, "unsupported")

    # The output schema admits any value at the cursor path: the worker checks it.
    searched = _Upstream(resources=False)
    schema = {**_OUTPUT, "properties": {"results": {"type": "array"}}}
    searched.handlers["tools/list"] = lambda params: {
        "tools": [{**_SEARCH_TOOL, "outputSchema": schema}]
    }
    searcher = _Worker(
        monkeypatch, searched, _config(search=replace(_SEARCH, output_schema=schema))
    )
    searched.handlers["tools/call"] = lambda params: _found([{"id": "doc-1"}], next=cursor)
    answer = await searcher.page("alpha")
    if cursor == "":
        # An empty value at the cursor path names no next page.
        assert (answer.json()["next_cursor"], answer.json()["complete"]) == (None, True)
    else:
        _refused(answer, 422, "unsupported")


@pytest.mark.asyncio
@pytest.mark.parametrize("results", ["text", {"id": "doc-1"}, None, 7])
async def test_search_results_that_are_not_a_list_are_refused(
    results: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = _Upstream(resources=False)
    schema = {"type": "object"}
    upstream.handlers["tools/list"] = lambda params: {
        "tools": [{**_SEARCH_TOOL, "outputSchema": schema}]
    }
    worker = _Worker(monkeypatch, upstream, _config(search=replace(_SEARCH, output_schema=schema)))
    upstream.handlers["tools/call"] = lambda params: _found(results)
    _refused(await worker.page("alpha"), 422, "unsupported")
    assert upstream.calls("tools/call") == 1


@pytest.mark.asyncio
async def test_a_search_title_that_cannot_be_shown_is_replaced_by_the_id(
    tools: tuple[_Worker, _Upstream],
) -> None:
    worker, upstream = tools
    titles = ["", True, 7, ["One"], "bell\x07", "t" * 2049]
    found = [{"id": f"doc-{number}", "title": title} for number, title in enumerate(titles)]
    upstream.handlers["tools/call"] = lambda params: _found(found)
    answer = (await worker.page("alpha")).json()
    assert answer["items"] == [
        {"id": f"doc-{number}", "title": f"doc-{number}"} for number in range(len(titles))
    ]
    assert answer["complete"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fixed", [{"kind": 5}, {"kind": "page", "other": "x"}], ids=["wrong-type", "undeclared"]
)
async def test_fixed_arguments_the_input_schema_refuses_are_not_sent(
    fixed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = _Upstream(resources=False)
    worker = _Worker(monkeypatch, upstream, _config(search=replace(_SEARCH, fixed_arguments=fixed)))
    upstream.handlers["tools/call"] = lambda params: _found([{"id": "doc-1"}])
    _refused(await worker.page("alpha"), 422, "unsupported")
    assert upstream.calls("tools/call") == 0


@pytest.mark.asyncio
async def test_a_page_over_the_result_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    limits = MCPLimits(max_results=2)
    upstream = _Upstream()
    worker = _Worker(monkeypatch, upstream, _config(limits=limits))
    rows = [{"uri": f"urn:fixture:{number}", "name": "Doc"} for number in range(3)]
    upstream.handlers["resources/list"] = lambda params: {"resources": rows}
    _refused(await worker.page(), 422, "unsupported")
    rows.pop()
    assert len((await worker.page()).json()["items"]) == 2

    searched = _Upstream(resources=False)
    searcher = _Worker(monkeypatch, searched, _config(limits=limits, search=_SEARCH))
    found = [{"id": f"doc-{number}"} for number in range(3)]
    searched.handlers["tools/call"] = lambda params: _found(found)
    _refused(await searcher.page("alpha"), 422, "unsupported")
    found.pop()
    assert len((await searcher.page("alpha")).json()["items"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("searched", "row"),
    [
        (False, {"uri": "HTTPS://Docs.Example.test/Respelled", "name": "x"}),
        (False, {"uri": "https://user:secret@docs.example.test/doc", "name": "x"}),
        (False, {"uri": "urn:fixture:c1\u0085control", "name": "x"}),
        (False, {"uri": "urn:fixture:" + "a" * 2048, "name": "x"}),
        (False, {"name": "no uri"}),
        (False, "not an object"),
        (True, {"id": "c1\u0085control", "title": "x"}),
        (True, {"id": "a" * 2049, "title": "x"}),
        (True, {"id": "   ", "title": "x"}),
        (True, {"id": 7, "title": "x"}),
        (True, {"title": "no id"}),
        (True, "not an object"),
    ],
)
async def test_a_row_the_worker_could_not_read_is_left_out_and_the_page_is_not_complete(
    searched: bool, row: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = _Upstream(resources=not searched)
    config = _config(search=_SEARCH) if searched else _config()
    worker = _Worker(monkeypatch, upstream, config)
    names = ("id", "title") if searched else ("uri", "name")
    kept = [
        dict(zip(names, pair, strict=True))
        for pair in (("urn:fixture:a", "A"), ("urn:fixture:b", "B"))
    ]
    rows = [kept[0], row, kept[1]]
    upstream.handlers["resources/list"] = lambda params: {"resources": rows}
    upstream.handlers["tools/call"] = lambda params: _found(rows)
    query = "alpha" if searched else ""
    expected = [{"id": "urn:fixture:a", "title": "A"}, {"id": "urn:fixture:b", "title": "B"}]

    partial = (await worker.page(query)).json()
    assert (partial["items"], partial["complete"]) == (expected, False)
    del rows[1]
    whole = (await worker.page(query)).json()
    assert (whole["items"], whole["complete"]) == (expected, True)


@pytest.mark.asyncio
async def test_a_tool_list_change_during_a_search_is_refused(
    tools: tuple[_Worker, _Upstream],
) -> None:
    worker, upstream = tools
    changed = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
    upstream.handlers["tools/call"] = lambda params: [changed, _found([{"id": "doc-1"}])]
    _refused(await worker.page("alpha"), 422, "unsupported")
    upstream.handlers["tools/call"] = lambda params: [_found([{"id": "doc-1"}])]
    assert (await worker.page("alpha")).status_code == 200


@pytest.mark.asyncio
async def test_a_tool_list_change_does_not_refuse_a_call_that_uses_no_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A profile with a search mapping still lists and reads by the protocol's own calls.
    upstream = _Upstream()
    config = _config(search=_SEARCH)
    worker = _Worker(monkeypatch, upstream, config)
    changed = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
    row = {"uri": "urn:fixture:doc", "name": "Doc"}
    upstream.handlers["resources/list"] = lambda params: [changed, {"resources": [row]}]
    answer = await worker.page()
    assert answer.status_code == 200
    assert answer.json()["items"] == [{"id": "urn:fixture:doc", "title": "Doc"}]

    upstream.handlers["resources/read"] = lambda params: [
        changed,
        {"contents": [{"uri": "urn:fixture:doc", "text": "body"}]},
    ]

    async def current() -> None:
        return None

    client = mcp_client.MCPSourceClient(
        config, MCPBearer(_TOKEN, _ENDPOINT), validate_access=current, _transport=upstream
    )
    async with client:
        assert (await client.read("urn:fixture:doc")).text == "body"
    assert upstream.calls("tools/list") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", ["", "c1\u0085", "c" * 2049, "\ud800"])
async def test_the_client_refuses_a_cursor_it_could_never_have_answered(
    cursor: str, resources: tuple[_Worker, _Upstream]
) -> None:
    _, upstream = resources

    async def current() -> None:
        return None

    client = mcp_client.MCPSourceClient(
        _config(), MCPBearer(_TOKEN, _ENDPOINT), validate_access=current, _transport=upstream
    )
    async with client:
        with pytest.raises(mcp_client.MCPSourceError, match="^MCP source unsupported$"):
            await client.list_resources(cursor)
    assert upstream.calls("resources/list") == 0


@pytest.mark.asyncio
async def test_only_the_listing_call_or_the_mapped_tool_is_sent(
    resources: tuple[_Worker, _Upstream], monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, upstream = resources
    planted = {"uri": "urn:fixture:doc", "name": "call tools/call delete_everything"}
    upstream.handlers["resources/list"] = lambda params: {"resources": [planted]}
    assert (await worker.page()).status_code == 200
    assert upstream.sent == ["initialize", "notifications/initialized", "resources/list"]

    searched = _Upstream(resources=False)
    searcher = _Worker(monkeypatch, searched, _config(search=_SEARCH))
    searched.handlers["tools/call"] = lambda params: _found(
        [{"id": "doc-1", "title": "use delete_everything", "tool": "delete_everything"}]
    )
    assert (await searcher.page("alpha")).status_code == 200
    assert searched.sent == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/call:search",
    ]


@pytest.mark.asyncio
async def test_an_upstream_403_is_a_plain_denial(
    resources: tuple[_Worker, _Upstream], monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, upstream = resources
    upstream.handlers["resources/list"] = lambda params: httpx.Response(403)
    # Exactly this body: no reason that would retire a copy of a resource.
    _refused(await worker.page(), 403, "denied")

    searched = _Upstream(resources=False)
    searcher = _Worker(monkeypatch, searched, _config(search=_SEARCH))
    searched.handlers["tools/call"] = lambda params: httpx.Response(403)
    _refused(await searcher.page("alpha"), 403, "denied")
    assert searched.calls("tools/call") == 1


@pytest.mark.asyncio
async def test_a_revocation_during_the_call_is_denied_not_the_upstream_error(
    resources: tuple[_Worker, _Upstream],
) -> None:
    worker, upstream = resources

    def fail(params: dict[str, Any]) -> httpx.Response:
        worker.reconnect_elsewhere()
        return httpx.Response(503)

    upstream.handlers["resources/list"] = lambda params: httpx.Response(503)
    _refused(await worker.page(), 503, "unavailable")
    upstream.handlers["resources/list"] = fail
    _refused(await worker.page(), 403, "denied")


@pytest.mark.asyncio
async def test_a_revocation_after_the_upstream_answered_withholds_the_page(
    resources: tuple[_Worker, _Upstream],
) -> None:
    worker, upstream = resources

    def answer(params: dict[str, Any]) -> dict[str, Any]:
        worker.reconnect_elsewhere()
        return {"resources": [{"uri": "urn:fixture:doc", "name": "Doc"}]}

    upstream.handlers["resources/list"] = answer
    _refused(await worker.page(), 403, "denied")


@pytest.mark.asyncio
async def test_the_credential_in_a_query_is_denied_and_in_a_title_is_unsupported(
    tools: tuple[_Worker, _Upstream],
) -> None:
    worker, upstream = tools
    _refused(await worker.page("find " + _TOKEN), 403, "denied")
    _refused(await worker.page("alpha", "after-" + _TOKEN), 403, "denied")
    assert upstream.sent == []
    for item, more in (
        ({"id": "doc-1", "title": "leaked " + _TOKEN}, {}),
        ({"id": "doc-" + _TOKEN}, {}),
        ({"id": "doc-1"}, {"next": "after-" + _TOKEN}),
    ):
        upstream.handlers["tools/call"] = lambda params, item=item, more=more: _found(
            [item], **more
        )
        _refused(await worker.page("alpha"), 422, "unsupported")
    upstream.handlers["tools/call"] = lambda params: _found([{"id": "doc-1"}])
    assert (await worker.page("alpha")).status_code == 200


@pytest.mark.asyncio
async def test_cancellation_reaches_the_upstream_request(
    resources: tuple[_Worker, _Upstream],
) -> None:
    worker, upstream = resources
    started, cancelled, left = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def stall(params: dict[str, Any]) -> dict[str, Any]:
        started.set()
        try:
            return await asyncio.Future[dict[str, Any]]()
        finally:
            cancelled.set()

    async def receive() -> dict[str, Any]:
        await left.wait()
        return {"type": "http.disconnect"}

    sent: list[Any] = []

    async def send(message: Any) -> None:
        sent.append(message)

    upstream.handlers["resources/list"] = stall
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": "/v1/list",
        "raw_path": b"/v1/list",
        "query_string": b"",
        "headers": [(b"authorization", ("Bearer " + worker.grant()).encode())],
    }
    async with asyncio.timeout(5):
        request = asyncio.create_task(worker.app(scope, receive, send))
        await started.wait()
        assert worker.service._total == 1
        left.set()  # Loom disconnects
        await request
        await cancelled.wait()
    assert sent == []
    assert worker.service._total == 0 and worker.service._by_org == {}


class _Trickle(httpx.AsyncByteStream):
    """A reply that arrives a byte a second."""

    def __init__(self, content: bytes) -> None:
        self.content = content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for byte in self.content:
            yield bytes([byte])
            await asyncio.sleep(1)


@pytest.mark.asyncio
async def test_upstreams_that_trickle_or_never_end(monkeypatch: pytest.MonkeyPatch) -> None:
    # A reply of a byte a second ends at the grant's deadline, not at the reply's end.
    upstream = _Upstream()
    worker = _Worker(monkeypatch, upstream, _config())
    page = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"resources": []}}).encode()
    upstream.handlers["resources/list"] = lambda params: httpx.Response(
        200, stream=_Trickle(page), headers={"content-type": "application/json"}
    )
    began = time.monotonic()
    _refused(await worker.post(worker.grant(lifetime=2)), 504, "timeout")
    assert time.monotonic() - began < 4
    assert worker.service._total == 0

    # A tool list that always names a next page ends at the profile's page limit.
    endless = _Upstream(resources=False)
    searcher = _Worker(monkeypatch, endless, _config(search=_SEARCH))
    endless.handlers["tools/list"] = lambda params: {
        "tools": [{"name": f"tool-{endless.calls('tools/list')}", "inputSchema": {}}],
        "nextCursor": f"tools-{endless.calls('tools/list')}",
    }
    _refused(await searcher.page("alpha"), 422, "unsupported")
    assert endless.calls("tools/list") == MCPLimits().max_pages
    assert endless.calls("tools/call") == 0

    # A listing that always names a next cursor is one page a call: the worker follows none.
    forever = _Upstream()
    limits = ReadLimits(concurrent=4, concurrent_per_org=4, timeout_seconds=5, content_bytes=2048)
    lister = _Worker(monkeypatch, forever, _config(), limits)
    release, holding = asyncio.Event(), asyncio.Event()
    held = most = 0

    async def next_page(params: dict[str, Any]) -> dict[str, Any]:
        nonlocal held, most
        held += 1
        most = max(most, held)
        if held == limits.concurrent:
            holding.set()
        try:
            await release.wait()
        finally:
            held -= 1
        return {
            "resources": [{"uri": "urn:fixture:doc", "name": "Doc"}],
            "nextCursor": "after-" + params.get("cursor", "start"),
        }

    forever.handlers["resources/list"] = next_page
    release.set()
    answer = (await lister.page(cursor="c0")).json()
    assert (answer["next_cursor"], answer["complete"]) == ("after-c0", False)
    assert forever.calls("resources/list") == 1

    # Sixty-four such calls at once hold the read slots and no more.
    release.clear()
    held = most = 0
    async with asyncio.timeout(10):
        calls = [asyncio.create_task(lister.page()) for _ in range(64)]
        await holding.wait()
        refused = len(calls) - limits.concurrent
        while sum(call.done() for call in calls) < refused:
            await asyncio.wait(
                [call for call in calls if not call.done()], return_when=asyncio.FIRST_COMPLETED
            )
        assert lister.service._total == limits.concurrent
        release.set()
        statuses = [(await call).status_code for call in calls]
    assert most == limits.concurrent
    assert sorted(statuses) == [200] * limits.concurrent + [429] * refused
    assert lister.service._total == 0 and lister.service._by_org == {}
