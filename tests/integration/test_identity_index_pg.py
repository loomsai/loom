"""The router's email-to-org index against real Postgres (server/router/identity.py,
router migration 010): rows keyed by an HMAC of the email, written only by the org's own
cell, raised and never lowered but by a reconcile pass, read whole by the first cell and by
a later cell for its own orgs; personal orgs made once per email under the email lock; the
org's deleted post and the reconcile deleting rows; and a key rotation leaving no row under
the old key; and the mail domains orgs verify, one org a domain, claimed only by the org's
own cell, listed for it, answered by `check` and `lookup`, and deleted with the org. Needs
LOOM_ROUTER_PG_DSN."""

from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import pytest

from server.router import directory, identity, orgs
from server.router.app import placement_refusal
from server.settings import settings
from tests.integration._pg_database import create_database, drop_database

FIRST, LATER = "eu-1", "eu-2"
TOKENS = {name: "lcr_" + hashlib.sha256(name.encode()).hexdigest() * 2 for name in (FIRST, LATER)}
KEY_1 = "1" * 64
KEY_2 = "2" * 64


def _presented(name: str) -> str:
    return hashlib.sha256(TOKENS[name].encode()).hexdigest()


@pytest.fixture
async def router_db(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """A migrated directory of the test's own with two serving cells and one key."""
    import asyncpg

    admin = os.environ.get("LOOM_ROUTER_PG_DSN") or pytest.skip("LOOM_ROUTER_PG_DSN not set")
    name, dsn = await create_database(admin)
    monkeypatch.setattr(settings, "router_pg_dsn", dsn)
    monkeypatch.setattr(settings, "router_identity_lookup_keys", f'{{"1": "{KEY_1}"}}')
    monkeypatch.setattr(directory, "_pool", None)
    await directory.migrate()
    conn = await asyncpg.connect(dsn)
    try:
        for cell, first in ((FIRST, True), (LATER, False)):
            await conn.execute(
                "INSERT INTO loom_router.cells (cell, is_first, host, state, mode, "
                "placements_max, credential_sha256, deployment_id) "
                "VALUES ($1, $2, $3, 'serving', 'enforced', NULL, $4, $5)",
                cell,
                first,
                f"{cell}.example.test",
                _presented(cell),
                f"dep-{cell}",
            )
            await conn.execute(
                "UPDATE loom_router.cells SET reconciled_generation = mutation_generation "
                "WHERE cell = $1",
                cell,
            )
        yield conn
    finally:
        await conn.close()
        await directory.close()
        await drop_database(admin, name)


async def _org(name: str, *, any_cell: bool = False) -> dict[str, Any]:
    return await orgs.create(
        FIRST,
        _presented(FIRST),
        name=name,
        display_name=name.title(),
        origin="admin",
        actor="admin@example.com",
        refusal=placement_refusal,
        any_cell=any_cell,
    )


def _entry(email: str, org: str, role: str = "member", verified: bool = True) -> identity.Entry:
    return identity.Entry(email, org, role, verified)


async def _rows(conn: Any) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        "SELECT email_key, key_id, org, role, verified FROM loom_router.identity_orgs "
        "ORDER BY org, key_id"
    )
    return [dict(r) for r in rows]


async def test_a_row_holds_a_keyed_hash_never_the_email(router_db: Any) -> None:
    await _org("acme")
    written = await identity.add(FIRST, _presented(FIRST), [_entry(" Bob@Acme.COM ", "acme")])
    assert written == 1
    (row,) = await _rows(router_db)
    assert row["key_id"] == 1 and row["org"] == "acme"
    assert row["role"] == "member" and row["verified"] is True
    assert bytes(row["email_key"]) == identity.email_keys("bob@acme.com")[0][1]
    stored = await router_db.fetchval(
        "SELECT row_to_json(i)::text FROM loom_router.identity_orgs i"
    )
    assert "bob" not in stored.lower()


async def test_an_add_raises_a_row_and_never_lowers_it(router_db: Any) -> None:
    await _org("acme")
    add = identity.add
    await add(FIRST, _presented(FIRST), [_entry("bob@acme.com", "acme", "invited", False)])
    await add(FIRST, _presented(FIRST), [_entry("bob@acme.com", "acme", "owner", True)])
    await add(FIRST, _presented(FIRST), [_entry("bob@acme.com", "acme", "member", False)])
    (row,) = await _rows(router_db)
    assert (row["role"], row["verified"]) == ("owner", True)
    # One post naming the email twice writes its highest role and any verified flag.
    await add(
        FIRST,
        _presented(FIRST),
        [_entry("ann@acme.com", "acme", "owner", False), _entry("ANN@acme.com", "acme")],
    )
    ann = [r for r in await _rows(router_db) if r["role"] == "owner" and r["verified"]]
    assert len(ann) == 2


