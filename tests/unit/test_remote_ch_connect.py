"""The one client builder for another ClickHouse sends `readonly = 2` by default and none
when asked, opens no session, and fixes no transport setting on the client; a failure
against such a ClickHouse is read from the driver's exception type and code, never its
text."""

from __future__ import annotations

from typing import Any

import aiohttp
import clickhouse_connect
import pytest
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

from server.core.remote_ch import connect, failure


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def get_async_client(**kwargs: Any) -> object:
        calls.append(kwargs)
        return object()

    monkeypatch.setattr(clickhouse_connect, "get_async_client", get_async_client)
    return calls


async def _connect(**kw: Any) -> None:
    await connect(
        "db.example.com",
        address="203.0.113.10",
        port=8443,
        secure=True,
        database="default",
        user="reader",
        password="p",
        client_name="probe",
        send_receive_timeout=10,
        **kw,
    )


async def test_the_default_sends_readonly_2(built: list[dict[str, Any]]) -> None:
    await _connect(query_settings={"max_execution_time": 5})
    assert built[0]["settings"] == {"readonly": 2, "max_execution_time": 5}
    assert built[0]["host"] == "203.0.113.10" and built[0]["server_host_name"] == "db.example.com"
    assert "transport_settings" not in built[0]
    # Statements sent at once on one client never wait on a session's lock.
    assert built[0]["autogenerate_session_id"] is False


async def test_readonly_none_sends_none(built: list[dict[str, Any]]) -> None:
    await _connect(readonly=None)
    assert built[0]["settings"] == {}
    assert "transport_settings" not in built[0]


def _transport_error(cause: BaseException) -> OperationalError:
    e = OperationalError("Network Error: reader@203.0.113.10")
    e.__cause__ = cause
    return e


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (TimeoutError(), "unreachable"),
        (DatabaseError("Code: 516. reader: bad password", code=516), "auth"),
        (DatabaseError("Code: 192. unknown user reader", code=192), "auth"),
        (_transport_error(aiohttp.ClientConnectionError("refused")), "unreachable"),
        (_transport_error(TimeoutError()), "unreachable"),
        (OperationalError("HTTP driver received HTTP status 502"), None),
        (DatabaseError("Code: 60. unknown table", code=60), None),
        (RuntimeError("reader:s3cret@203.0.113.10"), None),
    ],
)
def test_a_failure_is_read_from_its_type_and_code(error: BaseException, kind: str | None) -> None:
    assert failure(error) == kind
