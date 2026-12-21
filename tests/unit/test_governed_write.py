"""`governance_journal.governed_write`: a restrictive record before its write, which runs as
quorum writes, a widening one after it, the stored rows read only with a journal store,
and every record body within its bounds (`server/core/governance_journal.py`)."""

from __future__ import annotations

import contextlib
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch, governance_journal, org_admins
from server.core.errors import GovernanceOutboxUnavailable, PreconditionFailedError
from server.core.governance_journal import Change
from server.core.store import governance_outbox

NOW = datetime(2026, 1, 1)
ACTOR = "user:bo@example.com"
# The read and the outbox insert the unit suite's conftest replaces (`_no_governance_reads`,
# `_no_governance_outbox`), put back here.
HELD = governance_journal._held
INSERT_PG = governance_outbox.insert_pg
RECORD = governance_journal.record


def _grant(**kw: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "team",
        "subject": "user:ada@example.com",
        "role": "writer",
        "status": "active",
        "revoked_at": None,
        "granted_by": ACTOR,
        "version": 1,
        **kw,
    }


def _entry(change: Change) -> Any:
    """The one changed row a record's body names."""
    (entry,) = change.body["rows"]
    return entry


class Journal:
    """The records and the write, in the order they ran, and what each saw."""

    def __init__(self) -> None:
        self.log: list[tuple[str, Any]] = []
        self.refuse = False
        self.reads: list[Any] = []  # each stored-row read's connection
        self.conns: list[Any] = []  # each record's connection
        self.quorum: list[bool] = []  # whether each write ran as quorum writes

    async def record(self, changes: Any, *, pg_conn: Any = None) -> list[str]:
        if self.refuse:
            raise GovernanceOutboxUnavailable()
        changes = [changes] if isinstance(changes, Change) else list(changes)
        for c in changes:
            governance_journal.canonical(c.body)  # within the body bounds, as `record` checks
        self.log += [(c.effect, c) for c in changes]
        self.conns.append(pg_conn)
        return [c.record_id for c in changes]

    def write(self, result: Any = "written") -> Any:
        async def run() -> Any:
            self.log.append(("write", None))
            self.quorum.append(ch.quorum_writes_var.get())
            return result

        return run

    def stored(self, rows: list[dict[str, Any]]) -> Any:
        async def read(table: str, keyed: Any, pg_conn: Any) -> list[dict[str, Any]]:
            self.reads.append(pg_conn)
            return rows

        return read

    def effects(self) -> list[str]:
        return [kind for kind, _ in self.log]

    def changes(self, effect: str) -> list[Change]:
        return [c for kind, c in self.log if kind == effect]


@pytest.fixture
def journal(monkeypatch: pytest.MonkeyPatch) -> Journal:
    fake = Journal()
    monkeypatch.setattr(governance_journal, "record", fake.record)
    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "clickhouse")
    monkeypatch.setattr(governance_journal, "_held", HELD)
    monkeypatch.setattr(governance_journal, "_actor", lambda: ACTOR)
    governance_journal.FAILED.clear()
    governance_journal._BYPASS.clear()
    return fake


async def test_a_restrictive_change_is_recorded_before_its_quorum_write(
    journal: Journal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([_grant()]))
    revoked = _grant(status="revoked", revoked_at=NOW, version=2)
    out = await governance_journal.governed_write(
        "loom.namespace_grants", [revoked], journal.write()
    )
    assert out == "written"
    assert journal.effects() == ["restrictive", "write"] and journal.quorum == [True]
    change = journal.log[0][1]
    assert change.kind == "namespace_grants"
    assert (change.org, change.namespace, change.filed_on) == ("acme", "team", "namespace")
    assert _entry(change)["key"] == {
        "org": "acme",
        "namespace": "team",
        "subject": revoked["subject"],
    }
    assert set(_entry(change)["fields"]) == {"status", "revoked_at", "role"}
    assert change.actor == ACTOR


async def test_a_widening_change_is_recorded_after_its_write(
    journal: Journal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([]))
    await governance_journal.governed_write("loom.namespace_grants", [_grant()], journal.write())
    assert journal.effects() == ["write", "widening"] and journal.quorum == [False]
    assert journal.log[1][1].record_id  # stable across a retry of the same request


@pytest.mark.parametrize("subject", ["user:ada@example.com", "everyone"])
async def test_a_new_viewer_grant_writes_one_widening_record(
    journal: Journal, monkeypatch: pytest.MonkeyPatch, subject: str
) -> None:
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([]))
    grant = _grant(subject=subject, role="viewer")
    await governance_journal.governed_write("loom.namespace_grants", [grant], journal.write())
    (change,) = journal.changes("widening")
    assert _entry(change)["fields"] == {"role": {"old": "", "new": "viewer"}}


