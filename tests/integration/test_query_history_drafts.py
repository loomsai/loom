"""Seed a private query log, queue one normalized draft, and approve it through HTTP."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests.integration._resources import ch_client_from_env, ch_target, unique_org

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users or settings profiles; chDB runs every statement as its one user"
)

# The nine keys of one group: the statement returns nothing else, the raw text included.
_GROUP_KEYS = {
    "query_hash",
    "template_hash",
    "sql",
    "read_tables",
    "tables_capped",
    "read_columns",
    "columns_capped",
    "users",
    "last_at",
}
# A grant by column that names every log column the statement filters and groups on,
# and leaves out the two arrays.
_COLUMNS_WITHOUT_ARRAYS = (
    "type, query_kind, is_initial_query, event_date, event_time, event_time_microseconds, "
    "initial_user, databases, query, normalized_query_hash"
)


@pytest_asyncio.fixture
async def history_store() -> AsyncIterator[Any]:
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()


@pytest.fixture
def query_log_source(ch_client: Any) -> Any:
    suffix = uuid.uuid4().hex[:10]
    database, reader = f"gaps_metrics_{suffix}", f"gaps_log_{suffix}"
    users = [f"gaps_runner_{suffix}_{i}" for i in range(3)]
    password = uuid.uuid4().hex
    try:
        ch_client.command(f"CREATE DATABASE {database}")
        ch_client.command(
            f"CREATE TABLE {database}.sales (amount UInt64, segment String) ENGINE = Memory"
        )
        ch_client.command(f"INSERT INTO {database}.sales VALUES (12, 'private-literal')")
        for table in ("metric_101", "metric_202"):
            ch_client.command(f"CREATE TABLE {database}.{table} (amount UInt64) ENGINE = Memory")
        for index, user in enumerate(users):
            ch_client.command(
                f"CREATE USER {user} IDENTIFIED BY '{password}' SETTINGS readonly = 2"
            )
            ch_client.command(f"GRANT SELECT ON {database}.* TO {user}")
            ch_client.command(f"GRANT SELECT ON system.one TO {user}")
            client = ch_client_from_env(username=user, password=password, database=database)
            try:
                spacing = (
                    "segment='private-literal'",
                    "segment = 'private-literal'",
                    "segment= 'private-literal'",
                )[index]
                client.query(
                    f"SELECT sum(amount) AS revenue /* private-comment */ FROM {database}.sales WHERE {spacing}"
                )
                # Numbered table names share normalized_query_hash but hold different metrics.
                numbered = "metric_101" if index < 2 else "metric_202"
                client.query(f"SELECT sum(amount) FROM {database}.{numbered}")
                # This group's two accounts fall below the privacy threshold.
                if index < 2:
                    client.query(f"SELECT count() FROM {database}.sales")
                # A query touching a database outside the registration is excluded.
                client.query(f"SELECT sum(amount) FROM {database}.sales CROSS JOIN system.one")
            finally:
                client.close()
        ch_client.command(f"CREATE USER {reader} IDENTIFIED BY '{password}' SETTINGS readonly = 2")
        ch_client.command(f"GRANT SELECT ON system.query_log TO {reader}")
        ch_client.command("SYSTEM FLUSH LOGS query_log")
        target = ch_target()
        yield {
            "name": "metrics",
            "host": target["host"],
            "port": target["port"],
            "secure": target.get("secure", False),
            "user": reader,
            "password": password,
            "databases": [database],
        }
    finally:
        for user in [reader, *users]:
            ch_client.command(f"DROP USER IF EXISTS {user}")
        ch_client.command(f"DROP DATABASE IF EXISTS {database} SYNC")


@pytest.fixture
def log_lists(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Two allow-listed databases, a third outside the allowlist and three accounts that
    read all three. The names are short, so a list's count binds before its bytes, and
    the second database sorts before the first, so a lexical maximum is not the latest run."""
    from server.core.secrets_at_rest import seal
    from server.knowledge.store.query_history_remote import PASSWORD_PURPOSE
    from server.settings import settings

    suffix = uuid.uuid4().hex[:6]
    first, second, outside = f"qn{suffix}", f"qd{suffix}", f"qx{suffix}"
    reader, accounts = f"qlog{suffix}", [f"qrun{suffix}{i}" for i in range(3)]
    password = uuid.uuid4().hex
    clients: dict[tuple[str, str], Any] = {}

    def run(sql: str, *, database: str = first, by: list[str] = accounts) -> None:
        for account in by:
            if (account, database) not in clients:
                clients[account, database] = ch_client_from_env(
                    username=account, password=password, database=database
                )
            clients[account, database].query(sql)

    monkeypatch.setattr(settings, "tracker_self_service_allow_private_hosts", True)
    try:
        for database in (first, second, outside):
            ch_client.command(f"CREATE DATABASE {database}")
        for user in [reader, *accounts]:
            ch_client.command(
                f"CREATE USER {user} IDENTIFIED BY '{password}' SETTINGS readonly = 2"
            )
        for account in accounts:
            for database in (first, second, outside):
                ch_client.command(f"GRANT SELECT ON {database}.* TO {account}")
        ch_client.command(f"GRANT SELECT ON system.query_log TO {reader}")
        target = ch_target()
        yield SimpleNamespace(
            first=first,
            second=second,
            outside=outside,
            accounts=accounts,
            run=run,
            source={
                "source_id": str(uuid.uuid4()),
                "host": target["host"],
                "port": target["port"],
                "secure": target.get("secure", False),
                "user": reader,
                "password_enc": seal(PASSWORD_PURPOSE, password),
                "cluster": "",
                "databases": [first, second],
            },
        )
    finally:
        for client in clients.values():
            client.close()
        for user in [reader, *accounts]:
            ch_client.command(f"DROP USER IF EXISTS {user}")
        for database in (first, second, outside):
            ch_client.command(f"DROP DATABASE IF EXISTS {database} SYNC")


