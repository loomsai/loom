"""cost.summary's measures. Storage apportions each part's bytes on disk to the
namespaces by their share of its rows, so a part's namespaces sum to its bytes; compute
sums the query-log CPU of the statements tagged with the operation and request id of a
summary's row, a call once in each row it falls in and once in the total; index memory
is the ready graphs' bytes. Storage and index memory go on rows grouped by namespace or
on the ungrouped row; compute goes on every row. A price turns what a row holds into an
estimate. The statements run on clickhouse-local against the production table
definitions."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value
from clickhouse_connect.driver.external import ExternalData

from server.core import pg, pg_groups
from server.core.ch_params import FIELD_BYTES
from server.core.vectors.index import budget
from server.core.vectors.index import build as index_build
from server.core.vectors.index import domain as vi
from server.core.vectors.index.domain import IndexState
from server.insights.api.models_cost import CostSummaryInput
from server.insights.app import cost as cost_app
from server.insights.domain.usage_measures import GIB, Prices, estimated_cost, merge_measures
from server.insights.store import cost as cost_store
from server.insights.store import usage, usage_measures
from server.observability.cost_accumulator import _Accumulator
from server.settings import settings
from tests.fixtures.ledger_rows import event_row, insert_sql
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

NOW = datetime.now(UTC)
TODAY = NOW.date()
ALICE, BOB, CAROL = "alice@example.com", "bob@example.com", "carol@example.com"
SOURCE_ID = "5f0c1d2e-0000-4000-8000-000000000001"
TURN_ID = "st_" + "b" * 32

sql_test = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NO_PRICES = Prices(None, None, None)
LIMIT = cost_store.SUMMARY_LIMIT


def test_no_price_answers_no_estimate() -> None:
    assert (
        estimated_cost(storage_bytes=GIB, index_bytes=GIB, cpu_s=10.0, days=30, prices=NO_PRICES)
        is None
    )


def test_a_row_holding_no_priced_measure_answers_no_estimate() -> None:
    storage_only = Prices(storage_gib_month=0.25, index_memory_gib_month=None, cpu_s=None)
    # A row grouped by bot holds compute alone; the storage price does not apply to it.
    assert (
        estimated_cost(storage_bytes=None, index_bytes=None, cpu_s=2.0, days=7, prices=storage_only)
        is None
    )
    # A size of zero is held, and priced at zero.
    assert (
        estimated_cost(storage_bytes=0, index_bytes=None, cpu_s=2.0, days=7, prices=storage_only)
        == 0.0
    )


def test_sizes_are_priced_per_gib_month_over_the_window_and_cpu_per_second() -> None:
    prices = Prices(storage_gib_month=0.5, index_memory_gib_month=4.0, cpu_s=0.001)
    # 2 GiB stored and 1 GiB of index held for 15 days, half a month, and 100 CPU seconds.
    cost = estimated_cost(
        storage_bytes=2 * GIB, index_bytes=GIB, cpu_s=100.0, days=15, prices=prices
    )
    assert cost == pytest.approx(2 * 0.5 * 0.5 + 1 * 4.0 * 0.5 + 100 * 0.001)
    # A measure without a price, or not read, adds nothing.
    only_cpu = Prices(storage_gib_month=None, index_memory_gib_month=None, cpu_s=0.01)
    assert (
        estimated_cost(storage_bytes=GIB, index_bytes=None, cpu_s=3.0, days=30, prices=only_cpu)
        == 0.03
    )
    assert (
        estimated_cost(storage_bytes=None, index_bytes=None, cpu_s=None, days=7, prices=prices)
        is None
    )


def _row(**dims: Any) -> dict[str, Any]:
    return {
        **dims,
        "ops": 1,
        "errors": 0,
        "tokens": 0,
        "embed_tokens": 0,
        "cost_usd": 0.1,
        "lat_q": [],
    }


def test_by_namespace_each_row_holds_its_sizes_and_a_namespace_with_no_calls_gains_a_row() -> None:
    rows = merge_measures(
        [_row(namespace="team-a")],
        ["namespace"],
        storage={"team-a": 300, "team-b": 100},
        index={"team-b": 50},
        compute=[{"namespace": "team-a", "compute_cpu_s": 1.23456789}],
        limit=LIMIT,
    )
    by_ns = {r["namespace"]: r for r in rows}
    assert {
        ns: (r["storage_bytes"], r["index_memory_bytes"], r["compute_cpu_s"])
        for ns, r in by_ns.items()
    } == {
        "team-a": (300, 0, 1.234568),
        "team-b": (100, 50, 0.0),
    }
    assert (by_ns["team-b"]["ops"], by_ns["team-b"]["cost_usd"]) == (0, 0.0)


def test_the_ungrouped_row_holds_the_scopes_sums_and_other_rows_only_compute() -> None:
    (whole,) = merge_measures(
        [],
        [],
        storage={"team-a": 300, "team-b": 100},
        index={"team-a": 7},
        compute=None,
        limit=LIMIT,
    )
    assert (whole["storage_bytes"], whole["index_memory_bytes"], whole["ops"]) == (400, 7, 0)
    assert "compute_cpu_s" not in whole
    by_bot = merge_measures(
        [_row(bot="triage-bot"), _row(bot="")],
        ["bot"],
        storage={"team-a": 300},
        index=None,
        compute=[{"bot": "triage-bot", "compute_cpu_s": 2.5}],
        limit=LIMIT,
    )
    assert [(r["bot"], r.get("storage_bytes"), r["compute_cpu_s"]) for r in by_bot] == [
        ("triage-bot", None, 2.5),
        ("", None, 0.0),
    ]


def test_namespaces_with_no_calls_fill_the_answer_up_to_its_limit_the_largest_first() -> None:
    sized = {"team-a": 300, "team-b": 100, "team-c": 200, "team-d": 200}
    rows = merge_measures(
        [_row(namespace="team-a")], ["namespace"], storage=sized, index=None, compute=None, limit=3
    )
    assert [(r["namespace"], r["ops"], r["storage_bytes"]) for r in rows] == [
        ("team-a", 1, 300),
        ("team-c", 0, 200),
        ("team-d", 0, 200),
    ]
    # A summary cut at the limit gains none: a namespace past the cut may have made calls.
    cut = merge_measures(
        [_row(namespace="team-a"), _row(namespace="team-b")],
        ["namespace"],
        storage=sized,
        index=None,
        compute=None,
        limit=2,
    )
    assert [r["namespace"] for r in cut] == ["team-a", "team-b"]


def _state(namespace: str, build: str, detail: dict[str, Any], **ages: int) -> IndexState:
    return IndexState(
        org="acme",
        namespace=namespace,
        method=vi.HNSW,
        method_age_ms=0,
        reset=0,
        reset_pending=False,
        build=build,
        build_age_ms=0,
        detail=detail,
        ages_ms=ages,
    )


def _counted(graph_bytes: int) -> dict[str, Any]:
    """A build row's figure as this release records it, saying how it was counted."""
    return {vi.GRAPH_BYTES: graph_bytes, vi.LOADED_BY: budget.BLOCK_CAPACITY}


