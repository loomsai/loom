"""The complexity budget of a read mapping: the bounds a version 2 mapping is held to
before its model is built, so what a spec makes the worker do stays declared and small.

`check` applies the rules in a fixed order and raises `MappingRefused` at the first
breach. Its message names the rule and the key path, never a value: a spec is operator
input and may hold a token pasted by mistake. A version 1 mapping is held only to the
size rule, to keys written once and to the keys version 1 has (`version`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from typing import Any, Final, Literal

from . import jsonpath, link_pattern
from ._syntax import key_path, loads_once, walk

# not settings: the complexity budget is the mapping format's contract
MAX_SPEC_BYTES: Final = 65_536
MAX_FOLLOW_UPS: Final = 16
MAX_LISTING_LEVELS: Final = 3

Rule = Literal[
    "size",
    "version",
    "expressions",
    "read_only",
    "pinned_tools",
    "follow_up_count",
    "follow_up_hops",
    "listing_levels",
]

# The placeholders of version 1.
_V1_PLACEHOLDERS: Final = frozenset({"document_id", "cursor", "since", "scope"})
# The path keys that read a list of strings, through `[*]` or not; every other path
# reads one value and holds no `[*]`.
_MANY_VALUED: Final = frozenset(
    {"tags_path", "access_emails_path", "access_groups_path", "access_domains_path"}
)
# The calls a follow-up's `$from` may name: a follow-up is one hop from them.
_ONE_HOP: Final = frozenset({"fetch", "listing"})
_TEMPLATE_MARKS: Final = ("{{", "${", "#{", "<%")
# A parameter schema: an object of at most 16 typed properties, and nothing that
# evaluates (`pattern`, `$ref` and every other keyword).
_PARAMETER_KEYS: Final = frozenset({"type", "properties", "required", "additionalProperties"})
_PROPERTY_KEYS: Final = {
    "string": frozenset({"type", "description", "maxLength", "enum"}),
    "integer": frozenset({"type", "description", "minimum", "maximum"}),
    "number": frozenset({"type", "description", "minimum", "maximum"}),
    "boolean": frozenset({"type", "description"}),
}
_MAX_PROPERTIES: Final = 16
_MAX_STRING: Final = 4096
_MAX_ENUM: Final = 64
# A result schema's keywords: shapes and bounds, nothing that evaluates.
_RESULT_KEYS: Final = frozenset(
    {
        "type",
        "description",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "enum",
        "minimum",
        "maximum",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
    }
)
# GraphQL text the scan drops first: block strings, strings and comments. A comment ends
# at a line feed or a carriage return, as GraphQL's lexer ends it.
_GRAPHQL_INERT: Final = re.compile(r'"""(?:\\"""|[\s\S])*?"""|"(?:[^"\\\n]|\\.)*"|#[^\r\n]*')
_GRAPHQL_TOKEN: Final = re.compile(r"[{}]|[_A-Za-z][_0-9A-Za-z]*")


class MappingRefused(ValueError):
    """A mapping over the complexity budget: `rule` is the rule it breaks and `where`
    the key path of the breach, never a value."""

    def __init__(self, rule: Rule, where: str) -> None:
        super().__init__(f"mapping refused by the {rule} rule at {where}")
        self.rule, self.where = rule, where


class NestedTooDeep(ValueError):
    """A mapping nested deeper than the budget's rules read."""

    def __init__(self) -> None:
        super().__init__("a mapping nests too deep")


def _at(document: Any, *keys: str) -> Any:
    """The value at `keys`, or None where the document holds no object."""
    for key in keys:
        document = document.get(key) if isinstance(document, dict) else None
    return document


