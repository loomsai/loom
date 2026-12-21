"""A read of one key under the wildcard agent `*` keeps a named user and session, as the
bulk read does (`get_many_by_keys`): '-' and '*' open the axis. ClickHouse, the Postgres
authority and the in-process store answer alike, and every op that reads one key under
`*` reads its source that way."""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import pg
from server.core.errors import ValidationError
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory import store as memory_repo
from server.memory.api.models_crud import (
    MemoryGetInput,
    MemoryRestoreInput,
    MemoryTouchInput,
    MemoryUnpinInput,
)
from server.memory.api.models_lifecycle import (
    MemoryCopyToInput,
    MemoryEvidenceInput,
    MemoryPromoteInput,
    MemoryProvenanceInput,
)
from server.memory.api.models_move import MemoryMoveInput
from server.memory.api.models_temporal import MemoryOutcomeInput
from server.memory.app import copy_ops, evidence_reads, handlers, move, ops, promote, restore
from server.memory.domain.head_row import TYPED_HEAD_FIELDS
from server.memory.store import Identity, MemoryRow, history, pg_memory, reads
from server.operations.base import Role
from tests.unit.memory_store import MemoryStore

Read = Callable[[Identity], Awaitable[MemoryRow | None]]


@pytest.fixture
def table() -> MemoryStore:
    """Key `k` of o/A, written by alice and then by bob, under other agents and sessions."""
    store = MemoryStore()
    for version, (agent, user, session) in enumerate(
        [("a", "alice", "s1"), ("b", "bob", "s2")], start=1
    ):
        store.insert(
            "memory",
            [
                {
                    "org": "o",
                    "namespace": "A",
                    "agent": agent,
                    "user_id": user,
                    "session_id": session,
                    "memory_key": "k",
                    "memory_type": "semantic",
                    "value": f"{user}'s note",
                    "source_resource_id": f"res-{user}",
                    "version": version,
                    "requires_review": 0,
                }
            ],
        )
    return store


