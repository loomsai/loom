"""Provisioning follows each person's verified account and the complete ancestry."""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import (
    authz,
    grant_claims,
    login,
    machines,
    org_scim_tokens,
    pg_machines,
    pg_scim,
    pg_service_accounts,
    pg_sso_links,
    revocation,
    scim,
    scim_people,
)
from server.core import cell, ch, mode_steps, pg
from server.core.paths import REPO_ROOT
from server.settings import settings

_DEACTIVATED = scim.deactivated


@dataclass
class People:
    accounts: list[tuple[str, str, str, bool]] = field(default_factory=list)
    users: dict[str, dict[str, Any]] = field(default_factory=dict)
    services: dict[str, dict[str, Any]] = field(default_factory=dict)
    bots: dict[str, bool] = field(default_factory=dict)
    tokens: set[str] = field(default_factory=set)  # the orgs that hold a live SCIM token
    # (org, owner) -> the second of the newest live link of that owner's password accounts
    linked_at: dict[tuple[str, str], int] = field(default_factory=dict)
    reads: list[dict[str, Any]] = field(default_factory=list)
    heads: list[str] = field(default_factory=list)  # the Postgres statements `fetch` took
    unavailable: bool = False
    on_read: Callable[[], None] | None = None

    def provision(self, email: str, *, org: str = "", active=True, deleted=False, work=()):
        """A SCIM user of the cell, or with `org` one of that org's own."""
        email = scim.normalized(email)
        self.users[scim.user_id(email, org)] = {
            "id": scim.user_id(email, org),
            "org": org,
            "email": email,
            "active": active,
            "deleted": deleted,
            "work_addresses": set(work),
        }

    def held(self, p: dict[str, Any]) -> list[dict[str, Any]]:
        """The cell's users among the `ids` of a read and, where it names an org, that
        org's own among its `org_ids`."""
        wanted = [("", uid) for uid in p["ids"]]
        wanted += [(p["org"], uid) for uid in p.get("org_ids", ())]
        rows = [(org, self.users.get(uid)) for org, uid in wanted]
        return [row for org, row in rows if row and row.get("org", "") == org]

    async def query_all(self, sql, params=None):
        p = params or {}
        self.reads.append(p)
        if self.on_read is not None:
            self.on_read()
        if self.unavailable:
            raise ConnectionError("identity store unavailable")
        if "loom.namespaces" in sql and "SELECT DISTINCT" in sql:
            owners = {
                owner.lower()
                for org, owner, email, verified in self.accounts
                if org == p["org"]
                and (
                    # The owners of the org that hold one of the addresses verified.
                    (email.lower() in p["addresses"] and verified)
                    if "addresses" in p
                    else (owner.lower() == p["sub"] or (email.lower() == p["sub"] and verified))
                )
            }
            return [
                {
                    "owner": o if len(o.encode()) <= p["bytes"] else "",
                    "oversized": len(o.encode()) > p["bytes"],
                }
                for o in sorted(owners)[:2]
            ]
        if "loom.scim_users" in sql and "missing" not in p:
            return self.held(p)
        raise AssertionError(sql)

    async def query_one(self, sql, params=None):
        p = params or {}
        self.reads.append(p)
        if self.on_read is not None:
            self.on_read()
        if self.unavailable:
            raise ConnectionError("identity store unavailable")
        if "AS newer" in sql:  # before the accounts arm: this statement names both tables
            linked = self.linked_at.get((p["org"], p["owner"]))
            newer = linked is not None and linked + p["margin"] > p["issued"]
            return {"newer": 1} if newer else None
        if "loom.namespaces" in sql:
            accounts = [
                (email.lower(), verified)
                for org, owner, email, verified in self.accounts
                if org == p["org"] and owner.lower() == p["owner"]
            ]
            size = sum(len(email.encode()) for email, _ in accounts)
            return {
                "account_count": len(accounts),
                "account_bytes": size,
                "accounts": accounts if len(accounts) <= p["items"] and size <= p["bytes"] else [],
            }
        if "loom.machine_identities" in sql:
            return {"active": self.bots[p["name"]]} if p["name"] in self.bots else None
        if "loom.service_accounts" in sql:
            row = self.services.get(p["sub"])
            if row is None:
                return None
            above = row.get("lineage", [])
            creator = row.get("created_by", "")
            size = sum(len(s.encode()) for s in above) + len(creator.encode())
            return {
                "lineage_count": len(above),
                "subject_bytes": size,
                "inherit_creator_grants": row.get("inherit_creator_grants", False),
                "kind": "personal",
                "revoked_at": row.get("revoked_at"),
                "expires_at": row.get("expires_at"),
                "bounded_creator": creator if len(creator.encode()) <= p["bytes"] else "",
                "bounded_lineage": above if len(above) <= p["items"] and size <= p["bytes"] else [],
            }
        if "loom.scim_users" in sql and "missing" in p:
            qualified = set()
            for row in self.held(p):
                if row["active"] and not row["deleted"] and row["email"] in p["witnesses"]:
                    qualified.update(row["work_addresses"] & set(p["missing"]))
            return {"qualified": sorted(qualified)}
        if "loom.scim_users" in sql:
            rows = [self.users.get(uid) for uid in p["ids"]]
            return {"x": 1} if any(row and not row["active"] for row in rows) else None
        raise AssertionError(sql)

    async def fetch(self, sql, *args):
        """The decision's statements on the Postgres heads (`pg.fetch`), answered from the
        same rows and recorded in `reads` under the names the ClickHouse statements bind; a
        read of an org's own users records that org and their ids too. The orgs that hold a
        live SCIM token are answered from `tokens`."""
        self.heads.append(sql)
        if sql == org_scim_tokens._LIVE_ORGS:
            if self.unavailable:
                raise ConnectionError("identity store unavailable")
            return [{"org": org} for org in sorted(self.tokens)]
        if sql in (scim_people._PG_OWNER, scim_people._PG_HOLDER):
            named = "sub" if sql == scim_people._PG_OWNER else "addresses"
            return await self.query_all(sql, {"org": args[0], named: args[1], "bytes": args[2]})
        if sql == scim_people._PG_CONTACTS:
            org, owner, items, size = args
            row = await self.query_one(
                sql, {"org": org, "owner": owner, "items": items, "bytes": size}
            )
            # Past a bound, and with no row, the head's arrays are NULL.
            return [
                {
                    "account_count": row["account_count"],
                    "account_bytes": row["account_bytes"],
                    "emails": [email for email, _ in row["accounts"]] or None,
                    "verified": [verified for _, verified in row["accounts"]] or None,
                }
            ]
        if sql == pg_sso_links._LINKED_SINCE:
            names = ("org", "owner", "issued", "margin")
            row = await self.query_one(sql, dict(zip(names, args, strict=True)))
            return [row] if row else []
        if "unnest(work_addresses)" in sql:
            if pg_scim._BOTH in sql:  # the cell's users and the org's own
                ids, org, org_ids, witnesses, missing, _ = args
                users = {"ids": ids, "org": org, "org_ids": org_ids}
            else:
                _, ids, witnesses, missing, _ = args
                users = {"ids": ids}
            names = {"witnesses": witnesses, "missing": missing}
            texts = {name: [pg.unescape_text(v) for v in held] for name, held in names.items()}
            row = await self.query_one(sql, {**users, **texts})
            return [{"a": pg.escape_text(address)} for address in row["qualified"]]
        if "FROM loom.scim_users" in sql:
            if pg_scim._BOTH in sql:  # the cell's users and the org's own
                ids, org, org_ids, _ = args
                return await self.query_all(sql, {"ids": ids, "org": org, "org_ids": org_ids})
            return await self.query_all(sql, {"ids": args[1]})
        if "FROM loom.machine_identities" in sql:
            row = await self.query_one(sql, {"name": args[0]})
            return [row] if row else []
        if "FROM loom.service_accounts" in sql:
            org, subject, items, size = args
            row = await self.query_one(
                sql, {"org": org, "sub": subject, "items": items, "bytes": size}
            )
            if row is None:
                return []
            row["created_by"] = row.pop("bounded_creator")
            row["lineage"] = row.pop("bounded_lineage")
            return [row]
        raise AssertionError(sql)


