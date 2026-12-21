"""A user erasure and a namespace erasure reach both receipt tables.

Receipts written straight to `loom.read_receipts` and `loom.read_receipts_private` name
one user in a single role each: as the end user the read ran as (`user_id`), the token's
subject (`actor`), the person the read was made for (`person`, once in another case) and
a member of its audience (`user:<id>`). A user erasure of that user leaves none of them
in either table and keeps another user's; a namespace erasure then leaves no receipt of
the namespace in either table.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("receipts-erasure")
TABLES = ("loom.read_receipts", "loom.read_receipts_private")
_COLUMNS = ["org", "namespace", "kind", "item_key", "ts", "operation"]
_COLUMNS += ["user_id", "actor", "person", "audience"]


@pytest.fixture
async def admin(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[Any]:
    """The org's admin, who runs erasures."""
    from loom import Agent

    token = mint_test_token(org=ORG, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    async with Agent(
        org=ORG,
        namespace=f"rx-adm-{uuid.uuid4().hex[:6]}",
        agent="platform-admin",
        base_url=control_plane_url,
        api_key=token,
    ) as a:
        yield a


def _roles(user: str) -> list[tuple[str, str, str, list[str]]]:
    """(user_id, actor, person, audience) of one receipt per role the user holds in it."""
    return [
        (user, "svc", "", []),
        ("-", user, "", []),
        ("-", "svc", user, []),
        ("-", "svc", user.upper(), []),
        ("-", "svc", "", [f"user:{user}", "group:ops"]),
    ]


def _write(ch: Any, ns: str, users: list[str]) -> None:
    at = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(minutes=1)
    for table in TABLES:
        rows = [
            [ORG, ns, "memory", f"{user}-{n}", at, "memory.get", *role]
            for user in users
            for n, role in enumerate(_roles(user))
        ]
        ch.insert(table, rows, column_names=_COLUMNS)


def _keys(ch: Any, table: str, ns: str) -> list[str]:
    rows = ch.query(
        f"SELECT item_key FROM {table} WHERE org = {{org:String}} AND namespace = {{ns:String}}"
        " ORDER BY item_key",
        parameters={"org": ORG, "ns": ns},
    ).result_rows
    return [str(r[0]) for r in rows]


@pytest.mark.slow
async def test_both_receipt_tables_lose_every_role_of_the_erased_user(
    control_plane_url: str, ch_client: Any, admin: Any, mint_test_token: Any
) -> None:
    from loom import Agent

    ns = f"rx-{uuid.uuid4().hex[:6]}"
    erased, kept = f"eve-{uuid.uuid4().hex[:6]}", f"oli-{uuid.uuid4().hex[:6]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"])
    async with Agent(
        org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=token
    ) as a:
        await a.memory.set("backup_window", "the backup runs at night", memory_type="semantic")
    _write(ch_client, ns, [erased, kept])
    every = sorted(f"{u}-{n}" for u in (erased, kept) for n in range(len(_roles(u))))
    for table in TABLES:
        assert _keys(ch_client, table, ns) == every

    result = await admin.erasure.request_user_id(erased, requester="ops@example.com")
    assert (result["status"], result["residue_count"]) == ("completed", 0), result
    steps = {s["step"]: s for s in result["steps"]}
    assert steps["read_receipts.delete"]["rows_affected"] == 2 * len(_roles(erased))
    left = sorted(f"{kept}-{n}" for n in range(len(_roles(kept))))
    for table in TABLES:
        assert _keys(ch_client, table, ns) == left, table

    result = await admin.erasure.request_namespace(ns, requester="ops@example.com")
    assert result["status"] == "completed", result
    for table in TABLES:
        assert _keys(ch_client, table, ns) == [], table
