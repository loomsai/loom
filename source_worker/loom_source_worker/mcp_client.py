"""Bounded reads from an explicitly configured remote MCP source.

The caller supplies an approved connection and, if required, a preissued bearer.
It owns credential storage, authorization, and the use of the returned evidence.

A read mapping with a field profile (`fields`) reads the document object through it
before any path: every path the mapping reads lies inside `keep`, an empty text path
reads the object's rendering, and an object the profile cannot be applied to answers
`schema`, so none of it is returned. A search row is not read through it, so under one
a row answers its id as its title.
"""

from __future__ import annotations

import asyncio
import copy
import json
import math
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Literal, TypeVar
from urllib.parse import urlsplit

import anyio
import httpx
from jsonschema import Draft202012Validator, SchemaError
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from pydantic import AnyUrl, ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable

from ._mcp_transport import AddressResolutionError, resolve_public_address
from ._syntax import (
    MAX_CURSOR_BYTES,
    MAX_METADATA_BYTES,
    MAX_TOKEN_CHARS,
    has_cc_control,
    visible_ascii,
)
from .field_profile import FieldCounts, FieldsSpec, NonFinite, TooLarge, Unappliable, render
from .protocol import CapabilityReport, Offered

ErrorCode = Literal[
    "config",
    "unsupported",
    "denied",
    "forbidden",
    "reconnect",
    "session_ended",
    "unavailable",
    "protocol",
    "schema",
    "limit",
    "timeout",
    "closed",
]


class MCPSourceError(Exception):
    """Only a fixed code may cross the client boundary."""

    def __init__(self, code: ErrorCode) -> None:
        self.code = code
        super().__init__("MCP source " + code)


# What each failure code means for an upstream reply. A reply of the wrong type or
# shape, or a tool catalog that changes during the read, is `schema`; a size, count or
# depth past its bound is `limit`; content this worker does not serve, such as a binary
# part or a resources/read part naming another resource, or a capability or tool the
# source does not offer, is `unsupported`; a JSON-RPC error reply or an `isError` tool
# result, a mapped read's returned id that differs, or a reply that breaks Streamable
# HTTP or JSON-RPC framing is `protocol`; a reply the HTTP layer cannot frame, such as
# an interrupted one, is `unavailable`. An upstream HTTP status maps in
# `_check_response`: the upstream's own 403 to a `resources/read` or a mapped `tools/call`
# is `forbidden`. For a read it is the verdict that the account cannot read that resource;
# a search names none, and the listing reader answers its `forbidden` as `denied`.
# A 403 to `initialize`, tool discovery, the GET stream or the closing DELETE may be a
# network policy in front of the upstream, so it is `denied`, like every refusal this
# worker decides.
# The worker answers `schema`, `limit`, `unsupported` and `protocol` all as
# `unsupported`. A profile refused at startup is one StartupError, whatever its code.
def _error_code(error: BaseException) -> ErrorCode:
    if isinstance(error, (AddressResolutionError, MCPSourceError)):
        return error.code
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(error, (httpx.NetworkError, httpx.RemoteProtocolError)):
        return "unavailable"
    # The SDK raises its own request timeout as an McpError while handling the
    # TimeoutError; an upstream error reply, whatever its code, carries no such cause.
    # test_a_request_past_its_own_bound_is_a_timeout pins this SDK behaviour.
    if isinstance(error, McpError) and isinstance(error.__context__, TimeoutError):
        return "timeout"
    # A reply the SDK cannot parse into its result type has the wrong shape.
    if isinstance(error, ValidationError):
        return "schema"
    if isinstance(error, BaseExceptionGroup):
        codes = {_error_code(child) for child in error.exceptions}
        priorities: tuple[ErrorCode, ...] = (
            "denied",
            "forbidden",
            "reconnect",
            "limit",
            "timeout",
            "session_ended",
            "unavailable",
            "schema",
            "unsupported",
            "closed",
        )
        for code in priorities:
            if code in codes:
                return code
    return "protocol"


# Failures that also stop the closing DELETE: lost authority, or a deadline the read
# already missed, which the close does not wait out again.
_CLOSE_REFUSALS: frozenset[ErrorCode] = frozenset({"denied", "forbidden", "reconnect", "timeout"})
# Failures of the closing DELETE that still replace a completed read's result.
_AUTHORITY_REFUSALS: frozenset[ErrorCode] = frozenset({"denied", "reconnect"})


def _guard_state(deadline: float, failure: ErrorCode | None, *, active: bool = True) -> None:
    if failure is not None:
        raise MCPSourceError(failure)
    if not active:
        raise MCPSourceError("closed")
    if asyncio.get_running_loop().time() >= deadline:
        raise MCPSourceError("timeout")


# The JSON-RPC methods that read a resource or call a mapped tool; only their 403 is
# `forbidden`.
_READ_METHODS = frozenset({"resources/read", "tools/call"})
# A watching session lives this long at most, whatever it watches.
MAX_WATCH_SECONDS = 3600
# Not a setting: an hour of keep-alives and two rounds of 8 sources of 240 ids.
_WATCH_REQUESTS = 4096
# The only JSON-RPC requests a watching session sends.
_WATCH_METHODS = frozenset({"initialize", "ping", "resources/subscribe", "resources/unsubscribe"})


def _check_response(
    method: str,
    response: httpx.Response,
    *,
    has_session: bool,
    expects_post_reply: bool,
    reads: bool = False,
) -> None:
    status = response.status_code
    if status == 401:
        raise MCPSourceError("reconnect")
    if status == 403 and reads:
        raise MCPSourceError("forbidden")
    if response.is_redirect or status == 403:
        raise MCPSourceError("denied")
    # A throttled or timed-out upstream is temporary, like a server error.
    if status in {408, 429} or 500 <= status < 600:
        raise MCPSourceError("unavailable")
    if status == 404 and has_session:
        if method == "DELETE":
            return
        raise MCPSourceError("session_ended")
    if status == 405 and method in {"GET", "DELETE"}:
        return
    if method == "DELETE":
        if status not in {200, 204}:
            raise MCPSourceError("protocol")
        return
    if method == "POST" and not expects_post_reply:
        if status != 202:
            raise MCPSourceError("protocol")
        return
    if status != 200:
        raise MCPSourceError("protocol")
    media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    allowed = (
        {"text/event-stream"} if method == "GET" else {"application/json", "text/event-stream"}
    )
    if media not in allowed:
        raise MCPSourceError("protocol")


@dataclass(frozen=True)
class MCPLimits:
    timeout_seconds: float = 30.0
    request_seconds: float = 10.0
    max_pages: int = 8
    max_results: int = 100
    max_content_bytes: int = 1_000_000
    max_wire_bytes: int = 4_000_000
    max_requests: int = 64

    def __post_init__(self) -> None:
        for value, ceiling in ((self.timeout_seconds, 30), (self.request_seconds, 30)):
            if (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or not 0 < value <= ceiling
            ):
                raise MCPSourceError("config")
        # Profile digests use one representation for equal effective deadlines.
        object.__setattr__(self, "timeout_seconds", float(self.timeout_seconds))
        object.__setattr__(self, "request_seconds", float(self.request_seconds))
        for value, ceiling in (
            (self.max_pages, 32),
            (self.max_results, 1000),
            (self.max_content_bytes, 4_000_000),
            (self.max_wire_bytes, 16_000_000),
            (self.max_requests, 256),
        ):
            if type(value) is not int or not 0 < value <= ceiling:
                raise MCPSourceError("config")


@dataclass(frozen=True)
class MCPDataPolicy:
    """Per-connection parser caps; callers may lower but not raise the ceilings."""

    max_nodes: int = 4096
    max_depth: int = 16
    max_items: int = 1000
    max_string_bytes: int = 1_000_000

    def __post_init__(self) -> None:
        for value, ceiling in (
            (self.max_nodes, 4096),
            (self.max_depth, 16),
            (self.max_items, 1000),
            (self.max_string_bytes, 1_000_000),
        ):
            if type(value) is not int or not 0 < value <= ceiling:
                raise MCPSourceError("config")


