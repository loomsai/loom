"""The exposure ledger: one row per read, keyed on the token,
carrying the returned keys and a query digest — never the text.

Pure unit: the builder, the gate, the batch the rows are sent in, the hit projection,
the SQL shapes and the table shapes in the schema dump. No ClickHouse.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.jwt import AuthInfo, mint_token, verify_token
from server.memory.app import after_write
from server.memory.app import exposure_ledger as led
from server.memory.store import exposure_ledger as store
from tests.unit.clock_fake import ManualClock, idle_time
from tests.unit.schema_ddl import column_names, ddl

_SECRET = "unit-secret-unit-secret-unit-secret-32"


def _auth(**kw) -> AuthInfo:
    base = dict(
        subject="sa:shop-bot",
        org="acme",
        namespaces=("shop",),
        roles=(),
        is_service_account=True,
    )
    base.update(kw)
    return AuthInfo(**base)


def test_digest_is_the_agent_events_shape_and_never_the_text():
    d = led.query_digest("I lost previous example queries, please enter them")
    assert re.fullmatch(r"sha256:[0-9a-f]{16}/\d+", d)
    assert "previous" not in d
    assert led.query_digest("") == "" and led.query_digest(None) == ""
    assert led.query_digest("same") == led.query_digest("same")


def test_row_carries_the_token_subject_not_only_the_agent():
    row = led.build_row(
        operation="memory.search",
        org="acme",
        namespace="shop",
        agent="webshop",
        user_id="u1",
        session_id=None,
        run_id="-",
        read_scope="own_user",
        query="blue headphones",
        top_k=5,
        keys=["k1", "k2"],
        below_floor=1,
        auth=_auth(token_id="jti-9"),
        request_id="req-1",
    )
    assert row["actor"] == "sa:shop-bot" and row["token_id"] == "jti-9"
    assert row["agent"] == "webshop"
    assert (row["user_id"], row["session_id"], row["run_id"]) == ("u1", "-", "-")
    assert row["returned_keys"] == ["k1", "k2"] and row["returned_count"] == 2
    assert row["below_floor_count"] == 1 and row["top_k"] == 5
    assert row["read_scope"] == "own_user" and row["request_id"] == "req-1"
    assert row["query_digest"].startswith("sha256:") and "headphones" not in str(row)


def test_row_without_auth_has_empty_actor():
    row = led.build_row(operation="memory.list", org="o", namespace="n", keys=["k"], auth=None)
    assert row["actor"] == "" and row["token_id"] == ""
    assert row["operation"] == "memory.list"


@pytest.mark.parametrize(
    "named", [{}, {"agent": None}, {"agent": ""}], ids=["not passed", "None", "empty"]
)
def test_the_row_of_a_read_that_names_no_agent_carries_the_dash(named):
    """Fails when the row of a read that names no agent carries another agent than `-`,
    the label a `breadth_within` leaf keyed by agent is bound to for such a call."""
    row = led.build_row(operation="memory.keys", org="o", namespace="n", keys=["k"], **named)
    assert row["agent"] == "-"


@pytest.mark.parametrize("agent", ["webshop", "*", " ada "])
def test_the_row_carries_a_named_agent_as_given(agent):
    """Fails when the row carries another agent than the one the read names: `*` and an
    agent with white space around it are filed as they stand."""
    row = led.build_row(operation="memory.list", org="o", namespace="n", agent=agent, keys=["k"])
    assert row["agent"] == agent


def test_the_reads_whose_input_holds_no_agent_file_the_dash(monkeypatch):
    """Fails when the exposure row of `memory.inspect`, `skill.check` or `memory.keys`,
    whose inputs declare no agent, or of `memory.changes` sent with no agent or with an
    empty one, carries another agent than `-`."""
    from server.identity.api.models_skills import SkillMemoryRef
    from server.identity.app import skill_from_memories
    from server.memory.api.models_crud import MemoryKeysInput
    from server.memory.api.models_inspect import MemoryInspectInput
    from server.memory.api.models_temporal import MemoryChangesInput
    from server.memory.app import inspect as memory_inspect
    from server.memory.app import query
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_exposure_ledger_enabled", True)
    build_row = led.build_row
    built: list[dict[str, Any]] = []

    def kept(**kw: Any) -> dict[str, Any]:
        built.append(build_row(**kw))
        return built[-1]

    # The filers drop the row `record_exposure` returns. No running loop: none is written.
    monkeypatch.setattr(led, "build_row", kept)
    memory_inspect._record_exposure(
        MemoryInspectInput(org="o", namespace="n", subject="user", id="u1"), ["k1"]
    )
    skill_from_memories.note_served("o", [SkillMemoryRef(namespace="n", key="k2")])
    query._record_read_exposure("memory.keys", MemoryKeysInput(org="o", namespace="n"), ["k3"])
    since = datetime(2030, 1, 1, tzinfo=UTC)
    for changes in (
        MemoryChangesInput(org="o", namespace="n", since=since),
        MemoryChangesInput(org="o", namespace="n", since=since, agent=""),
    ):
        query._record_read_exposure("memory.changes", changes, ["k4"])
    assert [(row["operation"], row["agent"]) for row in built] == [
        ("memory.inspect", "-"),
        ("skill.check", "-"),
        ("memory.keys", "-"),
        ("memory.changes", "-"),
        ("memory.changes", "-"),
    ]


def test_a_row_filed_in_a_judged_call_carries_the_agent_the_gate_noted(monkeypatch):
    """Fails when `record_exposure`, in a request whose gate noted the agent it counts
    the call under (`request_work.note_exposed_agent`), files its row under another agent
    than the noted one, whatever agent it is handed and also while diagnostics are
    private; or when, with no note in the request or outside a request, the row carries
    another agent than the one handed, `-` for none."""
    from server.core import request_work
    from server.core.diagnostics import private_work
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_exposure_ledger_enabled", True)

    def filed(**handed: Any) -> str:
        # No running loop: the row is built and returned, not written.
        row = led.record_exposure(
            operation="context.pack", org="o", namespace="n", keys=["k"], **handed
        )
        assert row is not None
        return str(row["agent"])

    assert request_work.exposed_agent() is None
    assert (filed(agent="*"), filed()) == ("*", "-")
    with request_work.bind(request_work.RequestWork()):
        assert request_work.exposed_agent() is None
        assert (filed(agent="*"), filed()) == ("*", "-")
        request_work.note_exposed_agent("webshop")
        assert request_work.exposed_agent() == "webshop"
        assert (filed(agent="*"), filed()) == ("webshop", "webshop")
        with private_work():
            assert request_work.current() is None
            assert filed(agent="*") == "webshop"
    assert filed(agent="*") == "*"


def test_keys_of_skips_computed_rows_and_counts_below_floor():
    hits = [
        SimpleNamespace(memory_key="a", source="fact", score_components={}),
        SimpleNamespace(memory_key="derived_aggregate", source="computed", score_components={}),
        SimpleNamespace(memory_key="b", source="fact", score_components={"below_floor": 1.0}),
        SimpleNamespace(memory_key="", source="fact", score_components=None),
    ]
    keys, below = led.keys_of(hits)
    assert keys == ["a", "b"] and below == 1


def test_record_is_a_no_op_when_disabled_or_empty(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_exposure_ledger_enabled", False)
    assert (
        led.record_exposure(operation="memory.search", org="o", namespace="n", keys=["k"]) is None
    )
    monkeypatch.setattr(settings, "memory_exposure_ledger_enabled", True)
    assert led.record_exposure(operation="memory.search", org="o", namespace="n", keys=[]) is None


def test_record_builds_the_row_from_the_request_context(monkeypatch):
    from server.auth.context import set_current_auth
    from server.core.logging_config import request_id_var
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_exposure_ledger_enabled", True)
    set_current_auth(_auth())
    tok = request_id_var.set("req-42")
    try:
        # No running loop: the row is built and returned, not written.
        row = led.record_exposure(
            operation="memory.ask",
            org="acme",
            namespace="shop",
            keys=["k1"],
            query="q",
        )
    finally:
        request_id_var.reset(tok)
        set_current_auth(None)
    assert row is not None
    assert row["actor"] == "sa:shop-bot" and row["request_id"] == "req-42"
    assert row["operation"] == "memory.ask"


class _Inserts:
    """A client that keeps each insert: its table, its rows and its settings."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        self.sent.append((table, rows, kw.get("settings") or {}))


