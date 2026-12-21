"""The org-wide lists that grow with the deployment's people page with a bound cursor, on
clickhouse-local against the real tables: admin.users in subject order, namespace.list in
name order, grants.list_invites and erasure.list newest first. Walking the pages lists
every row once, the last page has no cursor, and a cursor issued under other filters is
refused."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.identity.domain.invites import Invite
from server.identity.store import invites as invites_repo
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


async def _walk(call: Any, key: str, rows_field: str = "rows") -> tuple[list[list[str]], Any]:
    """Every page `call(cursor)` answers, as the `key` of each row, and the last page."""
    pages: list[list[str]] = []
    cursor = None
    while True:
        out = await call(cursor)
        pages.append([str(getattr(r, key)) for r in getattr(out, rows_field)])
        assert out.truncated is (out.next_cursor is not None)
        if out.next_cursor is None:
            return pages, out
        cursor = out.next_cursor


# ann, bob, cat and eve own a namespace with a contact email or a password; the service
# accounts `sa:svc` and `sa:dan` own one with neither and hold only a grant.
_PEOPLE = (
    ddl("namespaces"),
    ddl("namespace_grants"),
    ddl("sso_links"),
    ddl("person_aliases"),
    ddl("audit_log"),
    "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, password_hash,"
    " active, created_at, updated_at) VALUES"
    " ('o', 'ann', 'ann', 'ann@example.com', '', 1, now(), now()),"
    " ('o', 'bob', 'bob', '', 'x', 1, now(), now()),"
    " ('o', 'cat', 'cat', 'cat@example.com', '', 1, now(), now()),"
    " ('o', 'eve', 'eve', 'eve@example.com', '', 1, now(), now()),"
    " ('o', 'svc-home', 'sa:svc', '', '', 1, now(), now()),"
    " ('other', 'zed', 'zed', 'zed@example.com', '', 1, now(), now())",
    "INSERT INTO loom.namespace_grants (org, namespace, subject, role, status, granted_by,"
    " version) VALUES ('o', 'ann', 'sa:dan', 'writer', 'active', 'ann', 1),"
    " ('o', 'ann', 'cat', 'viewer', 'active', 'ann', 1)",
)


async def _users(monkeypatch: pytest.MonkeyPatch, **kw: Any) -> Any:
    from server.core import org_admins
    from server.identity.api.models_admin_users import AdminUsersInput
    from server.identity.app import admin_users

    client = LocalCH(*_PEOPLE, ddl("org_admins"))  # admin.users reads the org admin rows too
    monkeypatch.setattr(admin_users, "get_client", lambda: client)
    monkeypatch.setattr(org_admins, "get_client", lambda: client)
    return await admin_users.handle_admin_users(AdminUsersInput(org="o", limit=2, **kw))


async def test_admin_users_pages_in_subject_order(monkeypatch: pytest.MonkeyPatch) -> None:
    async def page(cursor: str | None) -> Any:
        return await _users(monkeypatch, cursor=cursor)

    pages, last = await _walk(page, "subject", "users")
    assert pages == [["ann", "bob"], ["cat", "eve"]]
    assert last.total == 4
    # A page carries all of its users' namespaces, though the others are not read.
    first = await page(None)
    assert [g.namespace for g in first.users[0].grants] == ["ann"]
    cat = (await page(first.next_cursor)).users[0]
    assert [(g.namespace, g.role, g.is_owner) for g in cat.grants] == [
        ("ann", "viewer", False),
        ("cat", "admin", True),
    ]


async def test_admin_users_pages_service_accounts_and_binds_the_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def page(cursor: str | None) -> Any:
        return await _users(monkeypatch, cursor=cursor, include_service_accounts=True)

    pages, last = await _walk(page, "subject", "users")
    assert pages == [["ann", "bob"], ["cat", "eve"], ["sa:dan", "sa:svc"]]
    assert last.total == 6
    humans = await _users(monkeypatch)
    with pytest.raises(ValidationError):
        await page(humans.next_cursor)


async def test_namespace_list_pages_in_name_order(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.identity.api.models import NamespaceListInput
    from server.identity.app import namespace

    monkeypatch.setattr(namespace, "get_client", lambda: LocalCH(*_PEOPLE))

    async def page(cursor: str | None, **kw: Any) -> Any:
        return await namespace.handle_namespace_list(
            NamespaceListInput(org="o", limit=2, cursor=cursor, **kw)
        )

    pages, _ = await _walk(page, "namespace")
    assert pages == [["ann", "bob"], ["cat", "eve"], ["svc-home"]]
    first = await page(None)
    with pytest.raises(ValidationError):
        await page(first.next_cursor, active_only=False)


def _invite(invite_id: str, created_at: datetime) -> Invite:
    return Invite(
        org="acme",
        namespace="team",
        invite_id=invite_id,
        email="m@example.com",
        role="writer",
        created_by="ann",
        created_at=created_at,
        expires_at=int(time.time()) + 30 * 86400,
    )


async def test_open_invites_page_newest_first_through_equal_times(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("namespace_invites"))
    same = datetime(2026, 1, 2, 3, 4, 5, 678000, tzinfo=UTC)
    for invite_id, at in [
        ("a", same),
        ("b", same),
        ("c", same),
        ("d", datetime(2026, 1, 1, tzinfo=UTC)),
    ]:
        await invites_repo.put(_invite(invite_id, at), ch=ch)  # type: ignore[arg-type]
    now = int(time.time())
    seen: list[str] = []
    after = None
    while True:
        page = await invites_repo.open_on("acme", "team", now, 2, after=after, ch=ch)  # type: ignore[arg-type]
        seen += [i.invite_id for i in page]
        if len(page) < 2:
            break
        after = (page[-1].created_at, page[-1].invite_id)
    assert seen == ["c", "b", "a", "d"]


async def test_list_invites_hands_a_cursor_bound_to_the_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.identity.api.models_grants import GrantsListInvitesInput
    from server.identity.app import invites

    made = [_invite(i, datetime(2026, 1, 1, tzinfo=UTC)) for i in "abc"]

    async def open_on(
        org: str, namespace: str, now: int, limit: int, after: Any = None, **_: Any
    ) -> list[Invite]:
        rest = [i for i in reversed(made) if after is None or i.invite_id < after[1]]
        return rest[:limit]

    async def maker_admin(*_: Any) -> bool:
        return True

    monkeypatch.setattr(invites_repo, "open_on", open_on)
    monkeypatch.setattr(invites, "_maker_admin", maker_admin)
    monkeypatch.setattr(invites, "_revoked", lambda *_: False)

    async def page(cursor: str | None, namespace: str = "team") -> Any:
        return await invites.handle_grants_list_invites(
            GrantsListInvitesInput(org="acme", namespace=namespace, limit=2, cursor=cursor)
        )

    pages, _ = await _walk(page, "invite_id")
    assert pages == [["c", "b"], ["a"]]
    first = await page(None)
    with pytest.raises(ValidationError):
        await page(first.next_cursor, namespace="other")


_SAGAS = (
    ddl("erasure_requests"),
    ddl("erasure_reversals"),
    # Two sagas in one second, so the id breaks the tie; one in another org. b's id sorts
    # after a's as a UUID and before it as text, so the pages follow ClickHouse's UUID order.
    "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, status,"
    " requested_at, version) VALUES"
    " ('00000000-0000-0001-0000-000000000000', 'o', 'namespace', 'a', 'ann', 'completed',"
    " toStartOfMinute(now()) - 60, 1),"
    " ('00000000-0000-0000-ffff-000000000000', 'o', 'namespace', 'b', 'ann', 'completed',"
    " toStartOfMinute(now()) - 60, 1),"
    " ('00000000-0000-0000-0000-00000000000c', 'o', 'namespace', 'c', 'ann', 'failed',"
    " toStartOfMinute(now()), 1),"
    " ('00000000-0000-0000-0000-00000000000d', 'other', 'namespace', 'd', 'ann', 'completed',"
    " toStartOfMinute(now()), 1)",
)


async def test_erasure_list_pages_newest_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from server.erasure.api.erasure import ErasureListInput
    from server.erasure.app import handlers
    from server.erasure.store import ledger

    ch = KeptCH(tmp_path, *_SAGAS)
    monkeypatch.setattr(ledger, "_default_client", lambda: ch)

    async def page(cursor: str | None, **kw: Any) -> Any:
        return await handlers.handle_erasure_list(
            ErasureListInput(org="o", limit=2, cursor=cursor, **kw)
        )

    pages, _ = await _walk(page, "scope_value")
    assert pages == [["c", "b"], ["a"]]
    first = await page(None)
    with pytest.raises(ValidationError):
        await page(first.next_cursor, status="completed")
