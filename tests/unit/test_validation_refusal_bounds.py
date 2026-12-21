"""A validation refusal lists its first `ERRORS_LISTED` errors and counts the rest in
`errors_more`. A listed error holds `type`, `loc`, `msg` and scalar `ctx` values, each
within a stated length, and no `input`. The MCP org refusal names the org the call sent
only when the name can be listed."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError, create_model, model_validator

import server.transport.mcp_call as mcp_call
from server.core.errors import (
    ERROR_TEXT_CHARS,
    ERRORS_LISTED,
    LOC_SEGMENT_CHARS,
    LOC_SEGMENTS,
    cut_text,
    listed_errors,
)
from server.core.listed_names import NAME_NOT_SHOWN
from server.operations.base import Operation
from server.operations.registry import ALL_OPERATIONS
from server.transport._common import errors_more, validation_errors
from tests.unit.nesting_transports import IDENT, Transports, arrays, probe, wire

_REAL = {op.name: op for op in ALL_OPERATIONS}
# The real ops whose input models the probes take.
_MODELS = (
    "memory.set",
    "memory.get",
    "memory.search",
    "memory.aggregate",
    "memory.touch",
    "code.conventions",
    "tracker.source.add",
    "knowledge.source.worker_register",
)
_MISSING_KEY = {"type": "missing", "loc": ["memory_key"], "msg": "Field required"}
_CANARY = "canary-value"


class _Ran(BaseModel):
    ran: bool = True


def _arrays_of(depth: int) -> Any:
    kind: Any = int
    for _ in range(depth):
        kind = list[kind]
    return kind


# A field 17 arrays deep around an integer: a wrong leaf has a path of 18 segments.
_Deep = create_model(
    "_Deep", org=(str, ...), namespace=(str, ...), agent=(str, "-"), nest=(_arrays_of(17), ...)
)


class _Noted(BaseModel):
    """One required field beside a free string."""

    org: str
    namespace: str
    agent: str = "-"
    subject: str
    note: str = ""


def _name(real: str) -> str:
    return "test.bound_" + real.replace(".", "_")


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    ran: list[str] = []

    async def _run(_inp: Any) -> _Ran:
        ran.append("ran")
        return _Ran()

    ops = {
        real: probe(_name(real), _REAL[real].input_model, _Ran, _run, writes=False)
        for real in _MODELS
    }
    ops["deep"] = probe("test.bound_deep", _Deep, _Ran, _run, writes=False)
    ops["noted"] = probe("test.bound_noted", _Noted, _Ran, _run, writes=False)
    return {"ops": ops, "ran": ran, "wired": wire(monkeypatch, list(ops.values()))}


def _refused(wired: Transports, op: Operation, body: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    """The call refused at validation over HTTP and over MCP: the 422 and the tool error."""
    over_http, over_mcp = wired.post(op, body), wired.call(op, body)
    assert over_http.status_code == 422, over_http.text
    detail = over_http.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED"
    assert detail["message"] == "Input validation failed"
    assert over_mcp["isError"] is True, over_mcp
    assert over_mcp["structuredContent"]["code"] == "VALIDATION_FAILED"
    return over_http, over_mcp


def _wire_size(result: dict[str, Any]) -> int:
    return len(json.dumps(result, ensure_ascii=False).encode())


def test_a_refusal_lists_its_first_errors_and_counts_the_rest(env: dict[str, Any]) -> None:
    """Fails when a refusal lists more than `ERRORS_LISTED` errors, or does not say how
    many it left out. The list states a maximum, so every invalid item of it is counted."""
    op = env["ops"]["memory.touch"]
    body = {**IDENT, "memory_keys": list(range(1000))}
    over_http, over_mcp = _refused(env["wired"], op, body)
    listed = [
        {
            "type": "string_type",
            "loc": ["memory_keys", index],
            "msg": "Input should be a valid string",
        }
        for index in range(ERRORS_LISTED)
    ]
    detail = over_http.json()["detail"]
    assert detail["errors"] == listed
    assert detail["errors_more"] == 1000 - ERRORS_LISTED
    assert len(over_http.content) < 8192
    assert over_mcp["structuredContent"]["errors"] == listed
    assert over_mcp["structuredContent"]["errors_more"] == 1000 - ERRORS_LISTED
    text = over_mcp["content"][0]["text"]
    # Four lines of errors, and a count of every error after them, listed or not.
    assert text.count("Input should be a valid string") == 4
    assert text.splitlines()[1:5] == [
        f"memory_keys.{index}: Input should be a valid string [string_type]" for index in range(4)
    ]
    assert "(+996 more errors)" in text
    assert _wire_size(over_mcp) < 8192
    assert env["ran"] == []


_TRACKER = {
    "org": "o",
    "name": "s",
    "database": "d",
    "user": "u",
    "namespaces": [{"namespace": "n"}],
}
_WORKER = {"org": "o", "namespace": "n", "name": "w", "blob": _CANARY * 10_000}


@pytest.mark.parametrize(
    "real, body",
    [
        ("tracker.source.add", {**_TRACKER, "password": _CANARY}),
        ("tracker.source.add", {**_TRACKER, "password": {"secret": _CANARY}}),
        ("knowledge.source.worker_register", _WORKER),
        ("memory.search", {**IDENT, "query": "q", "top_k": _CANARY * 10_000}),
    ],
    ids=["a-string-beside-an-absent-field", "an-object", "an-unread-field", "a-refused-string"],
)
def test_a_listed_error_holds_no_value_of_the_call(
    env: dict[str, Any], real: str, body: dict[str, Any]
) -> None:
    """Fails when an error a refusal lists, over HTTP or over MCP, carries `input` or any
    text of the call's values, or when the HTTP answer holds that text elsewhere."""
    over_http, over_mcp = _refused(env["wired"], env["ops"][real], body)
    errors = over_http.json()["detail"]["errors"]
    assert errors
    for listed in (errors, over_mcp["structuredContent"]["errors"]):
        assert all(set(error) <= {"type", "loc", "msg", "ctx"} for error in listed)
        assert _CANARY not in json.dumps(listed)
    assert over_mcp["structuredContent"]["errors"] == errors
    assert _CANARY not in over_http.text
    assert len(over_http.content) < 4096
    assert _wire_size(over_mcp) < 4096


