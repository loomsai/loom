"""A call with a wrong argument says how to make it right.

A bare `-32602 "Input validation failed"` gives the model nothing to act on,
since Claude Code shows it only the message. So a validation failure names the
argument and a suggestion (synonyms and containment as well as difflib, which
alone misses confusions like key_prefix, block, memory_keys, query, text),
`help` lists optional args too, and an empty `inbox.list` says it is empty
rather than answering `{}`.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

import pytest
from pydantic import BaseModel, Field, ValidationError

import server.transport.mcp_call as mcp_call
from server.core.invisible_chars import strip_invisible
from server.core.listed_names import quoted_name
from server.knowledge.api.models_legal_holds import HoldTargetInput
from server.memory.api.models_apply import ApplyTarget
from server.observability.audit import is_credential
from server.operations.arguments import IDENTITY_KEYS
from server.operations.base import EXAMPLE_HIDDEN
from server.operations.registry import OPERATIONS_BY_NAME
from server.tracker.api.models import TrackerSourceRotateInput, TrackerSourceRotateOutput
from server.transport import arg_check, arg_feedback, mcp_op
from server.transport._common import validation_errors
from server.transport.arg_feedback import (
    HIDDEN_VALUE_LINE,
    TooLongToShow,
    example,
    feedback,
    guesses,
    masked,
    optional_args,
    required_args,
)
from server.transport.lean_results import lean_result
from tests.unit._credential_fields import credential_fields, models_in
from tests.unit.nesting_transports import IDENT, probe, wire
from tests.unit.test_repo_reference_fields import TYPED_FIELDS


def _model(name: str) -> Any:
    return OPERATIONS_BY_NAME[name].input_model


# ------------------------------------------------ did_you_mean beyond difflib


@pytest.mark.parametrize(
    ("op", "key", "meant"),
    [
        ("memory.list", "key_prefix", "prefix"),  # synonym / stem
        ("working_memory.delete", "block", "block_key"),  # contained in
        ("working_memory.append", "text", "addition"),  # synonym
        ("tracker.similar", "query", "text"),  # synonym where `text` exists
        ("tracker.similar", "limit", "top_k"),  # a common ignored arg
        ("task.complete", "outcom", "outcome"),  # difflib still first
    ],
)
def test_the_confusions_real_sessions_made_have_a_guess(op: str, key: str, meant: str) -> None:
    assert arg_check.did_you_mean(_model(op), [key]) == {key: meant}


def test_a_nested_model_key_has_a_guess() -> None:
    assert arg_check.did_you_mean(ApplyTarget, ["memory_keys"]) == {"memory_keys": "keys"}


@pytest.mark.parametrize(
    ("op", "keys"),
    [
        # unknown keys shipped clients are known to send (from the `ignored_args`
        # log): a guess here would make a write refuse plugin traffic
        ("observe.record", ["memory_type"]),
        ("observe.crystallize", ["reason", "tags"]),
        ("task.heartbeat", ["note"]),
    ],
)
def test_client_traffic_keys_get_no_guess_so_writes_keep_serving(op: str, keys: list[str]) -> None:
    assert arg_check.did_you_mean(_model(op), keys) == {}


def test_a_synonym_counts_only_where_the_op_has_the_field() -> None:
    assert arg_check.did_you_mean(_model("memory.list"), ["query"]) == {}
    assert arg_check.closest_field("query", ["issue_number", "frames"]) is None


def test_containment_needs_a_single_candidate() -> None:
    assert arg_check.closest_field("id", ["task_id", "run_id_x"]) is None
    assert arg_check.closest_field("block", ["block_key", "separator"]) == "block_key"


def test_the_silent_working_memory_delete_is_now_refused() -> None:
    op = OPERATIONS_BY_NAME["working_memory.delete"]
    refused = arg_check.named_argument_error(
        op, {"org": "o", "namespace": "n", "agent": "a", "block": "loomcheck"}
    )
    assert refused is not None
    detail = refused.error_detail()
    assert detail["code"] == "UNKNOWN_ARGUMENT" and detail["did_you_mean"] == {"block": "block_key"}


# ----------------------------------------------------- the feedback block


def _fail(op_name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    op = OPERATIONS_BY_NAME[op_name]
    full = {"org": "o", "namespace": "n", "agent": "a", **args}
    with pytest.raises(Exception) as ei:
        op.input_model.model_validate(full)
    return feedback(op, full, validation_errors(ei.value))


def test_memory_apply_names_the_nested_key_and_shows_the_corrected_call() -> None:
    msg, data = _fail(
        "memory.apply",
        {
            "target": {"memory_keys": ["test/x/a", "test/x/b"]},
            "action": "expire",
            "reason": "Retire obsolete examples",
            "expire": {"ttl_seconds": 60},
        },
    )
    assert "target.memory_keys: Extra inputs are not permitted" in msg
    assert "'target.memory_keys' — did you mean 'target.keys'?" in msg
    assert "required: target, action, reason" in msg and "optional: " in msg
    assert data["example"]["target"] == {"keys": ["test/x/a", "test/x/b"]}
    assert "org" not in data["example"]  # identity stays with the server's defaults
    assert data["errors"] and data["unknown"] == {"target.memory_keys": "target.keys"}
    assert len(msg) < 600  # ~150 tokens


def test_a_key_correction_with_another_validation_error_omits_the_example() -> None:
    msg, data = _fail(
        "memory.apply", {"target": {"memory_keys": ["test/x/a"]}, "action": "expire", "reason": "r"}
    )
    assert "'target.memory_keys' — did you mean 'target.keys'?" in msg
    assert "example:" not in msg
    assert "example" not in data


def test_a_key_correction_keeps_every_write_target() -> None:
    keys = ["test/x/a", "test/x/b", "test/x/c"]
    _, data = _fail(
        "memory.apply",
        {
            "target": {"memory_keys": keys},
            "action": "expire",
            "reason": "Retire obsolete examples",
            "expire": {"ttl_seconds": 60},
        },
    )
    assert data["example"]["target"] == {"keys": keys}


def test_a_key_correction_does_not_overwrite_a_canonical_key() -> None:
    args = {"target": {"keys": ["test/x/a"], "memory_keys": ["test/x/b"]}}
    near = guesses(_model("memory.apply"), args)
    assert near == {"target.memory_keys": "target.keys"}
    assert example(OPERATIONS_BY_NAME["memory.apply"], args, near) is None


def test_literal_dotted_argument_does_not_change_a_nested_retry_target() -> None:
    message, data = _fail(
        "memory.apply",
        {
            "target.memory_keys": ["test/x/a"],
            "target": {"memory_keys": ["test/x/b"]},
            "action": "expire",
            "reason": "Retire obsolete examples",
            "expire": {"ttl_seconds": 60},
        },
    )
    assert "target.memory_keys" in message
    assert "example:" not in message
    assert "example" not in data


def test_working_memory_append_names_addition() -> None:
    msg, data = _fail("working_memory.append", {"text": "hello"})
    assert "addition: Field required [missing]" in msg
    assert "'text' — did you mean 'addition'?" in msg
    assert data["example"] == {"addition": "hello"}


def test_a_required_field_correction_rechecks_the_value() -> None:
    message, data = _fail("code.grep", {"patern": "x"})
    assert "did you mean 'pattern'?" in message
    assert "example:" not in message
    assert "example" not in data


def test_a_scope_key_typo_does_not_create_a_retry_scope() -> None:
    message, data = _fail("code.grep", {"namepsace": "other-project", "patern": "a valid literal"})
    assert data["unknown"]["namepsace"] == "namespace"
    assert "example:" not in message
    assert "example" not in data


def test_nested_missing_fields_do_not_get_an_unfilled_example() -> None:
    text, detail = _fail(
        "memory.apply",
        {
            "target": {"keys": ["test/x/a"]},
            "action": "label",
            "reason": "Apply classification",
            "label": {},
        },
    )
    assert "label.tags: Field required" in text
    assert "example:" not in text
    assert "example" not in detail


def test_a_missing_required_arg_gets_a_placeholder() -> None:
    _, data = _fail("tracker.flaky", {})
    assert data["example"] == {"namespace": "n", "test_name": "…"}


def test_a_tracker_op_asks_for_its_namespace_in_help_and_in_the_retry() -> None:
    """A tracker op's `namespace` names a tracker index, which no default fills (its listed
    schema keeps it required): help names it among the required args, and a call that left
    it out gets an example that fills it."""
    row = next(r for r in mcp_op.catalog("tracker item")["ops"] if r["op"] == "tracker.item")
    assert row["required"] == ["namespace", "numbers"]
    op = OPERATIONS_BY_NAME["tracker.item"]
    arguments = {"org": "o", "agent": "a", "numbers": [1]}
    with pytest.raises(Exception) as ei:
        op.input_model.model_validate(arguments)
    message, data = feedback(op, arguments, validation_errors(ei.value))
    assert "required: namespace, numbers" in message
    assert data["example"] == {"namespace": "…", "numbers": [1]}


@pytest.mark.parametrize(
    ("op", "arguments", "field"),
    [
        ("code.read", {"path": "src/api.py", "ranges": [[1, 110, 111]]}, "ranges"),
        ("code.grep", {"pattern": "def route", "context_lines": "25"}, "context_lines"),
    ],
)
def test_the_example_does_not_repeat_a_rejected_value(
    op: str, arguments: dict[str, Any], field: str
) -> None:
    message, detail = _fail(op, arguments)
    assert field in message
    assert "example:" not in message
    assert "example" not in detail


@pytest.mark.parametrize(
    ("value", "shown"),
    [("deploy_window", {"memory_key": "deploy_window"}), ("deploy\ud800", None)],
    ids=["utf8", "lone-surrogate"],
)
def test_the_example_is_shown_only_when_utf8_can_encode_it(
    value: str, shown: dict[str, str] | None
) -> None:
    op = OPERATIONS_BY_NAME["memory.get"]
    arguments = {"org": "o", "namespace": "n", "agent": "a", "key": value}
    missing = [{"type": "missing", "loc": ("memory_key",), "msg": "Field required"}]
    message, data = feedback(op, arguments, missing)
    assert data["unknown"] == {"key": "memory_key"}
    assert data.get("example") == shown
    assert ("example:" in message) is (shown is not None)


# ------------------------------------------ a credential argument in the example

# A made-up value: no example below shows it.
_SECRET = "pw-made-up"


class _Login(BaseModel):
    user: str = ""
    password: str = ""
    credential_mode: Literal["shared", "connected"] = "shared"


class _RotateInput(BaseModel):
    user: str
    password: str = Field(min_length=8)
    login: _Login | None = None
    logins: list[_Login] = []
    credentials: _Login | None = None
    config: dict[str, Any] = {}


class _PinInput(BaseModel):
    user: str
    password: str = Field(max_length=4)


class _SealInput(BaseModel):
    name: str = ""
    token: str = ""
    weight: float = 1.0
    secrets: list[int]


class _RotateOutput(BaseModel):
    ok: bool = True


async def _never_run(_inp: Any) -> Any:
    raise AssertionError("a refused call runs no handler")


def _refused(model: type[BaseModel], arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The feedback of a probe op with the input `model` for `arguments`, which it refuses."""
    op = probe("probe.rotate", model, _RotateOutput, _never_run)
    with pytest.raises(ValidationError) as refused:
        model.model_validate(arguments)
    return feedback(op, arguments, validation_errors(refused.value))


