from __future__ import annotations

import asyncio
import io
import ipaddress
import json
import urllib.request
from collections.abc import AsyncIterator
from dataclasses import FrozenInstanceError, replace
from typing import Any

import dns.asyncresolver
import httpx
import pytest
from loom_source_worker import mcp_client
from loom_source_worker._mcp_transport import resolve_public_address
from loom_source_worker._syntax import MAX_METADATA_BYTES
from loom_source_worker.direct_backend import ApprovedProfile
from loom_source_worker.field_profile import FieldsSpec
from loom_source_worker.main import _parse_settings
from loom_source_worker.mcp_client import (
    MCPBearer,
    MCPDataPolicy,
    MCPLimits,
    MCPSourceClient,
    MCPSourceConfig,
    MCPSourceError,
    MCPToolMapping,
    validate_mcp_tool_mapping,
)

_ENDPOINT = "https://source.example:8443/mcp"
_AUDIENCE = "https://source.example:8443/resource"
_DOCUMENT = "mcp://fixture/document"


async def _authorized() -> None:
    return None


def test_equivalent_effective_deadlines_share_one_approved_profile_digest() -> None:
    raw: dict[str, Any] = {
        "transport": "tls_proxy_unix",
        "worker_id": "83d061b4-2542-4db7-adc0-4b81b3280c08",
        "issuer": "synthetic-grants",
        "vault": {"origin": "https://vault.example", "mount": "connections"},
        "read_limits": {
            "concurrent": 4,
            "concurrent_per_org": 2,
            "timeout_seconds": 5,
            "content_bytes": 4096,
        },
        "profiles": [{"organizations": ["tenant"], "config": {"endpoint": _ENDPOINT}}],
    }
    omitted = _parse_settings(json.dumps(raw).encode()).profiles[0]
    raw["profiles"][0]["config"]["limits"] = {
        "timeout_seconds": 30.0,
        "request_seconds": 10.0,
    }
    explicit = _parse_settings(json.dumps(raw).encode()).profiles[0]
    direct = ApprovedProfile(
        MCPSourceConfig(_ENDPOINT, limits=MCPLimits(timeout_seconds=30, request_seconds=10)),
        ("tenant",),
    )
    assert omitted.digest == explicit.digest == direct.digest


@pytest.fixture(autouse=True)
def _no_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse_resolver() -> None:
        pytest.fail("unexpected DNS lookup")

    monkeypatch.setattr(dns.asyncresolver, "Resolver", refuse_resolver)


@pytest.fixture
def pin(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    resolutions: list[str] = []

    async def resolve(host: str) -> ipaddress.IPv6Address:
        resolutions.append(host)
        return ipaddress.IPv6Address("2600::10")

    monkeypatch.setattr(mcp_client, "resolve_public_address", resolve)
    return resolutions


class _Source(httpx.MockTransport):
    def __init__(self) -> None:
        super().__init__(self.respond)
        self.calls: list[tuple[httpx.Request, str]] = []
        self.tool: dict[str, Any] | None = None
        self.tool_result: dict[str, Any] = {"content": []}
        self.tools_page: dict[str, Any] | None = None
        self.read_started = asyncio.Event()
        self.read_cancelled = asyncio.Event()
        self.closed = False
        self.close_started = asyncio.Event()
        self.release_close: asyncio.Event | None = None
        self.stall = False
        self.redirect = False
        self.content_encoding = "identity"
        self.resource_text = "synthetic text"
        self.resource_uri = _DOCUMENT
        self.resource_parts = 1
        self.initialize_error: int | None = None
        self.resource_error: int | None = None
        self.resource_transport_error: httpx.TransportError | None = None
        self.resource_rpc_error = False
        self.resource_rpc_code = -32603
        self.resource_extensions: dict[str, Any] = {}
        self.notifications: _IdleBody | None = None
        self.termination: _IdleBody | None = None
        self.termination_status = 204
        self.termination_error: httpx.TransportError | None = None
        self.change_tools_during_discovery = False

    async def aclose(self) -> None:
        self.close_started.set()
        if self.release_close is not None:
            await self.release_close.wait()
        self.closed = True

    async def respond(self, request: httpx.Request) -> httpx.Response:
        if request.method != "POST":
            self.calls.append((request, request.method))
            if request.method == "GET" and self.notifications is not None:
                assert request.extensions["timeout"]["read"] is None
                return httpx.Response(
                    200, stream=self.notifications, headers={"content-type": "text/event-stream"}
                )
            if request.method == "DELETE":
                if self.termination_error is not None:
                    raise self.termination_error
                if self.termination is not None:
                    return httpx.Response(200, stream=self.termination)
                return httpx.Response(self.termination_status)
            return httpx.Response(405)
        body = json.loads(request.content)
        method = body["method"]
        self.calls.append((request, method))
        if method == "initialize":
            if self.initialize_error is not None:
                return httpx.Response(self.initialize_error)
            if self.redirect:
                return httpx.Response(307, headers={"location": "https://other.example/mcp"})
            capabilities = {"resources": {}} if self.tool is None else {"tools": {}}
            result = {
                "protocolVersion": body["params"]["protocolVersion"],
                "capabilities": capabilities,
                "serverInfo": {"name": "fixture", "version": "1"},
            }
            return _json_response(body["id"], result, **{"mcp-session-id": "synthetic-session"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "resources/read":
            self.read_started.set()
            if self.resource_error is not None:
                return httpx.Response(self.resource_error)
            if self.resource_rpc_error:
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "error": {"code": self.resource_rpc_code, "message": "synthetic error"},
                    },
                )
            if self.stall:
                try:
                    await asyncio.Future[None]()
                finally:
                    self.read_cancelled.set()
            result = {
                "contents": [{"uri": self.resource_uri, "text": self.resource_text}]
                * self.resource_parts,
                **self.resource_extensions,
            }
            envelope = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result})
            return httpx.Response(
                200,
                stream=(
                    _Body(f"event: message\ndata: {envelope}\n\n".encode())
                    if self.resource_transport_error is None
                    else _InterruptedBody(self.resource_transport_error)
                ),
                headers={
                    "content-type": "text/event-stream",
                    "content-encoding": self.content_encoding,
                },
            )
        elif method == "tools/list":
            if self.change_tools_during_discovery:
                if not body.get("params", {}).get("cursor"):
                    return _json_response(body["id"], {"tools": [self.tool], "nextCursor": "next"})
                notification = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
                answer = {"jsonrpc": "2.0", "id": body["id"], "result": {"tools": []}}
                frames = "".join(
                    f"event: message\ndata: {json.dumps(item)}\n\n"
                    for item in (notification, answer)
                )
                return httpx.Response(
                    200,
                    stream=_Body(frames.encode()),
                    headers={"content-type": "text/event-stream"},
                )
            result = self.tools_page or {"tools": [self.tool]}
        elif method == "tools/call":
            result = self.tool_result
        else:
            pytest.fail(f"unexpected RPC: {method}")
        return _json_response(body["id"], result)


class _Body(httpx.AsyncByteStream):
    def __init__(self, content: bytes) -> None:
        self.content = content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.content[:64]
        yield self.content[64:]


class _InterruptedBody(httpx.AsyncByteStream):
    def __init__(self, failure: httpx.TransportError) -> None:
        self.failure = failure

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"event: message\ndata: "
        raise self.failure


class _IdleBody(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.started.set()
        yield await asyncio.Future[bytes]()

    async def aclose(self) -> None:
        self.closed = True


def _json_response(request_id: int, result: dict[str, Any], **headers: str) -> httpx.Response:
    content = json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}).encode()
    return httpx.Response(
        200, stream=_Body(content), headers={"content-type": "application/json", **headers}
    )


def _client(source: _Source, **config: Any) -> MCPSourceClient:
    return MCPSourceClient(
        MCPSourceConfig(_ENDPOINT, **config), None, validate_access=_authorized, _transport=source
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code"),
    [(401, "reconnect"), (403, "denied"), (408, "unavailable"), (429, "unavailable")],
)
async def test_maps_the_upstream_http_refusal(status: int, code: str, pin: list[str]) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="private provider diagnostic")

    client = MCPSourceClient(
        MCPSourceConfig(_ENDPOINT),
        None,
        validate_access=_authorized,
        _transport=httpx.MockTransport(refuse),
    )
    with pytest.raises(MCPSourceError, match=f"^MCP source {code}$"):
        async with client:
            pytest.fail("an upstream refusal opened a client session")
    assert pin == ["source.example"]