@pytest.fixture
def people(monkeypatch):
    world = People()
    monkeypatch.setattr(settings, "cell", "first")
    monkeypatch.setattr(settings, "scim_token", "lsc_first_" + "a" * 64)
    monkeypatch.setattr(cell, "mode", lambda: "enforced")
    monkeypatch.setattr(cell, "deployment_id", lambda: "unit-deployment")
    monkeypatch.setattr(ch, "get_client", lambda: world)
    monkeypatch.setattr(scim, "get_client", lambda: world)
    monkeypatch.setattr(scim, "deactivated", _DEACTIVATED)
    monkeypatch.setattr(machines, "get_client", lambda: world)
    authz._ENDED.clear()
    return world


class _OtherStore:
    """The store the authority does not read: a statement sent to it is recorded and
    fails, so a test under one authority sends the other none."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.sent: list[str] = []

    async def refuse(self, sql: str, *_a: Any, **_k: Any) -> Any:
        self.sent.append(sql)
        raise AssertionError(f"a {self.name} statement under the other authority: {sql}")

    query_all = query_one = refuse


@pytest.fixture(params=["clickhouse", "postgres"])
def arm(request: pytest.FixtureRequest, people: People, monkeypatch) -> Iterator[str]:
    """The authority a decision reads under, each in turn. Under ClickHouse `people`
    answers the ClickHouse statements; under Postgres it answers the heads' statements
    from the same rows, and the orgs that hold a live SCIM token are read from it anew.
    A statement sent to the other store fails the test."""
    org_scim_tokens._INDEX._reset_for_tests(None, read_age_s=None, due_in_s=0)
    if request.param == "postgres":
        other = _OtherStore("ClickHouse")
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        # The copies of the bots, the service accounts and the links have passed.
        passed = {pg_machines.STEP, pg_service_accounts.STEP, pg_sso_links.STEP}
        monkeypatch.setattr(mode_steps, "_passed", passed)
        monkeypatch.setattr(pg, "fetch", people.fetch)
        for module in (ch, scim, machines):
            monkeypatch.setattr(module, "get_client", lambda: other)
    else:
        other = _OtherStore("Postgres")
        monkeypatch.setattr(settings, "storage_authority", "clickhouse")
        monkeypatch.setattr(pg, "fetch", other.refuse)
    yield request.param
    org_scim_tokens._INDEX._reset_for_tests(None, read_age_s=None, due_in_s=0)
    assert other.sent == []


@pytest.mark.parametrize(
    "status,refused", [("active", False), ("missing", True), ("inactive", True), ("deleted", True)]
)
async def test_every_person_needs_a_live_own_id(people, status, refused):
    if status != "missing":
        people.provision(
            "alice@example.test", active=status != "inactive", deleted=status == "deleted"
        )
    assert await scim.refuses_subject("alice@example.test", org="acme") is refused


@pytest.mark.parametrize("verified,refused", [(False, True), (True, False)])
async def test_password_contact_cannot_supply_ownership(people, verified, refused):
    people.accounts.append(("acme", "outsider", "assigned@example.test", verified))
    people.provision("assigned@example.test")
    assert await scim.refuses_subject("outsider", org="acme") is refused


@pytest.mark.parametrize("subject", ["alice", "first@example.test"])
async def test_verified_spelling_checks_every_owned_account(people, subject):
    people.accounts.extend(
        [
            ("acme", "alice", "first@example.test", True),
            ("acme", "alice", "second@example.test", False),
        ]
    )
    people.provision("first@example.test")
    assert await scim.refuses_subject(subject, org="acme")


@pytest.mark.parametrize("subject", ["owner@example.test", "contact@example.test"])
@pytest.mark.parametrize("owner_state", ["missing", "inactive", "deleted", "work"])
async def test_email_canonical_owner_is_mandatory_and_an_alias_witness(
    people, subject, owner_state
):
    owner, contact = "owner@example.test", "contact@example.test"
    people.accounts.append(("acme", owner, contact, True))
    if owner_state == "work":
        people.provision(owner, work=(contact,))
    else:
        people.provision(contact)
        if owner_state != "missing":
            people.provision(
                owner, active=owner_state != "inactive", deleted=owner_state == "deleted"
            )
    assert await scim.refuses_subject(subject, org="acme") is (owner_state != "work")


async def test_tombstoned_own_id_cannot_borrow_a_work_alias(people):
    people.accounts.append(("acme", "alice", "primary@example.test", True))
    people.accounts.append(("acme", "alice", "alias@example.test", True))
    people.provision("primary@example.test", work=("alias@example.test",))
    people.provision("alias@example.test", deleted=True)
    assert await scim.refuses_subject("alice", org="acme")


async def test_unrelated_primary_cannot_lend_its_work_alias(people):
    people.provision("unrelated@example.test", work=("alice@example.test",))
    assert await scim.refuses_subject("alice@example.test", org="acme")


async def test_ambiguous_owners_refuse(people):
    people.accounts.extend(
        [
            ("acme", "alice", "shared@example.test", True),
            ("acme", "bob", "shared@example.test", True),
        ]
    )
    people.provision("shared@example.test")
    assert await scim.refuses_subject("shared@example.test", org="acme")


@pytest.mark.parametrize("org", ["other", "*", ""])
async def test_account_ownership_never_crosses_orgs(people, org):
    people.accounts.append(("acme", "alice", "alice@example.test", True))
    people.provision("alice@example.test")
    assert await scim.refuses_subject("alice", org=org)


@pytest.mark.parametrize(
    "also", [("missing@example.test",), ("alice@example.test", "missing@example.test")]
)
async def test_every_additional_root_qualifies_independently(people, also):
    people.provision("alice@example.test")
    assert await scim.refuses_subject("alice@example.test", org="acme", also=also)


async def test_primary_verified_email_does_not_provision_another_root(people):
    people.provision("alice@example.test")
    assert await scim.refuses_subject(
        "alice", org="acme", verified_email="alice@example.test", also=("outsider",)
    )


async def test_service_account_cannot_lend_a_verified_email_to_its_creator(people):
    people.provision("assigned@example.test")
    people.services["sa:personal:one"] = {"created_by": "outsider", "lineage": []}
    assert await scim.refuses_subject(
        "sa:personal:one", org="acme", verified_email="assigned@example.test"
    )


@pytest.mark.parametrize("inherits", [False, True])
async def test_every_personal_service_account_ancestor_qualifies(people, inherits):
    people.provision("alice@example.test")
    people.services["sa:personal:one"] = {
        "created_by": "alice@example.test",
        "lineage": ["missing@example.test"],
        "inherit_creator_grants": inherits,
    }
    assert await scim.refuses_subject("sa:personal:one", org="acme")


async def test_shared_ancestor_is_not_a_cycle(people):
    people.provision("alice@example.test")
    people.services["sa:personal:one"] = {"created_by": "alice@example.test", "lineage": []}
    people.services["sa:personal:two"] = {"created_by": "alice@example.test", "lineage": []}
    assert not await scim.refuses_subject("sa:personal:one", org="acme", also=("sa:personal:two",))


async def test_a_cycle_in_a_later_root_refuses(people):
    people.provision("alice@example.test")
    people.services["sa:personal:one"] = {"created_by": "sa:personal:two", "lineage": []}
    people.services["sa:personal:two"] = {"created_by": "sa:personal:one", "lineage": []}
    assert await scim.refuses_subject("alice@example.test", org="acme", also=("sa:personal:one",))


@pytest.mark.parametrize("extra", [1023, 1024])
async def test_repeated_roots_count_before_deduplication(people, extra):
    people.provision("alice@example.test")
    assert await scim.refuses_subject(
        "alice@example.test", org="acme", also=("alice@example.test",) * extra
    ) is (extra == 1024)
    if extra == 1024:
        assert not people.reads


async def test_root_bytes_refuse_before_reads(people):
    assert await scim.refuses_subject("x" * 65537, org="acme")
    assert not people.reads


async def test_a_larger_graph_cannot_reuse_a_single_root_permit(people):
    people.provision("alice@example.test")
    people.provision("bob@example.test")
    assert not await scim.refuses_subject("alice@example.test", org="acme")
    people.provision("alice@example.test", active=False)
    assert await scim.refuses_subject("alice@example.test", org="acme", also=("bob@example.test",))


@pytest.mark.parametrize("stored_first", [False, True])
async def test_memo_includes_the_verified_session_email(people, stored_first):
    people.provision("alice@example.test")
    emails = ["missing@example.test", ""] if stored_first else ["", "missing@example.test"]
    answers = [
        await scim.refuses_subject("alice@example.test", org="acme", verified_email=email)
        for email in emails
    ]
    assert answers == [bool(email) for email in emails]


async def test_extra_root_order_has_one_complete_memo_identity(people):
    for email in ("alice@example.test", "bob@example.test", "carol@example.test"):
        people.provision(email)
    assert not await scim.refuses_subject(
        "alice@example.test", org="acme", also=("bob@example.test", "carol@example.test")
    )
    people.unavailable = True
    assert not await scim.refuses_subject(
        "alice@example.test", org="acme", also=("carol@example.test", "bob@example.test")
    )


async def test_outage_is_retryable_and_never_cached(people):
    people.unavailable = True
    with pytest.raises(login.SignInUnavailable):
        await scim.refuses_subject("alice@example.test", org="acme")
    people.unavailable = False
    people.provision("alice@example.test")
    assert not await scim.refuses_subject("alice@example.test", org="acme")


@pytest.mark.parametrize("raw", ["", " ", " , ", ",,,"])
async def test_empty_parsed_token_policy_keeps_retained_deactivations(people, monkeypatch, raw):
    monkeypatch.setattr(settings, "scim_token", raw)
    assert not scim.requires_provisioning()
    people.provision("disabled@example.test", active=False)
    assert not await scim.refuses_subject("missing@example.test", org="acme")
    assert await scim.refuses_subject("disabled@example.test", org="acme")


@pytest.mark.parametrize("scim_on", [False, True])
async def test_standalone_keeps_existing_deactivation_behavior(people, monkeypatch, scim_on):
    monkeypatch.setattr(settings, "cell", "")
    if not scim_on:
        monkeypatch.setattr(settings, "scim_token", "")
    people.provision("disabled@example.test", active=False)
    assert not await scim.refuses_subject("missing@example.test", org="acme")
    assert await scim.refuses_subject("disabled@example.test", org="acme")


async def test_account_row_overflow_never_checks_a_prefix(people):
    people.accounts.extend(("acme", "alice", "alice@example.test", True) for _ in range(1025))
    people.provision("alice@example.test")
    assert await scim.refuses_subject("alice", org="acme")


async def test_one_oversized_stored_contact_refuses(people):
    people.accounts.append(("acme", "alice", "x" * 65537 + "@example.test", True))
    assert await scim.refuses_subject("alice", org="acme")


async def test_disjoint_graphs_share_the_subject_budget(people):
    roots = []
    for graph in range(65):
        email = f"p{graph}@example.test"
        people.provision(email)
        names = [f"sa:personal:{graph}-{node}" for node in range(16)]
        roots.append(names[0])
        for current, parent in zip(names, [*names[1:], email], strict=True):
            people.services[current] = {"created_by": parent, "lineage": []}
    assert await scim.refuses_subject(roots[0], org="acme", also=tuple(roots[1:]))


async def test_repeated_edges_count_as_work_even_when_the_person_is_shared(people):
    people.provision("alice@example.test")
    people.services["sa:personal:one"] = {
        "created_by": "alice@example.test",
        "lineage": ["alice@example.test"] * 1024,
    }
    assert await scim.refuses_subject("sa:personal:one", org="acme")


async def test_security_does_not_reuse_grant_inheritance_metadata(people, monkeypatch):

    from server.auth import service_accounts

    people.provision("alice@example.test")
    people.services["sa:personal:one"] = {"created_by": "missing@example.test", "lineage": []}
    service_accounts._creators.put(
        ("acme", "sa:personal:one"), service_accounts.SACreator("alice@example.test", True)
    )
    assert await scim.refuses_subject("sa:personal:one", org="acme")


@pytest.mark.parametrize("delta,refused", [(-1, True), (0, True), (1, False)])
async def test_fresh_service_account_expiry_uses_the_clock(people, monkeypatch, delta, refused):
    from types import SimpleNamespace

    from server.auth import scim_people

    people.provision("alice@example.test")
    people.services["sa:personal:one"] = {
        "created_by": "alice@example.test",
        "lineage": [],
        "expires_at": datetime.fromtimestamp(1000 + delta, UTC),
    }
    monkeypatch.setattr(
        scim_people, "time", SimpleNamespace(monotonic=lambda: 0.0, time=lambda: 1000.0)
    )
    assert await scim.refuses_subject("sa:personal:one", org="acme") is refused


@pytest.mark.parametrize("configured", [0, -1, float("inf"), float("nan"), 60])
async def test_one_finite_deadline_covers_every_root(people, monkeypatch, configured):
    from server.auth import scim_people
    from tests.unit.clock_fake import ManualClock

    clock = ManualClock()
    monkeypatch.setattr(settings, "ch_timeout_read_s", configured)
    monkeypatch.setattr(scim_people, "_now", clock.monotonic)
    people.on_read = lambda: clock.advance(10)
    people.provision("alice@example.test")
    people.provision("bob@example.test")
    with pytest.raises(login.SignInUnavailable):
        await scim.refuses_subject("alice@example.test", org="acme", also=("bob@example.test",))
    assert len(people.reads) == 3
    assert clock.t == 30


async def test_a_smaller_positive_read_budget_wins(people, monkeypatch):
    from server.auth import scim_people
    from tests.unit.clock_fake import ManualClock

    clock = ManualClock()
    monkeypatch.setattr(settings, "ch_timeout_read_s", 0.25)
    monkeypatch.setattr(scim_people, "_now", clock.monotonic)
    people.on_read = lambda: clock.advance(0.25)
    people.provision("alice@example.test")
    with pytest.raises(login.SignInUnavailable):
        await scim.refuses_subject("alice@example.test", org="acme")
    assert len(people.reads) == 1


async def test_identity_invalidation_clears_a_complete_graph_answer(people):
    people.provision("alice@example.test")
    assert not await scim.refuses_subject("alice@example.test", org="acme")
    people.provision("alice@example.test", active=False)
    authz.forget_ended("identity", "alice")
    assert await scim.refuses_subject("alice@example.test", org="acme")


async def test_local_invalidation_prevents_overtaken_memo_population(people):
    people.provision("alice@example.test")
    people.on_read = lambda: authz.forget_ended("identity", "alice")
    assert not await scim.refuses_subject("alice@example.test", org="acme")
    people.on_read = None
    people.provision("alice@example.test", active=False)
    assert await scim.refuses_subject("alice@example.test", org="acme")


async def test_an_orgs_identity_write_leaves_other_orgs_decisions_cached(people):
    people.provision("alice@example.test")
    for org in ("org-a", "org-b"):
        assert not await scim.refuses_subject("alice@example.test", org=org)
    reads = len(people.reads)
    with authz.identity_write("org-a"):
        pass
    assert not await scim.refuses_subject("alice@example.test", org="org-b")
    assert len(people.reads) == reads  # org-b's decision still answers
    assert not await scim.refuses_subject("alice@example.test", org="org-a")
    assert len(people.reads) > reads  # org-a's was dropped and read again


async def test_an_orgs_identity_write_drops_only_its_own_reads_in_flight(people):
    """A read of org-b's decision that an org-a write overtakes is kept; org-a's is not."""
    people.provision("alice@example.test")
    people.on_read = lambda: authz._forget_orgs(("org-a",))
    assert not await scim.refuses_subject("alice@example.test", org="org-b")
    assert not await scim.refuses_subject("alice@example.test", org="org-a")
    people.on_read = None
    keys = {k[3] for k in _decision_keys()}
    assert keys == {"org-b"}


async def test_an_identity_write_naming_no_org_drops_every_orgs_decisions(people):
    people.provision("alice@example.test")
    for org in ("org-a", "org-b"):
        assert not await scim.refuses_subject("alice@example.test", org=org)
    with authz.identity_write():
        assert _decision_keys() == []


@pytest.mark.parametrize("kind,key", [("scim", "alice@example.test"), ("bot", "ci")])
async def test_a_scim_or_bot_write_drops_every_orgs_decisions(people, kind, key):
    """A deactivated email or a disabled bot can refuse a person in any org."""
    people.provision("alice@example.test")
    for org in ("org-a", "org-b"):
        assert not await scim.refuses_subject("alice@example.test", org=org)
    authz.forget_ended(kind, key)
    assert _decision_keys() == []


async def test_an_sso_link_across_two_orgs_drops_both_and_leaves_a_third(people, monkeypatch):
    """A link verifies an email in every org it names, so each of their decisions goes."""
    import contextlib

    from server.auth import sso_links
    from server.core import grant_cache

    people.provision("alice@example.test")
    for org in ("org-a", "org-b", "org-c"):
        assert not await scim.refuses_subject("alice@example.test", org=org)
    seen: list[set[str]] = []

    class _Links:
        async def query_one(self, *_a, **_k) -> dict:
            return {"v": 1}

        async def insert(self, *_a, **_k) -> None:
            seen.append({str(k[3]) for k in _decision_keys()})

    @contextlib.asynccontextmanager
    async def _announced(*_a, **_k):
        yield

    monkeypatch.setattr(grant_cache, "announced", _announced)
    accounts = [("org-a", "ns"), ("org-b", "ns")]
    await sso_links._write("alice@example.test", accounts, "admin", linked=1, ch=_Links())
    assert seen == [{"org-c"}]


def _decision_keys() -> list[tuple]:
    return [k for k in authz._ENDED._items if k[0] == "scim_people"]


async def test_standalone_read_failure_retains_the_sign_in_exception(people, monkeypatch):
    monkeypatch.setattr(settings, "cell", "")
    people.unavailable = True
    with pytest.raises(login.SignInUnavailable):
        await scim.refuses_subject("alice@example.test", org="acme")


@pytest.mark.parametrize("answer", ["refused", "provisioned", "another person's", "unreadable"])
async def test_an_admin_route_reads_the_scim_decision_in_the_org_it_acts_in(
    people, arm, monkeypatch, answer
):
    """A platform admin whose subject is not an email, unlinking in another org, passes the
    real SCIM decision there only through an account of that org that holds, verified, the
    address their own account holds verified, with every address of both provisioned. An
    account there that holds the address unverified, or one of the same name with another
    person's address, gets a 403 before the cell is checked or anything is unlinked, and
    an unreadable decision is a retryable 503."""
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from server.auth import tenancy
    from server.core.errors import BackendUnavailableError
    from server.identity.app import account_admin
    from server.identity.app import admin_account_routes as routes
    from server.operations.base import Role
    from tests.unit.principals import principal

    theirs = "sam@example.test" if answer == "another person's" else "ops@example.test"
    people.accounts.append(("acme", "ops", "ops@example.test", True))
    people.accounts.append(("beta", "ops", theirs, answer != "refused"))
    people.provision("ops@example.test")
    people.provision(theirs)
    people.unavailable = answer == "unreadable"
    held = AsyncMock()
    monkeypatch.setattr(tenancy, "ensure_held", held)
    unlinked = AsyncMock(return_value=[])
    monkeypatch.setattr(account_admin, "unlink", unlinked)
    admin = principal(
        Role.PLATFORM_ADMIN, org="acme", subject="ops", service_account=False, issued_at=_ISSUED
    )
    call = routes.sso_unlink(routes.EmailInput(email="lee@example.test", org="beta"), admin)
    if answer == "provisioned":
        assert await call == {"unlinked": []}
    elif answer in ("refused", "another person's"):
        with pytest.raises(HTTPException) as e:
            await call
        assert e.value.status_code == 403
        assert "the subject this token acts for is refused there" in e.value.detail["message"]
    else:
        with pytest.raises(BackendUnavailableError, match="SCIM provisioning cannot be checked"):
            await call
    assert held.await_count == unlinked.await_count == int(answer == "provisioned")


# ---- a token's names in an org other than its own ----------------------------------

_PAT = "pat@corp.test"
_SECOND = "second@corp.test"
_LINKED = 1_700_000_000  # the second of a link
_ISSUED = _LINKED + 3600  # an issue time past it


def _person(subject: str = "pat", org: str = "acme", **fields: Any) -> Any:
    """A person's own token of `org`, issued at `_ISSUED`, with no creator, parent or
    bearer behind it but the ones `fields` names."""
    from server.operations.base import Role
    from tests.unit.principals import principal

    fields.setdefault("issued_at", _ISSUED)
    return principal(
        Role.PLATFORM_ADMIN,
        org=org,
        namespaces=("*",),
        subject=subject,
        service_account=subject.startswith("sa:"),
        **fields,
    )


async def test_an_account_that_shares_only_the_name_admits_no_one(people, arm):
    """`globex` holds the name `q` for one person and `acme` for another. A token of
    `acme/q` is its own person's in `acme`; `globex` refuses it, whichever of the two
    is provisioned."""
    people.accounts.append(("acme", "q", _PAT, True))
    people.accounts.append(("globex", "q", "quinn@corp.test", True))
    people.provision(_PAT)
    people.provision("quinn@corp.test")
    token = _person("q")
    assert not await scim.refuses_auth(token)
    assert not await scim.refuses_auth(token, org="acme")
    assert await scim.refuses_auth(token, org="globex")
    # The token's person deactivated, the other account's active: neither org admits it.
    people.provision(_PAT, active=False)
    authz.forget_ended("scim", _PAT)
    assert await scim.refuses_auth(token, org="globex")
    assert await scim.refuses_auth(token, org="acme")


async def test_a_kept_decision_answers_only_for_its_tokens_org(people, arm):
    """`globex` admits its own `q`; that kept decision does not answer for `acme/q`."""
    people.accounts.append(("acme", "q", _PAT, True))
    people.accounts.append(("globex", "q", "quinn@corp.test", True))
    people.provision(_PAT)
    people.provision("quinn@corp.test")
    assert not await scim.refuses_auth(_person("q", org="globex"))
    assert await scim.refuses_auth(_person("q"), org="globex")


@pytest.mark.parametrize(
    "behind",
    [{"creator": "q"}, {"parent_subjects": ("q",)}, {"impersonated_by": "q"}],
    ids=["creator", "parent", "bearer"],
)
async def test_a_name_behind_a_token_is_decided_by_its_account_in_another_org(people, arm, behind):
    """The names behind a token are names of its org too. `globex` admits `acme/pat`
    through their shared address and holds the name `q` for another person than `acme`
    does, so it refuses a token of `pat` with `acme/q` behind it."""
    people.accounts.append(("acme", "pat", _PAT, True))
    people.accounts.append(("globex", "pat", _PAT, True))
    people.accounts.append(("acme", "q", "quentin@corp.test", True))
    people.accounts.append(("globex", "q", "quinn@corp.test", True))
    for address in (_PAT, "quentin@corp.test", "quinn@corp.test"):
        people.provision(address)
    assert not await scim.refuses_auth(_person(), org="globex")
    token = _person(**behind)
    assert not await scim.refuses_auth(token, org="acme")
    assert await scim.refuses_auth(token, org="globex")


# id -> (accounts beside acme/pat, provisioned beside the person, deactivated, refused)
_TIES: dict[
    str, tuple[list[tuple[str, str, str, bool]], tuple[str, ...], tuple[str, ...], bool]
] = {
    "one address, one name": ([("globex", "pat", _PAT, True)], (), (), False),
    "one address, two names": ([("globex", "patricia", _PAT, True)], (), (), False),
    "one name, two addresses": (
        [("globex", "pat", "pat@home.test", True)],
        ("pat@home.test",),
        (),
        True,
    ),
    "the address unverified there": ([("globex", "pat", _PAT, False)], (), (), True),
    "their second address not provisioned": (
        [("globex", "pat", _PAT, True), ("globex", "pat", "more@corp.test", True)],
        (),
        (),
        True,
    ),
    "the person's second address not provisioned": (
        [("acme", "pat", "more@corp.test", False), ("globex", "pat", _PAT, True)],
        (),
        (),
        True,
    ),
    "two owners there": (
        [("globex", "pat", _PAT, True), ("globex", "lee", _PAT, True)],
        (),
        (),
        True,
    ),
    "an address-named owner not provisioned": (
        [("globex", "old@corp.test", _PAT, True)],
        (),
        (),
        True,
    ),
    "an address-named owner deactivated": (
        [("globex", "old@corp.test", _PAT, True)],
        (),
        ("old@corp.test",),
        True,
    ),
    "an address-named owner provisioned": (
        [("globex", "old@corp.test", _PAT, True)],
        ("old@corp.test",),
        (),
        False,
    ),
    "an owner there longer than the byte budget": (
        [("globex", "p" * 65537, _PAT, True)],
        (),
        (),
        True,
    ),
}


@pytest.mark.parametrize("tie", _TIES, ids=list(_TIES))
async def test_another_org_admits_a_person_through_the_account_that_holds_their_address(
    people, arm, tie
):
    """`acme/pat` holds one verified, provisioned address. `globex` admits the token
    through one owner of its own that holds that address verified, under any name, and
    only while every address of both owners is provisioned; an owner there that is
    itself an address is one of those addresses."""
    accounts, provisioned, deactivated, refused = _TIES[tie]
    people.accounts.append(("acme", "pat", _PAT, True))
    people.accounts.extend(accounts)
    for address in (_PAT, *provisioned):
        people.provision(address)
    for address in deactivated:
        people.provision(address, active=False)
    assert await scim.refuses_auth(_person(), org="globex") is refused


async def test_a_subject_that_is_an_address_is_decided_by_the_address_in_every_org(people, arm):
    """An address is the person in every org, with the account of the org asked that
    holds it. `acme` and `globex` hold none and admit the provisioned address; `initech`
    holds it verified for an owner whose second address is not provisioned and refuses."""
    people.accounts.append(("globex", "q", "quinn@corp.test", True))
    people.accounts.append(("initech", "patricia", _PAT, True))
    people.accounts.append(("initech", "patricia", "more@corp.test", True))
    people.provision(_PAT)
    token = _person(_PAT)
    assert not await scim.refuses_auth(token, org="acme")
    assert not await scim.refuses_auth(token, org="globex")
    assert await scim.refuses_auth(token, org="initech")


@pytest.mark.parametrize(("bot", "refused"), [(True, False), (False, True)])
async def test_a_bot_subject_is_decided_alike_in_every_org(people, arm, bot, refused):
    """A registered active bot is refused in no org; `sa:` naming no bot and no
    personal service account in every org."""
    if bot:
        people.bots["ci"] = True
    token = _person("sa:ci")
    assert await scim.refuses_auth(token, org="acme") is refused
    assert await scim.refuses_auth(token, org="globex") is refused


@pytest.mark.parametrize("org", ["*", ""])
async def test_a_token_of_no_one_org_is_decided_by_the_name_in_each_org(people, arm, org):
    people.accounts.append(("acme", "q", _PAT, True))
    people.accounts.append(("globex", "q", "quinn@corp.test", True))
    people.accounts.append(("acme", "pat", "pat@home.test", True))
    for address in (_PAT, "quinn@corp.test", "pat@home.test"):
        people.provision(address)
    shared = _person("q", org=org)
    assert not await scim.refuses_auth(shared, org="acme")
    assert not await scim.refuses_auth(shared, org="globex")
    alone = _person("pat", org=org)
    assert not await scim.refuses_auth(alone, org="acme")
    assert await scim.refuses_auth(alone, org="globex")


async def test_off_a_provisioning_cell_another_org_reads_no_account(people, arm, monkeypatch):
    monkeypatch.setattr(settings, "cell", "")
    people.accounts.append(("acme", "q", _PAT, True))
    assert not await scim.refuses_auth(_person("q"), org="globex")
    assert not people.reads


async def test_a_personal_service_account_is_read_in_the_tokens_org(people, arm):
    """Asked in another org, a personal service account's row is the token's org's, and
    its creator is decided as that org's name."""
    people.accounts.append(("acme", "pat", _PAT, True))
    people.accounts.append(("globex", "patricia", _PAT, True))
    people.provision(_PAT)
    people.services["sa:personal:one"] = {"created_by": "pat", "lineage": []}
    assert not await scim.refuses_subject(
        "sa:personal:one", org="globex", home="acme", issued_at=_ISSUED
    )
    rows = [p["org"] for p in people.reads if p.get("sub") == "sa:personal:one"]
    assert rows == ["acme"]


