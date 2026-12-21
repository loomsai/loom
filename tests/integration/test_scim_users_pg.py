"""SCIM users under the Postgres authority, on a real Postgres (LOOM_PG_DSN) and ClickHouse
(LOOM_CH_HOST), each test in a Postgres database of its own, of the C locale, under which
Postgres's lower() folds ASCII letters alone: the upgrade's one-time step copies every SCIM
user, deactivated and deleted ones too, and stops the boot when a user did not land; a
deactivated row whose email and userName hold a NUL still keeps that email out and is found
by its userName in any case; a userName with a capital past ASCII is found in another case,
and no second live user takes it; a userName, email or subject longer than an index entry
holds is copied, written and found; SCIM's create, patch, deactivation, reactivation and
delete write Postgres alone; the person check of a SCIM-enforced cell admits a person
provisioned after the copy and refuses one deactivated after it, and admits a token's handle
in an org other than the token's own through the account there that holds its person's
verified address, and only on a token issued after the newest link of the person's password
accounts in the token's org, read from the registry's and the links' heads;
`_held_by_another_inactive` answers from the registry's, the links' and the users' heads,
escaping the registry's emails in SQL as `pg.escape_text` does; the export carries a person
deactivated after the upgrade; the cell token's deactivation still reaches every org; and
the reads use their indexes (`server/auth/pg_scim.py`). Every server statement here runs
under the Postgres authority: the run's moved-table check counts any on a copied ClickHouse
table but the copy step's own."""

from __future__ import annotations

import contextlib
import json
import re
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth import (
    account_lifecycle,
    authz,
    login,
    pg_scim,
    pg_sso_links,
    revocation,
    scim,
    scim_people,
    service_accounts,
    sso_links,
)
from server.cli import instance_export
from server.core import cell, mode_steps, pg
from server.core.ch import current_query_tag, query_tag
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import ch_client_from_env, register_rows, unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    yield client
    await client.disconnect()


@pytest.fixture
async def admin(monkeypatch: pytest.MonkeyPatch, ch: Any) -> AsyncIterator[Any]:
    """The server's pool on a migrated database of the test's own and a connection to it,
    with SCIM's downstream steps that are not this table's recorded instead of run, and
    this process's revocation snapshot put back afterwards."""
    import asyncpg

    for name, empty in (
        ("_revoked_jtis", frozenset()),
        ("_revoked_folded", frozenset()),
        ("_revoked_before", {}),
        ("_cut_off", {}),
        ("_recent", []),
        ("_loaded", False),
        ("_loaded_at", 0.0),
    ):
        monkeypatch.setattr(revocation, name, empty)

    @contextlib.asynccontextmanager
    async def unserialized(subject: str) -> AsyncIterator[None]:
        yield

    async def no_wait(cutoff: datetime) -> None:
        return None

    async def stopped(subjects: list[str], **_: Any) -> None:
        return None

    # The subject lease is the leases module's; these tests write one subject at a time.
    monkeypatch.setattr(revocation, "subject_change", unserialized)
    monkeypatch.setattr(revocation, "wait_out", no_wait)
    # The connected-account stop is the knowledge plane's, not this table's.
    monkeypatch.setattr(account_lifecycle, "_stopper", stopped)
    monkeypatch.setattr(settings, "scim_token", "s" * 40)
    authz._ENDED.clear()
    async with own_database(locale="C") as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        conn = await asyncpg.connect(dsn)
        try:
            yield conn
        finally:
            await conn.close()
            await pg.close_pool()
            authz._ENDED.clear()


@pytest.fixture
async def seeded(ch: Any) -> AsyncIterator[list[str]]:
    """The SCIM user ids a test writes to ClickHouse, deleted from it afterwards."""
    ids: list[str] = []
    yield ids
    if ids:
        await ch.execute(
            "DELETE FROM loom.scim_users WHERE id IN {ids:Array(String)}", params={"ids": ids}
        )