@pytest.mark.asyncio
async def test_resource_read_pins_origin_and_sends_only_exact_audience_bearer(
    pin: list[str],
) -> None:
    source = _Source()
    config = MCPSourceConfig(_ENDPOINT, _AUDIENCE)
    with pytest.raises(MCPSourceError, match="^MCP source config$"):
        MCPSourceClient(config, MCPBearer("synthetic", _ENDPOINT), validate_access=_authorized)
    client = MCPSourceClient(
        config, MCPBearer("synthetic", _AUDIENCE), validate_access=_authorized, _transport=source
    )
    async with client:
        item = await client.read(_DOCUMENT)
        assert (item.resource_id, item.text) == (_DOCUMENT, "synthetic text")
    assert pin == ["source.example"]
    assert source.closed
    for request, _method in source.calls:
        assert str(request.url) == "https://[2600::10]:8443/mcp"
        assert request.headers["host"] == "source.example:8443"
        assert request.headers["authorization"] == "Bearer synthetic"
        assert request.extensions["sni_hostname"] == "source.example"


@pytest.mark.parametrize("token", ["a b", "a\x7f", "a" * 8193])
def test_bearer_token_must_be_bounded_visible_ascii(token: str) -> None:
    config = MCPSourceConfig(_ENDPOINT, _AUDIENCE)
    with pytest.raises(MCPSourceError, match="^MCP source config$"):
        MCPSourceClient(config, MCPBearer(token, _AUDIENCE), validate_access=_authorized)


# Each makes an otherwise valid same-origin URL unacceptable as endpoint or audience.
_BAD_SPELLINGS = (
    *(_ENDPOINT + bad for bad in ("?x=1", "#f", "/%41", "\\a", "/a b", "/./a", "/../a")),
    "https://user@source.example:8443/mcp",
)


@pytest.mark.parametrize("endpoint", [*_BAD_SPELLINGS, "https://source.example:0/mcp"])
def test_an_endpoint_spelled_outside_the_rules_is_a_config_error(endpoint: str) -> None:
    with pytest.raises(MCPSourceError, match="^MCP source config$"):
        MCPSourceClient(MCPSourceConfig(endpoint), None, validate_access=_authorized)


@pytest.mark.parametrize("audience", _BAD_SPELLINGS)
def test_an_audience_spelled_outside_the_rules_is_a_config_error(audience: str) -> None:
    config = MCPSourceConfig(_ENDPOINT, audience)
    with pytest.raises(MCPSourceError, match="^MCP source config$"):
        MCPSourceClient(config, MCPBearer("token", audience), validate_access=_authorized)


@pytest.mark.parametrize(
    ("audience", "with_bearer"),
    [
        (_AUDIENCE, False),
        (None, True),
        ("https://source.example:8443/r\u00e9source", True),
        ("https://source.example:8443/" + "a" * 2048, True),
        ("https://source.example:8443/\x01", True),
        ("", True),
        (1, True),
    ],
)
def test_a_bearer_and_its_audience_come_together_and_are_visible_ascii(
    audience: object, with_bearer: bool
) -> None:
    config = MCPSourceConfig(_ENDPOINT, audience)
    expected = _AUDIENCE if audience is None else audience
    bearer = MCPBearer("token", expected) if with_bearer else None
    with pytest.raises(MCPSourceError, match="^MCP source config$"):
        MCPSourceClient(config, bearer, validate_access=_authorized)


def test_a_read_mapping_of_another_type_is_a_config_error() -> None:
    config = MCPSourceConfig(_ENDPOINT, read={"name": "fetch"})
    with pytest.raises(MCPSourceError, match="^MCP source config$"):
        MCPSourceClient(config, None, validate_access=_authorized)


@pytest.mark.asyncio
async def test_revoked_access_reaches_no_upstream_before_the_first_request(
    pin: list[str],
) -> None:
    source = _Source()

    async def revoked() -> None:
        raise MCPSourceError("denied")

    config = MCPSourceConfig(_ENDPOINT)
    with pytest.raises(MCPSourceError, match="^MCP source denied$"):
        async with MCPSourceClient(config, None, validate_access=revoked, _transport=source):
            pytest.fail("a revoked caller opened a session")
    assert pin == [] and source.calls == []


@pytest.mark.asyncio
async def test_an_established_session_checks_the_credential_once_per_request(
    pin: list[str],
) -> None:
    source = _Source()
    checks = 0

    async def current() -> None:
        nonlocal checks
        checks += 1

    config = MCPSourceConfig(_ENDPOINT)
    async with MCPSourceClient(config, None, validate_access=current, _transport=source) as c:
        await c.read(_DOCUMENT)
        before, requests = checks, len(source.calls)
        await c.read(_DOCUMENT)
        # Around the operation, then once for its single upstream request.
        assert (checks - before, len(source.calls) - requests) == (3, 1)


@pytest.mark.asyncio
async def test_revocation_during_name_resolution_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _Source()
    revoked = False

    async def resolve(host: str) -> ipaddress.IPv6Address:
        nonlocal revoked
        revoked = True  # lands while the endpoint name resolves
        return ipaddress.IPv6Address("2600::10")

    async def current() -> None:
        if revoked:
            raise MCPSourceError("denied")

    monkeypatch.setattr(mcp_client, "resolve_public_address", resolve)
    config = MCPSourceConfig(_ENDPOINT)
    with pytest.raises(MCPSourceError, match="^MCP source denied$"):
        async with MCPSourceClient(config, None, validate_access=current, _transport=source):
            pytest.fail("a caller revoked during resolution opened a session")
    assert revoked and source.calls == []


@pytest.mark.asyncio
async def test_redirect_is_not_followed(pin: list[str]) -> None:
    source = _Source()
    source.redirect = True
    with pytest.raises(MCPSourceError, match="^MCP source denied$"):
        async with _client(source):
            pytest.fail("redirect accepted")
    assert pin == ["source.example"]
    assert [method for _, method in source.calls] == ["initialize"]
    assert "authorization" not in source.calls[0][0].headers
    assert source.closed


@pytest.mark.asyncio
async def test_closing_delete_is_outside_the_request_budget(pin: list[str]) -> None:
    counted = _Source()
    async with _client(counted) as client:
        await client.read(_DOCUMENT)
    used = sum(request.method != "DELETE" for request, _ in counted.calls)
    assert any(request.method == "DELETE" for request, _ in counted.calls)
    source = _Source()
    limits = MCPLimits(max_requests=used)
    async with _client(source, limits=limits) as client:
        assert (await client.read(_DOCUMENT)).resource_id == _DOCUMENT
    assert [method for _, method in source.calls][-1] == "DELETE"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "error"),
    [(202, None), (500, None), (204, httpx.ConnectError("synthetic network detail"))],
)
async def test_failed_closing_delete_keeps_a_completed_read(
    pin: list[str], status: int, error: httpx.TransportError | None
) -> None:
    source = _Source()
    source.termination_status, source.termination_error = status, error
    async with _client(source) as client:
        item = await client.read(_DOCUMENT)
    assert item.text == "synthetic text"
    assert [method for _, method in source.calls][-1] == "DELETE"


@pytest.mark.asyncio
async def test_revocation_at_the_closing_delete_replaces_a_completed_read(
    pin: list[str],
) -> None:
    source = _Source()
    revoked = False

    async def validate_access() -> None:
        if revoked:
            raise MCPSourceError("denied")

    config = MCPSourceConfig(_ENDPOINT)
    with pytest.raises(MCPSourceError, match="^MCP source denied$"):
        async with MCPSourceClient(
            config, None, validate_access=validate_access, _transport=source
        ) as client:
            await client.read(_DOCUMENT)
            revoked = True
    assert "DELETE" not in [method for _, method in source.calls]