def test_the_reads_of_half_a_second_share_one_exposure_insert(monkeypatch):
    """Fails when each read sends its own insert: ten reads 40 ms apart are one insert
    of ten rows, a waited async insert sent after the answers."""
    import server.core.ch as ch_mod
    from server.settings import settings

    ch = _Inserts()
    monkeypatch.setattr(settings, "memory_exposure_ledger_enabled", True)
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)

    async def reads() -> None:
        for n in range(10):
            led.record_exposure(operation="memory.get", org="o", namespace="n", keys=[f"k{n}"])
            await asyncio.sleep(0.04)
        await after_write.drain()

    # On a manual clock the ten reads are inside one interval however slow the host.
    with asyncio.Runner() as runner, idle_time(runner.get_loop(), ManualClock()):
        runner.run(reads())
    [(table, rows, sent)] = ch.sent
    assert table == store.TABLE
    assert [row["returned_keys"] for row in rows] == [[f"k{n}"] for n in range(10)]
    assert (sent["async_insert"], sent["wait_for_async_insert"]) == (1, 1)


def test_a_memory_keys_read_does_not_lose_the_rows_its_batch_shares(monkeypatch):
    """Fails when a count larger than its UInt16 column holds reaches the batch: memory.keys
    records its default limit of 100,000 as top_k, and the insert that refuses the row loses
    the other reads' rows with it."""
    import server.core.ch as ch_mod
    from server.memory.api.models_crud import MemoryKeysInput
    from server.memory.app import query
    from server.settings import settings
    from tests.unit.insert_encoding import EncodingClient

    ch = EncodingClient()
    monkeypatch.setattr(settings, "memory_exposure_ledger_enabled", True)
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)

    async def reads() -> None:
        query._record_read_exposure("memory.keys", MemoryKeysInput(org="a", namespace="n"), ["k1"])
        led.record_exposure(operation="memory.get", org="b", namespace="n", keys=["k2"])
        await after_write.drain()

    with asyncio.Runner() as runner, idle_time(runner.get_loop(), ManualClock()):
        runner.run(reads())
    [(table, rows)] = ch.inserts
    assert table == store.TABLE
    assert [(row["operation"], row["top_k"]) for row in rows] == [
        ("memory.keys", 65_535),
        ("memory.get", 0),
    ]


