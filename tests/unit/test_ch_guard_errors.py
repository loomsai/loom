"""A guard's throwIf refusal is told apart from errors that only quote its SQL."""

from __future__ import annotations

import itertools
from typing import Any

import pytest
from clickhouse_connect.driver.common import ShowClickHouseErrors
from clickhouse_connect.driver.exceptions import DatabaseError

from server.core import pg, rmt_carry
from server.core.ch import DEADLINE_MESSAGE, FENCE_MESSAGE
from server.core.ch_errors import is_throw_if_refusal
from server.core.errors import BackendUnavailableError
from server.memory.store import records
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


class RefusingCH:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.sent: list[str] = []

    async def execute(self, sql: str, params: Any = None, settings: Any = None) -> None:
        self.sent.append(sql)
        raise self.error


async def _tombstone(monkeypatch: pytest.MonkeyPatch, ch: RefusingCH) -> None:
    async def deadline(_ch: Any) -> float:
        return 1_700_000_000.0

    monkeypatch.setattr(rmt_carry, "measured_send_deadline", deadline)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    await records.tombstone_kind_records(
        "o", "n", ["k"], schema="decision", version=7, live=[], ch=ch
    )


async def test_a_late_tombstone_becomes_a_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RefusingCH(server_error(f"{DEADLINE_MESSAGE}: while executing throwIf"))
    with pytest.raises(BackendUnavailableError, match="too late"):
        await _tombstone(monkeypatch, ch)
    assert len(ch.sent) == 1
    assert "throwIf(toUnixTimestamp64Milli(now64(3))" in ch.sent[0]


async def test_a_tombstone_error_echoing_the_guard_is_raised_as_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native = server_error(f"other. SQL: throwIf(1, '{DEADLINE_MESSAGE}')")
    with pytest.raises(type(native)) as caught:
        await _tombstone(monkeypatch, RefusingCH(native))
    assert caught.value is native
