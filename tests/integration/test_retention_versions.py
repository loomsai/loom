"""The memory retention window on `loom.memory_versions`, against a live ClickHouse and
the running control plane.

A window (the deployment's `retention_memory_days`, or a namespace's `retention_days`)
puts a TTL of `created_at + N days` on a key's version history, and a read at another
time serves a version only while that instant is in the future. These tests apply the
window with `retention_overrides.apply`, as the retention pass does, and remove every
TTL they set. Old versions are written into `loom.memory` with an old `created_at`; the
history view copies them.

A test marked `destructive` sets a TTL on a table every tenant shares and runs
`MATERIALIZE TTL` on it: it needs a ClickHouse no deployment serves from.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.storage import retention_overrides
from tests.integration._resources import minted_identity
from tests.integration.test_past_time_get import (
    AGENT,
    _get,
    _now,
    _post,
    _put,
    _register,
    _stamp,
    admin,  # noqa: F401 — the fixture of an org admin's client, used by name
)

TABLE = "loom.memory_versions"
# A deployment window that no row of another test is older than, and the age of a row
# that is past it.
DEPLOYMENT_DAYS = 7300
ANCIENT = timedelta(days=8000)
# A namespace's window, and the age of a row that is past it.
OVERRIDE_DAYS = 30
AGED = timedelta(days=60)
# The history `test_first_modify_ttl_is_timed` alters: the write-parity rig's store.
TIMED_KEYS = 250_000
TIMED_VERSIONS = 10
ALTER_BUDGET_S = 5.0

Apply = Callable[..., Awaitable[str | None]]


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "retention")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=60,
    ) as c:
        yield c


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    """The server package's own client, which `apply` sends its statements through."""
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


def _windows(**days: int) -> Any:
    """Settings as `apply` reads them: every retention and tiering window 0 but the
    ones given."""
    from server.settings import settings

    zero = {
        name: 0
        for name in type(settings).model_fields
        if name.startswith(("retention_", "tiering_")) and name.endswith("_days")
    }
    return settings.model_copy(update={**zero, **days})


def _override(me: dict[str, str], days: int = OVERRIDE_DAYS) -> dict[str, Any]:
    """The namespace's row as the retention pass reads it from `loom.namespaces`."""
    return {"org": me["org"], "namespace": me["namespace"], "retention_days": days, "warm_days": 0}


def _planned(settings_obj: Any, overrides: list[dict[str, Any]]) -> str | None:
    """The `ALTER` composed for the history, or None when no clause is."""
    plan = retention_overrides.compute_alters(settings_obj, namespace_overrides=overrides)
    return next((sql for target, sql, _ in plan if target.table == TABLE), None)


async def _settled(ch: Any) -> None:
    """Wait until no managed table holds an unfinished mutation: `apply` defers a
    table's ALTER behind one."""
    tables = [t.table.removeprefix("loom.") for t in retention_overrides.TARGETS]
    for _ in range(240):
        row = await ch.query_one(
            "SELECT count() AS n FROM system.mutations WHERE database = 'loom'"
            " AND is_done = 0 AND table IN {tables:Array(String)}",
            {"tables": tables},
        )
        if not int((row or {}).get("n") or 0):
            return
        await asyncio.sleep(0.5)
    raise AssertionError("the managed tables still hold unfinished mutations")


def _ttl(ch_client: Any) -> str:
    """The TTL clause the history carries, '' for none."""
    full = ch_client.query(
        "SELECT engine_full FROM system.tables WHERE database = 'loom' AND name = 'memory_versions'"
    ).result_rows[0][0]
    return str(full).split(" TTL ", 1)[1].split(" SETTINGS ", 1)[0] if " TTL " in full else ""


@pytest.fixture
async def apply_windows(ch: Any) -> AsyncIterator[Apply]:
    """One retention pass with the windows a test names; returns the `ALTER` composed
    for the history. Every TTL a pass left is removed after the test."""

    async def run(overrides: list[dict[str, Any]] | None = None, **days: int) -> str | None:
        settings_obj = _windows(**days)
        await _settled(ch)
        await retention_overrides.apply(
            settings_obj, ch=ch, namespace_overrides=overrides or [], leader=True
        )
        return _planned(settings_obj, overrides or [])

    try:
        yield run
    finally:
        await run()


