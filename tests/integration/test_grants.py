"""Per-namespace RBAC grants — auth-path elevation + the wire ops."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest

from tests.integration._eventually import acl_change_adopted_async

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))


@pytest.mark.asyncio
async def test_grant_elevates_viewer_to_writer(
    control_plane_url,
    mint_test_token,
) -> None:
    """Viewer token gets 403 on memory.set; admin grants writer role on the
    namespace; viewer retries and succeeds."""
    from loom import Agent
    from loom.errors import AuthInsufficient

    org = f"grants-{uuid.uuid4().hex[:6]}"
    ns = f"ns-{uuid.uuid4().hex[:6]}"

    viewer_tok = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="alice@x")
    admin_tok = mint_test_token(
        org=org, namespaces=[ns], roles=["admin", "writer"], subject="admin@x"
    )

    # Pre-grant: viewer can't write.
    async with Agent(
        org=org, namespace=ns, agent="a", base_url=control_plane_url, api_key=viewer_tok
    ) as a:
        with pytest.raises(AuthInsufficient):
            await a.memory.set("k1", "v1", memory_type="semantic")

    # Admin grants alice writer.
    async with Agent(
        org=org,
        namespace=ns,
        agent="admin",
        base_url=control_plane_url,
        api_key=admin_tok,
    ) as adm:
        result = await adm.grants.create("alice@x", "writer", granted_by="admin@x")
        assert result["role"] == "writer"

    # Post-grant: viewer's writes go through via the grant fallback.
    async with Agent(
        org=org, namespace=ns, agent="a", base_url=control_plane_url, api_key=viewer_tok
    ) as a:
        result = await a.memory.set("k1", "v1", memory_type="semantic")
        assert int(result["version"]) > 0


@pytest.mark.asyncio
async def test_revoke_removes_elevation(
    control_plane_url,
    mint_test_token,
) -> None:
    """After revoke, the viewer is denied again."""
    from loom import Agent
    from loom.errors import AuthInsufficient

    org = f"grants-{uuid.uuid4().hex[:6]}"
    ns = f"ns-{uuid.uuid4().hex[:6]}"
    viewer_tok = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="bob@x")
    admin_tok = mint_test_token(
        org=org, namespaces=[ns], roles=["admin", "writer"], subject="admin@x"
    )

    async with Agent(
        org=org,
        namespace=ns,
        agent="adm",
        base_url=control_plane_url,
        api_key=admin_tok,
    ) as adm:
        await adm.grants.create("bob@x", "writer", granted_by="admin@x")
    async with Agent(
        org=org, namespace=ns, agent="a", base_url=control_plane_url, api_key=viewer_tok
    ) as a:
        r = await a.memory.set("k", "v", memory_type="semantic")
        assert int(r["version"]) > 0
    async with Agent(
        org=org,
        namespace=ns,
        agent="adm",
        base_url=control_plane_url,
        api_key=admin_tok,
    ) as adm:
        rv = await adm.grants.revoke("bob@x")
        assert rv["revoked"] is True
    # Every server process refuses within one watermark poll of the revoke.
    await acl_change_adopted_async()
    async with Agent(
        org=org, namespace=ns, agent="a", base_url=control_plane_url, api_key=viewer_tok
    ) as a:
        with pytest.raises(AuthInsufficient):
            await a.memory.set("k2", "v2", memory_type="semantic")


@pytest.mark.asyncio
async def test_revoke_nonexistent_is_idempotent(
    control_plane_url,
    mint_test_token,
) -> None:
    """Revoking a subject that was never granted returns revoked=False."""
    from loom import Agent

    org = f"grants-{uuid.uuid4().hex[:6]}"
    ns = f"ns-{uuid.uuid4().hex[:6]}"
    admin_tok = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="admin@x")

    async with Agent(
        org=org,
        namespace=ns,
        agent="adm",
        base_url=control_plane_url,
        api_key=admin_tok,
    ) as adm:
        rv = await adm.grants.revoke("never-granted@x")
        assert rv["revoked"] is False


@pytest.mark.asyncio
async def test_list_returns_active_grants_only(
    control_plane_url,
    mint_test_token,
) -> None:
    """grants.list filters out revoked rows."""
    from loom import Agent

    org = f"grants-{uuid.uuid4().hex[:6]}"
    ns = f"ns-{uuid.uuid4().hex[:6]}"
    admin_tok = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="admin@x")

    async with Agent(
        org=org,
        namespace=ns,
        agent="adm",
        base_url=control_plane_url,
        api_key=admin_tok,
    ) as adm:
        await adm.grants.create("active@x", "writer", granted_by="admin@x")
        await adm.grants.create("toRevoke@x", "writer", granted_by="admin@x")
        await adm.grants.revoke("toRevoke@x")

        rows = await adm.grants.list()
        subjects = {g["subject"] for g in rows}
        assert "active@x" in subjects
        assert "toRevoke@x" not in subjects


@pytest.mark.asyncio
async def test_list_pages_through_every_grant(
    control_plane_url,
    mint_test_token,
) -> None:
    """grants.list walks a namespace a page at a time: every grant comes back
    once, the last page says so, and a cursor is refused on another namespace."""
    from loom import Agent
    from loom.errors import ValidationError

    org = f"grants-{uuid.uuid4().hex[:6]}"
    ns, other = f"ns-{uuid.uuid4().hex[:6]}", f"ns-{uuid.uuid4().hex[:6]}"
    admin_tok = mint_test_token(org=org, namespaces=[ns, other], roles=["admin"], subject="admin@x")

    async with Agent(
        org=org,
        namespace=ns,
        agent="adm",
        base_url=control_plane_url,
        api_key=admin_tok,
    ) as adm:
        members = [f"member{i}@x" for i in range(5)] + ["x" * 800, "🧠" * 800]
        for subject in members:
            await adm.grants.create(subject, "viewer", granted_by="admin@x")
        whole = await adm.call("grants.list")
        expected = {row["subject"] for row in whole["rows"]}
        assert set(members) <= expected and whole["truncated"] is False

        seen: list[str] = []
        pages: list[dict] = []
        cursor = None
        while len(pages) < 10:
            page = await adm.call("grants.list", limit=2, cursor=cursor)
            pages.append(page)
            seen += [row["subject"] for row in page["rows"]]
            if not page["truncated"]:
                break
            cursor = page["next_cursor"]
        assert sorted(seen) == sorted(expected)
        assert [p["truncated"] for p in pages] == [True] * (len(pages) - 1) + [False]
        assert pages[-1]["next_cursor"] is None
        assert any(len(p["next_cursor"] or "") > 1024 for p in pages)
        assert {row["subject"] for row in await adm.grants.list(limit=2)} == expected

        with pytest.raises(ValidationError):
            await adm.call("grants.list", namespace=other, cursor=pages[0]["next_cursor"])


@pytest.mark.asyncio
async def test_org_lists_page_through_every_user_and_namespace(
    control_plane_url,
    mint_test_token,
) -> None:
    """admin.users and namespace.list walk an org a page at a time: every user and every
    namespace comes back once, the last page says so, and a cursor is refused under
    other filters."""
    from loom import Agent
    from loom.errors import ValidationError

    org = f"grants-{uuid.uuid4().hex[:6]}"
    names = sorted(f"ns-{i}-{uuid.uuid4().hex[:6]}" for i in range(3))
    admin_tok = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin", "admin"], subject="admin@x"
    )

    async with Agent(
        org=org, namespace=names[0], agent="adm", base_url=control_plane_url, api_key=admin_tok
    ) as adm:
        for name in names:
            await adm.call("namespace.register", namespace=name, owner_email="admin@x")
        members = sorted(f"member{i}@x" for i in range(3))
        for subject in members:
            await adm.call("grants.create", subject=subject, role="viewer", granted_by="admin@x")

        async def walk(op: str, key: str, rows: str, **filters: object) -> list[list[str]]:
            pages: list[list[str]] = []
            cursor = None
            while len(pages) < 10:
                page = await adm.call(op, limit=2, cursor=cursor, **filters)
                pages.append([row[key] for row in page[rows]])
                assert page["truncated"] is (page["next_cursor"] is not None)
                if page["next_cursor"] is None:
                    return pages
                cursor = page["next_cursor"]
            raise AssertionError(f"{op} did not end")

        users = await walk("admin.users", "subject", "users", include_service_accounts=True)
        assert sum(users, []) == sorted(["admin@x", *members])
        assert all(len(p) == 2 for p in users[:-1])
        assert sum(await walk("namespace.list", "namespace", "rows"), []) == names

        first = await adm.call("admin.users", limit=1, include_service_accounts=True)
        with pytest.raises(ValidationError):
            await adm.call("admin.users", limit=1, cursor=first["next_cursor"])