class _CH:
    """loom.memory FINAL for a point read: the rows equal to every bound
    `column = {param:String}` of the statement, the newest version first."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    async def query_one(self, sql: str, params: dict[str, Any], **_: Any) -> Any:
        binds = re.findall(r"(\w+) = \{(\w+):String\}", sql)
        hits = [r for r in self.store.final().values() if all(r[c] == params[p] for c, p in binds)]
        hit = max(hits, key=lambda r: int(r["version"]), default=None)
        return None if hit is None else {**hit, "value_text": hit["value"]}

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
        hit = await self.query_one(sql, params)
        return [] if hit is None else [hit]


def _pg_fetchrow(store: MemoryStore) -> Callable[..., Awaitable[Any]]:
    """loom.memory_current for a head read: the heads equal to every bound `column = $n`,
    the newest version first, as the counted record `head_by_key` decodes."""

    async def fetchrow(sql: str, *args: Any) -> Any:
        binds = re.findall(r"(\w+) = \$(\d+)", sql)
        hits = [
            r for r in store.final().values() if all(r[c] == args[int(n) - 1] for c, n in binds)
        ]
        hit = max(hits, key=lambda r: int(r["version"]), default=None)
        if hit is None:
            return None
        return {
            **{col: hit.get(col, "") for col in TYPED_HEAD_FIELDS},
            "row": pg_memory.encode_row(hit),
            "folded_evidence": None,
            "folded_recall": None,
            "folded_recalled_at": None,
        }

    return fetchrow


def _reader(backend: str, store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> Read:
    monkeypatch.setattr(pg, "enabled", lambda: backend == "postgres")
    monkeypatch.setattr(pg, "fetchrow", _pg_fetchrow(store))
    if backend == "in_process":
        return lambda identity: store.get_by_key(identity, "k", scope=WHOLE_NAMESPACE)
    return lambda identity: reads.get_by_key(identity, "k", ch=_CH(store), scope=WHOLE_NAMESPACE)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["clickhouse", "postgres", "in_process"])
@pytest.mark.parametrize(
    ("user_id", "session_id", "holder"),
    [
        ("alice", "-", "alice"),
        ("-", "s1", "alice"),
        ("alice", "s1", "alice"),
        ("alice", "s2", None),
        # The defaults and '*' open the axes: the newest row of the key answers, as before.
        ("-", "-", "bob"),
        ("*", "*", "bob"),
    ],
)
async def test_a_wildcard_agent_read_keeps_a_named_user_and_session(
    monkeypatch: pytest.MonkeyPatch,
    table: MemoryStore,
    backend: str,
    user_id: str,
    session_id: str,
    holder: str | None,
) -> None:
    read = _reader(backend, table, monkeypatch)
    row = await read(
        Identity(org="o", namespace="A", agent="*", user_id=user_id, session_id=session_id)
    )
    assert (row.user_id if row is not None else None) == holder


@pytest.mark.asyncio
async def test_a_wildcard_agent_read_serves_a_live_row_under_a_newer_retired_one(
    table: MemoryStore,
) -> None:
    """bob's row, the key's newest, was retired: the `*` read answers alice's live row,
    in process as ClickHouse orders it (`WILDCARD_KEY_ORDER`, checked against a real
    server in tests/integration/test_memory_get_served_row.py); bob's own read still
    answers his row."""
    bob = next(r for r in table.final().values() if r["user_id"] == "bob")
    table.insert("memory", [{**bob, "version": 3, "status": "superseded"}])
    wide = Identity(org="o", namespace="A", agent="*", user_id="-", session_id="-")
    row = await table.get_by_key(wide, "k", scope=WHOLE_NAMESPACE)
    assert row is not None and (row.user_id, row.status) == ("alice", "active")
    own = Identity(org="o", namespace="A", agent="b", user_id="bob", session_id="s2")
    theirs = await table.get_by_key(own, "k", scope=WHOLE_NAMESPACE)
    assert theirs is not None and (theirs.version, theirs.status) == (3, "superseded")

    sql: list[str] = []

    class _Statements(_CH):
        async def query_one(self, statement: str, params: dict[str, Any], **kw: Any) -> Any:
            sql.append(statement)
            return await super().query_one(statement, params, **kw)

    for identity in (wide, own):
        await reads.get_by_key(identity, "k", ch=_Statements(table), scope=WHOLE_NAMESPACE)
    assert f"ORDER BY {reads.WILDCARD_KEY_ORDER}" in sql[0]
    assert "ORDER BY" not in sql[1]


_ALICE: dict[str, Any] = {"org": "o", "namespace": "A", "agent": "*", "user_id": "alice"}


class _Read(Exception):
    """The source row a handler read, raised to stop it there."""

    def __init__(self, row: MemoryRow | None) -> None:
        self.row = row


@pytest.fixture
def source_read(monkeypatch: pytest.MonkeyPatch, table: MemoryStore) -> Any:
    """`memory_repo.get_by_key` answered by the in-process store, raising the first row
    it reads; the caller is an admin of A and B. The read's identity alone picks the row,
    whatever scope the handler reads with."""

    async def _get(identity: Identity, memory_key: str, **_: Any) -> None:
        raise _Read(await table.get_by_key(identity, memory_key, scope=WHOLE_NAMESPACE))

    async def _plain(org: str, namespace: str) -> bool:
        return False

    monkeypatch.setattr(memory_repo, "get_by_key", _get)
    monkeypatch.setattr("server.core.ch.get_client", lambda: object())
    monkeypatch.setattr(handlers, "get_client", lambda: object())
    monkeypatch.setattr("server.auth.authz.may_be_restricted", _plain)
    set_current_auth(
        AuthInfo(
            subject="alice",
            org="o",
            namespaces=("A", "b"),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    yield
    set_current_auth(None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("source_read")
@pytest.mark.parametrize(
    "call",
    [
        lambda: handlers.handle_memory_get(
            MemoryGetInput(org="o", namespace="A", agent="*", user_id="alice", memory_key="k")
        ),
        lambda: copy_ops.handle_memory_copy_to(
            MemoryCopyToInput(
                from_org="o",
                from_namespace="A",
                memory_key="k",
                to_namespace="b",
                from_user_id="alice",
            )
        ),
        lambda: promote.handle_memory_promote(MemoryPromoteInput(**_ALICE, memory_key="k")),
        lambda: ops.handle_memory_outcome(
            MemoryOutcomeInput(**_ALICE, memory_key="k", outcome="positive")
        ),
        lambda: handlers.handle_memory_touch(
            MemoryTouchInput(**_ALICE, memory_key="k", ttl_seconds=60)
        ),
        lambda: handlers.handle_memory_unpin(MemoryUnpinInput(**_ALICE, memory_key="k")),
        lambda: evidence_reads.handle_memory_provenance(
            MemoryProvenanceInput(**_ALICE, memory_key="k")
        ),
    ],
    ids=[
        "memory.get",
        "memory.copy_to",
        "memory.promote",
        "memory.outcome",
        "memory.touch",
        "memory.unpin",
        "memory.provenance",
    ],
)
async def test_a_source_named_by_user_under_any_agent_is_that_users_row(
    call: Callable[[], Awaitable[Any]],
) -> None:
    """bob wrote the key after alice: a call naming alice under any agent reads hers."""
    with pytest.raises(_Read) as read:
        await call()
    assert read.value.row is not None and read.value.row.user_id == "alice"


@pytest.mark.asyncio
async def test_a_get_or_delete_under_another_agent_and_session_reaches_the_users_row(
    monkeypatch: pytest.MonkeyPatch, table: MemoryStore
) -> None:
    """A get, an unpin or a delete names a key, not the identity that wrote it: an
    exact-identity miss falls back to the caller's user under any agent and any session."""
    from server.memory.api.models_crud import MemoryDeleteInput
    from tests.unit.memory_store import wire_memory_store

    wire_memory_store(monkeypatch, table)
    other = {"org": "o", "namespace": "A", "agent": "c", "user_id": "alice", "session_id": "s9"}
    row = await handlers.readable_version(MemoryGetInput(**other, memory_key="k"))
    assert row is not None and (row.agent, row.session_id) == ("a", "s1")
    unpinned = await handlers.handle_memory_unpin(MemoryUnpinInput(**other, memory_key="k"))
    assert unpinned.reason == "not_pinned"  # found, and not pinned
    out = await handlers.handle_memory_delete(MemoryDeleteInput(**other, memory_key="k"))
    assert out.tombstoned and table.head(memory_key="k", user_id="alice")["tombstoned_at"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("user_id", "holder"), [("alice", ("a", "alice")), ("-", None)])