def _row(email: str, **row: Any) -> dict[str, Any]:
    """A `loom.scim_users` row as ClickHouse holds it."""
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    return {
        "id": scim.user_id(email),
        "user_name": email,
        "email": email,
        "emails": json.dumps([{"value": email, "type": "work", "primary": True}]),
        "addresses": [email],
        "work_addresses": [email],
        "active": 1,
        "deleted": 0,
        "subjects": [],
        "created_at": now,
        "updated_at": now,
        "version": 1,
        **row,
    }


async def _logged(tag: str) -> list[str]:
    """The ClickHouse statements this process sent under `tag`."""
    client = ch_client_from_env()
    try:
        client.command("SYSTEM FLUSH LOGS query_log")
        rows = client.query(
            "SELECT query FROM system.query_log WHERE type = 'QueryFinish' "
            "AND event_date >= yesterday() AND position(log_comment, {tag:String}) > 0",
            parameters={"tag": tag},
        ).result_rows
    finally:
        client.close()
    return [str(q) for (q,) in rows]


async def _account(
    ch: Any, org: str, owner: str, email: str, *, password: str = "", active: bool = True
) -> str:
    """An SSO account of `owner` in `org` whose contact is `email`, as JIT makes one, or a
    password account with `password`, active or not: its namespace."""
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    namespace = f"ns-{uuid.uuid4().hex[:8]}"
    await register_rows(
        ch,
        [
            {
                "org": org,
                "namespace": namespace,
                "owner_email": owner,
                "contact_email": email,
                "password_hash": password,
                "description": "",
                "tags": [],
                "active": active,
                "visibility": "private",
                "created_at": now,
                "updated_at": now,
            }
        ],
    )
    return namespace


async def _boot(ch: Any, step: str) -> int:
    """`step` as a boot runs it (`boot.carry_moved_queues`), under the tag the run's
    moved-table check exempts: the rows it copied."""
    from server import boot
    from server.erasure.domain.scopes import Unfinished

    with query_tag(f"boot.{step}"):
        return await mode_steps.run_once(step, boot.MODE_STEPS[step](ch, Unfinished()))


async def _boot_scim(ch: Any) -> int:
    """SCIM's copy, then the links': a deactivation revokes the subjects an SSO sign-in
    reaches, which reads the links. The SCIM users copied."""
    copied = await _boot(ch, scim.STEP)
    await _boot(ch, sso_links.STEP)
    return copied


async def _create(email: str, **kw: Any) -> dict[str, Any]:
    entry = [{"value": email, "type": "work", "primary": True}]
    return await scim.create(email, email, active=kw.pop("active", True), emails=entry)


# -- the one-time step of the upgrade's boot ------------------------------------------------


async def test_the_copy_moves_every_user_and_a_deactivated_one_keeps_its_email_out(
    admin: Any, ch: Any, seeded: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scim, "_COPY_PAGE", 2)
    u = uuid.uuid4().hex[:8]
    alice = f"alice-{u}@example.com"
    bob = f"bob-{u}\x00@example.com"
    carol = f"carol-{u}@example.com"
    rows = [
        _row(alice),
        _row(bob, user_name=f"Bób\x00-{u}", active=0, subjects=[f"bob-{u}"]),
        _row(carol, active=0, deleted=1, emails="[]", subjects=[f"carol-{u}\x00"]),
    ]
    seeded.extend(r["id"] for r in rows)
    await ch.insert("loom.scim_users", rows, settings={"async_insert": 0})

    assert await _boot(ch, scim.STEP) >= len(rows)
    for want in rows:
        got = await scim._row(want["id"])
        assert got is not None, want["email"]
        for field in ("user_name", "email", "emails", "addresses", "work_addresses", "subjects"):
            assert got[field] == want[field], field
        assert (got["active"], got["deleted"]) == (want["active"], want["deleted"])
        assert got["created_at"] == want["created_at"].replace(tzinfo=UTC)
    stored = await admin.fetchrow(
        "SELECT org, user_name, email FROM loom.scim_users WHERE id = $1", rows[1]["id"]
    )
    assert tuple(stored) == ("", f"Bób\x010-{u}", f"bob-{u}\x010@example.com")
    # The deactivated row keeps its email out, deleted ones too; a userName in any case finds it.
    assert await scim.deactivated(bob, org="") and await scim.deactivated(carol, org="")
    assert not await scim.deactivated(alice, org="")
    assert (await scim.find(f"BÓB\x00-{u.upper()}") or {}).get("email") == bob
    assert await scim.find(carol) is None
    assert await scim.deleted_subjects([f"carol-{u}\x00", f"bob-{u}"], org="") == {f"carol-{u}\x00"}
    assert await _boot(ch, scim.STEP) == 0


