"""The SQL surface on a live ClickHouse: a SQL user that `loom sql-access`
made reads its own scope through the sql_v1_* views its grant names and
nothing else (no other tenant's rows, no base table, no scope table, no view
it was not granted), never a `high` or redacted value, a rejected or deleted
memory or a deleted turn, and an erased user's rows leave every view with the
tables erasure deletes from. The runs view serves a run's identity, status,
times and grade and no text of it. The views are read in-process; the erasure
runs on the server. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from loom import Agent

from server.cli.sql_access import _login_check
from server.core import pg, pg_code_repos, pg_registry
from server.core.ch import CHClient, get_client
from server.core.ch_names import database
from server.insights.app import sql_access
from server.insights.domain import sql_surface as surface
from server.insights.domain.sql_surface import EARLIER_VIEWS, VIEWS, Scope
from server.insights.store import sql_access as store
from server.settings import settings
from tests.integration._resources import ch_client_from_env, unique_org

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.lite_differs(
        "SQL access runs as separate ClickHouse users, which chDB does not have"
    ),
]

_MEMORY = ["org", "namespace", "agent", "user_id", "session_id", "memory_key", "memory_type"]
_MEMORY += ["value", "version", "sensitivity", "status", "tombstoned_at", "redacted_at"]
_TURN = ["org", "namespace", "agent", "thread_id", "msg_id", "role", "content", "user_id"]
_TURN += ["tombstoned_at"]
_EVENT = ["org", "namespace", "agent", "user_id", "session_id", "operation", "request_id"]
_EVENT += ["latency_ms", "success"]
_T = datetime(2026, 1, 2, tzinfo=UTC)


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    client = get_client()
    await client.connect()
    yield client
    await client.disconnect()


def _seed(raw: Any, org: str, ns: str) -> None:
    def memory(key: str, value: str, version: int = 1, **kw: Any) -> list[Any]:
        row = {"sensitivity": "", "status": "active", "tombstoned_at": None, "redacted_at": None}
        row.update(kw)
        return [org, ns, "a", "alice", "-", key, "fact", value, version, *row.values()]

    raw.insert(
        "loom.memory",
        [
            memory("plain", f"{org} plain"),
            memory("secret", "sk-old", 1),
            memory("secret", "password=hunter22", 2, sensitivity="high"),
            memory("redacted", "[redacted]", redacted_at=_T),
            memory("rejected", "no", status="rejected"),
            memory("deleted", "gone", tombstoned_at=_T, status="tombstoned"),
        ],
        column_names=_MEMORY,
    )
    raw.insert(
        "loom.conversations",
        [
            [org, ns, "a", "t1", "m1", "user", f"{org} hello", "alice", None],
            [org, ns, "a", "t1", "m2", "user", "deleted turn", "alice", _T],
        ],
        column_names=_TURN,
    )
    raw.insert(
        "loom.agent_events",
        [[org, ns, "a", "alice", "-", "memory.set", str(uuid.uuid4()), 5, True]],
        column_names=_EVENT,
    )


async def _restrict(raw: Any, org: str, ns: str) -> None:
    """Classify (org, ns) restricted in the directory the views read: its Postgres head under
    the Postgres authority, the ClickHouse table otherwise."""
    if pg.enabled():
        await pg_registry.write([{"org": org, "namespace": ns, "classification": "restricted"}])
        return
    raw.insert(
        "loom.namespaces",
        [[org, ns, "restricted"]],
        column_names=["org", "namespace", "classification"],
    )


async def _classify_repo(raw: Any, org: str, ns: str, classification: str, version: int) -> None:
    """Classify the repository (org, ns) in the code registry the views read: its Postgres
    head under the Postgres authority, the ClickHouse table otherwise (at `version`)."""
    if pg.enabled():
        row = {"org": org, "namespace": ns, "repo": "example/repo", "git_branch": "main"}
        await pg_code_repos.put({**row, "classification": classification})
        return
    raw.insert(
        "loom.code_repos",
        [[org, ns, "example/repo", "", "main", classification, version]],
        column_names=[
            "org",
            "namespace",
            "repo",
            "git_remote",
            "git_branch",
            "classification",
            "version",
        ],
    )


async def _scope_of(ch: Any, user: str) -> set[tuple[str, str]]:
    """The (org, namespace) pairs `user`'s granted rows name, in the store that holds them:
    Postgres under its authority, ClickHouse otherwise."""
    if pg.enabled():
        rows = await pg.fetch_rows(
            "SELECT org, namespace FROM loom.sql_access WHERE user_name = $1 AND granted", user
        )
        return {(r["org"], r["namespace"]) for r in rows}
    return (await store.held(user, ch=ch))[0]


def _as(user: str, password: str) -> Any:
    return ch_client_from_env(username=user, password=password)


def _rows(client: Any, sql: str) -> list[tuple[Any, ...]]:
    return sorted(tuple(r) for r in client.query(sql).result_rows)


def _read_rows(raw: Any, query_id: str) -> int:
    """The rows one finished statement read, from the flushed query log."""
    rows = raw.query(
        "SELECT read_rows FROM system.query_log "
        "WHERE query_id = {q:String} AND type = 'QueryFinish'",
        parameters={"q": query_id},
    ).result_rows
    assert len(rows) == 1, (query_id, rows)
    return int(rows[0][0])


async def test_a_sql_user_reads_its_own_scope_and_nothing_else(
    ch: Any, control_plane_url: str, mint_test_token: Any
) -> None:
    raw = ch_client_from_env()
    org_a, org_b = unique_org("sqla"), unique_org("sqlb")
    for org in (org_a, org_b):
        _seed(raw, org, "ns")
    _seed(raw, org_a, "other")
    tag = uuid.uuid4().hex[:8]
    user_a, user_b = f"it_sql_a_{tag}", f"it_sql_b_{tag}"
    user_n, user_all = f"it_sql_n_{tag}", f"it_sql_all_{tag}"
    try:
        a = await sql_access.grant(user_a, Scope(org_a, ("ns",)), login_check=_login_check, ch=ch)
        b = await sql_access.grant(user_b, Scope(org_b, ("*",)), login_check=_login_check, ch=ch)
        assert a.password and b.password
        # A grant that names no view gives a new user the views that came before the runs view.
        assert a.views == EARLIER_VIEWS
        reader_a, reader_b = _as(user_a, a.password), _as(user_b, b.password)

        memories = "SELECT org, namespace, memory_key, version, value, value_withheld "
        memories += "FROM loom.sql_v1_memories"
        assert _rows(reader_a, memories) == [
            (org_a, "ns", "plain", 1, f"{org_a} plain", ""),
            (org_a, "ns", "redacted", 1, None, "redacted"),
            (org_a, "ns", "secret", 2, None, "sensitive"),
        ]
        # A withheld value's hash is withheld too: a short secret's can be guessed.
        hashes = "SELECT memory_key, content_sha256 IS NULL FROM loom.sql_v1_memories"
        assert _rows(reader_a, hashes) == [("plain", 0), ("redacted", 1), ("secret", 1)]
        assert {r[0] for r in _rows(reader_b, memories)} == {org_b}

        # The version before the label held the same secret unlabelled.
        history = "SELECT memory_key, version, value, content_sha256 "
        history += "FROM loom.sql_v1_memory_history WHERE memory_key = 'secret'"
        assert _rows(reader_a, history) == [("secret", 1, None, None), ("secret", 2, None, None)]
        # A filter on the older version alone still sees the key's later label.
        first = history + " AND version = 1"
        assert _rows(reader_a, first) == [("secret", 1, None, None)]
        withheld = "SELECT memory_key, value, value_withheld, content_sha256 "
        withheld += "FROM loom.sql_v1_memory_history WHERE memory_key IN ('redacted', 'rejected')"
        assert _rows(reader_a, withheld) == [("redacted", None, "redacted", None)]
        deleted = "SELECT count() FROM loom.sql_v1_memory_history WHERE memory_key = 'deleted'"
        assert _rows(reader_a, deleted) == [(1,)]

        turns = "SELECT org, msg_id, content FROM loom.sql_v1_conversations"
        assert _rows(reader_a, turns) == [(org_a, "m1", f"{org_a} hello")]
        events = "SELECT org, namespace, operation FROM loom.sql_v1_agent_events"
        assert _rows(reader_a, events) == [(org_a, "ns", "memory.set")]
        usage = "SELECT org, namespace, operation, ops FROM loom.sql_v1_usage_daily"
        assert _rows(reader_a, usage) == [(org_a, "ns", "memory.set", 1)]

        refused_reads = ("loom.memory", "loom.sql_access", "loom.conversations")
        refused_reads += ("system.query_log", "system.mutations", "system.processes")
        for refused in refused_reads:
            with pytest.raises(Exception, match="ACCESS_DENIED|Not enough privileges"):
                reader_a.query(f"SELECT count() FROM {refused}")
        listed = "SELECT name FROM system.tables WHERE database = currentDatabase()"
        assert {r[0] for r in _rows(reader_a, listed)} == set(a.views)
        with pytest.raises(Exception, match="ACCESS_DENIED|Not enough privileges"):
            reader_a.query("SELECT count() FROM loom.sql_v1_runs")
        # A statement changes no setting that could cut a view's filter short.
        for setting in (
            "apply_deleted_mask = 0",
            "use_query_cache = 1",
            "use_query_condition_cache = 1",
            "max_rows_in_set = 1, set_overflow_mode = 'break'",
            "additional_table_filters = {'loom.memory_versions': 'version > 1'}",
            "optimize_move_to_prewhere_if_final = 1",
        ):
            statement = f"SELECT count() FROM loom.sql_v1_memory_history SETTINGS {setting}"
            with pytest.raises(Exception, match="READONLY|readonly mode"):
                reader_a.query(statement)
        # The settings clients send on their own are taken.
        harmless = "SETTINGS final = 1, join_use_nulls = 1, group_by_use_nulls = 1, "
        harmless += "transform_null_in = 1"
        assert _rows(reader_a, f"SELECT count() FROM loom.sql_v1_memories {harmless}") == [(3,)]
        # Loom's own user holds no scope row: the views read nothing for it.
        assert _rows(raw, f"SELECT count() FROM loom.sql_v1_memories WHERE org = '{org_a}'") == [
            (0,)
        ]

        # A caller's filter that raises on a value runs on the view's rows only: one
        # that fails on every other tenant's key never sees them. Tenant A's own keys
        # here are numbers, the other tenant's are not, and they share a part.
        numeric = unique_org("sqln")
        raw.insert(
            "loom.memory",
            [
                [numeric, "ns", "1", "2", "3", "42", "fact", "7", 1, "", "active", None, None],
                [
                    org_b,
                    "ns",
                    "a",
                    "zed",
                    "-",
                    "not-a-number",
                    "fact",
                    "secret",
                    1,
                    "",
                    "active",
                    None,
                    None,
                ],
            ],
            column_names=_MEMORY,
        )
        raw.insert(
            "loom.agent_events",
            [
                [numeric, "ns", "1", "2", "3", "4", "5", 6, True],
                [org_b, "ns", "a", "zed", "-", "memory.get", str(uuid.uuid4()), 1, True],
            ],
            column_names=_EVENT,
        )
        n = await sql_access.grant(user_n, Scope(numeric, ("ns",)), login_check=_login_check, ch=ch)
        assert n.password
        reader_n = _as(user_n, n.password)
        for view, column in (
            ("sql_v1_memories", "memory_key"),
            ("sql_v1_memories", "value"),
            ("sql_v1_memory_history", "memory_key"),
            ("sql_v1_agent_events", "operation"),
            ("sql_v1_usage_daily", "operation"),
        ):
            probe = f"SELECT count() FROM loom.{view} WHERE toUInt64({column}) > 0"
            # The filter ran on tenant N's own row, and on no other tenant's.
            assert _rows(reader_n, probe) == [(1,)], (view, column)
        await sql_access.revoke(user_n, ch=ch)

        # A namespace classified restricted after the grant leaves the views at once.
        await _restrict(raw, org_b, "ns")
        assert _rows(reader_b, memories) == []
        with pytest.raises(sql_access.AccessRefused, match="restricted namespaces"):
            await sql_access.grant(user_b, Scope(org_b, ("ns",)), login_check=_login_check, ch=ch)

        # So does one the code registry restricts, under a whole-deployment grant too.
        everyone = await sql_access.grant(user_all, Scope("*", ()), login_check=_login_check, ch=ch)
        assert everyone.password
        reader_all = _as(user_all, everyone.password)
        orgs = f"SELECT DISTINCT org FROM loom.sql_v1_memories WHERE org IN ('{org_a}', '{org_b}')"
        assert {r[0] for r in _rows(reader_all, orgs)} == {org_a}  # org_b/ns is restricted
        await _classify_repo(raw, org_a, "other", "restricted", 1)
        in_other = f"SELECT count() FROM loom.sql_v1_memories WHERE org = '{org_a}' AND namespace = 'other'"
        assert _rows(reader_all, in_other) == [(0,)]
        await sql_access.revoke(user_all, ch=ch)
        await _classify_repo(raw, org_a, "other", "standard", 2)

        # A rescope takes the old namespace away (one server here, so at once).
        await sql_access.grant(user_a, Scope(org_a, ("other",)), login_check=_login_check, ch=ch)
        assert {r[1] for r in _rows(reader_a, memories)} == {"other"}

        token = mint_test_token(org=org_a, namespaces=["*"], roles=["org_admin", "admin"])
        async with Agent(
            org=org_a,
            namespace="ns",
            agent="platform-admin",
            base_url=control_plane_url,
            api_key=token,
        ) as admin:
            erased = await admin.erasure.request_user_id("alice", requester="ops@example.com")
        assert erased["status"] == "completed"
        for view in ("memories", "memory_history", "conversations"):
            left = f"SELECT count() FROM loom.sql_v1_{view} WHERE user_id = 'alice'"
            assert _rows(reader_a, left) == [(0,)], view

        await sql_access.revoke(user_a, ch=ch)
        with pytest.raises(Exception, match="AUTHENTICATION_FAILED|Authentication failed"):
            reader_a.query("SELECT 1")
    finally:
        for user in (user_a, user_b, user_n, user_all):
            await sql_access.revoke(user, ch=ch)
        raw.close()


async def test_a_ledger_read_prunes_to_its_scope_and_window(ch: Any) -> None:
    """The ledger views bound their own reads: the window and the scope sit in the
    view's WHERE, so neither another org's rows nor the grantee's rows from before
    the window are read, whatever the caller's statement says."""
    raw = ch_client_from_env()
    mine, other = unique_org("sqlwin"), unique_org("sqlwinb")
    seed = 100_000
    columns = (
        "org, namespace, agent, user_id, session_id, operation, request_id, latency_ms, success, ts"
    )
    old = "now64(3) - INTERVAL 62 DAY"

    def insert(org: str, user: str, ts: str, rows: int) -> None:
        raw.command(
            f"INSERT INTO loom.agent_events ({columns}) SELECT '{org}', 'ns', 'a', '{user}', '-', "
            f"'memory.get', toString(number), 1, true, {ts} FROM numbers({rows})"
        )

    insert(mine, "old-ledger", old, seed)  # before the window, its own month's part
    insert(other, "zed", "now64(3)", seed)  # another org, inside the window
    insert(mine, "recent", "now64(3)", 10)  # the grantee's own rows the window keeps
    user = f"it_sql_win_{uuid.uuid4().hex[:8]}"
    try:
        granted = await sql_access.grant(
            user, Scope(mine, ("ns",)), login_check=_login_check, ch=ch
        )
        assert granted.password
        reader = _as(user, granted.password)
        reads = {}
        for view, counted in (
            ("sql_v1_agent_events", "count()"),
            ("sql_v1_usage_daily", "sum(ops)"),
        ):
            query_id = str(uuid.uuid4())
            got = reader.query(
                f"SELECT {counted} FROM loom.{view}", settings={"query_id": query_id}
            ).result_rows
            assert got == [(10,)], view
            reads[view] = query_id
        raw.command("SYSTEM FLUSH LOGS query_log")
        for view, query_id in reads.items():
            # Below one seed: neither the other org's rows nor the grantee's rows from
            # before the window were read.
            n = _read_rows(raw, query_id)
            assert 0 < n < seed, (view, n)
    finally:
        await sql_access.revoke(user, ch=ch)
        raw.close()


