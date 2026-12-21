"""A person's aliases (`server.auth.alias_rows`): the claim check, its two statements, the
org's alias lease, and loom.person_aliases rows that carry every column in both stores."""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from server.auth import alias_rows, pg_alias_rows
from server.auth.alias_rows import LIMIT, PENDING, REMOVED, TAKEN, VERIFIED, AliasClaim, AliasRow
from server.core import leases
from server.core.errors import GrantBusyError, PreconditionFailedError, ValidationError
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.schema_ddl import column_names

ROOT = Path(__file__).resolve().parents[2]


def stored(person: str, address: str, state: str = VERIFIED, version: int = 1) -> AliasRow:
    return AliasRow(
        org="acme",
        person=person,
        address=address,
        origin="admin",
        state=state,
        entered_by="op",
        proved_at=None,
        version=version,
    )


def claim(person: str, address: str) -> AliasClaim:
    return AliasClaim(person, address, "admin", PENDING)


def account(
    owner: str, contact: str, *, active: bool = True, verified: bool = True
) -> dict[str, Any]:
    return {"owner_email": owner, "contact_email": contact, "active": active, "verified": verified}


# -- the rows ---------------------------------------------------------------------------------


def test_the_rows_carry_every_column_of_both_tables() -> None:
    """Every write is a whole row: FINAL and an upsert never serve a column's default over
    what a change wrote."""
    assert list(alias_rows.COLUMNS) == column_names("person_aliases")
    pg_ddl = (ROOT / "schemas/pg_migrations/136_person_aliases.sql").read_text()
    body = pg_ddl[pg_ddl.index("CREATE TABLE") :]
    declared = [c for c in re.findall(r"^\s{4}(\w+) ", body, re.M) if c != "PRIMARY"]
    assert declared == list(pg_alias_rows.COLUMNS)


def test_an_alias_id_names_one_row_in_any_case() -> None:
    first = alias_rows.alias_id("acme", "Lee", "Lee@Example.com")
    assert first == alias_rows.alias_id("acme", "lee", "lee@example.com")
    assert first != alias_rows.alias_id("acme", "kim", "lee@example.com")
    assert first != alias_rows.alias_id("other", "lee", "lee@example.com")
    assert stored("Lee", "lee@example.com").alias_id == first


@pytest.mark.parametrize(
    ("address", "refused"),
    [
        ("lee@example.com", False),
        ("lee", True),
        ("@example.com", True),
        ("sa:bot@example.com", True),
        ("lee@exa mple.com", True),
    ],
)
def test_an_alias_is_an_account_address(address: str, refused: bool) -> None:
    assert (alias_rows.address_refusal(address) is not None) is refused


# -- the claim check --------------------------------------------------------------------------


def test_an_address_two_persons_claim_is_refused_for_both() -> None:
    """The outcome never rests on which claim came first; one person claiming twice passes
    once."""
    claims = [claim("lee", "shared@example.com"), claim("kim", "shared@example.com")]
    assert alias_rows.judge(claims, [], [], (), 10) == [TAKEN, TAKEN]
    twice = [claim("lee", "own@example.com"), claim("Lee", "own@example.com")]
    assert alias_rows.judge(twice, [], [], (), 10) == [None, None]


def test_an_address_another_person_holds_or_is_is_taken() -> None:
    held = [stored("kim", "kim2@example.com", PENDING)]
    assert alias_rows.judge([claim("lee", "kim2@example.com")], held, [], (), 10) == [TAKEN]
    # A removed alias frees its address.
    gone = [stored("kim", "kim2@example.com", REMOVED)]
    assert alias_rows.judge([claim("lee", "kim2@example.com")], gone, [], (), 10) == [None]
    # Another account's login name or verified email.
    accounts = [account("kim", "kim@example.com")]
    for address in ("kim", "kim@example.com"):
        assert alias_rows.judge([claim("lee", address)], [], accounts, (), 10) == [TAKEN]
    # The person's own verified email is theirs.
    mine = [account("lee", "lee@example.com")]
    assert alias_rows.judge([claim("Lee", "lee@example.com")], [], mine, (), 10) == [None]


@pytest.mark.parametrize(
    "holder",
    [
        account("old@example.com", "", active=False, verified=False),
        account("old@example.com", "x@example.com", verified=False),
        account("Old@Example.com", "", verified=False),
        account("kim", "OLD@example.com", active=False),
    ],
    ids=["inactive-handle", "unverified-handle", "bare-handle", "inactive-verified-email"],
)
def test_an_address_another_account_holds_in_any_state_is_taken(holder: dict[str, Any]) -> None:
    """An account holds its login handle whatever its state and email, and its verified
    email when it is deactivated too: a claim of either is refused."""
    assert alias_rows.judge([claim("lee", "old@example.com")], [], [holder], (), 10) == [TAKEN]