def _expire(ch_client: Any) -> None:
    """What a merge does in its own time: the rows past the table's TTL leave now.

    ClickHouse applies the TTL to each part on its own: with the table's
    `materialize_ttl_recalculate_only` off, `MATERIALIZE TTL` rewrites every part
    without its expired rows and returns when all are written. The table's own value,
    which leaves the rows to a merge, is set again afterwards.

    A forced merge does not serve: `OPTIMIZE ... FINAL` merges all the parts of a
    partition, and ClickHouse refuses that while one of them lacks the table's
    projection (a part a merge emptied, or one whose every row an erasure deleted) or a
    replaced part still sits between two of them. Other tests leave both, and neither
    goes at a time a test can wait for."""
    setting = f"ALTER TABLE {TABLE} MODIFY SETTING materialize_ttl_recalculate_only"
    ch_client.command(f"{setting} = 0")
    try:
        ch_client.command(f"ALTER TABLE {TABLE} MATERIALIZE TTL SETTINGS mutations_sync = 2")
    finally:
        ch_client.command(f"{setting} = 1")


def _versions(ch_client: Any, me: dict[str, str]) -> dict[str, list[int]]:
    """The versions the history physically holds for each key of the namespace."""
    rows = ch_client.query(
        "SELECT memory_key, arraySort(groupArray(version)) FROM loom.memory_versions"
        " WHERE org = {org:String} AND namespace = {ns:String} GROUP BY memory_key",
        parameters={"org": me["org"], "ns": me["namespace"]},
    ).result_rows
    return {str(key): [int(v) for v in versions] for key, versions in rows}


def _clause_days(ch_client: Any, alter: str | None, me: dict[str, str]) -> int | None:
    """The days the composed clause keeps a version of the namespace, read by running
    its expression in ClickHouse; None for no clause or the never-expiring default."""
    if alter is None:
        return None
    expr = alter.split(" MODIFY TTL ", 1)[1].removesuffix(" DELETE")
    days, never = ch_client.query(
        f"SELECT dateDiff('day', created_at, {expr}), ({expr}) >= toDateTime('2099-01-01 00:00:00')"
        " FROM (SELECT {org:String} AS org, {ns:String} AS namespace, now() AS created_at)",
        parameters={"org": me["org"], "ns": me["namespace"]},
    ).result_rows[0]
    return None if never else int(days)


async def _history(client: httpx.AsyncClient, me: dict[str, str], key: str) -> list[dict[str, Any]]:
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, "memory_key": key}
    r = await _post(client, "memory.history", body)
    assert r.status_code == 200, r.text
    return list(r.json()["rows"])


# ---------------------------------------------------------------- the rows leave


@pytest.mark.destructive
async def test_versions_follow_the_memory_window(me, ch, ch_client, apply_windows) -> None:
    """The deployment window puts the composed clause on the history, and a merge then
    removes the versions past it and no other."""
    now = _now()
    old = now - ANCIENT
    _put(ch_client, me, "old", "first", old)
    _put(ch_client, me, "old", "revised", old + timedelta(hours=1), created_at=old)
    young = now - timedelta(days=10)
    kept = [
        _put(ch_client, me, "young", "first", young),
        _put(ch_client, me, "young", "revised", young + timedelta(days=1), created_at=young),
    ]
    planned = await apply_windows(retention_memory_days=DEPLOYMENT_DAYS)
    assert planned == (
        f"ALTER TABLE {TABLE} MODIFY TTL created_at + INTERVAL {DEPLOYMENT_DAYS} DAY DELETE"
    )
    assert await retention_overrides.current_ttl_matches(ch, TABLE, planned) is True
    # The ALTER is a metadata change: both keys are whole until a merge.
    assert {k: len(v) for k, v in _versions(ch_client, me).items()} == {"old": 2, "young": 2}
    _expire(ch_client)
    assert _versions(ch_client, me) == {"young": kept}