async def test_a_user_the_copy_lost_stops_the_boot(admin: Any, ch: Any, seeded: list[str]) -> None:
    u = uuid.uuid4().hex[:8]
    lost = _row(f"lost-{u}@example.com", active=0)
    seeded.append(lost["id"])
    await ch.insert("loom.scim_users", [lost], settings={"async_insert": 0})
    # Postgres drops the one row, as a lost write would.
    await admin.execute(
        "CREATE FUNCTION loom.lose_one() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        f"IF NEW.id = '{lost['id']}' THEN RETURN NULL; END IF; RETURN NEW; END $$"
    )
    await admin.execute(
        "CREATE TRIGGER lose_one BEFORE INSERT ON loom.scim_users "
        "FOR EACH ROW EXECUTE FUNCTION loom.lose_one()"
    )
    with pytest.raises(RuntimeError, match="the boot stops so that none is lost"):
        await _boot(ch, scim.STEP)
    with pytest.raises(mode_steps.StepOpen, match=scim.STEP):
        await scim.require_copied()


async def test_a_text_longer_than_an_index_entry_is_copied_written_and_found(
    admin: Any, ch: Any, seeded: list[str]
) -> None:
    # Past the 2.7 kB an index entry holds, in text compression does not shrink; the twin
    # shares the first 256 characters of each text, which is all an index keys.
    long = secrets.token_hex(2000)
    name, email, subject = f"Long-{long}", f"{long}@example.com", f"sub-{long}"
    twin = f"{long}-twin@example.com"
    rows = [
        _row(email, user_name=name, active=0),
        _row(twin, user_name=f"{name}-twin"),
        _row(f"gone-{long}@example.com", active=0, deleted=1, emails="[]", subjects=[subject]),
    ]
    seeded.extend(r["id"] for r in rows)
    await ch.insert("loom.scim_users", rows, settings={"async_insert": 0})

    assert await _boot_scim(ch) >= len(rows)
    assert (await scim.find(name.upper()) or {}).get("email") == email
    assert await scim.page(1, 10, email=email) == (1, [await scim.get(rows[0]["id"])])
    assert await scim.page(1, 10, email=twin, work=True) == (1, [await scim.get(rows[1]["id"])])
    assert await scim.deactivated(email, org="") and not await scim.deactivated(twin, org="")
    org = unique_org("scim-long")
    await _account(ch, org, f"long-{long[:8]}", email)
    await _account(ch, org, f"twin-{long[:8]}", twin)
    assert await pg_scim.inactive_reaching("other", f"long-{long[:8]}")
    assert not await pg_scim.inactive_reaching("other", f"twin-{long[:8]}")
    assert await scim.deleted_subjects([subject, f"{subject}-twin"], org="") == {subject}
    # SCIM writes one as well.
    other = f"{secrets.token_hex(2000)}@example.com"
    made = await _create(other)
    assert (await scim.find(other) or {}).get("id") == made["id"]
    assert await scim.page(1, 10, email=other) == (1, [await scim.get(made["id"])])


