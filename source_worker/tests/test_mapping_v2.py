"""Mapping version 2: each key it adds loads, each bound refuses one past its limit, and
its digest is the same for every spelling of one mapping."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from loom_source_worker.mapping import V2_DEFAULTS, Mapping, _drop_default, digest, load
from loom_source_worker.mapping_budget import MappingRefused

_EXAMPLE = Path(__file__).parent / "fixtures" / "mapped" / "example" / "mapping.json"
_FETCH_SHA = "d5f14277945babd5d66d2a2fec17a556dc9c6fec7b81a81ed677eb1cf44cb3fe"
_LIST_SHA = "8c6ac6beda13dd62a605d2d2efd2d325f4cf6456a9b008f18bdbf27b381a85b7"


def v2() -> dict[str, Any]:
    """The example mapping as version 2: its listing reads through JSON paths."""
    raw: dict[str, Any] = json.loads(_EXAMPLE.read_text())
    raw["version"] = 2
    listing = raw["list"]
    for key in ("id_path", "revision_path", "modified_path", "title_path", "link_path"):
        listing[key] = "$." + listing[key][0]
    listing["items_path"] = "$.results"
    listing["next_cursor_path"] = "$.next_cursor"
    return raw


def json_fetch(raw: dict[str, Any]) -> dict[str, Any]:
    """`raw` with a fetch that reads a JSON result, which a path may read."""
    fetch = raw["fetch"]
    for key in ("text_frame", "title_regex"):
        del fetch[key]
    fetch.update(result="json_text", id_path="$.id", text_path="$.body", title_path="$.title")
    return raw


def _load(raw: dict[str, Any]) -> Mapping:
    return load(json.dumps(raw).encode())


def _tool(sha: str, **arguments: Any) -> dict[str, Any]:
    return {"tool": "fetch-page", "definition_sha256": sha, "arguments": arguments}


_FOLLOW_UP = {
    "name": "comments",
    "call": _tool(_FETCH_SHA, page={"$value": "document_id"}),
    "result": "json_text",
}
_LIVE_OP = {
    "name": "search",
    "description": "Pages whose title holds the words.",
    "call": {
        "tool": "query-collection",
        "definition_sha256": _LIST_SHA,
        "arguments": {"query": {"$param": "q"}},
    },
    "parameters": {
        "type": "object",
        "properties": {"q": {"type": "string", "maxLength": 200}},
        "required": ["q"],
        "additionalProperties": False,
    },
    "golden": {"q": "runbook"},
}
_MATCHER = {"is_error": True, "text_prefix": "Locked:"}
# A value for each key version 2 adds, other than its default.
_VALUES: dict[str, Any] = {
    "fetch.modified_path": "$.edited",
    "fetch.created_path": "$.created",
    "fetch.author_path": "$.owner.name",
    "fetch.date_format": "epoch_ms",
    "fetch.media_type": "text/markdown",
    "fetch.follow_ups": [_FOLLOW_UP],
    "fetch.tombstone": {"path": "$.archived", "equals": [True]},
    "list.created_path": "$.created",
    "list.author_path": "$.owner.name",
    "list.date_format": "epoch_s",
    "list.pagination": {"style": "cursor", "page_size": 50},
    "list.levels": [
        {
            "call": _tool(_LIST_SHA, parent={"$value": "parent"}),
            "items_path": "$.children",
            "id_path": "$.id",
        }
    ],
    "list.tombstone": {"path": "$.state", "equals": ["archived"]},
    "list.expired_cursor": {"is_error": True, "text_prefix": "Cursor expired"},
    "list.lag_s": 0,
    "error_states": [{"matcher": _MATCHER, "state": "rate_limited"}],
    "link_pattern": "https://docs.example.test/{id}",
    "live_ops": [_LIVE_OP],
    "pacing": {"requests_per_second": 2.5, "concurrency": 2},
    "conformance": {"words": ["listing"]},
    "fields": {"keep": ["body", "id", "title"], "redact": {"title": "mask"}},
}
_HTTP_FETCH = {"path": ["pages", {"$value": "document_id"}], "headers": {"accept": "text/plain"}}
_HTTP_LIST = {
    "path": ["collections", {"$value": "scope"}, "pages"],
    "query": {"since": {"$value": "since"}, "cursor": {"$value": "cursor"}},
}


def _set(raw: dict[str, Any], dotted: str, value: Any) -> dict[str, Any]:
    *parents, key = dotted.split(".")
    node = raw
    for parent in parents:
        node = node[parent]
    node[key] = value
    return raw


def _with_http(raw: dict[str, Any], owner: str, http: dict[str, Any]) -> dict[str, Any]:
    for key in ("tool", "definition_sha256", "arguments"):
        del raw[owner][key]
    raw[owner]["http"] = http
    return raw


def test_the_values_name_every_key_version_2_adds() -> None:
    assert {*_VALUES, "fetch.http", "list.http"} == set(V2_DEFAULTS)


@pytest.mark.parametrize("dotted", sorted(_VALUES))
def test_each_version_2_key_loads(dotted: str) -> None:
    """Fails when a key version 2 adds is refused under version 2, or loads without
    changing the digest."""
    plain = json_fetch(v2())
    mapping = _load(_set(copy.deepcopy(plain), dotted, _VALUES[dotted]))
    assert digest(mapping) != digest(_load(plain))


@pytest.mark.parametrize(("owner", "http"), [("fetch", _HTTP_FETCH), ("list", _HTTP_LIST)])
def test_a_call_may_be_an_http_request(owner: str, http: dict[str, Any]) -> None:
    mapping = _load(_with_http(v2(), owner, http))
    call = mapping.fetch if owner == "fetch" else mapping.listing
    assert call is not None and call.tool is None and call.http is not None


@pytest.mark.parametrize("dotted", sorted(_VALUES))
def test_a_version_2_key_is_refused_under_version_1(dotted: str) -> None:
    raw = json_fetch(json.loads(_EXAMPLE.read_text()))
    raw["fetch"].update(id_path=["id"], text_path=["body"], title_path=["title"])
    _load(raw)
    with pytest.raises(MappingRefused) as refused:
        _load(_set(raw, dotted, _VALUES[dotted]))
    assert (refused.value.rule, refused.value.where) == ("version", dotted)


def test_a_version_1_call_names_its_arguments() -> None:
    """Fails when a version 1 listing without `arguments` loads, which a build that
    reads version 1 alone refuses, or when it is refused with them or under version 2,
    where they default to none."""
    raw = json.loads(_EXAMPLE.read_text())
    listing = raw["list"]
    del listing["next_cursor_path"]
    listing.update(arguments={}, changed_since=False)
    _load(raw)
    del listing["arguments"]
    with pytest.raises(ValueError, match="a version 1 call names its arguments"):
        _load(raw)
    mapping = _load({**raw, "version": 2})
    assert mapping.listing is not None and mapping.listing.arguments == {}


def test_a_live_operation_reads_a_text_result_with_no_path() -> None:
    text = {**_LIVE_OP, "result": "text"}
    assert _load(_set(v2(), "live_ops", [text])).live_ops[0].result == "text"
    with pytest.raises(ValueError, match="a text result has no paths"):
        _load(_set(v2(), "live_ops", [{**text, "result_path": "$.count"}]))


def test_an_error_state_names_a_state_a_person_clears() -> None:
    for state in ("blocked", "paused"):
        raw = _set(v2(), "error_states", [{"matcher": _MATCHER, "state": state}])
        with pytest.raises(ValueError):
            _load(raw)
    action = "Ask an upstream admin to enable the API for this workspace.".ljust(200, ".")
    disabled = {"matcher": _MATCHER, "state": "upstream_disabled", "action": action}
    assert _load(_set(v2(), "error_states", [disabled])).error_states[0].action == action
    # An action belongs to `upstream_disabled` alone.
    limited = {"matcher": _MATCHER, "state": "rate_limited", "action": "Wait."}
    with pytest.raises(ValueError):
        _load(_set(v2(), "error_states", [limited]))


def _past(raw: dict[str, Any], case: str) -> None:
    """`raw` with the bound `case` names passed by one."""
    state = {"matcher": _MATCHER, "state": "upstream_disabled", "action": ""}
    match case:
        case "17 error states":
            raw["error_states"] = [state] * 17
        case "a 201-character action":
            raw["error_states"] = [{**state, "action": "a" * 201}]
        case "a 301-character live op description":
            raw["live_ops"] = [{**_LIVE_OP, "description": "d" * 301}]
        case "lag_s 3601":
            raw["list"]["lag_s"] = 3601
        case "page_size 1001":
            raw["list"]["pagination"] = {"style": "cursor", "page_size": 1001}
        case "a live op named twice":
            raw["live_ops"] = [_LIVE_OP, _LIVE_OP]
        case "an authorization header":
            _with_http(raw, "fetch", {**_HTTP_FETCH, "headers": {"Authorization": "x"}})
        case "a fixed path part with a slash":
            _with_http(
                raw, "fetch", {**_HTTP_FETCH, "path": ["v1/pages", {"$value": "document_id"}]}
            )


_BOUNDS = [
    "17 error states",
    "a 201-character action",
    "a 301-character live op description",
    "lag_s 3601",
    "page_size 1001",
    "a live op named twice",
    "an authorization header",
    "a fixed path part with a slash",
]


@pytest.mark.parametrize("case", _BOUNDS)
def test_each_bound_refuses_one_past_its_limit(case: str) -> None:
    raw = v2()
    _past(raw, case)
    with pytest.raises(ValueError) as refused:
        _load(raw)
    assert not isinstance(refused.value, MappingRefused)


def test_the_digest_is_one_for_every_spelling() -> None:
    """Fails when key order or whitespace moves the digest of a version 2 mapping, a
    default written out moves it, or a changed value byte does not."""
    raw = v2()
    one = digest(_load(raw))
    reordered = dict(reversed(raw.items()))
    assert digest(load(json.dumps(reordered, indent=4).encode())) == one
    assert digest(_load(_set(v2(), "list.lag_s", 60))) == one
    assert digest(_load(_set(v2(), "fetch.media_type", "text/plain"))) == one
    assert digest(_load(_set(v2(), "list.lag_s", 61))) != one
    changed = v2()
    changed["list"]["id_path"] = "$.ie"
    assert digest(_load(changed)) != one
    # Version 2 is another mapping than version 1 with the same keys.
    same = json.loads(_EXAMPLE.read_text())
    assert digest(_load({**same, "version": 2})) != digest(_load(same))


def test_a_default_is_dropped_from_each_list_entry_that_holds_it() -> None:
    """Fails when a `name[]` part does not step into every entry of its list, so a
    defaulted key a later build adds to a list entry would move the digest of every
    version 2 mapping that has such entries."""
    dumped: dict[str, Any] = {
        "list": {"levels": [{"page_size": 100}, {"page_size": 50}, {}]},
        "live_ops": None,
    }
    _drop_default(dumped, "list.levels[].page_size", 100)
    _drop_default(dumped, "live_ops[].deadline_s", 10)
    assert dumped == {"list": {"levels": [{}, {"page_size": 50}, {}]}, "live_ops": None}