def test_index_memory_is_the_ready_graphs_bytes_of_the_namespaces_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = [
        _state("team-a", vi.READY, _counted(4096)),
        # Ready before, catching up now: its graph stays loaded.
        _state("team-b", vi.BUILDING, _counted(2048), **{vi.READY_AT: 10}),
        # Never ready: no graph is loaded yet.
        _state("team-c", vi.BUILDING, _counted(1024)),
    ]

    async def org_build_states(spec: Any, org: str) -> list[IndexState]:
        assert org == "acme"
        return states

    monkeypatch.setattr(index_build.index_state, "org_build_states", org_build_states)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    plane = SimpleNamespace(spec=SimpleNamespace(index_table="memory_vector_index"))
    every = asyncio.run(index_build.graph_bytes_by_namespace(plane, "acme", None))  # type: ignore[arg-type]
    assert every == {"team-a": 4096, "team-b": 2048}
    one = asyncio.run(index_build.graph_bytes_by_namespace(plane, "acme", ["team-b"]))  # type: ignore[arg-type]
    assert one == {"team-b": 2048}
    # A budget of 0 turns every index off: no graph is held.
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)
    assert asyncio.run(index_build.graph_bytes_by_namespace(plane, "acme", None)) == {}  # type: ignore[arg-type]