def test_a_key_in_an_errors_path_is_cut(env: dict[str, Any]) -> None:
    """Fails when a string segment of `loc` is longer than `LOC_SEGMENT_CHARS`, or when a
    segment of that length is cut."""
    op = env["ops"]["memory.aggregate"]
    cut = ["filter", "k" * (LOC_SEGMENT_CHARS - 1) + "…"]
    over_http, over_mcp = _refused(env["wired"], op, {**IDENT, "filter": {"k" * 100_000: 1}})
    (error,) = over_http.json()["detail"]["errors"]
    assert error["loc"] == cut
    assert [e["loc"] for e in over_mcp["structuredContent"]["errors"]] == [cut]
    line = over_mcp["content"][0]["text"].splitlines()[1]
    assert line.startswith("filter.k") and len(line) < 200
    assert len(over_http.content) < 1024 and _wire_size(over_mcp) < 2048

    whole = "k" * LOC_SEGMENT_CHARS
    over_http, over_mcp = _refused(env["wired"], op, {**IDENT, "filter": {whole: 1}})
    assert over_http.json()["detail"]["errors"][0]["loc"] == ["filter", whole]
    assert over_mcp["structuredContent"]["errors"][0]["loc"] == ["filter", whole]


def test_an_error_is_one_line_of_the_mcp_text(env: dict[str, Any]) -> None:
    """Fails when a key of an error's path that holds a line break makes a line of its
    own in the MCP text."""
    op = env["ops"]["memory.aggregate"]
    key = "a\nrequired: every\nexample: {}"
    _, over_mcp = _refused(env["wired"], op, {**IDENT, "filter": {key: 1}})
    assert [e["loc"] for e in over_mcp["structuredContent"]["errors"]] == [["filter", key]]
    lines = over_mcp["content"][0]["text"].splitlines()
    # The op's line, one line for the one error, then `required` and `optional`.
    assert len(lines) == 4
    assert lines[1] == f"filter.{key!r}: Input should be a valid string [string_type]"
    assert lines[2] == "required: none" and lines[3].startswith("optional: ")
    after_the_break = tuple(key.splitlines()[1:])
    assert not any(line.startswith(after_the_break) for line in lines)


def test_a_long_message_is_cut(env: dict[str, Any]) -> None:
    """Fails when an error's `msg`, or a string of its `ctx`, is longer than
    `ERROR_TEXT_CHARS`."""
    op = env["ops"]["code.conventions"]
    body = {**IDENT, "rules": ["r" * 100_000]}
    over_http, over_mcp = _refused(env["wired"], op, body)
    for errors in (over_http.json()["detail"]["errors"], over_mcp["structuredContent"]["errors"]):
        (error,) = errors
        for text in (error["msg"], error["ctx"]["error"]):
            assert len(text) == ERROR_TEXT_CHARS and text.endswith("…")
    assert len(over_mcp["content"][0]["text"]) < 1000
    assert len(over_http.content) < 2048


