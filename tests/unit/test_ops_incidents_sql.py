"""The statements ops.incidents reads, on clickhouse-local over the production tables:
the failure streaks of this deployment's enabled workers, the org's calls per SLO class
that failed on the server (with, in the ClickHouse-only mode, the objectives' windows),
and the org's document sources whose last turn failed."""

from __future__ import annotations

from typing import Any

import pytest

from server.insights.store import ops as ops_store
from server.workers import status_store
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_ENABLED = ["a", "b", "d", "e", "f", "g", "h"]

# (worker, label, minutes ago, consecutive failures, error class, version)
_PASSES = [
    ("a", "deploy:api", 60, 3, "ConnectionError", 1),
    ("a", "iso:x", 50, 5, "TimeoutError", 1),  # an isolated server's row
    ("b", "", 420, 4, "ConnectionError", 1),  # older than the 6 h window
    ("c", "deploy:api", 60, 9, "ConnectionError", 1),  # not an enabled worker
    ("d", "deploy:api", 61, 3, "ConnectionError", 1),
    ("d", "deploy:api", 61, 0, "", 2),  # a later version cleared the streak
    ("e", "deploy:api", 120, 4, "ConnectionError", 1),
    ("e", "deploy:workers:green", 30, 0, "", 1),  # its freshest pass succeeded
    ("f", "", 90, 3, "OSError", 1),  # an unlabelled deployment process
    ("g", "deployer:x", 40, 6, "ConnectionError", 1),  # `deploy` is not its first segment
    ("h", "deploy:api", 20, 2, "ConnectionError", 1),  # under the threshold
]


def _worker_rows() -> str:
    values = ", ".join(
        f"('{w}', '{label}', {ago}, {streak}, '{kind}', {version})"
        for w, label, ago, streak, kind, version in _PASSES
    )
    return (
        "INSERT INTO loom.worker_status (pass_id, worker, instance_label, pass_started, "
        "pass_finished, status, error_class, consecutive_failures, version) "
        "SELECT generateUUIDv4(), w, l, now64(3) - toIntervalMinute(m), "
        "now64(3) - toIntervalMinute(m) + toIntervalSecond(1), if(f > 0, 'error', 'ok'), k, f, v "
        "FROM values('w String, l String, m UInt32, f UInt16, k String, v UInt64', "
        f"{values})"
    )


async def _streaks(label: str) -> list[tuple[str, int, str]]:
    ch = LocalCH(ddl("worker_status"), _worker_rows())
    rows = await status_store.failing_streaks(_ENABLED, label, 3, 6, ch=ch)
    return [(r["worker"], int(r["consecutive_failures"]), r["error_class"]) for r in rows]


async def test_the_deployment_reads_its_enabled_workers_current_streaks() -> None:
    assert await _streaks("deploy:api") == [("a", 3, "ConnectionError"), ("f", 3, "OSError")]
    assert await _streaks("") == [("a", 3, "ConnectionError"), ("f", 3, "OSError")]


async def test_another_server_reads_only_its_own_label() -> None:
    assert await _streaks("iso:x") == [("a", 5, "TimeoutError")]
    assert await _streaks("deployer:x") == [("g", 6, "ConnectionError")]


def test_a_deployment_label_has_deploy_as_its_first_segment() -> None:
    assert status_store.is_deployment_label("")
    assert status_store.is_deployment_label("deploy:workers:green")
    assert not status_store.is_deployment_label("deployer:x")
    assert not status_store.is_deployment_label("iso:x")


# (minutes ago, SLO class, org, operation, requests, server errors)
_CALLS = [
    (3, "interactive", "o1", "code.search", 1600, 1600),
    (2, "interactive", "o1", "code.grep", 18, 18),
    (3, "interactive", "o2", "code.search", 50, 0),  # another org's
    (3, "", "o1", "code.search", 7, 7),  # a resume mark of the rollup
    (40, "batch", "o1", "code.search", 30, 30),  # outside the window
    (2, "read", "o1", "memory.get", 100, 15),
    (2, "read", "o1", "ops.incidents", 180, 0),  # a client's polls: not in the share
    (2, "read", "o3", "memory.get", 10, 10),
    (2, "read", "o3", "ops.incidents", 30, 0),  # nor toward the call floor
]


