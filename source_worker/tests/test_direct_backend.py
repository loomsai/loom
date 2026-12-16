"""The reader's own guards: the credential never leaves in a read, and only approved
origins become citation links."""

from __future__ import annotations

import time
from typing import Any
from uuid import uuid4

import pytest
from loom_source_worker import direct_backend
from loom_source_worker.credential_store import CredentialRecord
from loom_source_worker.direct_backend import ApprovedProfile, _MCPReader
from loom_source_worker.mcp_client import MCPEvidence, MCPSourceConfig
from loom_source_worker.protocol import ConnectionBinding
from loom_source_worker.read_service import ReadFailure
from pydantic import SecretStr

_ENDPOINT = "https://source.example.test/mcp"
_TOKEN = "synthetic-upstream-token"
_DOC = "urn:fixture:doc"


class _Client:
    """Stands in for one MCP session; records each read."""

    item = MCPEvidence(_DOC, "https://docs.example.test/page", "Title", "text")
    reads: list[str] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> _Client:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def read(self, resource_id: str) -> MCPEvidence:
        _Client.reads.append(resource_id)
        return _Client.item


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> _MCPReader:
    monkeypatch.setattr(_Client, "reads", [])
    monkeypatch.setattr(_Client, "item", _Client.item)
    monkeypatch.setattr(direct_backend, "MCPSourceClient", _Client)
    profile = ApprovedProfile(
        MCPSourceConfig(_ENDPOINT, bearer_audience=_ENDPOINT),
        ("org",),
        link_origins=("https://docs.example.test",),
    )
    record = CredentialRecord(
        binding=ConnectionBinding(
            worker_id=uuid4(),
            org="org",
            owner="alice",
            connection_id=uuid4(),
            generation=1,
            profile_digest=profile.digest,
        ),
        auth="bearer",
        state="active",
        audience=_ENDPOINT,
        token=SecretStr(_TOKEN),
        expires_at=int(time.time()) + 60,
    )
    return _MCPReader(record, profile)


async def _allowed() -> None:
    return None


async def _read(reader: _MCPReader, resource_id: str = _DOC) -> Any:
    return await reader.read_exact(resource_id, authorize=_allowed, deadline=time.monotonic() + 5)


@pytest.mark.asyncio
async def test_an_approved_origin_becomes_the_citation_link(reader: _MCPReader) -> None:
    document = await _read(reader)
    assert document.source_link == "https://docs.example.test/page"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "uri", ["https://elsewhere.example.test/page", "http://docs.example.test/page", "urn:doc"]
)
async def test_any_other_origin_reads_without_a_link(reader: _MCPReader, uri: str) -> None:
    _Client.item = MCPEvidence(_DOC, uri, "Title", "text")
    document = await _read(reader)
    assert document.source_link is None and document.text == "text"


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["text", "title", "uri", "mime_type", "revision"])
async def test_a_reply_that_echoes_the_credential_is_unsupported(
    reader: _MCPReader, field: str
) -> None:
    base = {"resource_id": _DOC, "uri": "https://docs.example.test/page", "title": "Title"}
    _Client.item = MCPEvidence(**{**base, "text": "text", field: f"leak {_TOKEN}"})
    with pytest.raises(ReadFailure, match="^unsupported$"):
        await _read(reader)


@pytest.mark.asyncio
async def test_a_resource_id_holding_the_credential_reaches_no_upstream(
    reader: _MCPReader,
) -> None:
    with pytest.raises(ReadFailure, match="^denied$"):
        await _read(reader, f"urn:fixture:{_TOKEN}")
    assert _Client.reads == []


@pytest.mark.asyncio
async def test_an_anonymous_record_on_a_bearer_profile_reaches_no_upstream(
    reader: _MCPReader,
) -> None:
    anonymous = reader.record.model_copy(
        update={"auth": "anonymous", "audience": None, "token": None, "expires_at": None}
    )
    with pytest.raises(ReadFailure, match="^denied$"):
        await _read(_MCPReader(anonymous, reader.profile))
    assert _Client.reads == []


@pytest.mark.asyncio
async def test_a_token_for_another_audience_reaches_no_upstream(reader: _MCPReader) -> None:
    elsewhere = reader.record.model_copy(update={"audience": "https://other.example.test/mcp"})
    with pytest.raises(ReadFailure, match="^denied$"):
        await _read(_MCPReader(elsewhere, reader.profile))
    assert _Client.reads == []
