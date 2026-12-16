"""The TTL clause that reads each row's retention stamps
(`server/storage/retention_overrides.py::_fixed_ttl`): its size does not grow with the
namespaces, its hold list stays under the statement bound, and on a real table it deletes
what the stamps and the hold say. Which deployments get it: only the ClickHouse +
Postgres mode (`retention_state.stamped_clauses`); a ClickHouse-only deployment keeps the
clause that names each namespace and reads nothing to decide so."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.core.retention_stamps import FOREVER_DAYS, STATEMENT_BYTES
from server.storage import retention_overrides, retention_state
from server.storage.retention_state import (
    HOLD_ORGS_CAP,
    HOLD_PAIRS_CAP,
    RETENTION,
    WARM,
    Hold,
    HoldOrg,
    HoldPair,
)
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run
from tests.unit.test_retention_overrides import _FakeSettings

READS = {"loom.conversations": frozenset({RETENTION})}


def _alter(table: str, settings_obj: Any = None, **kwargs: Any) -> str:
    out = retention_overrides.compute_alters(settings_obj or _FakeSettings(), **kwargs)
    return next(sql for target, sql, _ in out if target.table == table)


def _overrides(n: int) -> list[dict[str, Any]]:
    return [
        {"org": f"org-{i}", "namespace": f"ns-{i}", "retention_days": 30, "warm_days": 0}
        for i in range(n)
    ]


def test_the_clause_that_reads_stamps_is_one_size_for_any_number_of_namespaces() -> None:
    many = _overrides(10_000)
    named = _alter("loom.conversations", namespace_overrides=many)
    assert len(retention_overrides.alter_statement(named)) > STATEMENT_BYTES
    small = _alter("loom.conversations", namespace_overrides=many[:1], stamps=READS)
    large = _alter("loom.conversations", namespace_overrides=many, stamps=READS)
    assert small == large
    assert "multiIf" not in large and "org-1" not in large


def test_a_full_hold_list_renders_whole_under_the_statement_bound() -> None:
    top = 2**64 - 1
    pairs = tuple(
        HoldPair("o" * 2048, f"n{i}", top - i, 36_500, 36_500) for i in range(HOLD_PAIRS_CAP)
    )
    orgs = tuple(HoldOrg(f"org{i}", top - 10_000 - i, 36_500) for i in range(HOLD_ORGS_CAP))
    full = Hold(pairs, orgs)
    assert full.fits()
    sql = _alter("loom.conversations", stamps=READS, holds={"loom.conversations": full})
    assert len(retention_overrides.alter_statement(sql).encode()) < STATEMENT_BYTES
    # No entry is left out, the last pair and the last org included.
    assert str(top - HOLD_PAIRS_CAP + 1) in sql and str(top - 10_000 - HOLD_ORGS_CAP + 1) in sql
    one_more = HoldPair("o", "x", 1, 30, 0)
    assert not Hold((*pairs, one_more), orgs).fits()
    assert not Hold(pairs, (*orgs, HoldOrg("x", 1, 30))).fits()


def test_a_held_entry_carries_its_new_days_and_forever_renders_never() -> None:
    hold = Hold(
        pairs=(HoldPair("o", "a", 11, 400, 0), HoldPair("o", "f", 12, 0, 0)),
        orgs=(HoldOrg("p", 13, 5),),
    )
    sql = _alter("loom.conversations", stamps=READS, holds={"loom.conversations": hold})
    # A pair entry holds every row of the pair; one without days of its own or of its
    # org's holds at the table default, here forever.
    assert f"transform(cityHash64(org, namespace), [11, 12], [400, {FOREVER_DAYS}], 0)" in sql
    # An org entry holds only the rows without a namespace value of their own.
    assert "if(retention_days = 0, transform(cityHash64(org), [13], [5], 0), 0)" in sql
    assert f"if(retention_ttl_days = {FOREVER_DAYS}, toDateTime('2099-12-31 23:59:59')" in sql
    # The hold list renders once, under the name the expiry reads.
    assert sql.count("cityHash64(org, namespace)") == 1
    assert "ts, 3) + toIntervalDay(retention_ttl_days)" in sql


def test_tiering_without_a_table_default_leaves_a_row_without_its_own_days_in_place() -> None:
    reads = {"loom.conversations": frozenset({RETENTION, WARM})}
    sql = _alter("loom.conversations", stamps=reads)
    assert (
        "if(warm_days > 0, ts + toIntervalDay(warm_days), toDateTime('2099-12-31 23:59:59'))"
        " TO VOLUME 'warm'" in sql
    )
    with_default = _alter(
        "loom.conversations", _FakeSettings(tiering_conversations_warm_days=7), stamps=reads
    )
    assert "ts + toIntervalDay(7)) TO VOLUME 'warm'" in with_default


def test_stamp_targets_follow_the_authority_and_the_warm_volume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg

    warm = frozenset({"loom.conversations", "loom.memory_versions", "loom.memory_vectors"})
    assert retention_overrides.stamp_targets("loom.audit_log", warm) == frozenset()
    assert retention_overrides.stamp_targets("loom.memory", warm) == {RETENTION}
    assert retention_overrides.stamp_targets("loom.conversations", warm) == {RETENTION, WARM}
    # A namespace's warm_days moves no history and no index graph.
    assert retention_overrides.stamp_targets("loom.memory_versions", warm) == {RETENTION}
    assert retention_overrides.stamp_targets("loom.memory_vectors", warm) == {RETENTION}
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert retention_overrides.stamp_targets("loom.memory", warm) == frozenset()
    assert retention_overrides.stamp_targets("loom.memory_vectors", warm) == frozenset()
    assert retention_overrides.stamp_targets("loom.chunks", warm) == frozenset()
    assert retention_overrides.stamp_targets("loom.agent_events", frozenset()) == {RETENTION}


class _NoReads:
    """A client a ClickHouse-only deployment never reaches for the retention clauses."""

    async def query_all(self, *_: Any, **__: Any) -> Any:
        raise AssertionError("read on a ClickHouse-only deployment")

    query_one = execute = insert = query_all


@pytest.mark.stamp_clauses
@pytest.mark.asyncio
async def test_a_clickhouse_only_deployment_reads_no_stamp_state() -> None:
    assert not retention_state.stamped_clauses()
    assert await retention_overrides.reading_stamps(_FakeSettings(), _NoReads(), fresh=True) == {}


@pytest.mark.stamp_clauses
@pytest.mark.asyncio
async def test_the_postgres_mode_reads_the_clauses_the_backfill_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg

    async def warm(ch: Any, settings_obj: Any) -> frozenset[str]:
        return frozenset()

    async def done(ch: Any, *, fresh: bool = False) -> frozenset[tuple[str, str]]:
        return frozenset({("loom.conversations", RETENTION), ("loom.memory", RETENTION)})

    async def no_holds(ch: Any, tables: list[str]) -> dict[str, Hold]:
        return {t: Hold() for t in tables}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(retention_overrides, "warm_volume_tables", warm)
    monkeypatch.setattr(retention_state, "backfilled", done)
    monkeypatch.setattr(retention_state, "holds", no_holds)
    got = await retention_overrides.reading_stamps(_FakeSettings(), _NoReads())
    # memory has no stamp to read under the Postgres authority; agent_events waits.
    assert got == {"loom.conversations": frozenset({RETENTION})}


@pytest.mark.stamp_clauses
@pytest.mark.asyncio
async def test_a_hold_list_past_a_cap_keeps_the_clause_that_names_each_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg

    async def warm(ch: Any, settings_obj: Any) -> frozenset[str]:
        return frozenset()

    async def done(ch: Any, *, fresh: bool = False) -> frozenset[tuple[str, str]]:
        return frozenset({("loom.conversations", RETENTION)})

    over = Hold(pairs=tuple(HoldPair("o", f"n{i}", i, 30, 0) for i in range(HOLD_PAIRS_CAP + 1)))

    async def holds(ch: Any, tables: list[str]) -> dict[str, Hold]:
        return {t: over for t in tables}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(retention_overrides, "warm_volume_tables", warm)
    monkeypatch.setattr(retention_state, "backfilled", done)

    async def no_org_defaults(ch: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(retention_state, "holds", holds)
    monkeypatch.setattr(retention_overrides, "fetch_org_defaults", no_org_defaults)
    settings_obj = _FakeSettings()
    backfilled = await retention_overrides.backfilled_stamps(settings_obj, _NoReads())
    assert backfilled == {"loom.conversations": frozenset({RETENTION})}  # its restamps run
    assert await retention_overrides.reading_stamps(settings_obj, _NoReads()) == {}
    overrides = [{"org": "o", "namespace": "n1", "retention_days": 30, "warm_days": 0}]
    plan = await retention_overrides._plan(settings_obj, _NoReads(), overrides)
    # No entry is dropped: the clause names the namespace, which applies its value at once.
    assert plan.stamps == {} and plan.holds["loom.conversations"] is over
    sql = plan.alters["loom.conversations"][0]
    assert "multiIf(org = 'o' AND namespace = 'n1'" in sql and "cityHash64" not in sql


@pytest.mark.stamp_clauses
@pytest.mark.asyncio
async def test_no_table_reads_its_stamps_while_an_older_build_is_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import instances

    async def read_below(ch: Any, migration: int) -> tuple[int, bool]:
        return 1_000, True

    monkeypatch.setattr(instances, "read_below", read_below)
    # The markers are not read: that build's lease holder would install the named clause.
    assert await retention_state.backfilled(_NoReads(), fresh=True) == frozenset()


class _Markers:
    """The finished backfill walks, by when each started."""

    def __init__(self, **started: Any) -> None:
        self.started = started

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        assert "FROM loom.retention_backfills FINAL" in sql
        since = params["since"]
        return [
            {"table_name": f"loom.{t}", "stamp": RETENTION}
            for t, at in self.started.items()
            if at > since
        ]


@pytest.mark.stamp_clauses
@pytest.mark.asyncio
async def test_a_walk_counts_only_after_the_last_beat_of_an_older_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import instances

    async def stopped_an_hour_ago(ch: Any, migration: int) -> tuple[int, bool]:
        return 3_600_000, False

    monkeypatch.setattr(instances, "read_below", stopped_an_hour_ago)
    now = naive_utc_now()
    ch = _Markers(conversations=now - timedelta(minutes=30), agent_events=now - timedelta(hours=2))
    done = await retention_state.backfilled(ch, fresh=True)
    assert done == frozenset({("loom.conversations", RETENTION)})


@pytest.mark.stamp_clauses
@pytest.mark.asyncio
async def test_no_walk_starts_while_an_older_build_stopped_inside_the_clock_margin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A walk started then would begin before the time it must start after."""
    from server.core import instances

    async def stopped_just_now(ch: Any, migration: int) -> tuple[int, bool]:
        return 1_000, False

    monkeypatch.setattr(instances, "read_below", stopped_just_now)
    assert await retention_state.walks_trusted_after(_NoReads()) is None


