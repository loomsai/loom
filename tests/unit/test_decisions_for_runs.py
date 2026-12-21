"""`decisions_for_runs`: the decisions recorded under each of several runs, read with the
runs' run-id field rows, those records' states, one record statement and one read of the
writers' rows for a namespace, whatever the number of runs. And how the field rows and
states group into each run's current and departed keys, each run keeping its own share of
the field rows."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.memory.app.decision import decisions_for_runs
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.store import records
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

FIELD_ROWS = "FROM loom.memory_record_fields"
STATES = "AS current"


def _run_keys(store: RecordingCH, made: list[tuple[str, str, datetime]]) -> RecordingCH:
    """`store` answering the two key reads with one current record for each `(run, key,
    made)`."""
    return store.on(FIELD_ROWS, [{"rec": f"rec-{k}", "rid": r} for r, k, _ in made]).on(
        STATES, [{"rec": f"rec-{k}", "memory_key": k, "made": m, "current": 1} for _, k, m in made]
    )


def _record(key: str, run_id: str, minute: int) -> dict[str, Any]:
    payload = {"category": "deploy", "scenario": key, "outcome": f"o-{key}", "run_id": run_id}
    return {
        "memory_key": key,
        "rid": f"rec-{key}",
        "record_json": json.dumps(payload),
        "valid_at": None,
        "created_at": datetime(2026, 9, 11, 12, minute),
        "proposed": False,
        "identity_agent": "a",
        "user_id": "-",
        "session_id": "-",
    }


@pytest.fixture
def heads(monkeypatch: pytest.MonkeyPatch) -> list[list[tuple[str, ...]]]:
    """Each read of the writers' live rows, by its identity keys; none is found."""
    reads: list[list[tuple[str, ...]]] = []

    async def _heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], Any]:
        reads.append(keys)
        return {}

    # `writer_heads` reads them for `decisions_for_runs`.
    monkeypatch.setattr("server.memory.app.kind_records.memory_rows_by_identity_keys", _heads)
    return reads


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch, heads: list[list[tuple[str, ...]]]) -> RecordingCH:
    store = _run_keys(
        RecordingCH(),
        [
            ("r1", "d3", datetime(2026, 9, 11, 12, 3)),
            ("r2", "d2", datetime(2026, 9, 11, 12, 2)),
            ("r1", "d1", datetime(2026, 9, 11, 12, 1)),
            # A key whose record is no longer active by the time it is read.
            ("r2", "gone", datetime(2026, 9, 11, 12, 0)),
        ],
    )
    store.on(
        "AS proposed", [_record("d1", "r1", 1), _record("d2", "r2", 2), _record("d3", "r1", 3)]
    )
    return store.install(monkeypatch, "server.memory.app.decision")


def test_each_run_gets_its_decisions_newest_first(
    ch: RecordingCH, heads: list[list[tuple[str, ...]]]
) -> None:
    found = asyncio.run(decisions_for_runs("o", "n", ["r1", "r2", "r3"], per_run=10))
    assert {rid: [d.memory_key for d in rows] for rid, rows in found.items()} == {
        "r1": ["d3", "d1"],
        "r2": ["d2"],
    }
    assert found["r1"][0].outcome == "o-d3" and found["r1"][0].run_id == "r1"
    # One statement each for the field rows, their states and the records, for every run
    # of the namespace.
    (fields,) = ch.statements(FIELD_ROWS)
    assert fields.params["rids"] == ["r1", "r2", "r3"]
    assert (fields.params["org"], fields.params["ns"], fields.params["schema"]) == (
        "o",
        "n",
        "decision",
    )
    (states,) = ch.statements(STATES)
    assert states.params["ids"] == ["rec-d3", "rec-d2", "rec-d1", "rec-gone"]
    (read,) = ch.statements("AS proposed")
    assert read.params["keys"] == ["d3", "d2", "d1", "gone"]
    assert heads == [[("o", "n", "a", "-", "-", k) for k in ("d1", "d2", "d3")]]


def test_no_runs_read_nothing(ch: RecordingCH) -> None:
    assert asyncio.run(decisions_for_runs("o", "n", [])) == {}
    assert ch.calls == []