def _from_example(message: str) -> list[str]:
    """The example line of `message` and each line after it."""
    lines = message.splitlines()
    return lines[next(n for n, line in enumerate(lines) if line.startswith("example: ")) :]


def _credential_calls(model: type[BaseModel]) -> Iterator[dict[str, Any]]:
    """One call for each field of `model`, at any depth, that carries a credential
    (`credential_fields`), with the made-up value there. A field of a nested model is sent
    both in an object and in an array of one."""
    for path in credential_fields(model):
        *above, name = path.split(".")
        calls: list[dict[str, Any]] = [{name: _SECRET}]
        for key in reversed(above):
            calls = [wrapped for call in calls for wrapped in ({key: call}, {key: [call]})]
        yield from calls


@pytest.mark.parametrize(
    ("op_name", "arguments"),
    [
        ("tracker.source.rotate", {"name": "ci", "password": _SECRET}),
        (
            "knowledge.query_history.add",
            {"name": "logs", "host": "db.example", "password": _SECRET, "databases": ["default"]},
        ),
    ],
)
def test_the_example_shows_a_placeholder_for_a_credential(
    op_name: str, arguments: dict[str, Any]
) -> None:
    """Fails when the example of a call that left out a required argument shows the value
    of an argument whose name marks a credential, in the text or in the typed parts, or
    when the line after the example does not say that a value the caller sent is hidden."""
    message, data = _fail(op_name, arguments)
    assert data["example"]["name"] == arguments["name"]
    assert data["example"]["password"] == "…" and data["example"]["user"] == "…"
    shown = json.dumps(data["example"], ensure_ascii=False)
    assert _from_example(message) == [f"example: {shown}", HIDDEN_VALUE_LINE]
    assert _SECRET not in message
    assert _SECRET not in json.dumps(data)


@pytest.mark.parametrize("loom_op", [False, True], ids=["listed-tool", "wrapper-tool"])
def test_the_example_over_the_endpoint_shows_a_placeholder_for_a_credential(
    monkeypatch: pytest.MonkeyPatch, loom_op: bool
) -> None:
    """Fails when `POST /mcp` answers a refused call, sent by the op's listed tool or
    through `loom_op`, with an example that shows the value of a credential argument, in
    the text or in `structuredContent`, or without the line that says a value is hidden."""
    # MCP serves no op that takes a credential: a probe with the rotate's input stands in.
    op = probe(
        "probe.tracker_rotate", TrackerSourceRotateInput, TrackerSourceRotateOutput, _never_run
    )
    transports = wire(monkeypatch, [op])
    monkeypatch.setitem(OPERATIONS_BY_NAME, op.name, op)  # `loom_op` routes by the registry

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return dict(IDENT)

    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    arguments = {"name": "ci", "password": _SECRET}
    response = transports.frames(op, arguments, batch=False, loom_op=loom_op)
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is True
    shown = {"name": "ci", "password": "…", "user": "…"}
    assert result["structuredContent"]["example"] == shown
    text = result["content"][0]["text"]
    assert _from_example(text)[:2] == [
        'example: {"name": "ci", "password": "…", "user": "…"}',
        HIDDEN_VALUE_LINE,
    ]
    assert text.count(HIDDEN_VALUE_LINE) == 1
    assert _SECRET not in json.dumps(response.json())