def _sli_rows() -> str:
    values = ", ".join(
        f"({ago}, '{cls}', '{org}', '{op}', {n}, {failed})"
        for ago, cls, org, op, n, failed in _CALLS
    )
    return (
        "INSERT INTO loom_telemetry.sli_minute (minute, slo_class, operation, transport, "
        "traffic_class, org, requests, server_errors) "
        "SELECT toStartOfMinute(now() - toIntervalMinute(m)), c, op, 'mcp', 'agent', o, r, e "
        "FROM values('m UInt32, c String, o String, op String, r UInt64, e UInt64', "
        f"{values})"
    )


async def test_the_request_read_sums_the_orgs_classes_in_the_window() -> None:
    ch = LocalCH(
        "CREATE DATABASE IF NOT EXISTS loom_telemetry",
        ddl("sli_minute", "loom_telemetry"),
        _sli_rows(),
    )

    async def read(org: str) -> list[tuple[str, int, int]]:
        rows = await ops_store.request_errors_by_class(org, 15, ch=ch)  # type: ignore[arg-type]
        return [(r["slo_class"], int(r["calls"]), int(r["failed"])) for r in rows]

    assert await read("o1") == [("interactive", 1618, 1618), ("read", 100, 15)]
    assert await read("o2") == [("interactive", 50, 0)]
    assert await read("o3") == [("read", 10, 10)]
    assert await read("o4") == []


# (minutes ago, SLO class, org, operation, requests, server errors, client errors, slow)
_OBJECTIVE_CALLS = [
    (3, "write", "o1", "memory.set", 100, 10, 5, 17),
    (20, "write", "o1", "memory.set", 50, 0, 0, 1),
    (45, "write", "o1", "memory.set", 40, 0, 0, 4),
    (200, "write", "o1", "memory.set", 30, 0, 0, 30),
    (400, "write", "o1", "memory.set", 9, 9, 0, 0),  # older than 6 hours
    (2, "read", "o1", "memory.get", 20, 0, 0, 0),
    (2, "read", "o1", "ops.incidents", 500, 0, 0, 500),  # a client's polls
    (2, "write", "o2", "memory.set", 70, 70, 0, 0),  # another org's
    (2, "", "o1", "memory.set", 7, 7, 0, 7),  # a resume mark of the rollup
]


async def test_the_objectives_read_sums_each_window_of_the_orgs_classes() -> None:
    values = ", ".join(
        f"({ago}, '{cls}', '{org}', '{op}', {n}, {server}, {client}, {slow})"
        for ago, cls, org, op, n, server, client, slow in _OBJECTIVE_CALLS
    )
    ch: Any = LocalCH(
        "CREATE DATABASE IF NOT EXISTS loom_telemetry",
        ddl("sli_minute", "loom_telemetry"),
        "INSERT INTO loom_telemetry.sli_minute (minute, slo_class, operation, transport, "
        "traffic_class, org, requests, server_errors, client_errors, slow) "
        "SELECT toStartOfMinute(now() - toIntervalMinute(m)), c, op, 'http', 'agent', o, r, "
        "s, e, w FROM values('m UInt32, c String, o String, op String, r UInt64, s UInt64, "
        f"e UInt64, w UInt64', {values})",
    )

    async def read(org: str, minutes: int) -> dict[str, dict[str, tuple[int, ...]]]:
        """Per class: the incident window's (calls, failed), then each objective window's
        (calls, failed, ok, slow)."""
        rows = await ops_store.request_objectives(org, minutes, ch=ch)
        return {
            r["slo_class"]: {
                "": (int(r["calls"]), int(r["failed"])),
                **{
                    w: tuple(int(r[f"{n}_{w}"]) for n in ("calls", "failed", "ok", "slow"))
                    for w in ("5m", "30m", "1h", "6h")
                },
            }
            for r in rows
        }

    write = {
        "5m": (100, 10, 85, 17),
        "30m": (150, 10, 135, 18),
        "1h": (190, 10, 175, 22),
        "6h": (220, 10, 205, 52),
    }
    read_class = dict.fromkeys(("5m", "30m", "1h", "6h"), (20, 0, 20, 0))
    assert await read("o1", 15) == {
        "read": {"": (20, 0), **read_class},
        "write": {"": (100, 10), **write},
    }
    # A window longer than 6 hours counts its calls; the objectives' windows stay.
    assert (await read("o1", 480))["write"] == {"": (229, 19), **write}
    failing = dict.fromkeys(("5m", "30m", "1h", "6h"), (70, 70, 0, 0))
    assert await read("o2", 15) == {"write": {"": (70, 70), **failing}}
    assert await read("o3", 15) == {}