async def test_a_name_another_user_holds_is_refused(ch: Any) -> None:
    raw = ch_client_from_env()
    name = f"it_sql_foreign_{uuid.uuid4().hex[:8]}"
    raw.command(f"CREATE USER `{name}` IDENTIFIED WITH no_password")
    try:
        with pytest.raises(sql_access.AccessRefused, match="not a SQL user of the surface"):
            await sql_access.grant(name, Scope("o", ("n",)), login_check=_login_check, ch=ch)
        with pytest.raises(sql_access.AccessRefused, match="not a SQL user of the surface"):
            await sql_access.revoke(name, ch=ch)
    finally:
        raw.command(f"DROP USER IF EXISTS `{name}`")
        raw.close()


# --- the runs view, and a grant that names its views ----------------------------------

_RUN = ["org", "namespace", "agent", "user_id", "session_id", "run_id", "goal", "user_request"]
_RUN += ["expected_outcome", "final_response", "metadata", "status", "grade", "grade_reason"]
_RUN += ["grade_ref", "memories_used"]
_DENIED = "ACCESS_DENIED|Not enough privileges"
_RUNS = "SELECT namespace, run_id FROM loom.sql_v1_runs"


def _run(org: str, ns: str, run_id: str, grade: str = "", user: str = "alice") -> list[Any]:
    """A run row with every free-text column filled: a view that served one would show it."""
    text = ["the goal", "the request", "the outcome", "the response", '{"k": "v"}']
    keys = ["key-1", "key-2"]
    return [org, ns, "a", user, "-", run_id, *text, "completed", grade, "why", "ref", keys]