def test_no_op_input_shows_a_credential_field_in_an_example() -> None:
    """Fails when the example would show the value of a registered op's field, at any
    depth of its input model, that carries a credential: marked `CREDENTIAL`, or named as
    one on a type that is no Literal or Enum."""
    checked: set[str] = set()
    for op in OPERATIONS_BY_NAME.values():
        for call in _credential_calls(op.input_model):
            checked.add(op.name)
            assert _SECRET not in json.dumps(masked(op.input_model, call)), (op.name, call)
    assert {"tracker.source.rotate", "knowledge.query_history.add"} <= checked
    # The walk reaches a nested model's fields, in an object and in an array.
    nested = list(_credential_calls(_RotateInput))
    assert {"login": {"password": _SECRET}} in nested
    assert {"logins": [{"password": _SECRET}]} in nested
    assert all(_SECRET not in json.dumps(masked(_RotateInput, call)) for call in nested)


def test_the_example_shows_a_placeholder_at_every_depth() -> None:
    """Fails when a credential argument keeps its value inside a nested model, an object
    with no model or an array, or when the call as sent is changed."""
    call = {
        "user": "svc",
        "login": {"user": "svc", "password": _SECRET, "credential_mode": "connected"},
        "logins": [{"password": _SECRET}, [{"api_key": _SECRET}]],
        "config": {
            "proxy": {"authorization": [_SECRET]},
            "client_secret": {"value": _SECRET},
            "headers": {"Authorization": _SECRET, "X-Api-Key": _SECRET, "clientSecret": _SECRET},
        },
    }
    as_sent = copy.deepcopy(call)
    assert masked(_RotateInput, call) == {
        "user": "svc",
        "login": {"user": "svc", "password": "…", "credential_mode": "connected"},
        "logins": [{"password": "…"}, [{"api_key": "…"}]],
        "config": {
            "proxy": {"authorization": "…"},
            "client_secret": "…",
            "headers": {"Authorization": "…", "X-Api-Key": "…", "clientSecret": "…"},
        },
    }
    assert call == as_sent


@pytest.mark.parametrize(
    ("key", "hidden"),
    [
        ("Cookie", True),
        ("PASSWORD", True),
        ("apiKey", True),
        ("accessToken", True),
        ("client-secret", True),
        ("Proxy Authorization", True),
        ("DBPassword", True),
        ("OAuth2Token", True),
        ("APIkey", True),
        ("DBpassword", True),
        ("APItoken", True),
        ("PASSword", True),
        ("passWord", True),
        ("tokenBudget", False),
        ("TOKENbudget", False),
        ("maxTokens", False),
        ("MAXtokens", False),
        ("passwordRef", False),
        ("webhookSecretRef", False),
        ("Key", False),
        ("KEYprefix", False),
        ("memoryKey", False),
        ("cursor", False),
    ],
)
def test_the_name_rule_reads_a_key_in_the_spelling_the_caller_chose(key: str, hidden: bool) -> None:
    """Fails when an object with no model keeps the value under a credential's name
    written in another case, with another separator, as a run of capitals before a
    lower-case word or with a capital inside a word, or hides one under a name the rule
    leaves out in lower snake case."""
    shown = masked(None, {"config": {key: _SECRET}})
    assert shown == {"config": {key: "…" if hidden else _SECRET}}


def _field_names(model: type[BaseModel], seen: frozenset[type[BaseModel]]) -> Iterator[str]:
    for name, info in model.model_fields.items():
        yield name
        for sub in models_in(info.annotation):
            if sub not in seen:
                yield from _field_names(sub, seen | {sub})


def test_the_readings_hide_no_registered_field_the_name_rule_leaves_out() -> None:
    """Fails when the example would hide a registered op's field, at any depth of its
    input model, that the name rule leaves out: the readings of a name add nothing to a
    name in lower snake case."""
    names = {
        name
        for op in OPERATIONS_BY_NAME.values()
        for name in _field_names(op.input_model, frozenset({op.input_model}))
    }
    ordinary = {"key", "keys", "memory_key", "key_prefix", "block_key", "cursor"}
    ordinary |= {"token_budget", "max_tokens", "tokens", "secret_ref", "webhook_secret_ref"}
    assert ordinary <= names
    for name in sorted(names):
        hidden = masked(None, {name: _SECRET}) == {name: "…"}
        assert hidden is is_credential(name), name
        assert not (hidden and (name in ordinary or name.endswith("_ref"))), name


def test_a_correction_is_validated_with_the_values_as_sent() -> None:
    """Fails when the placeholder is validated in place of the value: a corrected call
    whose credential is valid as sent would then get no example."""
    message, data = _refused(_RotateInput, {**IDENT, "usr": "svc", "password": _SECRET})
    assert data["unknown"] == {"usr": "user"}
    assert data["example"] == {"user": "svc", "password": "…"}
    assert _from_example(message) == [
        'example: {"user": "svc", "password": "…"}',
        HIDDEN_VALUE_LINE,
    ]
    assert _SECRET not in message


def test_a_correction_whose_credential_is_not_valid_as_sent_gets_no_example() -> None:
    """Fails when the placeholder is validated in place of the value: a corrected call
    whose credential is too long as sent would then get an example."""
    message, data = _refused(_PinInput, {**IDENT, "usr": "svc", "password": _SECRET})
    assert data["unknown"] == {"usr": "user"}
    assert "example" not in data and "example:" not in message
    _PinInput.model_validate({"user": "svc", "password": "…"})


@pytest.mark.parametrize(
    ("op_name", "arguments", "unknown", "shown"),
    [
        (
            "run.compare_revisions",
            {"api_key": _SECRET, "baseline": "1", "compared": "2"},
            "unknown 'api_key' — did you mean 'key'?",
            {"key": "…", "baseline": "1", "compared": "2"},
        ),
        (
            "memory.apply",
            {"target": {"api_keys": [_SECRET]}, "action": "delete", "reason": "cleanup"},
            "unknown 'target.api_keys' — did you mean 'target.keys'?",
            {"target": {"keys": "…"}, "action": "delete", "reason": "cleanup"},
        ),
    ],
    ids=["top-level", "nested"],
)
def test_a_value_sent_under_a_credential_name_is_hidden_under_its_corrected_name(
    op_name: str, arguments: dict[str, Any], unknown: str, shown: dict[str, Any]
) -> None:
    """Fails when the example shows a value the caller sent under a name that marks a
    credential, once a correction gives its key a name that marks none."""
    message, data = _fail(op_name, arguments)
    assert unknown in message.splitlines()
    assert data["example"] == shown
    assert _from_example(message) == [
        f"example: {json.dumps(shown, ensure_ascii=False)}",
        HIDDEN_VALUE_LINE,
    ]
    assert _SECRET not in message
    assert _SECRET not in json.dumps(data)