async def test_a_personal_service_account_asked_of_no_one_org_is_read_there(people, arm):
    """A decision asked of no one org names no token org: the row is read under the org
    asked, and its creator, a name with no account to hold it, is refused."""
    people.services["sa:personal:one"] = {"created_by": "pat", "lineage": []}
    assert await scim.refuses_subject("sa:personal:one", org="*", home="acme")
    rows = [p["org"] for p in people.reads if p.get("sub") == "sa:personal:one"]
    assert rows == ["*"]


async def test_an_identity_write_of_the_tokens_org_drops_another_orgs_decision(people, arm):
    """`globex` admitted `acme/pat` through their shared address. Once `acme` points the
    account at another address, `globex` holds no account of the person."""
    people.accounts.append(("acme", "pat", _PAT, True))
    people.accounts.append(("globex", "pat", _PAT, True))
    people.provision(_PAT)
    people.provision("new@corp.test")
    token = _person()
    assert not await scim.refuses_auth(token, org="globex")
    with authz.identity_write("acme"):
        people.accounts[0] = ("acme", "pat", "new@corp.test", True)
    assert await scim.refuses_auth(token, org="globex")


@pytest.mark.parametrize("written", ["acme", "globex"], ids=["the token's org", "the org asked"])
async def test_an_identity_write_of_either_org_overtakes_another_orgs_read(people, arm, written):
    """A decision of `globex` for a token of `acme`, read while either org is written, is
    not kept: the next check reads again."""
    people.accounts.append(("acme", "pat", _PAT, True))
    people.accounts.append(("globex", "pat", _PAT, True))
    people.provision(_PAT)
    people.on_read = lambda: authz._forget_orgs((written,))
    assert not await scim.refuses_auth(_person(), org="globex")
    people.on_read = None
    assert _decision_keys() == []
    people.provision(_PAT, active=False)
    assert await scim.refuses_auth(_person(), org="globex")