# -- SCIM in Postgres ------------------------------------------------------------------------


async def test_create_patch_deactivate_reactivate_and_delete_write_postgres_alone(
    admin: Any, ch: Any
) -> None:
    u = uuid.uuid4().hex[:8]
    email = f"dana-{u}@example.com"
    uid = scim.user_id(email)
    tag = f"test.scim_pg.{u}"
    await _boot_scim(ch)

    async def stored() -> dict[str, Any]:
        row = await admin.fetchrow("SELECT * FROM loom.scim_users WHERE id = $1", uid)
        return dict(row)

    with query_tag(tag):
        made = await _create(email)
        row = await stored()
        assert row["org"] == "" and row["active"] and not row["deleted"]
        assert row["user_name"] == email and row["addresses"] == row["work_addresses"] == [email]
        assert (row["created_at"], row["updated_at"]) == (made["created_at"], made["updated_at"])
        assert row["folded"] == email
        assert await scim.get(uid) == {k: v for k, v in row.items() if k != "folded"}

        home = [{"value": f"Home-{u}@example.com", "type": "home"}]
        await scim.update(uid, user_name=f"Dana-{u}", emails=[*json.loads(row["emails"]), *home])
        row = await stored()
        assert row["user_name"] == f"Dana-{u}" and row["updated_at"] > made["updated_at"]
        assert row["folded"] == f"dana-{u}"
        assert row["addresses"] == [email, f"home-{u}@example.com"]
        assert row["work_addresses"] == [email]
        assert (await scim.find(f"dana-{u.upper()}") or {}).get("id") == uid
        assert await scim.page(1, 10, email=f"HOME-{u}@example.com") == (1, [await scim.get(uid)])
        assert await scim.page(1, 10, email=f"home-{u}@example.com", work=True) == (0, [])

        await scim.update(uid, active=False)
        assert not (await stored())["active"] and await scim.deactivated(email, org="")
        await scim.update(uid, active=True)
        assert (await stored())["active"] and not await scim.deactivated(email, org="")

        assert await scim.delete(uid)
        row = await stored()
        assert row["deleted"] and not row["active"] and row["emails"] == "[]"
        assert await scim.get(uid) is None and await scim.deactivated(email, org="")
        assert await scim.find(f"Dana-{u}") is None
    assert not [q for q in await _logged(tag) if "scim_users" in q]


async def test_a_username_with_a_capital_past_ascii_is_found_and_held_in_any_case(
    admin: Any, ch: Any
) -> None:
    await _boot_scim(ch)
    u = uuid.uuid4().hex[:8]
    email = f"elodie-{u}@example.com"
    entry = [{"value": email, "type": "work", "primary": True}]
    made = await scim.create(f"ÉLODIE-{u}@example.com", email, active=True, emails=entry)
    assert (await scim.find(f"élodie-{u}@example.com") or {}).get("id") == made["id"]
    other = f"other-{u}@example.com"
    entry = [{"value": other, "type": "work", "primary": True}]
    with pytest.raises(scim.Exists):
        await scim.create(f"élodie-{u}@example.com", other, active=True, emails=entry)
    taken = await _create(other)
    with pytest.raises(scim.Exists):
        await scim.update(taken["id"], user_name=f"Élodie-{u}@example.com")