def _items(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _calls(document: dict[str, Any]) -> Iterator[tuple[str, str, dict[str, Any]]]:
    """Every call the mapping declares, as (key path, kind, call): kind is `fetch`,
    `listing`, `level`, `follow_up` or `live_op`. A fetch or listing call is the object
    itself, its tool keys beside its other keys, or its `http` member."""
    for name, kind in (("fetch", "fetch"), ("list", "listing")):
        owner = _at(document, name)
        if isinstance(owner, dict):
            http = owner.get("http")
            yield (f"{name}.http", kind, http) if isinstance(http, dict) else (name, kind, owner)
    for kind, where, entries in (
        ("level", "list.levels", _at(document, "list", "levels")),
        ("follow_up", "fetch.follow_ups", _at(document, "fetch", "follow_ups")),
        ("live_op", "live_ops", _at(document, "live_ops")),
    ):
        for n, entry in enumerate(_items(entries)):
            call = _at(entry, "call")
            if isinstance(call, dict):
                yield f"{where}[{n}].call", kind, call


def _templates(call: dict[str, Any], where: str) -> Iterator[tuple[str, Any]]:
    """The template members of a call: a tool's arguments, an HTTP call's path, query,
    headers and body."""
    for key in ("arguments", "path", "query", "headers", "body"):
        if key in call and (key == "arguments" or "tool" not in call):
            yield f"{where}.{key}", call[key]


def sent_values(document: dict[str, Any]) -> Iterator[tuple[str, str, Any]]:
    """Every value inside a call's template members, which the call sends upstream, as
    (key path, the call's kind, value)."""
    for where, kind, call in _calls(document):
        for key, template in _templates(call, where):
            for inner, value in walk(template, key):
                yield inner, kind, value


def param_values(document: dict[str, Any]) -> Iterator[tuple[str, Any]]:
    """Every value the file writes for a live operation's `$param` placeholders, as (key
    path, value): its `golden` parameters and each parameter's `enum`. Neither is a
    template, so no budget rule reads them."""
    for n, op in enumerate(_items(_at(document, "live_ops"))):
        if isinstance(op, dict) and "golden" in op:
            yield from walk(op["golden"], f"live_ops[{n}].golden")
        properties = _at(op, "parameters", "properties")
        if isinstance(properties, dict):
            for name, prop in properties.items():
                if isinstance(prop, dict) and "enum" in prop:
                    at = key_path(f"live_ops[{n}].parameters.properties", name)
                    yield from walk(prop["enum"], f"{at}.enum")


def _paths(document: dict[str, Any]) -> Iterator[tuple[str, Any]]:
    """Every path key of the mapping's own objects, with its value: a key that ends in
    `_path`, and a tombstone's `path`. Call templates are not walked: an argument may
    have any name."""
    owners: list[tuple[str, Any]] = [
        ("fetch", _at(document, "fetch")),
        ("list", _at(document, "list")),
    ]
    owners += [("list.pagination", _at(document, "list", "pagination"))]
    for n, level in enumerate(_items(_at(document, "list", "levels"))):
        owners += [
            (f"list.levels[{n}]", level),
            (f"list.levels[{n}].pagination", _at(level, "pagination")),
        ]
    owners += [(f"live_ops[{n}]", op) for n, op in enumerate(_items(_at(document, "live_ops")))]
    for where, owner in owners:
        if isinstance(owner, dict):
            for key, value in owner.items():
                if key.endswith("_path"):
                    yield key_path(where, key), value
            tombstone = owner.get("tombstone")
            if isinstance(tombstone, dict) and "path" in tombstone:
                yield f"{where}.tombstone.path", tombstone["path"]


def _version(document: dict[str, Any], v2_keys: Iterable[str]) -> None:
    """A version 1 mapping holds no key version 2 added, no JSON path and no placeholder
    of version 2, so a build that reads version 1 alone reads it the same."""
    if document.get("version") != 1:
        return
    for dotted in v2_keys:
        *parents, key = dotted.split(".")
        owner = _at(document, *parents)
        if isinstance(owner, dict) and key in owner:
            raise MappingRefused("version", dotted)
    for where, value in _paths(document):
        if isinstance(value, str):
            raise MappingRefused("version", where)
    for where, _kind, value in sent_values(document):
        name = value.get("$value") if isinstance(value, dict) else None
        if isinstance(name, str) and name not in _V1_PLACEHOLDERS:
            raise MappingRefused("version", where)


def _is_path(value: Any) -> bool:
    try:
        return isinstance(value, str) and jsonpath.parse(value) is not None
    except ValueError:
        return False


def _placeholder(value: dict[str, Any], kind: str) -> bool:
    """Whether a template object that holds a `$` key is a placeholder the call may
    name: `$value` outside a live operation, `$from` in a follow-up, `$param` in a live
    operation, each alone and well formed."""
    if len(value) != 1:
        return False
    ((key, inner),) = value.items()
    if key == "$value":
        return kind != "live_op" and isinstance(inner, str)
    if key == "$param":
        return kind == "live_op" and isinstance(inner, str)
    return (
        key == "$from"
        and kind == "follow_up"
        and isinstance(inner, dict)
        and set(inner) == {"call", "path"}
        and isinstance(inner["call"], str)
        and _is_path(inner["path"])
    )


def is_number(value: Any) -> bool:
    """A JSON number: an int or a float, and no bool."""
    return isinstance(value, int | float) and not isinstance(value, bool)


def _property_breach(prop: Any) -> bool:
    """Whether one parameter leaves the subset: a string with `maxLength` and at most
    64 `enum` strings, an integer or number with `minimum` and `maximum`, or a boolean."""
    kind = prop.get("type") if isinstance(prop, dict) else None
    allowed = _PROPERTY_KEYS.get(kind) if isinstance(kind, str) else None
    if allowed is None or not prop.keys() <= allowed:
        return True
    if kind == "string":
        bound, enum = prop.get("maxLength"), prop.get("enum", [])
        return not (
            isinstance(bound, int)
            and 0 < bound <= _MAX_STRING
            and isinstance(enum, list)
            and len(enum) <= _MAX_ENUM
            and all(isinstance(one, str) for one in enum)
        )
    if kind in ("integer", "number"):
        return not (is_number(prop.get("minimum")) and is_number(prop.get("maximum")))
    return False


def _schema_breach(schema: Any) -> bool:
    """Whether a parameter schema leaves the subset: an object that admits no other
    property, with at most 16 properties, each as `_property_breach` admits."""
    if not isinstance(schema, dict) or not schema.keys() <= _PARAMETER_KEYS:
        return True
    properties, required = schema.get("properties", {}), schema.get("required", [])
    return (
        schema.get("type") != "object"
        or schema.get("additionalProperties") is not False
        or not isinstance(properties, dict)
        or len(properties) > _MAX_PROPERTIES
        or not isinstance(required, list)
        or not all(isinstance(name, str) and name in properties for name in required)
        or any(map(_property_breach, properties.values()))
    )


def _result_breach(schema: Any) -> bool:
    """Whether a result schema holds a keyword outside shapes and bounds, at any depth."""
    if not isinstance(schema, dict) or not schema.keys() <= _RESULT_KEYS:
        return True
    properties, items = schema.get("properties", {}), schema.get("items")
    return (
        not isinstance(schema.get("additionalProperties", False), bool)
        or not isinstance(properties, dict)
        or any(map(_result_breach, properties.values()))
        or (items is not None and _result_breach(items))
    )


def _expressions(document: dict[str, Any]) -> None:
    """No expression anywhere: each path is a JSON path of the subset, with `[*]` only
    where a list of strings is read, a template holds no template syntax and only the
    placeholders its call may name, a link template or pattern holds one `{id}` as its
    rules say, and a schema stays in its subset."""
    for where, value in _paths(document):
        if isinstance(value, str):
            try:
                segments = jsonpath.parse(value)
            except ValueError:
                raise MappingRefused("expressions", where) from None
            if jsonpath.Star in segments and where.rpartition(".")[2] not in _MANY_VALUED:
                raise MappingRefused("expressions", where)
    for where, kind, value in sent_values(document):
        if isinstance(value, str) and any(mark in value for mark in _TEMPLATE_MARKS):
            raise MappingRefused("expressions", where)
        if isinstance(value, dict) and any(k.startswith("$") for k in value):
            if not _placeholder(value, kind):
                raise MappingRefused("expressions", where)
    template = _at(document, "fetch", "link_template")
    if isinstance(template, str) and template.count("{id}") != 1:
        raise MappingRefused("expressions", "fetch.link_template")
    pattern = _at(document, "link_pattern")
    if isinstance(pattern, str) and link_pattern.check(pattern) is not None:
        raise MappingRefused("expressions", "link_pattern")
    for n, op in enumerate(_items(_at(document, "live_ops"))):
        if isinstance(op, dict):
            if "parameters" in op and _schema_breach(op["parameters"]):
                raise MappingRefused("expressions", f"live_ops[{n}].parameters")
            if op.get("result_schema") is not None and _result_breach(op["result_schema"]):
                raise MappingRefused("expressions", f"live_ops[{n}].result_schema")


def _operations(text: str) -> Iterator[str]:
    """The keyword of each operation a GraphQL document defines at its top level: the
    first word of the document, and each word that follows a brace closing to depth 0.
    Strings and comments are dropped first."""
    depth, opens = 0, True
    for token in _GRAPHQL_TOKEN.findall(_GRAPHQL_INERT.sub(" ", text)):
        if token == "{":
            depth, opens = depth + 1, False
        elif token == "}":
            depth = max(depth - 1, 0)
            opens = depth == 0
        elif opens:
            opens = False
            yield token


def _read_only(document: dict[str, Any]) -> None:
    """Every HTTP call reads: a POST is marked a read, and a GraphQL body holds only
    queries."""
    for where, _kind, call in _calls(document):
        if "path" not in call or "tool" in call:
            continue
        if call.get("method") == "POST" and call.get("read_post") is not True:
            raise MappingRefused("read_only", f"{where}.method")
        body = call.get("body")
        query = body.get("query") if isinstance(body, dict) else None
        if call.get("graphql") is True and not isinstance(query, str):
            raise MappingRefused("read_only", f"{where}.body")
        if isinstance(query, str) and set(_operations(query)) & {"mutation", "subscription"}:
            raise MappingRefused("read_only", f"{where}.body.query")


def _pinned(document: dict[str, Any]) -> None:
    """Every tool is pinned by its definition's digest."""
    for where, _kind, call in _calls(document):
        if "tool" in call and not call.get("definition_sha256"):
            raise MappingRefused("pinned_tools", f"{where}.definition_sha256")


def _follow_ups(document: dict[str, Any]) -> None:
    """At most MAX_FOLLOW_UPS follow-ups, each one hop from the fetch or the listing."""
    follow_ups = _items(_at(document, "fetch", "follow_ups"))
    if len(follow_ups) > MAX_FOLLOW_UPS:
        raise MappingRefused("follow_up_count", "fetch.follow_ups")
    for where, kind, value in sent_values(document):
        source = _at(value, "$from", "call")
        if kind == "follow_up" and isinstance(source, str) and source not in _ONE_HOP:
            raise MappingRefused("follow_up_hops", where)


def _levels(document: dict[str, Any]) -> None:
    """At most MAX_LISTING_LEVELS listing levels: the listing and its `levels`."""
    if 1 + len(_items(_at(document, "list", "levels"))) > MAX_LISTING_LEVELS:
        raise MappingRefused("listing_levels", "list.levels")


def check(raw: bytes, v2_keys: Iterable[str]) -> None:
    """Every budget rule over the parsed document, in this order, before the model:
    `size`, then `version` against `v2_keys`, the keys version 2 added, then for a
    version 2 mapping `expressions`, `read_only`, `pinned_tools`, `follow_up_count`,
    `follow_up_hops` and `listing_levels`. A key written twice is refused right after
    `size`, at its key path (`WrittenTwice`); a document that is no JSON object is then
    left to the model, which refuses it. One nested deeper than the parser or a rule
    reads raises `NestedTooDeep`."""
    if len(raw) > MAX_SPEC_BYTES:
        raise MappingRefused("size", "$")
    try:
        document = loads_once(raw)
        if not isinstance(document, dict):
            return
        _version(document, v2_keys)
        if document.get("version") == 2:
            for rule in (_expressions, _read_only, _pinned, _follow_ups, _levels):
                rule(document)
    except RecursionError:
        raise NestedTooDeep from None