@pytest.mark.stamp_clauses
@pytest.mark.asyncio
async def test_a_table_that_walks_again_names_each_org_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After an older build left, a table names each namespace until its walk finishes
    again: a namespace without its own value keeps its org's days, not the table's."""
    from server.core import pg

    async def warm(ch: Any, settings_obj: Any) -> frozenset[str]:
        return frozenset()

    async def done(ch: Any, *, fresh: bool = False) -> frozenset[tuple[str, str]]:
        return frozenset({("loom.conversations", RETENTION)})

    async def no_holds(ch: Any, tables: list[str]) -> dict[str, Hold]:
        return {t: Hold() for t in tables}

    async def org_defaults(ch: Any) -> dict[str, int]:
        return {"o": 400}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(retention_overrides, "warm_volume_tables", warm)
    monkeypatch.setattr(retention_overrides, "fetch_org_defaults", org_defaults)
    monkeypatch.setattr(retention_state, "backfilled", done)
    monkeypatch.setattr(retention_state, "holds", no_holds)
    settings_obj = _FakeSettings()
    settings_obj.retention_agent_events_days = 30
    settings_obj.retention_audit_log_days = 90
    own = [{"org": "o", "namespace": "own", "retention_days": 7, "warm_days": 0}]
    plan = await retention_overrides._plan(settings_obj, _NoReads(), own)
    events = plan.alters["loom.agent_events"][0]
    # The namespace's own value first, then its org's default, then the table's.
    assert (
        events.index("namespace = 'own'")
        < events.index("org = 'o',")
        < events.index("INTERVAL 30 DAY)")
    )
    assert "INTERVAL 400 DAY" in events
    # A table that reads its stamps carries the org default there; audit_log never.
    assert "multiIf" not in plan.alters["loom.conversations"][0]
    audit = plan.alters["loom.audit_log"][0]
    assert "INTERVAL 90 DAY" in audit and "400" not in audit


@pytest.mark.stamp_clauses
@pytest.mark.asyncio
async def test_no_org_default_is_read_once_every_table_reads_its_stamps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg

    async def warm(ch: Any, settings_obj: Any) -> frozenset[str]:
        return frozenset()

    async def done(ch: Any, *, fresh: bool = False) -> frozenset[tuple[str, str]]:
        tables = ("conversations", "agent_events", "agent_events_private")
        return frozenset((f"loom.{t}", RETENTION) for t in tables)

    async def no_holds(ch: Any, tables: list[str]) -> dict[str, Hold]:
        return {t: Hold() for t in tables}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(retention_overrides, "warm_volume_tables", warm)
    monkeypatch.setattr(retention_state, "backfilled", done)
    monkeypatch.setattr(retention_state, "holds", no_holds)
    plan = await retention_overrides._plan(_FakeSettings(), _NoReads(), [])
    assert set(plan.stamps) == {
        "loom.conversations",
        "loom.agent_events",
        "loom.agent_events_private",
    }


@pytest.mark.asyncio
async def test_the_restamp_and_backfill_workers_do_nothing_on_a_clickhouse_only_deployment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.erasure.workers import retention_backfill, retention_restamp

    def no_client() -> Any:
        raise AssertionError("a ClickHouse-only pass reached ClickHouse")

    monkeypatch.setattr(retention_restamp, "get_client", no_client)
    monkeypatch.setattr(retention_backfill, "get_client", no_client)
    assert "skipped" in await retention_restamp.run_pass()
    assert "skipped" in await retention_backfill.run_pass()


@pytest.mark.asyncio
async def test_only_the_postgres_mode_gives_a_stamped_batch_a_send_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg, retention_stamps

    rows = [{"org": "o", "namespace": "n"}]
    assert await retention_stamps.stamp_rows(None, "loom.conversations", rows) is None
    monkeypatch.setattr(pg, "enabled", lambda: True)
    deadline = await retention_stamps.stamp_rows(None, "loom.conversations", rows)
    assert deadline is not None
    token = retention_stamps.send_by(deadline - 3_600)
    try:
        with pytest.raises(Exception, match="too old to send"):
            retention_stamps.refuse_late_send("loom.conversations")
    finally:
        retention_stamps.reset_send_by(token)
    retention_stamps.refuse_late_send("loom.conversations")  # no batch, no deadline


@pytest.mark.asyncio
async def test_an_org_default_is_refused_on_a_clickhouse_only_deployment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.errors import PreconditionFailedError
    from server.identity.app import org_retention

    with pytest.raises(PreconditionFailedError, match="Postgres memory authority"):
        await org_retention._refuse_unsupported(_NoReads())


@pytest.mark.stamp_clauses
@pytest.mark.asyncio
async def test_an_org_default_beside_an_older_build_is_refused_for_that_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import instances, pg
    from server.core.errors import PreconditionFailedError
    from server.identity.app import org_retention

    async def read_below(ch: Any, migration: int) -> tuple[int, bool]:
        return 1_000, True

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(instances, "read_below", read_below)
    with pytest.raises(PreconditionFailedError, match="older build is live"):
        await org_retention._refuse_unsupported(_NoReads())


def _row(org: str, namespace: str, days: int, org_days: int, age_days: int) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": namespace,
        "agent": "a",
        "thread_id": "t",
        "msg_id": f"{org}/{namespace}",
        "role": "user",
        "content": "turn",
        "ts": (naive_utc_now() - timedelta(days=age_days)).isoformat(sep=" "),
        "retention_days": days,
        "org_retention_days": org_days,
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.asyncio
async def test_on_a_real_table_the_stamps_and_the_hold_decide_what_goes(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("conversations"))
    (hashes,) = run(
        [],
        "SELECT cityHash64('o', 'held') AS pair, cityHash64('p') AS org",
    )
    hold = Hold(
        pairs=(HoldPair("o", "held", int(hashes["pair"]), 30, 0),),
        orgs=(HoldOrg("p", int(hashes["org"]), 10),),
    )
    sql = _alter("loom.conversations", stamps=READS, holds={"loom.conversations": hold})
    await ch.execute(retention_overrides.alter_statement(sql))
    rows = [
        _row("o", "short", 1, 0, 2),  # its own day is past
        _row("o", "kept", 0, 0, 2),  # no retention anywhere
        _row("o", "held", 1, 0, 2),  # lengthened to 30 and not restamped yet
        _row("p", "plain", 0, 1, 2),  # its org's default lengthened to 10 and held
        _row("p", "own", 1, 1, 2),  # its own day wins over the org's hold
        _row("q", "plain", 0, 1, 2),  # its org's default is past
        _row("q", "own", 30, 1, 2),  # its own 30 days win over the org's 1
    ]
    await ch.insert("loom.conversations", rows)
    await ch.execute("OPTIMIZE TABLE loom.conversations FINAL")
    left = await ch.query_all(
        "SELECT org, namespace FROM loom.conversations ORDER BY org, namespace"
    )
    assert [(r["org"], r["namespace"]) for r in left] == [
        ("o", "held"),
        ("o", "kept"),
        ("p", "plain"),
        ("q", "own"),
    ]


@pytest.mark.asyncio
async def test_a_lengthening_a_full_hold_list_cannot_take_answers_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.errors import OverloadedError
    from server.settings import settings
    from server.storage import retention_admission

    table = "loom.conversations"
    full_orgs = tuple(HoldOrg(f"org{i}", i, 30) for i in range(HOLD_ORGS_CAP))
    share = tuple(HoldPair("big", f"n{i}", i, 30, 0) for i in range(3))
    hold = Hold(pairs=share, orgs=full_orgs)

    async def held_tables(ch: Any) -> list[str]:
        return [table]

    async def holds(ch: Any, tables: list[str]) -> dict[str, Hold]:
        return {table: hold}

    async def states(ch: Any) -> dict[str, Any]:
        return {}

    async def lightweight(ch: Any) -> frozenset[str]:
        return frozenset({table})

    monkeypatch.setattr(retention_admission, "held_tables", held_tables)
    monkeypatch.setattr(retention_state, "holds", holds)
    monkeypatch.setattr(retention_state, "table_states", states)
    monkeypatch.setattr(retention_state, "lightweight_tables", lightweight)
    monkeypatch.setattr(settings, "retention_hold_pairs_per_org", 3)
    with pytest.raises(OverloadedError) as refused:
        await retention_admission.admit(None, "org-new", None)
    # No hold run yet: one starts at the next pass.
    assert refused.value.extra["retry_after_s"] == settings.retention_reconcile_interval_seconds
    await retention_admission.admit(None, "org1", None)  # already held: keeps its entry
    with pytest.raises(OverloadedError):
        await retention_admission.admit(None, "big", "n-new")  # past the org's share
    await retention_admission.admit(None, "big", "n1")
    await retention_admission.admit(None, "small", "n")


@pytest.mark.asyncio
async def test_a_named_clause_past_the_statement_bound_is_still_sent() -> None:
    """The bound is for the clause that reads the stamps; a clause that names each
    namespace goes out as before, and the server's max_query_size decides."""
    from tests.unit.test_retention_overrides import _DiffCH

    ch = _DiffCH({})
    await retention_overrides.apply(
        _FakeSettings(), ch=ch, namespace_overrides=_overrides(3_100), leader=True
    )
    (sent,) = [c for c in ch.execute_calls if "loom.conversations" in c]
    assert len(sent.encode()) > STATEMENT_BYTES
    unapplied = retention_state.readings("ttl_unapplied")
    assert unapplied[(("table", "loom.conversations"),)] == 0