def test_a_long_path_keeps_its_first_segments(env: dict[str, Any]) -> None:
    """Fails when `loc` holds more than `LOC_SEGMENTS` segments, or when the cut is not
    marked."""
    body = {**IDENT, "nest": arrays(17, "leaf")}
    over_http, over_mcp = _refused(env["wired"], env["ops"]["deep"], body)
    cut = ["nest", *([0] * (LOC_SEGMENTS - 2)), "…"]
    assert len(cut) == LOC_SEGMENTS
    assert [e["loc"] for e in over_http.json()["detail"]["errors"]] == [cut]
    assert [e["loc"] for e in over_mcp["structuredContent"]["errors"]] == [cut]


def test_an_ordinary_refusal_reads_as_it_is_documented(env: dict[str, Any]) -> None:
    """Fails when a refusal inside every bound gains a field, loses one or changes its
    text."""
    over_http, over_mcp = _refused(env["wired"], env["ops"]["memory.get"], dict(IDENT))
    detail = over_http.json()["detail"]
    assert detail["errors"] == [_MISSING_KEY]
    assert "errors_more" not in detail
    data = over_mcp["structuredContent"]
    assert data["errors"] == [_MISSING_KEY]
    assert "errors_more" not in data
    lines = over_mcp["content"][0]["text"].splitlines()
    assert lines[:3] == [
        "test.bound_memory_get: invalid arguments.",
        "memory_key: Field required [missing]",
        "required: memory_key",
    ]
    assert [line.partition(":")[0] for line in lines[3:]] == ["optional"]