def _adoption_query() -> str:
    """The adoption query as docs/reference/sql-surface.md prints it."""
    page = Path(__file__).parents[2] / "docs" / "reference" / "sql-surface.md"
    blocks = re.findall(r"```sql\n(.*?)```", page.read_text(encoding="utf-8"), re.S)
    (query,) = [block for block in blocks if "countIf(grade = 'pass')" in block]
    return query.strip().rstrip(";")


def _name(kind: str) -> str:
    return f"{kind}_{uuid.uuid4().hex[:8]}"


async def _lead(ch: Any, user: str, scope: Scope) -> Any:
    """A reader's client for `user`, granted the runs view alone over `scope`."""
    made = await sql_access.grant(user, scope, login_check=_login_check, views=("runs",), ch=ch)
    assert made.password and made.views == ("sql_v1_runs",)
    return _as(user, made.password)


async def test_a_runs_grantee_counts_runs_and_passes_in_two_namespaces(ch: Any) -> None:
    raw = ch_client_from_env()
    org, user = unique_org("sqlruns"), _name("lead")
    session, curator = "mcp-" + uuid.uuid4().hex + "0" * 8, "cur-1700000000"
    request = "curq-1700000001"
    raw.insert(
        "loom.agent_runs",
        [
            _run(org, "alice-home", "r1", "pass"),
            _run(org, "alice-home", "r2", "pass"),
            _run(org, "alice-home", "r3", "fail"),
            _run(org, "alice-home", session, "pass"),  # an MCP session's own run
            _run(org, "bob-home", "r1", "pass"),
            _run(org, "bob-home", "r2"),
            _run(org, "bob-home", curator, "pass"),  # a curator pass
            _run(org, "bob-home", request, "pass"),  # a request for the curator's opinions
            _run(org, "team", "r1", "pass"),  # a namespace the grant does not name
        ],
        column_names=_RUN,
    )
    try:
        reader = await _lead(ch, user, Scope(org, ("alice-home", "bob-home")))
        assert _rows(reader, _adoption_query()) == [("alice-home", 3, 2), ("bob-home", 2, 1)]
        # The view itself shows every run row of the grant, the server's own included.
        assert _rows(reader, _RUNS) == sorted(
            [("alice-home", r) for r in ("r1", "r2", "r3", session)]
            + [("bob-home", r) for r in ("r1", "r2", curator, request)]
        )
        one = "SELECT org, agent, user_id, session_id, status, grade, memories_reported, "
        one += "completed_at FROM loom.sql_v1_runs WHERE namespace = 'bob-home' AND run_id = 'r2'"
        assert _rows(reader, one) == [(org, "a", "alice", "-", "completed", "", 2, None)]
        listed = "SELECT name FROM system.tables WHERE database = currentDatabase()"
        assert _rows(reader, listed) == [("sql_v1_runs",)]
    finally:
        await sql_access.revoke(user, ch=ch)
        raw.close()