@pytest.mark.asyncio
async def test_a_credential_check_past_its_deadline_skips_the_closing_delete(
    pin: list[str],
) -> None:
    source = _Source()
    failed = False

    async def validate_access() -> None:
        # As the credential store past its bound, once the read is under way; the close
        # that follows checks cleanly, so only the recorded timeout can stop the DELETE.
        nonlocal failed
        if source.read_started.is_set() and not failed:
            failed = True
            raise MCPSourceError("timeout")

    async with MCPSourceClient(
        MCPSourceConfig(_ENDPOINT), None, validate_access=validate_access, _transport=source
    ) as client:
        with pytest.raises(MCPSourceError, match="^MCP source timeout$"):
            await client.read(_DOCUMENT)
    assert source.read_started.is_set()
    assert "DELETE" not in [method for _, method in source.calls]


@pytest.mark.asyncio
async def test_an_empty_title_reads_under_the_id_and_an_empty_revision_is_none(
    pin: list[str],
) -> None:
    source, mapping = _mapped_source()
    source.tool_result["structuredContent"].update(title="", revision="")
    mapping = replace(mapping, revision_path=("revision",))
    async with _client(source, read=mapping) as client:
        item = await client.read(_DOCUMENT)
    assert (item.title, item.revision) == (_DOCUMENT, None)


@pytest.mark.asyncio
async def test_a_null_title_reads_under_the_id_and_a_null_uri_cites_it(pin: list[str]) -> None:
    source, mapping = _mapped_source()
    source.tool_result["structuredContent"].update(title=None, uri=None)
    async with _client(source, read=mapping) as client:
        item = await client.read(_DOCUMENT)
    assert (item.title, item.uri) == (_DOCUMENT, _DOCUMENT)


@pytest.mark.asyncio
async def test_absent_optional_keys_read_under_the_id(pin: list[str]) -> None:
    source, mapping = _mapped_source()
    document = source.tool_result["structuredContent"]
    del document["title"]
    document["uri"] = ""
    mapping = replace(mapping, revision_path=("revision",))
    async with _client(source, read=mapping) as client:
        item = await client.read(_DOCUMENT)
    assert (item.title, item.uri, item.revision) == (_DOCUMENT, _DOCUMENT, None)


@pytest.mark.asyncio
async def test_a_returned_citation_with_userinfo_is_unsupported(pin: list[str]) -> None:
    source, mapping = _mapped_source()
    source.tool_result["structuredContent"]["uri"] = "https://u:p@docs.example.test/x"
    async with _client(source, read=mapping) as client:
        with pytest.raises(MCPSourceError, match="^MCP source unsupported$"):
            await client.read(_DOCUMENT)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "identity", ["", "a\tb", "a\x7f", "\ud800", "x" * (MAX_METADATA_BYTES + 1)]
)
async def test_an_identity_the_worker_cannot_accept_sends_no_request(
    pin: list[str], identity: str
) -> None:
    source, mapping = _mapped_source()
    async with _client(source, read=mapping) as client:
        opened = len(source.calls)
        with pytest.raises(MCPSourceError, match="^MCP source unsupported$"):
            await client.read(identity)
        assert len(source.calls) == opened
        # The session stays usable for a valid identity.
        assert (await client.read(_DOCUMENT)).resource_id == _DOCUMENT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("document", "expected"),
    [({"meta": {}}, "id"), ({}, "schema"), ({"meta": None}, "schema")],
)
async def test_a_nested_optional_path_needs_its_parent(
    pin: list[str], document: dict[str, Any], expected: str
) -> None:
    source, mapping = _mapped_source()
    source.tool_result["structuredContent"] = {"id": _DOCUMENT, "text": "t", **document}
    mapping = replace(mapping, title_path=("meta", "title"))
    async with _client(source, read=mapping) as client:
        if expected == "id":
            assert (await client.read(_DOCUMENT)).title == _DOCUMENT
        else:
            with pytest.raises(MCPSourceError, match="^MCP source schema$"):
                await client.read(_DOCUMENT)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["schema", "content limit", "wire limit"])
async def test_failed_read_still_terminates_the_session(pin: list[str], failure: str) -> None:
    source, mapping = _mapped_source()
    config: dict[str, Any] = {"read": mapping}
    if failure == "schema":
        del source.tool_result["structuredContent"]["id"]
    elif failure == "content limit":
        source.tool_result["structuredContent"]["text"] = "x" * 64
        config["limits"] = MCPLimits(max_content_bytes=32)
    else:
        source.tool_result["structuredContent"]["text"] = "x" * 1024
        config["limits"] = MCPLimits(max_wire_bytes=1024)
    code = failure.rpartition(" ")[2]
    async with _client(source, **config) as client:
        with pytest.raises(MCPSourceError, match=f"^MCP source {code}$"):
            await client.read(_DOCUMENT)
    assert [method for _, method in source.calls][-1] == "DELETE"


@pytest.mark.asyncio
async def test_mapped_read_of_another_identity_poisons_session(pin: list[str]) -> None:
    source, mapping = _mapped_source()
    source.tool_result["structuredContent"]["id"] = "mcp://fixture/other"
    async with _client(source, read=mapping) as client:
        with pytest.raises(MCPSourceError, match="^MCP source protocol$"):
            await client.read(_DOCUMENT)
        with pytest.raises(MCPSourceError, match="^MCP source protocol$"):
            await client.read(_DOCUMENT)
    assert sum(method == "tools/call" for _, method in source.calls) == 1


@pytest.mark.asyncio
async def test_dns_rejects_mixed_public_and_nonpublic_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Record:
        def __init__(self, address: str) -> None:
            self.address = address

        def to_text(self) -> str:
            return self.address

    class Resolver:
        async def resolve(self, host: str, family: str, **options: Any) -> list[Record]:
            assert host == "source.example"
            assert options == {"search": False, "raise_on_no_answer": False}
            return [Record("8.8.8.8" if family == "A" else "64:ff9b::7f00:1")]

    monkeypatch.setattr(dns.asyncresolver, "Resolver", Resolver)
    assert await resolve_public_address("source.example") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["127.0.0.1", "::ffff:127.0.0.1", "::127.0.0.1", "ff02::1"])
async def test_nonpublic_literals_are_refused(host: str) -> None:
    assert await resolve_public_address(host) is None


def _mapped_source() -> tuple[_Source, MCPToolMapping]:
    input_schema = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    output_schema = {"type": "object"}
    mapping = MCPToolMapping("read", input_schema, output_schema, "id")
    source = _Source()
    source.tool = {"name": "read", "inputSchema": input_schema, "outputSchema": output_schema}
    source.tool_result = {
        "content": [],
        "structuredContent": {"id": _DOCUMENT, "title": "title", "text": "text", "uri": _DOCUMENT},
    }
    return source, mapping


@pytest.mark.asyncio
async def test_a_mapped_read_finds_the_document_at_its_path(pin: list[str]) -> None:
    source, mapping = _mapped_source()
    document = source.tool_result["structuredContent"]
    source.tool_result["structuredContent"] = {"result": {"document": document}}
    mapping = replace(mapping, document_path=("result", "document"))
    async with _client(source, read=mapping) as client:
        item = await client.read(_DOCUMENT)
    assert (item.resource_id, item.title, item.text) == (_DOCUMENT, "title", "text")


@pytest.mark.asyncio
async def test_a_mapped_text_of_another_type_is_a_schema_error(pin: list[str]) -> None:
    source, mapping = _mapped_source()
    source.tool_result["structuredContent"]["text"] = 5
    async with _client(source, read=mapping) as client:
        with pytest.raises(MCPSourceError, match="^MCP source schema$"):
            await client.read(_DOCUMENT)


@pytest.mark.asyncio
async def test_content_limits_count_utf8_bytes_not_escapes(pin: list[str]) -> None:
    source, mapping = _mapped_source()
    text = "ж" * 400  # 800 UTF-8 bytes; 2,400 once JSON escapes each character
    source.tool_result["structuredContent"]["text"] = text
    async with _client(
        source,
        read=mapping,
        limits=MCPLimits(max_content_bytes=1000),
    ) as client:
        assert (await client.read(_DOCUMENT)).text == text


