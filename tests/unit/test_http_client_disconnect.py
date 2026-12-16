"""A caller that closes the connection before its body arrives is not an invalid request.

Starlette raises `ClientDisconnect` from `request.body()` when the socket closes
mid-read. The ledger row for it carries its own code, so a burst of aborted hook
requests reads as lost connections, not as a client sending bad JSON, and it is
counted as the client's, not the server's, in the SLI classes.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from starlette.requests import ClientDisconnect

from server.observability import sli
from server.operations.registry import OPERATIONS_BY_NAME


@pytest.mark.asyncio
async def test_a_disconnect_while_reading_the_body_is_not_validation_failed(monkeypatch) -> None:
    from server.transport import http

    emit = Mock()
    monkeypatch.setattr(http, "_emit_event", emit)
    request = Mock(body=AsyncMock(side_effect=ClientDisconnect()))
    with pytest.raises(HTTPException) as refused:
        await http._parse_body(OPERATIONS_BY_NAME["memory.get"], request, "r")
    assert refused.value.detail["code"] == "CLIENT_DISCONNECTED"
    assert emit.call_args.kwargs["error_code"] == "CLIENT_DISCONNECTED"
    assert isinstance(emit.call_args.kwargs["error"], ClientDisconnect)


@pytest.mark.asyncio
async def test_a_body_that_is_not_json_is_still_validation_failed(monkeypatch) -> None:
    from server.transport import http

    emit = Mock()
    monkeypatch.setattr(http, "_emit_event", emit)
    request = Mock(body=AsyncMock(return_value=b"{bad json"))
    with pytest.raises(HTTPException) as refused:
        await http._parse_body(OPERATIONS_BY_NAME["memory.get"], request, "r")
    assert refused.value.detail["code"] == "VALIDATION_FAILED"
    assert emit.call_args.kwargs["error_code"] == "VALIDATION_FAILED"


def test_a_disconnect_counts_as_the_clients_failure() -> None:
    assert sli.status_class(False, "CLIENT_DISCONNECTED", None) == "client"