@pytest.mark.asyncio
async def test_an_alter_the_server_refuses_is_reported_per_table() -> None:
    from tests.unit.test_retention_overrides import _DiffCH

    class Refusing(_DiffCH):
        async def execute(self, sql: str, params: Any = None) -> None:
            if "loom.conversations" in sql:
                raise RuntimeError("Code: 62. DB::Exception: Max query size exceeded")
            await super().execute(sql, params)

    await retention_overrides.apply(
        _FakeSettings(), ch=Refusing({}), namespace_overrides=_overrides(1), leader=True
    )
    unapplied = retention_state.readings("ttl_unapplied")
    assert unapplied[(("table", "loom.conversations"),)] == 1
    assert unapplied[(("table", "loom.agent_events"),)] == 0


@pytest.mark.asyncio
async def test_a_failed_ttl_lookup_keeps_the_last_hold_reading() -> None:
    from tests.unit.test_retention_overrides import _DiffCH

    table = "loom.conversations"
    hold = Hold(pairs=(HoldPair("o", "a", 11, 30, 0),))
    plan = retention_overrides.Plan({}, {table: frozenset({RETENTION})}, {table: hold})
    await retention_overrides._publish_holds(_DiffCH({"conversations": "ts DELETE"}), plan)
    key = (("table", table),)
    assert retention_state.readings("hold_unapplied_namespaces") == {key: 1}
    await retention_overrides._publish_holds(_DiffCH({}, fail_lookup=True), plan)
    assert retention_state.readings("hold_unapplied_namespaces") == {key: 1}
    # A table that names each namespace applies a lengthening at once: nothing unapplied.
    named = retention_overrides.Plan({}, {}, {table: hold})
    await retention_overrides._publish_holds(_DiffCH({}, fail_lookup=True), named)
    assert retention_state.readings("hold_unapplied_namespaces") == {}