@pytest.mark.destructive
async def test_whole_key_leaves(me, ch_client, apply_windows) -> None:
    """Every version of one life of a key carries the first write's `created_at`, so a
    key past the window leaves whole, a late revision and one with a later expiry
    included. A key deleted and written again loses its earlier life alone."""
    now = _now()
    first = now - AGED
    for age in (AGED, timedelta(days=59), timedelta(days=20), timedelta(days=2)):
        _put(ch_client, me, "whole", f"written {age.days} days ago", now - age, created_at=first)
    _put(
        ch_client,
        me,
        "whole",
        "kept by its own expiry",
        now - timedelta(hours=1),
        created_at=first,
        expires_at=now + timedelta(days=90),
    )
    gone = first + timedelta(hours=1)
    _put(ch_client, me, "reborn", "first life", first)
    _put(ch_client, me, "reborn", "first life", gone, created_at=first, tombstoned_at=gone)
    born = now - timedelta(days=2)
    current = [
        _put(ch_client, me, "reborn", "second life", born),
        _put(ch_client, me, "reborn", "revised", born + timedelta(hours=1), created_at=born),
    ]
    assert {k: len(v) for k, v in _versions(ch_client, me).items()} == {"whole": 5, "reborn": 4}
    await apply_windows([_override(me)])
    _expire(ch_client)
    assert _versions(ch_client, me) == {"reborn": current}


@pytest.mark.destructive
async def test_override_per_namespace(me, ch_client, apply_windows) -> None:
    """A namespace's `retention_days` reaches its own history alone, and wins over the
    deployment window, which every other namespace follows."""
    now = _now()
    other = {**me, "namespace": "unwindowed"}
    fresh = _put(ch_client, me, "fresh", "inside the window", now - timedelta(days=2))
    _put(ch_client, me, "aged", "past the namespace's window", now - AGED)
    aged = _put(ch_client, other, "aged", "no window reaches it", now - AGED)
    ancient = _put(ch_client, other, "ancient", "past the deployment's window", now - ANCIENT)

    planned = await apply_windows([_override(me)])
    assert planned is not None and "multiIf" in planned and "2099" in planned
    _expire(ch_client)
    assert _versions(ch_client, me) == {"fresh": [fresh]}
    assert _versions(ch_client, other) == {"aged": [aged], "ancient": [ancient]}

    _put(ch_client, me, "aged-again", "inside the deployment's window", now - AGED)
    planned = await apply_windows([_override(me)], retention_memory_days=DEPLOYMENT_DAYS)
    assert planned is not None and "multiIf" in planned and "2099" not in planned
    _expire(ch_client)
    assert _versions(ch_client, me) == {"fresh": [fresh]}
    assert _versions(ch_client, other) == {"aged": [aged]}


@pytest.mark.destructive
async def test_not_applied_under_postgres(me, ch_client, apply_windows, monkeypatch) -> None:
    """Under the Postgres authority no clause is composed for the history, from the
    deployment window or a namespace's, and a pass removes one the table carries."""
    from server.core import instances, pg, pg_org_retention

    async def no_older_build(ch: Any, migration: int) -> tuple[int, bool]:
        return int(time.time() * 1000), False

    async def no_org_defaults() -> dict[str, int]:
        return {}

    await apply_windows([_override(me)], retention_memory_days=DEPLOYMENT_DAYS)
    assert _ttl(ch_client)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    # What the pass then reads from Postgres, which this run has none of: no process of an
    # older build, and no org default.
    monkeypatch.setattr(instances, "read_below", no_older_build)
    monkeypatch.setattr(pg_org_retention, "defaults", no_org_defaults)
    planned = await apply_windows([_override(me)], retention_memory_days=DEPLOYMENT_DAYS)
    assert planned is None
    assert _ttl(ch_client) == ""