async def test_a_cell_writes_rows_only_for_its_own_orgs(router_db: Any) -> None:
    await _org("acme")  # placed on the first cell
    with pytest.raises(orgs.OrgRefused) as refused:
        await identity.add(LATER, _presented(LATER), [_entry("bob@acme.com", "acme")])
    assert refused.value.code == "ORG_NOT_PLACED"
    with pytest.raises(orgs.OrgRefused):
        await identity.add(FIRST, _presented(LATER), [_entry("bob@acme.com", "acme")])
    with pytest.raises(orgs.OrgRefused) as refused:
        await identity.remove(LATER, _presented(LATER), "bob@acme.com", "acme")
    assert refused.value.code == "ORG_NOT_PLACED"
    assert await _rows(router_db) == []


async def test_the_first_cell_looks_up_every_active_org_best_first(
    router_db: Any,
) -> None:
    for name in ("acme", "beta", "gamma", "delta"):
        await _org(name)
    rows = [
        _entry("bob@acme.com", "acme", "member", False),
        _entry("bob@acme.com", "beta", "invited", False),
        _entry("bob@acme.com", "gamma", "member", True),
        _entry("bob@acme.com", "delta", "owner", True),
    ]
    await identity.add(FIRST, _presented(FIRST), rows)
    found = (await identity.lookup(FIRST, _presented(FIRST), "BOB@acme.com"))["orgs"]
    assert [(r["org"], r["role"], r["verified"]) for r in found] == [
        ("delta", "owner", True),
        ("gamma", "member", True),
        ("acme", "member", False),
        ("beta", "invited", False),
    ]
    assert found[0]["display_name"] == "Delta" and found[0]["host"] == f"{FIRST}.example.test"
    assert await identity.lookup(FIRST, _presented(FIRST), "ann@acme.com") == {
        "orgs": [],
        "domain": None,
    }
    with pytest.raises(orgs.OrgRefused):
        await identity.lookup(LATER, _presented(FIRST), "bob@acme.com")
    # A suspended org is not listed.
    row = await router_db.fetchrow(
        "SELECT version FROM loom_router.org_directory WHERE org = 'delta'"
    )
    await orgs.update(
        FIRST,
        _presented(FIRST),
        name="delta",
        version=row["version"],
        actor="admin@example.com",
        state="suspended",
    )
    listed = (await identity.lookup(FIRST, _presented(FIRST), "bob@acme.com"))["orgs"]
    assert "delta" not in {r["org"] for r in listed}


async def test_a_later_cell_looks_up_only_its_own_orgs(router_db: Any) -> None:
    await _org("acme")
    placed = await _org("beta", any_cell=True)  # the later cell holds fewer orgs
    assert placed["cell"] == LATER
    await identity.add(FIRST, _presented(FIRST), [_entry("bob@acme.com", "acme")])
    await identity.add(LATER, _presented(LATER), [_entry("bob@acme.com", "beta", "owner")])
    everywhere = (await identity.lookup(FIRST, _presented(FIRST), "bob@acme.com"))["orgs"]
    assert {(r["org"], r["cell"]) for r in everywhere} == {("acme", FIRST), ("beta", LATER)}
    own = (await identity.lookup(LATER, _presented(LATER), "bob@acme.com"))["orgs"]
    assert [(r["org"], r["role"], r["host"]) for r in own] == [
        ("beta", "owner", f"{LATER}.example.test")
    ]