@pytest.mark.parametrize(
    "org", ["b" * 2_048, ["b" * 100_000]], ids=["the-longest-sent", "a-list-holding-one"]
)
def test_the_org_refusal_does_not_repeat_an_org_that_cannot_be_listed(
    env: dict[str, Any], org: Any
) -> None:
    """Fails when the refusal of another org repeats a name past the listing bound: the
    longest org a call may send (2,048 bytes), or one that is no string."""
    op = env["ops"]["memory.get"]
    answer = env["wired"].frames(op, {**IDENT, "org": org, "memory_key": "k"}, batch=False)
    assert answer.status_code == 200
    result = answer.json()["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "ORG_MISMATCH"
    message = f"token org 'o' != request org {NAME_NOT_SHOWN}"
    assert result["structuredContent"]["error"] == message
    assert result["content"][0]["text"].splitlines()[0] == message
    assert len(answer.content) < 512
    assert env["ran"] == []


@pytest.mark.parametrize("org", ["other", "x" * 2044], ids=["short", "longest-listed"])
def test_the_org_refusal_names_an_org_that_can_be_listed(env: dict[str, Any], org: str) -> None:
    """Fails when the refusal of another org cuts or hides a name that can be listed."""
    op = env["ops"]["memory.get"]
    answer = env["wired"].frames(op, {**IDENT, "org": org, "memory_key": "k"}, batch=False)
    result = answer.json()["result"]
    assert result["structuredContent"]["code"] == "ORG_MISMATCH"
    message = f"token org 'o' != request org '{org}'"
    assert result["structuredContent"]["error"] == message
    assert result["content"][0]["text"].splitlines()[0] == message


def _filled_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """The server fills the caller's identity, which is when a refusal shows an example."""

    async def _filled(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return dict(IDENT)

    monkeypatch.setattr(mcp_call, "_caller_defaults", _filled)


def test_a_field_absent_beside_a_string_utf8_cannot_encode_is_named(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a string UTF-8 cannot encode, in a field the model accepts, replaces
    the refused field's error or fails the answer."""
    _filled_identity(monkeypatch)
    op = env["ops"]["noted"]
    missing = [{"type": "missing", "loc": ["subject"], "msg": "Field required"}]
    for batch in (False, True):
        answer = env["wired"].frames(op, {"note": "v\ud800"}, batch=batch)
        assert answer.status_code == 200
        frames = answer.json() if batch else [answer.json()]
        result = frames[0]["result"]
        assert result["isError"] is True
        assert result["structuredContent"]["errors"] == missing
        assert "example" not in result["structuredContent"]
        assert "example:" not in result["content"][0]["text"]
        assert frames[1:] == [{"jsonrpc": "2.0", "id": 2, "result": {}}][: len(frames) - 1]
    over_http = env["wired"].post(op, {**IDENT, "note": "v\ud800"})
    assert over_http.status_code == 422
    assert over_http.json()["detail"]["errors"] == missing
    assert env["ran"] == []


def test_a_field_absent_beside_a_plain_string_keeps_its_example(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _filled_identity(monkeypatch)
    answer = env["wired"].frames(env["ops"]["noted"], {"note": "v"}, batch=False)
    result = answer.json()["result"]
    assert result["structuredContent"]["example"] == {"note": "v", "subject": "…"}
    assert 'example: {"note": "v", "subject": "…"}' in result["content"][0]["text"]


def test_the_example_holds_the_supplied_argument_and_the_absent_fields_placeholder(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the identity filled by the server, fails when a listed error holds the
    supplied value, or when the tool error's example is not the supplied argument beside
    the placeholder of the absent field."""
    _filled_identity(monkeypatch)
    result = env["wired"].call(env["ops"]["noted"], {"note": _CANARY})
    assert result["isError"] is True
    data = result["structuredContent"]
    assert data["errors"] == [{"type": "missing", "loc": ["subject"], "msg": "Field required"}]
    assert data["example"] == {"note": _CANARY, "subject": "…"}
    lines = result["content"][0]["text"].splitlines()
    assert [line for line in lines if _CANARY in line] == [
        f'example: {{"note": "{_CANARY}", "subject": "…"}}'
    ]
    assert env["ran"] == []


class _Tags(BaseModel):
    tags: list[str]


@pytest.mark.parametrize("count", [1, ERRORS_LISTED, 1000])
def test_the_errors_listed_are_the_first_of_the_whole_list(count: int) -> None:
    """Fails when the errors a refusal lists differ from the first of the list the
    validation made, or when the count of the rest is off."""
    with pytest.raises(ValidationError) as refused:
        _Tags.model_validate({"tags": list(range(count))})
    e = refused.value
    listed = validation_errors(e)
    assert listed == listed_errors(json.loads(e.json(include_url=False, include_input=False)))
    assert len(listed) == min(count, ERRORS_LISTED)
    assert errors_more(e, listed) == max(0, count - ERRORS_LISTED)


class _Unwritable:
    """A validation error whose list cannot be serialised."""

    def json(self, **_kw: Any) -> str:
        raise ValueError(_CANARY)

    def __str__(self) -> str:
        return f"1 validation error [input_value={_CANARY!r}]"


def test_an_error_list_that_cannot_be_written_is_one_fixed_error() -> None:
    """Fails when a refusal whose errors cannot be serialised answers the validation's own
    text, which quotes the call's values, or counts errors beside the one error that
    stands for them all."""

    class _Counted(_Unwritable):
        def error_count(self) -> int:
            return 3

    for unwritable in (_Unwritable(), _Counted()):
        listed = validation_errors(unwritable)
        assert listed == [{"type": "validation_error", "msg": "Input validation failed"}]
        assert errors_more(unwritable, listed) == 0


def test_an_error_list_that_cannot_be_written_is_logged_by_its_class_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when the one fixed error is answered with no log line, or when the line
    holds the exception's text, which can quote the call's values."""
    with caplog.at_level(logging.WARNING, logger="server.transport._common"):
        validation_errors(_Unwritable())
    (record,) = caplog.records
    assert record.levelno == logging.WARNING
    assert record.name == "server.transport._common"
    assert "ValueError" in record.getMessage()
    assert record.exc_info is None
    assert _CANARY not in caplog.text


def test_a_text_at_the_bound_is_whole_and_a_longer_one_is_cut_and_marked() -> None:
    assert cut_text("a" * 500, 500) == "a" * 500
    assert cut_text("a" * 501, 500) == "a" * 499 + "…"


def test_a_listed_error_keeps_scalar_context_and_leaves_out_the_rest() -> None:
    """Fails when `ctx` carries an array or an object, an empty `ctx` is served, or a
    number segment of `loc` is changed."""
    errors = [
        {
            "type": "too_short",
            "loc": ["items", 12345678901234567890],
            "msg": "m",
            "input": [_CANARY],
            "url": "https://example.invalid/too_short",
            "ctx": {"min_length": 2, "actual": 0.5, "strict": True, "expected": ["a", "b"]},
        },
        {"type": "value_error", "loc": [], "msg": "m", "ctx": {"error": {}}},
    ]
    assert listed_errors(errors) == [
        {
            "type": "too_short",
            "loc": ["items", 12345678901234567890],
            "msg": "m",
            "ctx": {"min_length": 2, "actual": 0.5, "strict": True},
        },
        {"type": "value_error", "loc": [], "msg": "m"},
    ]


class _Picky(BaseModel):
    a: int = 0

    @model_validator(mode="after")
    def _pick(self) -> _Picky:
        raise ValueError("pick one")


def test_a_validators_refusal_is_listed_in_its_own_words() -> None:
    """Fails when a ValueError a validator raises is listed with pydantic's
    "Value error, " in front of its sentence."""
    with pytest.raises(ValidationError) as refused:
        _Picky()
    [listed] = validation_errors(refused.value)
    assert (listed["type"], listed["loc"], listed["msg"]) == ("value_error", [], "pick one")