async def test_a_runs_grantee_is_refused_the_memories_view(ch: Any) -> None:
    raw = ch_client_from_env()
    org, user = unique_org("sqlrunsonly"), _name("lead")
    _seed(raw, org, "alice-home")
    try:
        reader = await _lead(ch, user, Scope(org, ("alice-home",)))
        for view in EARLIER_VIEWS:
            with pytest.raises(Exception, match=_DENIED):
                reader.query(f"SELECT count() FROM loom.{view}")
        # No later grant that names no view widens it: a rescope keeps the runs view alone.
        again = await sql_access.grant(
            user, Scope(org, ("alice-home", "bob-home")), login_check=_login_check, ch=ch
        )
        assert again.views == ("sql_v1_runs",) and not again.created
        with pytest.raises(Exception, match=_DENIED):
            reader.query("SELECT count() FROM loom.sql_v1_memories")
        assert _rows(reader, "SELECT count() FROM loom.sql_v1_runs") == [(0,)]
    finally:
        await sql_access.revoke(user, ch=ch)
        raw.close()


async def test_the_runs_view_has_no_goal_metadata_or_key_column() -> None:
    raw = ch_client_from_env()
    try:
        described = raw.query("DESCRIBE loom.sql_v1_runs").result_rows
    finally:
        raw.close()
    assert [(row[0], row[1]) for row in described] == [
        ("org", "LowCardinality(String)"),
        ("namespace", "LowCardinality(String)"),
        ("run_id", "String"),
        ("agent", "LowCardinality(String)"),
        ("user_id", "String"),
        ("session_id", "String"),
        ("status", "Enum8('active' = 1, 'completed' = 2, 'failed' = 3, 'cancelled' = 4)"),
        ("started_at", "DateTime64(3)"),
        ("completed_at", "Nullable(DateTime64(3))"),
        ("grade", "LowCardinality(String)"),
        ("graded_at", "Nullable(DateTime64(3))"),
        ("memories_reported", "UInt64"),
    ]


