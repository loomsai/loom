"""A read's continuation (`read_envelope.NextCall`) as the connection that asked can
call it.

HTTP names the op: `{op, arguments}`. MCP names a tool, resolved from the registry and
never taken from the call: the op's own tool when the listing carries it, else
`loom_op` with the op inside when `loom_op` routes it there. A continuation the
connection cannot reach (an unknown op, a write on a read-only connection, an op whose
tool the listing does not carry and `loom_op` does not route, as for an op hidden from
MCP) renders as nothing: the reply drops its `next` and the cut keeps its counts.

`render_nexts` renders every continuation of a reply at the places its op's output model
declares (`continuation_places`), through its models and typed dicts. An MCP
`tools/call` renders its result for the listing of its connection's URL selectors
(`mcp_listing`); HTTP serves a continuation as it dumps, `{op, arguments}`.
"""

from __future__ import annotations

import functools
import typing
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel
from typing_extensions import get_type_hints, is_typeddict

from server.core.read_envelope import NextCall
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import mcp_op
from server.transport.mcp_op import LOOM_OP_TOOL_NAME
from server.transport.mcp_tools import listed_tool_names

# Where an answer holds its continuations, as a tree of its keys: a key whose tree is
# empty holds a dumped `NextCall` or a list of them, and any other leads to the keys below
# it. A list on the way is read item by item.
Places = Mapping[str, "Places"]

# A section whose answer is another op's, by the op; its places replace those the output
# model gives it: `loom_search`'s knowledge section is a `knowledge.search` answer
# (`fanout._filtered_knowledge`).
_SECTIONS: Mapping[str, Mapping[str, str]] = {"search.query": {"knowledge": "knowledge.search"}}


@dataclass(frozen=True)
class Listing:
    """What a connection can call."""

    transport: Literal["http", "mcp"]
    # The tool names this connection lists; empty on HTTP.
    tools: frozenset[str]
    # Whether `loom_op` routes write ops here (`mcp_op.routes_writes`).
    writes: bool


def mcp_listing(toolset: str | None, schema_profile: str | None) -> Listing:
    """What an MCP connection on these URL selectors can call: the tools its `tools/list`
    shows. Not cached: the listing also follows the request's repository header
    (`mcp_tools.listing_plane`) and the settings."""
    return Listing(
        transport="mcp",
        tools=frozenset(listed_tool_names(toolset, schema_profile)),
        writes=mcp_op.routes_writes(toolset),
    )


def render_next(call: NextCall, listing: Listing) -> dict[str, Any] | None:
    """`call` as `listing` calls it, or None when the connection cannot reach it."""
    op = OPERATIONS_BY_NAME.get(call.op)
    if op is None:
        return None
    if listing.transport == "http":
        return {"op": call.op, "arguments": call.arguments}
    if op.mcp_tool_name in listing.tools:
        # A tool the listing carries is callable, a hidden op's included: the assistant
        # toolset lists `memory.search`.
        return {"tool": op.mcp_tool_name, "arguments": call.arguments}
    if mcp_op.callable_on_listing(op, listing.tools, writes=listing.writes):
        return {
            "tool": LOOM_OP_TOOL_NAME,
            "arguments": {"op": call.op, "arguments": call.arguments},
        }
    return None


@functools.cache
def continuation_places(op_name: str) -> Places:
    """Where an answer of `op_name` holds its continuations: each field its output model
    types as a `NextCall`, at any depth of its models and typed dicts (a `loom_search`
    memory hit's `quote`), and each `_SECTIONS` entry, which stands for the whole section.
    Nothing else of the answer is read, so JSON a caller wrote (a task's brief, a run's
    metadata) is served as written, whatever keys it holds."""
    model = getattr(OPERATIONS_BY_NAME.get(op_name), "output_model", None)
    places = (
        _model_places(model, frozenset())
        if isinstance(model, type) and issubclass(model, BaseModel)
        else {}
    )
    for key, inner in _SECTIONS.get(op_name, {}).items():
        # The section's places are its op's. An empty tree marks a continuation, so a
        # section holding none is no place.
        if inner_places := continuation_places(inner):
            places[key] = inner_places
        else:
            places.pop(key, None)
    return places


def _model_places(model: type, seen: frozenset[type]) -> dict[str, Places]:
    """The continuation places of a dumped `model`, a model or a typed dict, by its
    fields' serialized names. A model already on the way (`seen`) is not read again, so a
    recursive model ends."""
    seen = seen | {model}
    places: dict[str, Places] = {}
    for name, annotation in _fields(model):
        held = _models_in(annotation)
        below: dict[str, Places] = {}
        if NextCall not in held:
            for inner in held - seen:
                below.update(_model_places(inner, seen))
            if not below:
                continue
        places[name] = below
    return places


def _fields(model: type) -> list[tuple[str, Any]]:
    """Each field of a model or a typed dict: its serialized name and its annotation."""
    if is_typeddict(model):
        return list(get_type_hints(model, include_extras=True).items())
    return [
        (field.serialization_alias or field.alias or name, field.annotation)
        for name, field in model.model_fields.items()  # type: ignore[attr-defined]
    ]


def _models_in(annotation: Any) -> set[type]:
    """The models and typed dicts a value of `annotation` is, or holds as the items of a
    list, through any union or annotation, so a `list[NextCall]` field is a continuation
    place whose items `render_nexts` renders one by one. A mapping's values are not read:
    its keys are no fields."""
    if isinstance(annotation, type) and (
        issubclass(annotation, BaseModel) or is_typeddict(annotation)
    ):
        return {annotation}
    if typing.get_origin(annotation) in (dict, Mapping):
        return set()
    return set().union(*map(_models_in, typing.get_args(annotation)))


def render_nexts(payload: Any, places: Places, listing: Callable[[], Listing]) -> Any:
    """`payload` with the continuation at each of its `places` rendered for the
    connection's listing (`render_next`). One the listing cannot reach is left out, and
    the cut that held it keeps its counts.

    `listing` is asked once, at the first continuation, so a payload holding none costs
    no listing and is returned as it is. Only the dicts and lists on the way to a
    continuation are copied: the answer the payload was made from keeps its own, and the
    rest is shared with it."""
    resolved: Listing | None = None

    def rendered(item: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal resolved
        if not isinstance(op := item.get("op"), str):
            return item  # not a dumped call: served as it is
        if resolved is None:
            resolved = listing()
        call = NextCall.model_construct(op=op, arguments=item.get("arguments") or {})
        return render_next(call, resolved)

    def walk(value: Any, at: Places) -> Any:
        """`value` rendered at `at`; an empty `at` marks a continuation. A rendered
        continuation the listing cannot reach comes back as None and is left out of its
        list or its dict. A value that is no dict or list (absent, or null where a cut
        answer nulled it) comes back as it is."""
        if isinstance(value, list):
            items: list[Any] | None = None
            for i, item in enumerate(value):
                new = walk(item, at)
                if items is None and new is not item:
                    items = value[:i]
                if items is not None and (new is not None or item is None):
                    items.append(new)
            return value if items is None else items
        if not isinstance(value, dict):
            return value
        if not at:
            return rendered(value)
        out: dict[str, Any] | None = None
        for key, below in at.items():
            if (new := walk(item := value.get(key), below)) is item:
                continue
            out = out if out is not None else dict(value)
            if new is None:
                del out[key]
            else:
                out[key] = new
        return value if out is None else out

    return walk(payload, places) if places else payload