def test_an_unverified_email_of_another_account_holds_nothing() -> None:
    typed = [account("kim", "old@example.com", verified=False)]
    assert alias_rows.judge([claim("lee", "old@example.com")], [], typed, (), 10) == [None]


def test_the_limit_counts_held_addresses_and_the_claims_passed_before() -> None:
    eight = [stored("lee", f"a{i}@example.com") for i in range(8)]
    claims = [claim("lee", f"new{i}@example.com") for i in range(3)]
    assert alias_rows.judge(claims, eight, [], (), 10) == [None, None, LIMIT]
    # An address the person holds already passes at the limit.
    ten = [stored("lee", f"a{i}@example.com") for i in range(10)]
    assert alias_rows.judge([claim("lee", "a3@example.com")], ten, [], (), 10) == [None]
    # A removal in the same call makes room.
    removal = [("lee", "A0@example.com")]
    assert alias_rows.judge([claim("lee", "new@example.com")], ten, [], removal, 10) == [None]
    assert alias_rows.judge([claim("lee", "new@example.com")], ten, [], (), 10) == [LIMIT]


@pytest.mark.asyncio
async def test_a_check_runs_two_statements_however_many_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH()
    ch.on("FROM loom.person_aliases", [stored("kim", "a7@example.com").__dict__])
    ch.on("FROM loom.namespaces", [account("ray", "a9@example.com")])
    ch.install(monkeypatch, "server.auth.alias_rows")
    claims = [claim("lee", f"a{i}@example.com") for i in range(1000)]
    monkeypatch.setattr(settings, "knowledge_identity_alias_max_per_person", 50)
    passed, refused = await alias_rows.check("acme", claims)
    assert len(ch.calls) == 2
    # Two taken, then the limit of 50 for the rest.
    assert refused == 1000 - 50 and len(passed) == 50
    assert {c.address for c in passed}.isdisjoint({"a7@example.com", "a9@example.com"})
    held, accounts = ch.calls
    assert len(held.params["addresses"]) == 1000 and held.params["persons"] == ["lee"]
    assert "FINAL" in held.sql and "state" not in held.sql.split("WHERE")[1]
    assert "contact_email != ''" in accounts.sql


def test_a_refusal_names_no_other_person() -> None:
    taken = alias_rows.refusal(TAKEN)
    assert isinstance(taken, PreconditionFailedError) and taken.extra["reason"] == TAKEN
    limit = alias_rows.refusal(LIMIT)
    assert isinstance(limit, ValidationError) and limit.extra["reason"] == LIMIT
    assert limit.extra["setting"] == "knowledge_identity_alias_max_per_person"


# -- writes -----------------------------------------------------------------------------------


@pytest.fixture
def no_fleet_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    async def ready() -> None:
        return None

    monkeypatch.setattr(alias_rows, "require_fleet", ready)


@pytest.mark.asyncio
async def test_a_claim_that_changes_nothing_takes_no_lease(
    monkeypatch: pytest.MonkeyPatch, no_fleet_gate: None
) -> None:
    ch = RecordingCH()
    ch.on("FROM loom.person_aliases", [stored("lee", "two@example.com", PENDING).__dict__])
    ch.install(monkeypatch, "server.auth.alias_rows")

    def no_lease(*a: Any, **k: Any) -> Any:
        raise AssertionError("an unchanged claim took the lease")

    monkeypatch.setattr(leases, "cluster_lease", no_lease)
    row, changed = await alias_rows.claim("acme", "lee", "Two@Example.com", entered_by="op")
    assert row.address == "two@example.com" and row.state == PENDING and not changed
    assert not ch.inserted("person_aliases")


@pytest.mark.asyncio
async def test_a_claim_leaves_a_verified_alias_verified(
    monkeypatch: pytest.MonkeyPatch, no_fleet_gate: None
) -> None:
    """Entering an alias the person proved again neither writes nor makes it pending."""
    ch = RecordingCH()
    ch.on("FROM loom.person_aliases", [stored("lee", "two@example.com", VERIFIED).__dict__])
    ch.install(monkeypatch, "server.auth.alias_rows")

    def no_lease(*a: Any, **k: Any) -> Any:
        raise AssertionError("a claim of a held alias took the lease")

    monkeypatch.setattr(leases, "cluster_lease", no_lease)
    row, changed = await alias_rows.claim("acme", "lee", "two@example.com", entered_by="op")
    assert (row.state, changed) == (VERIFIED, False)
    assert not ch.inserted("person_aliases")


