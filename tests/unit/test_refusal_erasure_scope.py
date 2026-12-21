"""An unfinished erasure holds back only the intake it may reach.

A namespace erasure waits out writes to its own namespaces: its policy read, its Postgres
locks and its ClickHouse stripes name that scope. A user erasure's policy read and
ClickHouse stripes hold the whole organization, since its refusals also bind writers its
capture finds only as it runs (`erased_identity`); a page of its Postgres step holds back
only the writes of its user and of the namespaces of its cut. A user erasure's status step
writes past that erasure and the erasures of other users than the rows' (`within_erasure`).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import asyncpg
import pytest

from server.core import pg
from server.core.errors import BackendUnavailableError, ValidationError
from server.memory.store import refusals
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

_ROW = refusals.content_policy_row(
    {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "memory_key": "k"},
    "User drinks green tea.",
)


class _Ledger:
    """A Postgres connection whose policy read lists the given unfinished erasures and
    no refusal scope that holds a row, so a check sends no other statement."""

    def __init__(self, *erasures: tuple[str, str]) -> None:
        self.erasures = erasures

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "loom.erasure_ledger" in sql and "LIMIT $6" in sql
        assert "CASE scope_type WHEN 'namespace' THEN scope_value = $2" in sql
        assert args[:3] == ("o", "n", ["u"]) and args[5] == refusals._ERASURE_ROWS
        return [{"units": -1, "erasure_type": t, "erasure_value": v} for t, v in self.erasures]


@pytest.mark.parametrize(
    ("erasures", "waits"),
    [
        ([], False),
        ([("namespace", "other")], False),
        ([("namespace_list", '["other"]')], False),
        ([("namespace", "n")], True),
        ([("namespace_list", '{"namespaces": ["other", "n"]}')], True),
        ([("user_id", "someone-else")], True),
        ([("namespace_list", "[")], True),
        ([("namespace_list", f'["other-{i}"]') for i in range(refusals._ERASURE_ROWS)], True),
    ],
)
async def test_the_postgres_policy_read_waits_only_for_an_erasure_that_may_reach_the_write(
    erasures: list[tuple[str, str]], waits: bool
) -> None:
    conn = _Ledger(*erasures)
    if waits:
        # Its own class: a sender holds back only that scope and counts no attempt.
        with pytest.raises(
            refusals.ErasureUnfinished, match="waits for an unfinished erasure that may reach it"
        ):
            await refusals.check_postgres(conn, [_ROW])
    else:
        await refusals.check_postgres(conn, [_ROW])


@pytest.mark.parametrize(
    ("erasures", "whole"),
    [
        ([("session", '{"namespace": "n", "session_id": "s1"}')], False),
        ([("session", '{"namespace": "n", "session_id": "s1"}'), ("namespace", "n")], True),
        ([("user_id", "someone-else")], True),
        ([("session", "{")], True),
        ([("namespace_list", f'["other-{i}"]') for i in range(refusals._ERASURE_ROWS)], True),
    ],
)
def test_only_session_erasures_refuse_part_of_a_namespace(
    erasures: list[tuple[str, str]], whole: bool
) -> None:
    """A readable session scope reaches only its own session's rows, so a sender may send
    the namespace's other sessions; any other refusal, a full page included, holds back
    every row of the namespace."""
    rows = [{"units": -1, "erasure_type": t, "erasure_value": v} for t, v in erasures]
    with pytest.raises(refusals.ErasureUnfinished) as refused:
        refusals._wait_for_erasures(rows, "n", "x", frozenset({"s1", "s2"}))
    assert refused.value.whole_namespace is whole


def test_a_step_of_an_erasure_waits_for_erasures_that_may_reach_its_rows() -> None:
    """Inside `within_erasure`, a user erasure's step writes status-only versions of user
    x's rows past its own erasure and the erasures of users other than x: two such steps
    never wait on each other. An erasure of x, of the namespace, or a full page still
    holds it back."""

    def erasure(scope_type: str, value: str) -> dict[str, Any]:
        return {"units": -1, "erasure_type": scope_type, "erasure_value": value}

    def waits(rows: list[dict[str, Any]], user_id: str = "x") -> bool:
        try:
            refusals._wait_for_erasures(rows, "n", user_id, frozenset())
        except refusals.ErasureUnfinished:
            return True
        return False

    own, other = erasure("user_id", "u"), erasure("user_id", "v")
    assert waits([own]) and waits([other])
    with refusals.within_erasure("user_id", "u"):
        assert not waits([own, other])
        assert not waits([own], user_id="u")
        assert waits([own, other], user_id="v")
        assert waits([own, erasure("namespace", "n")])
        page = [own] + [
            erasure("namespace_list", f'["other-{i}"]') for i in range(refusals._ERASURE_ROWS - 1)
        ]
        assert waits(page)
    # Outside it again, every erasure that may reach the rows holds the write back.
    assert waits([own]) and waits([other])


class _Locks:
    """Records each statement: a lock as its function and scope, a try of several names
    as its function and their scopes, a SET as itself. The scope `refuse` is held: a try
    that names it answers False, and a lock of it raises the driver's 55P03, as a
    lock_timeout does."""

    def __init__(self, refuse: str | None = None) -> None:
        self.taken: list[tuple[str, Any] | str] = []
        self.refuse = refuse

    async def execute(self, sql: str, name: str | None = None) -> None:
        if name is None:
            self.taken.append(sql)
            return
        if name == self.refuse:
            raise asyncpg.exceptions.LockNotAvailableError(
                "canceling statement due to lock timeout"
            )
        self.taken.append((_function(sql), name))

    async def fetchval(self, sql: str, names: list[str]) -> bool:
        assert sql == refusals._TRY_SHARED
        self.taken.append((_TRY, names))
        return self.refuse not in names


def _function(sql: str) -> str:
    return sql.removeprefix("SELECT ").split("(", 1)[0]


_SHARED, _EXCLUSIVE = "pg_advisory_xact_lock_shared", "pg_advisory_xact_lock"
_TRY = "pg_try_advisory_xact_lock_shared"


async def test_a_namespace_erasure_shares_the_organization_lock_and_holds_its_namespaces() -> None:
    """An erasure sets no lock_timeout: it waits on its own connection for as long as the
    writers ahead of it take."""
    conn = _Locks()
    await refusals.lock_erasure(conn, "o")
    await refusals.lock_namespaces(conn, "o", ["n2", "n1", "n2"])
    assert conn.taken == [
        (_SHARED, refusals._scope("org", "o", "")),
        (_EXCLUSIVE, refusals._scope("namespace", "o", "n1")),
        (_EXCLUSIVE, refusals._scope("namespace", "o", "n2")),
    ]


async def test_a_user_erasure_holds_the_organization_and_its_users_erasure_lock() -> None:
    conn = _Locks()
    await refusals.lock_erasure(conn, "o", "u")
    assert conn.taken == [
        (_EXCLUSIVE, refusals._scope("org", "o", "")),
        (_EXCLUSIVE, refusals._scope("user_erasure", "o", "u")),
    ]


@pytest.mark.parametrize(("forgetting", "user_lock"), [(False, _SHARED), (True, _EXCLUSIVE)])
async def test_a_writer_tries_its_namespace_and_user_erasure_locks_in_one_statement(
    monkeypatch: pytest.MonkeyPatch, forgetting: bool, user_lock: str
) -> None:
    """Only an erasure takes the namespace or `user_erasure` lock exclusively, so a writer
    only tries them, never the organization's, and waits for its user lock under the
    commit's bound."""
    monkeypatch.setattr(pg.settings, "pg_commit_lock_timeout_ms", 1234)
    conn = _Locks()
    other = {**_ROW, "namespace": "m", "user_id": "v"}
    await refusals.lock_postgres(conn, [_ROW, other, _ROW], forgetting=forgetting)
    scopes = [("namespace", "m"), ("namespace", "n"), ("user_erasure", "u"), ("user_erasure", "v")]
    tried = sorted(refusals._scope(kind, "o", value) for kind, value in scopes)
    assert conn.taken == [
        (_TRY, tried),
        "SET LOCAL lock_timeout = 1234",
        (user_lock, refusals._scope("user_id", "o", "u")),
        (user_lock, refusals._scope("user_id", "o", "v")),
    ]