async def test_a_mixed_change_writes_both_records_around_the_write(
    journal: Journal, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = {"org": "acme", "namespace": "team", "visibility": "private", "requires_approval": 0}
    new = {**old, "visibility": "public", "requires_approval": 1}
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([old]))
    await governance_journal.governed_write("loom.namespaces", [new], journal.write())
    assert journal.effects() == ["restrictive", "write", "widening"]


async def test_an_ordinary_change_records_nothing(
    journal: Journal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([_grant()]))
    await governance_journal.governed_write(
        "loom.namespace_grants", [_grant(granted_by="user:cy", version=3)], journal.write()
    )
    assert journal.effects() == ["write"]


async def test_a_refused_restrictive_record_leaves_the_write_undone(
    journal: Journal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([_grant()]))
    journal.refuse = True
    with pytest.raises(GovernanceOutboxUnavailable):
        await governance_journal.governed_write(
            "loom.namespace_grants", [_grant(status="revoked", revoked_at=NOW)], journal.write()
        )
    assert journal.effects() == []


# A refused outbox write, and a body `canonical` refuses.
@pytest.mark.parametrize("error", [GovernanceOutboxUnavailable(), ValueError("over the bound")])
async def test_a_failed_widening_record_keeps_the_write(
    journal: Journal, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([]))
    calls: list[str] = []

    async def record(changes: Any, *, pg_conn: Any = None) -> list[str]:
        calls.append("record")
        raise error

    monkeypatch.setattr(governance_journal, "record", record)
    out = await governance_journal.governed_write(
        "loom.namespace_grants", [_grant()], journal.write("kept")
    )
    assert out == "kept" and calls == ["record"]
    assert governance_journal.FAILED["widening_after_write"] == 1


class _Transaction:
    """A Postgres transaction's connection, whose outbox insert is refused: a failed
    statement aborts the transaction, and a savepoint the failure leaves rolls back to where
    it began, as Postgres does."""

    def __init__(self) -> None:
        self.aborted = False

    async def execute(self, sql: str, *args: Any) -> str:
        if self.aborted:
            raise RuntimeError("current transaction is aborted")
        self.aborted = True
        raise RuntimeError("the outbox refused the row")

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        before = self.aborted
        try:
            yield
        except BaseException:
            self.aborted = before
            raise