@pytest.mark.asyncio
async def test_a_claim_another_change_wrote_first_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, no_fleet_gate: None
) -> None:
    """Two adds of one alias that both read it absent store one row: the second finds the
    first's under the lease."""
    ch = RecordingCH()
    ch.on("FROM loom.person_aliases", [], times=1)
    ch.on("FROM loom.person_aliases", [stored("lee", "two@example.com", PENDING).__dict__])
    ch.on("FROM loom.namespaces", [])
    ch.install(monkeypatch, "server.auth.alias_rows")

    @asynccontextmanager
    async def lease(name: str, **kw: Any) -> Any:
        yield None

    monkeypatch.setattr(leases, "cluster_lease", lease)
    row, changed = await alias_rows.claim("acme", "lee", "two@example.com", entered_by="op")
    assert (row.state, changed) == (PENDING, False)
    assert not ch.inserted("person_aliases")


@pytest.mark.asyncio
async def test_a_claim_stores_the_person_lower_cased(
    monkeypatch: pytest.MonkeyPatch, no_fleet_gate: None
) -> None:
    """A read by person matches the stored value as it is, on the table's key."""
    ch = RecordingCH(strict=False)
    ch.install(monkeypatch, "server.auth.alias_rows")

    @asynccontextmanager
    async def lease(name: str, **kw: Any) -> Any:
        yield None

    monkeypatch.setattr(leases, "cluster_lease", lease)
    row, _ = await alias_rows.claim("acme", "Lee", "Two@Example.com", entered_by="op")
    (written,) = ch.inserted("person_aliases")
    assert (
        (written["person"], written["address"])
        == ("lee", "two@example.com")
        == (
            row.person,
            row.address,
        )
    )
    own = ch.calls[0]
    assert "person IN {persons:Array(String)}" in own.sql and "lowerUTF8" not in own.sql
    assert own.params["persons"] == ["lee"]


@pytest.mark.asyncio
async def test_the_account_read_is_bounded_and_a_full_answer_is_unreadable() -> None:
    """A holder left out would admit wrongly, so the read raises rather than decide on part
    of what it matched."""
    names = ["lee", "two@example.com"]
    limit = len(names) * alias_rows.ACCOUNTS_PER_NAME
    full = RecordingCH().on("FROM loom.namespaces", [account("lee", "")] * (limit + 1))
    with pytest.raises(RuntimeError):
        await alias_rows._accounts_in_clickhouse(full, "acme", ["two@example.com"], ["lee"])
    (read,) = full.calls
    assert "SELECT DISTINCT" in read.sql and read.params["limit"] == limit + 1
    fits = RecordingCH().on("FROM loom.namespaces", [account("lee", "")] * limit)
    assert len(await alias_rows._accounts_in_clickhouse(fits, "acme", names)) == limit


@pytest.mark.asyncio
async def test_a_claim_writes_a_whole_row_under_the_lease(
    monkeypatch: pytest.MonkeyPatch, no_fleet_gate: None
) -> None:
    ch = RecordingCH(strict=False)
    ch.install(monkeypatch, "server.auth.alias_rows")
    taken: list[str] = []

    @asynccontextmanager
    async def lease(name: str, **kw: Any) -> Any:
        taken.append(name)
        yield None

    monkeypatch.setattr(leases, "cluster_lease", lease)
    row, changed = await alias_rows.claim("acme", "lee", "two@example.com", entered_by="op")
    assert changed
    (written,) = ch.inserted("person_aliases")
    assert sorted(written) == sorted(alias_rows.COLUMNS)
    assert written["state"] == PENDING and written["proved_at"] is None
    assert row.version == written["version"] > 0
    # The lease is named by a hash of the org, never the org itself.
    assert taken == [alias_rows._lease_name("acme")] and "acme" not in taken[0]


@pytest.mark.asyncio
async def test_a_held_lease_answers_grant_busy(
    monkeypatch: pytest.MonkeyPatch, no_fleet_gate: None
) -> None:
    RecordingCH(strict=False).install(monkeypatch, "server.auth.alias_rows")

    @asynccontextmanager
    async def busy(name: str, **kw: Any) -> Any:
        raise leases.LeaseBusy(name)
        yield None

    monkeypatch.setattr(leases, "cluster_lease", busy)
    with pytest.raises(GrantBusyError) as raised:
        await alias_rows.claim("acme", "lee", "two@example.com", entered_by="op")
    assert raised.value.status_code == 503 and raised.value.extra["retry_after_s"] > 0


@pytest.mark.asyncio
async def test_a_claim_refused_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, no_fleet_gate: None
) -> None:
    ch = RecordingCH(strict=False)
    ch.on("FROM loom.namespaces", [account("kim", "two@example.com")])
    ch.install(monkeypatch, "server.auth.alias_rows")

    @asynccontextmanager
    async def lease(name: str, **kw: Any) -> Any:
        yield None

    monkeypatch.setattr(leases, "cluster_lease", lease)
    with pytest.raises(PreconditionFailedError):
        await alias_rows.claim("acme", "lee", "two@example.com", entered_by="op")
    assert not ch.inserted("person_aliases")