@pytest.mark.asyncio
@pytest.mark.parametrize("result_format", ["structured", "json_text"])
@pytest.mark.parametrize("over", [False, True])
async def test_content_limit_counts_only_the_mapped_document_text(
    pin: list[str], result_format: str, over: bool
) -> None:
    source, mapping = _mapped_source()
    mapping = replace(mapping, result_format=result_format)
    # 1,000 bytes of text, the limit, or one more; its JSON encoding is over 1,400 bytes.
    text = '"\n' * 300 + "x" * (401 if over else 400)
    document = {**source.tool_result["structuredContent"], "text": text}
    if result_format == "structured":
        source.tool_result["structuredContent"] = document
    else:
        source.tool_result = {"content": [{"type": "text", "text": json.dumps(document)}]}
    async with _client(
        source,
        read=mapping,
        limits=MCPLimits(max_content_bytes=1000),
    ) as client:
        if over:
            with pytest.raises(MCPSourceError, match="^MCP source limit$"):
                await client.read(_DOCUMENT)
        else:
            assert (await client.read(_DOCUMENT)).text == text


@pytest.mark.asyncio
async def test_mapping_snapshots_approved_schemas_and_refuses_drift(pin: list[str]) -> None:
    source, mapping = _mapped_source()
    async with _client(source, read=mapping) as client:
        item = await client.read(_DOCUMENT)
        assert (item.resource_id, item.text) == (_DOCUMENT, "text")
        assert source.tool is not None
        mapping.output_schema["additionalProperties"] = False
        with pytest.raises(MCPSourceError, match="^MCP source schema$"):
            await client.read(_DOCUMENT)
    assert sum(method == "tools/call" for _, method in source.calls) == 1


@pytest.mark.asyncio
async def test_tool_list_notification_invalidates_an_inflight_discovery(pin: list[str]) -> None:
    source, mapping = _mapped_source()
    source.change_tools_during_discovery = True
    async with _client(source, read=mapping) as client:
        with pytest.raises(MCPSourceError, match="^MCP source schema$"):
            await client.read(_DOCUMENT)
    assert sum(method == "tools/list" for _, method in source.calls) == 2
    assert not any(method == "tools/call" for _, method in source.calls)


@pytest.mark.asyncio
async def test_advertised_schema_cannot_replace_a_boolean_with_a_number(pin: list[str]) -> None:
    source, mapping = _mapped_source()
    approved = {**mapping.input_schema, "properties": {"id": {"const": True}}}
    changed = {**mapping.input_schema, "properties": {"id": {"const": 1}}}
    assert source.tool is not None
    source.tool["inputSchema"] = changed
    async with _client(
        source,
        read=replace(mapping, input_schema=approved),
    ) as client:
        with pytest.raises(MCPSourceError, match="^MCP source schema$"):
            await client.read(_DOCUMENT)
    assert not any(method == "tools/call" for _, method in source.calls)


def test_mapping_refuses_text_results_and_non_object_schemas() -> None:
    mapping = MCPToolMapping("read", {"type": "object"}, {"type": "object"}, "id")
    for refused in (
        replace(mapping, result_format="text"),  # type: ignore[arg-type]
        replace(mapping, output_schema={"type": "string"}),
    ):
        with pytest.raises(MCPSourceError, match="^MCP source config$"):
            validate_mcp_tool_mapping(refused, policy=MCPDataPolicy())


@pytest.mark.parametrize(
    "field", ["id_path", "text_path", "title_path", "uri_path", "revision_path"]
)
def test_mapping_refuses_an_empty_field_path(field: str) -> None:
    _, mapping = _mapped_source()
    with pytest.raises(MCPSourceError, match="^MCP source config$"):
        validate_mcp_tool_mapping(replace(mapping, **{field: ()}), policy=MCPDataPolicy())


def test_mapping_accepts_an_empty_document_path() -> None:
    _, mapping = _mapped_source()
    validate_mcp_tool_mapping(replace(mapping, document_path=()), policy=MCPDataPolicy())


def _fields(keep: list[str], redact: dict[str, str] | None = None) -> FieldsSpec:
    return FieldsSpec.model_validate_json(json.dumps({"keep": keep, "redact": redact or {}}))


def _profiled_source() -> tuple[_Source, MCPToolMapping]:
    """A read whose document holds more than its profile keeps; its text is the
    profiled object's rendering."""
    source, mapping = _mapped_source()
    source.tool_result["structuredContent"].update(
        contact={"email": "Pat@Example.com", "phone": "+1 555 0100"}, notes="call back"
    )
    fields = _fields(["id", "title", "uri", "contact.email"], {"contact.email": "domain"})
    return source, replace(mapping, text_path=(), fields=fields)


@pytest.mark.asyncio
async def test_a_profiled_read_returns_only_the_kept_fields_redacted(pin: list[str]) -> None:
    source, mapping = _profiled_source()
    async with _client(source, read=mapping) as client:
        item = await client.read(_DOCUMENT)
    assert item.text == "\n".join(
        [f"id: {_DOCUMENT}", "title: title", f"uri: {_DOCUMENT}", "contact.email: example.com"]
    )
    assert (item.resource_id, item.title, item.uri) == (_DOCUMENT, "title", _DOCUMENT)


@pytest.mark.asyncio
async def test_a_document_its_profile_cannot_be_applied_to_is_a_schema_error(
    pin: list[str],
) -> None:
    source, mapping = _profiled_source()
    source.tool_result["structuredContent"]["contact"] = "Pat@Example.com"
    fields = _fields(["id", "title", "uri", "contact"], {"contact.email": "mask"})
    mapping = replace(mapping, fields=fields)
    async with _client(source, read=mapping) as client:
        with pytest.raises(MCPSourceError, match="^MCP source schema$"):
            await client.read(_DOCUMENT)


@pytest.mark.parametrize(
    "fields",
    [
        _fields(["id", "uri"]),  # the title is read outside keep
        _fields(["id", "title", "uri"], {"id": "mask"}),  # the id is redacted
        # A redaction inside the id: an id that holds no object fails every read.
        _fields(["id", "title", "uri"], {"id.x": "mask"}),
    ],
)
def test_a_profile_its_mapping_reads_around_is_a_config_error(fields: FieldsSpec) -> None:
    _, mapping = _profiled_source()
    validate_mcp_tool_mapping(mapping, policy=MCPDataPolicy())
    with pytest.raises(MCPSourceError, match="^MCP source config$"):
        validate_mcp_tool_mapping(replace(mapping, fields=fields), policy=MCPDataPolicy())
    with pytest.raises(MCPSourceError, match="^MCP source config$"):
        validate_mcp_tool_mapping(replace(mapping, text_path=("text",)), policy=MCPDataPolicy())


def test_a_redacted_revision_is_a_config_error() -> None:
    """Fails when a read whose revision path is redacted, or holds a redaction, validates:
    its revision would read `masked` after every edit, or fail every read."""
    _, mapping = _profiled_source()
    mapping = replace(
        mapping, revision_path=("rev",), fields=_fields(["id", "title", "uri", "rev"])
    )
    validate_mcp_tool_mapping(mapping, policy=MCPDataPolicy())
    for redact in ({"rev": "mask"}, {"rev.x": "mask"}):
        redacted = _fields(["id", "title", "uri", "rev"], redact)
        with pytest.raises(MCPSourceError, match="^MCP source config$"):
            validate_mcp_tool_mapping(replace(mapping, fields=redacted), policy=MCPDataPolicy())


def test_a_read_mapping_without_fields_keeps_its_approved_digest() -> None:
    schema = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    read = MCPToolMapping("read", schema, {"type": "object"}, "id")

    def approved(read: MCPToolMapping) -> str:
        return ApprovedProfile(MCPSourceConfig(_ENDPOINT, read=read), ("tenant",)).digest

    # The digest a build without field profiles computes: approvals are bound to it.
    pinned = "95f5b9756d1735f424b16e1e5b35bd72518cedf21cb4fc82b0d2739842914f1a"
    assert approved(read) == pinned
    profiled = approved(replace(read, fields=_fields(["id", "text", "title", "uri"])))
    reordered = approved(replace(read, fields=_fields(["uri", "title", "text", "id"])))
    assert profiled == reordered != pinned