@pytest.mark.destructive
async def test_window_removed_removes_the_ttl(me, ch, ch_client, apply_windows) -> None:
    """A pass with no window in force removes the TTL an earlier pass set."""
    planned = await apply_windows([_override(me)])
    assert planned is not None
    assert await retention_overrides.current_ttl_matches(ch, TABLE, planned) is True
    assert await apply_windows() is None
    assert _ttl(ch_client) == ""


# ---------------------------------------------------------------- reads agree with it


async def test_coverage_names_the_window(client, me, ch_client) -> None:
    """A read at another time names the window in `coverage.retention_days`, the days
    of the clause composed for the namespace, and a key past it answers `not_retained`
    with the `retention_window` gap."""
    now = _now()
    _register(ch_client, me, retention_days=OVERRIDE_DAYS, age_days=400)
    _put(ch_client, me, "old", "past its window", now - AGED)
    out = await _get(client, me, "old", known_as_of=now - timedelta(days=45))
    assert (out["found"], out["verdict"]) == (False, "not_retained"), out
    assert "past its window" not in str(out)
    cov = out["coverage"]
    assert cov["retention_days"] == OVERRIDE_DAYS
    assert {"kind": "memory", "reason": "retention_window", "count": None} in cov["gaps"]
    planned = _planned(_windows(), [_override(me)])
    assert _clause_days(ch_client, planned, me) == cov["retention_days"]


@pytest.mark.destructive
async def test_read_predicate_holds_before_the_rows_leave(
    client, me, ch, ch_client, apply_windows
) -> None:
    """With merges stopped the versions past the window stay on disk, and neither a
    read at another time nor `memory.history` returns one."""
    now = _now()
    _register(ch_client, me, retention_days=OVERRIDE_DAYS, age_days=400)
    first = now - AGED
    _put(ch_client, me, "old", "past its window", first)
    _put(ch_client, me, "old", "revised, past it too", now - timedelta(days=50), created_at=first)
    ch_client.command(f"SYSTEM STOP MERGES {TABLE}")
    try:
        planned = await apply_windows([_override(me)])
        assert planned is not None
        assert await retention_overrides.current_ttl_matches(ch, TABLE, planned) is True
        assert len(_versions(ch_client, me)["old"]) == 2
        out = await _get(client, me, "old", known_as_of=now - timedelta(days=45))
        assert (out["found"], out["verdict"]) == (False, "not_retained"), out
        assert "past it" not in str(out)
        assert await _history(client, me, "old") == []
    finally:
        ch_client.command(f"SYSTEM START MERGES {TABLE}")


@pytest.mark.parametrize(
    ("deployment", "namespace", "postgres", "days"),
    [
        (45, 0, False, 45),
        (0, 7, False, 7),
        (45, 7, False, 7),
        (0, 0, False, None),
        (45, 7, True, None),
    ],
    ids=["deployment", "override", "both", "none", "postgres"],
)
def test_read_predicate_and_ttl_agree(
    me, ch_client, monkeypatch, deployment: int, namespace: int, postgres: bool, days: int | None
) -> None:
    """The window a read reports for a namespace is the one the clause composed for it
    applies: the namespace's own days, else the deployment's, and none under the
    Postgres authority."""
    from server.core import pg
    from server.memory.app import past_time as reads
    from server.memory.store.past_time import Registration
    from server.settings import settings

    monkeypatch.setattr(settings, "retention_memory_days", deployment)
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    now = _now()
    registration = Registration(retention_days=namespace, created_at=now - timedelta(days=400))
    window = reads._window(registration, now)
    overrides = [_override(me, namespace)] if namespace else []
    planned = _planned(settings, overrides)
    assert (None if window is None else window.days) == days
    assert _clause_days(ch_client, planned, me) == days
    # A namespace with no directory row follows the deployment window alone.
    unregistered = reads._window(None, now)
    other = {**me, "namespace": "unregistered"}
    expected = None if postgres or not deployment else deployment
    assert (None if unregistered is None else unregistered.days) == expected
    assert _clause_days(ch_client, planned, other) == expected


