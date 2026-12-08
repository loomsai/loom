"""An erasure or a redaction under the ClickHouse authority reaches a `loom authority
migrate` pre-copy (`server/core/authority_copy.py`): the marker says whether one exists,
the removal deletes the namespaces' rows from every table the copy fills and marks them
to be copied again under the per-org lock a copy holds, a process without the copy's
Postgres fails the step, and a census residue in the copy reopens the step."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.core import authority_copy, pg
from server.erasure.app import saga_steps
from server.erasure.store import census
from server.settings import settings

DEPLOYMENT = "d-1"
COPY = authority_copy.Marker(DEPLOYMENT, "c-1")


class _Conn:
    """A Postgres connection holding this deployment's pre-copy record (`bound`) and
    the id of the copy it holds (`held`)."""

    def __init__(
        self,
        namespaces: list[str] | None = None,
        bound: tuple[str, str] | None = ("migrating", DEPLOYMENT),
        held: str | None = COPY.copy_id,
    ) -> None:
        self.statements: list[tuple[str, tuple[Any, ...]]] = []
        self.namespaces = namespaces or []
        self.bound, self.held = bound, held

    async def execute(self, sql: str, *args: Any) -> str:
        self.statements.append((sql, args))
        return "DELETE 2" if sql.startswith("DELETE") else "UPDATE 1"

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, str]]:
        self.statements.append((sql, args))
        return [{"namespace": n} for n in self.namespaces]

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.statements.append((sql, args))
        if "to_regclass('loom.authority')" in sql:
            return self.bound is not None
        if "to_regclass('loom.authority_mover_copy')" in sql:
            return self.held is not None
        if "SELECT copy_id FROM loom.authority_mover_copy" in sql:
            return self.held
        assert sql.startswith("SELECT count(*)")
        return 0

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, str] | None:
        self.statements.append((sql, args))
        assert "FROM loom.authority FOR SHARE" in sql
        if self.bound is None:
            return None
        return {"authority": self.bound[0], "deployment_id": self.bound[1]}

    @asynccontextmanager
    async def transaction(self) -> Any:
        yield


def _dedicated(monkeypatch: pytest.MonkeyPatch, conn: _Conn) -> None:
    @asynccontextmanager
    async def dedicated(**_: Any) -> Any:
        yield conn

    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(settings, "pg_dsn", "postgres://copy")


@pytest.mark.asyncio
async def test_a_removal_deletes_the_namespaces_from_every_copied_table_under_the_org_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Conn()
    _dedicated(monkeypatch, conn)
    assert await authority_copy.forget(COPY, "o", ["b", "a", "a"]) == 2 * len(
        authority_copy.FORGOTTEN_TABLES
    )
    sql = [s for s, _ in conn.statements]
    locked = sql.index("SELECT pg_advisory_xact_lock($1, hashtext($2))")
    assert conn.statements[locked][1] == (authority_copy.ORG_LOCK, "o")
    assert all(not s.startswith(("DELETE", "UPDATE")) for s in sql[:locked])
    deleted = [s.split()[2] for s in sql if s.startswith("DELETE")]
    assert deleted == [f"loom.{t}" for t in authority_copy.FORGOTTEN_TABLES]
    assert all(args == ("o", ["a", "b"]) for s, args in conn.statements if s.startswith("DELETE"))
    marked = conn.statements[-1]
    assert "authority_mover_scopes SET fingerprint = $3, parts = ''" in marked[0]
    assert marked[1] == ("o", ["a", "b"], authority_copy.FORGOTTEN)


@pytest.mark.asyncio
async def test_a_users_removal_takes_every_namespace_the_copy_holds_them_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Conn(namespaces=["n2", "n1"])
    _dedicated(monkeypatch, conn)
    await authority_copy.forget_user(COPY, "o", "u")
    sql = [s for s, _ in conn.statements]
    union = next(i for i, s in enumerate(sql) if " UNION " in s)
    # Found under the org's lock: a copy in flight that read the user's rows commits first.
    assert sql.index("SELECT pg_advisory_xact_lock($1, hashtext($2))") < union
    assert all(
        f"FROM loom.{t} WHERE org = $1 AND user_id = $2" in sql[union]
        for t in authority_copy.FORGOTTEN_TABLES
    )
    assert conn.statements[-1][1] == ("o", ["n1", "n2"], authority_copy.FORGOTTEN)


def test_refusals_stay_in_the_copy_as_under_the_postgres_authority() -> None:
    assert "memory_refusals" not in authority_copy.FORGOTTEN_TABLES
    assert {"memory_current", "memory_revisions", "knowledge_heads"} <= set(
        authority_copy.FORGOTTEN_TABLES
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bound", "held"),
    [
        (None, None),
        (("postgres", DEPLOYMENT), COPY.copy_id),
        (("migrating", "other"), COPY.copy_id),
        # Another pre-copy of the same deployment: not the one the marker names.
        (("migrating", DEPLOYMENT), "c-2"),
        (("migrating", DEPLOYMENT), None),
    ],
)
async def test_a_postgres_that_is_not_the_marked_copy_loses_nothing(
    monkeypatch: pytest.MonkeyPatch, bound: tuple[str, str] | None, held: str | None
) -> None:
    """Fails when a LOOM_PG_DSN naming another database, a Postgres already the
    authority, or a copy other than the marked one, has rows deleted by an erasure of
    the ClickHouse authority."""
    conn = _Conn(namespaces=["n"], bound=bound, held=held)
    _dedicated(monkeypatch, conn)
    for removal in (
        authority_copy.forget(COPY, "o", ["n"]),
        authority_copy.forget_user(COPY, "o", "u"),
    ):
        with pytest.raises(RuntimeError, match="does not name the `loom authority migrate`"):
            await removal
    assert not [s for s, _ in conn.statements if s.startswith(("DELETE", "UPDATE", "SELECT pg_"))]


@pytest.mark.asyncio
async def test_a_process_without_the_copys_postgres_fails_the_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "pg_dsn", "")
    with pytest.raises(RuntimeError, match="set LOOM_PG_DSN"):
        await authority_copy.forget(COPY, "o", ["n"])


class _MarkerCH:
    def __init__(self, n: int) -> None:
        self.n = n
        self.inserted: list[Any] = []

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
        assert "FROM loom.authority_copy" in sql
        # A replica sees a marker another one wrote.
        assert sql.endswith("SETTINGS select_sequential_consistency = 1")
        if self.n:
            return {"d": COPY.deployment_id, "c": COPY.copy_id, "n": self.n}
        return {"d": "", "c": "", "n": 0}

    async def insert(self, table: str, rows: list[Any], settings: Any = None) -> None:
        self.inserted.append((table, rows, settings))


@pytest.mark.asyncio
@pytest.mark.authority_copy
async def test_the_marker_counts_only_under_the_clickhouse_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    assert await authority_copy.marker(_MarkerCH(1)) == COPY
    assert await authority_copy.marker(_MarkerCH(0)) is None
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    assert await authority_copy.marker(_MarkerCH(1)) is None


@pytest.mark.asyncio
async def test_the_marker_is_written_with_a_quorum() -> None:
    """Fails when the marker is written so that a sequentially consistent read on
    another replica can miss it."""
    ch = _MarkerCH(0)
    await authority_copy.mark(ch, COPY)
    [(table, rows, written)] = ch.inserted
    assert table == authority_copy.MARKER
    assert rows == [{"deployment_id": DEPLOYMENT, "copy_id": COPY.copy_id}]
    assert written["insert_quorum"] == "auto" and written["async_insert"] == 0


def _no_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import ch

    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(ch, "get_client", lambda: _MarkerCH(0))


@pytest.mark.asyncio
@pytest.mark.authority_copy
async def test_the_saga_steps_do_nothing_without_a_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    async def forget(*_: Any) -> int:
        raise AssertionError("reached the copy")

    _no_marker(monkeypatch)
    monkeypatch.setattr(authority_copy, "forget", forget)
    monkeypatch.setattr(authority_copy, "forget_user", forget)
    assert await saga_steps._step_forget_copy_by_ns("o", ["n"]) == 0
    assert await saga_steps._step_forget_copy_by_user("o", "u") == 0


@pytest.mark.asyncio
async def test_the_saga_steps_reach_the_copy_while_it_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []

    async def marker(ch: Any = None) -> authority_copy.Marker:
        return COPY

    async def forget(copy: authority_copy.Marker, org: str, namespaces: Any) -> int:
        calls.append((copy, org, namespaces))
        return 3

    async def forget_user(copy: authority_copy.Marker, org: str, user_id: str) -> int:
        calls.append((copy, org, user_id))
        return 4

    monkeypatch.setattr(authority_copy, "marker", marker)
    monkeypatch.setattr(authority_copy, "forget", forget)
    monkeypatch.setattr(authority_copy, "forget_user", forget_user)
    assert await saga_steps._step_forget_copy_by_ns("o", "n") == 3
    assert await saga_steps._step_forget_copy_by_user("o", "u") == 4
    assert calls == [(COPY, "o", ["n"]), (COPY, "o", "u")]


def test_the_steps_run_after_every_step_that_removes_memory_content() -> None:
    """Only the user saga's last step, or the namespace saga's steps over source
    listings, group members, mirrors and copy rules (no memory content), follow it."""
    after = {
        "user": [n for n, _ in saga_steps.USER_STEPS],
        "namespace": [n for n, _ in saga_steps.NAMESPACE_STEPS],
    }
    for saga, names in after.items():
        later = names[names.index("authority_copy.forget") + 1 :]
        expected = (
            []
            if saga == "user"
            else [
                "knowledge_source_listings.delete",
                "knowledge_group_members.delete",
                "knowledge_mirrors.forget",
                "copy_rules.delete",
            ]
        )
        assert later == expected, saga


def test_a_residue_in_the_copy_reopens_its_step() -> None:
    residue = {"copy:loom.memory_current": 2, "loom.memory": 0}
    assert census.steps_to_reopen(residue, "user_id") == {"authority_copy.forget"}
    assert census.steps_to_reopen({"copy:loom.memory_current": 0}, "user_id") == set()


@pytest.mark.asyncio
@pytest.mark.authority_copy
async def test_the_residue_counts_the_copy_only_while_it_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_marker(monkeypatch)
    assert await authority_copy.residue("o", "user_id", "u") == {}

    async def marker(ch: Any = None) -> authority_copy.Marker:
        return COPY

    monkeypatch.setattr(authority_copy, "marker", marker)
    for scope_type, value, pred, arg in (
        ("namespace", ["n"], "namespace = ANY($2::text[])", ["n"]),
        ("user_id", "u", "user_id = $2", "u"),
    ):
        conn = _Conn()
        _dedicated(monkeypatch, conn)
        out = await authority_copy.residue("o", scope_type, value)
        assert out == dict.fromkeys(authority_copy.residue_tables(), 0)
        counts = [(s, a) for s, a in conn.statements if s.startswith("SELECT count(*)")]
        assert [s for s, _ in counts] == [
            f"SELECT count(*) FROM loom.{t} WHERE org = $1 AND {pred}"
            for t in authority_copy.FORGOTTEN_TABLES
        ]
        assert all(args == ("o", arg) for _, args in counts)
        # Counted under the org's lock, after any copy in flight commits.
        sql = [s for s, _ in conn.statements]
        assert sql.index("SELECT pg_advisory_xact_lock($1, hashtext($2))") < sql.index(counts[0][0])


class _UnmigratedCH:
    def __init__(self, code: int) -> None:
        self.code = code

    async def query_one(self, sql: str, params: Any = None) -> Any:
        from clickhouse_connect.driver.exceptions import DatabaseError

        raise DatabaseError(f"Code: {self.code}. DB::Exception: no table loom.authority_copy")


@pytest.mark.asyncio
@pytest.mark.authority_copy
async def test_a_schema_before_the_marker_holds_no_copy_and_other_errors_raise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clickhouse_connect.driver.exceptions import DatabaseError

    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    assert await authority_copy.marker(_UnmigratedCH(60)) is None
    with pytest.raises(DatabaseError):
        await authority_copy.marker(_UnmigratedCH(241))
