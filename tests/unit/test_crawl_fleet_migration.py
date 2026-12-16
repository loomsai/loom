"""Crawl admission waits for the migration that supplies its authorization state."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from server.core.errors import OverloadedError
from server.knowledge.app import crawl_sources
from server.knowledge.domain.sources import KnowledgeSource

_CRAWL = crawl_sources._CRAWL_MIGRATION


def test_the_gate_names_the_crawl_migration() -> None:
    from server.core.paths import MIGRATIONS_DIR

    assert (MIGRATIONS_DIR / f"{_CRAWL}_workspace_crawl.sql").is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("supported", [_CRAWL - 2, _CRAWL - 1, _CRAWL])
async def test_registration_requires_the_crawl_migration_on_every_process(
    monkeypatch: pytest.MonkeyPatch, supported: int
) -> None:
    client = object()
    permit = object()
    scope = object()
    required_versions: list[int] = []
    validation = AsyncMock()

    async def fleet_at(ch: object, required: int) -> bool:
        assert ch is client
        required_versions.append(required)
        return supported >= required

    monkeypatch.setattr(crawl_sources, "get_client", lambda: client)
    monkeypatch.setattr(crawl_sources.crawl_authority, "scope", lambda _source: scope)
    monkeypatch.setattr(crawl_sources._Draft, "validate", validation)
    monkeypatch.setattr(
        crawl_sources.source_registration, "current_permit", AsyncMock(return_value=permit)
    )
    monkeypatch.setattr(crawl_sources.machines, "fleet_at", fleet_at)
    source = KnowledgeSource("org", "namespace", "name", "gdrive", "source")

    if supported < _CRAWL:
        with pytest.raises(OverloadedError, match="not every process enforces crawl authority"):
            await crawl_sources._draft(source, None)
        assert validation.await_count == 1
    else:
        draft = await crawl_sources._draft(source, None)
        assert draft.source is source and draft.permit is permit
        assert validation.await_count == 2
    assert required_versions == [_CRAWL]


@pytest.mark.asyncio
async def test_an_unreadable_scim_standing_refuses_a_crawl_op_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import login
    from server.core.errors import BackendUnavailableError, error_class

    monkeypatch.setattr(crawl_sources.request_work, "mark_mirrored", lambda: True)
    with pytest.raises(BackendUnavailableError) as refused:
        async with crawl_sources.private():
            raise login.SignInUnavailable()
    assert error_class(refused.value.code, refused.value.status_code)[1] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("raised", ["refused", "scim"])
async def test_remove_and_sync_refuse_without_a_server_error(
    monkeypatch: pytest.MonkeyPatch, raised: str
) -> None:
    from server.auth import login
    from server.core.errors import BackendUnavailableError, ValidationError

    async def permit(_scope: object, **_kwargs: object) -> object:
        if raised == "scim":
            raise login.SignInUnavailable()
        raise crawl_sources.source_registration.Refused()

    monkeypatch.setattr(crawl_sources.request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(crawl_sources.crawl_authority, "scope", lambda _source: object())
    monkeypatch.setattr(crawl_sources.source_registration, "current_permit", permit)
    source = KnowledgeSource(
        "org", "namespace", "name", "gdrive", "source", credential_mode="crawl"
    )
    expected = BackendUnavailableError if raised == "scim" else ValidationError
    with pytest.raises(expected):
        await crawl_sources.require_operator(source)