@pytest.mark.destructive
async def test_head_kept_by_its_expiry_has_no_history(client, me, ch_client, apply_windows) -> None:
    """A head its writer keeps past the window with a later expiry is served by a read
    with no time field and has no history: a read at another time answers
    `not_retained`, never `pending`, and returns no version."""
    now = _now()
    text = "held by a later expiry"
    _register(ch_client, me, retention_days=OVERRIDE_DAYS, age_days=400)
    _put(ch_client, me, "kept", text, now - AGED, expires_at=now + timedelta(days=90))
    await apply_windows([_override(me)])
    _expire(ch_client)
    assert _versions(ch_client, me) == {}
    head = await _get(client, me, "kept")
    assert (head["found"], head["value"]) == (True, text), head
    past = await _get(client, me, "kept", known_as_of=now - timedelta(days=45))
    assert (past["found"], past["verdict"]) == (False, "not_retained"), past
    assert text not in str(past)
    reasons = [g["reason"] for g in past["coverage"]["gaps"]]
    assert "retention_window" in reasons and "pending" not in reasons
    assert await _history(client, me, "kept") == []


@pytest.mark.destructive
@pytest.mark.parametrize("merged", [True, False], ids=["rows-removed", "rows-still-stored"])
async def test_rollback_leaves_a_key_whose_history_the_window_removed(
    admin,  # noqa: F811 — the imported fixture
    me,
    ch_client,
    apply_windows,
    merged: bool,
) -> None:
    """A live key past the window holds no version at or before any instant, as a key
    written after `as_of` does: `namespace.rollback` leaves it as it is and still plans
    the removal of a key written after `as_of`. The plan is the same while the versions
    past the window are still stored: it reads none of them."""
    now = _now()
    first = now - AGED
    _register(ch_client, me, retention_days=OVERRIDE_DAYS, age_days=400)
    _put(
        ch_client, me, "kept", "held by a later expiry", first, expires_at=now + timedelta(days=90)
    )
    _put(ch_client, me, "revised", "first", first)
    _put(ch_client, me, "revised", "second", now - timedelta(minutes=10), created_at=first)
    _put(ch_client, me, "young", "inside the window", now - timedelta(days=2))
    _put(ch_client, me, "new", "written after the instant", now - timedelta(minutes=10))
    ch_client.command(f"SYSTEM STOP MERGES {TABLE}")
    try:
        await apply_windows([_override(me)])
        if merged:
            ch_client.command(f"SYSTEM START MERGES {TABLE}")
            _expire(ch_client)
        stored = ["new", "young"] if merged else ["kept", "new", "revised", "young"]
        assert sorted(_versions(ch_client, me)) == stored
        body = {
            "org": me["org"],
            "namespace": me["namespace"],
            "as_of": (now - timedelta(hours=1)).isoformat(),
        }
        r = await _post(admin, "namespace.rollback", body)
        assert r.status_code == 200, r.text
        plan = r.json()
        assert [s["memory_key"] for s in plan["sample"]] == ["new"], plan
        assert (plan["remove"], plan["reinstate"]) == (1, 0), plan
    finally:
        ch_client.command(f"SYSTEM START MERGES {TABLE}")