def test_a_correction_inside_a_hidden_object_keeps_the_example() -> None:
    """Fails when a call whose correction is inside an object under a credential's name
    gets no example, or one that is not the call."""
    arguments = {**IDENT, "user": "svc", "password": _SECRET, "credentials": {"usr": "svc"}}
    op = probe("probe.rotate", _RotateInput, _RotateOutput, _never_run)
    message, data = feedback(op, arguments, [])
    assert data["unknown"] == {"credentials.usr": "credentials.user"}
    assert data["example"] == {"user": "svc", "password": "…", "credentials": "…"}
    assert _from_example(message)[1:] == [HIDDEN_VALUE_LINE]


def test_the_line_about_a_hidden_value_follows_only_an_example_that_hides_one() -> None:
    """Fails when the line is missing after an example that hides a value the caller
    sent, is there twice, or changes the text of a call that sent no such value, or when
    the MCP reference names another line."""
    assert HIDDEN_VALUE_LINE.isprintable() and len(HIDDEN_VALUE_LINE) < 110
    reference = Path(__file__).resolve().parents[2] / "docs" / "reference" / "mcp.md"
    assert f"`{HIDDEN_VALUE_LINE}`" in reference.read_text(encoding="utf-8")
    nested = {**IDENT, "login": {"password": _SECRET}}
    message, data = _refused(_RotateInput, nested)
    assert data["example"] == {"login": {"password": "…"}, "user": "…", "password": "…"}
    assert _from_example(message) == [
        'example: {"login": {"password": "…"}, "user": "…", "password": "…"}',
        HIDDEN_VALUE_LINE,
    ]
    assert message.count(HIDDEN_VALUE_LINE) == 1
    # The only placeholders stand for missing arguments, one of them a credential.
    message, _ = _fail("tracker.source.rotate", {"name": "ci"})
    assert message == (
        "tracker.source.rotate: invalid arguments.\n"
        "user: Field required [missing]\n"
        "password: Field required [missing]\n"
        "required: name, user, password\n"
        'example: {"namespace": "n", "name": "ci", "user": "…", "password": "…"}'
    )
    # No credential argument.
    message, _ = _fail("working_memory.append", {"text": "hello"})
    assert message == (
        "working_memory.append: invalid arguments.\n"
        "addition: Field required [missing]\n"
        "unknown 'text' — did you mean 'addition'?\n"
        "required: addition\n"
        "optional: block_key, separator\n"
        'example: {"addition": "hello"}'
    )


def test_a_missing_array_argument_under_a_credential_name_gets_no_line() -> None:
    """Fails when the line follows an example whose only `…` under a credential's name
    fills a missing array argument, which the caller did not send, or is missing once
    the caller sent a credential beside it."""
    message, data = _refused(_SealInput, {**IDENT, "name": "ci"})
    assert data["example"] == {"name": "ci", "secrets": "…"}
    assert _from_example(message) == ['example: {"name": "ci", "secrets": "…"}']
    message, data = _refused(_SealInput, {**IDENT, "name": "ci", "token": _SECRET})
    assert data["example"] == {"name": "ci", "token": "…", "secrets": "…"}
    assert _from_example(message)[1:] == [HIDDEN_VALUE_LINE]


def test_a_number_not_equal_to_itself_beside_a_missing_argument_gets_no_line() -> None:
    """Fails when the line follows an example that shows a NaN the caller sent as it is
    and whose only `…` fills a missing argument: a NaN is not equal to itself, and the
    example hides no value."""
    nan = float("nan")
    message, data = _refused(_SealInput, {**IDENT, "name": "ci", "weight": nan})
    assert data["example"] == {"name": "ci", "weight": nan, "secrets": "…"}
    assert _from_example(message) == ['example: {"name": "ci", "weight": NaN, "secrets": "…"}']


@pytest.mark.parametrize("value", ["p" * 400, "p\ud800"], ids=["400-characters", "lone-surrogate"])
def test_a_credential_no_example_has_room_for_still_gets_an_example(value: str) -> None:
    """Fails when the length and UTF-8 rules read the call as sent: a credential longer
    than an example, or one UTF-8 cannot encode, would then leave the example out."""
    message, data = _fail("tracker.source.rotate", {"name": "ci", "password": value})
    assert data["example"] == {"namespace": "n", "name": "ci", "password": "…", "user": "…"}
    assert _from_example(message) == [
        'example: {"namespace": "n", "name": "ci", "password": "…", "user": "…"}',
        HIDDEN_VALUE_LINE,
    ]


def test_a_long_value_under_a_misspelled_credential_name_is_hidden() -> None:
    """Fails when a string of the arguments as sent is counted before its key has the
    name the example gives it: a long credential under a misspelled name would then
    leave the example out."""
    arguments = {**IDENT, "user": "svc", "pasword": "p" * 400}
    message, data = _refused(_RotateInput, arguments)
    assert data["unknown"] == {"pasword": "password"}
    assert data["example"] == {"user": "svc", "password": "…"}
    assert _from_example(message)[1:] == [HIDDEN_VALUE_LINE]


def test_what_an_example_leaves_out_is_not_counted_against_it() -> None:
    """Fails when the identity MCP fills or a key the transport reads, neither of which
    an example holds, uses up the example's room."""
    op = OPERATIONS_BY_NAME["tracker.flaky"]
    arguments = {"org": "o" * 400, "namespace": "n", "agent": "a", "explain": [0] * 400}
    missing = [{"type": "missing", "loc": ("test_name",), "msg": "Field required"}]
    message, data = feedback(op, arguments, missing)
    assert data["example"] == {"namespace": "n", "test_name": "…"}
    assert _from_example(message) == ['example: {"namespace": "n", "test_name": "…"}']


def test_members_read_before_a_correction_names_them_count_against_the_example() -> None:
    """Fails when the arguments as sent are read past the members an example has room
    for: a long array under a misspelled credential name gets no example."""
    arguments = {**IDENT, "secrts": [0] * 400}
    message, data = _refused(_SealInput, arguments)
    assert data["unknown"] == {"secrts": "secrets"}
    assert "example" not in data and "example:" not in message
    with pytest.raises(TooLongToShow):
        masked(_SealInput, arguments, as_sent=True)


