"""The invitation store's reads, the reads that say a person is held, and a namespace's
kind, on clickhouse-local against the real tables: the newest state of an invitation
wins, the open list and an erasure's read find what they promise, a held handle comes
back in the spelling it is stored under, and only an active namespace answers its kind."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from server.identity.domain.invites import Invite
from server.identity.store import grants as grants_repo
from server.identity.store import invites as invites_repo
from server.identity.store import namespaces as namespaces_repo
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

MADE = datetime(2026, 1, 1, tzinfo=UTC)
LATER = int(time.time()) + 30 * 86400


def _invite(
    invite_id: str,
    maker: str = "ann",
    namespace: str = "team",
    expires_at: int = LATER,
    created_at: datetime = MADE,
) -> Invite:
    return Invite(
        org="acme",
        namespace=namespace,
        invite_id=invite_id,
        email="m@example.com",
        role="writer",
        created_by=maker,
        created_at=created_at,
        expires_at=expires_at,
    )


@pytest.mark.asyncio
async def test_the_newest_state_wins_and_each_read_finds_what_it_promises(
    tmp_path: Path,
) -> None:
    ch = KeptCH(tmp_path, ddl("namespace_invites"))
    await invites_repo.put(_invite("a"), ch=ch)  # type: ignore[arg-type]
    await invites_repo.put(_invite("a").accepted("lee"), ch=ch)  # type: ignore[arg-type]
    await invites_repo.put(_invite("b"), ch=ch)  # type: ignore[arg-type]
    soon = int(time.time()) + 3600  # past it for the open list, short of the table's TTL
    await invites_repo.put(_invite("c", expires_at=soon), ch=ch)  # type: ignore[arg-type]
    await invites_repo.put(_invite("d", maker="bea", namespace="other"), ch=ch)  # type: ignore[arg-type]
    newer = _invite("e", created_at=datetime(2026, 1, 2, tzinfo=UTC))
    await invites_repo.put(newer, ch=ch)  # type: ignore[arg-type]

    got = await invites_repo.get("acme", "team", "a", ch=ch)  # type: ignore[arg-type]
    assert got == _invite("a").accepted("lee")
    assert await invites_repo.get("acme", "other", "a", ch=ch) is None  # type: ignore[arg-type]
    listed = await invites_repo.open_on("acme", "team", soon + 1, 10, ch=ch)  # type: ignore[arg-type]
    assert [i.invite_id for i in listed] == ["e", "b"]  # newest first
    made = await invites_repo.made_by("acme", "ann", ch=ch)  # type: ignore[arg-type]
    assert sorted(i.invite_id for i in made) == ["a", "b", "c", "e"]
    assert [i.invite_id for i in await invites_repo.made_by("acme", "bea", ch=ch)] == ["d"]  # type: ignore[arg-type]
    assert await invites_repo.made_by("other-org", "ann", ch=ch) == []  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_held_handle_comes_back_as_stored(tmp_path: Path) -> None:
    ch = KeptCH(
        tmp_path,
        ddl("namespaces"),
        ddl("namespace_grants"),
        "INSERT INTO loom.namespaces (org, namespace, owner_email, active, created_at,"
        " updated_at) VALUES ('acme', 'robin', 'Robin', 1, now(), now()),"
        " ('acme', 'gone', 'Gone', 0, now(), now()), ('acme', 'billing', 'Sam', 1, now(), now())",
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, status, granted_by,"
        " version) VALUES ('acme', 'team', 'Carol', 'writer', 'active', 'op', 1),"
        " ('acme', 'team', 'dan', 'writer', 'pending', 'op', 1)",
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, status, granted_by,"
        " revoked_at, version) VALUES ('acme', 'team', 'eve', 'writer', 'active', 'op',"
        " now(), 1)",
    )
    assert await namespaces_repo.account_handle("acme", "robin", ch=ch) == "Robin"  # type: ignore[arg-type]
    assert await namespaces_repo.account_handle("acme", "gone", ch=ch) is None  # type: ignore[arg-type]
    # A namespace registered for an owner holds that owner's handle, whatever the namespace is named.
    assert await namespaces_repo.account_handle("acme", "sam", ch=ch) == "Sam"  # type: ignore[arg-type]
    assert await namespaces_repo.account_handle("other", "robin", ch=ch) is None  # type: ignore[arg-type]
    assert await grants_repo.granted_spelling("acme", "carol", ch=ch) == "Carol"  # type: ignore[arg-type]
    assert await grants_repo.granted_spelling("acme", "dan", ch=ch) is None  # type: ignore[arg-type]
    assert await grants_repo.granted_spelling("acme", "eve", ch=ch) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_login_email_is_held_by_an_active_password_account_of_the_org(
    tmp_path: Path,
) -> None:
    ch = KeptCH(
        tmp_path,
        ddl("namespaces"),
        "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, password_hash,"
        " active, created_at, updated_at) VALUES"
        " ('acme', 'pat', 'pat', 'Pat@Gmail.example', 'h', 1, now(), now()),"
        " ('acme', 'old', 'old', 'old@corp.example', 'h', 0, now(), now()),"
        " ('acme', 'sso', 'sso', 'sso@corp.example', '', 1, now(), now()),"
        " ('acme', 'team', 'ann', 'team@corp.example', '', 1, now(), now())",
    )
    held = namespaces_repo.holds_login_email
    assert await held("acme", "pat@gmail.EXAMPLE", ch=ch) is True  # type: ignore[arg-type]
    assert await held("other", "pat@gmail.example", ch=ch) is False  # type: ignore[arg-type]
    # Not a retired account, nor a row with no password, whose verified email `_held`
    # grants at once.
    for email in ("old@corp.example", "sso@corp.example", "team@corp.example"):
        assert await held("acme", email, ch=ch) is False  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_an_account_email_is_read_for_each_owner_that_has_one(tmp_path: Path) -> None:
    ch = KeptCH(
        tmp_path,
        ddl("namespaces"),
        ddl("sso_links"),
        "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, password_hash,"
        " active, created_at, updated_at) VALUES"
        " ('acme', 'ann', 'Ann', 'ann@corp.example', 'h', 1, now(), now()),"
        " ('acme', 'ann-notes', 'Ann', '', '', 1, now(), now()),"
        " ('acme', 'bea', 'bea', 'bea@idp.example', '', 1, now(), now()),"
        " ('acme', 'bea-2', 'bea-2', 'bea@idp.example', '', 1, now(), now()),"
        " ('acme', 'old', 'old', 'old@corp.example', 'h', 0, now(), now()),"
        " ('acme', 'scout', 'scout', '', 'claim', 1, now(), now()),"
        " ('acme', 'u-dee', 'u-dee', 'dee@idp.example', '', 1, now(), now()),"
        " ('acme', 'eve', 'eve', 'eve@corp.example', 'h', 1, now(), now()),"
        " ('acme', 'fay', 'fay', 'fay@corp.example', 'h', 1, now(), now()),"
        " ('beta', 'cid', 'cid', 'cid@corp.example', 'h', 1, now(), now())",
        "INSERT INTO loom.sso_links (email, org, namespace, linked, linked_by, linked_at, version)"
        " VALUES ('fay@corp.example', 'acme', 'fay', 1, 'op', now(), 1)",
    )
    emails = namespaces_repo.login_emails
    # One per account, in any case of the handle; a password account's or an SSO account's;
    # and one for two accounts that share an address.
    assert await emails("acme", ["ann", "BEA", "bea-2", "old", "scout", "cid"], ch=ch) == [  # type: ignore[arg-type]
        "ann@corp.example",
        "bea@idp.example",
    ]
    assert await emails("beta", ["ann"], ch=ch) == []  # type: ignore[arg-type]
    # A grant written under an address before its person signed in names the account whose
    # email is verified (an SSO account's, a linked password account's), and one account
    # named twice is told once; a password account's own unverified address names nobody.
    # One email per address, in address order.
    named = ["Dee@idp.example", "fay@corp.example", "fay", "eve@corp.example"]
    assert await emails("acme", named, ch=ch) == [  # type: ignore[arg-type]
        "dee@idp.example",
        "fay@corp.example",
    ]


@pytest.mark.asyncio
async def test_an_active_namespace_answers_its_kind_and_any_other_none(tmp_path: Path) -> None:
    ch = KeptCH(
        tmp_path,
        ddl("namespaces"),
        "INSERT INTO loom.namespaces (org, namespace, kind, active, created_at, updated_at)"
        " VALUES ('acme', 'api', 'code', 1, now(), now()),"
        " ('acme', 'blank', '', 1, now(), now()),"
        " ('acme', 'gone', 'code', 0, now(), now())",
    )
    kind = namespaces_repo.active_kind
    assert await kind("acme", "api", ch=ch) == "code"  # type: ignore[arg-type]
    assert await kind("acme", "blank", ch=ch) == "memory"  # type: ignore[arg-type]
    assert await kind("acme", "gone", ch=ch) is None  # type: ignore[arg-type]
    assert await kind("other", "api", ch=ch) is None  # type: ignore[arg-type]
