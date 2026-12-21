"""With no router an org serves as its tokens' claim, so an org that holds data can have no
org directory row. `org.list` names those orgs in `unregistered`, on its first page with no
filter, so the Orgs page lists every org in use; `org.create` registers one."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import local_orgs
from server.core import cell, org_admins
from server.identity.api.models_org import OrgListInput
from server.identity.app import orgs as handlers
from server.operations.base import Role
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.principals import acting_as, principal


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_orgs_holding_namespaces_with_no_directory_row_are_unregistered() -> None:
    setup = [
        ddl("namespaces"),
        ddl("org_directory"),
        "INSERT INTO loom.namespaces (org, namespace, owner_email, active) VALUES "
        "('oth', 'oth-team', '', true), ('acme', 'team', '', true), "
        "('acme', 'notes', '', true), ('gone', 'old', '', false), "
        "('made', 'made-team', '', true), ('retired', 'r-team', '', true)",
        "INSERT INTO loom.org_directory (org, display_name, origin, request_hash, "
        "owner_claim_sha256, owner_claim_version, created_at, updated_at, version, state) VALUES "
        "('made', '', 'admin', '', '', 1, now(), now(), 1, 'active'), "
        "('retired', '', 'admin', '', '', 1, now(), now(), 3, 'deleted')",
    ]
    # Each org once, in name order: a deactivated namespace still holds the org's data; any
    # directory row, a deleted org's tombstone included, registers it.
    rows = run(setup, local_orgs._UNREGISTERED, {"limit": 500})
    assert [r["org"] for r in rows] == ["acme", "gone", "oth"]
    assert [r["org"] for r in run(setup, local_orgs._UNREGISTERED, {"limit": 2})] == [
        "acme",
        "gone",
    ]


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    asked: list[int] = []

    async def unregistered(limit: int = 500) -> list[str]:
        asked.append(limit)
        return ["acme", "oth"]

    async def list_rows(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(local_orgs, "unregistered", unregistered)
    monkeypatch.setattr(local_orgs, "list_rows", list_rows)
    monkeypatch.setattr(org_admins, "local", lambda: True)
    return asked


async def test_the_first_unfiltered_page_names_the_unregistered_orgs(directory: list[int]) -> None:
    with acting_as(principal(Role.PLATFORM_ADMIN)):
        first = await handlers.handle_list(OrgListInput())
        later = await handlers.handle_list(OrgListInput(cursor="acme"))
        filtered = await handlers.handle_list(OrgListInput(state="active"))
    assert first.unregistered == ["acme", "oth"]
    # A later page or a filtered list is of directory rows alone.
    assert later.unregistered == [] and filtered.unregistered == []
    assert directory == [500]


async def test_a_router_cell_names_none(
    directory: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The router's backfill registers every org a cell held before its directory.
    from server.auth import org_claims

    async def list_rows(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(org_admins, "local", lambda: False)
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(cell, "is_first", lambda: True)
    monkeypatch.setattr(org_claims._ROUTER, "list_rows", list_rows)
    with acting_as(principal(Role.PLATFORM_ADMIN)):
        assert (await handlers.handle_list(OrgListInput())).unregistered == []
    assert directory == []