async def test_a_refused_widening_record_leaves_the_callers_transaction_to_commit(
    journal: Journal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the caller's transaction a widening record's insert runs under a savepoint: a
    refused one rolls back to it, so the transaction still commits the change."""
    monkeypatch.setattr(governance_journal, "record", RECORD)
    monkeypatch.setattr(governance_outbox, "insert_pg", INSERT_PG)
    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "postgres")
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([]))
    conn = _Transaction()
    out = await governance_journal.governed_write(
        "loom.namespace_grants", [_grant()], journal.write("kept"), pg_conn=conn
    )
    assert out == "kept" and journal.effects() == ["write"]
    assert not conn.aborted
    assert governance_journal.FAILED["widening_after_write"] == 1


@pytest.mark.parametrize(
    "owner",
    [
        "x" * (governance_journal.TEXT_RECORD_MAX + 1),
        {"title": "Quarterly plan"},  # a content key
    ],
)
async def test_a_value_a_body_cannot_hold_is_recorded_by_its_digest(
    journal: Journal, monkeypatch: pytest.MonkeyPatch, owner: Any
) -> None:
    stored = {"org": "acme", "namespace": "team", "owner_email": "ada@example.com"}
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([stored]))
    await governance_journal.governed_write(
        "loom.namespaces", [{**stored, "owner_email": owner}], journal.write()
    )
    (change,) = journal.changes("restrictive")
    text = json.dumps(owner, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert _entry(change)["fields"]["owner_email"] == {
        "old": "ada@example.com",
        "new_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "new_length": len(text),
    }


async def test_a_key_holding_a_lone_surrogate_is_recorded(journal: Journal) -> None:
    """A cutoff of a subject holding half a UTF-16 pair records its row before the write,
    the key escaped in the stored body (`canonical`)."""
    row = {"jti": "\x00cutoff:ada\ud800", "issued_before": NOW, "revoked_by": "cli"}
    await governance_journal.governed_write(
        "loom.revoked_tokens", [row], journal.write(), stored=[]
    )
    assert journal.effects() == ["restrictive", "write"]
    (change,) = journal.changes("restrictive")
    assert _entry(change)["key"] == {"jti": row["jti"]}
    assert '"\\u0000cutoff:ada\\ud800"' in governance_journal.canonical(change.body)


async def test_with_no_journal_store_nothing_is_read_or_recorded(
    journal: Journal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(governance_journal, "outbox_store", lambda: None)
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([_grant()]))
    await governance_journal.governed_write(
        "loom.namespace_grants", [_grant(status="revoked")], journal.write()
    )
    assert journal.reads == [] and journal.effects() == ["write"]


async def test_sets_updates_the_stored_rows(
    journal: Journal, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = {**_grant(), "pg_only_lookup": "x"}
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([held]))
    await governance_journal.governed_write(
        "loom.namespace_grants",
        [{"org": "acme", "namespace": "team", "subject": "user:ada@example.com"}],
        journal.write(),
        sets={"role": "viewer"},
    )
    assert journal.effects() == ["restrictive", "write"]
    assert _entry(journal.log[0][1])["fields"] == {"role": {"old": "writer", "new": "viewer"}}
    assert not governance_journal.bypasses()


async def test_a_stored_reader_replaces_the_table_read(
    journal: Journal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([]))

    async def held() -> list[dict[str, Any]]:
        return [_grant()]

    await governance_journal.governed_write(
        "loom.namespace_grants", [_grant(role="admin")], journal.write(), stored=held
    )
    assert journal.reads == [] and journal.effects() == ["write", "widening"]


async def test_a_statement_field_must_be_ordinary(journal: Journal, strict_guard: None) -> None:
    await governance_journal.governed_write(
        "loom.blacklist", (), journal.write(), fields=("hit_count", "last_hit_at")
    )
    with pytest.raises(KeyError):
        await governance_journal.governed_write(
            "loom.blacklist", (), journal.write(), fields=("tombstoned_at",)
        )


# -- values a rule does not list ----------------------------------------------------------


def _source(**kw: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "team",
        "name": "drive",
        "access": "namespace",
        "active": True,
        "version": 1,
        **kw,
    }


async def test_a_value_its_rule_does_not_list_is_counted_and_raises_under_strict(
    journal: Journal, strict_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([_source()]))
    with (
        ch.query_tag("worker.example_pass"),
        pytest.raises(KeyError, match="access value 'elsewhere' is not listed"),
    ):
        await governance_journal.governed_write(
            "loom.knowledge_sources", [_source(access="elsewhere", version=2)], journal.write()
        )
    assert journal.effects() == []
    assert governance_journal.bypasses() == [
        {
            "kind": "unclassified",
            "table": "loom.knowledge_sources",
            "field": "access",
            "value": "elsewhere",
            "site": "worker.example_pass",
            "count": 1,
        }
    ]


async def test_outside_strict_a_value_its_rule_does_not_list_is_written_with_no_record(
    journal: Journal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard never refuses: the write commits, the field writes no record, the others
    of the change record as ever, and the value is counted."""
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([_source()]))
    changed = _source(access="elsewhere", active=False, version=2)
    out = await governance_journal.governed_write(
        "loom.knowledge_sources", [changed], journal.write()
    )
    assert out == "written" and journal.effects() == ["restrictive", "write"]
    assert _entry(journal.changes("restrictive")[0])["fields"] == {"active": {"new": False}}
    assert [(e["field"], e["value"], e["count"]) for e in governance_journal.bypasses()] == [
        ("access", "elsewhere", 1)
    ]


async def test_a_value_listed_with_none_records_and_counts_nothing(
    journal: Journal, strict_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    invite = {
        "org": "acme",
        "namespace": "team",
        "invite_id": "inv-1",
        "email": "ada@example.com",
        "role": "viewer",
        "state": "open",
        "expires_at": NOW,
        "version": 1,
    }
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([invite]))
    accepted = {**invite, "state": "accepted", "version": 2}
    await governance_journal.governed_write("loom.namespace_invites", [accepted], journal.write())
    assert journal.effects() == ["write"] and not governance_journal.bypasses()