_DIALECT = "https://json-schema.org/draft/2020-12/schema"


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "$schema": "https://json-schema.org/draft/2019-09/schema"},
        {"type": "object", "$schema": []},
        # Near spellings of the accepted dialects.
        {"type": "object", "$schema": "http://json-schema.org/draft-07/schema"},
        {"type": "object", "$schema": "https://json-schema.org/draft-07/schema#"},
        {"type": "object", "$schema": "https://json-schema.org/draft/2020-12/schema#"},
        {"type": "object", "properties": {"id": {"type": "string", "$schema": _DIALECT}}},
        {"type": "object", "properties": {"id": {"type": "integer", "format": "int32"}}},
        {"type": "object", "properties": {"id": {"type": "string", "pattern": "^a"}}},
        {"type": "object", "properties": {"id": {"type": "string", "deprecated": True}}},
    ],
)
def test_mapping_refuses_unlisted_schema_keywords_and_unknown_dialects(
    schema: dict[str, Any],
) -> None:
    mapping = MCPToolMapping("read", {"type": "object"}, schema, "id")
    with pytest.raises(MCPSourceError, match="^MCP source schema$"):
        validate_mcp_tool_mapping(mapping, policy=MCPDataPolicy())


@pytest.mark.parametrize(
    "schema",
    [
        {
            "type": "object",
            "properties": {"uri": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
        },
        {"type": "object", "properties": {"uri": {"type": ["string", "null"]}}},
        {
            "type": "object",
            "$defs": {"text": {"type": "string", "maxLength": 100}},
            "properties": {"text": {"$ref": "#/$defs/text", "description": "body"}},
        },
        # Annotations other SDKs emit: a root dialect and a string format.
        {"type": "object", "$schema": _DIALECT},
        {"type": "object", "$schema": "http://json-schema.org/draft-07/schema#"},
        {"type": "object", "properties": {"id": {"type": "string", "format": "uri"}}},
    ],
)
def test_mapping_accepts_listed_schema_keywords(schema: dict[str, Any]) -> None:
    validate_mcp_tool_mapping(
        MCPToolMapping("read", {"type": "object"}, schema, "id"), policy=MCPDataPolicy()
    )


@pytest.mark.parametrize("field", ["document_path", "id_path", "text_path"])
def test_client_refuses_a_missing_required_path(field: str) -> None:
    mapping = replace(_mapped_source()[1], **{field: None})
    with pytest.raises(MCPSourceError, match="^MCP source config$"):
        _client(_Source(), read=mapping)


@pytest.mark.parametrize(
    ("policy", "value"),
    [
        (MCPDataPolicy(max_nodes=13), list(range(12))),
        (MCPDataPolicy(max_depth=4), [[[["deep"]]]]),
        (MCPDataPolicy(max_items=1), [1, 2]),
        (MCPDataPolicy(max_string_bytes=24), "é" * 13),
    ],
)
def test_parser_policy_bounds_fixed_arguments(policy: MCPDataPolicy, value: Any) -> None:
    mapping = MCPToolMapping("read", {"type": "object"}, {"type": "object"}, "id")
    validate_mcp_tool_mapping(mapping, policy=policy)
    with pytest.raises(MCPSourceError, match="^MCP source limit$"):
        validate_mcp_tool_mapping(replace(mapping, fixed_arguments={"test": value}), policy=policy)


def test_parser_policy_is_immutable_and_cannot_raise_ceilings() -> None:
    policy = MCPDataPolicy()
    with pytest.raises(FrozenInstanceError):
        policy.max_depth = 17
    for invalid in (
        {"max_depth": 17},
        {"max_items": True},
        {"max_string_bytes": 0},
        {"max_nodes": 4097},
    ):
        with pytest.raises(MCPSourceError, match="^MCP source config$"):
            replace(policy, **invalid)


@pytest.mark.asyncio
async def test_tool_response_is_bounded_even_with_permissive_schema(pin: list[str]) -> None:
    source, mapping = _mapped_source()
    source.tool_result["structuredContent"]["extra"] = [1, 2]
    async with _client(
        source,
        read=mapping,
        data_policy=MCPDataPolicy(max_items=1),
    ) as client:
        with pytest.raises(MCPSourceError, match="^MCP source limit$"):
            await client.read(_DOCUMENT)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limits", "encoding", "error"),
    [
        (MCPLimits(max_wire_bytes=1024, request_seconds=1), "identity", "limit"),
        (MCPLimits(request_seconds=1), "gzip", "protocol"),
    ],
)
async def test_stream_rejects_over_budget_or_compressed_data(
    pin: list[str], limits: MCPLimits, encoding: str, error: str
) -> None:
    source = _Source()
    source.content_encoding = encoding
    source.resource_text = "x" * 1024
    async with _client(source, limits=limits) as client:
        with pytest.raises(MCPSourceError, match=f"^MCP source {error}$"):
            await client.read(_DOCUMENT)
    assert source.closed


class _MeasuredSource(_Source):
    def __init__(self) -> None:
        super().__init__()
        self.sizes: list[int] = []

    async def respond(self, request: httpx.Request) -> httpx.Response:
        response = await super().respond(request)
        stream = response.stream
        self.sizes.append(len(stream.content) if isinstance(stream, _Body) else 0)
        return response


@pytest.mark.asyncio
async def test_wire_budget_counts_every_response_of_a_read(pin: list[str]) -> None:
    measured = _MeasuredSource()
    async with _client(measured) as client:
        await client.read(_DOCUMENT)
    total = sum(measured.sizes)
    assert max(measured.sizes) < total - 1
    for budget, refused in ((total - 1, True), (total, False)):
        source = _Source()
        limits = MCPLimits(max_wire_bytes=budget)
        async with _client(source, limits=limits) as client:
            if refused:
                with pytest.raises(MCPSourceError, match="^MCP source limit$"):
                    await client.read(_DOCUMENT)
            else:
                await client.read(_DOCUMENT)


@pytest.mark.asyncio
async def test_revalidation_refusal_prevents_more_requests(pin: list[str]) -> None:
    source = _Source()
    revoked = asyncio.Event()

    async def validate_access() -> None:
        if revoked.is_set():
            raise MCPSourceError("denied")

    config = MCPSourceConfig(_ENDPOINT)
    async with MCPSourceClient(
        config, None, validate_access=validate_access, _transport=source
    ) as client:
        await client.read(_DOCUMENT)
        revoked.set()
        with pytest.raises(MCPSourceError, match="^MCP source denied$"):
            await client.read(_DOCUMENT)
    assert [method for _, method in source.calls].count("resources/read") == 1
    assert source.closed


@pytest.mark.asyncio
async def test_stateful_read_accepts_idle_notifications_and_does_not_drain_termination(
    pin: list[str],
) -> None:
    source = _Source()
    source.notifications, source.termination = _IdleBody(), _IdleBody()
    async with (
        asyncio.timeout(2),
        _client(source) as client,
    ):
        await source.notifications.started.wait()
        assert (await client.read(_DOCUMENT)).text == source.resource_text
    assert source.notifications.closed
    assert source.termination.closed and not source.termination.started.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "identity",
    [
        "https://source.example",
        "https://résumé.example/item",
        "https://user:password@source.example/item",
        "https://Source.example/item",
        "https://source.example:443/item",
        "https://source.example/a b",
        "file:/path",
        "mcp://fixture/a b",
    ],
)
async def test_resource_read_refuses_a_uri_the_sdk_would_rewrite_or_with_userinfo(
    pin: list[str], identity: str
) -> None:
    source = _Source()
    async with _client(source) as client:
        with pytest.raises(MCPSourceError, match="^MCP source unsupported$"):
            await client.read(identity)
    assert "resources/read" not in [method for _, method in source.calls]