_MIRROR = "acl-" + "a" * 24

# (org, namespace, source, access, credential mode, source kind, active, version)
_REGISTRY = [
    ("o1", "team", "decks", "namespace", "shared", "gdrive", 1, 1),
    ("o1", "ops", "runbooks", "namespace", "shared", "notion", 1, 1),
    ("o1", "team", "notes", "namespace", "shared", "gdrive", 1, 1),
    ("o1", "team", "fixed", "namespace", "shared", "gdrive", 1, 1),
    ("o1", "team", "broke", "namespace", "shared", "gdrive", 1, 1),
    ("o1", "team", "drive", "mirrored", "shared", "gdrive", 1, 1),  # a mirrored source
    ("o1", "team", "mine", "mirrored", "connected", "notion", 1, 1),  # a person's own
    ("o1", "team", "linked", "namespace", "connected", "gdrive", 1, 1),  # a connected one
    ("o1", _MIRROR, "drive-id", "namespace", "shared", "gdrive", 1, 1),  # in a mirror
    ("o1", "team", "gone", "namespace", "shared", "gdrive", 1, 1),
    ("o1", "team", "gone", "namespace", "shared", "gdrive", 0, 2),  # removed since
    ("o1", "team", "agent", "namespace", "shared", "mcp", 1, 1),  # a worker source
    ("o1", "team", "meet", "namespace", "shared", "recording", 1, 1),
    ("o1", "team", "fresh", "namespace", "shared", "gdrive", 1, 1),
    ("o1", "paused", "old", "namespace", "shared", "gdrive", 1, 1),  # an inactive namespace
    ("o2", "team", "decks", "namespace", "shared", "gdrive", 1, 1),  # another org's
    ("o1", "col-board", "minutes", "namespace", "shared", "gdrive", 1, 1),  # a collection's
]

# (org, namespace, state key, status, last turn, version)
_STATES = [
    ("o1", "team", "knowledge_source:decks", "credential_invalid", "2026-03-02T00:00:00+00:00", 1),
    ("o1", "ops", "knowledge_source:runbooks", "rate_limited", "2026-03-03T00:00:00+00:00", 1),
    ("o1", "team", "knowledge_source:notes", "ok", "2026-03-04T00:00:00+00:00", 1),
    ("o1", "team", "knowledge_source:fixed", "failed", "2026-03-01T00:00:00+00:00", 1),
    ("o1", "team", "knowledge_source:fixed", "ok", "2026-03-05T00:00:00+00:00", 2),  # recovered
    ("o1", "team", "knowledge_source:broke", "ok", "2026-02-01T00:00:00+00:00", 1),
    ("o1", "team", "knowledge_source:broke", "failed", "2026-03-01T00:00:00+00:00", 2),
    ("o1", "team", "knowledge_source:drive", "failed", "2026-03-09T00:00:00+00:00", 1),
    ("o1", "team", "knowledge_source:mine", "credential_invalid", "2026-03-09T00:00:00+00:00", 1),
    ("o1", "team", "knowledge_source:linked", "failed", "2026-03-09T00:00:00+00:00", 1),
    ("o1", _MIRROR, "knowledge_source:drive-id", "failed", "2026-03-09T00:00:00+00:00", 1),
    ("o1", "team", "knowledge_source:gone", "failed", "2026-03-09T00:00:00+00:00", 1),
    ("o1", "team", "knowledge_source:agent", "failed", "2026-03-09T00:00:00+00:00", 1),
    # A meet recording source, whose turn the sync does not count as failed.
    ("o1", "team", "knowledge_source:meet", "provider_removed", "2026-03-09T00:00:00+00:00", 1),
    ("o1", "team", "knowledge_source:fresh", "", "", 1),  # asked for, never run
    ("o1", "paused", "knowledge_source:old", "failed", "2026-03-09T00:00:00+00:00", 1),
    ("o1", "team", "code_cursor:main", "failed", "2026-03-09T00:00:00+00:00", 1),  # no source's
    ("o2", "team", "knowledge_source:decks", "failed", "2026-03-09T00:00:00+00:00", 1),
    ("o1", "col-board", "knowledge_source:minutes", "failed", "2026-03-08T00:00:00+00:00", 1),
]