async def test_a_personal_org_is_made_once_per_email(router_db: Any) -> None:
    async def ask() -> dict[str, Any]:
        return await identity.personal_org(
            FIRST, _presented(FIRST), "Bob@Acme.com", placement_refusal
        )

    made = await asyncio.gather(*(ask() for _ in range(4)))
    assert len({m["org"] for m in made}) == 1
    assert sorted(m["created"] for m in made) == [False, False, False, True]
    org = made[0]["org"]
    assert org.startswith("u-") and len(org) == 14 and org[2:].isalnum()
    row = await router_db.fetchrow(
        "SELECT origin, state, display_name, owner_claim_sha256 FROM loom_router.org_directory "
        "WHERE org = $1",
        org,
    )
    assert dict(row) == {
        "origin": "jit",
        "state": "active",
        "display_name": "Personal",
        "owner_claim_sha256": None,
    }
    (owner,) = await _rows(router_db)
    assert (owner["org"], owner["role"], owner["verified"]) == (org, "owner", True)
    audit = await router_db.fetchval(
        "SELECT detail::text FROM loom_router.audit WHERE action = 'org_create' AND actor = 'jit'"
    )
    assert "bob" not in audit.lower()
    assert await identity.check(FIRST, _presented(FIRST), "bob@acme.com", org) == ["owner"]
    assert await identity.check(FIRST, _presented(FIRST), "ann@acme.com", org) == []
    again = await ask()
    assert (again["org"], again["created"]) == (org, False)


async def test_check_answers_only_a_personal_orgs_owner_row(router_db: Any) -> None:
    await _org("acme")  # origin admin
    await identity.add(FIRST, _presented(FIRST), [_entry("bob@acme.com", "acme", "owner")])
    assert await identity.check(FIRST, _presented(FIRST), "bob@acme.com", "acme") == []


async def test_a_reconcile_lowers_and_deletes_what_its_pass_did_not_see(router_db: Any) -> None:
    await _org("acme")
    p = _presented(FIRST)
    await identity.add(FIRST, p, [_entry("old@acme.com", "acme"), _entry("bob@acme.com", "acme")])
    await identity.add(FIRST, p, [_entry("bob@acme.com", "acme", "owner", True)])
    # Both rows were last seen before the pass began.
    await router_db.execute(
        "UPDATE loom_router.identity_orgs SET seen_at = now() - interval '1 hour'"
    )
    t0 = await identity.reconcile_begin(FIRST, p, "acme")
    await identity.add(FIRST, p, [_entry("bob@acme.com", "acme", "member", False)], t0)
    # A second account naming bob on a later page only raises.
    await identity.add(FIRST, p, [_entry("bob@acme.com", "acme", "invited", True)], t0)
    assert await identity.reconcile_finish(FIRST, p, "acme", t0, keep_owner=False) == 1
    (bob,) = await _rows(router_db)
    assert (bob["role"], bob["verified"]) == ("member", True)


async def test_a_reconcile_keeps_a_row_a_live_add_wrote_within_the_grace(router_db: Any) -> None:
    await _org("acme")
    p = _presented(FIRST)
    await identity.add(FIRST, p, [_entry("new@acme.com", "acme", "member", True)])
    t0 = await identity.reconcile_begin(FIRST, p, "acme")
    await identity.add(FIRST, p, [_entry("new@acme.com", "acme", "member", False)], t0)
    assert await identity.reconcile_finish(FIRST, p, "acme", t0, keep_owner=False) == 0
    (row,) = await _rows(router_db)
    assert row["verified"] is True  # the pass never lowers a row seen after its t0


async def test_a_reconcile_keeps_a_personal_orgs_owner_until_its_first_account(
    router_db: Any,
) -> None:
    made = await identity.personal_org(FIRST, _presented(FIRST), "bob@acme.com", placement_refusal)
    org, p = made["org"], _presented(made["cell"])
    await router_db.execute(
        "UPDATE loom_router.identity_orgs SET seen_at = now() - interval '1 hour'"
    )
    t0 = await identity.reconcile_begin(made["cell"], p, org)
    assert await identity.reconcile_finish(made["cell"], p, org, t0, keep_owner=True) == 0
    assert await identity.reconcile_finish(made["cell"], p, org, t0, keep_owner=False) == 1