async def _groups(ch_client: Any, lists: Any) -> list[dict[str, Any]]:
    """The source's groups, read as the worker reads them: under the connection's bounds."""
    from server.knowledge.store.query_history_remote import read_groups

    ch_client.command("SYSTEM FLUSH LOGS query_log")
    groups = await read_groups(lists.source)
    assert all(set(group) == _GROUP_KEYS for group in groups)
    return groups


def _one(groups: list[dict[str, Any]], text: str) -> dict[str, Any]:
    """The one group whose normalized SQL holds `text`."""
    found = [group for group in groups if text in group["sql"]]
    assert len(found) == 1, (text, [group["sql"] for group in groups])
    return found[0]


def _kept(ch_client: Any, group: dict[str, Any], databases: list[str]) -> tuple[list[str], ...]:
    """The arrays of the log row a group keeps: its latest run, read with the admin client."""
    row = ch_client.query(
        "SELECT tables, columns FROM system.query_log "
        "WHERE type = 'QueryFinish' AND is_initial_query = 1 "
        "AND hasAny(databases, {databases:Array(String)}) "
        "AND normalized_query_hash = {query_hash:UInt64} "
        "AND normalizedQueryHashKeepNames(query) = {template_hash:UInt64} "
        "ORDER BY event_time_microseconds DESC LIMIT 1",
        parameters={
            "databases": databases,
            "query_hash": group["query_hash"],
            "template_hash": group["template_hash"],
        },
    ).first_row
    return list(row[0]), list(row[1])