@pytest.mark.asyncio
async def test_resource_read_requires_exact_wire_uri(pin: list[str]) -> None:
    source = _Source()
    source.resource_uri = "https://source.example"
    identity = "https://source.example/"
    async with _client(source) as client:
        with pytest.raises(MCPSourceError, match="^MCP source unsupported$"):
            await client.read(identity)
    assert source.read_started.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("parts", "text", "policy"),
    [(2, "a", MCPDataPolicy(max_items=1)), (1, "é" * 9, MCPDataPolicy(max_string_bytes=16))],
)
async def test_resource_content_respects_tightened_data_caps(
    pin: list[str], parts: int, text: str, policy: MCPDataPolicy
) -> None:
    source = _Source()
    source.resource_parts, source.resource_text = parts, text
    async with _client(source, data_policy=policy) as client:
        with pytest.raises(MCPSourceError, match="^MCP source limit$"):
            await client.read(_DOCUMENT)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "contents",
    [
        [],
        [{"text": "t"}],
        [{"uri": _DOCUMENT, "text": 5}],
        [{"uri": _DOCUMENT, "text": "t", "mimeType": 5}],
    ],
)
async def test_a_resource_reply_of_the_wrong_shape_is_a_schema_error(
    pin: list[str], contents: list[Any]
) -> None:
    source = _Source()
    source.resource_extensions = {"contents": contents}
    async with _client(source) as client:
        with pytest.raises(MCPSourceError, match="^MCP source schema$"):
            await client.read(_DOCUMENT)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page", "result", "result_format"),
    [
        ({"tools": ["read"]}, None, "structured"),
        ("cursor", None, "structured"),
        (None, {"content": [{"type": "text", "text": 5}]}, "structured"),
        (None, {"content": []}, "structured"),
        (None, {"content": []}, "json_text"),
        # The parser refuses the token NaN.
        (None, {"content": [{"type": "text", "text": '{"id": NaN}'}]}, "json_text"),
        # 1e999 parses as an infinity, which the reply's JSON check refuses (`_validate`).
        (None, {"content": [{"type": "text", "text": '{"id": 1e999}'}]}, "json_text"),
    ],
)
async def test_a_tool_reply_of_the_wrong_shape_is_a_schema_error(
    pin: list[str], page: Any, result: dict[str, Any] | None, result_format: str
) -> None:
    source, mapping = _mapped_source()
    if page == "cursor":
        page = {"tools": [source.tool], "nextCursor": 5}
    source.tools_page = page
    if result is not None:
        source.tool_result = result
    mapping = replace(mapping, result_format=result_format)
    async with _client(source, read=mapping) as client:
        with pytest.raises(MCPSourceError, match="^MCP source schema$"):
            await client.read(_DOCUMENT)


@pytest.mark.asyncio
async def test_json_text_nested_past_the_interpreter_is_a_limit(pin: list[str]) -> None:
    source, mapping = _mapped_source()
    source.tool_result = {"content": [{"type": "text", "text": "[" * 5000 + "]" * 5000}]}
    mapping = replace(mapping, result_format="json_text")
    async with _client(source, read=mapping) as client:
        with pytest.raises(MCPSourceError, match="^MCP source limit$"):
            await client.read(_DOCUMENT)


@pytest.mark.asyncio
async def test_a_control_character_in_returned_metadata_is_a_schema_error(
    pin: list[str],
) -> None:
    source, mapping = _mapped_source()
    source.tool_result["structuredContent"]["title"] = "Q3\tplan"
    async with _client(source, read=mapping) as client:
        with pytest.raises(MCPSourceError, match="^MCP source schema$"):
            await client.read(_DOCUMENT)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extensions", "policy"),
    [
        ({"_meta": {"nested": {"data": {"too": {"deep": True}}}}}, MCPDataPolicy(max_depth=4)),
        ({"extension": "é" * 16}, MCPDataPolicy(max_string_bytes=30)),
        ({"extension": list(range(12))}, MCPDataPolicy(max_nodes=13)),
    ],
)
async def test_resource_parser_bounds_cover_metadata_and_extensions(
    pin: list[str], extensions: dict[str, Any], policy: MCPDataPolicy
) -> None:
    source = _Source()
    source.resource_extensions = extensions
    async with _client(source, data_policy=policy) as client:
        with pytest.raises(MCPSourceError, match="^MCP source limit$"):
            await client.read(_DOCUMENT)


@pytest.mark.asyncio
async def test_revocation_after_remote_read_is_reported_without_waiting_for_timeout(
    pin: list[str],
) -> None:
    source = _Source()

    async def validate_access() -> None:
        if source.read_started.is_set():
            raise MCPSourceError("denied")

    config = MCPSourceConfig(_ENDPOINT)
    async with (
        asyncio.timeout(2),
        MCPSourceClient(config, None, validate_access=validate_access, _transport=source) as client,
    ):
        with pytest.raises(MCPSourceError, match="^MCP source denied$"):
            await client.read(_DOCUMENT)
    assert source.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "status"),
    [(httpx.RemoteProtocolError, "unavailable"), (httpx.ReadTimeout, "timeout")],
)
async def test_interrupted_response_retains_transport_status(pin, failure, status) -> None:
    source = _Source()
    source.resource_transport_error = failure("synthetic upstream detail")
    async with _client(source) as client:
        with pytest.raises(MCPSourceError, match=f"^MCP source {status}$"):
            await client.read(_DOCUMENT)
    assert source.closed


@pytest.mark.asyncio
async def test_a_request_past_its_own_bound_is_a_timeout(pin: list[str]) -> None:
    source = _Source()
    source.stall = True
    limits = MCPLimits(timeout_seconds=5, request_seconds=1)
    async with _client(source, limits=limits) as client:
        # Well short of the session deadline: the 1 s request bound is what fired.
        with pytest.raises(MCPSourceError, match="^MCP source timeout$"):
            async with asyncio.timeout(3):
                await client.read(_DOCUMENT)
    assert "DELETE" not in [method for _, method in source.calls]


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [-32603, 408])
async def test_an_error_the_upstream_reports_is_protocol(pin: list[str], code: int) -> None:
    # A 408 the upstream sends is its own error, not this worker's request timeout.
    source = _Source()
    source.resource_rpc_error, source.resource_rpc_code = True, code
    async with _client(source) as client:
        with pytest.raises(MCPSourceError, match="^MCP source protocol$"):
            await client.read(_DOCUMENT)
    # Unlike a timeout, it still ends the upstream session.
    assert [method for _, method in source.calls][-1] == "DELETE"


@pytest.mark.asyncio
async def test_session_deadline_cancels_stalled_read(pin: list[str]) -> None:
    source = _Source()
    source.stall = True
    limits = MCPLimits(timeout_seconds=1, request_seconds=3)
    async with _client(source, limits=limits) as client:
        with pytest.raises(MCPSourceError, match="^MCP source timeout$"):
            await client.read(_DOCUMENT)
    assert source.read_started.is_set() and source.read_cancelled.is_set() and source.closed
    assert "DELETE" not in [method for _, method in source.calls]


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", [False, True])
async def test_cancel_joins_sdk_and_only_terminates_current_session(
    pin: list[str], revoked: bool
) -> None:
    source = _Source()
    source.stall = True

    async def validate_access() -> None:
        if revoked and source.read_started.is_set():
            raise MCPSourceError("denied")

    config = MCPSourceConfig(_ENDPOINT)
    async with MCPSourceClient(
        config, None, validate_access=validate_access, _transport=source
    ) as client:
        read = asyncio.create_task(client.read(_DOCUMENT))
        async with asyncio.timeout(3):
            await source.read_started.wait()
            read.cancel()
            with pytest.raises(asyncio.CancelledError):
                await read
        assert source.read_cancelled.is_set() and source.closed
        assert sum(method == "DELETE" for _, method in source.calls) == int(not revoked)
        with pytest.raises(MCPSourceError, match="^MCP source closed$"):
            await client.read(_DOCUMENT)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["dispatch", "publication"])