def test_index_memory_counts_no_figure_the_release_before_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The release before wrote the sum of every graph of the deployment, every org's,
    into a row it failed for the index cache; its ready rows hold serialized bytes.
    Neither figure is the namespace's own, so neither lands in the org's summary until
    this release's pass records one."""
    deployment = 9 * 2**30
    failed = {"reason": vi.CACHE_TOO_SMALL, vi.GRAPH_BYTES: deployment}
    # The failed row carries `ready_at` only so that the case reaches `loaded_bytes()`.
    states = [
        _state("team-a", vi.READY, _counted(4096)),
        _state("team-b", vi.FAILED, failed, **{vi.READY_AT: 10}),
        _state("team-c", vi.READY, {vi.GRAPH_BYTES: 512}),
    ]

    async def org_build_states(spec: Any, org: str) -> list[IndexState]:
        return states

    monkeypatch.setattr(index_build.index_state, "org_build_states", org_build_states)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    plane = SimpleNamespace(spec=SimpleNamespace(index_table="chunk_vector_index"))
    every = asyncio.run(index_build.graph_bytes_by_namespace(plane, "acme", None))  # type: ignore[arg-type]
    assert every == {"team-a": 4096}


def _events(*fields: dict[str, Any]) -> list[dict[str, Any]]:
    return [event_row(ts=NOW, **f) for f in fields]


@sql_test
def test_storage_apportions_each_parts_bytes_by_row_share(tmp_path: Path) -> None:
    rows = _events(
        *({"namespace": "team-a"} for _ in range(30)),
        *({"namespace": "team-b"} for _ in range(10)),
        *({"org": "globex", "namespace": "team-a"} for _ in range(20)),
    )
    ch = KeptCH(
        tmp_path,
        ddl("agent_events"),
        ddl("knowledge_sources"),
        # Keyed by org with no namespace column: nothing of it is a namespace's.
        ddl("principal_groups"),
    )
    asyncio.run(ch.execute(insert_sql("loom.agent_events", rows)))
    for org in ("acme", "globex"):
        asyncio.run(
            ch.execute(
                insert_sql(
                    "loom.knowledge_sources",
                    [
                        {
                            "org": org,
                            "namespace": "team-a",
                            "name": "docs",
                            "kind": "notion",
                            "version": 1,
                        }
                    ],
                )
            )
        )
    asyncio.run(
        ch.execute(
            insert_sql(
                "loom.principal_groups",
                [{"org": "acme", "group_id": "eng", "members": [ALICE], "version": 1}],
            )
        )
    )
    acme = asyncio.run(usage_measures.storage_by_namespace("acme", "", {}, ch=ch))
    globex = asyncio.run(usage_measures.storage_by_namespace("globex", "", {}, ch=ch))
    (parts,) = asyncio.run(
        ch.query_all(
            "SELECT sum(bytes_on_disk) AS bytes, groupUniqArray(table) AS tables FROM system.parts "
            "WHERE database = 'loom' AND active"
        )
    )
    assert sorted(parts["tables"]) == ["agent_events", "knowledge_sources", "principal_groups"]
    (groups,) = asyncio.run(
        ch.query_all(
            "SELECT sum(bytes_on_disk) AS bytes FROM system.parts "
            "WHERE database = 'loom' AND table = 'principal_groups' AND active"
        )
    )
    # Every byte of the tables keyed by org and namespace is some namespace's, within rounding.
    held = sum(acme.values()) + sum(globex.values())
    assert abs(held - (int(parts["bytes"]) - int(groups["bytes"]))) <= 4
    assert set(acme) == {"team-a", "team-b"}
    assert set(globex) == {"team-a"}
    # team-a holds three times team-b's events, and its source's row besides.
    assert acme["team-a"] > 3 * acme["team-b"]
    scoped = asyncio.run(
        usage_measures.storage_by_namespace(
            "acme", " AND namespace IN {names:Array(String)}", {"names": ["team-b"]}, ch=ch
        )
    )
    assert scoped == {"team-b": acme["team-b"]}