def test_receipts_and_exposure_rows_share_one_sender(monkeypatch):
    """One sender per process sends both tables: the rows of one interval are one insert
    a table, sent one after the other."""
    import server.core.ch as ch_mod
    from server.memory.app import read_receipts
    from server.settings import settings

    sent: list[tuple[str, int]] = []
    out = peak = 0

    class _OneAtATime:
        async def insert(self, table: str, rows: list[dict[str, Any]], **_kw: Any) -> None:
            nonlocal out, peak
            out += 1
            peak = max(peak, out)
            await asyncio.sleep(0.01)
            sent.append((table, len(rows)))
            out -= 1

    ch = _OneAtATime()

    async def receipts(rows: list[dict[str, Any]]) -> None:
        await ch.insert("loom.read_receipts", rows)

    monkeypatch.setattr(settings, "memory_exposure_ledger_enabled", True)
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    monkeypatch.setattr(read_receipts.RECEIPTS, "insert", receipts)

    async def reads() -> None:
        for n in range(3):
            led.record_exposure(operation="memory.get", org="o", namespace="n", keys=[f"k{n}"])
            read_receipts.RECEIPTS.enqueue([{"item_key": f"k{n}"}])
        assert after_write.pending() == 1
        await after_write.drain()

    with asyncio.Runner() as runner, idle_time(runner.get_loop(), ManualClock()):
        runner.run(reads())
    assert peak == 1, "two inserts out at once"
    assert sorted(sent) == [("loom.memory_exposures", 3), ("loom.read_receipts", 3)]