async def test_catalog_invalidation_refuses_mapped_read(
    pin: list[str], monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    source, mapping = _mapped_source()
    entered = asyncio.Event()
    release = asyncio.Event()
    operation: asyncio.Task[Any] | None = None
    original_aread = httpx.Request.aread

    async def mark_tool_request(request: httpx.Request) -> bytes:
        data = await original_aread(request)
        if stage == "dispatch" and request.method == "POST":
            if json.loads(data)["method"] == "tools/call":
                # The catalog changes after the request's checks, before it is sent.
                entered.set()
                await release.wait()
        return data

    async def validate_access() -> None:
        current = asyncio.current_task()
        dispatched = any(method == "tools/call" for _, method in source.calls)
        if stage == "publication" and current is operation and dispatched and not entered.is_set():
            entered.set()
            await release.wait()

    monkeypatch.setattr(httpx.Request, "aread", mark_tool_request)
    config = MCPSourceConfig(_ENDPOINT, read=mapping)
    async with MCPSourceClient(
        config, None, validate_access=validate_access, _transport=source
    ) as client:
        operation = asyncio.create_task(client.read(_DOCUMENT))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            await client._message_handler(
                mcp_client.types.ServerNotification(mcp_client.types.ToolListChangedNotification())
            )
        finally:
            release.set()
        with pytest.raises(MCPSourceError, match="^MCP source schema$"):
            await operation
    assert sum(method == "tools/call" for _, method in source.calls) == (stage == "publication")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "status", "payload"),
    [
        ("notifications/initialized", 200, b"{}"),
        ("notifications/initialized", 202, b"{}"),
        ("resources/read", 202, b""),
    ],
)
async def test_refuses_invalid_post_response(
    pin: list[str], method: str, status: int, payload: bytes
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status, stream=_Body(payload), headers={"content-type": "application/json"}
        )

    message: dict[str, str | int] = {"jsonrpc": "2.0", "method": method}
    if method == "resources/read":
        message["id"] = 1
    transport = mcp_client._PinnedTransport(
        MCPSourceConfig(_ENDPOINT),
        None,
        asyncio.get_running_loop().time() + 1,
        _authorized,
        closing=lambda: False,
        session_failure=lambda: None,
        transport=httpx.MockTransport(respond),
    )
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(MCPSourceError, match="^MCP source protocol$"):
            await client.post(_ENDPOINT, json=message)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "identity",
    [
        "file:///local/example",
        "urn:example:document",
        # WHATWG serialization keeps a non-special scheme's host case and port as written.
        "mcp://Fixture/document",
        "mcp://fixture:443/document",
    ],
)
async def test_native_resources_preserve_the_exact_identity(pin: list[str], identity: str) -> None:
    source = _Source()
    source.resource_uri = identity
    async with _client(source) as client:
        item = await client.read(identity)
    assert item.resource_id == identity
    for request, method in source.calls:
        if method == "resources/read":
            assert json.loads(request.content)["params"]["uri"] == identity


@pytest.mark.asyncio
async def test_resource_read_titles_the_document_with_its_uri(pin: list[str]) -> None:
    async with _client(_Source()) as client:
        item = await client.read(_DOCUMENT)
    assert item.title == item.uri == _DOCUMENT


@pytest.mark.parametrize(
    ("method", "reads", "code"),
    [
        ("POST", True, "forbidden"),
        ("POST", False, "denied"),
        ("GET", False, "denied"),
        ("DELETE", False, "denied"),
    ],
)
def test_only_the_reads_403_is_the_upstreams_access_refusal(
    method: str, reads: bool, code: str
) -> None:
    # A refused initialize, discovery, stream or closing DELETE says nothing of the
    # account's access to the resource.
    response = httpx.Response(403, request=httpx.Request(method, _ENDPOINT))
    with pytest.raises(MCPSourceError, match=f"^MCP source {code}$"):
        mcp_client._check_response(
            method, response, has_session=True, expects_post_reply=True, reads=reads
        )


@pytest.mark.asyncio
async def test_a_text_resource_keeps_its_media_type(pin: list[str]) -> None:
    source = _Source()
    source.resource_extensions = {
        "contents": [{"uri": _DOCUMENT, "text": "# title", "mimeType": "text/markdown"}]
    }
    async with _client(source) as client:
        item = await client.read(_DOCUMENT)
    assert (item.text, item.mime_type) == ("# title", "text/markdown")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "contents",
    [
        [{"uri": _DOCUMENT, "blob": "YmluYXJ5"}],
        [
            {"uri": _DOCUMENT, "text": "one", "mimeType": "text/plain"},
            {"uri": _DOCUMENT, "text": "two", "mimeType": "text/markdown"},
        ],
    ],
    ids=["binary", "mixed-media"],
)
async def test_a_binary_or_mixed_media_resource_is_not_read_as_text(
    pin: list[str], contents: list[Any]
) -> None:
    source = _Source()
    source.resource_extensions = {"contents": contents}
    async with _client(source) as client:
        with pytest.raises(MCPSourceError, match="^MCP source unsupported$"):
            await client.read(_DOCUMENT)


@pytest.mark.asyncio
async def test_the_separator_between_resource_parts_counts_towards_the_content_limit(
    pin: list[str],
) -> None:
    source = _Source()
    source.resource_parts, source.resource_text = 2, "aa"
    async with _client(source, limits=MCPLimits(max_content_bytes=5)) as client:
        assert (await client.read(_DOCUMENT)).text == "aa\naa"
    async with _client(source, limits=MCPLimits(max_content_bytes=4)) as client:
        with pytest.raises(MCPSourceError, match="^MCP source limit$"):
            await client.read(_DOCUMENT)


def test_nested_error_groups_keep_only_a_fixed_code() -> None:
    error = ExceptionGroup(
        "private error",
        [
            ValueError("synthetic-secret"),
            ExceptionGroup("document text", [MCPSourceError("denied")]),
        ],
    )
    assert mcp_client._error_code(error) == "denied"


@pytest.mark.parametrize("keyword", ["$ref", "$dynamicRef"])
@pytest.mark.parametrize(
    "uri",
    ["urn:synthetic:no-retrieval", "https://reference.example/schema", "file:///synthetic/schema"],
)
def test_validation_never_retrieves_an_external_schema(
    monkeypatch: pytest.MonkeyPatch, keyword: str, uri: str
) -> None:
    attempted: list[str] = []

    def intercepted(request: Any, *args: Any, **kwargs: Any) -> io.BytesIO:
        attempted.append(getattr(request, "full_url", str(request)))
        return io.BytesIO(b'{"type":"string"}')

    monkeypatch.setattr(urllib.request, "urlopen", intercepted)
    # The mapping check refuses such a schema; validation is safe without that check.
    schema = {keyword: uri, "type": "string", "maxLength": 10}
    with pytest.raises(MCPSourceError, match="^MCP source schema$"):
        mcp_client._validate(schema, "body", 1024, MCPDataPolicy())
    assert attempted == []


@pytest.mark.asyncio
async def test_the_transport_resolves_once_and_sends_no_inbound_header(pin: list[str]) -> None:
    requests: list[httpx.Request] = []

    async def reply(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text="synthetic", headers={"content-type": "text/event-stream"})

    transport = mcp_client._PinnedTransport(
        MCPSourceConfig(_ENDPOINT, _AUDIENCE),
        MCPBearer("synthetic", _AUDIENCE),
        asyncio.get_running_loop().time() + 5,
        _authorized,
        closing=lambda: False,
        session_failure=lambda: None,
        transport=httpx.MockTransport(reply),
    )
    async with httpx.AsyncClient(transport=transport) as http:
        for _ in range(2):
            await http.get(
                _ENDPOINT,
                headers={
                    "authorization": "Bearer inbound-token",
                    "cookie": "foreign",
                    "x-loom-org": "foreign",
                    "traceparent": "foreign",
                },
            )
    assert pin == ["source.example"]
    assert len(requests) == 2
    for request in requests:
        assert str(request.url) == "https://[2600::10]:8443/mcp"
        assert request.extensions["sni_hostname"] == "source.example"
        assert request.headers["host"] == "source.example:8443"
        assert request.headers["authorization"] == "Bearer synthetic"
        assert all(name not in request.headers for name in ("cookie", "x-loom-org", "traceparent"))


@pytest.mark.parametrize(
    ("change", "code"),
    [({"name": ""}, "schema"), ({"fixed_arguments": {"id": "fixed"}}, "config")],
    ids=["empty-name", "selected-argument-fixed"],
)
def test_a_mapping_without_a_tool_name_or_with_its_selector_fixed_is_refused(
    change: dict[str, Any], code: str
) -> None:
    mapping = replace(_mapped_source()[1], **change)
    with pytest.raises(MCPSourceError, match=f"^MCP source {code}$"):
        _client(_Source(), read=mapping)


