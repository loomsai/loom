from unittest.mock import AsyncMock

import pytest

from server.auth import context
from server.auth.authz import CachedGate
from server.auth.jwt import AuthInfo
from server.core import grant_cache
from server.core.errors import AuthInsufficientError, BackendUnavailableError
from server.identity.api.models import NamespaceListAccessibleInput
from server.identity.app.namespace_membership import handle_namespace_list_accessible
from server.operations.base import Role, grant_rank


@pytest.mark.asyncio
async def test_scoped_lists_only_its_effective_roles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = AuthInfo(
        subject="alice",
        org="dev",
        namespaces=("demo",),
        roles=(Role.ADMIN,),
        ns_roles=(("demo", "writer"),),
        is_service_account=False,
    )

    grants = grant_cache.GrantMap(ranks={"demo": grant_rank("admin"), "local": grant_rank("admin")})

    monkeypatch.setattr(context, "current_auth", lambda: auth)
    monkeypatch.setattr(grant_cache, "grant_map", AsyncMock(return_value=grants))

    result = await handle_namespace_list_accessible(NamespaceListAccessibleInput(org="dev"))

    assert result.model_dump() == {
        "rows": [{"namespace": "demo", "role": "writer"}],
        "wildcard_role": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "write_namespaces", "expected_role"),
    [
        (Role.ADMIN, (), "admin"),
        (Role.WRITER, (), "writer"),
        (Role.VIEWER, (), "viewer"),
        (Role.ADMIN, ("*",), "admin"),
        (Role.WRITER, ("*",), "writer"),
        (Role.VIEWER, ("*",), "viewer"),
    ],
)
async def test_wildcard_token_reports_its_default_role(
    monkeypatch: pytest.MonkeyPatch,
    role: Role,
    write_namespaces: tuple[str, ...],
    expected_role: str,
) -> None:
    auth = AuthInfo(
        subject="alice",
        org="dev",
        namespaces=("*",),
        roles=(role,),
        write_namespaces=write_namespaces,
        is_service_account=False,
    )

    monkeypatch.setattr(context, "current_auth", lambda: auth)
    monkeypatch.setattr(context, "resolve_my_namespaces", AsyncMock(return_value=[]))

    result = await handle_namespace_list_accessible(NamespaceListAccessibleInput(org="dev"))

    assert result.model_dump() == {
        "rows": [],
        "wildcard_role": expected_role,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("resolved_namespaces", "write_namespaces"),
    [
        ([], ("demo",)),
        (["demo"], ("demo",)),
        ([], ("demo", "demo")),
    ],
)
async def test_wildcard_token_lists_its_writable_namespace(
    monkeypatch: pytest.MonkeyPatch,
    resolved_namespaces: list[str],
    write_namespaces: tuple[str, ...],
) -> None:
    auth = AuthInfo(
        subject="alice",
        org="dev",
        namespaces=("*",),
        roles=(Role.WRITER,),
        write_namespaces=write_namespaces,
        is_service_account=False,
    )

    monkeypatch.setattr(context, "current_auth", lambda: auth)
    monkeypatch.setattr(
        context, "resolve_my_namespaces", AsyncMock(return_value=resolved_namespaces)
    )
    monkeypatch.setattr(
        grant_cache, "grant_map", AsyncMock(return_value=grant_cache.GrantMap(ranks={}))
    )

    result = await handle_namespace_list_accessible(NamespaceListAccessibleInput(org="dev"))

    assert result.model_dump() == {
        "rows": [{"namespace": "demo", "role": "writer"}],
        "wildcard_role": "viewer",
    }


@pytest.mark.asyncio
async def test_list_accessible_requires_authentication(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(context, "current_auth", lambda: None)

    with pytest.raises(AuthInsufficientError):
        await handle_namespace_list_accessible(NamespaceListAccessibleInput(org="dev"))


@pytest.mark.asyncio
async def test_list_accessible_propagates_role_lookup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = AuthInfo(
        subject="alice",
        org="dev",
        namespaces=("demo",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )

    monkeypatch.setattr(context, "current_auth", lambda: auth)
    monkeypatch.setattr(context, "resolve_my_namespaces", AsyncMock(return_value=["demo"]))
    monkeypatch.setattr(
        CachedGate,
        "admits",
        AsyncMock(side_effect=BackendUnavailableError("grant lookup failed")),
    )

    with pytest.raises(BackendUnavailableError):
        await handle_namespace_list_accessible(NamespaceListAccessibleInput(org="dev"))


@pytest.mark.asyncio
async def test_wildcard_token_excludes_unreadable_writable_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = AuthInfo(
        subject="alice",
        org="dev",
        namespaces=("*",),
        roles=(Role.WRITER,),
        write_namespaces=("restricted",),
        is_service_account=False,
    )

    monkeypatch.setattr(context, "current_auth", lambda: auth)
    monkeypatch.setattr(context, "resolve_my_namespaces", AsyncMock(return_value=[]))

    admits = AsyncMock(return_value=False)
    monkeypatch.setattr(CachedGate, "admits", admits)

    result = await handle_namespace_list_accessible(NamespaceListAccessibleInput(org="dev"))

    assert result.model_dump() == {
        "rows": [],
        "wildcard_role": "viewer",
    }
    admits.assert_awaited_once_with("restricted", Role.VIEWER)


@pytest.mark.asyncio
async def test_wildcard_role_does_not_cross_orgs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = AuthInfo(
        subject="alice",
        org="dev",
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )

    monkeypatch.setattr(context, "current_auth", lambda: auth)

    result = await handle_namespace_list_accessible(NamespaceListAccessibleInput(org="prod"))

    assert result.model_dump() == {
        "rows": [],
        "wildcard_role": None,
    }


@pytest.mark.asyncio
async def test_delegated_token_has_no_wildcard_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = AuthInfo(
        subject="agent",
        org="dev",
        namespaces=("*",),
        roles=(Role.WRITER,),
        creator="alice",
        is_service_account=True,
    )

    monkeypatch.setattr(context, "current_auth", lambda: auth)
    monkeypatch.setattr(context, "resolve_my_namespaces", AsyncMock(return_value=[]))

    result = await handle_namespace_list_accessible(NamespaceListAccessibleInput(org="dev"))

    assert result.model_dump() == {
        "rows": [],
        "wildcard_role": None,
    }


@pytest.mark.asyncio
async def test_scoped_token_excludes_revoked_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = AuthInfo(
        subject="alice",
        org="dev",
        namespaces=("demo",),
        roles=(Role.WRITER,),
        ns_roles=(("demo", "writer"),),
        is_service_account=False,
    )

    grants = grant_cache.GrantMap(ranks={"demo": 0})

    monkeypatch.setattr(context, "current_auth", lambda: auth)
    monkeypatch.setattr(grant_cache, "grant_map", AsyncMock(return_value=grants))

    result = await handle_namespace_list_accessible(NamespaceListAccessibleInput(org="dev"))

    assert result.model_dump() == {
        "rows": [],
        "wildcard_role": None,
    }
