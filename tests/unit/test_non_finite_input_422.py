"""A body a route's or an op's model refuses is a 422 that lists the errors a refusal
lists (`listed_errors`), never a 500 from the response encoder: a number JSON cannot
carry back (`1e400` parses to inf), a constraint that is not finite, a validator's
exception and a string UTF-8 cannot encode all answer 422, and no error has `input`."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field, ValidationError, field_validator

from server.core.errors import ERRORS_LISTED, register_exception_handler
from server.transport._common import validation_errors

_CANARY = "canary-value"


class _Limit(BaseModel):
    capacity: float = Field(ge=0, allow_inf_nan=False)


class _Above(BaseModel):
    level: float = Field(gt=float("-inf"))


class _Entry(BaseModel):
    name: str
    counts: list[int] = []
    note: str = ""

    @field_validator("note")
    @classmethod
    def _plain(cls, value: str) -> str:
        if value == "refused":
            raise ValueError("note is refused")
        return value


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    register_exception_handler(app)

    @app.post("/limit")
    def limit(body: _Limit) -> None:
        return None

    @app.post("/above")
    def above(body: _Above) -> None:
        return None

    @app.post("/entry")
    def entry(body: _Entry) -> None:
        return None

    return TestClient(app, raise_server_exceptions=False)


def _post(client: TestClient, path: str, body: Any) -> Any:
    """`body` as ASCII JSON (a lone surrogate travels as its escape), or bytes as they are."""
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return client.post(path, content=content, headers={"Content-Type": "application/json"})


def test_a_route_body_with_an_infinite_number_is_a_422(client: TestClient) -> None:
    r = _post(client, "/limit", b'{"capacity": 1e400}')
    assert r.status_code == 422
    assert r.json()["detail"] == [
        {
            "type": "finite_number",
            "loc": ["body", "capacity"],
            "msg": "Input should be a finite number",
        }
    ]


def test_a_registry_ops_validation_errors_for_an_infinite_number_hold_no_input() -> None:
    with pytest.raises(ValidationError) as e:
        _Limit.model_validate({"capacity": float("inf")})
    assert validation_errors(e.value) == [
        {"type": "finite_number", "loc": ["capacity"], "msg": "Input should be a finite number"}
    ]


def test_a_constraint_that_is_not_finite_is_listed_as_a_string(client: TestClient) -> None:
    """Fails when an error's `ctx` holds a number JSON cannot carry: the answer would be
    a 500."""
    refused = {
        "type": "greater_than",
        "msg": "Input should be greater than -inf",
        "ctx": {"gt": "-Infinity"},
    }
    r = _post(client, "/above", b'{"level": NaN}')
    assert r.status_code == 422
    assert r.json()["detail"] == [{**refused, "loc": ["body", "level"]}]
    with pytest.raises(ValidationError) as e:
        _Above.model_validate({"level": float("nan")})
    assert validation_errors(e.value) == [{**refused, "loc": ["level"]}]


def test_a_route_body_with_many_wrong_items_lists_the_first_errors(client: TestClient) -> None:
    """Fails when a route's own 422 lists more than `ERRORS_LISTED` errors."""
    r = _post(client, "/entry", {"name": "n", "counts": ["x"] * 30})
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert [error["loc"] for error in detail] == [
        ["body", "counts", index] for index in range(ERRORS_LISTED)
    ]
    assert all(set(error) == {"type", "loc", "msg"} for error in detail)


def test_a_route_body_422_holds_no_value_sent_beside_an_absent_field(client: TestClient) -> None:
    """Fails when an error of a route's own 422 carries `input`."""
    r = _post(client, "/entry", {"note": _CANARY})
    assert r.status_code == 422
    assert r.json()["detail"] == [
        {"type": "missing", "loc": ["body", "name"], "msg": "Field required"}
    ]
    assert _CANARY not in r.text


def test_a_route_body_refused_by_a_validator_has_its_message_and_no_ctx(
    client: TestClient,
) -> None:
    """Fails when the validator's exception, which is no scalar, is served under `ctx`."""
    r = _post(client, "/entry", {"name": "n", "note": "refused"})
    assert r.status_code == 422
    assert r.json()["detail"] == [
        {"type": "value_error", "loc": ["body", "note"], "msg": "Value error, note is refused"}
    ]


def test_a_route_body_with_a_string_utf8_cannot_encode_beside_an_absent_field_is_a_422(
    client: TestClient,
) -> None:
    """Fails when a route's own 422 does not name the absent field."""
    r = _post(client, "/entry", {"note": "v\ud800"})
    assert r.status_code == 422
    assert r.json()["detail"] == [
        {"type": "missing", "loc": ["body", "name"], "msg": "Field required"}
    ]