@pytest.mark.parametrize("failing", range(1, 7))
async def test_a_decision_in_another_org_with_a_statement_unread_admits_no_one(
    people, arm, failing
):
    """Whichever of its six statements cannot be read, the decision answers that
    sign-in is unavailable, reads no further and is not kept."""
    people.accounts.append(("acme", "pat", _PAT, True))
    people.accounts.append(("globex", "pat", _PAT, True))
    people.provision(_PAT)

    def fail() -> None:
        if len(people.reads) == failing:
            raise ConnectionError("identity store unavailable")

    people.on_read = fail
    with pytest.raises(login.SignInUnavailable):
        await scim.refuses_auth(_person(), org="globex")
    assert len(people.reads) == failing
    assert _decision_keys() == []


async def test_an_identity_write_of_the_empty_org_overtakes_a_read_asked_of_it(people, arm):
    """The empty org is counted as any other: its decision read while it is written is
    not kept."""
    people.provision("alice@example.test")
    people.on_read = lambda: authz._forget_orgs(("",))
    assert not await scim.refuses_subject("alice@example.test", org="")
    people.on_read = None
    assert _decision_keys() == []


async def test_an_identity_write_of_the_empty_org_leaves_another_orgs_own_decision(people, arm):
    """A decision in the token's own org names that org alone, so a write of the empty
    org does not drop it."""
    people.provision("alice@example.test")
    assert not await scim.refuses_subject("alice@example.test", org="org-a")
    with authz.identity_write(""):
        pass
    assert {k[3] for k in _decision_keys()} == {"org-a"}