# The statements the query log holds: (type, quota key, tag, user CPU microseconds).
_LOG = [
    ("QueryStart", "acme:" + ALICE, "memory.ask req-a", 9_000_000),
    ("QueryFinish", "acme:" + ALICE, "memory.ask req-a", 1_500_000),
    # Unkeyed (auth off, or a worker statement): joined by its tag alone.
    ("QueryFinish", "", "memory.ask req-a", 500_000),
    ("QueryFinish", "acme:" + BOB, "memory.ask req-b", 250_000),
    ("ExceptionWhileProcessing", "acme:" + BOB, "memory.ask req-b", 250_000),
    # Another org's statement under the same id counts nothing here.
    ("QueryFinish", "globex:eve@example.com", "memory.ask req-b", 7_000_000),
    # Another operation's statement under the same id counts nothing for this call.
    ("QueryFinish", "acme:" + BOB, "memory.search req-b", 6_000_000),
    ("QueryFinish", "", f"worker.knowledge_source_sync.turn {TURN_ID}", 4_000_000),
    # A caller's own id, sent by two agents' calls: its CPU is theirs together.
    ("QueryFinish", "acme:" + CAROL, "memory.ask req-c", 1_000_000),
    # A statement tagged with no request id joins nothing.
    ("QueryFinish", "", "worker.code_ingest", 3_000_000),
    ("QueryFinish", "globex:eve@example.com", "memory.ask req-x", 5_000_000),
]


def _log_setup() -> list[str]:
    values = ", ".join(
        f"(today(), '{t}', '{q}', '{c}', map('UserTimeMicroseconds', {us}, 'SystemTimeMicroseconds', 0))"
        for t, q, c, us in _LOG
    )
    return [
        "CREATE TABLE loom.query_log_copy (event_date Date, type String, quota_key String, "
        "log_comment String, ProfileEvents Map(String, UInt64)) ENGINE = MergeTree ORDER BY event_date",
        f"INSERT INTO loom.query_log_copy VALUES {values}",
    ]


def _two_models() -> _Accumulator:
    acc = _Accumulator()
    acc.add_embed("text-embedding-3-large", 2000)
    acc.add_llm("gpt-4.1-mini", 400, 30)
    return acc


def _compute_client(path: Path | None = None) -> LocalCH | KeptCH:
    """The ledger, the groups and the query log; kept under `path` when given, for a read
    that sends an external table."""
    acc = _two_models()
    rows = _events(
        {
            "request_id": "req-a",
            "subject": ALICE,
            "bot": "triage-bot",
            "upstream_cost_usd": acc.cost_usd,
            "cost_by_model": acc.breakdown(),
        },
        {"request_id": "req-b", "subject": BOB},
        # A row of another operation under the same id joins its own statements, of which
        # there are none.
        {"request_id": "req-b", "subject": BOB, "kind": "worker", "operation": "worker.mine"},
        {
            "request_id": TURN_ID,
            "kind": "worker",
            "operation": "worker.knowledge_source_sync.turn",
            "args": {"source_id": SOURCE_ID},
        },
        {"request_id": "req-c", "subject": CAROL, "agent": "agent-a"},
        {"request_id": "req-c", "subject": CAROL, "agent": "agent-b"},
        {"request_id": "req-x", "org": "globex"},
        {"request_id": ""},
    )
    groups = [
        {"org": "acme", "group_id": "eng", "members": [ALICE, BOB], "version": 1},
        {"org": "acme", "group_id": "ops", "members": [ALICE], "version": 1},
    ]
    setup = [
        ddl("agent_events"),
        ddl("agent_events_private"),
        ddl("principal_groups"),
        *(insert_sql("loom.agent_events", [r]) for r in rows),
        *(insert_sql("loom.principal_groups", [g]) for g in groups),
        *_log_setup(),
    ]
    return KeptCH(path, *setup) if path else LocalCH(*setup)


