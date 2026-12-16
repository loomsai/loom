"""A name taken back from its soft-deleted directory row reads back live through `FINAL`,
with the policy the soft-deleted row held, even when that row was versioned ahead of this
clock: the first row's `updated_at` ties it, and the row inserted last wins."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth.authz import identity_write
from server.code.app.index.registry import describe, register_taken_back
from server.core.repo_base import _default_client
from server.identity.app.registration import namespace_row, put_back
from server.tracker.app import registry as tracker_registry
from tests.integration._resources import unique_org


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    ch: Any = _default_client()
    await ch.connect()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    tracker_registry.reset_for_tests()
    try:
        yield ch
    finally:
        tracker_registry.reset_for_tests()
        await ch.disconnect()


@pytest.fixture
async def org(client: Any) -> AsyncIterator[str]:
    name = unique_org("take-back")
    try:
        yield name
    finally:
        await client.execute(
            "DELETE FROM loom.namespaces WHERE org = {org:String}", params={"org": name}
        )


async def _soft_deleted(client: Any, org: str, namespace: str, kind: str, ahead: int) -> Any:
    """The row `namespace.delete` leaves, versioned `ahead` seconds past this clock."""
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    with identity_write(org):
        await client.insert(
            "loom.namespaces",
            [
                {
                    "org": org,
                    "namespace": namespace,
                    "kind": kind,
                    "tags": [kind],
                    "active": False,
                    "visibility": "private",
                    "classification": "restricted",
                    "join_policy": "closed",
                    "retention_days": 30,
                    "review_policy": "on",
                    "created_at": now,
                    "updated_at": now + timedelta(seconds=ahead),
                }
            ],
        )
    row = await namespace_row(org, namespace, ch=client)
    assert row is not None and row["active"] is False
    return row


def _taken_back(old: Any, got: Any, **written: Any) -> None:
    """`got` is `old` written again live, every column compared: the first row keeps the
    soft-deleted row's restriction, join rule and policy, and is never versioned behind."""
    assert got["updated_at"] >= old["updated_at"]
    assert got["created_at"] >= old["created_at"]
    clocks = ("created_at", "updated_at")
    want = {**old, "active": True, "owner_email": "", **written}
    assert {k: v for k, v in got.items() if k not in clocks} == {
        k: v for k, v in want.items() if k not in clocks
    }


@pytest.mark.parametrize("ahead", [0, 3600], ids=["same clock", "versioned ahead"])
async def test_a_repository_name_taken_back_reads_back_live(
    client: Any, org: str, ahead: int
) -> None:
    row = await _soft_deleted(client, org, "code-x", "code", ahead)
    await register_taken_back(
        org, "code-x", describe("it/x", "main"), row, restricted=True, join_policy="closed"
    )
    got = await namespace_row(org, "code-x", ch=client)
    assert got is not None
    _taken_back(row, got, description=describe("it/x", "main"), tags=["code"])
    await put_back([row])  # the add failed after the take-back: deleted again
    again = await namespace_row(org, "code-x", ch=client)
    assert again is not None and again["updated_at"] >= got["updated_at"]
    assert {**again, "updated_at": row["updated_at"]} == row


@pytest.mark.parametrize("ahead", [0, 3600], ids=["same clock", "versioned ahead"])
async def test_a_tracker_name_taken_back_reads_back_live(client: Any, org: str, ahead: int) -> None:
    row = await _soft_deleted(client, org, "tracker-x", "tracker", ahead)
    assert await tracker_registry.ensure_tracker_registered(
        org,
        "tracker-x",
        classification="restricted",
        join_policy="closed",
        ch=client,
        taken_back=True,
    )
    got = await namespace_row(org, "tracker-x", ch=client)
    assert got is not None
    _taken_back(
        row,
        got,
        description="tracker record, read live (issues, PRs, triage, risk; read-only reference data)",
        tags=["tracker"],
    )
    await put_back([row])
    again = await namespace_row(org, "tracker-x", ch=client)
    assert again is not None and {**again, "updated_at": row["updated_at"]} == row
