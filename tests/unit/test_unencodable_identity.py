"""`unencodable_identity` names the identity field of a call's arguments that holds a
string UTF-8 cannot encode (a lone surrogate), for both transports to refuse before a
gate reads it. It judges strings only: a value of another type is the model's to refuse."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.errors import ValidationError
from server.operations.arguments import IDENTITY_KEYS
from server.transport.arg_check import unencodable_identity

LONE = "alice\ud800"


@pytest.mark.parametrize("field", sorted(IDENTITY_KEYS))
def test_each_identity_field_is_named_without_its_value(field: str) -> None:
    """Fails when a field is not checked, or the refusal echoes the string it refuses."""
    error = unencodable_identity({"org": "o", "namespace": "n", field: LONE})
    assert isinstance(error, ValidationError)
    detail = error.to_detail()
    assert detail["code"] == "VALIDATION_FAILED" and detail["field"] == field
    assert set(detail) == {"code", "message", "field"}
    assert f"`{field}`" in detail["message"] and "alice" not in detail["message"]
    detail["message"].encode("utf-8")
    assert error.status_code == 422


def test_the_first_field_in_alphabetical_order_is_named() -> None:
    """Fails when the answer depends on the order the arguments list the fields in."""
    error = unencodable_identity({"user_id": LONE, "session_id": LONE, "agent": LONE})
    assert error is not None and error.extra["field"] == "agent"


@pytest.mark.parametrize(
    "args",
    [
        None,
        [],
        "org",
        {},
        {"org": "o", "namespace": "n"},
        {"org": "o", "user_id": None, "session_id": 7, "agent": ["a"], "run_id": {"x": 1}},
        {"org": "clé", "namespace": "中文", "agent": "\U0001f600", "user_id": "-"},
        {"org": "o", "memory_key": LONE, "value": LONE},
    ],
    ids=[
        "null",
        "a list",
        "a string",
        "no field",
        "plain names",
        "values that are no strings",
        "non-ASCII names",
        "a key and content",
    ],
)
def test_arguments_with_no_such_identity_field_are_not_refused(args: Any) -> None:
    """Fails when the check refuses a call for a field it does not own: a non-object
    body, a value of another type, text that encodes, or a string outside the identity."""
    assert unencodable_identity(args) is None
