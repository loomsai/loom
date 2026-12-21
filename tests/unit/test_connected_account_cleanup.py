"""Disconnect fences credentials and source work before any remote cleanup."""

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from server.auth.reader_identity import ReaderIdentity
from server.core.errors import OverloadedError, ValidationError
from server.erasure.app import connected_accounts as erasure_accounts
from server.erasure.store import census
from server.knowledge.app import connected_accounts as connections
from server.knowledge.app import source_push, sources
from server.knowledge.domain.connected_accounts import ConnectedAccount
from server.knowledge.domain.sources import KnowledgeSource, WorkerSourceHistory


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, kinds: tuple[str, ...] = ("gdrive",)):
        self.accounts: dict[tuple[str, str, str], ConnectedAccount] = {}
        self.sources: dict[str, KnowledgeSource] = {}
        self.fences: dict[str, str] = {}
        self.events: list[tuple[str, str]] = []
        self.depth = 0
        self.fail_next_account_write = False
        self.stale_sources: list[KnowledgeSource] | None = None
        for i, kind in enumerate(kinds):
            account = ConnectedAccount(
                "team",
                "person",
                kind,
                str(i + 1) * 32 + "/1" + "a" * 31,
                credential_enc="sealed-refresh",
                active=True,
                connected_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
            self.accounts["team", "person", kind] = account
            self.fences[connections._fence_key(account.connection_id)] = account.connection_id
            self.sources[kind] = KnowledgeSource(
                "team",
                "shared-space",
                kind,
                kind,
                "source-" + kind,
                credential_mode="connected",
                owner_subject="person",
                connection_id=account.connection_id,
                access="mirrored",
            )
        monkeypatch.setattr(connections, "account_lease", self.lease)
        monkeypatch.setattr(sources, "sources_lease", self.lease)
        monkeypatch.setattr(connections, "get_client", object)
        monkeypatch.setattr(connections.claims, "swap", self.swap)
        monkeypatch.setattr(connections.claims, "get", self.fence)
        monkeypatch.setattr(connections.store, "get", self.get)
        monkeypatch.setattr(connections.store, "put", self.put)
        monkeypatch.setattr(connections.store, "owned", self.owned)
        monkeypatch.setattr(connections.store, "erase", self.erase)
        monkeypatch.setattr(census, "_default_client", lambda: self)
        monkeypatch.setattr(connections.source_store, "connected_sources", self.connected_sources)
        monkeypatch.setattr(connections.source_store, "latest_source", self.latest_source)
        monkeypatch.setattr(connections.source_store, "insert_source", self.insert_source)
        monkeypatch.setattr(sources, "_queue_retirement", self.queue)
        monkeypatch.setattr(source_push, "retire", self.retire_push)
        monkeypatch.setattr(connections, "_revoke", self.revoke)
        monkeypatch.setattr(connections.audit, "emit", self.audit)

    @asynccontextmanager
    async def lease(self, *_args: Any, **_kw: Any):
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1

    async def swap(self, _ch: Any, key: str, previous: str | None, value: str, _ttl: int):
        current = self.fences.get(key)
        if current == previous:
            self.fences[key] = value
            self.events.append(("fence", value))
            return value
        return current

    async def fence(self, _ch: Any, key: str):
        return self.fences.get(key)

    async def get(self, org: str, subject: str, kind: str, **_kw: Any):
        return self.accounts.get((org, subject, kind))

    async def put(self, account: ConnectedAccount, **_kw: Any):
        if self.fail_next_account_write:
            self.fail_next_account_write = False
            raise RuntimeError("account write lost")
        self.accounts[account.org, account.subject, account.kind] = account
        self.events.append(("account", account.kind))

    async def owned(self, subjects: list[str], *, org: str | None = None, **_kw: Any):
        return [
            account
            for account in self.accounts.values()
            if account.subject in subjects and (org is None or account.org == org)
        ]

    async def erase(self, org: str, subjects: list[str], *, kind: str, **_kw: Any):
        for key in list(self.accounts):
            if key[0] == org and key[1] in subjects and key[2] == kind:
                del self.accounts[key]
        self.events.append(("erase", kind))

    async def query_one(self, query: str, params: dict[str, Any]):
        assert "SELECT count() AS n FROM loom.connected_accounts WHERE" in query
        assert "FINAL" not in query
        rows = [
            account
            for key, account in self.accounts.items()
            if key == (params["org"], params["subject"], params["kind"])
        ]
        keep = params.get("keep")
        return {
            "n": sum(
                not (
                    account.connection_id == keep
                    and not account.active
                    and not account.account_id
                    and not account.workspace_id
                    and not account.account_email_enc
                    and not account.credential_enc
                    and not account.scopes
                    and not account.refresh_id
                    and account.connected_at is None
                )
                for account in rows
            )
        }

    async def connected_sources(self, _org: str, _subject: str):
        return self.stale_sources if self.stale_sources is not None else list(self.sources.values())

    async def latest_source(self, _org: str, _namespace: str, name: str):
        return self.sources[name]

    async def insert_source(self, source: KnowledgeSource):
        self.sources[source.name] = source
        self.events.append(("source", source.source_id))

    async def queue(self, source: KnowledgeSource):
        self.events.append(("retire", source.source_id))
        return True

    async def retire_push(self, source: KnowledgeSource):
        self.events.append(("push", source.source_id))

    async def revoke(self, account: ConnectedAccount, **_kw: Any):
        assert self.depth == 0, "provider cleanup ran under an account/source lease"
        assert all(not a.active and not a.credential_enc for a in self.accounts.values())
        assert all(not s.active and s.pending_delete for s in self.sources.values())
        self.events.append(("provider", account.kind))

    async def audit(self, *_args: Any, **_kw: Any):
        return None


@pytest.mark.asyncio
async def test_disconnect_queues_source_retirement_before_inactivation_and_remote_revoke(
    monkeypatch: pytest.MonkeyPatch,
):
    world = _World(monkeypatch)
    previous = world.accounts["team", "person", "gdrive"].connection_id
    await connections.disconnect("team", "person", "gdrive")
    account = world.accounts["team", "person", "gdrive"]
    assert account.connection_id != previous
    assert world.fences[connections._fence_key(account.connection_id)] == account.connection_id
    assert world.events.index(("retire", "source-gdrive")) < world.events.index(
        ("source", "source-gdrive")
    )
    assert world.events[-1] == ("provider", "gdrive")
    assert world.sources["gdrive"].credential_enc == world.sources["gdrive"].secret_enc == ""


@pytest.mark.asyncio
async def test_native_stop_rechecks_worker_marker_under_source_lease(monkeypatch):
    world = _World(monkeypatch)
    account = world.accounts["team", "person", "gdrive"]
    native = world.sources["gdrive"]
    listed = replace(native, name="other", source_id="other-source")
    worker = replace(
        listed,
        connection_id=str(UUID(int=2)),
        worker_history=WorkerSourceHistory("mcp", "gdrive", "{}", "[]", "{}"),
    )
    world.sources[worker.name] = worker
    world.stale_sources = [listed, native]

    await connections._stop_locked(account)

    assert world.sources[worker.name] == worker
    assert not world.sources[native.name].active
    assert ("retire", native.source_id) in world.events
    assert not any(event[1] == worker.source_id for event in world.events)


class _WorkerRows:
    """Raw worker rows of the source registry, as (org, namespace, owner, created_at)."""

    def __init__(self, monkeypatch, world: _World, rows: list[tuple[str, str, str, int]]):
        self.world = world
        self.rows = list(rows)
        self.listed: list[str | None] = []
        self.erased: list[tuple[str, str, str, int | None]] = []
        self.late: list[tuple[str, str, str, int]] = []  # written once the namespaces are read
        monkeypatch.setattr(connections.source_store, "worker_history_owners", self.owners)
        monkeypatch.setattr(connections.source_store, "connected_owner_namespaces", self.none)
        monkeypatch.setattr(connections.source_store, "worker_owner_namespaces", self.namespaces)
        monkeypatch.setattr(connections.source_store, "erase_worker_owner", self.erase)
        monkeypatch.setattr(connections.source_store, "worker_owner_sources", self.sources)
        monkeypatch.setattr(erasure_accounts, "worker_source_residue", self.residue)
        monkeypatch.setattr(connections.aliases, "verified_spellings", self.own_spelling)
        monkeypatch.setattr(connections.revocation, "cutoffs", self.outright)

    async def owners(self, *, org=None, ch=None):
        self.listed.append(org)
        return sorted({(o, s) for o, _, s, _ in self.rows if org is None or o == org})

    async def none(self, *_args, **_kw):
        return []

    def _matching(self, org, owner, before):
        return [
            r
            for r in self.rows
            if r[0] == org and r[2] == owner and (before is None or r[3] < before)
        ]

    async def namespaces(self, org, owner, *, before):
        found = sorted({r[1] for r in self._matching(org, owner, before)})
        self.rows += self.late
        self.late = []
        return found

    async def sources(self, org, namespace, owner, *, before):
        # One registration per matching row, named after its creation stamp.
        return [
            KnowledgeSource(
                org=org, namespace=namespace, name=f"w{r[3]}", kind="mcp", source_id=str(r[3])
            )
            for r in self._matching(org, owner, before)
            if r[1] == namespace
        ]

    async def erase(self, org, namespace, owner, *, before):
        assert self.world.depth > 0, "a worker row was erased outside its source lease"
        gone = [r for r in self._matching(org, owner, before) if r[1] == namespace]
        self.rows = [r for r in self.rows if r not in gone]
        self.erased.append((org, namespace, owner, before))
        self.world.events.append(("worker", namespace))

    async def residue(self, org, owner, *, before, ch=None):
        return len(self._matching(org, owner, before))

    async def own_spelling(self, _org, subject):
        return [subject]

    async def outright(self, spellings, *, org=""):
        return dict.fromkeys(spellings)


@pytest.mark.asyncio
async def test_owner_erasure_erases_worker_rows_after_the_revocations(monkeypatch):
    world = _World(monkeypatch)
    rows = [
        ("team", "shared-space", "person", 1),
        ("team", "elsewhere", "person", 2),
        ("team", "shared-space", "someone-else", 3),
    ]
    worker = _WorkerRows(monkeypatch, world, rows)
    await connections.stop_subjects(["person"], org="team", erase_owner=True)
    assert worker.listed == ["team"]
    assert worker.rows == [("team", "shared-space", "someone-else", 3)]
    assert ("team", "person", "gdrive") not in world.accounts
    # Stop and revoke first, then the worker rows, then the native rows.
    provider = world.events.index(("provider", "gdrive"))
    first_worker = world.events.index(("worker", "elsewhere"))
    last_erase = max(i for i, event in enumerate(world.events) if event == ("erase", "gdrive"))
    assert provider < first_worker < last_erase
    # Each erased registration's copies are queued for retirement before its rows go.
    for namespace, stamp in (("elsewhere", 2), ("shared-space", 1)):
        queued = world.events.index(("retire", str(stamp)))
        assert queued < world.events.index(("worker", namespace))
    assert ("retire", "3") not in world.events


@pytest.mark.asyncio
async def test_owner_erasure_of_a_native_only_owner_completes(monkeypatch):
    world = _World(monkeypatch)
    worker = _WorkerRows(monkeypatch, world, [])
    await connections.stop_subjects(["person"], org="team", erase_owner=True)
    assert ("team", "person", "gdrive") not in world.accounts
    assert worker.erased == []
    # Erased only after the provider revocation: the last erase follows it.
    last_erase = max(i for i, event in enumerate(world.events) if event == ("erase", "gdrive"))
    assert world.events.index(("provider", "gdrive")) < last_erase


@pytest.mark.asyncio
async def test_an_account_a_retry_already_erased_is_skipped(monkeypatch):
    world = _World(monkeypatch)
    _WorkerRows(monkeypatch, world, [])

    async def erased_meanwhile(account, **_kw):
        world.events.append(("provider", account.kind))
        world.accounts.pop((account.org, account.subject, account.kind), None)

    monkeypatch.setattr(connections, "_revoke", erased_meanwhile)
    await connections.stop_subjects(["person"], org="team", erase_owner=True)
    assert ("team", "person", "gdrive") not in world.accounts


@pytest.mark.asyncio
async def test_erasure_follows_a_retry_that_stopped_the_account_again(monkeypatch):
    world = _World(monkeypatch)
    _WorkerRows(monkeypatch, world, [])
    key = ("team", "person", "gdrive")

    async def restopped_meanwhile(account, **_kw):
        # A retried delete stops the stopped marker again: the same fence key, a new
        # stopped generation, so the first call's copy no longer matches its fence.
        world.events.append(("provider", account.kind))
        current = world.accounts[key]
        prefix = current.connection_id.partition("/")[0]
        moved = replace(current, connection_id=prefix + "/0" + "b" * 31)
        world.accounts[key] = moved
        world.fences[connections._fence_key(moved.connection_id)] = moved.connection_id

    monkeypatch.setattr(connections, "_revoke", restopped_meanwhile)
    await connections.stop_subjects(["person"], org="team", erase_owner=True)
    assert key not in world.accounts


@pytest.mark.asyncio
async def test_an_account_active_again_before_erasure_is_refused(monkeypatch):
    world = _World(monkeypatch)
    _WorkerRows(monkeypatch, world, [])
    key = ("team", "person", "gdrive")

    async def reconnected_meanwhile(account, **_kw):
        world.accounts[key] = replace(world.accounts[key], active=True)

    monkeypatch.setattr(connections, "_revoke", reconnected_meanwhile)
    with pytest.raises(ValidationError, match="connected account is unavailable"):
        await connections.stop_subjects(["person"], org="team", erase_owner=True)
    assert world.accounts[key].active


@pytest.mark.asyncio
async def test_an_account_active_again_still_lets_the_other_accounts_be_erased(monkeypatch):
    world = _World(monkeypatch, kinds=("gdrive", "notion"))
    _WorkerRows(monkeypatch, world, [])
    revoke = connections._revoke

    async def gdrive_reconnected_after_the_last_revocation(account, **kw):
        await revoke(account, **kw)
        if account.kind == "notion":
            key = ("team", "person", "gdrive")
            world.accounts[key] = replace(world.accounts[key], active=True)

    monkeypatch.setattr(connections, "_revoke", gdrive_reconnected_after_the_last_revocation)
    with pytest.raises(ValidationError, match="connected account is unavailable"):
        await connections.stop_subjects(["person"], org="team", erase_owner=True)
    assert world.accounts["team", "person", "gdrive"].active
    assert ("team", "person", "notion") not in world.accounts


@pytest.mark.asyncio
async def test_owner_erasure_erases_an_owner_with_only_worker_rows(monkeypatch):
    world = _World(monkeypatch)
    worker = _WorkerRows(monkeypatch, world, [("team", "shared-space", "worker-only", 1)])
    await connections.stop_subjects(["worker-only"], org="team", erase_owner=True)
    assert worker.rows == []
    assert world.accounts["team", "person", "gdrive"].active


@pytest.mark.asyncio
async def test_owner_erasure_finds_a_worker_owner_through_a_verified_alias(monkeypatch):
    world = _World(monkeypatch)
    worker = _WorkerRows(monkeypatch, world, [("team", "shared-space", "alice", 1)])

    async def spellings(_org, subject):
        return [subject, "alice@example.test"] if subject == "alice" else [subject]

    monkeypatch.setattr(connections.aliases, "verified_spellings", spellings)
    await connections.stop_subjects(["alice@example.test"], erase_owner=True)
    assert worker.rows == []


@pytest.mark.asyncio
async def test_deployment_wide_erasure_erases_worker_rows_in_another_org(monkeypatch):
    world = _World(monkeypatch)
    worker = _WorkerRows(monkeypatch, world, [("elsewhere", "shared-space", "person", 1)])
    await connections.stop_subjects(["person"], erase_owner=True)
    assert worker.listed == [None]
    assert worker.rows == []
    assert ("team", "person", "gdrive") not in world.accounts


@pytest.mark.asyncio
async def test_a_worker_row_written_after_the_listing_refuses_until_a_retry(monkeypatch):
    world = _World(monkeypatch)
    worker = _WorkerRows(monkeypatch, world, [("team", "shared-space", "person", 1)])
    worker.late = [("team", "unlisted", "person", 2)]
    with pytest.raises(OverloadedError, match="worker-source cleanup is incomplete"):
        await connections.stop_subjects(["person"], org="team", erase_owner=True)
    # The native erasure still ran; the retry erases what the listing missed.
    assert ("team", "person", "gdrive") not in world.accounts
    await connections.stop_subjects(["person"], org="team", erase_owner=True)
    assert worker.rows == []


@pytest.mark.asyncio
async def test_worker_rows_registered_since_the_cutoff_are_kept(monkeypatch):
    world = _World(monkeypatch)
    rows = [("team", "shared-space", "person", 299), ("team", "shared-space", "person", 300)]
    worker = _WorkerRows(monkeypatch, world, rows)

    async def cutoffs(_spellings, *, org=""):
        return {"person": 300}

    monkeypatch.setattr(connections.revocation, "cutoffs", cutoffs)
    await connections.stop_subjects(["person"], org="team", erase_owner=True)
    assert worker.erased == [("team", "shared-space", "person", 300)]
    assert worker.rows == [("team", "shared-space", "person", 300)]


@pytest.mark.asyncio
async def test_an_unread_worker_listing_still_stops_and_revokes(monkeypatch):
    world = _World(monkeypatch)
    _WorkerRows(monkeypatch, world, [])

    async def unreadable(*, org=None, ch=None):
        raise RuntimeError("worker_source_owner_bound")

    monkeypatch.setattr(connections.source_store, "worker_history_owners", unreadable)
    with pytest.raises(RuntimeError, match="worker_source_owner_bound"):
        await connections.stop_subjects(["person"], org="team", erase_owner=True)
    # The native erasure still runs; the listing's error is the one answered.
    assert ("team", "person", "gdrive") not in world.accounts
    assert ("provider", "gdrive") in world.events


@pytest.mark.asyncio
async def test_an_owner_the_cutoff_leaves_untouched_is_not_erased(monkeypatch):
    world = _World(monkeypatch)
    worker = _WorkerRows(monkeypatch, world, [("team", "shared-space", "person", 1)])

    async def no_owners(*, org=None):
        return []

    async def no_cutoffs(_spellings, *, org=""):
        return {}

    monkeypatch.setattr(connections.store, "owner_identities", no_owners)
    monkeypatch.setattr(connections.revocation, "cutoffs", no_cutoffs)
    await connections.stop_subjects(["person"], org="team", erase_owner=True, respect_cutoff=True)
    assert world.accounts["team", "person", "gdrive"].active
    assert worker.rows == [("team", "shared-space", "person", 1)]


@pytest.mark.asyncio
async def test_subject_revocation_stops_every_local_account_and_source_before_first_provider(
    monkeypatch: pytest.MonkeyPatch,
):
    world = _World(monkeypatch, ("gdrive", "notion"))
    await connections.stop_subjects(["person"], org="team")
    assert [item for item in world.events if item[0] == "provider"] == [
        ("provider", "gdrive"),
        ("provider", "notion"),
    ]
    first_provider = next(i for i, event in enumerate(world.events) if event[0] == "provider")
    assert all(event[0] == "provider" for event in world.events[first_provider:])


@pytest.mark.asyncio
async def test_disconnect_retry_repairs_cleanup_after_generation_fence_outlives_failed_row_write(
    monkeypatch: pytest.MonkeyPatch,
):
    world = _World(monkeypatch)
    account = world.accounts["team", "person", "gdrive"]
    world.fail_next_account_write = True
    with pytest.raises(RuntimeError, match="account write lost"):
        await connections.disconnect("team", "person", "gdrive")
    assert world.fences[connections._fence_key(account.connection_id)] != account.connection_id
    assert not any(event[0] == "provider" for event in world.events)
    await connections.disconnect("team", "person", "gdrive")
    assert not world.accounts["team", "person", "gdrive"].active
    assert not world.sources["gdrive"].active and world.sources["gdrive"].pending_delete
    assert world.events[-1] == ("provider", "gdrive")


@pytest.mark.asyncio
async def test_stale_account_row_cannot_stop_a_newer_live_connection(
    monkeypatch: pytest.MonkeyPatch,
):
    world = _World(monkeypatch)
    account = world.accounts["team", "person", "gdrive"]
    key = connections._fence_key(account.connection_id)
    replacement = account.connection_id.partition("/")[0] + "/1" + "b" * 31
    world.fences[key] = replacement
    with pytest.raises(connections.ValidationError):
        await connections.disconnect("team", "person", "gdrive")
    assert world.fences[key] == replacement
    assert world.accounts["team", "person", "gdrive"] is account
    assert world.sources["gdrive"].active
    assert world.events == []


# The revocation key of the end user `user:u-1@acme.example` of org `acme`, and the
# subject of a personal token named `ci@corp.example`.
_SUBJECT_KEYS = ["acme/user:u-1@acme.example", "sa:ci@corp.example-0a1b2c"]


def _directory(monkeypatch: pytest.MonkeyPatch, address: str, revoked: str) -> None:
    """The account `team/person` stores `address`, verified, and `revoked` alone is
    revoked outright: the alias reads are the real ones over that directory row."""

    class _Directory:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            if (
                "SELECT person, address FROM loom.person_aliases" in sql
            ):  # the person holds no email alias
                return []
            assert "FROM loom.namespaces FINAL" in sql
            row = {"owner_email": "person", "contact_email": address}
            named = params["org"] == "team" and params["sub"].lower() in row.values()
            return [row] if named else []

    async def owners(*, org: str | None = None) -> list[tuple[str, str]]:
        return [("team", "person")]

    async def cutoffs(spellings: list[str], *, org: str = "") -> dict[str, int | None]:
        return {s: None for s in spellings if s == revoked}

    monkeypatch.setattr("server.core.ch.get_client", lambda: _Directory())
    monkeypatch.setattr(connections.store, "owner_identities", owners)
    monkeypatch.setattr(connections.revocation, "cutoffs", cutoffs)


def _owner_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """What the standing check reads beside the owner's spellings and their cutoffs."""

    async def reader(org: str, subject: str) -> ReaderIdentity:
        return ReaderIdentity(subject, frozenset(), frozenset())

    async def active(org: str, subjects: list[str]) -> bool:
        return True

    async def admitted(subject: str, **_kw: Any) -> bool:
        return False

    monkeypatch.setattr(type(connections.settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(connections, "resolve_reader", reader)
    monkeypatch.setattr(connections.store, "account_active", active)
    monkeypatch.setattr(connections.scim, "refuses_subject", admitted)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", _SUBJECT_KEYS)
async def test_revoking_a_key_an_accounts_stored_address_spells_stops_nothing(
    monkeypatch: pytest.MonkeyPatch, key: str
):
    """The revocation of a key an account's stored address spells (an end user's, a
    service account's) stops no connected account of the account's owner and leaves the
    owner in standing."""
    world = _World(monkeypatch)
    _directory(monkeypatch, key, revoked=key)
    _owner_reads(monkeypatch)
    await connections.stop_subjects([key], respect_cutoff=True)
    account = world.accounts["team", "person", "gdrive"]
    assert account.active and account.credential_enc == "sealed-refresh"
    assert world.sources["gdrive"].active
    assert world.events == []
    await connections._standing("team", "person", 0)  # in good standing: no raise


@pytest.mark.asyncio
async def test_revoking_a_verified_address_stops_its_owners_connected_account(
    monkeypatch: pytest.MonkeyPatch,
):
    """A verified address that spells no subject key ties its owner: revoking it stops
    the owner's connected account and ends the owner's standing."""
    world = _World(monkeypatch)
    _directory(monkeypatch, "lee@acme.io", revoked="lee@acme.io")
    _owner_reads(monkeypatch)
    await connections.stop_subjects(["lee@acme.io"], respect_cutoff=True)
    account = world.accounts["team", "person", "gdrive"]
    assert not account.active and not account.credential_enc
    assert world.events[-1] == ("provider", "gdrive")
    with pytest.raises(connections.OwnerUnavailable):
        await connections._standing("team", "person", 0)