def _source_rows() -> list[str]:
    registry = ", ".join(
        f"('{o}', '{ns}', '{name}', '{access}', '{mode}', '{kind}', {active}, {v})"
        for o, ns, name, access, mode, kind, active, v in _REGISTRY
    )
    states = ", ".join(
        f"('{o}', '{ns}', '{key}', '"
        + (f'{{"status": "{status}", "last_synced_at": "{at}"}}' if status else "{}")
        + f"', {v})"
        for o, ns, key, status, at, v in _STATES
    )
    return [
        ddl("knowledge_sources"),
        ddl("code_index_state"),
        ddl("namespaces"),
        "INSERT INTO loom.knowledge_sources (org, namespace, name, source_id, access, "
        "credential_mode, source_kind, active, version) "
        "SELECT o, ns, n, generateUUIDv4(), a, m, k, act, v FROM values("
        "'o String, ns String, n String, a String, m String, k String, act Bool, v UInt64', "
        f"{registry})",
        f"INSERT INTO loom.code_index_state (org, namespace, state_key, detail, version) "
        f"VALUES {states}",
        "INSERT INTO loom.namespaces (org, namespace, owner_email, active) VALUES "
        "('o1', 'team', '', true), ('o1', 'paused', '', false)",
    ]


async def test_the_sources_read_counts_and_samples_the_orgs_own_failing_sources() -> None:
    from server.knowledge.store import sources

    ch: Any = LocalCH(*_source_rows())

    # No collection clause: a platform admin, or auth off, reads every collection.
    failing, sample = await sources.failing_sources(
        "o1", sample=5, scope="", scope_params={}, ch=ch
    )

    assert failing == 4
    assert sample == [
        {"namespace": "col-board", "name": "minutes", "status": "failed"},
        {"namespace": "ops", "name": "runbooks", "status": "rate_limited"},
        {"namespace": "team", "name": "decks", "status": "credential_invalid"},
        {"namespace": "team", "name": "broke", "status": "failed"},
    ]
    failing, sample = await sources.failing_sources(
        "o1", sample=2, scope="", scope_params={}, ch=ch
    )
    assert failing == 4 and [s["name"] for s in sample] == ["minutes", "runbooks"]
    assert await sources.failing_sources("o2", sample=5, scope="", scope_params={}, ch=ch) == (
        1,
        [{"namespace": "team", "name": "decks", "status": "failed"}],
    )
    assert await sources.failing_sources("o3", sample=5, scope="", scope_params={}, ch=ch) == (
        0,
        [],
    )


@pytest.mark.parametrize("readable", [[], ["col-board"]], ids=["no-grant", "granted"])
async def test_the_sources_read_leaves_out_the_collections_the_caller_cannot_read(
    monkeypatch: pytest.MonkeyPatch, readable: list[str]
) -> None:
    """The fragment `collection_clause` gives an org admin, run on the statement."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from server.auth import context
    from server.knowledge.store import sources

    admin = SimpleNamespace(has_role=lambda role: False)
    monkeypatch.setattr(context, "current_auth", lambda: admin)
    monkeypatch.setattr("server.auth.sharing.readable", AsyncMock(return_value=readable))
    where, params = await context.collection_clause("o1")
    ch: Any = LocalCH(*_source_rows())

    failing, sample = await sources.failing_sources(
        "o1", sample=5, scope=where, scope_params=params, ch=ch
    )

    names = [s["name"] for s in sample]
    if readable:
        assert (failing, names) == (4, ["minutes", "runbooks", "decks", "broke"])
    else:
        assert (failing, names) == (3, ["runbooks", "decks", "broke"])
