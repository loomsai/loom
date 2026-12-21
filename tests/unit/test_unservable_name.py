"""`unservable_name` names the field of a call's arguments that no gate may read: an
identity field that holds a string UTF-8 cannot encode (a lone surrogate), or an org or a
namespace longer than a call may send, for both transports to refuse before a gate reads
it. It judges strings only: a value of another type is the model's to refuse."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.cell import ORG_MAX_BYTES
from server.core.errors import ValidationError
from server.core.naming import NAMESPACE_MAX_LEN
from server.operations.arguments import IDENTITY_KEYS
from server.transport._common import NAMESPACE_FIELDS
from server.transport.arg_check import ORG_FIELDS, unservable_name

LONE = "alice\ud800"


@pytest.mark.parametrize("field", sorted(IDENTITY_KEYS))
def test_each_identity_field_is_named_without_its_value(field: str) -> None:
    """Fails when a field is not checked, or the refusal echoes the string it refuses."""
    error = unservable_name({"org": "o", "namespace": "n", field: LONE})
    assert isinstance(error, ValidationError)
    detail = error.to_detail()
    assert detail["code"] == "VALIDATION_FAILED" and detail["field"] == field
    assert set(detail) == {"code", "message", "field"}
    assert f"`{field}`" in detail["message"] and "alice" not in detail["message"]
    detail["message"].encode("utf-8")
    assert error.status_code == 422


def test_the_first_field_in_alphabetical_order_is_named() -> None:
    """Fails when the answer depends on the order the arguments list the fields in."""
    error = unservable_name({"user_id": LONE, "session_id": LONE, "agent": LONE})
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
        {"org": "o" * ORG_MAX_BYTES, "from_org": "\U0001f600" * (ORG_MAX_BYTES // 4)},
        dict.fromkeys(NAMESPACE_FIELDS, ("N s/:\x00." * NAMESPACE_MAX_LEN)[:NAMESPACE_MAX_LEN]),
        {"namespace": ["n" * 200], "org": {"o": "o" * 5_000}, "to_namespace": 7},
        {"agent": "a" * 5_000, "base_namespace": "n" * 200, "namespaces": ["n" * 200]},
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
        "orgs at the bound",
        "namespaces at the bound, of mixed characters",
        "names that are no strings",
        "fields the check does not own",
    ],
)
def test_arguments_with_no_such_field_are_not_refused(args: Any) -> None:
    """Fails when the check refuses a call for a field it does not own, or for a name
    within its bound: a non-object body, a value of another type, text that encodes, a
    string outside the identity, an org of 2,048 bytes, a namespace of 128 characters
    that encode: of such a name the check judges the length alone."""
    assert unservable_name(args) is None


@pytest.mark.parametrize("field", NAMESPACE_FIELDS)
def test_a_namespace_past_the_bound_is_named_by_its_field_and_two_sizes(field: str) -> None:
    """Fails when a field that names one namespace is not bounded, or the refusal holds
    anything of the name: it reads the field, the length sent and the maximum."""
    error = unservable_name({"org": "o", field: "n" * (NAMESPACE_MAX_LEN + 1)})
    assert isinstance(error, ValidationError) and error.status_code == 422
    assert error.to_detail() == {
        "code": "VALIDATION_FAILED",
        "message": f"`{field}`: namespace name is 129 characters; the maximum is 128",
        "field": field,
    }


@pytest.mark.parametrize("field", ORG_FIELDS)
@pytest.mark.parametrize(
    ("org", "size"),
    [("o" * 2_049, 2_049), ("\U0001f600" * 513, 2_052), ("\ud800" * 683, 2_049)],
    ids=["bytes", "four-byte characters", "lone surrogates"],
)
def test_an_org_past_the_bound_is_named_by_its_field_and_two_sizes(
    field: str, org: str, size: int
) -> None:
    """Fails when an org is measured in characters, when a field that names one org is
    not bounded, or when measuring a lone surrogate raises: `from_org` is no identity
    field, so the bound is the first check to read one it holds."""
    error = unservable_name({field: org, "namespace": "n"})
    assert isinstance(error, ValidationError)
    if field == "org" and "\ud800" in org:  # an identity field: refused as unencodable
        assert error.extra["field"] == "org" and "lone surrogate" in error.message
        return
    told = f"org name is {size} bytes, longer than the 2048 bytes an org name may have"
    assert error.to_detail() == {
        "code": "VALIDATION_FAILED",
        "message": f"`{field}`: {told}",
        "field": field,
    }


def test_a_lone_surrogate_is_named_before_a_length() -> None:
    """Fails when the order of the two refusals depends on the arguments: an identity
    field UTF-8 cannot encode is named first, then an org, then a namespace."""
    past = {"namespace": "n" * 129, "from_org": "o" * 2_049, "to_namespace": "n" * 129}
    assert unservable_name({**past, "agent": LONE}).extra["field"] == "agent"  # type: ignore[union-attr]
    assert unservable_name(past).extra["field"] == "from_org"  # type: ignore[union-attr]
    del past["from_org"]
    assert unservable_name(past).extra["field"] == "namespace"  # type: ignore[union-attr]