class _Directory:
    """The overrides a ClickHouse-only deployment holds, and its max_query_size."""

    def __init__(self, overrides: list[dict[str, Any]], max_query_size: int) -> None:
        self.overrides = overrides
        self.max_query_size = max_query_size

    async def query_all(self, sql: str, *_: Any, **__: Any) -> list[dict[str, Any]]:
        assert "FROM loom.namespaces FINAL" in sql
        return self.overrides

    async def query_one(self, sql: str, *_: Any, **__: Any) -> dict[str, Any]:
        assert "max_query_size" in sql
        return {"value": str(self.max_query_size)}


@pytest.mark.asyncio
async def test_a_clickhouse_only_override_that_would_pass_max_query_size_is_refused() -> None:
    from server.core.errors import PreconditionFailedError
    from server.storage import retention_admission

    many = _overrides(2_000)
    sizes = [
        len(retention_overrides.alter_statement(sql).encode())
        for _, sql, _ in retention_overrides.compute_alters(
            retention_admission.settings,
            namespace_overrides=[*many, {**many[0], "org": "new", "namespace": "ns"}],
        )
    ]
    limit = max(sizes) - 1
    with pytest.raises(PreconditionFailedError, match="max_query_size"):
        await retention_admission.admit_named(_Directory(many, limit), "new", "ns", 30, 0)
    # A namespace already in the clause is counted once, at its new value.
    await retention_admission.admit_named(_Directory(many, limit), "org-0", "ns-0", 31, 0)
    await retention_admission.admit_named(_Directory(many, limit + 1), "new", "ns", 30, 0)