def test_jti_becomes_token_id():
    import jwt as pyjwt

    tok = mint_token("sa:bot", "acme", namespaces=["shop"], roles=["viewer"], secret=_SECRET)
    payload = pyjwt.decode(tok, _SECRET, algorithms=["HS256"], options={"verify_aud": False})
    # A minted token carries a jti, and that is its id.
    assert verify_token(tok, secret=_SECRET).token_id == payload["jti"]
    # A token without a jti still has a credential id — the
    # sha256 prefix of the token itself, stable for its lifetime.
    import hashlib

    bare = pyjwt.encode(
        {k: v for k, v in payload.items() if k != "jti"},
        _SECRET,
        algorithm="HS256",
        headers={"kid": "override"},
    )
    assert (
        verify_token(bare, secret=_SECRET).token_id
        == hashlib.sha256(bare.encode()).hexdigest()[:16]
    )
    payload["jti"] = "abc-123"
    tok2 = pyjwt.encode(payload, _SECRET, algorithm="HS256", headers={"kid": "override"})
    assert verify_token(tok2, secret=_SECRET).token_id == "abc-123"


def test_summary_sql_merges_the_breadth_states():
    assert "uniqExactMerge(keys_state)" in led.SUMMARY_SQL
    assert "uniqExactMerge(calls_state)" in led.SUMMARY_SQL
    assert led.BREADTH_TABLE in led.SUMMARY_SQL
    assert "{org:String}" in led.SUMMARY_SQL and "{ns:String}" in led.SUMMARY_SQL


async def test_summarize_returns_the_rows_and_the_live_row_count(monkeypatch):
    import server.core.ch as ch_mod

    summary = [{"actor": "sa:shop-bot", "agent": "a", "distinct_keys": 3, "calls": 4}]
    counts = []

    class FakeClient:
        async def query_all(self, sql, params=None):
            return summary

        async def query_one(self, sql, params=None):
            counts.append(params)
            return {"n": 7}

    monkeypatch.setattr(ch_mod, "get_client", lambda: FakeClient())
    assert await led.summarize("acme", "shop") == (summary, 7)
    assert counts == [{"org": "acme", "ns": "shop"}]


def test_schema_has_the_ledger_the_writer_fills():
    ledger = ddl(store.TABLE.removeprefix("loom."))
    breadth = ddl(led.BREADTH_TABLE.removeprefix("loom."))
    refresh = ddl("memory_exposure_breadth_hourly_refresh")
    row = led.build_row(operation="memory.search", org="o", namespace="n", keys=["k"])
    assert set(row) <= set(column_names("memory_exposures"))
    assert "ORDER BY (org, namespace, actor, ts)" in ledger
    assert "TTL ts + toIntervalDay(180)" in ledger
    assert "`keys_state` AggregateFunction(uniqExact, String)" in breadth
    assert f"APPEND TO {led.BREADTH_TABLE}" in refresh
    assert "uniqExactState(k) AS keys_state" in refresh
    assert "ARRAY JOIN returned_keys AS k" in refresh
    # The query itself is never stored: only its digest column exists.
    assert "`query` String" not in ledger and "`query_digest` String" in ledger


def test_exposure_summary_op_is_admin_only():
    from server.memory.api.ops_memory import OPERATIONS
    from server.operations.base import Role

    op = next(o for o in OPERATIONS if o.name == "memory.exposure_summary")
    assert op.required_role == Role.ADMIN
    assert op.idempotent is True