@pytest.mark.parametrize("why", ["unclaimed too long", "newer key"])
async def test_a_reconcile_deletes_an_owner_row_no_account_ever_claimed(
    router_db: Any, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    made = await identity.personal_org(FIRST, _presented(FIRST), "bob@acme.com", placement_refusal)
    org, p = made["org"], _presented(made["cell"])
    await router_db.execute(
        "UPDATE loom_router.identity_orgs SET seen_at = now() - interval '1 hour'"
    )
    if why == "newer key":
        keys = f'{{"1": "{KEY_1}", "2": "{KEY_2}"}}'
        monkeypatch.setattr(settings, "router_identity_lookup_keys", keys)
    else:
        await router_db.execute(
            "UPDATE loom_router.identity_orgs SET created_at = now() - make_interval(secs => $1)",
            identity.UNCLAIMED_OWNER_S + 60,
        )
    t0 = await identity.reconcile_begin(made["cell"], p, org)
    assert await identity.reconcile_finish(made["cell"], p, org, t0, keep_owner=True) == 1
    assert await identity.rows_under(1) == 0  # nothing is left to block the key's removal


async def test_an_orgs_deleted_post_deletes_its_rows(router_db: Any) -> None:
    await _org("acme")
    await _org("beta")
    p = _presented(FIRST)
    await identity.add(FIRST, p, [_entry("bob@acme.com", "acme"), _entry("bob@acme.com", "beta")])
    row = await router_db.fetchrow(
        "SELECT version FROM loom_router.org_directory WHERE org = 'acme'"
    )
    await orgs.update(FIRST, p, name="acme", version=row["version"], actor="a", state="suspended")
    await orgs.delete(FIRST, p, name="acme", actor="a", grace_s=0, immediate=True, reason="test")
    await orgs.deleted(FIRST, p, "acme")
    assert [r["org"] for r in await _rows(router_db)] == ["beta"]
    with pytest.raises(orgs.OrgRefused):  # nothing is written for a deleted org
        await identity.add(FIRST, p, [_entry("bob@acme.com", "acme")])


async def test_a_rotation_reads_both_keys_and_leaves_no_row_under_the_old_key(
    router_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _org("acme")
    p = _presented(FIRST)
    await identity.add(FIRST, p, [_entry("bob@acme.com", "acme", "owner", True)])
    monkeypatch.setattr(
        settings, "router_identity_lookup_keys", f'{{"1": "{KEY_1}", "2": "{KEY_2}"}}'
    )
    # Read under both keys, written under the newest.
    (found,) = (await identity.lookup(FIRST, p, "bob@acme.com"))["orgs"]
    assert found["role"] == "owner"
    await identity.add(FIRST, p, [_entry("bob@acme.com", "acme")])
    assert [r["key_id"] for r in await _rows(router_db)] == [1, 2]
    assert await identity.rows_under(1) == 1
    # A reconcile pass writes every row under the newest key and deletes the old.
    await router_db.execute(
        "UPDATE loom_router.identity_orgs SET seen_at = now() - interval '1 hour'"
    )
    t0 = await identity.reconcile_begin(FIRST, p, "acme")
    await identity.add(FIRST, p, [_entry("bob@acme.com", "acme", "owner", True)], t0)
    assert await identity.reconcile_finish(FIRST, p, "acme", t0, keep_owner=False) == 1
    assert await identity.rows_under(1) == 0
    assert await identity.remove(FIRST, p, "bob@acme.com", "acme") == 1


# ── verified mail domains ─────────────────────────────────────────────────
async def _domains(conn: Any) -> list[tuple[str, str]]:
    rows = await conn.fetch("SELECT domain, org FROM loom_router.org_domains ORDER BY domain")
    return [(r["domain"], r["org"]) for r in rows]


async def test_one_org_holds_a_domain(router_db: Any) -> None:
    await _org("acme")
    await _org("beta")
    p = _presented(FIRST)
    first = await identity.domain_claim(FIRST, p, "acme", "acme.com")
    again = await identity.domain_claim(FIRST, p, "acme", "acme.com")
    assert again >= first  # the same org's claim only moves its time
    with pytest.raises(orgs.OrgRefused) as claimed:
        await identity.domain_claim(FIRST, p, "beta", "acme.com")
    assert (claimed.value.status, claimed.value.code) == (409, "DOMAIN_CLAIMED")
    assert await _domains(router_db) == [("acme.com", "acme")]
    await identity.domain_claim(FIRST, p, "acme", "acme.de")
    listed = await identity.domains(FIRST, p, "acme")
    assert [d["domain"] for d in listed] == ["acme.com", "acme.de"]
    assert datetime.fromisoformat(listed[0]["verified_at"]) == again
    assert await identity.domains(FIRST, p, "beta") == []
    assert await identity.domain_release(FIRST, p, "beta", "acme.com") == 0
    assert await identity.domain_release(FIRST, p, "acme", "acme.com") == 1
    await identity.domain_claim(FIRST, p, "beta", "acme.com")  # free once released
    assert await _domains(router_db) == [("acme.com", "beta"), ("acme.de", "acme")]


async def test_a_cell_claims_domains_only_for_its_own_orgs(router_db: Any) -> None:
    await _org("acme")  # placed on the first cell
    with pytest.raises(orgs.OrgRefused) as refused:
        await identity.domain_claim(LATER, _presented(LATER), "acme", "acme.com")
    assert refused.value.code == "ORG_NOT_PLACED"
    with pytest.raises(orgs.OrgRefused):
        await identity.domain_claim(FIRST, _presented(LATER), "acme", "acme.com")
    await identity.domain_claim(FIRST, _presented(FIRST), "acme", "acme.com")
    with pytest.raises(orgs.OrgRefused) as refused:
        await identity.domain_release(LATER, _presented(LATER), "acme", "acme.com")
    assert refused.value.code == "ORG_NOT_PLACED"
    with pytest.raises(orgs.OrgRefused) as refused:
        await identity.domains(LATER, _presented(LATER), "acme")
    assert refused.value.code == "ORG_NOT_PLACED"
    assert await _domains(router_db) == [("acme.com", "acme")]


async def test_check_and_lookup_answer_the_domains_org(router_db: Any) -> None:
    await _org("acme")
    placed = await _org("beta", any_cell=True)
    assert placed["cell"] == LATER
    await identity.domain_claim(FIRST, _presented(FIRST), "acme", "acme.com")
    await identity.domain_claim(LATER, _presented(LATER), "beta", "xn--bcher-kva.de")
    p = _presented(FIRST)
    assert await identity.check(FIRST, p, "Ann@ACME.com", "acme") == ["domain"]
    assert await identity.check(FIRST, p, "ann@sub.acme.com", "acme") == []
    found = await identity.lookup(FIRST, p, "ann@Acme.com")
    assert found["orgs"] == [] and found["domain"] == {
        "org": "acme",
        "display_name": "Acme",
        "legacy_name": False,
        "role": "member",
        "verified": False,
        "cell": FIRST,
        "host": f"{FIRST}.example.test",
    }
    # An internationalized domain matches its email's in either spelling; a later cell
    # reads only its own orgs' domains.
    assert (await identity.lookup(FIRST, p, "ann@bücher.de"))["domain"]["org"] == "beta"
    later = _presented(LATER)
    assert (await identity.lookup(LATER, later, "ann@bücher.de"))["domain"]["org"] == "beta"
    assert (await identity.lookup(LATER, later, "ann@acme.com"))["domain"] is None
    # A suspended org's domain routes nobody.
    row = await router_db.fetchrow(
        "SELECT version FROM loom_router.org_directory WHERE org = 'acme'"
    )
    await orgs.update(FIRST, p, name="acme", version=row["version"], actor="a", state="suspended")
    assert (await identity.lookup(FIRST, p, "ann@acme.com"))["domain"] is None


async def test_check_answers_a_personal_orgs_owner_and_its_domain_together(
    router_db: Any,
) -> None:
    made = await identity.personal_org(FIRST, _presented(FIRST), "bob@acme.com", placement_refusal)
    org, cell_name = made["org"], made["cell"]
    await identity.domain_claim(cell_name, _presented(cell_name), org, "acme.com")
    answer = await identity.check(cell_name, _presented(cell_name), "bob@acme.com", org)
    assert answer == ["owner", "domain"]


async def test_an_orgs_deleted_post_frees_its_domains(router_db: Any) -> None:
    await _org("acme")
    await _org("beta")
    p = _presented(FIRST)
    await identity.domain_claim(FIRST, p, "acme", "acme.com")
    await identity.domain_claim(FIRST, p, "beta", "beta.com")
    row = await router_db.fetchrow(
        "SELECT version FROM loom_router.org_directory WHERE org = 'acme'"
    )
    await orgs.update(FIRST, p, name="acme", version=row["version"], actor="a", state="suspended")
    with pytest.raises(orgs.OrgRefused):  # a suspended org keeps its domain
        await identity.domain_claim(FIRST, p, "beta", "acme.com")
    await orgs.delete(FIRST, p, name="acme", actor="a", grace_s=0, immediate=True, reason="test")
    await orgs.deleted(FIRST, p, "acme")
    assert await _domains(router_db) == [("beta.com", "beta")]
    await orgs.deleted(FIRST, p, "acme")  # a repeated post changes nothing
    assert await _domains(router_db) == [("beta.com", "beta")]
    with pytest.raises(orgs.OrgRefused):  # nothing is claimed for a deleted org
        await identity.domain_claim(FIRST, p, "acme", "acme.com")
    await identity.domain_claim(FIRST, p, "beta", "acme.com")