async def test_a_writer_of_no_row_tries_no_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """`bool_and` over no row is NULL, which would read as a refusal."""
    monkeypatch.setattr(pg.settings, "pg_commit_lock_timeout_ms", 1234)
    conn = _Locks()
    await refusals.lock_postgres(conn, [])
    assert conn.taken == ["SET LOCAL lock_timeout = 1234"]


@pytest.mark.parametrize(("kind", "value"), [("namespace", "n"), ("user_erasure", "u")])
async def test_a_writer_an_erasure_holds_back_is_refused_at_once(kind: str, value: str) -> None:
    conn = _Locks(refuse=refusals._scope(kind, "o", value))
    with pytest.raises(refusals.RefusalLocked) as raised:
        await refusals.lock_postgres(conn, [_ROW])
    error = raised.value
    assert isinstance(error, pg.PostgresUnavailableError)
    assert (error.code, error.status_code, error.extra["retry_after_s"]) == (
        "POSTGRES_UNAVAILABLE",
        503,
        1,
    )


async def test_a_user_lock_wait_that_times_out_is_not_an_erasure_refusal() -> None:
    """The user lock is waited for under the commit's bound: running past it is the
    plain error, as a statement timeout is."""
    conn = _Locks(refuse=refusals._scope("user_id", "o", "u"))
    with pytest.raises(asyncpg.exceptions.LockNotAvailableError):
        await refusals.lock_postgres(conn, [_ROW])