@pytest.mark.asyncio
async def test_query_log_to_private_draft_to_governed_definition(
    control_plane_url: str,
    ch_client: Any,
    mint_test_token: Any,
    history_store: Any,
    query_log_source: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.api.models_query_history import (
        QueryHistoryAddInput,
        QueryHistoryRemoveInput,
    )
    from server.knowledge.app.query_history_sources import handle_add, handle_remove
    from server.knowledge.store import query_history as sources
    from server.knowledge.store.query_history_remote import read_groups
    from server.knowledge.workers.query_history import _source
    from server.llm import client as llm_client
    from server.llm.fake import FakeLLMClient
    from server.memory.store import learnings
    from server.settings import settings

    org, namespace = unique_org("query-history"), "metrics"
    monkeypatch.setattr(settings, "knowledge_query_history_enabled", True)
    monkeypatch.setattr(settings, "tracker_self_service_allow_private_hosts", True)
    seen: list[str] = []

    class Counting(FakeLLMClient):
        async def complete(self, system: str, user: str, **kw: Any) -> Any:
            seen.append(user)
            return await super().complete(system, user, **kw)

    monkeypatch.setattr(llm_client, "get_llm_client", Counting)
    from server.core.errors import ValidationError

    reader = query_log_source["user"]
    database = query_log_source["databases"][0]
    ch_client.command(f"GRANT INSERT ON {database}.* TO {reader}")
    try:
        with pytest.raises(ValidationError, match="read-only"):
            await handle_add(QueryHistoryAddInput(org=org, namespace=namespace, **query_log_source))
        assert await sources.find(org, namespace, "metrics") is None
    finally:
        ch_client.command(f"REVOKE INSERT ON {database}.* FROM {reader}")
    # A grant by column that leaves out the arrays cannot register.
    ch_client.command(f"REVOKE SELECT ON system.query_log FROM {reader}")
    ch_client.command(f"GRANT SELECT({_COLUMNS_WITHOUT_ARRAYS}) ON system.query_log TO {reader}")
    try:
        with pytest.raises(ValidationError) as refused:
            await handle_add(QueryHistoryAddInput(org=org, namespace=namespace, **query_log_source))
        assert refused.value.message == (
            "query history requires SELECT on system.query_log, its tables and columns included"
        )
        assert await sources.find(org, namespace, "metrics") is None
    finally:
        ch_client.command(f"GRANT SELECT ON system.query_log TO {reader}")
    added = await handle_add(QueryHistoryAddInput(org=org, namespace=namespace, **query_log_source))
    assert added.kind == "clickhouse_queries" and "password" not in added.model_dump()
    source = await sources.find(org, namespace, "metrics")
    assert source is not None and source["password_enc"] != query_log_source["password"]
    groups = await read_groups(source)
    assert len(groups) == 1 and groups[0]["users"] == 3 and set(groups[0]) == _GROUP_KEYS
    sql = groups[0]["sql"]
    assert "private-literal" not in sql and "private-comment" not in sql and "?" in sql
    assert query_log_source["databases"][0] in sql
    assert await _source(source, time.monotonic() + 60) == 1
    assert await _source(source, time.monotonic() + 60) == 0
    assert [json.loads(user) for user in seen] == [{"sql": sql}]
    pending = await learnings.list_by_status(org, namespace, "pending", limit=10)
    assert len(pending) == 1 and pending[0]["source_kind"] == "query_history"
    proposal = json.loads(pending[0]["proposed_value"])
    tables, columns = _kept(ch_client, groups[0], [database])
    assert tables == [f"{database}.sales"] and f"{database}.sales.amount" in columns
    assert list(proposal["rests_on"].items()) == [
        ("sql", sql),
        ("lists_from", "query_log"),
        ("tables_capped", False),
        ("columns_capped", False),
        ("tables", tables),
        ("columns", columns),
    ]
    assert proposal["rests_on"]["tables_capped"] is False
    assert proposal["rests_on"]["columns_capped"] is False
    admin = mint_test_token(org=org, namespaces=[namespace], roles=["admin"], subject="reviewer")
    viewer = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"], subject="reader")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as http:

        async def call(op: str, token: str, **args: Any) -> httpx.Response:
            return await http.post(
                f"/v1/{op}",
                json={"org": org, "namespace": namespace, **args},
                headers={"Authorization": f"Bearer {token}"},
            )

        hidden = await call("learnings.list", viewer)
        assert hidden.status_code == 200 and hidden.json()["rows"] == []
        denied = await call("knowledge.query_history.list", viewer)
        assert denied.status_code == 403
        before = await call("memory.definitions.list", admin)
        assert before.status_code == 200 and not before.json()["definitions"]
        approved = await call(
            "learnings.review",
            admin,
            candidate_id=str(pending[0]["candidate_id"]),
            decision="promote",
            approver="forged",
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["promoted_to_shared"]
        after = await call("memory.definitions.list", admin)
        assert after.status_code == 200, after.text
        assert (
            len(after.json()["definitions"]) == 1
            and after.json()["definitions"][0]["verdict"] == "governed"
        )
        repeated = await call(
            "learnings.review",
            admin,
            candidate_id=str(pending[0]["candidate_id"]),
            decision="promote",
        )
        assert repeated.status_code == 200 and not repeated.json()["promoted_to_shared"]
        definition = after.json()["definitions"][0]
        lineage = await call(
            "memory.lineage", admin, agent="-", memory_key=definition["memory_key"]
        )
        assert lineage.status_code == 200, lineage.text
        assert any(
            event["event_type"] == "memory.promote" for event in lineage.json()["audit_chain"]
        )
        saved = await call("memory.get", admin, agent="-", memory_key=definition["memory_key"])
        assert saved.status_code == 200, saved.text
        old = saved.json()
        changed = {**old["value"], "body": "A revised definition."}
        edited = await call(
            "memory.set",
            admin,
            agent="-",
            memory_key=definition["memory_key"],
            memory_type="definition",
            value=changed,
        )
        assert edited.status_code == 200, edited.text
        redacted = await call(
            "memory.redact",
            admin,
            memory_id=old["memory_id"],
            version=old["version"],
            reason="remove draft copy",
        )
        assert redacted.status_code == 200 and redacted.json()["redacted"], redacted.text
        erased = await learnings.find_candidate(org, namespace, str(pending[0]["candidate_id"]))
        assert erased is not None and erased["proposed_value"] == ""
        refused = await call(
            "learnings.review",
            admin,
            candidate_id=str(pending[0]["candidate_id"]),
            decision="promote",
        )
        assert refused.status_code == 404
        current = await call("memory.get", admin, agent="-", memory_key=definition["memory_key"])
        assert current.json()["value"] == changed
    audit = await history_store.query_one(
        "SELECT actor, JSONExtractString(subject, 'promotion_event') AS event "
        "FROM loom.audit_log WHERE org = {org:String} AND namespace = {ns:String} "
        "AND event_type = 'memory.promote' LIMIT 1",
        params={"org": org, "ns": namespace},
    )
    assert audit is not None and "reviewer" in audit["actor"] and audit["event"]
    removed = await handle_remove(
        QueryHistoryRemoveInput(org=org, namespace=namespace, name="metrics")
    )
    assert removed.removed
    assert await _source(source, time.monotonic() + 60) == 0


@pytest.mark.asyncio
async def test_lists_are_the_latest_runs(ch_client: Any, log_lists: Any) -> None:
    for database in (log_lists.first, log_lists.second):
        ch_client.command(f"CREATE TABLE {database}.sales (amount UInt64) ENGINE = Memory")
    log_lists.run("SELECT sum(amount) FROM sales", by=log_lists.accounts[:2])
    log_lists.run(
        "SELECT sum(amount) FROM sales", database=log_lists.second, by=log_lists.accounts[2:]
    )
    group = _one(await _groups(ch_client, log_lists), "FROM sales")
    # The account count is the group's; the lists are the third account's run.
    assert group["users"] == 3
    assert list(group["read_tables"]) == [f"{log_lists.second}.sales"]
    assert list(group["read_columns"]) == [f"{log_lists.second}.sales.amount"]
    assert not group["tables_capped"] and not group["columns_capped"]


@pytest.mark.asyncio
async def test_view_star_and_join_list_what_the_source_read(ch_client: Any, log_lists: Any) -> None:
    db = log_lists.first
    ch_client.command(f"CREATE TABLE {db}.t (x UInt64, y UInt64, z UInt64) ENGINE = Memory")
    ch_client.command(f"CREATE TABLE {db}.u (x UInt64, w String) ENGINE = Memory")
    ch_client.command(f"CREATE VIEW {db}.v AS SELECT x, y FROM {db}.t WHERE z > 0")
    log_lists.run(f"SELECT sum(y) FROM {db}.v")
    log_lists.run(f"SELECT * FROM {db}.u")
    log_lists.run(f"SELECT sum(t.y) FROM {db}.t AS t INNER JOIN {db}.u AS u ON t.x = u.x")
    groups = await _groups(ch_client, log_lists)
    view = _one(groups, f"FROM {db}.v")
    assert {f"{db}.v", f"{db}.t"} <= set(view["read_tables"])
    star = _one(groups, f"* FROM {db}.u")
    assert {f"{db}.u.x", f"{db}.u.w"} <= set(star["read_columns"])
    join = _one(groups, "INNER JOIN")
    assert {f"{db}.t", f"{db}.u"} <= set(join["read_tables"])


@pytest.mark.asyncio
async def test_lists_over_their_limits_are_cut_and_marked_capped(
    ch_client: Any, log_lists: Any
) -> None:
    db = log_lists.first

    def table(name: str, columns: list[str]) -> None:
        typed = ", ".join(f"{column} UInt8" for column in columns)
        ch_client.command(f"CREATE TABLE {db}.{name} ({typed}) ENGINE = Memory")

    table("over", [f"c{i:03d}" for i in range(201)])
    table("full", [f"c{i:03d}" for i in range(200)])
    # 40 names of 196 bytes pass 6,000 bytes at the 31st; 14 of 191 pass 2,000 at the 11th.
    table("wide", [f"{'w' * 180}{i:02d}" for i in range(40)])
    long_tables = [f"{'t' * 180}{i:02d}" for i in range(14)]
    for name in long_tables:
        table(name, ["x"])
    log_lists.run(f"SELECT * FROM {db}.over")
    log_lists.run(f"SELECT * FROM {db}.full")
    log_lists.run(f"SELECT * FROM {db}.wide")
    log_lists.run(" UNION ALL ".join(f"SELECT x FROM {db}.{name}" for name in long_tables))
    groups = await _groups(ch_client, log_lists)
    cut: dict[str, tuple[int, int]] = {}
    for case, text in (
        ("over", f"FROM {db}.over"),
        ("full", f"FROM {db}.full"),
        ("wide", f"FROM {db}.wide"),
        ("union", "UNION ALL"),
    ):
        group = _one(groups, text)
        logged = _kept(ch_client, group, [db])
        for listed, log, flag, names, size in (
            (list(group["read_tables"]), logged[0], group["tables_capped"], 100, 2000),
            (list(group["read_columns"]), logged[1], group["columns_capped"], 200, 6000),
        ):
            # A prefix of the log's array, in its order, of whole names.
            assert listed == log[: len(listed)], case
            assert len(listed) <= names and sum(len(n.encode()) for n in listed) <= size, case
            # Flagged exactly when cut, and cut only where the next name passes a limit.
            assert bool(flag) == (len(listed) < len(log)), case
            if flag:
                with_next = listed + [log[len(listed)]]
                assert len(with_next) > names or sum(len(n.encode()) for n in with_next) > size
        cut[case] = (len(group["read_tables"]), len(group["read_columns"]))
        if case == "full":
            assert not group["columns_capped"] and list(group["read_columns"]) == logged[1]
        else:
            assert group["columns_capped"] == (case != "union")
        assert group["tables_capped"] == (case == "union")
    assert cut == {"over": (1, 200), "full": (1, 200), "wide": (1, 30), "union": (10, 14)}


@pytest.mark.asyncio
async def test_a_view_reading_a_database_outside_the_allowlist_yields_no_group(
    ch_client: Any, log_lists: Any
) -> None:
    db, outside = log_lists.first, log_lists.outside
    ch_client.command(f"CREATE TABLE {db}.t (x UInt64) ENGINE = Memory")
    ch_client.command(f"CREATE TABLE {outside}.s (x UInt64, secret String) ENGINE = Memory")
    ch_client.command(
        f"CREATE VIEW {db}.leak AS SELECT t.x AS x FROM {db}.t AS t "
        f"INNER JOIN {outside}.s AS s ON t.x = s.x WHERE s.secret != ''"
    )
    log_lists.run(f"SELECT sum(x) FROM {db}.leak")
    # A group the same accounts ran inside the allowlist: the read works, so the
    # view's absence is the filter's.
    log_lists.run(f"SELECT sum(x) FROM {db}.t")
    groups = await _groups(ch_client, log_lists)
    assert _one(groups, f"FROM {db}.t")["users"] == 3
    assert not [group["sql"] for group in groups if "leak" in group["sql"]]
    allowed = {log_lists.first, log_lists.second}
    for group in groups:
        for name in [*group["read_tables"], *group["read_columns"]]:
            assert name.split(".")[0] in allowed, name


@pytest.fixture
def two_accounts(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """A database and two read-only accounts on it: `checker` holds no grant on the
    query log, `drafter` reads it. `registration` is the body of an add for one of them."""
    from server.settings import settings

    suffix = uuid.uuid4().hex[:8]
    database, checker, drafter = f"chk_{suffix}", f"chk_reader_{suffix}", f"chk_log_{suffix}"
    password = uuid.uuid4().hex
    target = ch_target()

    def registration(name: str, user: str, **fields: Any) -> dict[str, Any]:
        return {
            "name": name,
            "host": target["host"],
            "port": target["port"],
            "secure": target.get("secure", False),
            "user": user,
            "password": password,
            "databases": [database],
            **fields,
        }

    monkeypatch.setattr(settings, "tracker_self_service_allow_private_hosts", True)
    try:
        ch_client.command(f"CREATE DATABASE {database}")
        ch_client.command(f"CREATE TABLE {database}.orders (id UInt64) ENGINE = Memory")
        for user in (checker, drafter):
            ch_client.command(
                f"CREATE USER {user} IDENTIFIED BY '{password}' SETTINGS readonly = 2"
            )
            ch_client.command(f"GRANT SELECT ON {database}.* TO {user}")
        ch_client.command(f"GRANT SELECT ON system.query_log TO {drafter}")
        yield SimpleNamespace(checker=checker, drafter=drafter, registration=registration)
    finally:
        for user in (checker, drafter):
            ch_client.command(f"DROP USER IF EXISTS {user}")
        ch_client.command(f"DROP DATABASE IF EXISTS {database} SYNC")


async def _worker_turns(org: str, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """One pass of the drafting worker, run in this process: its selection statement
    runs as the worker runs it, and a source of another org is dropped before its turn.
    Returns the names of the sources that got a turn."""
    from server.knowledge.workers import query_history as worker
    from server.workers import pass_context

    selection, turn = worker.repo.active_after, worker._source
    turned: list[str] = []

    async def own_org(after: str, limit: int, refused: Any = ()) -> list[dict[str, Any]]:
        return [row for row in await selection(after, 1000, refused=refused) if row["org"] == org]

    async def recorded(source: dict[str, Any], deadline: float) -> int:
        turned.append(str(source["name"]))
        return await turn(source, deadline)

    with monkeypatch.context() as patch:
        patch.setattr(worker.repo, "active_after", own_org)
        patch.setattr(worker, "_source", recorded)
        pass_context.begin("query_history")
        try:
            await worker.run_pass()
        finally:
            pass_context.clear()
    return turned


@pytest.mark.asyncio
async def test_a_check_only_source_needs_no_query_log_grant_and_is_never_drafted(
    ch_client: Any, history_store: Any, two_accounts: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An account with no grant on the query log registers for schema checks on a
    deployment that leaves drafting off. A worker pass before and after drafting is
    switched on gives the source no turn, while a drafting source of the same namespace
    gets one; the account never reads the query log and no model is called."""
    from server.core.errors import ValidationError
    from server.knowledge.api.models_query_history import QueryHistoryAddInput
    from server.knowledge.app.query_history_sources import handle_add
    from server.knowledge.store import query_history as sources
    from server.llm import client as llm_client
    from server.llm.fake import FakeLLMClient
    from server.settings import settings

    org, namespace = unique_org("query-history-checks"), "metrics"
    calls: list[str] = []

    class Counting(FakeLLMClient):
        async def complete(self, system: str, user: str, **kw: Any) -> Any:
            calls.append(user)
            return await super().complete(system, user, **kw)

    monkeypatch.setattr(llm_client, "get_llm_client", Counting)
    monkeypatch.setattr(settings, "knowledge_query_history_enabled", False)
    checks = two_accounts.registration("checks", two_accounts.checker, query_log=False)
    with pytest.raises(ValidationError, match="query history is disabled"):
        await handle_add(
            QueryHistoryAddInput(org=org, namespace=namespace, **{**checks, "query_log": True})
        )
    added = await handle_add(QueryHistoryAddInput(org=org, namespace=namespace, **checks))
    assert added.query_log is False and "password" not in added.model_dump()
    stored = await sources.find(org, namespace, "checks")
    assert stored is not None and stored["query_log"] == 0 and stored["tombstoned_at"] is None
    assert await _worker_turns(org, monkeypatch) == []

    monkeypatch.setattr(settings, "knowledge_query_history_enabled", True)
    await handle_add(
        QueryHistoryAddInput(
            org=org,
            namespace=namespace,
            **two_accounts.registration("drafts", two_accounts.drafter),
        )
    )
    assert await _worker_turns(org, monkeypatch) == ["drafts"]
    assert calls == []

    ch_client.command("SYSTEM FLUSH LOGS query_log")
    grant_reads, log_reads = ch_client.query(
        "SELECT countIf(query LIKE 'SHOW GRANTS%'), countIf(has(tables, 'system.query_log')) "
        "FROM system.query_log WHERE user = {user:String} AND type != 'QueryStart'",
        parameters={"user": two_accounts.checker},
    ).first_row
    # The account ran the grant review and no statement on the query log.
    assert (grant_reads, log_reads) == (2, 0)


@pytest.mark.asyncio
async def test_ten_adds_of_both_forms_under_one_name_leave_one_registration(
    history_store: Any, two_accounts: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ten adds of one name sent together, five of each form: one is stored, every
    other answers the live-name refusal or a retry, and the worker gives the source a
    turn exactly when the stored form is the drafting one."""
    import asyncio

    from server.core.errors import BackendUnavailableError, OverloadedError, ValidationError
    from server.knowledge.api.models_query_history import QueryHistoryAddInput
    from server.knowledge.app.query_history_sources import handle_add
    from server.knowledge.store import query_history as sources
    from server.settings import settings

    org, namespace = unique_org("query-history-forms"), "metrics"
    monkeypatch.setattr(settings, "knowledge_query_history_enabled", True)

    async def add(query_log: bool) -> Any:
        body = two_accounts.registration("shared", two_accounts.drafter, query_log=query_log)
        try:
            return await handle_add(QueryHistoryAddInput(org=org, namespace=namespace, **body))
        except (ValidationError, OverloadedError, BackendUnavailableError) as refused:
            return refused

    answers = await asyncio.gather(*(add(i % 2 == 0) for i in range(10)))
    stored = [a for a in answers if not isinstance(a, Exception)]
    assert len(stored) == 1, answers
    for refused in (a for a in answers if isinstance(a, Exception)):
        assert isinstance(refused, OverloadedError | BackendUnavailableError) or (
            refused.message == "that source is registered; remove it before registering it again"
        ), refused
    row = await sources.find(org, namespace, "shared")
    assert row is not None and str(row["source_id"]) == stored[0].source_id
    assert bool(row["query_log"]) is stored[0].query_log
    listed = await sources.list_sources(org, namespace, 10)
    assert [str(r["source_id"]) for r in listed] == [stored[0].source_id]
    assert await _worker_turns(org, monkeypatch) == (["shared"] if stored[0].query_log else [])


@pytest.mark.asyncio
async def test_a_reseal_keeps_a_registration_opening_once_the_previous_root_is_removed(
    history_store: Any, two_accounts: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registration sealed under the root a rotation replaces is sealed again by
    `loom secrets reseal`: every other field stays as stored, the account still connects
    with the new root alone, and a second pass finds nothing left to reseal. The scan is
    narrowed to this test's org, so no other test's registration is rewritten."""
    import secrets

    from server.core.secrets_at_rest import unseal
    from server.knowledge.api.models_query_history import QueryHistoryAddInput
    from server.knowledge.app.query_history_sources import handle_add, probe, reseal_registry
    from server.knowledge.store import query_history as sources
    from server.knowledge.store.query_history_remote import PASSWORD_PURPOSE
    from server.settings import settings

    org, namespace = unique_org("query-history-reseal"), "metrics"
    body = two_accounts.registration("rotated", two_accounts.checker, query_log=False)
    await handle_add(QueryHistoryAddInput(org=org, namespace=namespace, **body))
    before = await sources.find(org, namespace, "rotated")
    assert before is not None
    scan = sources.sealed_keys

    async def own_org(*, ch: Any = None) -> list[dict[str, Any]]:
        return [key for key in await scan(ch=ch) if key["org"] == org]

    monkeypatch.setattr(sources, "sealed_keys", own_org)
    monkeypatch.setattr(settings, "jwt_secret_previous", settings.jwt_secret)
    monkeypatch.setattr(settings, "jwt_secret", secrets.token_urlsafe(48))
    assert await reseal_registry(dry_run=True, ch=history_store) == (1, [])
    assert await sources.find(org, namespace, "rotated") == before
    assert await reseal_registry(dry_run=False, ch=history_store) == (1, [])
    after = await sources.find(org, namespace, "rotated")
    assert after is not None
    assert after == {
        **before,
        "password_enc": after["password_enc"],
        "version": before["version"] + 1,
    }
    monkeypatch.setattr(settings, "jwt_secret_previous", "")
    assert unseal(PASSWORD_PURPOSE, after["password_enc"]) == body["password"]
    await probe(after)
    assert await reseal_registry(dry_run=True, ch=history_store) == (0, [])