def test_a_string_longer_than_an_example_is_not_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a call whose kept strings are longer than an example is written as JSON
    before its example is left out."""

    def _written(*_a: Any, **_k: Any) -> str:
        raise AssertionError("a call no example has room for is not written")

    monkeypatch.setattr(arg_feedback, "json", types.SimpleNamespace(dumps=_written))
    arguments = {"name": "n" * 321, "password": _SECRET}
    message, data = _fail("tracker.source.rotate", arguments)
    assert "example" not in data and "example:" not in message
    with pytest.raises(TooLongToShow):
        masked(None, {"name": "n" * 320})
    assert masked(None, {"name": "n" * 319}) == {"name": "n" * 319}
    # The arguments as sent are read for their names: their strings are not counted.
    assert masked(None, {"name": "n" * 320}, as_sent=True) == {"name": "n" * 320}


def test_a_call_too_long_to_show_is_not_read_to_its_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a call that holds more values than an example has characters is read to
    its end before its example is left out."""
    read: list[str] = []

    def _named(name: str) -> bool:
        read.append(name)
        return is_credential(name)

    monkeypatch.setattr("server.transport.arg_feedback.is_credential", _named)
    op = probe("probe.rotate", _RotateInput, _RotateOutput, _never_run)
    config = {f"k{n}": n for n in range(5_000)}
    arguments = {**IDENT, "password": _SECRET, "config": config}
    with pytest.raises(ValidationError) as refused:
        _RotateInput.model_validate(arguments)
    message, data = feedback(op, arguments, validation_errors(refused.value))
    assert "example" not in data and "example:" not in message
    assert set(read) <= {"password", "config", "user"}


def test_a_name_longer_than_an_example_is_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the name rule reads a name that no example has room for."""
    read: list[str] = []

    def _named(name: str) -> bool:
        read.append(name)
        return is_credential(name)

    monkeypatch.setattr("server.transport.arg_feedback.is_credential", _named)
    op = probe("probe.rotate", _RotateInput, _RotateOutput, _never_run)
    arguments = {**IDENT, "password": _SECRET, "config": {"aB" * 161: _SECRET}}
    with pytest.raises(ValidationError) as refused:
        _RotateInput.model_validate(arguments)
    message, data = feedback(op, arguments, validation_errors(refused.value))
    assert "example" not in data and "example:" not in message
    assert set(read) <= {"password", "config", "user"}
    assert masked(None, {"a" * 320: _SECRET}) == {"a" * 320: _SECRET}


def test_the_example_keeps_a_value_that_is_no_credential() -> None:
    """Fails when the example hides a Literal field that names a mode, a size in model
    tokens, or a number, a boolean, a null or an empty value under a credential's name."""
    model = _model("knowledge.source.add")
    call = {"name": "docs", "credential_mode": "connected", "credential": _SECRET}
    assert masked(model, call) == {**call, "credential": "…"}
    kept = {
        "token_budget": "500",
        "password": "",
        "secret": 0,
        "api_key": 1.5,
        "bearer": False,
        "token": None,
        "credentials": [],
        "cookie": {},
    }
    assert masked(model, kept) == kept


# A key as long as an error's path holds one, of the characters whose escaped forms are
# the longest, with a line break.
_WIDE_KEY = "\U0001f600" * 63 + "\n"


@pytest.mark.parametrize(
    ("loc", "msg", "line"),
    [
        (("tags", 0), "Input should be a valid string", "tags.0: Input should be a valid string"),
        (("filter", "a b-c"), "Field required", "filter.a b-c: Field required"),
        (("filter", "a\nb"), "Field required", "filter.'a\\nb': Field required"),
        (("rules",), "no rule a\r\nb", "rules: 'no rule a\\r\\nb'"),
        (("filter", _WIDE_KEY), "Field required", f"filter.{_WIDE_KEY!r}: Field required"),
        (("rules",), "é" * 499 + "\n", "rules: (name not shown)"),
        (
            ("filter", "team\u3164al\ufe0fpha"),
            "Field required",
            "filter.'team\\u3164al\\ufe0fpha': Field required",
        ),
        (("rules",), "no rule a\u034fb", "rules: 'no rule a\\u034fb'"),
    ],
    ids=[
        "names-and-indexes",
        "a-printable-key",
        "a-line-break-in-a-key",
        "a-line-break-in-the-message",
        "a-key-at-its-length-bound",
        "a-message-that-cannot-be-listed",
        "a-key-that-renders-as-nothing",
        "a-message-that-renders-as-nothing",
    ],
)
def test_an_error_is_one_line_of_the_text(loc: tuple[Any, ...], msg: str, line: str) -> None:
    """Fails when an error makes more than one line of the text, when a path or a
    message that holds a character that renders as nothing is written as it is, or when
    one whose characters all print and render is not."""
    op = OPERATIONS_BY_NAME["memory.get"]
    arguments = {"org": "o", "namespace": "n", "agent": "a", "memory_key": "k"}
    message, _ = feedback(op, arguments, [{"type": "invalid", "loc": loc, "msg": msg}])
    lines = message.splitlines()
    assert lines[:3] == [
        "memory.get: invalid arguments.",
        f"{line} [invalid]",
        "required: memory_key",
    ]
    assert [text.partition(":")[0] for text in lines[3:]] == ["optional"]


def test_an_unknown_key_is_written_as_a_quoted_name() -> None:
    """Fails when the `unknown` line writes a key that holds a character that renders as
    nothing as it is, or when the `unknown` field stops holding the key as sent."""
    op = OPERATIONS_BY_NAME["memory.get"]
    key = "memory_ke\u3164y2"
    message, data = feedback(op, {"org": "o", "namespace": "n", "agent": "a", key: "k"}, [])
    assert "unknown 'memory_ke\\u3164y2' — did you mean 'memory_key'?" in message.splitlines()
    assert key not in message
    assert data["unknown"] == {key: "memory_key"}


def test_hidden_and_filled_identity_fields_are_never_named() -> None:
    for op in OPERATIONS_BY_NAME.values():
        names = set(required_args(op)) | set(optional_args(op))
        asked = {"namespace"} if arg_check.asks_namespace(op.name) else set()
        assert not names & (IDENTITY_KEYS - asked), op.name
        for n in names:
            extra = op.input_model.model_fields[n].json_schema_extra
            assert not (isinstance(extra, dict) and extra.get("x-mcp-hidden")), (op.name, n)


def test_guesses_skip_a_nested_value_that_is_not_an_object() -> None:
    assert guesses(_model("memory.apply"), {"target": "k"}) == {}