@pytest.mark.parametrize(
    ("theirs", "linked", "refused", "statements"),
    [(_PAT, None, False, 6), ("q@corp.test", None, True, 3), (_PAT, _ISSUED, True, 4)],
    ids=["admitted", "no owner holds the address", "issued before the link"],
)
async def test_a_decision_in_another_org_reads_a_bounded_number_of_statements(
    people, arm, theirs, linked, refused, statements
):
    """Cold, an admission reads the person's account (two statements), the owner that
    holds their address, the newest link of the person's password accounts, that owner's
    accounts and the provisioned users: six. A refusal for want of such an owner stops
    after the third, and a refusal by the link time after the fourth. A repeat reads
    nothing."""
    people.accounts.append(("acme", "pat", _PAT, True))
    people.accounts.append(("globex", "pat", theirs, True))
    people.provision(_PAT)
    people.provision(theirs)
    if linked is not None:
        people.linked_at[("acme", "pat")] = linked
    token = _person()
    assert await scim.refuses_auth(token, org="globex") is refused
    assert len(people.reads) == statements
    for _ in range(3):
        assert await scim.refuses_auth(token, org="globex") is refused
    assert len(people.reads) == statements


async def test_each_account_read_of_another_orgs_decision_names_the_org_it_reads(people, arm):
    """The person's account and the newest link of their password accounts are read in
    the token's org, the owner that holds their address and that owner's accounts in the
    org asked. Under the Postgres authority the five reads are the statements on the
    registry's and the links' heads, and ClickHouse is sent none."""
    people.accounts.append(("acme", "pat", _PAT, True))
    people.accounts.append(("globex", "patricia", _PAT, True))
    people.provision(_PAT)
    assert not await scim.refuses_auth(_person(), org="globex")
    asked = [(p["org"], p.get("sub") or p.get("owner") or p["addresses"]) for p in people.reads[:5]]
    assert asked == [
        ("acme", "pat"),
        ("acme", "pat"),
        ("globex", [_PAT]),
        ("acme", "pat"),
        ("globex", "patricia"),
    ]
    # The owner read of the org asked is bounded by the bytes the person's account left.
    assert people.reads[2]["bytes"] == scim_people.MAX_BYTES - len("pat") - len(_PAT)
    assert people.reads[3]["issued"] == _ISSUED
    heads = [
        scim_people._PG_OWNER,
        scim_people._PG_CONTACTS,
        scim_people._PG_HOLDER,
        pg_sso_links._LINKED_SINCE,
        scim_people._PG_CONTACTS,
    ]
    assert people.heads[:5] == (heads if arm == "postgres" else [])