async def test_a_scim_enforced_cell_admits_a_person_provisioned_after_the_copy(
    admin: Any, ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "cell", "first")
    monkeypatch.setattr(settings, "scim_token", "lsc_first_" + "a" * 64)
    monkeypatch.setattr(cell, "mode", lambda: "enforced")
    monkeypatch.setattr(cell, "deployment_id", lambda: "it-deployment")
    await _boot_scim(ch)
    u = uuid.uuid4().hex[:8]
    erin = f"erin-{u}@example.com"
    frank = f"frank-{u}@example.com"

    async def refused(subject: str, verified: str = "") -> bool:
        authz._ENDED.clear()  # a decision is remembered for a moment
        return await scim.refuses_subject(subject, org="-", verified_email=verified)

    assert await refused(erin)  # not provisioned
    made = await _create(erin)
    assert not await refused(erin)
    await scim.update(made["id"], active=False)
    assert await refused(erin)
    # An address with no user of its own is provisioned by a work entry of the live user
    # whose verified email the sign-in carries, and by no other entry.
    alias, home = f"alias-{u}@example.com", f"home-{u}@example.com"
    await scim.create(
        frank,
        frank,
        active=True,
        emails=[
            {"value": frank, "type": "work", "primary": True},
            {"value": alias, "type": "work"},
            {"value": home, "type": "home"},
        ],
    )
    assert not await refused(alias, frank)
    assert await refused(home, frank)