async def test_an_unclassified_field_is_counted_with_no_value(
    journal: Journal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A field in neither list and a write-once column changed in place name no value."""
    entry = {
        "org": "acme",
        "namespace": "team",
        "entry_id": "e-1",
        "email_sha256": "ab" * 32,
        "state": "active",
        "version": 1,
    }
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([_grant()]))
    await governance_journal.governed_write(
        "loom.namespace_grants", [_grant(surprise=1, version=2)], journal.write()
    )
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([entry]))
    await governance_journal.governed_write(
        "loom.speaker_suppressions",
        [{**entry, "email_sha256": "cd" * 32, "version": 2}],
        journal.write(),
    )
    assert [(e["table"], e["field"], e["value"]) for e in governance_journal.bypasses()] == [
        ("loom.namespace_grants", "surprise", ""),
        ("loom.speaker_suppressions", "email_sha256", ""),
    ]


# -- bounded bodies -----------------------------------------------------------------------


async def test_a_large_group_change_is_paged_into_bounded_records(
    journal: Journal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """600 members removed and 600 added: each effect's member list in pages, every body
    within BODY_MAX_IDS and BODY_MAX_BYTES, and every member in one page."""
    gone = [f"user:person{i:04d}.long-name@example.com" for i in range(600)]
    came = [f"user:joiner{i:04d}.long-name@example.com" for i in range(600)]
    group = {"org": "acme", "group_id": "g-1", "deleted": 0, "version": 1}
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([{**group, "members": gone}]))
    await governance_journal.governed_write(
        "loom.principal_groups", [{**group, "members": came, "version": 2}], journal.write()
    )
    for effect, side, members in (("restrictive", "removed", gone), ("widening", "added", came)):
        changes = journal.changes(effect)
        assert len(changes) > 1 and {c.filed_on for c in changes} == {"org"}
        paged = [
            member
            for c in changes
            for row in c.body["rows"]
            for member in row["fields"]["members"][side]
        ]
        assert sorted(paged) == members
    widening = journal.changes("widening")
    assert len({c.record_id for c in widening}) == len(widening)  # one id per page


async def test_a_large_keep_out_entry_carries_its_long_values_by_digest(
    journal: Journal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([]))
    entry = {
        "org": "acme",
        "namespace": "team",
        "entry_id": "e-1",
        "erasure_id": "12345678-1234-5678-1234-567812345678",
        "selected": {f"turn-{i:04d}": "ab" * 32 for i in range(1000)},
        "kept_titles": [f"title-{i:04d}" for i in range(1000)],
        "state": "active",
        "version": 1,
    }
    await governance_journal.governed_write("loom.speaker_suppressions", [entry], journal.write())
    (change,) = journal.changes("restrictive")
    row = _entry(change)["fields"]["row"]["row"]
    assert row["selected"]["length"] == 1000 and row["kept_titles"]["length"] == 1000
    assert row["erasure_id"] == entry["erasure_id"]
    assert len(json.dumps(change.body)) < governance_journal.BODY_MAX_BYTES


# -- runtime overrides --------------------------------------------------------------------


async def test_an_override_compares_with_the_deployment_default(
    journal: Journal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first override and a clear compare with the default the writer passes, so a
    raise records only a widening and a clear back down only a restriction."""
    from server.core import runtime_overrides as ro

    monkeypatch.setattr(governance_journal, "_stored", journal.stored([]))

    async def store(kind: str, key: tuple[str, ...], value: str, **kw: Any) -> int:
        journal.log.append(("write", None))
        return 1

    monkeypatch.setattr(ro, "_store", store)
    await ro.put(ro.TENANT_QUOTA, ("acme", "chunks"), {"limit": 500}, default={"limit": 100})
    assert journal.effects() == ["write", "widening"]
    (change,) = journal.changes("widening")
    assert (change.org, change.namespace, change.filed_on) == ("acme", "", "org")
    assert _entry(change)["fields"] == {"value": {"old": 100, "new": 500}}
    journal.log.clear()
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([_quota(500)]))
    await ro.clear(ro.TENANT_QUOTA, ("acme", "chunks"), default={"limit": 100})
    assert journal.effects() == ["restrictive", "write"]


def _quota(limit: int) -> dict[str, Any]:
    return {
        "kind": "tenant.quota",
        "key": '["acme", "chunks"]',
        "value": json.dumps({"limit": limit}),
        "deleted": 0,
    }


# -- the Postgres transaction and the org admin rule --------------------------------------


class _Conn:
    def __init__(self, live: list[str]) -> None:
        self.live = live
        self.statements: list[str] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return [{"subject": s} for s in self.live]

    async def fetchval(self, sql: str, *args: Any) -> datetime:
        self.statements.append(sql)
        return NOW