def test_deep_nested_misspelling_suggests_and_unknown_key_omits_example() -> None:
    msg, data = _fail(
        "memory.apply",
        {
            "target": {"filter": {"key_prefix": "notes/", "tag_any": ["stale"]}},
            "action": "expire",
            "reason": "Retire stale notes",
            "limit": 100,
            "expire": {"ttl_seconds": 60},
        },
    )
    assert "target.filter.tag_any: Extra inputs are not permitted" in msg
    assert "'target.filter.tag_any' — did you mean 'target.filter.tags_any'?" in msg
    assert data["unknown"] == {"target.filter.tag_any": "target.filter.tags_any"}
    assert data["example"]["target"]["filter"] == {
        "key_prefix": "notes/",
        "tags_any": ["stale"],
    }

    msg_unknown, data_unknown = _fail(
        "memory.apply",
        {
            "target": {"filter": {"key_prefix": "notes/", "protected": False}},
            "action": "expire",
            "reason": "Retire stale notes",
            "limit": 100,
            "expire": {"ttl_seconds": 60},
        },
    )
    assert "target.filter.protected: Extra inputs are not permitted" in msg_unknown
    assert data_unknown["unknown"] == {"target.filter.protected": None}
    assert "example" not in data_unknown

    msg_label, data_label = _fail(
        "memory.apply",
        {
            "target": {"keys": ["notes/a"]},
            "action": "label",
            "reason": "Drop tag",
            "label": {"tags": ["keep"], "op": "remove"},
        },
    )
    assert "label.op: Extra inputs are not permitted" in msg_label
    assert data_label["unknown"] == {"label.op": None}
    assert "example" not in data_label

    conflict = {
        "target": {"filter": {"tags_any": ["a"], "tag_any": ["b"]}},
        "action": "delete",
        "reason": "r",
        "limit": 10,
    }
    near = guesses(_model("memory.apply"), conflict)
    assert near == {"target.filter.tag_any": "target.filter.tags_any"}
    assert example(OPERATIONS_BY_NAME["memory.apply"], conflict, near) is None


# ----------------------------------------- a repository reference in the example

# A made-up clone URL with user info, and the same URL as an op reads it.
_CLONE_URL = "https://ci:made-up@git.example/acme/api.git"
_URL_READ = "https://git.example/acme/api.git"


@pytest.mark.parametrize("loom_op", [False, True], ids=["listed-tool", "wrapper-tool"])
def test_the_example_over_the_endpoint_shows_a_repository_reference_as_it_is_read(
    monkeypatch: pytest.MonkeyPatch, loom_op: bool
) -> None:
    """Fails when `POST /mcp` answers a `code.why` call that left out `end_line`, sent by
    the op's listed tool or through `loom_op`, with an example that holds a part of the
    user info of the URL sent as `repo`, in the text or in `structuredContent`, or with
    the line that says a value is hidden: the reference is shown as the op reads it. The
    422 of the same call over HTTP holds no part of the value."""
    op = dataclasses.replace(OPERATIONS_BY_NAME["code.why"], handler=_never_run)
    transports = wire(monkeypatch, [op])

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return dict(IDENT)

    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    arguments = {"repo": _CLONE_URL, "path": "src/a.py", "start_line": 1}
    response = transports.frames(op, arguments, batch=False, loom_op=loom_op)
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is True
    shown = {"repo": _URL_READ, "path": "src/a.py", "start_line": 1, "end_line": 1}
    assert result["structuredContent"]["example"] == shown
    text = result["content"][0]["text"]
    assert _from_example(text)[0] == f"example: {json.dumps(shown)}"
    assert HIDDEN_VALUE_LINE not in text
    answered = json.dumps(response.json())
    assert "made-up" not in answered and "ci:" not in answered
    over_http = transports.post(op, arguments)
    assert over_http.status_code == 422
    assert "made-up" not in over_http.text and "git.example" not in over_http.text


@pytest.mark.parametrize(
    "arguments",
    [
        {"repo": _CLONE_URL, "path": "src/a.py", "start_line": 1, "endline": 9},
        {"repo_url": _CLONE_URL, "path": "src/a.py", "start_line": 1, "endline": 9},
    ],
    ids=["another-key-corrected", "its-own-key-corrected"],
)
def test_a_corrected_call_shows_a_repository_reference_as_it_is_read(
    arguments: dict[str, Any],
) -> None:
    """Fails when the example that corrects a misspelled key holds a part of the user info
    of a URL sent as `repo`, or sent under a misspelled name the example corrects to
    `repo`, or is followed by the line that says a value is hidden."""
    message, data = _fail("code.why", arguments)
    shown = {"repo": _URL_READ, "path": "src/a.py", "start_line": 1, "end_line": 9}
    assert data["example"] == shown
    assert _from_example(message) == [f"example: {json.dumps(shown)}"]
    assert "made-up" not in message and "made-up" not in json.dumps(data)


def _reference_calls(
    model: type[BaseModel], seen: frozenset[type[BaseModel]]
) -> Iterator[tuple[str, dict[str, Any]]]:
    """(`Model.field`, a call) for each field of `model`, at any depth, that the registry
    guard lists as read by the rule (`TYPED_FIELDS`), with the made-up URL there: alone,
    or as the one item of a list field. A field of a nested model is sent in an object
    or, where the model is a list's item, in an array of one."""
    for name, info in model.model_fields.items():
        if f"{model.__name__}.{name}" in TYPED_FIELDS:
            in_list = "list[" in str(info.annotation)
            yield f"{model.__name__}.{name}", {name: [_CLONE_URL] if in_list else _CLONE_URL}
        for sub in models_in(info.annotation):
            if sub in seen:
                continue
            for field, call in _reference_calls(sub, seen | {sub}):
                yield field, {name: [call] if "list[" in str(info.annotation) else call}


def test_no_op_input_shows_the_user_info_of_a_repository_reference_in_an_example() -> None:
    """Fails when the example would show a part of the user info of a URL under a field
    of a registered op's input, at any depth, that the op reads by the rule, or when a
    field the registry guard lists is not reached here. A credential beside it is still
    hidden, and the call as sent is not changed."""
    reached: set[str] = set()
    for op in OPERATIONS_BY_NAME.values():
        for field, call in _reference_calls(op.input_model, frozenset({op.input_model})):
            reached.add(field)
            shown = json.dumps(masked(op.input_model, call))
            assert "made-up" not in shown and "ci:" not in shown, (op.name, call)
            assert _URL_READ in shown, (op.name, call)
    assert reached == TYPED_FIELDS
    call = {"repos": [_CLONE_URL, 7], "token": _SECRET}
    assert masked(_model("code.repos"), call) == {"repos": [_URL_READ, 7], "token": "…"}
    assert call == {"repos": [_CLONE_URL, 7], "token": _SECRET}


