"""A guard's throwIf refusal is told apart from errors that only quote its SQL."""

from __future__ import annotations

import itertools
from typing import Any

import pytest
from clickhouse_connect.driver.common import ShowClickHouseErrors
from clickhouse_connect.driver.exceptions import DatabaseError

from server.core.ch import DEADLINE_MESSAGE, FENCE_MESSAGE
from server.core.ch_errors import is_throw_if_refusal
from server.settings import settings
from tests.unit.ch_fake import chdb_error, server_error

GUARDS = [FENCE_MESSAGE, DEADLINE_MESSAGE]


def _refusal(guard: str) -> str:
    return f"Code: 395. DB::Exception: {guard}"


@pytest.mark.parametrize(
    ("guard", "detail", "retried", "with_header", "ending"),
    itertools.product(
        GUARDS, [True, "scrub"], [False, True], [True, False], [".", ": while executing throwIf"]
    ),
)
def test_every_shape_of_a_native_refusal_is_recognized(
    guard: str, detail: ShowClickHouseErrors, retried: bool, with_header: bool, ending: str
) -> None:
    message = f"{guard}{ending} (FUNCTION_THROW_IF_VALUE_IS_NON_ZERO) (version 26.2.1)"
    error = server_error(message, with_header=with_header, detail=detail, retried=retried)
    assert is_throw_if_refusal(error, guard)


@pytest.mark.parametrize(
    ("guard", "ending"), itertools.product(GUARDS, [".", ": while executing 'FUNCTION throwIf'."])
)
def test_the_chdb_backends_refusal_is_recognized(
    guard: str, ending: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Loom Lite: the engine's own error, which the chDB backend raises unprefixed.
    error = chdb_error(f"{guard}{ending} (FUNCTION_THROW_IF_VALUE_IS_NON_ZERO)")
    assert not is_throw_if_refusal(error, guard)
    monkeypatch.setattr(settings, "storage", "chdb")
    assert is_throw_if_refusal(error, guard)


@pytest.mark.parametrize("guard", GUARDS)
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(lambda g: server_error(f"other SQL: {g}"), id="other_throw"),
        pytest.param(lambda g: server_error(f"other SQL: {_refusal(g)}"), id="nested_code"),
        pytest.param(lambda g: server_error(f"x. SQL: throwIf(1, '{g}')", code=60), id="echoed_60"),
        pytest.param(lambda g: server_error(f"{g}.", code=60), id="wrong_code"),
        pytest.param(lambda g: server_error(f"{g}.", body_code=60), id="wrong_body_code"),
        pytest.param(lambda g: server_error(f"{g}post."), id="suffix"),
        pytest.param(lambda g: server_error(f"{g} extra."), id="extra_word"),
        pytest.param(lambda g: server_error(g), id="no_ending"),
        pytest.param(lambda g: server_error(g, detail="scrub"), id="no_ending_scrubbed"),
        pytest.param(lambda g: RuntimeError(str(server_error(f"{g}."))), id="untyped"),
        pytest.param(lambda g: DatabaseError(f"x {_refusal(g)}.", code=395), id="text_before"),
        pytest.param(lambda g: DatabaseError(f"{_refusal(g)}.", code=395), id="no_driver_prefix"),
        pytest.param(lambda g: server_error(f"{g}.", detail=False), id="generic"),
        pytest.param(lambda g: DatabaseError("", code=395), id="empty"),
        pytest.param(lambda g: server_error("rmt carry"), id="truncated"),
        pytest.param(
            lambda g: server_error(f"other SQL: {_refusal(g)}", with_header=False),
            id="missing_header_other",
        ),
    ],
)
def test_an_error_that_only_resembles_a_refusal_is_not_one(guard: str, error: Any) -> None:
    assert not is_throw_if_refusal(error(guard), guard)


@pytest.mark.parametrize("guard", GUARDS)
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(lambda g: chdb_error(f"other SQL: {g}"), id="other_throw"),
        pytest.param(lambda g: chdb_error(f"other SQL: {_refusal(g)}"), id="nested_code"),
        pytest.param(lambda g: chdb_error(f"{g}.", code=60), id="wrong_code"),
        pytest.param(lambda g: DatabaseError(f"x {_refusal(g)}.", code=395), id="text_before"),
    ],
)
def test_on_chdb_an_error_that_only_resembles_a_refusal_is_not_one(
    guard: str, error: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "storage", "chdb")
    assert not is_throw_if_refusal(error(guard), guard)