@pytest.mark.asyncio
async def test_values_admitted_together_are_counted_together() -> None:
    """The import admits its created namespaces at once: two values that each fit alone
    are refused together."""
    from server.storage import retention_admission

    many = _overrides(2_000)
    two = [{"org": "new", "namespace": n, "retention_days": 30, "warm_days": 0} for n in ("a", "b")]
    sizes = [
        len(retention_overrides.alter_statement(sql).encode())
        for _, sql, _ in retention_overrides.compute_alters(
            retention_admission.settings, namespace_overrides=[*many, *two]
        )
    ]
    directory = _Directory(many, max(sizes) - 1)
    for one in two:
        assert await retention_admission.named_overflow(directory, [one]) is None
    past = await retention_admission.named_overflow(directory, two)
    assert past == retention_admission.Overflow("loom.memory", 2_002, max(sizes) - 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres", [False, True])
async def test_a_retention_write_is_admitted_under_the_clauses_claim(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    from contextlib import asynccontextmanager

    from server.core import pg
    from server.identity.app import namespace
    from server.storage import retention_admission

    events: list[str] = []

    @asynccontextmanager
    async def claim() -> Any:
        events.append("claimed")
        yield
        events.append("released")

    async def admit(ch: Any, org: str, ns: str | None) -> None:
        events.append(f"holds {org}/{ns}")

    async def admit_named(ch: Any, org: str, ns: str, days: int, warm: int) -> None:
        events.append(f"named {org}/{ns} {days} {warm}")

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(namespace, "retention_clauses_change", claim)
    monkeypatch.setattr(retention_admission, "admit", admit)
    monkeypatch.setattr(retention_admission, "admit_named", admit_named)

    async def write(row: dict[str, Any], existing: Any, lengthens: bool) -> list[str]:
        events.clear()
        async with namespace.retention_admitted(row, existing, lengthens, None):
            events.append("written")
        return list(events)

    longer = {"org": "o", "namespace": "n", "retention_days": 90, "warm_days": 0}
    stored = {"retention_days": 30, "warm_days": 0}
    if postgres:
        expected = ["claimed", "holds o/n", "written", "released"]
        assert await write(longer, stored, True) == expected
        assert await write(longer, stored, False) == ["written"]  # a lowering holds nothing
    else:
        expected = ["claimed", "named o/n 90 0", "written", "released"]
        assert await write(longer, stored, False) == expected
        cleared = {**longer, "retention_days": 0}
        assert await write(cleared, stored, False) == ["written"]  # the clause only shrinks
        assert await write(longer, {"retention_days": 90}, False) == ["written"]  # unchanged