async def test_rollback_to_before_the_window_is_refused(
    admin,  # noqa: F811 — the imported fixture
    me,
    ch_client,
) -> None:
    """No version from before the window's start is retained, so `namespace.rollback`
    refuses such an instant and names the earliest one it accepts: its plan could
    reinstate nothing, and would leave a key first written after the instant once the
    window had passed that key. An instant inside the window is planned, and leaves the
    keys the window has passed."""
    now = _now()
    _register(ch_client, me, retention_days=OVERRIDE_DAYS, age_days=400)
    _put(ch_client, me, "old", "past its window", now - AGED)
    _put(ch_client, me, "later", "past it too", now - timedelta(days=OVERRIDE_DAYS + 5))
    retained = now - timedelta(days=OVERRIDE_DAYS) + timedelta(hours=12)
    _put(ch_client, me, "retained", "inside the window, before the instant", retained)
    _put(ch_client, me, "young", "inside the window", now - timedelta(days=2))
    body = {"org": me["org"], "namespace": me["namespace"]}
    before = (now - timedelta(days=OVERRIDE_DAYS + 10)).isoformat()
    r = await _post(admin, "namespace.rollback", {**body, "as_of": before})
    assert r.status_code == 422, r.text
    assert f"{OVERRIDE_DAYS}-day retention window" in r.text
    named = re.search(r"\(earliest ([^)]+)\)", r.text)
    assert named, r.text
    # The start of the window on the server's clock, which read it after `now`.
    late = datetime.fromisoformat(named.group(1)) - (now - timedelta(days=OVERRIDE_DAYS))
    assert timedelta(0) <= late < timedelta(minutes=5), r.text
    inside = (now - timedelta(days=OVERRIDE_DAYS - 1)).isoformat()
    r = await _post(admin, "namespace.rollback", {**body, "as_of": inside})
    assert r.status_code == 200, r.text
    plan = r.json()
    assert [s["memory_key"] for s in plan["sample"]] == ["young"], plan
    assert (plan["remove"], plan["reinstate"]) == (1, 0), plan


@pytest.mark.destructive
@pytest.mark.parametrize("merged", [True, False], ids=["rows-removed", "rows-still-stored"])
async def test_rollback_before_the_retained_history_answers_the_same_after_a_merge(
    admin,  # noqa: F811 — the imported fixture
    me,
    ch_client,
    apply_windows,
    merged: bool,
) -> None:
    """The check that `as_of` is not before the namespace's history reads no version
    past the window: an instant inside the window and before every retained version is
    refused while the versions past the window are still stored, as it is once a merge
    has removed them."""
    now = _now()
    _register(ch_client, me, retention_days=OVERRIDE_DAYS, age_days=400)
    _put(ch_client, me, "old", "past its window", now - AGED)
    _put(ch_client, me, "later", "past it too", now - timedelta(days=OVERRIDE_DAYS + 5))
    _put(ch_client, me, "young", "inside the window", now - timedelta(days=2))
    ch_client.command(f"SYSTEM STOP MERGES {TABLE}")
    try:
        await apply_windows([_override(me)])
        if merged:
            ch_client.command(f"SYSTEM START MERGES {TABLE}")
            _expire(ch_client)
        stored = ["young"] if merged else ["later", "old", "young"]
        assert sorted(_versions(ch_client, me)) == stored
        body = {
            "org": me["org"],
            "namespace": me["namespace"],
            "as_of": (now - timedelta(days=OVERRIDE_DAYS - 1)).isoformat(),
        }
        r = await _post(admin, "namespace.rollback", body)
        assert r.status_code == 422, r.text
        assert "as_of predates this namespace's version history" in r.text
    finally:
        ch_client.command(f"SYSTEM START MERGES {TABLE}")


async def test_rollback_leaves_a_head_reinstated_from_an_earlier_life(
    admin,  # noqa: F811 — the imported fixture
    me,
    ch_client,
) -> None:
    """A rollback into a key's earlier life writes a head that carries that life's
    `created_at`. Once the window has passed the earlier life and not the later one, the
    history holds the later life's versions and not the head's own: a rollback to an
    instant after the head plans nothing for the key, and one to an instant inside the
    later life reinstates that life's version."""
    now = _now()
    _register(ch_client, me, retention_days=OVERRIDE_DAYS, age_days=400)
    first = now - AGED
    gone = first + timedelta(hours=1)
    _put(ch_client, me, "reborn", "first life", first)
    _put(ch_client, me, "reborn", "first life", gone, created_at=first, tombstoned_at=gone)
    second = _put(ch_client, me, "reborn", "second life", now - timedelta(days=2))
    # What a rollback into the first life writes. Its later expiry keeps the head.
    _put(
        ch_client,
        me,
        "reborn",
        "first life",
        now - timedelta(days=1),
        created_at=first,
        expires_at=now + timedelta(days=90),
    )
    body = {"org": me["org"], "namespace": me["namespace"]}
    after = (now - timedelta(hours=1)).isoformat()
    r = await _post(admin, "namespace.rollback", {**body, "as_of": after})
    assert r.status_code == 200, r.text
    plan = r.json()
    assert plan["sample"] == [], plan
    assert (plan["remove"], plan["reinstate"]) == (0, 0), plan

    between = (now - timedelta(hours=36)).isoformat()
    r = await _post(admin, "namespace.rollback", {**body, "as_of": between})
    assert r.status_code == 200, r.text
    plan = r.json()
    assert [(s["memory_key"], s["version_to"]) for s in plan["sample"]] == [("reborn", second)]
    assert (plan["remove"], plan["reinstate"]) == (0, 1), plan