async def test_the_persons_addresses_past_the_parameter_bound_refuse_before_the_read(people, arm):
    """The verified addresses of the person's account are the parameters of the read of
    the org asked. Past the decision's parameter bound it refuses and sends no statement."""
    addresses = [f"{n:04d}-{'x' * 50}@corp.test" for n in range(1000)]
    people.accounts.extend(("acme", "pat", address, True) for address in addresses)
    people.accounts.append(("globex", "pat", addresses[0], True))
    assert await scim.refuses_auth(_person(), org="globex")
    assert [sorted(p) for p in people.reads] == [
        ["bytes", "org", "sub"],
        ["bytes", "items", "org", "owner"],
    ]


@pytest.mark.parametrize(
    ("rows", "length", "refused"),
    [(400, 0, False), (600, 0, True), (20, 800, False), (20, 1800, True)],
    ids=["items within", "items past", "bytes within", "bytes past"],
)
async def test_the_accounts_of_both_orgs_share_one_decisions_bounds(
    people, arm, rows, length, refused
):
    """The account rows and the address bytes of the person's own owner and of the owner
    in the org asked count against one decision's 1,024 items and 65,536 bytes: each
    owner alone is within them, and the two together refuse once they are past."""
    for org, name in (("acme", "pat"), ("globex", "patricia")):
        people.accounts.append((org, name, _PAT, True))
        for n in range(rows - 1):
            more = f"{org}-{n}-{'x' * length}@corp.test" if length else _PAT
            people.accounts.append((org, name, more, True))
            people.provision(more)
    people.provision(_PAT)
    assert await scim.refuses_auth(_person(), org="globex") is refused


# ---- the SCIM users of the org asked, for a token of another org -------------------

# An address beside the shared one, and the account that holds it.
_BESIDE = pytest.mark.parametrize(
    ("account", "address"),
    [(("acme", "pat"), "pat@home.test"), (("globex", "patricia"), "patricia@corp.test")],
    ids=["an address of the person's own account", "an address of the account there"],
)


def _tied(people: People, account: tuple[str, str], address: str) -> None:
    """`acme/pat` and `globex/patricia` hold one verified address, which the cell
    provisions, and `account` holds `address` too."""
    people.accounts.append(("acme", "pat", _PAT, True))
    people.accounts.append(("globex", "patricia", _PAT, True))
    people.accounts.append((*account, address, True))
    people.provision(_PAT)


@_BESIDE
@pytest.mark.parametrize("holds", [False, True], ids=["no live token", "a live token"])
async def test_an_inactive_user_of_the_org_asked_refuses_an_address_of_either_owner(
    people, arm, account, address, holds
):
    """Under the Postgres authority the org asked reads its own SCIM users for every
    address of both owners, and an inactive one refuses, whether or not the org holds a
    live SCIM token. With ClickHouse alone no org holds users of its own, and the cell's
    users decide."""
    _tied(people, account, address)
    people.provision(address)
    people.provision(address, org="globex", active=False)
    if holds:
        people.tokens.add("globex")
    assert await scim.refuses_auth(_person(), org="globex") is (arm == "postgres")


