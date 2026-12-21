"""A person's grant-map miss under the Postgres authority is one statement: the person's
rows of the registry's and the links' heads and the grants their spellings hold are read
together, and nothing is sent to ClickHouse. The SQL itself runs in
tests/integration/test_grant_cache_spellings.py and test_person_indexes_pg.py; a subject of
one spelling is in tests/unit/test_pg_grants.py."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.core import grant_cache, pg
from tests.unit._registry_seams import Seams, install

# The grant map's own read, not the suite's empty one.
pytestmark = pytest.mark.claim_cap

ORG = "acme"


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Iterator[Seams]:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    yield install(monkeypatch)


def _answer(seams: Seams, held: list[str], capping: list[str], ranks: dict[str, int]) -> None:
    """The statement's one row: the spellings read, and each namespace beside its rank."""
    namespaces, values = list(ranks), list(ranks.values())
    seams.rows = [{"held": held, "capping": capping, "namespaces": namespaces, "ranks": values}]


async def test_a_persons_miss_is_one_postgres_statement(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[Any, ...]] = []
    answer = seams.fetch

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append(args)
        return await answer(sql, *args)

    monkeypatch.setattr(pg, "fetch", fetch)
    held = ["alice@example.com", "alice", "alice@example.com"]
    _answer(seams, held, ["old@example.com"], {"team": 2, "gone": 0})
    found = await grant_cache._read(ORG, "alice@example.com")
    assert found == grant_cache.GrantMap(
        ranks={"team": 2, "gone": 0},
        spellings=frozenset({"alice@example.com", "alice", "old@example.com"}),
        held=tuple(held),
    )
    (sql,) = seams.pg
    for table in ("loom.namespaces", "loom.sso_links", "loom.namespace_grants"):
        assert table in sql, table
    assert sent == [(ORG, "alice@example.com", True)]
    assert seams.ch == []


async def test_a_person_with_no_grant_row_reads_no_ranks(seams: Seams) -> None:
    """With no grant row the aggregates are NULL: no namespace, and the spellings read."""
    seams.rows = [{"held": ["bob"], "capping": [], "namespaces": None, "ranks": None}]
    found = await grant_cache._read(ORG, "bob")
    assert found == grant_cache.GrantMap(ranks={}, spellings=frozenset({"bob"}), held=("bob",))
    assert len(seams.pg) == 1


async def test_an_unstorable_subject_sends_nothing(seams: Seams) -> None:
    found = await grant_cache._read(ORG, "ann\x00@example.com")
    assert found == grant_cache.GrantMap(
        ranks={}, spellings=frozenset({"ann\x00@example.com"}), held=("ann\x00@example.com",)
    )
    assert seams.pg == [] and seams.ch == []


async def test_the_held_spellings_leave_out_an_address_of_another_subject(seams: Seams) -> None:
    """A stored address that spells a service account's subject is that principal's name:
    it is read, and caps, but is not held."""
    key = "sa:ci@corp.example-0a1b2c"
    _answer(seams, ["person", "person", key], [], {"team": 2})
    found = await grant_cache._read(ORG, "person")
    assert found.held == ("person", "person")
    assert found.spellings == frozenset({"person", key})
    assert found.ranks == {"team": 2}