def test_a_key_whose_record_another_run_wrote_since_is_not_credited(
    monkeypatch: pytest.MonkeyPatch, heads: list[list[tuple[str, ...]]]
) -> None:
    """r1's record at the key still reads as current, but the key's record is now r2's:
    r1 lists no decision of the key."""
    store = _run_keys(RecordingCH(), [("r1", "d1", datetime(2026, 9, 11, 12, 1))])
    store.on("AS proposed", [{**_record("d1", "r2", 4), "rid": "rec-of-r2"}])
    store.install(monkeypatch, "server.memory.app.decision")
    assert asyncio.run(decisions_for_runs("o", "n", ["r1"])) == {}


def test_a_runs_decisions_are_dated_and_ordered_by_when_they_were_made(
    monkeypatch: pytest.MonkeyPatch, heads: list[list[tuple[str, ...]]]
) -> None:
    """A decision recorded last but said earlier (a mined meeting decision's valid_at) is
    dated by when it was said and sorts after the decisions made since."""
    said = datetime(2026, 9, 1, 9, 30)
    store = _run_keys(
        RecordingCH(),
        [("r1", "d3", datetime(2026, 9, 11, 12, 3)), ("r1", "d1", datetime(2026, 9, 11, 12, 1))],
    )
    store.on("AS proposed", [_record("d1", "r1", 1), {**_record("d3", "r1", 3), "valid_at": said}])
    store.install(monkeypatch, "server.memory.app.decision")
    found = asyncio.run(decisions_for_runs("o", "n", ["r1"]))
    assert [(d.memory_key, d.made_at) for d in found["r1"]] == [
        ("d1", datetime(2026, 9, 11, 12, 1).isoformat()),
        ("d3", said.isoformat()),
    ]


T = datetime(2026, 9, 11, 12, 0)
# r1 recorded k1 and revised it, stating an earlier time; recorded k3 before; and
# recorded k2, which r2 revised.
FIELDS = [
    {"rec": "a", "rid": "r1"},
    {"rec": "a2", "rid": "r1"},
    {"rec": "b", "rid": "r1"},
    {"rec": "c", "rid": "r2"},
    {"rec": "d", "rid": "r1"},
    {"rec": "a", "rid": "r1"},  # a field row read twice
]
STATE_ROWS = [
    {"rec": "a", "memory_key": "k1", "made": T + timedelta(minutes=5), "current": 0},
    {"rec": "a2", "memory_key": "k1", "made": T + timedelta(minutes=1), "current": 1},
    {"rec": "b", "memory_key": "k2", "made": T + timedelta(minutes=2), "current": 0},
    {"rec": "c", "memory_key": "k2", "made": T + timedelta(minutes=3), "current": 1},
    {"rec": "d", "memory_key": "k3", "made": T - timedelta(minutes=1), "current": 1},
    {"rec": "x", "memory_key": "k4", "made": T, "current": 1},  # no field row names it
]


def test_keys_by_run_groups_current_and_departed() -> None:
    """A run keeps a key while one of its records there is current, made when its newest
    current record was; a key revised under another run has departed from the first."""
    current = records._keys_by_run(FIELDS, STATE_ROWS, current=True, per_run=50)
    # Each key with the run's current records there.
    assert current == [
        ("r2", "k2", frozenset({"c"})),
        ("r1", "k1", frozenset({"a2"})),
        ("r1", "k3", frozenset({"d"})),
    ]
    departed = records._keys_by_run(FIELDS, STATE_ROWS, current=False, per_run=50)
    assert departed == [("r1", "k2", frozenset({"b"}))]
    # The newest made a run is kept.
    newest = records._keys_by_run(FIELDS, STATE_ROWS, current=True, per_run=1)
    assert [(run, key) for run, key, _ in newest] == [("r2", "k2"), ("r1", "k1")]