async def test_rollback_leaves_a_restored_key_whose_created_at_is_past_the_window(
    admin,  # noqa: F811 — the imported fixture
    me,
    ch_client,
) -> None:
    """The documented limit of the plan under a window. `namespace.restore` writes each
    row at a fresh version with the `created_at` of its source, so a restored row first
    written longer ago than the window reads as a key the window has passed: the plan
    leaves it, although it reached the namespace after `as_of`. A restored row whose
    `created_at` is inside the window is listed under `remove`."""
    now = _now()
    source = {**me, "namespace": f"{me['namespace']}-source"}
    _put(ch_client, source, "restored-old", "first written before the window", now - AGED)
    _put(ch_client, source, "restored-young", "first written inside it", now - timedelta(days=2))
    _register(ch_client, me, retention_days=OVERRIDE_DAYS, age_days=400)
    _put(ch_client, me, "young", "held before the restore", now - timedelta(days=3))
    r = await _post(
        admin, "namespace.snapshot", {"org": me["org"], "namespace": source["namespace"]}
    )
    assert r.status_code == 200, r.text
    as_of = datetime.now(UTC)
    restore = {"org": me["org"], "target_namespace": me["namespace"], "payload": r.json()}
    r = await _post(admin, "namespace.restore", restore)
    assert r.status_code == 200 and r.json()["restored"] is True, r.text
    heads = ch_client.query(
        "SELECT memory_key, created_at < now() - INTERVAL {days:UInt32} DAY, version > {v:UInt64}"
        " FROM loom.memory FINAL WHERE org = {org:String} AND namespace = {ns:String}"
        " AND memory_key LIKE 'restored-%' ORDER BY memory_key",
        parameters={
            "org": me["org"],
            "ns": me["namespace"],
            "days": OVERRIDE_DAYS,
            "v": _stamp(as_of),
        },
    ).result_rows
    assert [tuple(h) for h in heads] == [("restored-old", 1, 1), ("restored-young", 0, 1)]

    body = {"org": me["org"], "namespace": me["namespace"], "as_of": as_of.isoformat()}
    r = await _post(admin, "namespace.rollback", body)
    assert r.status_code == 200, r.text
    plan = r.json()
    assert [s["memory_key"] for s in plan["sample"]] == ["restored-young"], plan
    assert (plan["remove"], plan["reinstate"]) == (1, 0), plan


# ---------------------------------------------------------------- the pass


class _FirstAlterFails:
    """The client of a pass that stops at its first `MODIFY TTL` on the history."""

    def __init__(self, ch: Any) -> None:
        self._ch = ch
        self.failures = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ch, name)

    async def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
        if sql.startswith(f"ALTER TABLE {TABLE} MODIFY TTL") and not self.failures:
            self.failures += 1
            raise RuntimeError("the pass stopped before its ALTER was sent")
        return await self._ch.execute(sql, *args, **kwargs)