def _compute(
    dims: list[str], keys: list[tuple[Any, ...]] | None = None, path: Path | None = None
) -> tuple[dict[tuple[Any, ...], float], float]:
    """Each row's CPU seconds, of the tuples `keys` (default: every tuple of the ledger's
    own columns), and the total, each call counted once."""
    scope_where, scope_params = cost_store.namespace_scope("team-a")
    where, params = cost_store.summary_where(
        "acme", TODAY, TODAY, scope_where=scope_where, scope_params=scope_params, filters={}
    )
    client = _compute_client(path)
    if keys is None:
        held = asyncio.run(
            client.query_all(
                f"SELECT DISTINCT {cost_store.select_dims(dims) or '1 AS one'} "
                f"FROM {cost_store.scan_source(dims)} "
                "WHERE org = {org:String} AND request_id != ''" + where,
                params,
            )
        )
        keys = [tuple(r[d] for d in dims) for r in held]

    async def on_every_replica(
        ch: Any, sql: str, table: str, bound: dict[str, Any], external_data: Any = None
    ) -> Any:
        assert all(_field_bytes(v) <= FIELD_BYTES for v in bound.values())
        return await client.query_all(
            sql.replace("{source}", "loom.query_log_copy"), bound, external_data=external_data
        )

    groups = asyncio.run(cost_store.scan_table("acme", dims))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(usage_measures, "on_every_replica", on_every_replica)
        rows, total = asyncio.run(
            usage_measures.compute_rows(
                where,
                params,
                dims=dims,
                of_rows=[dict(zip(dims, k, strict=True)) for k in keys],
                include_marked=False,
                groups=groups,
                ch=client,  # type: ignore[arg-type]
            )
        )
    return {tuple(r[d] for d in dims): round(float(r["compute_cpu_s"]), 6) for r in rows}, total


# req-a, req-b, the turn and req-c, each once.
ONCE = 2.0 + 0.5 + 4.0 + 1.0


@sql_test
def test_compute_counts_a_call_in_each_row_it_falls_in_and_once_in_the_total() -> None:
    assert _compute([]) == ({(): ONCE}, ONCE)
    assert _compute(["bot"]) == ({("triage-bot",): 2.0, ("",): 5.5}, ONCE)
    assert _compute(["source"]) == ({(SOURCE_ID,): 4.0, ("",): 3.5}, ONCE)
    # A row joins the statements of its own operation: the worker row under req-b none.
    assert _compute(["operation"]) == (
        {("memory.ask",): 3.5, ("worker.knowledge_source_sync.turn",): 4.0},
        ONCE,
    )
    # req-c's rows name two agents: its CPU is in both rows, and once in the total.
    assert _compute(["agent"]) == ({("agent-a",): ONCE, ("agent-b",): 1.0}, ONCE)
    assert _compute(["day", "idp_group"]) == (
        {
            (TODAY.isoformat(), "group:eng"): 2.5,
            (TODAY.isoformat(), "group:ops"): 2.0,
            (TODAY.isoformat(), ""): 5.0,
        },
        ONCE,
    )
    # An op of two models counts in both rows, as its `ops` do.
    models = [("gpt-4.1-mini",), ("text-embedding-3-large",), ("",)]
    by_model, once = _compute(["model"], models)
    assert by_model[("gpt-4.1-mini",)] == by_model[("text-embedding-3-large",)] == 2.0
    assert once == ONCE


