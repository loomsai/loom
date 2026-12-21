"""The statements ops.incidents reads, on clickhouse-local over the production tables:
the failure streaks of this deployment's enabled workers, the org's calls per SLO class
that failed on the server (with, in the ClickHouse-only mode, the objectives' windows),
the org's document sources whose last turn failed, and its Slack sources whose oldest
followed channel waits for its notice past the cutoff."""

from __future__ import annotations

import json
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
    ("o1", "team", "chat", "mirrored", "shared", "slack", 1, 1),  # a mirrored Slack source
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
    ("o1", "team", "knowledge_source:chat", "failed", "2026-03-09T00:00:00+00:00", 1),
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


# Sources whose oldest followed channel waits for its notice: (namespace, source, access,
# credential mode, source kind, active, the time its oldest channel began to wait; '' for
# none). A mirrored Slack source's namespace row keeps the time alone.
_FOLLOWING = [
    ("team", "past", "namespace", "shared", "slack", 1, "2026-03-01T08:00:00+00:00"),
    ("team", "inside", "namespace", "shared", "slack", 1, "2026-03-05T00:00:00+00:00"),
    ("team", "edge", "namespace", "shared", "slack", 1, "2026-03-02T00:00:00+00:00"),
    ("team", "settled", "namespace", "shared", "slack", 1, ""),  # none waits: an empty object
    ("ops", "older", "namespace", "shared", "slack", 1, "2026-02-27T00:00:00+00:00"),
    ("paused", "idle", "namespace", "shared", "slack", 1, "2026-02-01T00:00:00+00:00"),
    ("col-board", "minutes", "namespace", "shared", "slack", 1, "2026-02-28T00:00:00+00:00"),
    ("team", "drive", "mirrored", "shared", "gdrive", 1, "2026-02-01T00:00:00+00:00"),
    ("team", "linked", "mirrored", "connected", "slack", 1, "2026-02-01T00:00:00+00:00"),
    ("team", "private", "mirrored", "shared", "slack", 1, "2026-02-26T00:00:00+00:00"),
    ("team", "recent", "mirrored", "shared", "slack", 1, "2026-03-04T00:00:00+00:00"),
    ("team", "removed", "namespace", "shared", "slack", 0, "2026-02-01T00:00:00+00:00"),
    (_MIRROR, "copy", "namespace", "shared", "slack", 1, "2026-02-01T00:00:00+00:00"),
]
_CUTOFF = "2026-03-02T00:00:00+00:00"