def test_a_reference_as_sent_is_not_read_before_its_key_is_corrected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the read of the arguments as sent, which counts no character of a
    string, hands a string to the rule: a value of any length would be read whole."""
    read: list[str] = []

    def _read(value: str) -> str:
        read.append(value)
        return value

    monkeypatch.setattr(arg_feedback, "without_user_info", _read)
    call = {"repo": _CLONE_URL, "repos": [_CLONE_URL]}
    assert masked(_model("code.repos"), call, as_sent=True) == call
    assert read == []
    with pytest.raises(TooLongToShow):
        masked(_model("code.repos"), {"repo": "https://ci:" + "made-up" * 60 + "@git.example/a/b"})
    assert read == []


# ------------------------------------------- a legal hold target in the example

# Made-up targets, a repository and a document, and the two as an example shows them.
_HOLD_TARGETS = [
    {"kind": "repository", "value": _CLONE_URL},
    {"kind": "document", "value": "https://ci:made-up@git.example/acme/api"},
]
_TARGETS_SHOWN = '[{"kind": "repository", "value": "…"}, {"kind": "document", "value": "…"}]'


@pytest.mark.parametrize(
    ("op_name", "arguments", "shown"),
    [
        (
            "knowledge.legal_hold.place",
            {"targets": _HOLD_TARGETS},
            f'{{"targets": {_TARGETS_SHOWN}, "reason": "…"}}',
        ),
        (
            "knowledge.legal_hold.get",
            {"if_removed": _HOLD_TARGETS},
            f'{{"if_removed": {_TARGETS_SHOWN}, "hold_id": "…"}}',
        ),
        (
            "knowledge.legal_hold.place",
            {"targets": _HOLD_TARGETS, "reson": "Matter 14"},
            f'{{"targets": {_TARGETS_SHOWN}, "reason": "Matter 14"}}',
        ),
        (
            "knowledge.legal_hold.place",
            {"target": _HOLD_TARGETS, "reason": "Matter 14"},
            f'{{"targets": {_TARGETS_SHOWN}, "reason": "Matter 14"}}',
        ),
        (
            "knowledge.legal_hold.place",
            {"targets": [{"kind": "document", "value": "https://git.example/" + "a" * 2028}]},
            '{"targets": [{"kind": "document", "value": "…"}], "reason": "…"}',
        ),
    ],
    ids=[
        "place-without-reason",
        "get-without-hold-id",
        "another-key-corrected",
        "its-own-key-corrected",
        "a-value-at-the-bound",
    ],
)
def test_the_example_shows_a_placeholder_for_the_value_of_a_legal_hold_target(
    op_name: str, arguments: dict[str, Any], shown: str
) -> None:
    """Fails when the example of a refused legal hold call shows the value of a target,
    in the text or in the typed parts, as the caller wrote the key or as the example
    corrects it, when a target's `kind` loses its value, when a value of the longest
    length the field takes leaves the example out, or when the line that says a value is
    hidden is missing or there twice."""
    message, data = _fail(op_name, arguments)
    assert _from_example(message) == [f"example: {shown}", HIDDEN_VALUE_LINE]
    assert message.count(HIDDEN_VALUE_LINE) == 1
    assert data["example"] == json.loads(shown)
    answered = message + json.dumps(data)
    assert not [part for part in ("made-up", "ci:", "git.example") if part in answered]


@pytest.mark.parametrize("loom_op", [False, True], ids=["listed-tool", "wrapper-tool"])
def test_the_example_over_the_endpoint_shows_a_placeholder_for_the_value_of_a_legal_hold_target(
    monkeypatch: pytest.MonkeyPatch, loom_op: bool
) -> None:
    """Fails when `POST /mcp` answers a `knowledge.legal_hold.place` call that left out
    `reason`, sent by the op's listed tool or through `loom_op`, with an example that
    shows the value of a target, in the text or in `structuredContent`, or without the
    line that says a value is hidden."""
    op = dataclasses.replace(OPERATIONS_BY_NAME["knowledge.legal_hold.place"], handler=_never_run)
    transports = wire(monkeypatch, [op])

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return dict(IDENT)

    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    response = transports.frames(op, {"targets": _HOLD_TARGETS}, batch=False, loom_op=loom_op)
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is True
    shown = f'{{"targets": {_TARGETS_SHOWN}, "reason": "…"}}'
    assert result["structuredContent"]["example"] == json.loads(shown)
    text = result["content"][0]["text"]
    assert _from_example(text)[:2] == [f"example: {shown}", HIDDEN_VALUE_LINE]
    assert text.count(HIDDEN_VALUE_LINE) == 1
    answered = json.dumps(response.json())
    assert not [part for part in ("made-up", "ci:", "git.example") if part in answered]


def _marked_calls(
    model: type[BaseModel], seen: frozenset[type[BaseModel]]
) -> Iterator[tuple[str, dict[str, Any]]]:
    """(`Model.field`, a call) for each field of `model`, at any depth, whose metadata
    holds `EXAMPLE_HIDDEN`, with the made-up URL there. A field of a nested model is sent
    in an object or, where the model is a list's item, in an array of one."""
    for name, info in model.model_fields.items():
        if any(mark is EXAMPLE_HIDDEN for mark in info.metadata):
            yield f"{model.__name__}.{name}", {name: _CLONE_URL}
        for sub in models_in(info.annotation):
            if sub in seen:
                continue
            for field, call in _marked_calls(sub, seen | {sub}):
                yield field, {name: [call] if "list[" in str(info.annotation) else call}


def test_the_fields_an_example_hides_by_their_mark_are_the_legal_hold_targets() -> None:
    """Fails when a field of a registered op's input, at any depth, carries
    `EXAMPLE_HIDDEN` and is not the value of a legal hold target, when one of the four
    target lists does not reach that field, or when the example would show a value sent
    there."""
    reached: set[str] = set()
    for op in OPERATIONS_BY_NAME.values():
        for field, call in _marked_calls(op.input_model, frozenset({op.input_model})):
            assert field == "HoldTargetInput.value", (op.name, field)
            (under,) = call
            reached.add(f"{op.input_model.__name__}.{under}")
            assert masked(op.input_model, call) == {under: [{"value": "…"}]}, (op.name, call)
    assert reached == {
        "KnowledgeLegalHoldPlaceInput.targets",
        "KnowledgeLegalHoldUpdateInput.add_targets",
        "KnowledgeLegalHoldUpdateInput.remove_targets",
        "KnowledgeLegalHoldGetInput.if_removed",
    }


def test_a_legal_hold_target_keeps_what_its_example_does_not_hide() -> None:
    """Fails when the example hides an empty value or a target's `kind`, shows a
    credential sent beside the value, or changes the call as sent, when a call with more
    members than an example has characters gets one, or when the schema of a target's
    value holds a key beside its type, its bounds and its title."""
    call = {
        "targets": [
            {"kind": "source", "value": ""},
            {"kind": "repository", "value": _CLONE_URL, "token": _SECRET},
        ]
    }
    as_sent = copy.deepcopy(call)
    empty, beside = masked(_model("knowledge.legal_hold.place"), call)["targets"]
    assert empty == {"kind": "source", "value": ""}
    assert beside["kind"] == "repository" and beside["token"] == "…"
    assert call == as_sent
    message, data = _fail(
        "knowledge.legal_hold.place", {"targets": [{"kind": "source", "value": "docs"}] * 320}
    )
    assert "example" not in data and "example:" not in message
    assert HoldTargetInput.model_json_schema()["properties"]["value"] == {
        "maxLength": 2048,
        "minLength": 1,
        "title": "Value",
        "type": "string",
    }


# ---------------------------------------------------- over the MCP transport


def _patched(monkeypatch: pytest.MonkeyPatch, tool: str, ran: list[Any]) -> None:
    async def _handler(inp: Any) -> Any:
        ran.append(inp)
        return {}

    monkeypatch.setitem(
        mcp_call.TOOLS_BY_NAME,
        tool,
        dataclasses.replace(mcp_call.TOOLS_BY_NAME[tool], handler=_handler),
    )

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return {"org": "o", "namespace": "n", "agent": "claude-code"}

    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    monkeypatch.setattr("server.transport.mcp_identity.caller_org", lambda auth: "o")