@_BESIDE
@pytest.mark.parametrize(
    "holder", ["", "acme", "globex"], ids=["no org", "the token's org", "the org asked"]
)
async def test_an_active_user_of_the_org_asked_provisions_only_while_it_holds_a_live_token(
    people, arm, account, address, holder
):
    """An address of either owner that the cell does not provision counts as provisioned
    by an active SCIM user of the org asked while that org holds a live SCIM token of its
    own. A live token of the token's org does not count for the org asked."""
    _tied(people, account, address)
    people.provision(address, org="globex")
    if holder:
        people.tokens.add(holder)
    admitted = arm == "postgres" and holder == "globex"
    assert await scim.refuses_auth(_person(), org="globex") is not admitted


@pytest.mark.parametrize("theirs", ["inactive", "active"])
async def test_the_users_of_the_tokens_org_are_not_read_for_another_org(people, arm, theirs):
    """A decision in another org reads the cell's users and that org's own, and names that
    org in both reads. A SCIM user of the token's org decides in the token's org alone:
    an inactive one refuses the person there and not in the org asked, and an active one
    whose work address is an address the cell does not provision admits there and not in
    the org asked. Both orgs hold a live SCIM token."""
    _tied(people, ("acme", "pat"), "pat@home.test")
    people.tokens.update({"acme", "globex"})
    if theirs == "inactive":
        people.provision("pat@home.test")
        people.provision(_PAT, org="acme", active=False)
    else:
        people.provision(_PAT, org="acme", work=("pat@home.test",))
    token = _person()
    assert await scim.refuses_auth(token, org="globex") is (theirs == "active")
    # The states read, and the work-address read of an address that is still missing.
    named = [p["org"] for p in people.reads if "org_ids" in p]
    assert named == ([] if arm == "clickhouse" else ["globex"] * (1 + (theirs == "active")))
    sent = {uid for p in people.reads for uid in (*p.get("ids", ()), *p.get("org_ids", ()))}
    assert scim.user_id(_PAT, "acme") not in sent
    # The same rows decide in the token's own org.
    assert await scim.refuses_auth(token) is ((theirs == "inactive") == (arm == "postgres"))


# ---- the issue time of a token and the newest link of its person's accounts ---------


def _shared_address(people: People) -> None:
    """`acme/pat` and an account of `globex` hold one verified, provisioned address."""
    people.accounts.append(("acme", "pat", _PAT, True))
    people.accounts.append(("globex", "pat", _PAT, True))
    people.provision(_PAT)


def _link_time_reads(people: People) -> list[dict[str, Any]]:
    return [p for p in people.reads if "margin" in p]


def _issued(origin: str, after: int) -> int:
    """An issue time `after` seconds from the link's second (`link`) or from the end of
    that link's margin (`margin`)."""
    return _LINKED + after + (scim_people.link_margin_seconds() if origin == "margin" else 0)


@pytest.mark.parametrize(
    ("origin", "after", "refused"),
    [
        ("link", -600, True),
        ("link", -1, True),
        ("link", 0, True),
        ("margin", -1, True),
        ("margin", 0, False),
        ("margin", 300, False),
    ],
)
async def test_another_org_admits_only_a_token_issued_after_the_persons_newest_link(
    people, arm, origin, after, refused
):
    """`globex` admits `acme/pat` through their shared address only on a token issued
    after the newest link of the person's password accounts in `acme`: whole seconds,
    from the end of the link's margin on (`link_margin_seconds`). `acme` admits every
    one of them. The link time is read from the store the authority keeps the links in."""
    _shared_address(people)
    people.linked_at[("acme", "pat")] = _LINKED
    issued = _issued(origin, after)
    token = _person(issued_at=issued)
    assert not await scim.refuses_auth(token, org="acme")
    assert await scim.refuses_auth(token, org="globex") is refused
    (read,) = _link_time_reads(people)
    # The read names the owner in the token's org and no address: every link counts.
    assert read == {
        "org": "acme",
        "owner": "pat",
        "issued": issued,
        "margin": scim_people.link_margin_seconds(),
    }
    assert (pg_sso_links._LINKED_SINCE in people.heads) is (arm == "postgres")


@pytest.mark.parametrize(
    ("ttl", "read_timeout", "kept"),
    [(10.0, 30.0, 30), (45.0, 30.0, 45), (10.0, 2.5, 10), (0.5, 2.5, 3), (-1.0, 0.0, 30)],
    ids=["defaults", "a longer memo", "a shorter read", "both short", "no memo, no read limit"],
)
def test_the_margin_of_a_link_covers_a_decision_another_process_still_answers(
    monkeypatch, ttl, read_timeout, kept
):
    """The margin is the second of the whole-second compare, the clock skew of a cutoff,
    the bound within which a link's write lands (the change of an account claim, 20
    seconds, and a statement sent as it is cut off, 10) and the longer of the two lives
    a decision read before then has on a process that did not write the link: the
    memo's (`grant_cache_ttl_seconds`) and a read in flight's (the decision's deadline,
    30 seconds or a shorter positive `ch_timeout_read_s`), rounded up to a whole
    second. At the defaults it is 66 seconds."""
    assert (settings.grant_cache_ttl_seconds, settings.ch_timeout_read_s) == (10.0, 30.0)
    assert scim_people.link_margin_seconds() == 66
    assert grant_claims.LANDS_WITHIN_S == grant_claims.CHANGE_S + grant_claims._STATEMENT_S == 30
    monkeypatch.setattr(settings, "grant_cache_ttl_seconds", ttl)
    monkeypatch.setattr(settings, "ch_timeout_read_s", read_timeout)
    assert scim_people.link_margin_seconds() == 1 + revocation.CLOCK_SKEW_S + 30 + kept


def _calls(node: ast.AST, called: str, **keyword: int) -> list[ast.Call]:
    """The calls of `called` (a name or an attribute) under `node`, with the keyword
    `keyword` when one is given."""
    found = []
    for call in ast.walk(node):
        if not isinstance(call, ast.Call):
            continue
        name = getattr(call.func, "attr", None) or getattr(call.func, "id", None)
        given = {k.arg: getattr(k.value, "value", None) for k in call.keywords}
        if name == called and all(given.get(k) == v for k, v in keyword.items()):
            found.append(call)
    return found


def _functions_calling(path: str, called: str, **keyword: int) -> dict[str, ast.AST]:
    """The functions of `path` that call `called` (`_calls`): each by its name."""
    tree = ast.parse((REPO_ROOT / path).read_text(encoding="utf-8"))
    return {
        function.name: function
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
        and _calls(function, called, **keyword)
    }


def _inside_a_claim(function: ast.AST, call: ast.Call) -> bool:
    """Whether `call` lies in an `async with` block of `function` that names
    `account_change` before it: the block takes the claim and holds it over the call."""
    at = (call.lineno, call.col_offset)
    for block in ast.walk(function):
        if not isinstance(block, ast.AsyncWith):
            continue
        inside = list(ast.walk(block))
        if any(n is call for n in inside) and any(
            isinstance(n, ast.Name) and n.id == "account_change" and (n.lineno, n.col_offset) < at
            for n in inside
        ):
            return True
    return False


