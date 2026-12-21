"""The complexity budget: each rule refuses a version 2 mapping that breaks it, with a
message that names the rule and the key path and never a value from the file."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
from loom_source_worker._syntax import WrittenTwice
from loom_source_worker.mapping import load
from loom_source_worker.mapping_budget import MAX_SPEC_BYTES, MappingRefused, NestedTooDeep
from test_mapping_v2 import _LIVE_OP, json_fetch, v2

# A value planted in every mapping below: no refusal may echo it.
_CANARY = "cnry-41b9"
_SHA = "0" * 64


def _planted() -> dict[str, Any]:
    raw = v2()
    raw["list"]["arguments"]["data"]["filter"] = _CANARY
    return raw


def _follow_up(name: str, **arguments: Any) -> dict[str, Any]:
    call = {"tool": "fetch-page", "definition_sha256": _SHA, "arguments": arguments}
    return {"name": name, "call": call}


def _graphql(query: str) -> Callable[[dict[str, Any]], None]:
    """A listing that posts the GraphQL document `query`."""

    def apply(raw: dict[str, Any]) -> None:
        listing = raw["list"]
        for key in ("tool", "definition_sha256", "arguments"):
            del listing[key]
        variables = {
            "space": {"$value": "scope"},
            "since": {"$value": "since"},
            "after": {"$value": "cursor"},
            "tag": _CANARY,
        }
        listing["http"] = {
            "method": "POST",
            "path": ["graphql"],
            "body": {"query": query, "variables": variables},
            "read_post": True,
            "graphql": True,
        }

    return apply


def _set(dotted: str, value: Any) -> Callable[[dict[str, Any]], None]:
    def apply(raw: dict[str, Any]) -> None:
        *parents, key = dotted.split(".")
        for parent in parents:
            raw = raw[parent]
        raw[key] = value

    return apply


def _post_without_read(raw: dict[str, Any]) -> None:
    _graphql("query { pages { id } }")(raw)
    raw["list"]["http"].update(read_post=False, graphql=False)


def _pattern_schema(raw: dict[str, Any]) -> None:
    raw["live_ops"] = [
        {
            "name": "search",
            "description": "Pages whose title holds the words.",
            "call": {
                "tool": "query-collection",
                "definition_sha256": _SHA,
                "arguments": {"query": {"$param": "q"}},
            },
            "parameters": {
                "type": "object",
                "properties": {"q": {"type": "string", "maxLength": 64, "pattern": _CANARY}},
                "additionalProperties": False,
            },
            "golden": {"q": _CANARY},
        }
    ]


def _two_hops(raw: dict[str, Any]) -> None:
    from_fetch = {"$from": {"call": "fetch", "path": "$.id"}}
    from_first = {"$from": {"call": "first", "path": "$.id"}}
    raw["fetch"]["follow_ups"] = [
        _follow_up("first", page=from_fetch),
        _follow_up("second", page=from_first),
    ]


def _unpinned(raw: dict[str, Any]) -> None:
    follow_up = _follow_up("comments", page={"$value": "document_id"})
    del follow_up["call"]["definition_sha256"]
    raw["fetch"]["follow_ups"] = [follow_up]


def _version_1(raw: dict[str, Any]) -> None:
    raw["version"] = 1
    for key, value in list(raw["list"].items()):
        if key.endswith("_path"):
            raw["list"][key] = [value.removeprefix("$.")]
    raw["list"]["created_path"] = ["created"]


_LEVEL = {
    "call": {
        "tool": "query-collection",
        "definition_sha256": _SHA,
        "arguments": {"parent": {"$value": "parent"}},
    },
    "items_path": "$.children",
    "id_path": "$.id",
}

# Each case: the change that breaks the rule, the rule, and the key path it names.
_CASES: dict[str, tuple[Callable[[dict[str, Any]], None], str, str]] = {
    "recursion": (_set("list.id_path", "$..id"), "expressions", "list.id_path"),
    "a filter": (_set("list.items_path", "$.items[?(@.open)]"), "expressions", "list.items_path"),
    "a slice": (_set("list.title_path", "$.a[0:2]"), "expressions", "list.title_path"),
    "a star where one value is read": (
        _set("list.id_path", "$.ids[*]"),
        "expressions",
        "list.id_path",
    ),
    "a star in a live operation's result path": (
        _set("live_ops", [{**_LIVE_OP, "result_path": "$.pages[*].title"}]),
        "expressions",
        "live_ops[0].result_path",
    ),
    "a template": (
        _set("fetch.arguments.q", "{{" + _CANARY + "}}"),
        "expressions",
        "fetch.arguments.q",
    ),
    "a pattern in a parameter schema": (_pattern_schema, "expressions", "live_ops[0].parameters"),
    "a POST not marked a read": (_post_without_read, "read_only", "list.http.method"),
    "a mutation": (
        _graphql("mutation { delete(id: 1) { ok } }"),
        "read_only",
        "list.http.body.query",
    ),
    "a subscription": (
        _graphql("subscription { changed { id } }"),
        "read_only",
        "list.http.body.query",
    ),
    "a named mutation after a fragment": (
        _graphql("fragment F on Page { id } mutation Drop { delete(id: 1) { ok } }"),
        "read_only",
        "list.http.body.query",
    ),
    "a mutation after a comment a carriage return ends": (
        _graphql("#\rmutation { delete(id: 1) { ok } }"),
        "read_only",
        "list.http.body.query",
    ),
    "a mutation after a comment a CR LF ends": (
        _graphql("# note\r\nmutation { delete(id: 1) { ok } }"),
        "read_only",
        "list.http.body.query",
    ),
    "an unpinned follow-up tool": (
        _unpinned,
        "pinned_tools",
        "fetch.follow_ups[0].call.definition_sha256",
    ),
    "17 follow-ups": (
        _set("fetch.follow_ups", [_follow_up(f"f{n}") for n in range(17)]),
        "follow_up_count",
        "fetch.follow_ups",
    ),
    "a follow-up of a follow-up": (
        _two_hops,
        "follow_up_hops",
        "fetch.follow_ups[1].call.arguments.page",
    ),
    "four listing levels": (_set("list.levels", [_LEVEL] * 3), "listing_levels", "list.levels"),
    "a version 2 key in version 1": (_version_1, "version", "list.created_path"),
}


@pytest.mark.parametrize("case", sorted(_CASES))
def test_each_rule_refuses_its_breach_and_names_no_value(case: str) -> None:
    """Fails when a mapping that breaks a rule loads, is refused by another rule or at
    another key path, or when the refusal echoes a value of the file."""
    change, rule, where = _CASES[case]
    raw = _planted()
    load(json.dumps(raw).encode())
    change(raw)
    with pytest.raises(MappingRefused) as refused:
        load(json.dumps(raw).encode())
    assert (refused.value.rule, refused.value.where) == (rule, where)
    assert str(refused.value) == f"mapping refused by the {rule} rule at {where}"
    assert _CANARY not in repr(refused.value.args)


def test_a_file_past_the_size_bound_is_refused_in_any_version() -> None:
    """Fails when a file of 66,560 bytes reaches the parser, whatever its version."""
    for version in (1, 2):
        raw = {**_planted(), "version": version}
        text = json.dumps(raw)
        padded = text[:-1] + " " * (66_560 - len(text)) + "}"
        assert len(padded.encode()) == 66_560 > MAX_SPEC_BYTES
        with pytest.raises(MappingRefused) as refused:
            load(padded.encode())
        assert (refused.value.rule, refused.value.where) == ("size", "$")
        assert _CANARY not in str(refused.value)


@pytest.mark.parametrize(
    "query",
    [
        'query { items(filter: "mutation") { id } }',
        "# mutation\nquery { items { id } }",
        "# mutation\rquery { items { id } }",
        '"""mutation { x }""" query Named { items { id } }',
        "{ items { mutation } }",
    ],
)
def test_a_query_that_only_names_a_mutation_is_a_read(query: str) -> None:
    """Fails when the word in a string, a comment, a description or a field name reads
    as an operation."""
    raw = _planted()
    _graphql(query)(raw)
    assert load(json.dumps(raw).encode()).listing is not None


def test_a_star_loads_where_a_list_of_strings_is_read() -> None:
    """Fails when `[*]` is refused in the tags path or an access list's path, which read
    a list of strings."""
    raw = json_fetch(_planted())
    raw["fetch"].update(
        tags_path="$.labels[*].name",
        access_emails_path="$.share[*].email",
        access_groups_path="$.share[*].group",
        access_domains_path="$.domains[*]",
    )
    assert load(json.dumps(raw).encode()).fetch.tags_path == "$.labels[*].name"


def test_the_first_rule_broken_is_the_one_named() -> None:
    raw = _planted()
    _two_hops(raw)
    raw["list"]["id_path"] = "$..id"
    with pytest.raises(MappingRefused) as refused:
        load(json.dumps(raw).encode())
    assert refused.value.rule == "expressions"


def test_a_version_1_mapping_is_held_to_version_1_alone() -> None:
    """Fails when a version 1 mapping is held to a version 2 rule, or holds a JSON path
    or a placeholder version 2 added."""
    raw = _planted()
    _version_1(raw)
    del raw["list"]["created_path"]
    # Template text is plain text in version 1.
    raw["fetch"]["arguments"]["note"] = "{{" + _CANARY + "}}"
    load(json.dumps(raw).encode())
    for dotted, value, where in (
        ("list.id_path", "$.id", "list.id_path"),
        ("fetch.arguments.page", {"$value": "page"}, "fetch.arguments.page"),
    ):
        changed = json.loads(json.dumps(raw))
        _set(dotted, value)(changed)
        with pytest.raises(MappingRefused) as refused:
            load(json.dumps(changed).encode())
        assert (refused.value.rule, refused.value.where) == ("version", where)


@pytest.mark.parametrize("version", [1, 2])
def test_a_key_written_twice_is_refused_at_its_key_path(version: int) -> None:
    """Fails when a mapping that writes a key twice loads, in either version, or when
    the refusal does not name the key's path or echoes a value of the file."""
    raw = _planted()
    if version == 1:
        _version_1(raw)
        del raw["list"]["created_path"]
    text = json.dumps(raw)
    load(text.encode())
    filtered = f'"filter": "{_CANARY}"'
    for twice, where in (
        (f'{{"version": {version}, ' + text[1:], "version"),
        (text.replace(filtered, f'"filter": 1, {filtered}'), "list.arguments.data.filter"),
        ('{"x": [{"a": 1}, {"b": 2, "b": "' + _CANARY + '"}]}', "x[1].b"),
    ):
        with pytest.raises(WrittenTwice) as refused:
            load(twice.encode())
        assert refused.value.where == where
        assert str(refused.value) == f"a key written twice at {where}"
        assert _CANARY not in str(refused.value)


def test_a_deep_file_is_refused() -> None:
    """Fails when a mapping nested deeper than the parser reads is admitted or refused
    by a budget rule, or when one that writes a key twice after a value nested deeper
    than the walk naming the key reads is refused otherwise than as nested too deep."""
    deep = "[" * 20_000 + "]" * 20_000
    with pytest.raises(ValueError) as refused:
        load(f'{{"version": 2, "x": {deep}}}'.encode())
    assert not isinstance(refused.value, MappingRefused)
    deep = "[" * 2_000 + "]" * 2_000
    twice = f'{{"version": 2, "x": {deep}, "y": {{"a": 1, "a": 1}}}}'
    with pytest.raises(NestedTooDeep) as too_deep:
        load(twice.encode())
    assert str(too_deep.value) == "a mapping nests too deep"
