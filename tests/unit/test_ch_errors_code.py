"""One parse of the `Code: <n>.` a ClickHouse server error carries."""

from __future__ import annotations

from clickhouse_connect.driver.exceptions import DatabaseError, DataError

from server.core.ch_errors import error_code, error_name, is_too_many_queries, refused_a_row


def test_error_code_reads_the_server_code_or_none() -> None:
    assert error_code(RuntimeError("Code: 60. DB::Exception: Table loom.x does not exist")) == 60
    assert error_code("HTTPDriver received Code: 159. Timeout exceeded") == 159
    assert error_code(RuntimeError("code: 159, no server code")) is None
    assert error_code(ValueError("")) is None


def test_error_name_reads_the_name_before_the_version_or_none() -> None:
    cloud = "Code: 36. DB::Exception: Invalid password. (BAD_ARGUMENTS) (version 26.10.2.93)"
    assert error_name(RuntimeError(cloud)) == "BAD_ARGUMENTS"
    assert (
        error_name("Code: 60. DB::Exception: Table loom.x does not exist (UNKNOWN_TABLE)") is None
    )
    assert error_name(ValueError("")) is None
    nested = (
        "Code: 279. DB::Exception: All connection tries failed. Log: Code: 210. Refused "
        "(NETWORK_ERROR) (version 26.10.2.93). (ALL_CONNECTION_TRIES_FAILED) (version 26.10.2.93)"
    )
    assert (error_code(nested), error_name(nested)) == (279, "ALL_CONNECTION_TRIES_FAILED")


def test_too_many_queries_is_the_drivers_error_with_that_code_only() -> None:
    busy = "Code: 202. DB::Exception: Too many simultaneous queries. Maximum: 100"
    assert is_too_many_queries(DatabaseError(busy))
    # Another error that quotes the text is not ClickHouse's answer.
    assert not is_too_many_queries(RuntimeError(busy))
    assert not is_too_many_queries(DatabaseError("Code: 242. DB::Exception: Table is readonly"))


def test_a_row_refusal_is_a_value_the_driver_or_the_server_refused() -> None:
    assert refused_a_row(DataError("Unable to create native array for column `c`"))
    assert refused_a_row(DatabaseError("Code: 321. DB::Exception: Value out of range"))
    # Refusals every insert meets: a missing grant, a dropped column, a read-only user.
    assert not refused_a_row(DatabaseError("Code: 497. DB::Exception: Not enough privileges"))
    assert not refused_a_row(DatabaseError("Code: 16. DB::Exception: No such column"))
    assert not refused_a_row(DatabaseError("Code: 164. DB::Exception: Cannot execute query"))
    assert not refused_a_row(ValueError("Code: 321. quoted, not ClickHouse's answer"))