async def test_the_runs_view_leaves_out_restricted_reserved_and_ungranted_namespaces(
    ch: Any,
) -> None:
    raw = ch_client_from_env()
    org, other = unique_org("sqlrunsout"), unique_org("sqlrunsoutb")
    mirror, code_store = "acl-" + uuid.uuid4().hex[:24], "crs-" + uuid.uuid4().hex[:24]
    wide, narrow = _name("lead_wide"), _name("lead_narrow")
    raw.insert(
        "loom.agent_runs",
        [
            _run(org, ns, "r1", "pass")
            for ns in ("open", "private", "hr", "code", mirror, code_store)
        ]
        + [_run(other, "open", "r1", "pass")],
        column_names=_RUN,
    )
    try:
        every = await _lead(ch, wide, Scope(org, ("*",)))
        named = await _lead(ch, narrow, Scope(org, ("open",)))
        # A reserved store name never shows, whatever the grant; another org never does.
        assert _rows(every, _RUNS) == [(ns, "r1") for ns in ("code", "hr", "open", "private")]
        # A grant by name admits that namespace alone.
        assert _rows(named, _RUNS) == [("open", "r1")]
        # A namespace classified restricted after the grant leaves the view at once,
        # by the directory and by the code registry.
        await _restrict(raw, org, "hr")
        await _classify_repo(raw, org, "code", "restricted", 1)
        assert _rows(every, _RUNS) == [("open", "r1"), ("private", "r1")]
    finally:
        for user in (wide, narrow):
            await sql_access.revoke(user, ch=ch)
        raw.close()


async def test_an_organisation_wide_and_a_deployment_wide_grantee_read_runs(ch: Any) -> None:
    raw = ch_client_from_env()
    org_a, org_b = unique_org("sqlrunsa"), unique_org("sqlrunsb")
    of_org, of_all = _name("lead_org"), _name("lead_all")
    raw.insert(
        "loom.agent_runs",
        [_run(org_a, "n1", "r1"), _run(org_a, "n2", "r1"), _run(org_b, "n1", "r1")],
        column_names=_RUN,
    )
    try:
        org_wide = await _lead(ch, of_org, Scope(org_a, ("*",)))
        everywhere = await _lead(ch, of_all, Scope("*", ()))
        rows = f"SELECT org, namespace FROM loom.sql_v1_runs WHERE org IN ('{org_a}', '{org_b}')"
        assert _rows(org_wide, rows) == [(org_a, "n1"), (org_a, "n2")]
        assert _rows(everywhere, rows) == [(org_a, "n1"), (org_a, "n2"), (org_b, "n1")]
        assert _rows(org_wide, "SELECT DISTINCT org FROM loom.sql_v1_runs") == [(org_a,)]
    finally:
        for user in (of_org, of_all):
            await sql_access.revoke(user, ch=ch)
        raw.close()


async def test_a_filter_that_raises_cannot_quote_another_namespaces_run(ch: Any) -> None:
    """A filter that throws on a value runs on the view's rows only. The grantee's
    own run id, agent, user and session are numbers; the other tenant's and the
    ungranted namespace's are not, and all three rows share a part."""
    raw = ch_client_from_env()
    numeric, other, user = unique_org("sqlrunsn"), unique_org("sqlrunsnb"), _name("lead")
    raw.insert(
        "loom.agent_runs",
        [
            [numeric, "ns", "1", "2", "3", "4", "g", "", "", "", "{}", "completed", "", "", "", []],
            _run(numeric, "elsewhere", "not-a-number"),
            _run(other, "ns", "secret-run-id"),
        ],
        column_names=_RUN,
    )
    try:
        reader = await _lead(ch, user, Scope(numeric, ("ns",)))
        for column in ("run_id", "agent", "user_id", "session_id"):
            probe = f"SELECT count() FROM loom.sql_v1_runs WHERE toUInt64({column}) > 0"
            # The filter ran on the grantee's own row, and raised on no other row.
            assert _rows(reader, probe) == [(1,)], column
        # The same filter on a row of the grant does raise, and quotes that row alone.
        await sql_access.grant(
            user, Scope(numeric, ("ns", "elsewhere")), login_check=_login_check, ch=ch
        )
        with pytest.raises(Exception, match="not-a-number") as raised:
            reader.query("SELECT count() FROM loom.sql_v1_runs WHERE toUInt64(run_id) > 0")
        assert "secret-run-id" not in str(raised.value)
    finally:
        await sql_access.revoke(user, ch=ch)
        raw.close()