@pytest.mark.asyncio
async def test_a_proof_verifies_only_its_pending_address(monkeypatch: pytest.MonkeyPatch) -> None:
    pending = stored("lee", "two@example.com", PENDING, version=5)
    ch = RecordingCH(strict=False)
    ch.on("FROM loom.person_aliases", [pending.__dict__])
    ch.install(monkeypatch, "server.auth.alias_rows")

    @asynccontextmanager
    async def lease(name: str, **kw: Any) -> Any:
        yield None

    monkeypatch.setattr(leases, "cluster_lease", lease)
    assert await alias_rows.prove("acme", "lee", pending.alias_id, "other@example.com") is None
    assert await alias_rows.prove("acme", "lee", "not-an-id", "two@example.com") is None
    assert not ch.inserted("person_aliases")
    row = await alias_rows.prove("acme", "lee", pending.alias_id, "Two@Example.com")
    assert row is not None and row.state == VERIFIED and row.proved_at is not None
    assert row.version > 5


@pytest.mark.asyncio
async def test_a_removal_keeps_the_row_removed(
    monkeypatch: pytest.MonkeyPatch, no_fleet_gate: None
) -> None:
    ch = RecordingCH(strict=False)
    ch.on("FROM loom.person_aliases", [stored("lee", "two@example.com").__dict__])
    ch.install(monkeypatch, "server.auth.alias_rows")

    @asynccontextmanager
    async def lease(name: str, **kw: Any) -> Any:
        yield None

    monkeypatch.setattr(leases, "cluster_lease", lease)
    row = await alias_rows.remove("acme", "lee", "TWO@example.com")
    assert row is not None and row.state == REMOVED
    (written,) = ch.inserted("person_aliases")
    # Who entered the alias stays: the op's audit row names who removed it.
    assert written["state"] == REMOVED and written["entered_by"] == "op"
    assert written["version"] > 1


@pytest.mark.asyncio
async def test_a_removal_reaches_the_alias_of_a_person_deactivated_since(
    monkeypatch: pytest.MonkeyPatch, no_fleet_gate: None
) -> None:
    """An admin names the person by the email of an account deactivated since, whose email
    is no longer verified: the alias still comes off, so its address can go to someone
    else. A name that is not the person's reaches no alias of theirs."""
    ch = RecordingCH(strict=False)
    ch.on("FROM loom.namespaces", [account("lee", "lee@example.com", active=False, verified=False)])
    ch.on("FROM loom.person_aliases", [stored("lee", "two@example.com").__dict__])
    ch.install(monkeypatch, "server.auth.alias_rows")

    @asynccontextmanager
    async def lease(name: str, **kw: Any) -> Any:
        yield None

    monkeypatch.setattr(leases, "cluster_lease", lease)
    assert await alias_rows.remove("acme", "kim", "two@example.com") is None
    assert not ch.inserted("person_aliases")
    ch.calls.clear()
    row = await alias_rows.remove("acme", "Lee@Example.com", "two@example.com")
    assert row is not None and (row.person, row.state) == ("lee", REMOVED)
    # The account is read once, in any state, by any email: neither active nor verified is
    # asked. Under the lease only the alias rows are read again.
    (read,) = [c for c in ch.calls if "FROM loom.namespaces" in c.sql]
    where = read.sql.split("WHERE")[1]
    assert "ifNull(active" not in where and "password_hash" not in where
    assert read.params["names"] == ["lee@example.com"]
    assert [c.sql for c in ch.calls].index(read.sql) == 0


# -- the copy into Postgres ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_copy_carries_every_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """Removed rows and those of a person whose erasure has not completed come too: a saga
    still open runs `pg_person_aliases.delete` on the head when it resumes."""
    rows = [
        {**stored("lee", "two@example.com").__dict__},
        {**stored("kim", "kim2@example.com", REMOVED).__dict__},
        {**stored("ray", "ray2@example.com").__dict__, "org": "gone"},
    ]

    async def walk(ch: Any, table: str, key: Any, columns: Any, after: Any) -> Any:
        assert table == "loom.person_aliases" and key == ("org", "person", "address")
        return rows, None

    copied: list[list[dict[str, Any]]] = []

    async def copy_rows(conn: Any, page: list[dict[str, Any]]) -> int:
        copied.append(page)
        return len(page)

    monkeypatch.setattr(alias_rows.boot_copies, "walk", walk)
    monkeypatch.setattr(pg_alias_rows, "copy_rows", copy_rows)
    page = await alias_rows.copy_step(object()).page(None)
    assert page.insert is not None
    await page.insert(object())
    assert copied == [rows]