@sql_test
def test_compute_answers_only_the_summarys_tuples_and_the_whole_total() -> None:
    # The summary returned the bot row alone (a cut): the read answers no other row, and
    # its total still counts every call once.
    assert _compute(["bot"], [("triage-bot",)]) == ({("triage-bot",): 2.0}, ONCE)
    assert _compute(["day", "bot"], [(TODAY, "")]) == ({(TODAY.isoformat(), ""): 5.5}, ONCE)
    assert _compute(["source"], []) == ({}, ONCE)


def _field_bytes(value: object) -> int:
    """A bound parameter's size as the server measures its form field: bytes of UTF-8."""
    return len(format_bind_value(value).encode())


# The summary's cap of rows, each a uuid-shaped source id: whole, one parameter of them is
# past the server's default field limit of 128 KiB.
CAPPED_SOURCES = [(str(uuid.UUID(int=i)),) for i in range(LIMIT)]


@sql_test
def test_compute_answers_the_summarys_capped_rows_through_parameters_that_each_fit() -> None:
    keys = [(SOURCE_ID,), ("",), *CAPPED_SOURCES[2:]]
    assert _field_bytes([list(k) for k in keys]) > 128 * 1024
    assert _compute(["source"], keys) == ({(SOURCE_ID,): 4.0, ("",): 3.5}, ONCE)


@pytest.mark.parametrize(
    ("dims", "keys"),
    [
        (["source"], CAPPED_SOURCES),
        (
            ["day", "agent", "operation"],
            [(TODAY, f"agent-{i:04d}", "memory.search") for i in range(LIMIT)],
        ),
    ],
)
def test_compute_binds_the_summarys_tuples_in_parameters_that_each_fit_a_form_field(
    monkeypatch: pytest.MonkeyPatch, dims: list[str], keys: list[tuple[Any, ...]]
) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    async def on_every_replica(
        ch: Any, sql: str, table: str, params: dict[str, Any], external_data: Any = None
    ) -> list[Any]:
        seen.append((sql, params))
        return []

    monkeypatch.setattr(usage_measures, "on_every_replica", on_every_replica)
    asyncio.run(
        usage_measures.compute_rows(
            "",
            {"org": "acme", "from_d": TODAY, "to_d": TODAY},
            dims=dims,
            of_rows=[dict(zip(dims, k, strict=True)) for k in keys],
            include_marked=False,
            groups=None,
            ch=None,  # type: ignore[arg-type]
        )
    )
    ((sql, params),) = seen
    bound = {name: value for name, value in params.items() if name.startswith("keys")}
    assert len(bound) > 1
    assert all(_field_bytes(value) <= FIELD_BYTES for value in bound.values())
    # Every tuple, as text, in order, each in one parameter the statement reads.
    assert [k for value in bound.values() for k in value] == [[str(v) for v in k] for k in keys]
    assert all(f"{{{name}:Array(Array(String))}}" in sql for name in bound)