async def test_an_erased_run_stops_showing(
    ch: Any, control_plane_url: str, mint_test_token: Any
) -> None:
    raw = ch_client_from_env()
    org, user = unique_org("sqlrunsgone"), _name("lead")
    raw.insert(
        "loom.agent_runs",
        [
            _run(org, "ns", "alice-run", "pass", user="alice"),
            _run(org, "ns", "bob-run", "pass", user="bob"),
            _run(org, "ns", "deleted-run", "pass", user="bob"),
        ],
        column_names=_RUN,
    )
    try:
        reader = await _lead(ch, user, Scope(org, ("ns",)))
        assert [r[1] for r in _rows(reader, _RUNS)] == ["alice-run", "bob-run", "deleted-run"]
        # A deleted run row stops showing with the delete.
        raw.command(
            "DELETE FROM loom.agent_runs WHERE org = {org:String} AND run_id = 'deleted-run'",
            parameters={"org": org},
        )
        assert [r[1] for r in _rows(reader, _RUNS)] == ["alice-run", "bob-run"]
        # An erased user's runs leave the view with their rows.
        token = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
        async with Agent(
            org=org,
            namespace="ns",
            agent="platform-admin",
            base_url=control_plane_url,
            api_key=token,
        ) as admin:
            erased = await admin.erasure.request_user_id("alice", requester="ops@example.com")
        assert erased["status"] == "completed"
        assert [r[1] for r in _rows(reader, _RUNS)] == ["bob-run"]
    finally:
        await sql_access.revoke(user, ch=ch)
        raw.close()


def _command_user(raw: Any, name: str, password: str, *, option_on: tuple[str, ...]) -> None:
    """A ClickHouse user that holds what `loom sql-access` needs, with the grant
    option on the views `option_on` and no read of `system.grants`."""
    db = database()
    raw.command(f"CREATE USER `{name}` IDENTIFIED WITH sha256_password BY '{password}'")
    raw.command(
        "GRANT CREATE USER, ALTER USER, DROP USER, CREATE SETTINGS PROFILE, "
        f"ALTER SETTINGS PROFILE, SHOW USERS ON *.* TO `{name}`"
    )
    for table in ("users", "settings_profile_elements"):
        raw.command(f"GRANT SELECT ON system.{table} TO `{name}`")
    raw.command(f"GRANT SELECT, INSERT ON `{db}`.sql_access TO `{name}`")
    for table in ("namespaces", "code_repos"):
        raw.command(f"GRANT SELECT ON `{db}`.{table} TO `{name}`")
    for view in option_on:
        raw.command(f"GRANT SELECT ON `{db}`.{view} TO `{name}` WITH GRANT OPTION")


@asynccontextmanager
async def _command(
    monkeypatch: pytest.MonkeyPatch, raw: Any, *, option_on: tuple[str, ...]
) -> AsyncIterator[tuple[Any, str]]:
    """The server's client connected as a command user of its own, and its name."""
    name, password = _name("it_sql_cmd"), surface.draw_password()
    _command_user(raw, name, password, option_on=option_on)
    monkeypatch.setattr(settings, "ch_user", name)
    monkeypatch.setattr(settings, "ch_password", password)
    client = CHClient()
    try:
        await client.connect()
        yield client, name
    finally:
        await client.disconnect()
        monkeypatch.undo()
        raw.command(f"DROP USER IF EXISTS `{name}`")


async def _views_of(ch: Any, user: str) -> tuple[str, ...]:
    return (await store.views_of([user], ch=ch))[user]