@dataclass(frozen=True, repr=False)
class MCPBearer:
    token: str
    audience: str


@dataclass(frozen=True, repr=False)
class MCPToolMapping:
    name: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    argument_name: str
    fixed_arguments: dict[str, Any] = field(default_factory=dict)
    document_path: tuple[str, ...] = ()
    id_path: tuple[str, ...] = ("id",)
    title_path: tuple[str, ...] | None = ("title",)
    text_path: tuple[str, ...] = ("text",)
    uri_path: tuple[str, ...] | None = ("uri",)
    revision_path: tuple[str, ...] | None = None
    result_format: Literal["structured", "json_text"] = "structured"
    require_output_schema: bool = True
    # What of the document object may leave the worker; with it, an empty `text_path`
    # reads the object's rendering.
    fields: FieldsSpec | None = None


@dataclass(frozen=True, repr=False)
class MCPSearchMapping:
    """The one tool that searches an account's resources. `items_path` names the result
    list inside the tool's result; `id_path` and `title_path` name values inside one
    item of it."""

    name: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    argument_name: str
    items_path: tuple[str, ...]
    fixed_arguments: dict[str, Any] = field(default_factory=dict)
    id_path: tuple[str, ...] = ("id",)
    title_path: tuple[str, ...] | None = ("title",)
    cursor_argument: str | None = None
    next_cursor_path: tuple[str, ...] | None = None
    result_format: Literal["structured", "json_text"] = "structured"
    require_output_schema: bool = True


@dataclass(frozen=True, repr=False)
class MCPSourceConfig:
    endpoint: str
    bearer_audience: str | None = None
    read: MCPToolMapping | None = None
    search: MCPSearchMapping | None = None
    limits: MCPLimits = field(default_factory=MCPLimits)
    data_policy: MCPDataPolicy = field(default_factory=MCPDataPolicy)


@dataclass(frozen=True, repr=False)
class MCPEvidence:
    resource_id: str
    uri: str
    title: str
    text: str
    mime_type: str = "text/plain"
    revision: str | None = None


@dataclass(frozen=True, repr=False)
class MCPListing:
    """One page of a listing or a search: each item's id and title. `complete` is true
    when the upstream named no further page and no row of this page was left out."""

    items: tuple[tuple[str, str], ...]
    next_cursor: str | None
    complete: bool


def _json(value: Any, maximum: int) -> bytes:
    # UTF-8, so a limit counts the bytes the README promises, not escaped characters.
    try:
        encoded = json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
    except (ValueError, TypeError):
        raise MCPSourceError("schema") from None
    if len(encoded) > maximum:
        raise MCPSourceError("limit")
    return encoded


def _has_control(value: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in value)


def _string(value: Any, maximum: int = MAX_METADATA_BYTES, *, empty: bool = False) -> str:
    if not isinstance(value, str) or (not value and not empty) or _has_control(value):
        raise MCPSourceError("schema")
    if len(value.encode()) > maximum:
        raise MCPSourceError("limit")
    return value


def _resource_url(identity: str) -> AnyUrl:
    try:
        uri = AnyUrl(identity)
    except ValidationError:
        raise MCPSourceError("unsupported") from None
    if str(uri) != identity or uri.username is not None or uri.password is not None:
        raise MCPSourceError("unsupported")
    return uri


def _endpoint_url(url: str, *, scheme: str = "https") -> httpx.URL:
    try:
        _string(url, 2048)
        parts = urlsplit(url)
        if (
            parts.scheme != scheme
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or "?" in url
            or "#" in url
            or "\\" in url
            or "%" in url
            or any(c.isspace() for c in url)
            or parts.port == 0
            or any(p in (".", "..") for p in parts.path.split("/"))
        ):
            raise MCPSourceError("config")
        return httpx.URL(url)
    except (httpx.InvalidURL, ValueError, UnicodeError, MCPSourceError):
        raise MCPSourceError("config") from None


def _origin(url: str) -> tuple[str, str, int]:
    endpoint = _endpoint_url(url)
    return endpoint.scheme, endpoint.raw_host.decode("ascii"), endpoint.port or 443