async def test_the_evidence_fallback_under_one_agent_reads_no_other_agents_row(
    table: MemoryStore, user_id: str, holder: tuple[str, str] | None
) -> None:
    """memory.evidence under a concrete agent and session `*` reads the key's head under
    that agent and user, `-` as written: agent b's newer rows, one alice's and one with no
    user, are never served."""
    for version, (user, session) in enumerate([("alice", "s3"), ("-", "s4")], start=3):
        row = {**table.head(memory_key="k", user_id="bob"), "user_id": user}
        table.insert("memory", [{**row, "session_id": session, "version": version}])
    asked = MemoryEvidenceInput(
        org="o", namespace="A", agent="a", user_id=user_id, session_id="*", memory_key="k"
    )
    hit = await evidence_reads._key_head(_CH(table), asked, WHOLE_NAMESPACE)
    assert ((hit["agent"], hit["user_id"]) if hit is not None else None) == holder


class _Versions:
    """loom.memory_versions for a history listing: every version equal to each bound
    `column = {param:String}` of the statement, newest first."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
        binds = set(re.findall(r"(\w+) = \{(\w+):String\}", sql))
        rows = [r for r in self.store.versions if all(r[c] == params[p] for c, p in binds)]
        return sorted(rows, key=lambda r: -int(r["version"]))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_id", "session_id", "writers"),
    [
        ("alice", "-", ["alice"]),
        ("-", "s2", ["bob"]),
        ("alice", "s2", []),
        ("-", "-", ["bob", "alice"]),
        ("*", "*", ["bob", "alice"]),
    ],
)
async def test_a_history_under_any_agent_lists_the_named_users_revisions(
    table: MemoryStore, user_id: str, session_id: str, writers: list[str]
) -> None:
    """memory.history under `*` lists the revisions of the user and the session it names,
    the rows a read of the key at another time serves."""
    wild = Identity(org="o", namespace="A", agent="*", user_id=user_id, session_id=session_id)
    listed = await history.list_history(wild, "k", scope=WHOLE_NAMESPACE, ch=_Versions(table))
    assert [v.user_id for v in listed] == writers


@pytest.mark.asyncio
async def test_an_evidence_read_under_any_agent_lists_the_named_users_links(
    monkeypatch: pytest.MonkeyPatch, table: MemoryStore
) -> None:
    """The key's belief-source links are keyed on the key, which bob's row shares: a read
    of alice's row lists the links of her row alone."""
    mine = str(table.head(memory_key="k", user_id="alice")["memory_id"])
    theirs = str(table.head(memory_key="k", user_id="bob")["memory_id"])

    class _Links:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
            if "memory_belief_sources" not in sql:
                return []
            links = [
                {"eid": "e-alice", "memory_id": mine, "support_type": "extracted_from"},
                {"eid": "e-bob", "memory_id": theirs, "support_type": "extracted_from"},
            ]
            return [x for x in links if x["memory_id"] == params.get("mid", x["memory_id"])]

    async def _get(identity: Identity, memory_key: str, **kw: Any) -> MemoryRow | None:
        return await table.get_by_key(identity, memory_key, scope=kw["scope"])

    monkeypatch.setattr(memory_repo, "get_by_key", _get)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _Links())
    out = await evidence_reads.handle_memory_evidence(MemoryEvidenceInput(**_ALICE, memory_key="k"))
    assert out.memory_id == mine and [it.evidence_id for it in out.items] == ["e-alice"]