async def test_another_org_admits_a_handle_through_the_account_that_holds_its_persons_address(
    admin: Any, ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A handle of a token is the account the token's org holds under it. Another org admits
    it through the one owner of its own active accounts that holds, verified, the address
    that account holds verified, and only while the person is provisioned: statements on
    the registry's and the links' heads, each for the org it reads, and none in ClickHouse.
    An account of the same name with another address admits no one, an inactive account
    that holds the address does not count, and two owners refuse."""
    monkeypatch.setattr(settings, "cell", "first")
    monkeypatch.setattr(settings, "scim_token", "lsc_first_" + "a" * 64)
    monkeypatch.setattr(cell, "mode", lambda: "enforced")
    monkeypatch.setattr(cell, "deployment_id", lambda: "it-deployment")
    # A deactivation reads the service accounts, which refuse until their copy is done.
    await _boot(ch, service_accounts.STEP)
    await _boot_scim(ch)
    strayed: list[str] = []  # the ClickHouse statements a decision sent

    def watched(read: Any) -> Any:
        async def recorded(sql: str, *a: Any, **k: Any) -> Any:
            if current_query_tag() == "auth.scim_people":
                strayed.append(sql)
            return await read(sql, *a, **k)

        return recorded

    for method in ("query_all", "query_one"):
        monkeypatch.setattr(ch, method, watched(getattr(ch, method)))
    u = uuid.uuid4().hex[:8]
    home, asked, third = (unique_org(f"scim-{org}") for org in ("home", "asked", "third"))
    handle, address, other = f"pat-{u}", f"pat-{u}@example.com", f"quinn-{u}@example.com"
    answers: list[bool] = []

    async def refused(org: str) -> bool:
        """What `scim.refuses_auth` asks of `org` for a token of `home` named `handle`."""
        authz._ENDED.clear()  # a decision is remembered for a moment
        issued = int(time.time())
        answers.append(await scim.refuses_subject(handle, org=org, home=home, issued_at=issued))
        return answers[-1]

    await _account(ch, home, handle, address)
    await _account(ch, third, handle, other)
    linked = await _account(ch, asked, f"Patricia-{u}", address, password="argon2-hash")
    # An inactive account of another owner there holds the address verified: it does not count.
    await _account(ch, asked, f"left-{u}", address, active=False)
    await _create(other)
    made = await _create(address)
    # The password account of the org asked holds the address unverified until it is linked.
    assert not await refused(home) and await refused(asked)
    await sso_links.link(address, [(asked, linked)], "test")
    sent = await _statements(lambda: refused(asked))
    assert answers[-1] is False
    assert [(sql, args[:2]) for sql, args in sent[:5]] == [
        (scim_people._PG_OWNER, (home, handle)),
        (scim_people._PG_CONTACTS, (home, handle)),
        (scim_people._PG_HOLDER, (asked, [address])),
        (pg_sso_links._LINKED_SINCE, (home, handle)),
        (scim_people._PG_CONTACTS, (asked, f"patricia-{u}")),
    ]
    # The org that holds the name for another person's address admits no one.
    assert await refused(third)
    # A person who is not provisioned is refused by both orgs.
    await scim.update(made["id"], active=False)
    assert await refused(asked) and await refused(home)
    await scim.update(made["id"], active=True)
    assert not await refused(asked)
    # An unlinked password account of another owner there holds the address unverified.
    await _account(ch, asked, f"unlinked-{u}", address, password="argon2-hash")
    assert not await refused(asked)
    # A second owner there holds the address verified, in another case: two owners refuse.
    await _account(ch, asked, f"second-{u}", address.upper())
    assert await refused(asked)
    assert strayed == []


async def test_another_org_admits_only_a_token_issued_after_the_persons_newest_link(
    admin: Any, ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another org admits a name of the token's org only on a token issued after every
    live link of an active password account of the person in the token's org: whole
    seconds of the link's time, from the end of its margin on
    (`scim_people.link_margin_seconds`), read by one statement on the registry's and the
    links' heads for the token's org, and by none in ClickHouse. A link of an account
    stored under another letter case of its owner counts, and so do one whose account
    names its address with a capital and one the server writes. A row unlinked, a live
    row of an address its account does not name, a
    passwordless account's row, another owner's, an inactive account's and another org's
    refuse no token. The token's own org reads no link time, and an org asked before the
    links' copy has passed admits no one."""
    monkeypatch.setattr(settings, "cell", "first")
    monkeypatch.setattr(settings, "scim_token", "lsc_first_" + "a" * 64)
    monkeypatch.setattr(cell, "mode", lambda: "enforced")
    monkeypatch.setattr(cell, "deployment_id", lambda: "it-deployment")
    await _boot_scim(ch)
    strayed: list[str] = []  # the ClickHouse statements a decision sent
    newer: list[tuple[Any, ...]] = []  # each link-time read: its org, its owner, its rows

    def watched(read: Any) -> Any:
        async def recorded(sql: str, *a: Any, **k: Any) -> Any:
            if current_query_tag() == "auth.scim_people":
                strayed.append(sql)
            return await read(sql, *a, **k)

        return recorded

    async def fetch(sql: str, *args: Any) -> list[Any]:
        rows = await stored(sql, *args)
        if sql == pg_sso_links._LINKED_SINCE:
            newer.append((*args[:2], len(rows)))
        return rows

    for method in ("query_all", "query_one"):
        monkeypatch.setattr(ch, method, watched(getattr(ch, method)))
    stored = pg.fetch
    monkeypatch.setattr(pg, "fetch", fetch)
    u = uuid.uuid4().hex[:8]
    home, asked, third = (unique_org(f"scim-{org}") for org in ("home", "asked", "third"))
    handle = f"pat-{u}"
    address, old, more = (f"{name}-{u}@example.com" for name in ("linked", "old", "more"))
    margin = scim_people.link_margin_seconds()
    second = int(time.time()) - 5000
    newest = datetime.fromtimestamp(second + 0.9, UTC)
    never = datetime.fromtimestamp(second + 100_000, UTC)  # past every token asked below

    async def password_account(org: str, owner: str, email: str, **kw: Any) -> str:
        return await _account(ch, org, owner, email, password="argon2-hash", **kw)

    async def link(email: str, org: str, namespace: str, at: datetime, linked: bool = True) -> None:
        """One row of the links' head: `email` to the account `namespace` of `org`, at `at`."""
        await admin.execute(
            "INSERT INTO loom.sso_links (org, namespace, email, linked, linked_by, linked_at) "
            "VALUES ($1, $2, $3, $4, 'test', $5)",
            org,
            namespace,
            email,
            linked,
            at,
        )

    async def refused(org: str, after: int) -> bool:
        """Whether `org` refuses a token of `home` named `handle` that was issued `after`
        seconds past the second of the newest link."""
        authz._ENDED.clear()  # a decision is remembered for a moment
        newer.clear()
        return await scim.refuses_subject(handle, org=org, home=home, issued_at=second + after)

    account = await password_account(home, f"Pat-{u}", address)
    await link(address, home, account, newest)
    earlier = await password_account(home, handle, more)
    await link(more, home, earlier, newest - timedelta(seconds=5000))
    await _account(ch, asked, f"patricia-{u}", address)
    for email in (address, old, more):
        await _create(email)

    await link(address, home, await password_account(home, handle, address), never, linked=False)
    await link(old, home, account, never)  # the account names `address`, not `old`
    await link(old, home, await _account(ch, home, handle, old), never)
    await link(address, home, await password_account(home, f"lee-{u}", address), never)
    await link(address, home, await password_account(home, handle, address, active=False), never)
    await link(address, third, await password_account(third, handle, address), never)

    assert not await refused(home, -600)
    assert newer == []
    for after in (-600, -1, 0, 1, margin - 1):
        assert await refused(asked, after), after
        assert newer == [(home, handle, 1)], after
    for after in (margin, margin + 300):
        assert not await refused(asked, after), after
        assert newer == [(home, handle, 0)], after
    # A later link whose account names its address with a capital, linked to that spelling.
    relinked = 2000
    spelled = f"Spelled-{u}@example.com"
    capital = await password_account(home, handle, spelled)
    await link(spelled, home, capital, newest + timedelta(seconds=relinked))
    await _create(spelled.lower())
    for after in (margin + 300, relinked + margin - 1):
        assert await refused(asked, after), after
        assert newer == [(home, handle, 1)], after
    assert not await refused(asked, relinked + margin)
    assert newer == [(home, handle, 0)]
    # A link the server writes is stamped by the links' store: the token admitted above
    # was issued before it.
    await sso_links.link(address, [(home, account)], "test")
    assert await refused(asked, relinked + margin)
    assert newer == [(home, handle, 1)]
    assert not await refused(home, relinked + margin)
    assert strayed == []
    # A read of the links before their copy has passed fails, and the org admits no one.
    monkeypatch.setattr(mode_steps, "_passed", set())
    await admin.execute("DELETE FROM loom.mode_step_passes WHERE step = $1", sso_links.STEP)
    with pytest.raises(login.SignInUnavailable) as unread:
        await refused(asked, relinked + margin)
    assert isinstance(unread.value.__cause__, mode_steps.StepOpen)
    assert newer == [] and strayed == []


async def test_another_inactive_user_holds_the_subject_its_email_reaches(
    admin: Any, ch: Any
) -> None:
    # The answers ClickHouse-only gives on the same rows: test_scim_person_live_ch.py.
    u = uuid.uuid4().hex[:8]
    subject = f"gina-{u}"
    email = f"gina-{u}@example.com"
    other = scim.user_id(f"someone-{u}@example.com")
    await _account(ch, unique_org("scim-held"), subject, email)
    await pg_scim.upsert(_row(email, active=0))
    assert await scim._held_by_another_inactive(other, subject)
    await pg_scim.upsert(_row(email))
    assert not await scim._held_by_another_inactive(other, subject)
    # The user itself is not another.
    await pg_scim.upsert(_row(email, active=0))
    assert not await scim._held_by_another_inactive(scim.user_id(email), subject)
    assert not await scim._held_by_another_inactive(other, f"nobody-{u}")


async def test_the_sql_escape_of_a_registry_email_is_pg_escape_text(admin: Any) -> None:
    """`inactive_reaching` escapes the registry's emails in SQL to match the users' escaped
    ones: on text Postgres stores as it is, `escaped_sql` gives `pg.escape_text`."""
    for text in ("a@x.io", "a\x01b@x.io", "\x01\x01a@x.io", "é\x01@x.io"):
        escaped = await admin.fetchval(f"SELECT {pg_scim.escaped_sql('$1::text')}", text)
        assert escaped == pg.escape_text(text), repr(text)


async def test_the_export_carries_a_person_deactivated_after_the_upgrade(
    admin: Any, ch: Any
) -> None:
    await _boot_scim(ch)
    u = uuid.uuid4().hex[:8]
    email = f"hana-{u}@example.com"
    made = await _create(email)
    assert await instance_export.revocations(ch, [("acme", email)]) == []
    await scim.update(made["id"], active=False)
    assert await instance_export.revocations(ch, [("acme", email)]) == [
        {"org": "", "subject": email, "reason": "deactivated by SCIM"}
    ]


async def test_the_cell_tokens_deactivation_reaches_every_org(admin: Any, ch: Any) -> None:
    # The deactivation revokes the tokens the person's subjects made, a read of the
    # service accounts, which refuses until their copy is done too.
    await _boot(ch, service_accounts.STEP)
    await _boot_scim(ch)
    u = uuid.uuid4().hex[:8]
    email = f"ivan-{u}@example.com"
    orgs = [unique_org("scim-a"), unique_org("scim-b")]
    owners = [f"ivan-a-{u}", f"ivan-b-{u}"]
    for org, owner in zip(orgs, owners, strict=True):
        await _account(ch, org, owner, email)
    made = await _create(email, active=False)
    assert made["subjects"] == sorted(owners)
    assert (await scim._row(made["id"]) or {})["subjects"] == sorted(owners)
    rows = await revocation.scim_revocations(owners)
    assert set(rows) == set(owners) and all(r["issued_before"] is None for r in rows.values())


# -- the indexes -----------------------------------------------------------------------------


async def _statements(call: Callable[[], Awaitable[Any]]) -> list[tuple[str, tuple[Any, ...]]]:
    """Each Postgres statement `call` sends, with its arguments, run as it is (`fetchrow`
    and `fetchval` run theirs through `fetch`)."""
    sent: list[tuple[str, tuple[Any, ...]]] = []
    real = pg.fetch

    async def recording(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return await real(sql, *args)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pg, "fetch", recording)
        await call()
    return sent


async def test_the_reads_use_their_indexes(admin: Any) -> None:
    await admin.execute(
        "INSERT INTO loom.scim_users (org, id, user_name, folded, email, addresses, active, "
        "deleted, subjects) SELECT '', 'id-' || n, 'User' || n || '@x.io', "
        "'user' || n || '@x.io', 'u' || n || '@x.io', "
        "ARRAY['u' || n || '@x.io'], n % 100 <> 0, n % 1000 = 0, "
        "CASE WHEN n % 1000 = 0 THEN ARRAY['s' || n] ELSE '{}' END "
        "FROM generate_series(1, 20000) AS n"
    )
    await admin.execute("ANALYZE loom.scim_users")
    reads = {
        "find": await _statements(lambda: scim.find("user77@X.io")),
        "page by address": await _statements(lambda: scim.page(1, 100, email="u77@x.io")),
        "first page": await _statements(lambda: scim.page(1, 100)),
        "inactive": await _statements(lambda: pg_scim.inactive_reaching("id-1", "u300")),
        "deleted subjects": await _statements(lambda: scim.deleted_subjects(["s3000"], org="")),
        "by id": await _statements(lambda: scim.any_deactivated(["u5@x.io"], org="")),
    }
    wanted = {
        "find": ["scim_users_user_name_folded"],
        "page by address": ["scim_users_addresses", "scim_users_addresses"],
        "first page": [None, "scim_users_user_name"],
        "inactive": ["scim_users_inactive"],
        "deleted subjects": ["scim_users_subjects"],
        "by id": ["scim_users_pkey"],
    }
    for read, statements in reads.items():
        for (sql, args), index in zip(statements, wanted[read], strict=True):
            if index is None:  # the count of every live user reads them all
                continue
            plan = "\n".join(r[0] for r in await admin.fetch("EXPLAIN " + sql, *args))
            assert re.search(rf"\b{index}\b", plan), (read, plan)