def test_validation_failure_is_a_tool_result_the_model_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = "loom_working_memory_append"
    ran: list[Any] = []
    _patched(monkeypatch, tool, ran)
    resp = asyncio.run(
        mcp_call._call_tool(1, {"name": tool, "arguments": {"separator": 3}}, auth=None)
    )
    result = resp["result"]
    assert result["isError"] is True and not ran
    text = result["content"][0]["text"]
    assert "addition: Field required" in text
    assert "separator:" in text
    assert "example:" not in text
    assert result["structuredContent"]["errors"]
    assert "example" not in result["structuredContent"]


def test_explicit_scope_does_not_get_a_scope_free_retry_example(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = "loom_memory_apply"
    ran: list[Any] = []
    _patched(monkeypatch, tool, ran)
    args = {
        "namespace": "team-b",
        "agent": "project-agent",
        "target": {"memory_keys": ["test/x/a"]},
        "action": "expire",
        "reason": "Retire obsolete examples",
        "expire": {"ttl_seconds": 60},
    }
    resp = asyncio.run(mcp_call._call_tool(1, {"name": tool, "arguments": args}, auth=None))
    result = resp["result"]
    assert result["isError"] is True and not ran
    assert "did you mean 'target.keys'?" in result["content"][0]["text"]
    assert "example:" not in result["content"][0]["text"]
    assert "example" not in result["structuredContent"]


@pytest.mark.parametrize("arguments", [{}, {"namespace": "tracker-acme"}])
def test_a_tracker_call_naming_its_namespace_keeps_the_retry_example(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]
) -> None:
    """A tracker op's `namespace` is an argument MCP asks for, not a scope its defaults
    fill, so naming it keeps the retry example, which carries it."""
    tool = "loom_tracker_flaky"
    ran: list[Any] = []
    _patched(monkeypatch, tool, ran)
    params = {"name": tool, "arguments": dict(arguments)}
    result = asyncio.run(mcp_call._call_tool(1, params, auth=None))["result"]
    assert result["isError"] is True and not ran
    namespace = arguments.get("namespace", "…")
    assert result["structuredContent"]["example"] == {"namespace": namespace, "test_name": "…"}


def test_a_refused_write_names_its_args(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = "loom_working_memory_delete"
    ran: list[Any] = []
    _patched(monkeypatch, tool, ran)
    resp = asyncio.run(
        mcp_call._call_tool(1, {"name": tool, "arguments": {"block": "loomcheck"}}, auth=None)
    )
    result = resp["result"]
    assert result["isError"] is True and not ran
    text = result["content"][0]["text"]
    assert "'block' → 'block_key'" in text and "optional: block_key" in text


_SET_CALL = {"org": "o", "namespace": "n", "agent": "a", "memory_key": "k"}


@pytest.mark.parametrize(
    ("key", "written"),
    [
        ("valu\u3164e", "'valu\\u3164e'"),
        ("va'lue", "'va\\x27lue'"),
        ('va"lue', "'va\\x22lue'"),
        ("value\u115f", "'value\\u115f'"),
    ],
    ids=[
        "a-character-that-renders-as-nothing",
        "a-quote-mark",
        "a-double-quote-mark",
        "a-filler-at-the-end",
    ],
)
def test_an_unknown_argument_is_named_as_a_quoted_name(key: str, written: str) -> None:
    """Fails when the refusal of a write writes an unknown key that holds a quote mark or
    a character that renders as nothing as it is, or when `ignored_args` or
    `did_you_mean` stops holding the key as sent."""
    op = OPERATIONS_BY_NAME["memory.set"]
    refused = arg_check.refusal(op, arg_check.ignored_block(op, {**_SET_CALL, key: "v"}))
    assert refused is not None
    message = refused["message"]
    assert written == quoted_name(key)
    assert message == (
        f"memory.set has no argument {written}; did you mean {written} → 'value'? "
        "Nothing was written."
    )
    assert strip_invisible(message) == message and '"' not in message
    assert refused["ignored_args"] == [key]
    assert refused["did_you_mean"] == {key: "value"}


def test_an_unknown_argument_too_long_to_quote_is_not_shown() -> None:
    """Fails when the refusal of a write holds an unknown key whose quoted form is past
    the bound on a listed name, or when `ignored_args` stops holding the key as sent."""
    op = OPERATIONS_BY_NAME["memory.set"]
    key = "value_" + "'" * 600
    refused = arg_check.refusal(op, arg_check.ignored_block(op, {**_SET_CALL, key: "v"}))
    assert refused is not None
    assert refused["message"] == (
        "memory.set has no argument (name not shown); did you mean "
        "(name not shown) → 'value'? Nothing was written."
    )
    assert refused["ignored_args"] == [key]
    assert refused["did_you_mean"] == {key: "value"}


# ------------------------------------------------------------ loom_op help


def test_help_rows_carry_optional_args() -> None:
    row = next(
        r
        for r in mcp_op.catalog("working_memory.append")["ops"]
        if r["op"] == "working_memory.append"
    )
    assert row["required"] == ["addition"]
    assert row["optional"] == ["block_key", "separator"]


def test_a_help_row_shows_a_nested_args_shape() -> None:
    row = next(r for r in mcp_op.catalog("memory.apply")["ops"] if r["op"] == "memory.apply")
    assert row["required"][0] == "target{keys|filter|search|rows}"


def test_an_unknown_op_answers_the_near_ops_with_their_args() -> None:
    req = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": {"op": "tracker.similiar"}},
    }
    _, resp = mcp_op.route(req, toolset=None, auth=None)
    assert resp is not None
    body = resp["result"]["structuredContent"]
    assert body["code"] == "UNKNOWN_OP" and body["did_you_mean"][0] == "tracker.similar"
    first = body["ops"][0]
    assert first["op"] == "tracker.similar" and "text" in first["optional"]


# ------------------------------------------------------------ lean results


def test_an_empty_top_level_list_stays_a_list() -> None:
    assert lean_result({"inboxes": []}, {}) == {"inboxes": []}
    # nested empties are still dropped
    assert lean_result({"items": [{"a": 1, "tags": []}]}, {}) == {"items": [{"a": 1}]}
    assert lean_result({"note": "", "meta": {}}, {}) == {}


def test_a_set_with_the_removed_await_verdict_is_served_and_names_it() -> None:
    """`await_verdict` waited for the per-write judge, which is gone: a client that still
    sends it is served, never refused, and told the argument was ignored."""
    from server.memory.api.models_crud import MemorySetInput

    op = OPERATIONS_BY_NAME["memory.set"]
    args = {"org": "o", "namespace": "n", "agent": "a", "memory_key": "k", "value": "v"}
    args["await_verdict"] = True
    assert arg_check.named_argument_error(op, args) is None
    MemorySetInput.model_validate(args)
    body = arg_check.response_body(op, args, {"version": 1})
    assert body["ignored_args"] == ["await_verdict"] and "did_you_mean" not in body