@pytest.fixture
def postgres_admins(journal: Journal, monkeypatch: pytest.MonkeyPatch) -> Any:
    """org_admins under the Postgres authority, its transaction's connection returned."""
    stored = {"org": "acme", "subject": "user:ada", "granted_at": NOW, "revoked_at": None}
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([stored]))
    monkeypatch.setattr(org_admins, "local", lambda: False)

    def use(live: list[str]) -> _Conn:
        conn = _Conn(live)

        @contextlib.asynccontextmanager
        async def transaction() -> AsyncIterator[_Conn]:
            yield conn

        monkeypatch.setattr(org_admins.pg, "transaction", transaction)
        return conn

    return use


async def test_a_revocation_is_recorded_in_its_transaction(
    journal: Journal, postgres_admins: Any
) -> None:
    conn = postgres_admins(["user:ada", "user:bo"])
    assert await org_admins.revoke("acme", "user:ada", keep_one=True) == NOW
    assert journal.reads == [conn] and journal.conns == [conn]
    (change,) = journal.changes("restrictive")
    assert _entry(change)["fields"] == {"revoked_at": {"set": True}}
    assert len(conn.statements) == 1


async def test_a_refused_last_admin_revocation_leaves_no_record(
    journal: Journal, postgres_admins: Any
) -> None:
    conn = postgres_admins(["user:ada"])
    with pytest.raises(PreconditionFailedError):
        await org_admins.revoke("acme", "user:ada", keep_one=True)
    assert journal.log == [] and conn.statements == []


# -- namespace rows -----------------------------------------------------------------------


def _ns(**kw: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "team",
        "title": "Team",
        "visibility": "public",
        "requires_approval": 0,
        **kw,
    }


@pytest.fixture
def registry_heads(journal: Journal, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`namespace_rows` under the Postgres authority: the head rows its edit locks, by
    name, and the transaction's connection under `conn`."""
    from server.auth import namespace_rows
    from server.core import grant_cache, pg_registry

    conn = object()
    heads: dict[str, Any] = {"conn": conn}

    @contextlib.asynccontextmanager
    async def writing() -> AsyncIterator[Any]:
        yield SimpleNamespace(conn=conn)

    async def fetch(on: Any, org: str, namespace: str, *, lock: bool = False) -> Any:
        assert on is conn and lock
        return heads.get(namespace)

    async def put(
        w: Any, rows: Any, *, grants: bool = False, keep_date: bool = False
    ) -> dict[str, list[int]]:
        assert not keep_date  # a writer's edit, dated by the clock
        journal.log.append(("write", None))
        return {}

    monkeypatch.setattr(namespace_rows, "pg", SimpleNamespace(enabled=lambda: True))
    monkeypatch.setattr(grant_cache, "writing", writing)
    monkeypatch.setattr(pg_registry, "fetch", fetch)
    monkeypatch.setattr(pg_registry, "put", put)
    monkeypatch.setattr(governance_journal, "_stored", journal.stored([]))
    return heads


async def test_an_edit_is_compared_with_the_head_row_it_locked(
    journal: Journal, registry_heads: dict[str, Any]
) -> None:
    """Another writer made the namespace private after the caller read it: a title edit
    commits the locked row's visibility, so it records nothing; a visibility edit records
    in the edit's transaction, with no read of its own."""
    from server.auth import namespace_rows

    registry_heads["team"] = _ns(visibility="private")
    written = await namespace_rows.write(
        "acme", [_ns(title="Renamed")], edit=lambda held: held and {**held, "title": "Renamed"}
    )
    assert written == [_ns(visibility="private", title="Renamed")]
    assert journal.effects() == ["write"]

    registry_heads["team"] = _ns()
    await namespace_rows.write(
        "acme",
        [_ns(visibility="private")],
        edit=lambda held: held and {**held, "visibility": "private"},
    )
    assert journal.effects() == ["write", "restrictive", "write"]
    assert journal.conns == [registry_heads["conn"]] and journal.reads == []


async def test_an_autoregistration_records_only_a_name_with_no_row(
    journal: Journal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An autoregistered row lands below a stored row, so only the name with none records."""
    from server.auth import namespace_rows

    class Client:
        async def insert(self, table: str, rows: Any, settings: Any = None) -> None:
            journal.log.append(("write", None))

    monkeypatch.setattr(governance_journal, "_stored", journal.stored([_ns()]))
    rows = [_ns(visibility="private"), _ns(namespace="new")]
    await namespace_rows.write("acme", rows, autoregister=True, ch=Client())
    assert journal.effects() == ["write", "widening"]
    (change,) = journal.changes("widening")
    assert [e["key"]["namespace"] for e in change.body["rows"]] == ["new"]