class _Waits(Exception):
    """A lock the session would queue for."""


class _Advisory:
    """Transaction advisory locks shared by sessions, with Postgres's conflicts: a shared
    lock conflicts with another session's exclusive one, an exclusive lock with any."""

    def __init__(self) -> None:
        self.held: dict[str, dict[object, bool]] = {}

    def take(self, session: object, name: str, *, exclusive: bool) -> bool:
        holders = self.held.setdefault(name, {})
        if any(s is not session and (x or exclusive) for s, x in holders.items()):
            return False
        holders[session] = holders.get(session, False) or exclusive
        return True

    def end(self, *sessions: object) -> None:
        for holders in self.held.values():
            for session in sessions:
                holders.pop(session, None)


class _Session:
    """One transaction on `_Advisory`: a try answers whether it took every name; a lock
    that would queue raises `_Waits`."""

    def __init__(self, locks: _Advisory) -> None:
        self.locks = locks

    async def execute(self, sql: str, name: str | None = None) -> None:
        if name is not None and not self.locks.take(
            self, name, exclusive=_function(sql) == _EXCLUSIVE
        ):
            raise _Waits(name)

    async def fetchval(self, sql: str, names: list[str]) -> bool:
        assert sql == refusals._TRY_SHARED
        # Every name is tried, as bool_and over the rows does.
        return all([self.locks.take(self, name, exclusive=False) for name in names])


def _write(namespace: str, user: str) -> dict[str, Any]:
    return {**_ROW, "namespace": namespace, "user_id": user}


async def test_a_user_erasure_page_refuses_only_its_users_and_its_cuts_writes() -> None:
    """A page holding the user's locks and its cut's namespace: another user's write to
    another namespace of the organization goes on; a write of the erased user anywhere,
    and any write to a namespace of the cut, is refused at once."""
    locks = _Advisory()
    page = _Session(locks)
    await refusals.lock_erasure(page, "o", "u")
    await refusals.lock_namespaces(page, "o", ["cut"])
    await refusals.lock_postgres(_Session(locks), [_write("elsewhere", "v")])
    for refused in (_write("elsewhere", "u"), _write("cut", "v"), _write("cut", "-")):
        with pytest.raises(refusals.RefusalLocked):
            await refusals.lock_postgres(_Session(locks), [refused])
    # Another organization's erasure is not ordered behind it.
    await refusals.lock_erasure(_Session(locks), "other", "u")


async def test_the_erasure_pages_of_an_organization_order_on_its_lock() -> None:
    """Namespace pages share the organization's lock and a user page holds it exclusively,
    so no other erasure removes rows of a user page's cut between the cut's read and its
    namespace locks."""
    locks = _Advisory()
    namespace_pages = [_Session(locks), _Session(locks)]
    for namespace_page in namespace_pages:
        await refusals.lock_erasure(namespace_page, "o")
    with pytest.raises(_Waits):
        await refusals.lock_erasure(_Session(locks), "o", "u")
    locks.end(*namespace_pages)
    await refusals.lock_erasure(_Session(locks), "o", "u")
    for user in (None, "v"):
        with pytest.raises(_Waits):
            await refusals.lock_erasure(_Session(locks), "o", user)


def _stripes(kind: str, value: str) -> set[str]:
    return {refusals._name(refusals._scope(kind, "o", value), n) for n in range(refusals._STRIPES)}


def _gate(kind: str, value: str) -> str:
    return refusals._gate(refusals._scope(kind, "o", value))


def test_an_erasure_takes_every_stripe_of_its_scope_and_a_user_erasure_the_organizations() -> None:
    namespace = refusals.erasure_fence("o", "namespace", "n")
    assert set(namespace.names) == _stripes("namespace", "n")
    assert namespace.gates == (_gate("namespace", "n"),) and namespace.slots == ()
    user = refusals.erasure_fence("o", "user_id", "u")
    assert set(user.names) == _stripes("user_id", "u") | _stripes("org", "")
    assert set(user.gates) == {_gate("user_id", "u"), _gate("org", "")}
    # A writer takes one stripe, any one, of its namespace, its user and the organization:
    # each erasure that may reach it holds every stripe of that scope.
    writer = [set(group.slots) for group in refusals.fence_slots([_ROW])]
    assert writer == [_stripes("namespace", "n"), _stripes("org", ""), _stripes("user_id", "u")]
    assert writer[0] <= set(namespace.names) and writer[1] | writer[2] <= set(user.names)
    other = set(refusals.erasure_fence("o", "namespace", "other").names)
    assert not any(group & other for group in writer)