@pytest.mark.asyncio
async def test_every_post_carries_the_request_bound_as_its_read_timeout(pin: list[str]) -> None:
    source = _Source()
    limits = MCPLimits(timeout_seconds=5, request_seconds=1.5)
    async with _client(source, limits=limits) as client:
        await client.read(_DOCUMENT)
    posts = [(request, method) for request, method in source.calls if request.method == "POST"]
    assert "notifications/initialized" in [method for _, method in posts]
    # No SDK timer covers the answer to a notification: the HTTP read timeout ends a
    # held one.
    for request, _method in posts:
        assert request.extensions["timeout"]["read"] == 1.5


@pytest.mark.parametrize(
    ("endpoint", "audience"),
    [
        ("https://fa\u00df.example/mcp", "https://fass.example/mcp"),
        ("https://fass.example/mcp", "https://fa\u00df.example/mcp"),
        ("https://\u03c2.example/mcp", "https://\u03c3.example/mcp"),
        ("https://\u03c3.example/mcp", "https://\u03c2.example/mcp"),
        ("https://xn--fa-hia.example/mcp", "https://fass.example/mcp"),
        ("https://source.example/mcp", "https://other.example/mcp"),
        ("https://source.example./mcp", "https://source.example/mcp"),
        ("https://source.example/mcp", "https://source.example./mcp"),
        ("https://source.example:444/mcp", "https://source.example:443/mcp"),
        ("https://[2001:db8::1]/mcp", "https://[2001:db8::2]/mcp"),
        ("https://[2001:0db8:0:0::1]/mcp", "https://[2001:db8::1]/mcp"),
    ],
)
def test_an_audience_on_another_origin_is_a_config_error_before_any_lookup(
    pin: list[str], endpoint: str, audience: str
) -> None:
    source = _Source()
    with pytest.raises(MCPSourceError, match="^MCP source config$") as refused:
        MCPSourceClient(
            MCPSourceConfig(endpoint, audience),
            MCPBearer("synthetic-secret", audience),
            validate_access=_authorized,
            _transport=source,
        )
    assert "synthetic-secret" not in str(refused.value)
    assert pin == [] and source.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("endpoint", "audience", "ascii_host", "host_header"),
    [
        ("https://source.example/mcp", "https://source.example/mcp", "source.example", None),
        ("https://SOURCE.EXAMPLE:443/mcp", "https://source.example/mcp", "source.example", None),
        (
            "https://source.example:8443/mcp",
            "https://SOURCE.EXAMPLE:8443/profile",
            "source.example",
            "source.example:8443",
        ),
        ("https://[2001:db8::1]:443/mcp", "https://[2001:db8::1]/mcp", "2001:db8::1", None),
    ],
)
async def test_equal_origins_spelled_apart_reach_the_pinned_address(
    pin: list[str], endpoint: str, audience: str, ascii_host: str, host_header: str | None
) -> None:
    requests: list[httpx.Request] = []

    async def reply(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=b": ok\n\n"
        )

    config = MCPSourceConfig(endpoint, audience)
    bearer = MCPBearer("synthetic-secret", audience)
    MCPSourceClient(config, bearer, validate_access=_authorized)
    transport = mcp_client._PinnedTransport(
        config,
        bearer,
        asyncio.get_running_loop().time() + 5,
        _authorized,
        closing=lambda: False,
        session_failure=lambda: None,
        transport=httpx.MockTransport(reply),
    )
    async with httpx.AsyncClient(transport=transport, trust_env=False) as http:
        assert (await http.get(endpoint)).content == b": ok\n\n"
    assert pin == [ascii_host]
    [request] = requests
    bracketed = f"[{ascii_host}]" if ":" in ascii_host else ascii_host
    assert request.headers["host"] == (host_header or bracketed)
    assert request.extensions["sni_hostname"] == ascii_host
    assert request.headers["authorization"] == "Bearer synthetic-secret"
    assert request.url.host == "2600::10"


@pytest.mark.parametrize(
    "node",
    [
        {"type": "string", "maxLength": 10, "items": {"$ref": "urn:synthetic:hidden"}},
        {"type": "object", "additionalProperties": False, "items": {"$ref": "urn:hidden"}},
        {"type": "number", "properties": {"text": {"$ref": "urn:hidden"}}},
        {"type": "boolean", "additionalProperties": {"$ref": "urn:hidden"}},
        {
            "type": "null",
            "items": {
                "type": "array",
                "maxItems": 1,
                "items": {"$ref": "https://reference.example/hidden"},
            },
        },
        {
            "type": "array",
            "maxItems": 1,
            "items": {"type": "string"},
            "properties": {"hidden": {"$ref": "urn:hidden"}},
        },
        {"type": "string", "maxLength": 10, "minimum": 0},
        {"type": "integer", "required": ["hidden"]},
    ],
)
def test_mapping_refuses_a_keyword_its_type_does_not_take(node: dict[str, Any]) -> None:
    # A keyword the type ignores could hide a reference no validation would resolve.
    schema = {"type": "object", "properties": {"text": node}}
    mapping = MCPToolMapping("read", {"type": "object"}, schema, "id")
    with pytest.raises(MCPSourceError, match="^MCP source schema$"):
        validate_mcp_tool_mapping(mapping, policy=MCPDataPolicy())


@pytest.mark.asyncio
async def test_a_mapped_read_keeps_an_empty_text_and_a_citation_apart_from_its_id(
    pin: list[str],
) -> None:
    source, mapping = _mapped_source()
    citation = "https://citation.example/selected"
    source.tool_result["structuredContent"].update(text="", uri=citation)
    async with _client(source, read=mapping) as client:
        item = await client.read(_DOCUMENT)
    assert (item.resource_id, item.text, item.uri) == (_DOCUMENT, "", citation)
    calls = [
        json.loads(request.content) for request, method in source.calls if method == "tools/call"
    ]
    assert [call["params"]["arguments"] for call in calls] == [{"id": _DOCUMENT}]
    # The citation is a value of the answer: no request goes to it.
    assert {request.url.host for request, _method in source.calls} == {"2600::10"}


def test_validation_applies_every_listed_bound() -> None:
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "rows": {
                "type": "array",
                "maxItems": 2,
                "minItems": 1,
                "items": {"type": "string", "maxLength": 10, "minLength": 1},
            },
            "count": {"type": "integer", "minimum": 1, "maximum": 2},
            "weight": {"type": "number", "minimum": 0, "maximum": 1},
            "present": {"type": "boolean", "const": True},
            "absent": {"type": "null"},
        },
        "required": ["rows", "count"],
    }
    policy = MCPDataPolicy()
    validate_mcp_tool_mapping(
        MCPToolMapping("read", {"type": "object"}, schema, "id"), policy=policy
    )
    whole = {"rows": ["one"], "count": 1, "weight": 0.5, "present": True, "absent": None}
    mcp_client._validate(schema, whole, 1024, policy)
    for invalid in (
        {"rows": [], "count": 1},
        {"rows": ["one"], "count": 3},
        {"rows": ["one"], "count": 1, "weight": 2},
        {"rows": ["one"], "count": 1, "present": False},
        {"rows": ["one"], "count": 1, "extra": 1},
        {"rows": ["one"]},
    ):
        with pytest.raises(MCPSourceError, match="^MCP source schema$"):
            mcp_client._validate(schema, invalid, 1024, policy)
    # A schema with no size bound is still held to the caller's.
    unbounded = {"type": "object", "properties": {"id": {"type": "string"}}}
    with pytest.raises(MCPSourceError, match="^MCP source limit$"):
        mcp_client._validate(unbounded, {"id": "a" * 2000}, 1024, policy)


def test_a_reference_to_a_definition_the_schema_lacks_is_refused() -> None:
    schema = {"type": "object", "properties": {"a": {"$ref": "#/$defs/a"}}, "$defs": {}}
    with pytest.raises(MCPSourceError, match="^MCP source schema$"):
        validate_mcp_tool_mapping(
            MCPToolMapping("read", {"type": "object"}, schema, "id"), policy=MCPDataPolicy()
        )