_SCHEMA_ANNOTATIONS = frozenset({"title", "description", "default", "examples"})
# Validation always uses Draft 2020-12, so a root `$schema` naming 2020-12 or draft-07
# (which agree on every allowed keyword) is only an annotation.
_SCHEMA_DIALECTS = frozenset(
    {"https://json-schema.org/draft/2020-12/schema", "http://json-schema.org/draft-07/schema#"}
)
_SCHEMA_KEYS = _SCHEMA_ANNOTATIONS | {"enum", "const"}
_SCHEMA_TYPE_KEYS = {
    "object": {"properties", "required", "additionalProperties", "minProperties", "maxProperties"},
    "array": {"items", "maxItems", "minItems"},
    # The 2020-12 validator treats `format` as an annotation and does not assert it.
    "string": {"maxLength", "minLength", "format"},
    "integer": {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"},
    "number": {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"},
    "boolean": set(),
    "null": set(),
}


def _bounded_data(
    value: Any, maximum: int, policy: MCPDataPolicy, *, config_strings: bool = False
) -> None:
    remaining = policy.max_nodes
    string_maximum = min(maximum, policy.max_string_bytes)
    pending = [(value, 0)]
    while pending:
        node, depth = pending.pop()
        remaining -= 1
        if remaining < 0 or depth > policy.max_depth:
            raise MCPSourceError("limit")
        if isinstance(node, dict):
            if any(not isinstance(key, str) for key in node):
                raise MCPSourceError("schema")
            if len(node) > 256:
                raise MCPSourceError("limit")
            pending.extend((item, depth + 1) for pair in node.items() for item in pair)
        elif isinstance(node, list):
            if len(node) > policy.max_items:
                raise MCPSourceError("limit")
            pending.extend((item, depth + 1) for item in node)
        elif isinstance(node, str):
            try:
                if config_strings:
                    _string(node, string_maximum, empty=True)
                if len(node.encode()) > string_maximum:
                    raise MCPSourceError("limit")
            except UnicodeError:
                raise MCPSourceError("schema") from None
        elif type(node) is int:
            if node.bit_length() > 4096:
                raise MCPSourceError("limit")
        elif node is not None and type(node) not in (bool, float):
            raise MCPSourceError("schema")
    _json(value, maximum)


def _schema_kind(node: dict[str, Any]) -> str | None:
    kind = node.get("type")
    if isinstance(kind, list):
        if len(kind) != 2 or "null" not in kind:
            raise MCPSourceError("schema")
        non_null = [item for item in kind if item != "null"]
        if len(non_null) != 1:
            raise MCPSourceError("schema")
        kind = non_null[0]
    if kind is not None and (not isinstance(kind, str) or kind not in _SCHEMA_TYPE_KEYS):
        raise MCPSourceError("schema")
    return kind


def _schema_children(node: dict[str, Any], *, root: bool = False) -> list[Any]:
    if root and "$schema" in node:
        dialect = node["$schema"]
        if not isinstance(dialect, str) or dialect not in _SCHEMA_DIALECTS:
            raise MCPSourceError("schema")
    keys = set(node) - ({"$defs", "$schema"} if root else set())
    if "enum" in node and (not isinstance(node["enum"], list) or len(node["enum"]) > 32):
        raise MCPSourceError("schema")
    if "$ref" in node:
        if keys - (_SCHEMA_ANNOTATIONS | {"$ref"}):
            raise MCPSourceError("schema")
        return []
    if "anyOf" in node:
        choices = node["anyOf"]
        if (
            keys - (_SCHEMA_KEYS | {"anyOf"})
            or not isinstance(choices, list)
            or len(choices) != 2
            or sum(choice == {"type": "null"} for choice in choices) != 1
        ):
            raise MCPSourceError("schema")
        return choices
    kind = _schema_kind(node)
    allowed = _SCHEMA_KEYS | ({"type"} | _SCHEMA_TYPE_KEYS[kind] if kind else set())
    if keys - allowed:
        raise MCPSourceError("schema")
    if kind == "object":
        properties = node.get("properties", {})
        additional = node.get("additionalProperties", True)
        if not isinstance(properties, dict) or len(properties) > 64:
            raise MCPSourceError("schema")
        for name in properties:
            _string(name, 128)
        if type(additional) is not bool and not isinstance(additional, dict):
            raise MCPSourceError("schema")
        return [*properties.values(), *([additional] if isinstance(additional, dict) else [])]
    return [node["items"]] if kind == "array" and "items" in node else []


def _schema(schema: dict[str, Any], policy: MCPDataPolicy) -> None:
    if not isinstance(schema, dict):
        raise MCPSourceError("schema")
    _bounded_data(schema, 16_384, policy)
    definitions = schema.get("$defs", {})
    if not isinstance(definitions, dict) or len(definitions) > 64:
        raise MCPSourceError("schema")
    for name in definitions:
        _string(name, 128)
        if any(char in name for char in "/~#%"):
            raise MCPSourceError("schema")
    remaining = 256

    def visit(node: Any, depth: int, active: tuple[str, ...] = (), *, root: bool = False) -> None:
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > 16 or not isinstance(node, dict):
            raise MCPSourceError("schema")
        children = _schema_children(node, root=root)
        if "$ref" in node:
            ref = node["$ref"]
            if not isinstance(ref, str) or not ref.startswith("#/$defs/"):
                raise MCPSourceError("schema")
            name = ref[len("#/$defs/") :]
            if name not in definitions or name in active:
                raise MCPSourceError("schema")
            visit(definitions[name], depth + 1, (*active, name))
        for child in children:
            visit(child, depth + 1, active)

    for name, definition in definitions.items():
        visit(definition, 1, (name,))
    visit(schema, 0, root=True)
    try:
        Draft202012Validator.check_schema(schema)
    except (SchemaError, ValueError, TypeError):
        raise MCPSourceError("schema") from None


def _validate(schema: dict[str, Any], value: Any, maximum: int, policy: MCPDataPolicy) -> None:
    _bounded_data(value, maximum, policy)
    try:
        # An explicit empty registry never retrieves external schema resources.
        valid = Draft202012Validator(schema, registry=Registry()).is_valid(value)
    except (Unresolvable, ValueError, TypeError):
        raise MCPSourceError("schema") from None
    if not valid:
        raise MCPSourceError("schema")


def _validate_tool_contract(
    mapping: MCPToolMapping | MCPSearchMapping, policy: MCPDataPolicy
) -> None:
    """The rules a read mapping and a search mapping share: the tool's name, its
    schemas, its result format and its fixed arguments."""
    _string(mapping.name, 128)
    _string(mapping.argument_name, 128)
    _schema(mapping.input_schema, policy)
    _schema(mapping.output_schema, policy)
    if (
        mapping.result_format not in ("structured", "json_text")
        or type(mapping.require_output_schema) is not bool
        or mapping.input_schema.get("type") != "object"
        or mapping.output_schema.get("type") != "object"
    ):
        raise MCPSourceError("config")
    if not isinstance(mapping.fixed_arguments, dict):
        raise MCPSourceError("config")
    _bounded_data(mapping.fixed_arguments, 16_384, policy, config_strings=True)
    if mapping.argument_name in mapping.fixed_arguments:
        raise MCPSourceError("config")


def _validate_paths(
    required: tuple[tuple[str, ...], ...], optional: tuple[tuple[str, ...] | None, ...]
) -> None:
    for path in (*required, *(path for path in optional if path is not None)):
        if not isinstance(path, tuple) or len(path) > 8:
            raise MCPSourceError("config")
        for part in path:
            _string(part, 128)


def validate_mcp_tool_mapping(mapping: MCPToolMapping, *, policy: MCPDataPolicy) -> None:
    """Validate an operator contract without opening a session or granting authority."""
    _validate_tool_contract(mapping, policy)
    optional = (mapping.title_path, mapping.uri_path, mapping.revision_path)
    _validate_paths((mapping.document_path, mapping.id_path, mapping.text_path), optional)
    profile = mapping.fields.profile if mapping.fields is not None else None
    # A field path names a value inside the document object, so it cannot be empty;
    # only the document path may name the result itself, and an empty text path reads
    # a profiled object's rendering.
    read = (mapping.id_path, *optional, *((mapping.text_path,) if mapping.text_path else ()))
    if not all(path for path in read if path is not None) or not (
        mapping.text_path or profile is not None
    ):
        raise MCPSourceError("config")
    if profile is not None and (
        not all(profile.keeps(path) for path in read if path is not None)
        or any(
            profile.redacts_within(path)
            for path in (mapping.id_path, mapping.revision_path)
            if path is not None
        )
    ):
        # Every path is read from the profiled object, its id must equal the asked one,
        # and its revision must change with the document: a redaction at, above or
        # inside either breaks that, or fails every read of a value it cannot reach into.
        raise MCPSourceError("config")


def _string_property(schema: dict[str, Any], name: str) -> bool:
    child = schema.get("properties", {}).get(name)
    return isinstance(child, dict) and child.get("type") == "string"


def validate_mcp_search_mapping(mapping: MCPSearchMapping, *, policy: MCPDataPolicy) -> None:
    """Validate an operator's search contract without opening a session. Every call
    sends the query as a string, a cursor only where the mapping reads one back, and
    nothing the mapping does not name."""
    _validate_tool_contract(mapping, policy)
    required_paths = (mapping.items_path, mapping.id_path)
    optional_paths = (mapping.title_path, mapping.next_cursor_path)
    _validate_paths(required_paths, optional_paths)
    # Each path names a value inside the result or inside one item, so none is empty.
    if not all(path for path in (*required_paths, *optional_paths) if path is not None):
        raise MCPSourceError("config")
    schema, cursor = mapping.input_schema, mapping.cursor_argument
    required = schema.get("required", [])
    if not _string_property(schema, mapping.argument_name) or not set(required) <= {
        *mapping.fixed_arguments,
        mapping.argument_name,
    }:
        raise MCPSourceError("config")
    # A cursor argument is sent only with a cursor the result path issued.
    if (cursor is None) != (mapping.next_cursor_path is None):
        raise MCPSourceError("config")
    if cursor is not None:
        _string(cursor, 128)
        if (
            not _string_property(schema, cursor)
            or cursor == mapping.argument_name
            or cursor in mapping.fixed_arguments
        ):
            raise MCPSourceError("config")


def _json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len(pairs) > 256:
        raise MCPSourceError("limit")
    result = {}
    for key, value in pairs:
        if key in result:
            raise MCPSourceError("schema")
        result[key] = value
    return result


def _nonfinite(value: str) -> None:
    raise MCPSourceError("schema")


def _bounded_members(value: Any, maximum: int, policy: MCPDataPolicy) -> None:
    """Bound each member of a reply object on its own, so a member's depth and node
    count are measured from the member, as an operator's schema is at startup."""
    if not isinstance(value, dict):
        raise MCPSourceError("schema")
    if len(value) > 256:
        raise MCPSourceError("limit")
    for key, member in value.items():
        _bounded_data(key, maximum, policy)
        _bounded_data(member, maximum, policy)


def _text_json(text: str, maximum: int, policy: MCPDataPolicy) -> Any:
    _bounded_data(text, maximum, policy)
    try:
        return json.loads(text, object_pairs_hook=_json_pairs, parse_constant=_nonfinite)
    except RecursionError:
        raise MCPSourceError("limit") from None  # nesting deeper than the interpreter reads
    except (ValueError, TypeError):
        raise MCPSourceError("schema") from None


def _tool_value(
    result: types.CallToolResult,
    mapping: MCPToolMapping | MCPSearchMapping,
    limits: MCPLimits,
    policy: MCPDataPolicy,
) -> Any:
    if result.isError:
        raise MCPSourceError("protocol")
    _bounded_members(result.model_dump(mode="json"), limits.max_wire_bytes, policy)
    if any(not isinstance(block, types.TextContent) for block in result.content):
        raise MCPSourceError("unsupported")
    if mapping.result_format == "structured":
        value: Any = result.structuredContent
        if value is None:
            raise MCPSourceError("schema")
    else:
        if result.structuredContent is not None or len(result.content) != 1:
            raise MCPSourceError("schema")
        block = result.content[0]
        assert isinstance(block, types.TextContent)  # every block was checked above
        value = _text_json(block.text, limits.max_wire_bytes, policy)
    # The document text alone is held to max_content_bytes, in _evidence.
    _validate(mapping.output_schema, value, limits.max_wire_bytes, policy)
    return value


def _resource_value(
    result: types.Result, identity: str, limits: MCPLimits, policy: MCPDataPolicy
) -> tuple[str, str]:
    data = result.model_dump(by_alias=True, exclude_unset=True)
    _bounded_data(data, limits.max_wire_bytes, policy)
    contents = data.get("contents")
    if not isinstance(contents, list) or not contents:
        raise MCPSourceError("schema")
    if len(contents) > limits.max_results:
        raise MCPSourceError("limit")
    texts: list[str] = []
    mime_type = "text/plain"
    size = 0
    for part in contents:
        if not isinstance(part, dict) or not isinstance(part.get("uri"), str):
            raise MCPSourceError("schema")
        # Another resource's part, or binary content, is not a document this worker serves.
        if part.get("uri") != identity or "blob" in part:
            raise MCPSourceError("unsupported")
        text = part.get("text")
        mime = part.get("mimeType")
        if not isinstance(text, str) or (mime is not None and not isinstance(mime, str)):
            raise MCPSourceError("schema")
        mime = mime or "text/plain"
        if texts and mime != mime_type:
            raise MCPSourceError("unsupported")
        mime_type = mime
        size += len(text.encode()) + bool(texts)
        if size > limits.max_content_bytes:
            raise MCPSourceError("limit")
        texts.append(text)
    return "\n".join(texts), _string(mime_type, 128)


def _check_tool_schema(tool: types.Tool, mapping: MCPToolMapping | MCPSearchMapping) -> None:
    # The operator's schemas were validated at startup; the advertised ones must equal them.
    if _json(tool.inputSchema, 16_384) != _json(mapping.input_schema, 16_384):
        raise MCPSourceError("schema")
    expected = mapping.output_schema if mapping.require_output_schema else None
    if _json(tool.outputSchema, 16_384) != _json(expected, 16_384):
        raise MCPSourceError("schema")


def _path(value: Any, path: tuple[str, ...]) -> Any:
    for key in path:
        if not isinstance(value, dict) or key not in value:
            raise MCPSourceError("schema")
        value = value[key]
    return value


def _optional(value: Any, path: tuple[str, ...] | None) -> Any:
    """The value at an optional path: None when the path is unmapped, or its last key is
    absent, null or empty."""
    if path is None:
        return None
    # Setup refuses an empty field path, so `path` names a key inside the document.
    parent = _path(value, path[:-1])
    if not isinstance(parent, dict):
        raise MCPSourceError("schema")
    value = parent.get(path[-1])
    return None if value is None or value == "" else value


def _listed_id(value: Any) -> str | None:
    """The id of a listed row, or None for one no selection could name: not a string,
    blank, over the identity bound, or holding a control character."""
    if not isinstance(value, str) or not value.strip() or has_cc_control(value):
        return None
    try:
        size = len(value.encode())
    except UnicodeError:
        return None
    return value if size <= MAX_METADATA_BYTES else None


def _page(
    rows: list[tuple[Any, Any]], next_cursor: str | None, total: int, *, paged: bool = True
) -> MCPListing:
    """The page of `rows`, each an id and a title as the upstream sent them, out of the
    `total` rows of its reply. A row with an id no selection could name is left out,
    which never hides the others and leaves the page incomplete. A title that cannot
    be shown, by the same rule, is replaced by the id."""
    items = [
        (identity, identity if _listed_id(title) is None else title)
        for identity, title in ((_listed_id(found), title) for found, title in rows)
        if identity is not None
    ]
    complete = paged and next_cursor is None and len(items) == total
    return MCPListing(tuple(items), next_cursor, complete)


def _next_cursor(value: Any, sent: str | None) -> str | None:
    """The cursor a page names for the next one. A cursor equal to the one sent would
    fetch the same page again."""
    if value is None:
        return None
    if not isinstance(value, str) or not value or has_cc_control(value):
        raise MCPSourceError("schema")
    if len(value.encode()) > MAX_CURSOR_BYTES:
        raise MCPSourceError("limit")
    if value == sent:
        raise MCPSourceError("protocol")
    return value


class _LimitedStream(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream, owner: _PinnedTransport) -> None:
        self.stream, self.owner = stream, owner

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async with asyncio.timeout_at(self.owner.deadline):
                self.owner._check_state()
                async for chunk in self.stream:
                    self.owner.received += len(chunk)
                    if self.owner.received > self.owner.limits.max_wire_bytes:
                        raise MCPSourceError("limit")
                    self.owner._check_state()
                    yield chunk
        except Exception as error:  # noqa: BLE001 — only fixed diagnostics cross the transport boundary
            raise MCPSourceError(self.owner.record_failure(error)) from None

    async def aclose(self) -> None:
        # The SDK cancels its task group before joining HTTP stream finalizers.
        with anyio.move_on_after(1, shield=True):
            await self.stream.aclose()


class _PinnedTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        config: MCPSourceConfig,
        credential: MCPBearer | None,
        deadline: float,
        validate_access: Callable[[], Awaitable[None]],
        *,
        closing: Callable[[], bool],
        session_failure: Callable[[], ErrorCode | None],
        transport: httpx.AsyncBaseTransport | None = None,
        guard_tool_dispatch: Callable[[], None] | None = None,
        watching: bool = False,
    ) -> None:
        self.guard_tool_dispatch = guard_tool_dispatch
        self.watching = watching
        self.max_requests = _WATCH_REQUESTS if watching else config.limits.max_requests
        # The server's last answer to the notification stream's GET: True once it opened
        # the stream, False once it refused it, None while it has answered none.
        self.streaming: bool | None = None
        self.stream_answered = asyncio.Event()
        # The client owns the closing flag and the rule for which failures stop a request.
        self.closing, self.session_failure = closing, session_failure
        self.endpoint = _endpoint_url(config.endpoint)
        self.credential, self.deadline, self.limits = credential, deadline, config.limits
        self.validate_access = validate_access
        self.inner = (
            transport
            if transport is not None
            else httpx.AsyncHTTPTransport(retries=0, trust_env=False)
        )
        self.received, self.requests = 0, 0
        self.target: httpx.URL | None = None
        self.pin_lock = asyncio.Lock()
        self.failed: asyncio.Future[ErrorCode] = asyncio.get_running_loop().create_future()

    @property
    def failure(self) -> ErrorCode | None:
        return self.failed.result() if self.failed.done() else None

    def record_failure(self, error: BaseException) -> ErrorCode:
        if not self.failed.done():
            self.failed.set_result(_error_code(error))
        return self.failed.result()

    def _check_state(self) -> None:
        _guard_state(self.deadline, self.session_failure())

    async def _authorize(self) -> None:
        self._check_state()
        await self.validate_access()
        self._check_state()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await self._handle(request)
        except Exception as error:  # noqa: BLE001 — HTTP exceptions may contain upstream credentials
            raise MCPSourceError(self.record_failure(error)) from None

    def _post_request(self, method: str, body: bytes) -> str | None:
        """The JSON-RPC request method a POST carries, which expects a reply; None for any
        other request."""
        if method != "POST":
            return None
        message = types.JSONRPCMessage.model_validate_json(body).root
        if not isinstance(message, types.JSONRPCRequest):
            return None
        # A watching session calls no tool and reads no resource, whatever built the request.
        if self.watching and message.method not in _WATCH_METHODS:
            raise MCPSourceError("denied")
        if message.method == "tools/call" and self.guard_tool_dispatch is not None:
            self.guard_tool_dispatch()
        return message.method

    async def _validate_response(
        self,
        request: httpx.Request,
        response: httpx.Response,
        *,
        expects_post_reply: bool,
        reads: bool,
    ) -> httpx.Response:
        _check_response(
            request.method,
            response,
            has_session="mcp-session-id" in request.headers,
            expects_post_reply=expects_post_reply,
            reads=reads,
        )
        if request.method == "DELETE":
            return httpx.Response(response.status_code, content=b"")
        # Reject compression so the wire budget bounds decoded protocol bytes.
        if response.headers.get("content-encoding", "identity") != "identity":
            raise MCPSourceError("protocol")
        if not isinstance(response.stream, httpx.AsyncByteStream):
            raise MCPSourceError("protocol")
        response.stream = _LimitedStream(response.stream, self)
        if request.method == "POST" and not expects_post_reply:
            async for chunk in response.stream:
                if chunk:
                    raise MCPSourceError("protocol")
            return httpx.Response(response.status_code, headers=response.headers, content=b"")
        return response

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        response: httpx.Response | None = None
        handed_off = False
        try:
            async with asyncio.timeout_at(self.deadline):
                self._check_state()
                closing = self.closing()
                if closing and request.method != "DELETE":
                    raise asyncio.CancelledError
                if request.url != self.endpoint or request.method not in {"POST", "GET", "DELETE"}:
                    raise MCPSourceError("denied")
                # The closing DELETE ends the session; it is outside the read's budget.
                if not closing:
                    self.requests += 1
                    if self.requests > self.max_requests:
                        raise MCPSourceError("limit")
                await self._authorize()
                # A request that waited on name resolution checks again before it sends.
                resolving = self.target is None
                if resolving:
                    async with self.pin_lock:
                        if self.target is None:
                            address = await resolve_public_address(
                                self.endpoint.raw_host.decode("ascii")
                            )
                            if address is None:
                                raise MCPSourceError("denied")
                            self.target = self.endpoint.copy_with(host=str(address))
                assert self.target is not None
                # Construct an allowlist of protocol headers, never propagate inbound headers.
                headers = {
                    key: value
                    for key, value in request.headers.items()
                    if key
                    in {
                        "accept",
                        "content-type",
                        "mcp-session-id",
                        "mcp-protocol-version",
                        "last-event-id",
                        "mcp-method",
                        "mcp-name",
                    }
                }
                if any(len(v) > 2048 for v in headers.values()):
                    raise MCPSourceError("limit")
                headers.update(
                    {"host": self.endpoint.netloc.decode("ascii"), "accept-encoding": "identity"}
                )
                if self.credential is not None:
                    headers["authorization"] = "Bearer " + self.credential.token
                body = await request.aread()
                if len(body) > 32_768:
                    raise MCPSourceError("limit")
                timeouts = dict(request.extensions.get("timeout", {}))
                if request.method == "GET":
                    # Notifications may be idle until the session deadline.
                    timeouts["read"] = None
                outgoing = httpx.Request(
                    request.method,
                    self.target,
                    headers=headers,
                    content=body,
                    extensions={
                        "timeout": timeouts,
                        "sni_hostname": self.endpoint.raw_host.decode("ascii"),
                    },
                )
                if resolving:
                    await self._authorize()
                else:
                    # A failure recorded since the check, or the deadline, stops the send.
                    self._check_state()
                # A stale tool catalog refuses a tools/call here.
                rpc_method = self._post_request(request.method, body)
                response = await self.inner.handle_async_request(outgoing)
                self._check_state()
                validated = await self._validate_response(
                    outgoing,
                    response,
                    expects_post_reply=rpc_method is not None,
                    reads=rpc_method in _READ_METHODS,
                )
                handed_off = validated is response
                if request.method == "GET":
                    self.streaming = response.status_code == 200
                    self.stream_answered.set()
                return validated
        except Exception as error:  # noqa: BLE001 — poison the session before awaiting private failure cleanup
            raise MCPSourceError(self.record_failure(error)) from None
        finally:
            if response is not None and not handed_off:
                # Leave the deadline scope before joining an unclaimed response's finalizer.
                with anyio.move_on_after(1, shield=True):
                    await response.aclose()

    async def aclose(self) -> None:
        with anyio.move_on_after(1, shield=True):
            await self.inner.aclose()


_T = TypeVar("_T")


def validate_source_config(config: MCPSourceConfig) -> None:
    """Refuse a profile whose endpoint, limits, bearer audience or a tool mapping is invalid."""
    if (
        type(config.limits) is not MCPLimits
        or type(config.data_policy) is not MCPDataPolicy
        or (config.read is not None and type(config.read) is not MCPToolMapping)
        or (config.search is not None and type(config.search) is not MCPSearchMapping)
    ):
        raise MCPSourceError("config")
    origin = _origin(config.endpoint)
    audience = config.bearer_audience
    if audience is not None and (origin != _origin(audience) or not audience.isascii()):
        raise MCPSourceError("config")
    if config.read is not None:
        validate_mcp_tool_mapping(config.read, policy=config.data_policy)
    if config.search is not None:
        validate_mcp_search_mapping(config.search, policy=config.data_policy)


class MCPSourceClient:
    """One bounded, single-use Streamable HTTP session. Call methods sequentially.

    ``validate_access`` must return only while the caller still has authority.
    It may run concurrently for protocol I/O. It can raise ``MCPSourceError('denied')``
    to revoke access. SDK and HTTP diagnostics are not filtered: keep logging and tracing
    disabled in the process, as the worker's ``main`` does.

    A ``watching`` session subscribes to resources and passes the server's notices to
    ``on_notice``: a resource's address, or None when the resource list changed. It
    lives ``MAX_WATCH_SECONDS`` in place of the profile's timeout, opens inside
    ``deadline``, sends at most ``_WATCH_REQUESTS`` requests under the profile's wire
    budget, and sends only ``initialize``, ``ping``, ``resources/subscribe`` and
    ``resources/unsubscribe``: it reads nothing and calls no tool.
    """

    def __init__(
        self,
        config: MCPSourceConfig,
        credential: MCPBearer | None,
        *,
        validate_access: Callable[[], Awaitable[None]],
        deadline: float | None = None,
        watching: bool = False,
        on_notice: Callable[[str | None], None] | None = None,
        _transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        validate_source_config(config)
        if watching != (on_notice is not None):
            raise MCPSourceError("config")
        self._watching = watching
        self._on_notice = on_notice
        self._config = copy.deepcopy(config)
        self._test_transport = _transport
        self._credential = credential
        self._validate_access = validate_access
        if (credential is None) != (config.bearer_audience is None):
            raise MCPSourceError("config")
        if credential is not None and (
            credential.audience != config.bearer_audience
            or not isinstance(credential.token, str)
            or not visible_ascii(credential.token, MAX_TOKEN_CHARS)
        ):
            raise MCPSourceError("config")
        self._owner_task: asyncio.Task[None] | None = None
        self._ready: asyncio.Future[None] | None = None
        self._closing = False
        self._owner_failure: ErrorCode | None = None
        self._session: ClientSession | None = None
        self._transport: _PinnedTransport | None = None
        self._operation_failure: ErrorCode | None = None
        self._read_completed = False
        self._deadline = 0.0
        self._outer_deadline = deadline
        self._resources = False
        # What else the server advertises; only a capability report reads these.
        self._subscribe = False
        self._list_changed = False
        self._tools = False
        self._tool_epoch = 0
        self._tool_dispatch_epoch: int | None = None

    def __repr__(self) -> str:
        return "MCPSourceClient(<redacted>)"

    def _failure(self, *, closing: bool) -> ErrorCode | None:
        failures = (
            self._operation_failure,
            self._owner_failure,
            self._transport.failure if self._transport is not None else None,
        )
        # A failed or cancelled read still releases its stateful session with current authority.
        if closing and not _CLOSE_REFUSALS.intersection(failures):
            return None
        return next((code for code in failures if code is not None), None)

    def _check_state(self, *, require_session: bool = False) -> None:
        owner = self._owner_task
        lifecycle = not require_session and asyncio.current_task() is owner
        failure = self._failure(closing=lifecycle and self._closing)
        active = (
            owner is not None
            and not owner.done()
            and (not self._closing or lifecycle)
            and (not require_session or self._session is not None)
        )
        _guard_state(self._deadline, failure, active=active)

    async def _authorize(self) -> None:
        self._check_state()
        await self._validate_access()
        self._check_state()

    async def _transport_authorize(self) -> None:
        try:
            await self._authorize()
        except MCPSourceError as error:
            if (
                error.code == "closed"
                and self._closing
                and asyncio.current_task() is not self._owner_task
            ):
                # Pending SDK notifications stop without poisoning expected shutdown.
                raise asyncio.CancelledError from None
            raise

    async def __aenter__(self) -> MCPSourceClient:
        if self._owner_task is not None or self._deadline:
            raise MCPSourceError("closed")
        loop = asyncio.get_running_loop()
        opening: float | None = None
        if self._watching:
            # The caller's deadline bounds the opening; the session outlives the call.
            self._deadline = loop.time() + MAX_WATCH_SECONDS
            opening = self._outer_deadline
        else:
            self._deadline = loop.time() + self._config.limits.timeout_seconds
            if self._outer_deadline is not None:
                self._deadline = min(self._deadline, self._outer_deadline)
        self._ready = loop.create_future()
        self._owner_task = asyncio.create_task(self._serve_session())
        try:
            async with asyncio.timeout_at(opening):
                await self._ready
            self._check_state(require_session=True)
            return self
        except asyncio.CancelledError:
            try:
                await self._close()
            except asyncio.CancelledError:
                pass
            raise
        except Exception as error:  # noqa: BLE001 — only fixed initialization failures reach callers
            await self._close()
            raise MCPSourceError(self._owner_failure or _error_code(error)) from None

    async def _serve_session(self) -> None:
        # SDK AnyIO scopes are entered and exited by this one lifecycle owner.
        try:
            async with AsyncExitStack() as stack:
                async with asyncio.timeout_at(self._deadline):
                    await self._initialize(stack)
                    assert self._ready is not None
                    if not self._ready.done():
                        self._ready.set_result(None)
                    await asyncio.Future[None]()
        except (
            Exception,  # noqa: BLE001 — SDK lifecycle failures must remain fixed codes
            asyncio.CancelledError,
        ) as error:
            failure = self._transport.failure if self._transport else None
            expected_close = self._closing and isinstance(error, asyncio.CancelledError)
            if failure is not None or not expected_close:
                self._owner_failure = failure or _error_code(error)
            if self._ready is not None and not self._ready.done():
                self._ready.set_exception(MCPSourceError(self._owner_failure or "closed"))
        finally:
            self._session = None

    async def _initialize(self, stack: AsyncExitStack) -> None:
        # The transport checks current access before each request, the first included.
        transport = _PinnedTransport(
            self._config,
            self._credential,
            self._deadline,
            self._transport_authorize,
            closing=lambda: self._closing,
            session_failure=lambda: self._failure(closing=self._closing),
            transport=self._test_transport,
            guard_tool_dispatch=self._check_tool_dispatch,
            watching=self._watching,
        )
        self._transport = transport
        client = await stack.enter_async_context(
            httpx.AsyncClient(
                transport=transport,
                trust_env=False,
                follow_redirects=False,
                timeout=httpx.Timeout(self._config.limits.request_seconds),
            )
        )
        read, write, session_id = await stack.enter_async_context(
            streamable_http_client(self._config.endpoint, http_client=client)
        )
        self._session = await stack.enter_async_context(
            ClientSession(
                read,
                write,
                read_timeout_seconds=timedelta(seconds=self._config.limits.request_seconds),
                message_handler=self._message_handler,
            )
        )
        result = await self._request(ClientSession.initialize)
        resources = result.capabilities.resources
        self._resources = resources is not None
        self._subscribe = resources is not None and resources.subscribe is True
        self._list_changed = resources is not None and resources.listChanged is True
        self._tools = result.capabilities.tools is not None
        # The library opens the notification stream only for a server that named a
        # session; a watch waits for the server's answer to it.
        if self._watching and self._subscribe and session_id() is not None:
            await self._stream_answer(transport)
        await self._authorize()

    @staticmethod
    async def _stream_answer(transport: _PinnedTransport) -> None:
        """Return once the server has answered the notification stream's GET; a failure
        of the session ends the wait."""
        answered = asyncio.ensure_future(transport.stream_answered.wait())
        try:
            await asyncio.wait((answered, transport.failed), return_when=asyncio.FIRST_COMPLETED)
            if not answered.done():
                raise MCPSourceError(transport.failed.result())
        finally:
            answered.cancel()

    async def _close(self) -> None:
        owner = self._owner_task
        if owner is None:
            return
        if not self._closing:
            self._closing = True
            if self._transport is not None:
                self._transport.deadline = min(
                    self._deadline, asyncio.get_running_loop().time() + 1
                )
            owner.cancel()
        interrupted: asyncio.CancelledError | None = None
        while not owner.done():
            try:
                await asyncio.shield(owner)
            except asyncio.CancelledError as error:
                interrupted = interrupted or error
        if not owner.cancelled():
            owner.result()
        if interrupted is not None:
            raise interrupted

    async def __aexit__(self, exc_type: Any, error: BaseException | None, traceback: Any) -> None:
        await self._close()
        failure = self._owner_failure
        if error is not None or failure is None or self._operation_failure is not None:
            return
        # After a completed read, only lost authority replaces its result; the caller
        # rechecks authority itself before it delivers the result.
        if not self._read_completed or failure in _AUTHORITY_REFUSALS:
            raise MCPSourceError(failure)

    async def _message_handler(self, message: Any) -> None:
        if isinstance(message, Exception):
            assert self._transport is not None
            self._transport.record_failure(MCPSourceError("protocol"))
        elif isinstance(message, types.ServerNotification):
            notice = message.root
            if isinstance(notice, types.ToolListChangedNotification):
                self._tool_epoch += 1
            elif self._on_notice is not None:
                if isinstance(notice, types.ResourceUpdatedNotification):
                    self._on_notice(str(notice.params.uri))
                elif isinstance(notice, types.ResourceListChangedNotification):
                    self._on_notice(None)

    async def _request(self, action: Callable[[ClientSession], Awaitable[_T]]) -> _T:
        # The SDK RPC can keep waiting after its HTTP task has refused the request.
        assert self._session is not None and self._transport is not None
        failed = self._transport.failed
        request = asyncio.ensure_future(action(self._session))
        try:
            done, _ = await asyncio.wait((request, failed), return_when=asyncio.FIRST_COMPLETED)
            if failed in done:
                raise MCPSourceError(failed.result())
            return request.result()
        finally:
            if not request.done():
                request.cancel()
            await asyncio.gather(request, return_exceptions=True)

    async def _execute(
        self, action: Callable[[ClientSession], Awaitable[_T]], *, calls_tool: bool
    ) -> _T:
        try:
            self._check_state(require_session=True)
            async with asyncio.timeout_at(self._deadline):
                await self._authorize()
                self._check_state(require_session=True)
                epoch = self._tool_epoch
                result = await self._request(action)
                await self._authorize()
                self._check_state(require_session=True)
                # A tool list that changed during a tool call may have changed the tool
                # called; a call of the protocol's own methods read no tool list.
                if calls_tool and epoch != self._tool_epoch:
                    raise MCPSourceError("schema")
                return result
        except (
            Exception,  # Terminal refusals must drain owned HTTP work before returning.
            asyncio.CancelledError,
        ) as error:
            if isinstance(error, asyncio.CancelledError):
                code: ErrorCode = "closed"
            elif isinstance(error, MCPSourceError):
                code = error.code
            else:
                code = (self._transport.failure if self._transport else None) or _error_code(error)
            code = self._operation_failure or code
            self._operation_failure = code
            try:
                await self._close()
            except asyncio.CancelledError:
                if not isinstance(error, asyncio.CancelledError):
                    raise
            if isinstance(error, asyncio.CancelledError):
                raise
            raise MCPSourceError(code) from None

    async def _discover(
        self, session: ClientSession, read: MCPToolMapping | MCPSearchMapping
    ) -> int:
        """The tool list's epoch, once the list names `read` with its approved schemas."""
        epoch, _ = await self._tool_listing(session, read)
        return epoch

    async def _tool_listing(
        self,
        session: ClientSession,
        read: MCPToolMapping | MCPSearchMapping | None,
        probe: MCPSearchMapping | None = None,
    ) -> tuple[int, bool]:
        """Page the server's tool list once. `read` must be listed with its approved
        schemas, or the call fails as a read does. Whether `probe` is so listed is the
        second answer: its absence, or schemas that differ or pass their bounds, refuse
        nothing. A tool's description and annotations are parsed with the page and
        compared with nothing."""
        epoch = self._tool_epoch
        found = read is None
        offered = False
        cursor: str | None = None
        seen: set[str] = set()
        limits, policy = self._config.limits, self._config.data_policy
        for _ in range(limits.max_pages):
            params = types.PaginatedRequestParams(cursor=cursor)
            reply = await session.send_request(
                types.ClientRequest(types.ListToolsRequest(params=params)),
                types.Result,
            )
            data = reply.model_dump(by_alias=True, exclude_unset=True)
            tools = data.get("tools") if isinstance(data, dict) else None
            if not isinstance(tools, list):
                raise MCPSourceError("schema")
            if len(tools) > limits.max_results:
                raise MCPSourceError("limit")
            # The page and the approved tool are bounded by the data policy; another tool
            # is held only to the wire and count limits, since it is never read further.
            _bounded_members(
                {k: v for k, v in data.items() if k != "tools"}, limits.max_wire_bytes, policy
            )
            for tool in tools:
                if read is not None and isinstance(tool, dict) and tool.get("name") == read.name:
                    _bounded_members(tool, limits.max_wire_bytes, policy)
            result = types.ListToolsResult.model_validate(data)
            for raw, tool in zip(tools, result.tools, strict=True):
                if tool.name in seen:
                    raise MCPSourceError("schema")
                seen.add(tool.name)
                if read is not None and tool.name == read.name:
                    _check_tool_schema(tool, read)
                    found = True
                if probe is not None and tool.name == probe.name:
                    try:
                        _bounded_members(raw, limits.max_wire_bytes, policy)
                        _check_tool_schema(tool, probe)
                        offered = True
                    except MCPSourceError:
                        offered = False
            if len(seen) > limits.max_results:
                raise MCPSourceError("limit")
            cursor = result.nextCursor
            if cursor is None:
                break
            _string(cursor, MAX_CURSOR_BYTES)
        else:
            raise MCPSourceError("limit")
        if not found:
            raise MCPSourceError("unsupported")
        if epoch != self._tool_epoch:
            raise MCPSourceError("schema")
        return epoch, offered

    def _check_tool_dispatch(self) -> None:
        if self._tool_dispatch_epoch != self._tool_epoch:
            raise MCPSourceError("schema")

    async def _tool(
        self,
        session: ClientSession,
        mapping: MCPToolMapping | MCPSearchMapping,
        value: str,
        cursor: tuple[str, str] | None = None,
    ) -> Any:
        """Call the mapped tool with `value` as its argument and, for a search's later
        page, `cursor` as the cursor argument's name and value."""
        # Discovery and the mapped call share one terminal transport result.
        epoch = await self._discover(session, mapping)
        arguments = dict(mapping.fixed_arguments)
        # read() checked an identity; a query is bounded by its grant and by _validate below.
        arguments[mapping.argument_name] = value
        if cursor is not None:
            arguments[cursor[0]] = cursor[1]
        _validate(mapping.input_schema, arguments, 32_768, self._config.data_policy)
        # Methods run one at a time (see the class), so one dispatch window is open at most.
        self._check_state(require_session=True)
        self._tool_dispatch_epoch = epoch
        try:
            # Public SDK RPC path lets independent data bounds precede schema validation.
            result = await session.send_request(
                types.ClientRequest(
                    types.CallToolRequest(
                        params=types.CallToolRequestParams(name=mapping.name, arguments=arguments)
                    )
                ),
                types.CallToolResult,
            )
        finally:
            self._tool_dispatch_epoch = None
        if self._tool_epoch != epoch:
            raise MCPSourceError("schema")
        return _tool_value(result, mapping, self._config.limits, self._config.data_policy)

    def _evidence(self, value: Any, mapping: MCPToolMapping) -> MCPEvidence:
        if mapping.fields is not None:
            try:
                value = mapping.fields.profile.apply(value, FieldCounts())
            except Unappliable:
                raise MCPSourceError("schema") from None
        identity = _string(_path(value, mapping.id_path))
        # A document without a title reads under its id.
        title = _optional(value, mapping.title_path)
        title = identity if title is None else _string(title)
        maximum = self._config.limits.max_content_bytes
        if mapping.text_path:
            text = _path(value, mapping.text_path)
        else:
            try:
                text = render(value, maximum)
            except TooLarge:
                raise MCPSourceError("limit") from None
            except NonFinite:
                # `_tool_value` refuses a non-finite number first; this keeps render's contract.
                raise MCPSourceError("schema") from None
        if not isinstance(text, str):
            raise MCPSourceError("schema")
        if len(text.encode()) > maximum:
            raise MCPSourceError("limit")
        # A document without a citation cites its id.
        uri = _optional(value, mapping.uri_path)
        uri = identity if uri is None else _string(uri)
        try:
            citation = urlsplit(uri)
            if citation.username is not None or citation.password is not None:
                raise MCPSourceError("unsupported")
        except ValueError:
            raise MCPSourceError("schema") from None
        revision = _optional(value, mapping.revision_path)
        if revision is not None:
            revision = _string(revision)
        return MCPEvidence(resource_id=identity, uri=uri, title=title, text=text, revision=revision)

    async def _read_tool(self, session: ClientSession, identity: str) -> MCPEvidence:
        mapping = self._config.read
        assert mapping is not None
        result = await self._tool(session, mapping, identity)
        evidence = self._evidence(_path(result, mapping.document_path), mapping)
        if evidence.resource_id != identity:
            raise MCPSourceError("protocol")
        return evidence

    def _require(self, *, watching: bool) -> None:
        """Refuse a method of the other mode before anything is sent."""
        if self._watching != watching:
            raise MCPSourceError("denied")

    @property
    def notifies(self) -> bool:
        """Whether the server advertised subscriptions and opened the notification
        stream. False once the server refused the stream, and for a server that named
        no session, whose stream the library never opens."""
        transport = self._transport
        return self._subscribe and transport is not None and transport.streaming is True

    @property
    def failure(self) -> ErrorCode | None:
        """The code the session ended with; None while it can still send."""
        try:
            self._check_state(require_session=True)
        except MCPSourceError as error:
            return error.code
        return None

    async def subscribe(self, uri: str) -> bool:
        """Ask the server to notify this session when the resource at `uri` changes.
        False, with the session left open, when the address rule of a read refuses
        `uri`, which sends nothing, or the server answers the request with an error."""
        return await self._subscription(uri, subscribe=True)

    async def unsubscribe(self, uri: str) -> bool:
        """Withdraw a subscription; False as `subscribe` answers it."""
        return await self._subscription(uri, subscribe=False)

    async def _subscription(self, uri: str, *, subscribe: bool) -> bool:
        self._require(watching=True)
        try:
            address = _resource_url(uri)
        except MCPSourceError:
            return False
        request: types.SubscribeRequest | types.UnsubscribeRequest
        if subscribe:
            request = types.SubscribeRequest(params=types.SubscribeRequestParams(uri=address))
        else:
            request = types.UnsubscribeRequest(params=types.UnsubscribeRequestParams(uri=address))

        async def action(session: ClientSession) -> bool:
            try:
                await session.send_request(types.ClientRequest(request), types.EmptyResult)
            except McpError as error:
                # The library's own request timeout is an McpError too, and stays terminal.
                if isinstance(error.__context__, TimeoutError):
                    raise
                return False
            return True

        return await self._execute(action, calls_tool=False)

    async def ping(self) -> None:
        """One keep-alive: the protocol's `ping`, preceded by the access check every
        request has."""
        self._require(watching=True)
        await self._execute(lambda session: session.send_ping(), calls_tool=False)

    async def read(self, identity: str) -> MCPEvidence:
        self._require(watching=False)
        # An identity the worker could never accept back is content it does not serve:
        # refused before any tool or resource request.
        try:
            size = len(identity.encode())
        except UnicodeError:
            raise MCPSourceError("unsupported") from None
        if not identity or _has_control(identity) or size > MAX_METADATA_BYTES:
            raise MCPSourceError("unsupported")

        async def action(session: ClientSession) -> MCPEvidence:
            if self._config.read is not None:
                return await self._read_tool(session, identity)
            if not self._resources:
                raise MCPSourceError("unsupported")
            # Read the wire URI before AnyUrl can normalize its spelling.
            result = await session.send_request(
                types.ClientRequest(
                    types.ReadResourceRequest(
                        params=types.ReadResourceRequestParams(uri=_resource_url(identity))
                    )
                ),
                types.Result,
            )
            text, mime_type = _resource_value(
                result, identity, self._config.limits, self._config.data_policy
            )
            return MCPEvidence(
                resource_id=identity, uri=identity, title=identity, text=text, mime_type=mime_type
            )

        evidence = await self._execute(action, calls_tool=self._config.read is not None)
        self._read_completed = True
        return evidence

    async def _listing(
        self,
        action: Callable[[ClientSession], Awaitable[MCPListing]],
        cursor: str | None,
        *,
        calls_tool: bool,
    ) -> MCPListing:
        self._require(watching=False)
        # A cursor the worker could never have answered is refused before any request.
        if cursor is not None:
            try:
                size = len(cursor.encode())
            except UnicodeError:
                raise MCPSourceError("unsupported") from None
            if not cursor or has_cc_control(cursor) or size > MAX_CURSOR_BYTES:
                raise MCPSourceError("unsupported")
        page = await self._execute(action, calls_tool=calls_tool)
        self._read_completed = True
        return page

    async def list_resources(self, cursor: str | None = None) -> MCPListing:
        """One page of the resources the account sees, by the protocol's own listing.
        An id is the URI exactly as the wire spelled it."""
        limits, policy = self._config.limits, self._config.data_policy

        async def action(session: ClientSession) -> MCPListing:
            if not self._resources:
                raise MCPSourceError("unsupported")
            # Read as a raw result, before AnyUrl can normalize a URI's spelling.
            reply = await session.send_request(
                types.ClientRequest(
                    types.ListResourcesRequest(params=types.PaginatedRequestParams(cursor=cursor))
                ),
                types.Result,
            )
            data = reply.model_dump(by_alias=True, exclude_unset=True)
            resources = data.get("resources")
            if not isinstance(resources, list):
                raise MCPSourceError("schema")
            if len(resources) > limits.max_results:
                raise MCPSourceError("limit")
            # Of a row only its URI, title and name are read, each held to its own bound;
            # the rest of the page is bounded by the data policy.
            _bounded_members(
                {k: v for k, v in data.items() if k != "resources"}, limits.max_wire_bytes, policy
            )
            rows: list[tuple[Any, Any]] = []
            for row in resources:
                uri = row.get("uri") if isinstance(row, dict) else None
                if not isinstance(uri, str):
                    continue
                try:
                    # A read of a URI this refuses would be refused, so the row is left out.
                    _resource_url(uri)
                except MCPSourceError:
                    continue
                rows.append((uri, row.get("title") or row.get("name")))
            return _page(rows, _next_cursor(data.get("nextCursor"), cursor), len(resources))

        return await self._listing(action, cursor, calls_tool=False)

    async def search(self, query: str, cursor: str | None = None) -> MCPListing:
        """One page of the mapped search tool's results for `query`. A mapping without a
        cursor cannot show that a page is the last, so its pages are never complete."""
        mapping = self._config.search

        async def action(session: ClientSession) -> MCPListing:
            if mapping is None:
                raise MCPSourceError("unsupported")
            sent = None
            if cursor is not None:
                # Only a mapping that reads a cursor back can be sent one.
                if mapping.cursor_argument is None:
                    raise MCPSourceError("unsupported")
                sent = (mapping.cursor_argument, cursor)
            value = await self._tool(session, mapping, query, sent)
            found = _path(value, mapping.items_path)
            if not isinstance(found, list):
                raise MCPSourceError("schema")
            if len(found) > self._config.limits.max_results:
                raise MCPSourceError("limit")
            # A search row is not read through the read mapping's field profile: under
            # one, a row answers its id alone, as its title too.
            read = self._config.read
            titled = read is None or read.fields is None
            rows: list[tuple[Any, Any]] = []
            for item in found:
                try:
                    identity = _path(item, mapping.id_path)
                except MCPSourceError:
                    continue
                try:
                    title = _optional(item, mapping.title_path) if titled else None
                except MCPSourceError:
                    title = None
                rows.append((identity, title))
            if mapping.next_cursor_path is None:
                return _page(rows, None, len(found), paged=False)
            next_cursor = _next_cursor(_optional(value, mapping.next_cursor_path), cursor)
            return _page(rows, next_cursor, len(found))

        return await self._listing(action, cursor, calls_tool=True)

    async def capabilities(self) -> CapabilityReport:
        """What the server advertised when the session opened and what the profile maps.
        A mapped read tool, or a mapped search tool on a server that advertises tools,
        also runs the tool discovery a read runs; nothing else is sent: no listing, no
        read, no tool call and no subscription. A mapped read tool that is absent or
        changed fails the call, as it fails a read."""
        self._require(watching=False)
        config = self._config
        # A server that advertises no tools refuses a request for its tool list, which
        # would fail the call: a search mapping alone asks for none there, and reads as
        # a search tool that is not listed.
        discovers = config.read is not None or (config.search is not None and self._tools)

        async def action(session: ClientSession) -> bool:
            if not discovers:
                return False
            _, searches = await self._tool_listing(session, config.read, config.search)
            return searches

        searches = await self._execute(action, calls_tool=discovers)
        self._read_completed = True
        # A mapped read takes an id that is no resource address, so such a profile neither
        # lists nor subscribes, whatever the server advertises.
        listing = self._resources and config.read is None

        def word(offered: bool) -> Offered:
            return "supported" if offered else "unsupported"

        return CapabilityReport(
            listing=word(listing),
            search=word(searches),
            revisions=word(config.read is not None and config.read.revision_path is not None),
            subscriptions=word(listing and self._subscribe),
            list_changes=word(listing and self._list_changed),
            complete_enumeration="unknown" if listing else "unsupported",
        )