@pytest.mark.recovery
@pytest.mark.destructive
async def test_pass_killed_during_alter_is_applied_by_the_next(
    client, me, ch, ch_client, apply_windows
) -> None:
    """A pass whose `ALTER` on the history fails leaves the table without the TTL; a
    read between that pass and the next returns no version past the window, and the
    next pass applies the clause."""
    now = _now()
    _register(ch_client, me, retention_days=OVERRIDE_DAYS, age_days=400)
    _put(ch_client, me, "old", "past its window", now - AGED)
    windows, overrides = _windows(), [_override(me)]
    planned = _planned(windows, overrides)
    assert planned is not None
    flaky = _FirstAlterFails(ch)
    await _settled(ch)
    await retention_overrides.apply(windows, ch=flaky, namespace_overrides=overrides, leader=True)
    assert flaky.failures == 1
    assert _ttl(ch_client) == ""

    out = await _get(client, me, "old", known_as_of=now - timedelta(days=45))
    assert (out["found"], out["verdict"]) == (False, "not_retained"), out
    assert await _history(client, me, "old") == []

    await _settled(ch)
    await retention_overrides.apply(windows, ch=flaky, namespace_overrides=overrides, leader=True)
    assert flaky.failures == 1
    assert await retention_overrides.current_ttl_matches(ch, TABLE, planned) is True


def _parts(ch_client: Any) -> list[tuple[str, str]]:
    """The history's active parts with the time each was written."""
    rows = ch_client.query(
        "SELECT name, toString(modification_time) FROM system.parts WHERE database = 'loom'"
        " AND table = 'memory_versions' AND active ORDER BY name"
    ).result_rows
    return [(str(name), str(written)) for name, written in rows]


@pytest.mark.slow
@pytest.mark.destructive
async def test_first_modify_ttl_is_timed(me, ch, ch_client, apply_windows) -> None:
    """The first `MODIFY TTL` on a history of 250,000 keys with ten versions each is a
    metadata change: it queues no mutation, rewrites no part and returns inside five
    seconds."""
    org = {"org": me["org"]}
    try:
        ch_client.command(
            "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id,"
            " memory_key, memory_type, value, version, created_at, updated_at, actor,"
            " source_class)"
            " SELECT {org:String}, {ns:String}, 'writer', '-', '-', concat('key-', toString(k)),"
            " 'semantic', concat('value ', toString(number)),"
            " toUInt64(toUnixTimestamp(first)) * 1000000000 + number % {versions:UInt32},"
            " first, first, 'human:first-writer', 'asserted'"
            " FROM (SELECT number, intDiv(number, {versions:UInt32}) AS k,"
            " now() - INTERVAL (k % 400) DAY AS first FROM numbers({rows:UInt64}))",
            parameters={
                **org,
                "ns": me["namespace"],
                "versions": TIMED_VERSIONS,
                "rows": TIMED_KEYS * TIMED_VERSIONS,
            },
        )
        held = ch_client.query(
            "SELECT uniqExact(memory_key), count() FROM loom.memory_versions"
            " WHERE org = {org:String}",
            parameters=org,
        ).result_rows[0]
        assert tuple(held) == (TIMED_KEYS, TIMED_KEYS * TIMED_VERSIONS)
        planned = _planned(_windows(retention_memory_days=DEPLOYMENT_DAYS), [])
        assert planned is not None and _ttl(ch_client) == ""
        await _settled(ch)
        ch_client.command(f"SYSTEM STOP MERGES {TABLE}")
        try:
            before = _parts(ch_client)
            started = time.monotonic()
            await ch.execute(retention_overrides.alter_statement(planned))
            elapsed = time.monotonic() - started
            assert await retention_overrides.current_ttl_matches(ch, TABLE, planned) is True
            [[pending]] = ch_client.query(
                "SELECT count() FROM system.mutations WHERE database = 'loom'"
                " AND table = 'memory_versions' AND NOT is_done"
            ).result_rows
            assert pending == 0
            assert _parts(ch_client) == before
        finally:
            ch_client.command(f"SYSTEM START MERGES {TABLE}")
        print(
            f"first MODIFY TTL on {TABLE} with {held[1]} rows in {len(before)} parts:"
            f" {elapsed * 1000:.0f} ms"
        )
        assert elapsed < ALTER_BUDGET_S, elapsed
    finally:
        await apply_windows()
        ch_client.command(
            "ALTER TABLE loom.memory_versions DELETE WHERE org = {org:String}"
            " SETTINGS mutations_sync = 2",
            parameters=org,
        )
