"""A removed tracker source's `loom.qa_sources` row keeps no password, on ClickHouse: the
removal writes the retired version without it, the migration clears it from a row removed
before, and `loom secrets reseal` writes the one an older build's removal left empty instead
of sealing it again."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.paths import MIGRATIONS_DIR
from server.core.repo_base import _default_client
from server.core.schema.journal import split_statements
from server.settings import settings
from server.tracker.app import registry_sources as rs
from server.tracker.domain.sources import DbSource
from tests.integration._resources import unique_org

_REMOVED_PASSWORDS = MIGRATIONS_DIR / "270_tracker_source_removed_passwords.sql"


@pytest.fixture
async def org(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    client = _default_client()
    await client.connect()
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    name = unique_org("tracker-password")
    try:
        yield name
    finally:
        await client.execute(
            "DELETE FROM loom.qa_sources WHERE org = {org:String}", params={"org": name}
        )
        rs.reset_for_tests()  # this test's rows are gone; the next refresh reads again
        await client.disconnect()


async def _head(table: str, org: str, name: str) -> dict[str, Any]:
    row = await _default_client().query_one(
        f"SELECT * FROM {table} FINAL WHERE org = {{org:String}} AND name = {{name:String}}",
        {"org": org, "name": name},
    )
    assert row is not None
    return row


def _stored(org: str, name: str, *, active: bool, password_enc: str) -> dict[str, Any]:
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    return {
        "org": org,
        "name": name,
        "host": "tracker.example.com",
        "database": "records",
        "user": "loom_ro",
        "password_enc": password_enc,
        "created_by": "member",
        "active": active,
        "created_at": now,
        "updated_at": now,
        "version": 10,
    }


async def test_a_removed_source_keeps_every_column_but_its_password(org: str) -> None:
    """The stored head of a removed source holds no sealed password, not only the snapshot
    read of it; every other column is carried forward."""
    await rs.insert_source(
        DbSource(
            org=org,
            name="widgets",
            host="tracker.example.com",
            port=8443,
            secure=True,
            database="records",
            user="loom_ro",
            password="example-password",
            namespaces={
                "tracker-widgets": {
                    "repos": ["acme/widgets"],
                    "restricted": False,
                    "join_policy": "",
                }
            },
            created_by="member",
        )
    )
    await rs.refresh_db_sources(force=True)
    before = await _head(rs.TABLE, org, "widgets")
    assert rs.decrypt_password(before["password_enc"]) == "example-password"
    assert await rs.deactivate_source(org, "widgets")
    after = await _head(rs.TABLE, org, "widgets")
    changed = {"active", "password_enc", "updated_at", "version"}
    assert {k: v for k, v in after.items() if k not in changed} == {
        k: v for k, v in before.items() if k not in changed
    }
    assert (after["active"], after["password_enc"]) == (False, "")
    assert after["version"] > before["version"]


@pytest.fixture
async def registry_copy(org: str) -> AsyncIterator[str]:
    """An empty table shaped as `loom.qa_sources`, in a database of its own: the migration
    rewrites every removed row of the table it runs on, so on the shared table it would
    rewrite the rows of a test running alongside."""
    client = _default_client()
    db = f"it_tracker_passwords_{os.urandom(4).hex()}"
    await client.execute(f"CREATE DATABASE {db}")
    try:
        await client.execute(f"CREATE TABLE {db}.qa_sources AS loom.qa_sources")
        yield f"{db}.qa_sources"
    finally:
        await client.execute(f"DROP DATABASE IF EXISTS {db} SYNC")


async def test_the_migration_clears_the_password_a_removed_row_still_holds(
    org: str, registry_copy: str
) -> None:
    """A row removed before the retirement cleared the password gets a version just above
    its own without it; an active row keeps its password, and a rerun writes nothing."""
    client = _default_client()
    await client.insert(
        registry_copy,
        [
            _stored(org, name, active=active, password_enc="sealed")
            for name, active in (("removed", False), ("live", True))
        ],
    )
    removed = await _head(registry_copy, org, "removed")
    assert removed["password_enc"] == "sealed"
    statements = [
        s.replace("loom.qa_sources", registry_copy)
        for s in split_statements(_REMOVED_PASSWORDS.read_text())
    ]
    for _ in range(2):  # the runner runs a file again when it did not finish
        for statement in statements:
            await client.execute(statement)
        assert await _head(registry_copy, org, "removed") == {
            **removed,
            "password_enc": "",
            "version": 11,
        }
        live = await _head(registry_copy, org, "live")
        assert (live["active"], live["password_enc"], live["version"]) == (True, "sealed", 10)


async def test_a_reseal_clears_a_removed_rows_password_and_seals_an_active_rows_again(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No build reads a removed source's password, so where an older build's removal left
    one, `loom secrets reseal` writes it empty instead of sealing it again under the new
    root. An active row's password is sealed again."""
    from server.cli import secrets

    # Roots of this test alone, so the reseal of the shared table writes only its rows.
    old_root, new_root = (f"{kind}-root-{os.urandom(8).hex()}" for kind in ("old", "new"))
    monkeypatch.setattr(settings, "jwt_secret", old_root)
    stale = rs.encrypt_password("example-password")
    monkeypatch.setattr(settings, "jwt_secret", new_root)
    monkeypatch.setattr(settings, "jwt_secret_previous", old_root)
    client = _default_client()
    await client.insert(
        rs.TABLE,
        [
            _stored(org, name, active=active, password_enc=stale)
            for name, active in (("removed", False), ("live", True))
        ],
    )
    removed = await _head(rs.TABLE, org, "removed")

    async def _nothing(ch: Any) -> None:
        return None

    # The tracker registry's entry alone; the root record and model changes are another test's.
    monkeypatch.setattr(secrets, "SEALED", [s for s in secrets.SEALED if s[0] == rs.TABLE])
    monkeypatch.setattr(secrets, "_check_previous", _nothing)
    monkeypatch.setattr(secrets, "_refuse_pending_model_change", _nothing)
    counts, _, _ = await secrets.reseal_all(client, dry_run=False)
    assert counts == {"loom.qa_sources.password_enc": 2}
    live = await _head(rs.TABLE, org, "live")
    assert live["version"] == 11 and live["password_enc"] != stale
    monkeypatch.setattr(settings, "jwt_secret_previous", "")
    assert rs.decrypt_password(live["password_enc"]) == "example-password"
    assert await _head(rs.TABLE, org, "removed") == {**removed, "password_enc": "", "version": 11}