@pytest.mark.asyncio
async def test_provenance_reads_the_source_resource_of_the_row_it_resolved(
    monkeypatch: pytest.MonkeyPatch, table: MemoryStore
) -> None:
    """The source resource is the resolved row's own: a token kept to alice reads hers,
    not bob's newer one, with no read of the key beside it."""

    class _Edges:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
            return []  # no authored edges

    async def _get(identity: Identity, memory_key: str, **kw: Any) -> MemoryRow | None:
        return await table.get_by_key(identity, memory_key, scope=kw["scope"])

    alice_only = ReadFilters(scope="own_user", user_id="alice", session_id=None)
    monkeypatch.setattr(evidence_reads, "request_scope", lambda: alice_only)
    monkeypatch.setattr(memory_repo, "get_by_key", _get)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _Edges())
    out = await evidence_reads.handle_memory_provenance(
        MemoryProvenanceInput(**_ALICE, memory_key="k")
    )
    assert out.found and out.source_resource_id == "res-alice"


@pytest.mark.asyncio
async def test_a_no_user_get_from_another_session_is_told_which_user_holds_the_key(
    monkeypatch: pytest.MonkeyPatch, table: MemoryStore
) -> None:
    """The lookup that names the user a key is live under reads any session: a caller in
    another session that named no user is still told."""

    async def _get(identity: Identity, memory_key: str, **kw: Any) -> MemoryRow | None:
        return await table.get_by_key(identity, memory_key, scope=kw["scope"])

    monkeypatch.setattr(memory_repo, "get_by_key", _get)
    caller = Identity(org="o", namespace="A", agent="c", user_id="-", session_id="s9")
    assert await handlers._held_by_another_user(caller, "k") == "bob"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("op", "call"),
    [
        (
            "memory.restore",
            lambda: restore.handle_memory_restore(MemoryRestoreInput(**_ALICE, memory_key="k")),
        ),
        (
            "memory.move",
            lambda: move.handle_memory_move(MemoryMoveInput(**_ALICE, from_key="k", to_key="k2")),
        ),
    ],
    ids=["memory.restore", "memory.move"],
)
async def test_a_restore_or_move_under_any_agent_is_refused(
    op: str, call: Callable[[], Awaitable[Any]]
) -> None:
    """Both write under the row they read, whoever wrote it: each names one agent."""
    with pytest.raises(ValidationError, match=re.escape(f"{op} needs a concrete agent, not '*'")):
        await call()


@pytest.mark.asyncio
async def test_a_delete_under_any_agent_in_a_named_session_names_that_session(
    monkeypatch: pytest.MonkeyPatch, table: MemoryStore
) -> None:
    """Under the `*` agent a named session narrows the delete's read, and the answer says
    which session held no row; alice's row in another session stays live."""
    from server.memory.api.models_crud import MemoryDeleteInput
    from tests.unit.memory_store import wire_memory_store

    wire_memory_store(monkeypatch, table)
    out = await handlers.handle_memory_delete(
        MemoryDeleteInput(**_ALICE, session_id="s9", memory_key="k")
    )
    assert not out.found and out.next == (
        "Nothing deleted. No live row of this key for user_id 'alice', under any agent in "
        "session_id 's9' (deleted already, or never written)."
    )
    assert table.head(memory_key="k", user_id="alice")["tombstoned_at"] is None