def test_run_keys_read_the_field_rows_then_their_states_once() -> None:
    """The current and the departed keys come from one read of the field rows and one of
    their states."""
    ch = RecordingCH().on(FIELD_ROWS, FIELDS).on(STATES, STATE_ROWS)
    current, departed = asyncio.run(
        records.run_decision_keys("o", "n", ["r1", "r2"], per_run=5, ch=ch)
    )
    assert current == [("r2", "k2"), ("r1", "k1"), ("r1", "k3")] and departed == [("r1", "k2")]
    (states,) = ch.statements(STATES)
    assert states.params["ids"] == ["a", "a2", "b", "c", "d"]
    assert len(ch.statements(FIELD_ROWS)) == 1
    empty = RecordingCH()
    assert asyncio.run(records.run_decision_keys("o", "n", [], per_run=5, ch=empty)) == ([], [])
    assert empty.calls == []


def test_under_postgres_a_record_is_current_while_a_head_holds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The heads name the current records, and the departed keys come from ClickHouse's
    versions of the records no head holds, read with no FINAL."""
    held = {"a2": "k1", "c": "k2", "d": "k3"}
    asked: list[list[str]] = []

    async def current_records(
        org: str, namespace: str, schema_name: str, ids: list[str]
    ) -> list[dict[str, Any]]:
        asked.append(list(ids))
        made = {s["rec"]: s["made"] for s in STATE_ROWS}
        return [{"rec": i, "memory_key": held[i], "made": made[i]} for i in ids if i in held]

    monkeypatch.setattr(records.pg, "enabled", lambda: True)
    monkeypatch.setattr(records.pg_records, "current_records", current_records)
    gone = [{**s, "current": 0} for s in STATE_ROWS if s["rec"] in ("a", "b")]
    ch = RecordingCH().on(FIELD_ROWS, FIELDS).on("false AS current", gone)
    current, departed = asyncio.run(
        records.run_decision_keys("o", "n", ["r1", "r2"], per_run=5, ch=ch)
    )
    assert current == [("r2", "k2"), ("r1", "k1"), ("r1", "k3")] and departed == [("r1", "k2")]
    assert asked == [["a", "a2", "b", "c", "d"]]
    (versions,) = ch.statements("false AS current")
    assert versions.params["ids"] == ["a", "b"] and "FINAL" not in versions.sql
    assert ch.statements("loom.memory_records FINAL") == []
    # The current keys alone read no version from ClickHouse.
    plain = RecordingCH().on(FIELD_ROWS, FIELDS)
    found = asyncio.run(records.run_decision_records("o", "n", ["r1", "r2"], per_run=5, ch=plain))
    assert [(run, key) for run, key, _ in found] == current
    assert plain.statements("false AS current") == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_busy_run_leaves_the_other_runs_their_records(tmp_path: Path) -> None:
    """Each run keeps its own newest records: a run with more records than the whole read's
    LIMIT, all newer, loses only its own oldest and leaves another run of the read its
    records."""
    ch = KeptCH(tmp_path, ddl("memory_record_fields"), ddl("memory_records"))
    scope = {"org": "o", "namespace": "n", "schema_name": SCHEMA_NAME}
    for i, run_id in enumerate(("busy", "quiet"), start=1):
        rec = str(uuid.UUID(int=i))
        field = {"record_id": rec, "field_name": "run_id", "field_type": "string"}
        asyncio.run(
            ch.insert(
                "loom.memory_record_fields",
                [{**scope, **field, "value_string": run_id, "created_at": T}],
            )
        )
        asyncio.run(
            ch.insert(
                "loom.memory_records",
                [{**scope, "record_id": rec, "memory_key": f"decision:{run_id}", "created_at": T}],
            )
        )
    # Newer busy records, as many as the read's LIMIT holds for both runs.
    asyncio.run(
        ch.execute(
            "INSERT INTO loom.memory_record_fields (org, namespace, schema_name, record_id,"
            " field_name, field_type, value_string, created_at)"
            " SELECT 'o', 'n', {schema:String}, generateUUIDv4(number), 'run_id', 'string',"
            " 'busy', {at:DateTime} FROM numbers({n:UInt32})",
            {
                "schema": SCHEMA_NAME,
                "at": T + timedelta(minutes=1),
                "n": 2 * records.RUN_RECORDS_MAX,
            },
        )
    )
    keys = asyncio.run(
        records.decision_keys_for_runs("o", "n", ["busy", "quiet"], per_run=50, ch=ch)
    )
    assert keys == [("quiet", "decision:quiet")]