def _waiting_rows() -> list[str]:
    registry = ", ".join(
        f"('o1', '{ns}', '{name}', '{access}', '{mode}', '{kind}', {active}, 1)"
        for ns, name, access, mode, kind, active, _ in _FOLLOWING
    )

    def detail(name: str, access: str, since: str) -> str:
        oldest = {"id": f"C0{name.upper()}", "name": f"eng-{name}", "since": since}
        if access == "mirrored":
            oldest = {"since": since}
        return json.dumps({"status": "ok", "follow_pending_oldest": oldest if since else {}})

    states = ", ".join(
        f"('o1', '{ns}', 'knowledge_source:{name}', '{detail(name, access, since)}', 1)"
        for ns, name, access, _, _, _, since in _FOLLOWING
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


async def test_the_waiting_read_names_each_served_source_past_the_cutoff_the_longest_first() -> (
    None
):
    """Fails when a source inside the cutoff, one with no channel waiting, a mirrored
    source that is not a shared Slack one, a removed source, a mirror's own state or an
    inactive namespace's source is named, or when the sample is not the longest waiting
    first. A shared mirrored Slack source is named with no channel id or name."""
    from server.knowledge.store import sources

    ch: Any = LocalCH(*_waiting_rows())

    waiting, sample = await sources.notice_waiting_sources(
        "o1", sample=5, cutoff=_CUTOFF, scope="", scope_params={}, ch=ch
    )

    assert waiting == 5
    assert sample == [
        {
            "namespace": "team",
            "name": "private",
            "channel_id": "",
            "channel_name": "",
            "waiting_since": "2026-02-26T00:00:00+00:00",
        },
        {
            "namespace": "ops",
            "name": "older",
            "channel_id": "C0OLDER",
            "channel_name": "eng-older",
            "waiting_since": "2026-02-27T00:00:00+00:00",
        },
        {
            "namespace": "col-board",
            "name": "minutes",
            "channel_id": "C0MINUTES",
            "channel_name": "eng-minutes",
            "waiting_since": "2026-02-28T00:00:00+00:00",
        },
        {
            "namespace": "team",
            "name": "past",
            "channel_id": "C0PAST",
            "channel_name": "eng-past",
            "waiting_since": "2026-03-01T08:00:00+00:00",
        },
        {
            "namespace": "team",
            "name": "edge",
            "channel_id": "C0EDGE",
            "channel_name": "eng-edge",
            "waiting_since": "2026-03-02T00:00:00+00:00",
        },
    ]
    waiting, sample = await sources.notice_waiting_sources(
        "o1", sample=2, cutoff="2026-02-27T23:59:59+00:00", scope="", scope_params={}, ch=ch
    )
    assert (waiting, [s["name"] for s in sample]) == (2, ["private", "older"])
    assert await sources.notice_waiting_sources(
        "o2", sample=5, cutoff=_CUTOFF, scope="", scope_params={}, ch=ch
    ) == (0, [])


@pytest.mark.parametrize("readable", [[], ["col-board"]], ids=["no-grant", "granted"])
async def test_the_waiting_read_leaves_out_the_collections_the_caller_cannot_read(
    monkeypatch: pytest.MonkeyPatch, readable: list[str]
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from server.auth import context
    from server.knowledge.store import sources

    admin = SimpleNamespace(has_role=lambda role: False)
    monkeypatch.setattr(context, "current_auth", lambda: admin)
    monkeypatch.setattr("server.auth.sharing.readable", AsyncMock(return_value=readable))
    where, params = await context.collection_clause("o1")
    ch: Any = LocalCH(*_waiting_rows())

    waiting, sample = await sources.notice_waiting_sources(
        "o1", sample=5, cutoff=_CUTOFF, scope=where, scope_params=params, ch=ch
    )

    names = [s["name"] for s in sample]
    assert (waiting, names) == (
        (5, ["private", "older", "minutes", "past", "edge"])
        if readable
        else (4, ["private", "older", "past", "edge"])
    )


def test_the_waiting_and_failing_reads_share_one_served_source_filter() -> None:
    """Fails when one of the two statements drifts from the filter that holds them to the
    sources every reader of their namespace sees, on either authority, or when the failing
    read admits a mirrored Slack source the waiting read admits."""
    from server.knowledge.store import pg_sources, sources

    scope = " AND namespace != 'x'"
    served, waiting = sources._SERVED_STATES, sources._WAITING_STATES
    assert f"{scope}{served}" in sources._failing_sources_sql(scope)
    assert f"{scope}{waiting}" in sources._notice_waiting_sql(scope)
    slack = "(access = 'mirrored' AND source_kind = 'slack')"
    assert slack in waiting and slack not in served
    assert pg_sources._served(scope) in pg_sources._failing(scope)
    assert pg_sources._served(scope, mirrored_slack=True) in pg_sources._notice_waiting(scope)


async def test_a_source_whose_only_waiting_channel_the_app_left_is_no_longer_named() -> None:
    """Removing the app from a channel settles its wait with nothing read: fails when the
    resolutions that drop the source's only waiting channel leave a `follow_pending_oldest`
    the waiting read still names. The states are the follow item's own resolutions: the
    channel found, then missing from two complete listings."""
    from server.knowledge.domain import slack_follow
    from server.knowledge.store import sources

    notice = "a" * 64
    found = [
        slack_follow.Candidate("C0API", "eng-api", private=False, shared=False, archived=False)
    ]

    def resolved(
        listings: list[list[slack_follow.Candidate]], at: str = "2026-02-27T00:00:00+00:00"
    ) -> str:
        entries: dict[str, Any] = {}
        follow = slack_follow.FollowItem(("eng-*",))
        for listed in listings:
            entries = dict(
                slack_follow.resolve(
                    listed,
                    entries,
                    follow=follow,
                    explicit=frozenset(),
                    claimed=frozenset(),
                    cap=500,
                    notice_sha256=notice,
                    private_allowed=False,
                    looked_up={},
                    confirmed={},
                    now=at,
                ).entries
            )
        count, oldest = slack_follow.pending_summary(entries, {}, follow, notice)
        detail = {"slack_channels": entries, "follow_pending_count": count}
        return json.dumps(detail | {"follow_pending_oldest": oldest})

    states = {"waits": resolved([found]), "left": resolved([found, [], []])}
    ch: Any = LocalCH(
        ddl("knowledge_sources"),
        ddl("code_index_state"),
        ddl("namespaces"),
        "INSERT INTO loom.knowledge_sources (org, namespace, name, source_id, access, "
        "credential_mode, source_kind, active, version) VALUES "
        + ", ".join(
            f"('o1', 'team', '{n}', generateUUIDv4(), 'namespace', 'shared', 'slack', true, 1)"
            for n in states
        ),
        "INSERT INTO loom.code_index_state (org, namespace, state_key, detail, version) VALUES "
        + ", ".join(f"('o1', 'team', 'knowledge_source:{n}', '{d}', 1)" for n, d in states.items()),
    )

    waiting, sample = await sources.notice_waiting_sources(
        "o1", sample=5, cutoff=_CUTOFF, scope="", scope_params={}, ch=ch
    )

    assert json.loads(states["left"])["slack_channels"] == {}
    assert (waiting, [(s["name"], s["channel_id"]) for s in sample]) == (1, [("waits", "C0API")])


async def test_a_private_channel_waiting_for_its_notice_is_named_by_its_time_alone() -> None:
    """Fails when the waiting read answers the id or name of a private channel that waits
    for its notice in a namespace-access source, whose sync state is its namespace row:
    every viewer of the namespace reads the incident. A source of private channels keeps
    the waiting time alone (`slack_follow.pending_summary`)."""
    from server.knowledge.domain import slack_follow
    from server.knowledge.store import sources

    notice, since = "a" * 64, "2026-02-27T00:00:00+00:00"
    follow = slack_follow.FollowItem(("secret-*",))
    listed = [
        slack_follow.Candidate(
            "G0SECRET1", "secret-plans", private=True, shared=False, archived=False
        )
    ]
    entries = slack_follow.resolve(
        listed,
        {},
        follow=follow,
        explicit=frozenset(),
        claimed=frozenset(),
        cap=500,
        notice_sha256=notice,
        private_allowed=True,
        looked_up={},
        confirmed={},
        now=since,
    ).entries
    count, oldest = slack_follow.pending_summary(entries, {}, follow, notice, named=False)
    detail = json.dumps({"follow_pending_count": count, "follow_pending_oldest": oldest})
    ch: Any = LocalCH(
        ddl("knowledge_sources"),
        ddl("code_index_state"),
        ddl("namespaces"),
        "INSERT INTO loom.knowledge_sources (org, namespace, name, source_id, access, "
        "credential_mode, source_kind, active, version) VALUES "
        "('o1', 'team', 'secret', generateUUIDv4(), 'namespace', 'shared', 'slack', true, 1)",
        "INSERT INTO loom.code_index_state (org, namespace, state_key, detail, version) VALUES "
        f"('o1', 'team', 'knowledge_source:secret', '{detail}', 1)",
    )

    waiting, sample = await sources.notice_waiting_sources(
        "o1", sample=5, cutoff=_CUTOFF, scope="", scope_params={}, ch=ch
    )

    assert (waiting, sample) == (
        1,
        [
            {
                "namespace": "team",
                "name": "secret",
                "channel_id": "",
                "channel_name": "",
                "waiting_since": since,
            }
        ],
    )