@pytest.mark.asyncio
async def test_a_no_user_delete_in_a_named_session_hints_only_a_user_it_could_delete(
    monkeypatch: pytest.MonkeyPatch, table: MemoryStore
) -> None:
    """Under the `*` agent the hint reads the session the delete read and says so: bob's
    row in another session is not named, and once bob holds one in `s9` beside a no-user
    row in `s2`, the hint names `s9`, and resending with his user_id deletes that row
    alone."""
    from server.memory.api.models_crud import MemoryDeleteInput
    from tests.unit.memory_store import wire_memory_store

    wire_memory_store(monkeypatch, table)
    in_s9 = {"org": "o", "namespace": "A", "agent": "*", "session_id": "s9", "memory_key": "k"}
    out = await handlers.handle_memory_delete(MemoryDeleteInput(**in_s9))
    assert out.next == (
        "Nothing deleted. No live row of this key without a user_id, under any agent in "
        "session_id 's9' (deleted already, or never written)."
    )
    bobs = table.head(memory_key="k", user_id="bob")
    table.insert(
        "memory",
        [
            {**bobs, "memory_id": str(uuid.uuid4()), "user_id": "-", "version": 3},
            {**bobs, "memory_id": str(uuid.uuid4()), "session_id": "s9", "version": 4},
        ],
    )
    out = await handlers.handle_memory_delete(MemoryDeleteInput(**in_s9))
    assert out.next == (
        "Nothing deleted. No live, unexpired row of this key without a user_id in session_id "
        "'s9'; it is live there under user_id 'bob'."
    )
    out = await handlers.handle_memory_delete(MemoryDeleteInput(**in_s9, user_id="bob"))
    assert out.tombstoned
    assert table.head(memory_key="k", user_id="bob", session_id="s9")["tombstoned_at"]
    for user in ("bob", "-"):
        assert table.head(memory_key="k", user_id=user, session_id="s2")["tombstoned_at"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", ["-", "*"])
async def test_a_no_user_delete_in_no_session_hints_the_user_in_any_session(
    monkeypatch: pytest.MonkeyPatch, table: MemoryStore, session_id: str
) -> None:
    """A no-user delete under the `*` agent that names no session (`-` or `*`) read every
    session, so its hint does too: bob's row in `s2` is named, with no session. Every read
    the delete makes, the hint's included, is strong, so a replica's version from before a
    delete just made is not named."""
    from server.memory.api.models_crud import MemoryDeleteInput
    from tests.unit.memory_store import wire_memory_store

    wire_memory_store(monkeypatch, table)
    strong: list[bool] = []
    read = memory_repo.get_by_key

    async def _read(identity: Identity, memory_key: str, **kw: Any) -> MemoryRow | None:
        strong.append(kw.get("strong", False))
        return await read(identity, memory_key, **kw)

    monkeypatch.setattr(memory_repo, "get_by_key", _read)
    out = await handlers.handle_memory_delete(
        MemoryDeleteInput(org="o", namespace="A", agent="*", session_id=session_id, memory_key="k")
    )
    assert out.next == (
        "Nothing deleted. No live, unexpired row of this key without a user_id; it is live "
        "under user_id 'bob'."
    )
    assert strong == [True, True]


@pytest.mark.asyncio
async def test_an_evidence_read_under_one_agent_and_any_session_lists_that_rows_links(
    monkeypatch: pytest.MonkeyPatch, table: MemoryStore
) -> None:
    """memory.evidence under agent `a` and session `*`: the exact read misses, the
    fallback reads alice's row under agent a, not agent b's newer row of hers, and the
    links listed are that row's."""
    bobs = table.head(memory_key="k", user_id="bob")
    table.insert("memory", [{**bobs, "user_id": "alice", "session_id": "s3", "version": 3}])
    mine = str(table.head(memory_key="k", agent="a")["memory_id"])
    links = [
        {"eid": "e-alice", "memory_id": mine, "support_type": "extracted_from"},
        {"eid": "e-bob", "memory_id": str(bobs["memory_id"]), "support_type": "extracted_from"},
    ]

    class _Reads(_CH):
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
            if "memory_belief_sources" in sql:
                return [x for x in links if x["memory_id"] == params["mid"]]
            if "FROM loom.memory FINAL" in sql:
                hit = await self.query_one(sql, params)
                return [] if hit is None else [{**hit, "mid": str(hit["memory_id"])}]
            return []

    async def _get(identity: Identity, memory_key: str, **kw: Any) -> MemoryRow | None:
        return await table.get_by_key(identity, memory_key, scope=kw["scope"])

    monkeypatch.setattr(memory_repo, "get_by_key", _get)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _Reads(table))
    out = await evidence_reads.handle_memory_evidence(
        MemoryEvidenceInput(
            org="o", namespace="A", agent="a", user_id="alice", session_id="*", memory_key="k"
        )
    )
    assert out.found and out.memory_id == mine
    assert [it.evidence_id for it in out.items] == ["e-alice"]