@sql_test
def test_compute_by_group_under_postgres_joins_the_heads_memberships(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The head holds the groups and the ClickHouse rows stopped at its copy: Bob left eng
    and Carol joined sre after it, in the head alone, and the compute rows follow the head."""

    async def memberships(org: str, *, at_most: int | None) -> str:
        assert org == "acme"
        # As Postgres writes the text.
        return (
            f'{{"member" : "{ALICE}", "group_id" : "eng"}}\n'
            f'{{"member" : "{CAROL}", "group_id" : "sre"}}'
        )

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_groups, "memberships", memberships)
    keys = [("group:eng",), ("group:sre",), ("",)]
    # req-a in eng, req-c in sre, and req-b and the turn in no group.
    assert _compute(["idp_group"], keys, tmp_path) == (
        {("group:eng",): 2.0, ("group:sre",): 1.0, ("",): 4.5},
        ONCE,
    )


@sql_test
def test_a_summary_by_group_with_compute_reads_the_heads_memberships_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Under Postgres the summary's scan and its compute read join the same memberships,
    read from the head once for the request."""
    read: list[str] = []

    async def memberships(org: str, *, at_most: int | None) -> str:
        read.append(org)
        return (
            f'{{"member" : "{ALICE}", "group_id" : "eng"}}\n'
            f'{{"member" : "{CAROL}", "group_id" : "sre"}}'
        )

    client = _compute_client(tmp_path)

    async def on_every_replica(
        ch: Any, sql: str, table: str, bound: dict[str, Any], external_data: Any = None
    ) -> Any:
        return await client.query_all(
            sql.replace("{source}", "loom.query_log_copy"), bound, external_data=external_data
        )

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_groups, "memberships", memberships)
    monkeypatch.setattr(cost_app, "get_client", lambda: client)
    monkeypatch.setattr(usage_measures, "on_every_replica", on_every_replica)
    inp = CostSummaryInput(
        org="acme",
        namespace="team-a",
        from_date=TODAY,
        to_date=TODAY,
        group_by=["idp_group"],
        measures=["compute"],
    )
    out = asyncio.run(cost_app.handle_cost_summary(inp))
    assert read == ["acme"]
    assert {r.idp_group: (r.ops, r.compute_cpu_s) for r in out.rows} == {
        "group:eng": (1, 2.0),
        "group:sre": (2, 1.0),
        "": (4, 4.5),
    }
    assert out.total_compute_cpu_s == ONCE


@pytest.mark.parametrize("cluster_known", [True, False])
def test_an_every_replica_read_sends_its_external_table(
    monkeypatch: pytest.MonkeyPatch, cluster_known: bool
) -> None:
    """The table goes with the read over the cluster, and with the read of the connected
    server alone when the server does not know the cluster."""
    table = ExternalData(file_name="t", data=b"", fmt="JSONEachRow", structure="member String")
    sent: list[tuple[str, Any]] = []

    class _Client:
        async def query_all(
            self, sql: str, params: dict[str, Any], *, external_data: Any = None
        ) -> list[Any]:
            sent.append((sql, external_data))
            if "clusterAllReplicas" in sql and not cluster_known:
                raise RuntimeError("Code: 701. DB::Exception: Requested cluster 'c' not found")
            return []

    monkeypatch.setattr(settings, "ch_cluster", "c")
    asyncio.run(
        usage.on_every_replica(
            _Client(),  # type: ignore[arg-type]
            "SELECT 1 FROM {source}",
            "system.query_log",
            {},
            external_data=table,
        )
    )
    assert [data for _, data in sent] == ([table] if cluster_known else [table, table])
    assert "clusterAllReplicas" in sent[0][0]


def test_compute_reads_every_replica_with_the_orgs_quota_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    async def on_every_replica(
        ch: Any, sql: str, table: str, params: dict[str, Any], external_data: Any = None
    ) -> list[Any]:
        seen.append((table, params))
        return [{"whole": 1, "compute_cpu_s": 1.5}]

    monkeypatch.setattr(usage_measures, "on_every_replica", on_every_replica)
    rows, total = asyncio.run(
        usage_measures.compute_rows(
            "",
            {"org": "acme", "from_d": TODAY, "to_d": TODAY},
            dims=[],
            of_rows=[],
            include_marked=False,
            groups=None,
            ch=None,  # type: ignore[arg-type]
        )
    )
    assert (rows, total) == ([{"whole": 1, "compute_cpu_s": 1.5}], 1.5)
    ((table, params),) = seen
    assert (table, params["org_key"]) == ("system.query_log", "acme:")
    assert "keys" not in params