async def test_the_command_refuses_and_says_what_to_grant_without_the_grant_option(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command user that was granted the five earlier views by name cannot give
    the sixth: the refusal names the statement, and the SQL user is left with
    fewer views, never one it was not asked for."""
    raw = ch_client_from_env()
    org, user = unique_org("sqlopt"), _name("lead")
    scope = Scope(org, ("alice-home",))
    try:
        await sql_access.grant(user, scope, login_check=_login_check, ch=ch)
        async with _command(monkeypatch, raw, option_on=EARLIER_VIEWS) as (limited, name):
            with pytest.raises(sql_access.AccessRefused) as refused:
                await sql_access.grant(
                    user, scope, login_check=_login_check, views=("runs",), ch=limited
                )
            said = str(refused.value)
            statement = (
                f"run GRANT SELECT ON {database()}.sql_v1_runs TO `{name}` WITH GRANT OPTION"
            )
            assert statement in said, said
            # ClickHouse's own words for the privilege, which the refusal's statement gives.
            assert re.search(
                r"necessary to have the grant SELECT ON \S+\.sql_v1_runs WITH GRANT OPTION",
                str(refused.value.__cause__),
            )
        assert await _views_of(ch, user) == ()
    finally:
        await sql_access.revoke(user, ch=ch)
        raw.close()


async def test_the_command_refuses_and_says_what_to_grant_without_the_read_of_grants(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command user that cannot read `system.grants`: a grant that names no view
    changes nothing, and one that names them sets them and exits refused."""
    raw = ch_client_from_env()
    org, user = unique_org("sqlnoread"), _name("lead")
    scope = Scope(org, ("alice-home",))
    try:
        await sql_access.grant(user, scope, login_check=_login_check, ch=ch)
        async with _command(monkeypatch, raw, option_on=VIEWS) as (limited, name):
            needs = f"run GRANT SELECT ON system.grants TO `{name}`"
            with pytest.raises(sql_access.AccessRefused, match="could not be read") as refused:
                await sql_access.grant(
                    user, Scope(org, ("bob-home",)), login_check=_login_check, ch=limited
                )
            assert needs in str(refused.value)
            assert "necessary to have the grant SELECT ON system.grants" in str(
                refused.value.__cause__
            )
            # Nothing changed: the views and the scope are the ones it held.
            assert await _views_of(ch, user) == EARLIER_VIEWS
            assert await _scope_of(ch, user) == {(org, "alice-home")}
            with pytest.raises(sql_access.AccessRefused, match="views are set to runs") as after:
                await sql_access.grant(
                    user, scope, login_check=_login_check, views=("runs",), ch=limited
                )
            assert needs in str(after.value)
            rows, views = await sql_access.listed(ch=limited)
            assert views is None and any(row["user_name"] == user for row in rows)
        assert await _views_of(ch, user) == ("sql_v1_runs",)
    finally:
        await sql_access.revoke(user, ch=ch)
        raw.close()


# The statement by which the build one release behind tells a SQL user of the surface.
_RELEASED_RECOGNITION = (
    "SELECT count() FROM system.settings_profile_elements "
    "WHERE user_name = {u:String} AND inherit_profile = 'loom_sql_surface'"
)


async def test_the_previous_builds_grant_refuses_a_user_this_build_granted(ch: Any) -> None:
    """The previous build gives every SQL user it recognises the five earlier
    views. It recognises none this build granted, so it refuses the name."""
    raw = ch_client_from_env()
    org, new, old = unique_org("sqlprev"), _name("lead_new"), _name("lead_old")
    scope = Scope(org, ("alice-home",))

    def recognised(user: str) -> int:
        return int(raw.query(_RELEASED_RECOGNITION, parameters={"u": user}).result_rows[0][0])

    try:
        await _lead(ch, new, scope)
        assert recognised(new) == 0
        # A user as the previous build made it: on the first profile, with the five views.
        raw.command(
            f"CREATE USER `{old}` IDENTIFIED WITH sha256_password "
            f"BY '{surface.draw_password()}' SETTINGS PROFILE '{surface.PROFILE}'"
        )
        for view in EARLIER_VIEWS:
            raw.command(f"GRANT SELECT ON `{database()}`.{view} TO `{old}`")
        assert recognised(old) == 1
        assert await store.user_kind(old, ch=ch) == "surface"
        done = await sql_access.grant(old, scope, login_check=_login_check, ch=ch)
        # It keeps the views it held, and the previous build no longer recognises it.
        assert not done.created and done.views == EARLIER_VIEWS
        assert await _views_of(ch, old) == EARLIER_VIEWS
        assert recognised(old) == 0
        assert await store.user_kind(old, ch=ch) == "surface"
    finally:
        for user in (new, old):
            await sql_access.revoke(user, ch=ch)
        raw.close()


async def test_a_two_namespace_grantee_reads_only_its_rows_among_a_million_runs(ch: Any) -> None:
    """The adoption query reads the grantee's key ranges, not the ledger: 50
    namespaces of 20,000 runs each, two of them granted."""
    raw = ch_client_from_env()
    org, user = unique_org("sqlrunsmany"), _name("lead")
    namespaces, each = 50, 20_000
    raw.command(
        "INSERT INTO loom.agent_runs (org, namespace, agent, run_id, goal, status, grade) "
        f"SELECT '{org}', concat('ns-', leftPad(toString(intDiv(number, {each})), 2, '0')), "
        "'a', toString(number), 'g', 'completed', if(number % 4 = 0, 'pass', '') "
        f"FROM numbers({namespaces * each})"
    )
    try:
        reader = await _lead(ch, user, Scope(org, ("ns-10", "ns-40")))
        query_id = str(uuid.uuid4())
        got = reader.query(_adoption_query(), settings={"query_id": query_id}).result_rows
        assert sorted(tuple(r) for r in got) == [
            ("ns-10", each, each // 4),
            ("ns-40", each, each // 4),
        ]
        raw.command("SYSTEM FLUSH LOGS query_log")
        read = _read_rows(raw, query_id)
        assert 2 * each <= read <= 3 * 2 * each, read
    finally:
        await sql_access.revoke(user, ch=ch)
        raw.close()


async def test_a_read_over_the_profiles_row_cap_is_refused(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the profile's row cap ClickHouse answers its row-limit error, never a
    count of the rows it had read by then."""
    raw = ch_client_from_env()
    org, user = unique_org("sqlrunscap"), _name("lead")
    scope, runs = Scope(org, ("ns",)), 50
    raw.insert(
        "loom.agent_runs", [_run(org, "ns", f"r{i}") for i in range(runs)], column_names=_RUN
    )
    count = "SELECT count() FROM loom.sql_v1_runs"
    made = await sql_access.grant(user, scope, login_check=_login_check, views=("runs",), ch=ch)
    try:
        assert made.password
        assert _rows(_as(user, made.password), count) == [(runs,)]
        # A grant writes the caps into both profiles: one under the grantee's rows.
        monkeypatch.setattr(settings, "ch_analysis_max_rows_to_read", runs - 30)
        await sql_access.grant(user, scope, login_check=_login_check, ch=ch)
        # A session keeps the settings it began with, so the capped read is a new login.
        with pytest.raises(Exception, match="TOO_MANY_ROWS|Limit for rows"):
            _as(user, made.password).query(count)
    finally:
        # The profiles are every SQL user's: the next grant writes the configured caps back.
        monkeypatch.undo()
        await sql_access.grant(user, scope, login_check=_login_check, ch=ch)
        assert _rows(_as(user, made.password), count) == [(runs,)]
        await sql_access.revoke(user, ch=ch)
        raw.close()


async def test_a_sql_user_runs_under_the_operator_profile_and_the_pins_win(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both profiles inherit LOOM_CH_PROFILE_ANALYST's profile first: its priority reaches
    the user, and the profiles' own caps and pins win over its threads."""
    raw = ch_client_from_env()
    org, user = unique_org("sqlprofile"), _name("lead")
    scope, work = Scope(org, ("ns",)), f"sql_work_{uuid.uuid4().hex[:10]}"
    raw.command(f"CREATE SETTINGS PROFILE {work} SETTINGS priority = 7, max_threads = 64")
    try:
        monkeypatch.setattr(settings, "ch_profile_analyst", work)
        made = await sql_access.grant(user, scope, login_check=_login_check, views=("runs",), ch=ch)
        assert made.password
        read = (
            f"SELECT has(enabledProfiles(), '{work}'), getSetting('priority'), "
            "getSetting('max_threads'), getSetting('readonly')"
        )
        [found] = _rows(_as(user, made.password), read)
        assert [int(v) for v in found] == [1, 7, settings.ch_analysis_max_threads, 1]
    finally:
        # The next grant writes both profiles back without the operator's.
        monkeypatch.undo()
        try:
            await sql_access.grant(user, scope, login_check=_login_check, ch=ch)
            await sql_access.revoke(user, ch=ch)
        finally:
            raw.command(f"DROP SETTINGS PROFILE IF EXISTS {work}")
            raw.close()


async def test_a_rescope_to_runs_refuses_the_next_memories_statement(ch: Any) -> None:
    """A user that held five views reads the memories view on an open connection;
    after `--views runs` its next statement there is refused."""
    raw = ch_client_from_env()
    org, user = unique_org("sqlrescope"), _name("lead")
    scope = Scope(org, ("ns",))
    _seed(raw, org, "ns")
    memories = "SELECT count() FROM loom.sql_v1_memories"
    try:
        made = await sql_access.grant(user, scope, login_check=_login_check, ch=ch)
        assert made.password
        reader = _as(user, made.password)
        assert _rows(reader, memories) == [(3,)]
        done = await sql_access.grant(user, scope, login_check=_login_check, views=("runs",), ch=ch)
        assert not done.created and done.password is None and done.views == ("sql_v1_runs",)
        with pytest.raises(Exception, match=_DENIED):
            reader.query(memories)
        assert _rows(reader, "SELECT count() FROM loom.sql_v1_runs") == [(0,)]
    finally:
        await sql_access.revoke(user, ch=ch)
        raw.close()


class _HeldAtScopeWrite:
    """A client whose scope write waits to be released: the seam that puts one
    grant's whole run between another's revoke and its grant."""

    def __init__(self, ch: Any) -> None:
        self._ch = ch
        self.reached, self.release = asyncio.Event(), asyncio.Event()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ch, name)

    async def insert(self, *args: Any, **kw: Any) -> Any:
        self.reached.set()
        await self.release.wait()
        return await self._ch.insert(*args, **kw)

    async def execute(self, sql: str, *args: Any, **kw: Any) -> Any:
        # Under Postgres the scope write is a Postgres transaction, under a lock on the user
        # the other grant would wait for: hold the grant of views that follows it.
        if pg.enabled() and sql.startswith("GRANT ") and not self.reached.is_set():
            self.reached.set()
            await self.release.wait()
        return await self._ch.execute(sql, *args, **kw)


async def test_two_grants_at_once_end_with_one_callers_views_or_fail(ch: Any) -> None:
    """Two grants of one user with different views: a caller whose views are not
    the ones it named takes away the views it did not name and does not report
    success."""
    org, user = unique_org("sqlrace"), _name("lead")
    scope = Scope(org, ("ns",))

    async def call(views: tuple[str, ...], client: Any) -> Any:
        try:
            done = await sql_access.grant(
                user, scope, login_check=_login_check, views=views, ch=client
            )
        except sql_access.AccessRefused as refused:
            return refused
        return done.views

    try:
        await sql_access.grant(user, scope, login_check=_login_check, ch=ch)
        # The second caller's whole grant lands after the first caller's revoke and
        # before its grant: the first reads back both callers' views, and takes away
        # the one it did not name before it refuses.
        held = _HeldAtScopeWrite(ch)
        first = asyncio.create_task(call(("runs",), held))
        await asyncio.wait_for(held.reached.wait(), timeout=60)
        second = await call(("memories",), ch)
        held.release.set()
        outcome = await first
        assert second == ("sql_v1_memories",)
        assert await _views_of(ch, user) == ("sql_v1_runs",)
        assert isinstance(outcome, sql_access.AccessRefused), outcome
        assert "held memories,runs, not runs: another grant changed its views" in str(outcome)
        assert "the views this one did not name were taken away" in str(outcome)
        # Both free-running: when both report success, the views are one caller's set.
        results = await asyncio.gather(call(("runs",), ch), call(("agent_events",), ch))
        succeeded = [r for r in results if not isinstance(r, sql_access.AccessRefused)]
        assert len(succeeded) < 2 or await _views_of(ch, user) in succeeded, results
        # One that ran alone afterwards sets exactly its views.
        assert await call(("runs",), ch) == ("sql_v1_runs",)
        assert await _views_of(ch, user) == ("sql_v1_runs",)
    finally:
        await sql_access.revoke(user, ch=ch)
