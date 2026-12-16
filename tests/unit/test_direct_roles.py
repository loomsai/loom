"""`direct_roles`: the role a named account holds through a live grant made to it, read
in one statement however many accounts are asked about."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.app import direct_roles as module
from server.operations.base import Role

ORG, NS = "acme", "team"


@pytest.fixture
def grants(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The namespace's live grants as (subject, role), and each read of them."""
    reads: list[tuple[str, str]] = []
    rows = [
        {"subject": "Ana@Example.com", "role": "writer"},
        {"subject": "ana@example.com", "role": "viewer"},
        {"subject": "bo-login", "role": "admin"},
        {"subject": "cy@example.com", "role": "viewer"},
    ]

    async def active_on(org: str, namespace: str) -> list[dict[str, Any]]:
        reads.append((org, namespace))
        return rows

    async def subject_aliases(org: str, subject: str) -> list[str]:
        return [subject, "bo-login"] if subject == "bo@example.com" else [subject]

    monkeypatch.setattr(module.grants_repo, "active_on", active_on)
    monkeypatch.setattr(module.aliases, "subject_aliases", subject_aliases)
    return reads


async def test_the_highest_grant_of_a_subject_counts_in_any_case(
    grants: list[tuple[str, str]],
) -> None:
    held = await module.direct_roles(ORG, NS, ["ANA@example.com"])
    assert held == {"ana@example.com": Role.WRITER}


async def test_a_grant_under_the_accounts_other_spelling_counts(
    grants: list[tuple[str, str]],
) -> None:
    held = await module.direct_roles(ORG, NS, ["bo@example.com"])
    assert held == {"bo@example.com": Role.ADMIN}


async def test_a_lower_grant_and_no_grant_are_told_apart(grants: list[tuple[str, str]]) -> None:
    held = await module.direct_roles(ORG, NS, ["cy@example.com", "dee@example.com"])
    assert held == {"cy@example.com": Role.VIEWER, "dee@example.com": None}


async def test_one_statement_reads_the_grants_of_every_subject(
    grants: list[tuple[str, str]],
) -> None:
    subjects = [f"s{i}@example.com" for i in range(200)]
    held = await module.direct_roles(ORG, NS, subjects)
    assert len(held) == 200 and not any(held.values())
    assert grants == [(ORG, NS)]


async def test_no_subject_reads_nothing(grants: list[tuple[str, str]]) -> None:
    assert await module.direct_roles(ORG, NS, ["", ""]) == {}
    assert grants == []