@pytest.mark.parametrize(("user", "whole"), [("u", "user_id"), ("-", "namespace")])
def test_a_forget_takes_every_stripe_of_one_scope_its_writers_share(user: str, whole: str) -> None:
    """A forget's refusal binds the writes of its namespace and user id. It takes the gate
    and every stripe of its user scope, or of its namespace for user id '-', and one free
    stripe of each other scope, so every writer it binds waits for it, and so does an
    erasure of its user or namespace."""
    row = {**_ROW, "user_id": user}
    forget = refusals.forget_fence([row])
    scopes = {"org": "", "namespace": "n", "user_id": user}
    assert set(forget.names) == _stripes(whole, scopes[whole])
    assert forget.gates == (_gate(whole, scopes[whole]),)
    others = {kind: value for kind, value in scopes.items() if kind != whole}
    assert {group.gate for group in forget.slots} == {_gate(k, v) for k, v in others.items()}
    assert all(
        set(group.slots) == _stripes(k, v)
        for group, (k, v) in zip(
            forget.slots,
            sorted(others.items(), key=lambda kv: refusals._scope(kv[0], "o", kv[1])),
            strict=True,
        )
    )
    for other_key in ("k1", "k2", "k3"):
        # Whichever stripe a writer of the scope takes, the forget holds it.
        writer = refusals.fence_slots([{**row, "memory_key": other_key}])
        assert any(set(group.slots) <= set(forget.names) for group in writer)
    # Every stripe of the user's or namespace's erasure meets the forget's whole scope, or
    # a group of which the forget takes one stripe.
    for kind in ("user_id", "namespace"):
        erasure = set(refusals.erasure_fence("o", kind, scopes[kind]).names)
        assert erasure & set(forget.names) or any(
            erasure >= set(group.slots) for group in forget.slots
        )
    assert not set(forget.names) & _stripes("namespace", "m")


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("scope_type", "scope_value", "status", "waits"),
    [
        ("namespace", "other", "in_progress", False),
        ("namespace_list", '["other"]', "queued", False),
        ("namespace", "n", "in_progress", True),
        ("namespace_list", '["other", "n"]', "failed", True),
        ("user_id", "someone-else", "queued", True),
        ("namespace", "n", "completed", False),
    ],
)
async def test_the_clickhouse_policy_read_waits_only_for_an_erasure_that_may_reach_the_write(
    tmp_path: Path, scope_type: str, scope_value: str, status: str, waits: bool
) -> None:
    """The statement the server issues, on the production table definitions."""
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    await ch.execute(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, status) "
        "VALUES (generateUUIDv4(), 'o', {t:String}, {v:String}, 'r', {s:String})",
        {"t": scope_type, "v": scope_value, "s": status},
    )
    if waits:
        with pytest.raises(
            refusals.ErasureUnfinished, match="waits for an unfinished erasure that may reach it"
        ):
            await refusals.check_clickhouse(ch, [_ROW])
    else:
        await refusals.check_clickhouse(ch, [_ROW])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("scope_type", "prefix", "suffix", "waits"),
    [("namespace", "other-", "", False), ("namespace_list", '["other-', '"]', True)],
)
async def test_a_full_page_of_erasures_waits_unless_each_erases_another_single_namespace(
    tmp_path: Path, scope_type: str, prefix: str, suffix: str, waits: bool
) -> None:
    """The read leaves out erasures of other single namespaces, so any number of them lets
    the write through; a full page of the rest still holds it back."""
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    await ch.execute(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, status) "
        "SELECT generateUUIDv4(number), 'o', {t:String}, "
        "concat({p:String}, toString(number), {s:String}), 'r', 'queued' FROM numbers({n:UInt32})",
        {"t": scope_type, "p": prefix, "s": suffix, "n": refusals._ERASURE_ROWS + 1},
    )
    if waits:
        with pytest.raises(BackendUnavailableError, match="waits for an unfinished erasure"):
            await refusals.check_clickhouse(ch, [_ROW])
    else:
        await refusals.check_clickhouse(ch, [_ROW])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_deleted_passage_is_refused_while_another_namespace_is_erased(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The literal arm of the policy read filters on the table's own scope columns, on the
    production table definitions, while it also lists an erasure it does not wait for."""
    monkeypatch.setattr(refusals, "_writer", lambda: "process:test")
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    deleted = refusals.content_policy_row(
        {"org": "o", "namespace": "n", "user_id": "u"}, "User drinks green tea."
    )
    await refusals.record_clickhouse(ch, [deleted])
    await ch.execute(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, status) "
        "VALUES (generateUUIDv4(), 'o', 'namespace', 'other', 'r', 'in_progress')"
    )
    later = refusals.content_policy_row(
        {"org": "o", "namespace": "n", "user_id": "u"}, "Note: USER drinks green  tea. Again"
    )
    with pytest.raises(ValidationError, match="refused"):
        await refusals.check_clickhouse(ch, [later])