def test_every_live_link_is_stamped_inside_an_account_claim() -> None:
    """The margin holds the bound within which a link's write lands, which is the bound
    of the account claim it is stamped under (`grant_claims.account_change`). Fails when
    a function stamps a live link outside one: `sso_links.link` is the one writer that
    holds no claim itself, and each function that calls it does, inside the `async with`
    block that takes the claim."""
    links = "server/auth/sso_links.py"
    writers = _functions_calling(links, "_write", linked=1)
    assert set(writers) == {"link", "attest_domain"}
    callers = {
        f"{path}::{name}": function
        for path in (
            links,
            "server/identity/app/account_admin.py",
            "server/identity/app/password_link.py",
        )
        for name, function in _functions_calling(path, "link").items()
    }
    assert set(callers) == {
        f"{links}::link_live",
        "server/identity/app/account_admin.py::link_account",
        "server/identity/app/password_link.py::set_password",
    }
    stamps = {name: _calls(function, "link") for name, function in callers.items()}
    stamps[f"{links}::attest_domain"] = _calls(writers["attest_domain"], "_write", linked=1)
    claimed = {**callers, f"{links}::attest_domain": writers["attest_domain"]}
    for name, function in claimed.items():
        loose = [call.lineno for call in stamps[name] if not _inside_a_claim(function, call)]
        assert stamps[name] and not loose, (
            f"{name} writes a live link outside an account claim, at line {loose}"
        )
    # No other module calls the writer that holds no claim.
    others = [
        path.relative_to(REPO_ROOT).as_posix()
        for path in sorted((REPO_ROOT / "server").rglob("*.py"))
        if "sso_links.link(" in path.read_text(encoding="utf-8")
    ]
    assert others == [
        "server/identity/app/account_admin.py",
        "server/identity/app/password_link.py",
    ]


@pytest.mark.parametrize("ttl", [float("inf"), float("nan")], ids=["inf", "nan"])
async def test_a_memo_that_never_expires_admits_no_token_in_another_org(
    people, arm, monkeypatch, ttl
):
    """A `grant_cache_ttl_seconds` that is not finite keeps a decision for good, so no
    token is past a link's margin: another org refuses the person, and the token's own
    org decides as ever."""
    monkeypatch.setattr(settings, "grant_cache_ttl_seconds", ttl)
    _shared_address(people)
    token = _person()
    assert not await scim.refuses_auth(token, org="acme")
    assert await scim.refuses_auth(token, org="globex")
    assert not _link_time_reads(people)


@pytest.mark.parametrize("past", [False, True], ids=["before", "after"])
@pytest.mark.parametrize(
    "behind",
    [{"creator": "lee"}, {"parent_subjects": ("lee",)}, {"impersonated_by": "lee"}],
    ids=["creator", "parent", "bearer"],
)
async def test_a_name_behind_a_token_is_decided_by_the_tokens_issue_time(people, arm, behind, past):
    """The creator, a parent and the bearer of a token are decided with the token's
    issue time: `globex` refuses a token of `pat` with `acme/lee` behind it issued before
    the newest link of `acme/lee`'s account and admits one issued past that link's
    margin."""
    _shared_address(people)
    people.accounts.append(("acme", "lee", "lee@corp.test", True))
    people.accounts.append(("globex", "lee", "lee@corp.test", True))
    people.provision("lee@corp.test")
    people.linked_at[("acme", "lee")] = _LINKED
    issued = _issued("margin", 0) if past else _issued("link", -1)
    token = _person(issued_at=issued, **behind)
    assert not await scim.refuses_auth(token, org="acme")
    assert await scim.refuses_auth(token, org="globex") is not past


async def test_another_org_refuses_a_name_on_a_token_with_no_issue_time(people, arm):
    """A name on a token with no issue time is refused by every org but the token's own,
    with no read of a link time."""
    _shared_address(people)
    token = _person(issued_at=None)
    assert not await scim.refuses_auth(token, org="acme")
    assert await scim.refuses_auth(token, org="globex")
    assert not _link_time_reads(people)


@pytest.mark.parametrize("arm", ["postgres"], indirect=True)
async def test_a_decision_in_another_org_before_the_links_are_copied_admits_no_one(
    people, arm, monkeypatch
):
    """Under the Postgres authority the link time is read from the links' head, which the
    upgrade's one-time step fills. Until that step has passed, a decision in another org
    answers that sign-in is unavailable, sends no link-time read and is not kept."""
    _shared_address(people)
    monkeypatch.setattr(mode_steps, "_passed", {pg_machines.STEP, pg_service_accounts.STEP})

    async def still_open(steps):
        return list(steps)

    monkeypatch.setattr(mode_steps, "open_steps", still_open)
    with pytest.raises(login.SignInUnavailable) as unavailable:
        await scim.refuses_auth(_person(), org="globex")
    assert isinstance(unavailable.value.__cause__, mode_steps.StepOpen)
    assert not _link_time_reads(people)
    assert _decision_keys() == []


async def test_the_tokens_own_org_does_not_read_the_link_time(people, arm):
    """The token's own org decides a token older than the newest link as any other,
    and reads no link time."""
    _shared_address(people)
    people.linked_at[("acme", "pat")] = _LINKED
    token = _person(issued_at=_LINKED - 600)
    assert not await scim.refuses_auth(token)
    assert not await scim.refuses_auth(token, org="acme")
    assert not _link_time_reads(people)


@pytest.mark.parametrize("later_first", [True, False], ids=["later first", "earlier first"])
async def test_tokens_issued_either_side_of_a_link_do_not_share_a_memo_entry(
    people, arm, later_first
):
    """In another org a kept decision answers for one issue time: the token issued after
    the link is admitted and the one issued before it refused, whichever is asked first.
    In the token's own org the two share one entry, and the second sends no statement."""
    _shared_address(people)
    people.linked_at[("acme", "pat")] = _LINKED
    earlier, later = _person(issued_at=_LINKED - 600), _person(issued_at=_LINKED + 300)
    asked = [(later, False), (earlier, True)]
    for token, refused in asked if later_first else reversed(asked):
        assert await scim.refuses_auth(token, org="globex") is refused
    assert not await scim.refuses_auth(earlier)
    sent = len(people.reads)
    assert not await scim.refuses_auth(later)
    assert len(people.reads) == sent


# ---- a session and the address it signed in with ------------------------------------


async def test_a_session_is_refused_once_its_account_names_another_address(people, arm):
    """A sign-in, a token issue and a refresh carry the address the session verified.
    Once the account under the subject names another address, the decision that carries
    the earlier one is refused, both addresses provisioned; the one that carries the
    address the account names is admitted."""
    people.accounts.append(("acme", "pat", _SECOND, True))
    people.provision(_PAT)
    people.provision(_SECOND)
    assert await scim.refuses_subject("pat", org="acme", verified_email=_PAT)
    assert not await scim.refuses_subject("pat", org="acme", verified_email=_SECOND)


# id -> (accounts of `acme`, the subject asked, the other arguments of the decision)
_SESSIONS_ADMITTED: dict[str, tuple[list[tuple[str, str, str, bool]], str, dict[str, Any]]] = {
    "the account names the address unverified": (
        [("acme", "pat", _PAT, False)],
        "pat",
        {"verified_email": _PAT},
    ),
    "no account under the subject": ([], "pat", {"verified_email": _PAT}),
    "no verified address": ([("acme", "pat", _SECOND, True)], "pat", {}),
    "a root other than the primary subject": (
        [("acme", "pat", _PAT, True), ("acme", "lee", _SECOND, True)],
        "pat",
        {"verified_email": _PAT, "also": ("lee",)},
    ),
    "the owner is itself the address": (
        [("acme", _PAT, _SECOND, True)],
        _PAT,
        {"verified_email": _PAT},
    ),
}


@pytest.mark.parametrize("case", _SESSIONS_ADMITTED, ids=list(_SESSIONS_ADMITTED))
async def test_a_session_whose_address_the_account_names_is_decided_by_provisioning(
    people, arm, case
):
    """The address a session verified is asked of the account under its primary subject
    alone, and only where the org holds one: an account that names the address
    unverified or is owned by it, no account, no address and another root are decided
    by provisioning."""
    accounts, subject, asked = _SESSIONS_ADMITTED[case]
    people.accounts.extend(accounts)
    people.provision(_PAT)
    people.provision(_SECOND)
    assert not await scim.refuses_subject(subject, org="acme", **asked)
