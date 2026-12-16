"""A new namespace's first admin grant goes to its creator: for a delegated token, the
account that created that token, whose grant the token's gate reads everywhere but a
restricted namespace (`authz._check_delegated`). A collection's stays the token's: its
check reads the token's own grants within its creator's role (`sharing.check`). The grant
names its holder as its granter: a share someone else made reads as new to its holder and
stays out of what it has taken up until it is opened (`namespace_membership`'s `is_new`)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.identity.app import namespace as ns_app
from server.identity.app import registration
from tests.unit.principals import acting_as, principal

DELEGATED = principal("writer", subject="tok", creator="ann")


@pytest.mark.parametrize(
    ("auth", "namespace", "holder"),
    [
        (principal("writer", subject="tok"), "ns", "tok"),
        (DELEGATED, "ns", "ann"),
        (DELEGATED, "col-team", "tok"),
        (None, "ns", "tok"),
    ],
    ids=["own token", "delegated token", "delegated token's collection", "auth off"],
)
def test_the_first_admin_grant_goes_to_the_namespace_s_creator(
    monkeypatch: pytest.MonkeyPatch, auth: Any, namespace: str, holder: str
) -> None:
    rows: list[dict[str, Any]] = []

    async def _row(row: dict[str, Any], **_k: Any) -> None:
        rows.append(row)

    async def _rows(batch: list[dict[str, Any]], **_k: Any) -> None:
        rows.extend(batch)

    # code.repo.add, code.repo.add_branch and tracker.source.add write through the first;
    # namespace.register, a new collection and a snapshot restore through the second.
    monkeypatch.setattr(registration.grants_repo, "insert_row", _row)
    monkeypatch.setattr(ns_app.grants_repo, "insert_rows", _rows)
    with acting_as(auth):
        asyncio.run(registration.grant_self_admin("o", namespace, "tok"))
        asyncio.run(ns_app.insert_admin_grant(None, "o", namespace, "tok"))  # type: ignore[arg-type]
    for r in rows:
        assert r.pop("granted_at") is not None and r.pop("version") > 0
    granted = {"org": "o", "namespace": namespace, "subject": holder, "role": "admin"}
    assert rows == [
        {
            **granted,
            "status": "active",
            "pending_role": None,
            "pending_since": None,
            "granted_by": holder,
            "revoked_at": None,
        },
        {**granted, "granted_by": holder, "revoked_at": None},
    ]


def test_a_subject_other_than_the_caller_s_keeps_its_grant() -> None:
    with acting_as(DELEGATED):
        assert registration.admin_grantee("ns", "someone") == "someone"
