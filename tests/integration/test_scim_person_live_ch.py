"""Person decisions use bounded projections on the actual ClickHouse client."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth import (
    authz,
    oauth,
    pg_scim,
    pg_service_accounts,
    scim,
    scim_people,
    service_accounts,
)
from server.core import cell, ch, pg
from server.settings import settings
from tests.integration._resources import register_rows, unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")


class People:
    def __init__(self, client: ch.CHClient):
        self.client = client
        self.org = unique_org("scim-person")
        self.run = uuid.uuid4().hex[:10]
        self.emails: list[str] = []
        self.results: list[tuple[str, dict[str, Any], Any]] = []

    def email(self, label: str) -> str:
        email = f"{label}-{self.run}@example.test"
        self.emails.append(email)
        return email

    async def account(
        self,
        owner: str,
        email: str,
        *,
        password: bool = False,
        org: str = "",
        active: bool = True,
        namespace: str = "",
        at: datetime | None = None,
    ) -> str:
        """One account row, written at `at` (now by default). Naming a `namespace`
        written before writes that account again, as its newer version."""
        namespace = namespace or "account-" + uuid.uuid4().hex[:12]
        now = at or datetime.now(UTC)
        await register_rows(
            self.client,
            [
                {
                    "org": org or self.org,
                    "namespace": namespace,
                    "owner_email": owner,
                    "contact_email": email,
                    "password_hash": "unit-hash" if password else "",
                    "active": active,
                    "created_at": now,
                    "updated_at": now,
                }
            ],
        )
        return namespace

    async def link(
        self,
        email: str,
        namespace: str,
        at: datetime,
        *,
        org: str = "",
        linked: int = 1,
        by: str = "test",
    ) -> None:
        """One link row of `email` to the account `namespace`, written at `at` by `by`.
        A row written again for the same account is its newer version."""
        await self.client.insert(
            "loom.sso_links",
            [
                {
                    "email": email,
                    "org": org or self.org,
                    "namespace": namespace,
                    "linked": linked,
                    "linked_by": by,
                    "linked_at": at,
                    "version": time.time_ns(),
                }
            ],
        )

    async def provision(
        self, email: str, *, active: bool = True, deleted: bool = False, work: tuple[str, ...] = ()
    ) -> None:
        now = datetime.now(UTC)
        row = {
            "id": scim.user_id(email),
            "user_name": email,
            "email": email,
            "emails": "[]",
            "addresses": [email, *work],
            "work_addresses": list(work),
            "active": active,
            "deleted": deleted,
            "subjects": [],
            "created_at": now,
            "updated_at": now,
            "version": time.time_ns(),
        }
        if pg.enabled():  # the authority's table, which every SCIM read under Postgres serves
            await pg_scim.upsert(row)
        else:
            await self.client.insert("loom.scim_users", [row])

    async def personal(
        self,
        subject: str,
        creator: str,
        *,
        lineage: list[str] | None = None,
        expires_at: datetime | None = None,
        revoked_at: datetime | None = None,
    ) -> None:
        row = {
            "org": self.org,
            "name": subject.removeprefix("sa:"),
            "sa_subject": subject,
            "namespaces": [],
            "roles": [],
            "created_by": creator,
            "created_at": datetime.now(UTC),
            "lineage": lineage or [],
            "inherit_creator_grants": True,
            "kind": "personal",
            "expires_at": expires_at,
            "revoked_at": revoked_at,
            "version": time.time_ns(),
        }
        if pg.enabled():  # the authority's head, which every read under Postgres serves
            await pg_service_accounts.upsert(row)
        else:
            await self.client.insert("loom.service_accounts", [row])

    async def refused(self, subject: str, **kwargs: Any) -> bool:
        authz.forget_ended("identity", "")
        return await scim.refuses_subject(subject, org=self.org, **kwargs)


@pytest.fixture
async def people(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[People]:
    client = ch.get_client()
    await client.connect()
    made = People(client)
    monkeypatch.setattr(settings, "cell", "first")
    monkeypatch.setattr(settings, "scim_token", "unit-native-person-policy")
    monkeypatch.setattr(cell, "mode", lambda: "enforced")
    monkeypatch.setattr(cell, "deployment_id", lambda: "unit-native-person-deployment")
    authz._ENDED.clear()
    service_accounts._creators.clear()
    query_all, query_one = client.query_all, client.query_one

    async def all_rows(sql: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        observing_person = ch.current_query_tag() == "auth.scim_people"
        answer = await query_all(sql, params=params, **kwargs)
        if observing_person:
            made.results.append((sql, ch.statement_settings(sql), answer))
        return answer

    async def one_row(sql: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        observing_person = ch.current_query_tag() == "auth.scim_people"
        answer = await query_one(sql, params=params, **kwargs)
        if observing_person:
            made.results.append((sql, ch.statement_settings(sql), answer))
        return answer

    monkeypatch.setattr(client, "query_all", all_rows)
    monkeypatch.setattr(client, "query_one", one_row)
    try:
        yield made
    finally:
        first_error: BaseException | None = None
        try:
            if made.emails:
                await client.execute(
                    "ALTER TABLE loom.scim_users DELETE WHERE id IN {ids:Array(String)} "
                    "SETTINGS mutations_sync = 2",
                    params={"ids": [scim.user_id(e) for e in made.emails]},
                )
        except BaseException as exc:  # noqa: BLE001 — disconnect must still run
            first_error = exc
        try:
            await client.disconnect()
        except BaseException as exc:  # noqa: BLE001 — preserve the first cleanup failure
            if first_error is None:
                first_error = exc
        if first_error is not None:
            raise first_error


async def test_verified_reverse_owner_still_requires_its_own_email(people: People) -> None:
    owner, contact = people.email("owner"), people.email("contact")
    await people.account(owner, contact)
    await people.provision(contact)
    assert await people.refused(contact)
    await people.provision(owner, work=(contact,))
    assert not await people.refused(contact)
    await people.provision(owner, deleted=True)
    assert await people.refused(contact)


async def test_password_contact_only_refuses_until_a_verified_pair_exists(people: People) -> None:
    contact = people.email("password")
    namespace = await people.account("owner", contact, password=True)
    await people.provision(contact)
    assert await people.refused("owner")
    await people.client.insert(
        "loom.sso_links",
        [
            {
                "email": contact,
                "org": people.org,
                "namespace": namespace,
                "linked": 1,
                "linked_by": "test",
                "linked_at": datetime.now(UTC),
                "version": time.time_ns(),
            }
        ],
    )
    assert not await people.refused("owner")


async def test_owner_ambiguity_is_not_hidden_by_limit(people: People) -> None:
    contact = people.email("shared")
    await people.account("first-owner", contact)
    await people.account("second-owner", contact)
    await people.provision(contact)
    assert await people.refused(contact)


async def test_another_org_admits_through_the_one_owner_that_holds_the_address_verified(
    people: People,
) -> None:
    """The owner another org holds for a person is read from that org's active accounts
    that hold the person's address verified: one a sign-in made, in any letter case, and
    a linked password account count; an unlinked password account, an inactive account
    and an account of any other org do not. One owner admits the person, under any
    name; no owner and two owners refuse."""
    home, asked, third = people.org, unique_org("scim-asked"), unique_org("scim-third")
    address, other = people.email("tie"), people.email("other")
    await people.account("pat", address)
    await people.provision(address)
    await people.provision(other)

    async def holder() -> str | None:
        decision = scim_people._Decision(asked, "pat", "", scim_people._now() + 30.0, home=home)
        with ch.own_write_reads(), ch.query_tag("auth.scim_people"):
            return await decision.holder([address])

    async def refused(org: str) -> bool:
        authz.forget_ended("identity", "")
        return await scim.refuses_subject("pat", org=org, home=home, issued_at=int(time.time()))

    await people.account("unlinked", address, password=True, org=asked)
    await people.account("inactive", address, org=asked, active=False)
    await people.account("pat", address, org=third, active=False)
    # An account that held the address and is inactive at its newest version holds none.
    earlier = datetime.now(UTC) - timedelta(minutes=1)
    left = await people.account("left", address, org=asked, at=earlier)
    await people.account("left", address, org=asked, active=False, namespace=left)
    assert await holder() is None
    assert await refused(asked)

    linked = await people.account("Patricia", address, password=True, org=asked)
    await people.client.insert(
        "loom.sso_links",
        [
            {
                "email": address,
                "org": asked,
                "namespace": linked,
                "linked": 1,
                "linked_by": "test",
                "linked_at": datetime.now(UTC),
                "version": time.time_ns(),
            }
        ],
    )
    assert await holder() == "patricia"
    await people.account("patricia", address.upper(), org=asked)
    assert await holder() == "patricia"
    assert not await refused(asked)
    tie = next(row for sql, _, row in reversed(people.results) if "lower(contact_email) IN" in sql)
    assert tie == [{"owner": "patricia", "oversized": 0}]

    # The same name with another person's address is no account of the person.
    await people.account("pat", other, org=third)
    assert await refused(third)

    await people.account("second", address.upper(), org=asked)
    with pytest.raises(scim_people._Refused):
        await holder()
    assert await refused(asked)


@pytest.fixture
async def versions_kept(people: People) -> AsyncIterator[None]:
    """Merges of the link and account tables paused for the case, so every version of a
    row written twice is still a row when a statement reads it: a merge keeps only the
    newest, as `FINAL` does."""
    try:
        await people.client.execute("SYSTEM STOP MERGES loom.sso_links")
        await people.client.execute("SYSTEM STOP MERGES loom.namespaces")
        yield
    finally:
        await people.client.execute("SYSTEM START MERGES loom.sso_links")
        await people.client.execute("SYSTEM START MERGES loom.namespaces")


@pytest.mark.destructive
@pytest.mark.usefixtures("versions_kept")
@pytest.mark.parametrize("by", ["cli:operator", "self", "password-link"])
async def test_another_org_reads_the_newest_link_of_the_persons_password_accounts(
    people: People, by: str
) -> None:
    """Another org admits a name of the token's org only on a token issued after every
    live link of an active password account of the person in the token's org: whole
    seconds of the link's time, from the end of its margin on
    (`scim_people.link_margin_seconds`). The link counts whoever wrote it (`by`), and so
    do one of an account stored under another letter case of its owner and one whose
    account names its address with a capital. A row unlinked at its newest version, a
    live row of an address its account no longer names, a passwordless account's row,
    another owner's, the row of an account inactive at its newest version and another
    org's row refuse no token. The token's own org reads no link time."""
    home, asked, third = people.org, unique_org("scim-asked"), unique_org("scim-third")
    address, old, more = people.email("linked"), people.email("old"), people.email("more")
    margin = scim_people.link_margin_seconds()
    second = int(time.time()) - 5000
    newest = datetime.fromtimestamp(second + 0.9, UTC)
    never = datetime.fromtimestamp(second + 100_000, UTC)  # past every token asked below

    account = await people.account("Pat", address, password=True)
    await people.link(address, account, newest, by=by)
    earlier = await people.account("pat", more, password=True)
    await people.link(more, earlier, newest - timedelta(seconds=5000))
    await people.account("patricia", address, org=asked)
    for email in (address, old, more):
        await people.provision(email)

    unlinked = await people.account("pat", address, password=True)
    await people.link(address, unlinked, never)
    await people.link(address, unlinked, never, linked=0)  # its newer version
    await people.link(old, account, never)  # the account names `address`, not `old`
    passwordless = await people.account("pat", old)
    await people.link(old, passwordless, never)
    another = await people.account("lee", address, password=True)
    await people.link(address, another, never)
    before = datetime.now(UTC) - timedelta(minutes=1)
    inactive = await people.account("pat", address, password=True, at=before)
    await people.account("pat", address, password=True, active=False, namespace=inactive)
    await people.link(address, inactive, never)
    elsewhere = await people.account("pat", address, password=True, org=third)
    await people.link(address, elsewhere, never, org=third)

    async def refused(org: str, after: int) -> bool:
        authz.forget_ended("identity", "")
        people.results.clear()
        return await scim.refuses_subject("pat", org=org, home=home, issued_at=second + after)

    def link_times() -> list[Any]:
        return [row for sql, _, row in people.results if "AS newer" in sql]

    assert not await refused(home, -600)
    assert link_times() == []
    for after in (-600, -1, 0, 1, margin - 1):
        assert await refused(asked, after), after
        assert link_times() == [{"newer": 1}], after
    for after in (margin, margin + 300):
        assert not await refused(asked, after), after
        assert link_times() == [None], after

    # A later link whose account names its address with a capital, linked to that spelling.
    relinked = 2000
    lower = people.email("spelled")
    spelled = lower.capitalize()
    capital = await people.account("pat", spelled, password=True)
    await people.link(spelled, capital, newest + timedelta(seconds=relinked), by=by)
    await people.provision(lower)
    for after in (margin + 300, relinked + margin - 1):
        assert await refused(asked, after), after
        assert link_times() == [{"newer": 1}], after
    assert not await refused(asked, relinked + margin)
    assert link_times() == [None]


async def test_another_inactive_user_holds_the_subject_its_email_reaches(people: People) -> None:
    # The answers the Postgres authority gives on the same rows: test_scim_users_pg.py.
    owner, contact = people.email("held-owner"), people.email("held")
    await people.account(owner, contact)
    other = scim.user_id(people.email("someone"))
    await people.provision(contact, active=False)
    assert await scim._held_by_another_inactive(other, owner)
    await people.provision(contact)
    assert not await scim._held_by_another_inactive(other, owner)
    # The user itself is not another.
    await people.provision(contact, active=False)
    assert not await scim._held_by_another_inactive(scim.user_id(contact), owner)
    assert not await scim._held_by_another_inactive(other, people.email("nobody"))


@pytest.mark.parametrize("count,refused", [(1024, False), (1025, True)])
async def test_native_contact_aggregate_does_not_accept_a_truncated_prefix(
    people: People, count: int, refused: bool
) -> None:
    email = people.email("bounded")
    now = datetime.now(UTC)
    await people.client.insert(
        "loom.namespaces",
        [
            {
                "org": people.org,
                "namespace": f"account-{i}",
                "owner_email": "owner",
                "contact_email": email,
                "active": True,
                "created_at": now,
                "updated_at": now,
            }
            for i in range(count)
        ],
    )
    await people.provision(email)
    assert await people.refused("owner") is refused
    aggregate = next(row for sql, _, row in people.results if "AS account_count" in sql)
    assert aggregate["account_count"] == count
    assert len(aggregate["accounts"]) == (0 if refused else count)


async def test_native_contact_bytes_return_only_overflow_metadata(people: People) -> None:
    await people.account("owner", "x" * 65537)
    assert await people.refused("owner")
    aggregate = next(row for sql, _, row in people.results if "AS account_count" in sql)
    assert aggregate["account_bytes"] == 65537
    assert aggregate["accounts"] == []
    assert len(json.dumps(aggregate).encode()) < 1024


async def test_work_alias_lookup_transfers_only_the_requested_intersection(people: People) -> None:
    owner, contact = people.email("owner"), people.email("work")
    await people.account("owner", owner)
    await people.account("owner", contact, password=True)
    unrelated = tuple(f"unused-{n}@example.test" for n in range(3000))
    await people.provision(owner, work=(*unrelated, contact))
    assert not await people.refused("owner")
    alias = next(row for sql, _, row in people.results if "groupUniqArray" in sql)
    assert alias == {"qualified": [contact]}
    assert len(json.dumps(alias).encode()) < 256


@pytest.mark.parametrize("lineage_count,refused", [(1023, False), (1024, True)])
async def test_native_repeated_edges_share_the_aggregate_budget(
    people: People, lineage_count: int, refused: bool
) -> None:
    creator = people.email("creator")
    await people.provision(creator)
    await people.personal("sa:personal:one", creator, lineage=[creator] * lineage_count)
    assert await people.refused("sa:personal:one") is refused


async def test_native_fresh_reader_does_not_reuse_the_inheritance_cache(people: People) -> None:
    creator = people.email("creator")
    await people.provision(creator)
    await people.personal("sa:personal:one", creator)
    cached = await service_accounts.read_sa_creator(people.org, "sa:personal:one")
    assert cached is not None and cached.subject == creator
    await people.personal("sa:personal:one", creator, revoked_at=datetime.now(UTC))
    assert await people.refused("sa:personal:one")
    current = await service_accounts._creator_row(people.org, "sa:personal:one")
    assert current is not None and current["revoked_at"] is not None


async def test_native_fresh_reader_projects_an_oversized_creator_to_metadata(
    people: People,
) -> None:
    await people.personal("sa:personal:one", "x" * 65537)
    assert await people.refused("sa:personal:one")
    current = await service_accounts._creator_row(people.org, "sa:personal:one")
    assert current is not None and current["created_by"] == ""
    assert current["subject_bytes"] == 65537
    assert current["lineage"] == []
    assert await service_accounts.read_sa_creator(people.org, "sa:personal:one") is None


@pytest.mark.parametrize("expired", [False, True])
async def test_native_expiry_uses_the_current_service_account_row(
    people: People, expired: bool
) -> None:
    creator = people.email("creator")
    await people.provision(creator)
    expires = datetime.now(UTC) + timedelta(minutes=-1 if expired else 1)
    await people.personal("sa:personal:one", creator, expires_at=expires)
    assert await people.refused("sa:personal:one") is expired


@pytest.mark.parametrize("read_timeout", [0, 2.5])
async def test_actual_client_accepts_finite_remaining_statement_budgets(
    people: People, monkeypatch: pytest.MonkeyPatch, read_timeout: float
) -> None:
    monkeypatch.setattr(settings, "ch_timeout_read_s", read_timeout)
    email = people.email("budget")
    await people.account("owner", email)
    await people.provision(email)
    people.results.clear()
    with ch.statement_timeout(1.75):
        assert not await people.refused("owner")
    assert len(people.results) >= 3
    for _, applied, _ in people.results:
        assert 0 < applied["max_execution_time"] <= 1.75


async def test_real_person_queries_report_their_physical_work(
    people: People, record_property: Callable[[str, Any], None]
) -> None:
    email = people.email("query-log")
    await people.account("owner", email)
    await people.provision(email)
    before = await people.client.query_one("SELECT now64(6) AS started")
    assert before is not None
    assert not await people.refused("owner")
    await people.client.execute("SYSTEM FLUSH LOGS query_log")
    rows = await people.client.query_all(
        "SELECT query_duration_ms, read_rows, read_bytes, memory_usage FROM system.query_log "
        "WHERE type = 'QueryFinish' AND log_comment = 'auth.scim_people' "
        "AND event_time_microseconds >= {started:DateTime64(6)} "
        "ORDER BY event_time_microseconds LIMIT 20",
        params={"started": before["started"]},
    )
    assert len(rows) >= 3
    assert any(int(row["read_rows"]) > 0 for row in rows)
    record_property("scim_person_query_log", json.dumps(rows, default=str))


async def test_callback_resolves_verified_work_alias_before_enforcement(
    people: People, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, contact = people.email("callback-owner"), people.email("callback-contact")
    namespace = await people.account(owner, contact)
    await people.provision(owner, work=(contact,))
    monkeypatch.setattr(settings, "oidc_jit_provision", False)
    observed = await oauth._account_for(contact, {"kind": "dashboard"}, "unused-upstream")
    assert observed == (owner, people.org, [namespace], ["writer"])
