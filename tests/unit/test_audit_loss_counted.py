"""A fail-open audit write that loses its row is counted per process: on
`/v1/health?include=events`, as `loom.audit.dropped` and as the health problem
`audit_writes_dropped`, not only in a log line."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server import boot
from server.observability import audit


class _Refusing:
    """A store that refuses every insert."""

    async def insert(self, *_: Any, **__: Any) -> None:
        raise RuntimeError("insert refused")


class _Keeping:
    """A store that keeps what it is sent."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.rows.extend(rows)


class _Meter:
    """Keeps each observable instrument's callback by name."""

    def __init__(self) -> None:
        self.callbacks: dict[str, Any] = {}

    def _register(self, name: str, callbacks: list[Any], **_: Any) -> None:
        self.callbacks[name] = callbacks[0]

    create_observable_gauge = create_observable_counter = _register


@pytest.fixture(autouse=True)
def _no_earlier_loss(monkeypatch: pytest.MonkeyPatch) -> None:
    """The count is the process's: a row another test lost stays out of these."""
    monkeypatch.setattr(audit, "_dropped", {})


def _refuse_inserts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit, "get_client", lambda: _Refusing())


async def _emit(event_type: str) -> str:
    return await audit.emit(event_type, org="o", namespace="n", actor="a", subject={"k": 1})


def _health_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """A client of the app whose ClickHouse answers and whose process state is clean."""
    import server.main as main_module
    from server.observability import provider_health

    class _Answering:
        async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
            return {"one": 1}

    monkeypatch.setattr("server.core.ch.get_client", lambda: _Answering())
    provider_health.reset()
    monkeypatch.setattr(boot, "SKIPPED_PENDING_MIGRATIONS", ())
    monkeypatch.setattr("server.embedding.embedder._probed_dim", None)
    return TestClient(main_module.app)


async def test_a_failed_audit_insert_is_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the count, a refused insert leaves a log line and nothing an operator
    can read from the process."""
    _refuse_inserts(monkeypatch)
    assert await _emit("namespace.register") == ""
    assert audit.stats() == {"dropped": 1, "by_event_type": {"namespace.register": 1}}
    await _emit("namespace.register")
    await _emit("memory.set")
    assert audit.stats() == {
        "dropped": 3,
        "by_event_type": {"namespace.register": 2, "memory.set": 1},
    }


async def test_a_written_row_is_not_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A count that moved on every write would report loss on a healthy process."""
    kept = _Keeping()
    monkeypatch.setattr(audit, "get_client", lambda: kept)
    assert audit.stats() == {"dropped": 0, "by_event_type": {}}
    assert await _emit("namespace.register") == kept.rows[0]["row_hash"]
    await audit.emit_many(
        "memory.sensitive_read", org="o", namespace="n", actor="a", subjects=[{"k": 1}, {"k": 2}]
    )
    assert len(kept.rows) == 3
    assert audit.stats() == {"dropped": 0, "by_event_type": {}}


async def test_a_failed_batch_counts_each_of_its_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """`emit_many` loses every row of its one insert, so counting the call would
    under-report the loss."""
    _refuse_inserts(monkeypatch)
    await audit.emit_many(
        "memory.sensitive_read", org="o", namespace="n", actor="a", subjects=[{"k": 1}, {"k": 2}]
    )
    assert audit.stats() == {"dropped": 2, "by_event_type": {"memory.sensitive_read": 2}}


async def test_a_strict_write_raises_and_is_not_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """`emit_strict` fails its op, which answers the caller: that row is not a silent
    loss."""
    _refuse_inserts(monkeypatch)
    with pytest.raises(RuntimeError, match="insert refused"):
        await audit.emit_strict("skill.delete", org="o", namespace="n", actor="a")
    assert audit.stats() == {"dropped": 0, "by_event_type": {}}


async def test_the_health_events_block_reports_the_audit_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count beside the ledger's on `?include=events`, by event type and nothing
    that names a tenant."""
    client = _health_client(monkeypatch)

    events = client.get("/v1/health?include=events").json()["events"]
    assert events["audit"] == {"dropped": 0, "by_event_type": {}}
    assert {"agent_events", "stream"} <= set(events)

    _refuse_inserts(monkeypatch)
    await audit.emit(
        "namespace.register", org="acme", namespace="team", actor="user:ann", subject={"k": 1}
    )
    events = client.get("/v1/health?include=events").json()["events"]
    assert events["audit"] == {"dropped": 1, "by_event_type": {"namespace.register": 1}}
    # The block stays opt-in: a liveness probe's answer does not grow.
    assert "events" not in client.get("/v1/health").json()


async def test_the_health_problem_list_reports_the_loss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default answer lists the loss as one `warn` problem, which is what the dashboard
    banner and `loom doctor --client` read; it names the event type and no tenant, and a
    past loss does not change `status`."""
    from server import health

    client = _health_client(monkeypatch)
    before = client.get("/v1/health").json()
    assert "audit_writes_dropped" not in [p["code"] for p in before["problems"]]

    _refuse_inserts(monkeypatch)
    await audit.emit(
        "namespace.register",
        org="acme",
        namespace="team",
        actor="user:ann",
        subject={"k": "secret-value"},
    )
    body = client.get("/v1/health").json()
    listed = [p for p in body["problems"] if p["code"] == "audit_writes_dropped"]
    assert [p["severity"] for p in listed] == ["warn"]
    assert "namespace.register 1" in listed[0]["message"]
    text = json.dumps(listed[0])
    for private in ("acme", "team", "user:ann", "secret-value", "insert refused"):
        assert private not in text, private
    assert body["status"] == before["status"]
    assert "events" not in body
    # The `loom.health.problems` gauge reads the same list.
    assert "audit_writes_dropped" in [p["code"] for p in health.health_problems()]


async def test_the_metric_observes_the_count_by_event_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`loom.audit.dropped` reports each event type's lost rows, and no point while the
    process has lost none."""
    from server.observability import metrics_gauges

    meter = _Meter()
    metrics_gauges._register_health_gauges(meter)
    observe = meter.callbacks["loom.audit.dropped"]
    assert observe(None) == []

    _refuse_inserts(monkeypatch)
    await _emit("namespace.register")
    await _emit("namespace.register")
    await _emit("memory.set")
    assert {(p.attributes["event_type"], p.value) for p in observe(None)} == {
        ("namespace.register", 2),
        ("memory.set", 1),
    }
    assert all(set(p.attributes) == {"event_type"} for p in observe(None))
