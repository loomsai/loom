"""Tests for server.storage.retention_overrides.

Pins the contract:

  - Default is indefinite. Both retention_*_days and tiering_*_warm_days
    zero, no per-namespace rows → no TTL; a TTL left by an earlier pass
    is removed.
  - Global retention only → simple INTERVAL N DAY DELETE.
  - Global tiering only → INTERVAL W DAY TO VOLUME 'warm'.
  - Per-namespace overrides → multiIf with one case per override,
    falling through to global default (or 2099 if no global).
  - Combined retention + tiering → two TTL clauses, move first.
  - loom.memory uses coalesce(expires_at, created_at + N) so caller
    expiry wins over operator backstop.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from server.storage import retention_overrides
from tests.unit.clickhouse_local import CLICKHOUSE, ROOT, KeptCH, ddl, run


@dataclass
class _FakeSettings:
    """Stand-in for server.settings.settings; carries every retention
    + tiering setting exercised in tests. Unset fields default to 0."""

    retention_audit_log_days: int = 0
    retention_agent_events_days: int = 0
    retention_memory_days: int = 0
    retention_memory_embeddings_days: int = 0
    retention_conversations_days: int = 0
    retention_chunks_days: int = 0
    retention_documents_days: int = 0
    retention_memory_usage_events_days: int = 0
    retention_read_receipts_days: int = 0

    tiering_audit_log_warm_days: int = 0
    tiering_agent_events_warm_days: int = 0
    tiering_memory_warm_days: int = 0
    tiering_memory_embeddings_warm_days: int = 0
    tiering_conversations_warm_days: int = 0
    tiering_chunks_warm_days: int = 0
    tiering_documents_warm_days: int = 0

    tiering_warm_volume_name: str = "warm"


class StubCH:
    def __init__(self) -> None:
        self.execute_calls: list[str] = []

    async def execute(self, sql: str, params: Any = None) -> None:
        self.execute_calls.append(sql)


@pytest.mark.parametrize("audit_days", [0, 365])
def test_namespace_retention_cannot_shorten_or_create_audit_retention(audit_days: int) -> None:
    out = retention_overrides.compute_alters(
        _FakeSettings(retention_audit_log_days=audit_days),
        namespace_overrides=[{"org": "o", "namespace": "n", "retention_days": 1, "warm_days": 0}],
    )
    audit = [sql for target, sql, _ in out if target.table == "loom.audit_log"]
    if audit_days:
        assert audit == ["ALTER TABLE loom.audit_log MODIFY TTL ts + INTERVAL 365 DAY DELETE"]
    else:
        assert audit == []


# ----------------------------------------------------------------------
# compute_alters — pure function
# ----------------------------------------------------------------------


def test_compute_alters_empty_when_no_globals_no_overrides() -> None:
    """Default boot: every global setting is 0 + no per-namespace
    rows. No ALTERs emitted; schema defaults stand."""
    assert retention_overrides.compute_alters(_FakeSettings()) == []


def test_compute_alters_global_retention_only() -> None:
    out = retention_overrides.compute_alters(
        _FakeSettings(
            retention_audit_log_days=3650,
        )
    )
    assert len(out) == 1
    _, sql, _ = out[0]
    assert "ALTER TABLE loom.audit_log MODIFY TTL ts + INTERVAL 3650 DAY DELETE" in sql
    assert "TO VOLUME" not in sql
    assert "multiIf" not in sql


def test_compute_alters_global_tiering_only() -> None:
    out = retention_overrides.compute_alters(
        _FakeSettings(
            tiering_audit_log_warm_days=90,
        )
    )
    _, sql, _ = out[0]
    assert "TO VOLUME 'warm'" in sql
    assert "DELETE" not in sql


def test_compute_alters_per_namespace_override_uses_multiif() -> None:
    """One per-namespace override with no global → multiIf dispatch
    on (org, namespace), falling through to a 2099 far-future literal
    so unmatched rows live indefinitely."""
    out = retention_overrides.compute_alters(
        _FakeSettings(),
        namespace_overrides=[
            {
                "org": "clickhouse",
                "namespace": "compliance",
                "retention_days": 3650,
                "warm_days": 0,
            },
        ],
    )
    # Namespace retention leaves the audit table alone.
    assert len(out) == 9
    event_alter = next(s for t, s, _ in out if t.table == "loom.agent_events")
    assert "multiIf" in event_alter
    assert "org = 'clickhouse'" in event_alter
    assert "namespace = 'compliance'" in event_alter
    assert "INTERVAL 3650 DAY" in event_alter
    # 2099 fallback for unmatched rows
    assert "2099-12-31" in event_alter


def test_compute_alters_override_with_global_falls_through_to_global() -> None:
    """Override + global both set: matching rows use override; others
    use the global default (not 2099)."""
    out = retention_overrides.compute_alters(
        _FakeSettings(retention_agent_events_days=365),
        namespace_overrides=[
            {
                "org": "clickhouse",
                "namespace": "compliance",
                "retention_days": 3650,
                "warm_days": 0,
            },
        ],
    )
    event_alter = next(s for t, s, _ in out if t.table == "loom.agent_events")
    assert "INTERVAL 3650 DAY" in event_alter  # override
    assert "INTERVAL 365 DAY" in event_alter  # global fallback
    assert "2099" not in event_alter  # global covers fallback


def test_compute_alters_memory_uses_coalesce_for_caller_expiry() -> None:
    """loom.memory's TTL must preserve caller expires_at via coalesce.
    With override 180: coalesce(expires_at, created_at + INTERVAL 180 DAY)."""
    out = retention_overrides.compute_alters(
        _FakeSettings(),
        namespace_overrides=[
            {"org": "x", "namespace": "y", "retention_days": 180, "warm_days": 0},
        ],
    )
    mem_alter = next(s for t, s, _ in out if t.table == "loom.memory")
    assert "coalesce(expires_at, created_at + INTERVAL 180 DAY)" in mem_alter


def test_compute_alters_combined_move_first_then_delete() -> None:
    """When both retention and tiering are set, the TTL clause must
    list move first (so CH evaluates it before delete)."""
    out = retention_overrides.compute_alters(
        _FakeSettings(
            retention_audit_log_days=365,
            tiering_audit_log_warm_days=90,
        )
    )
    _, sql, _ = out[0]
    move_pos = sql.find("TO VOLUME")
    delete_pos = sql.find("DELETE")
    assert 0 <= move_pos < delete_pos


def test_compute_alters_warm_volume_name_configurable() -> None:
    out = retention_overrides.compute_alters(
        _FakeSettings(
            tiering_audit_log_warm_days=90,
            tiering_warm_volume_name="s3",
        )
    )
    _, sql, _ = out[0]
    assert "TO VOLUME 's3'" in sql


def test_compute_alters_treats_negative_global_as_zero() -> None:
    """Operator typo (e.g. -1) must NOT round-trip to malformed SQL."""
    out = retention_overrides.compute_alters(
        _FakeSettings(
            retention_audit_log_days=-1,
        )
    )
    assert out == []


def test_compute_alters_sql_quotes_org_namespace_safely() -> None:
    """Per-namespace overrides' org/namespace are embedded as string
    literals. A stray apostrophe must not break the ALTER."""
    out = retention_overrides.compute_alters(
        _FakeSettings(),
        namespace_overrides=[
            {
                "org": "tenant's-org",
                "namespace": "ns",
                "retention_days": 30,
                "warm_days": 0,
            },
        ],
    )
    event_alter = next(s for t, s, _ in out if t.table == "loom.agent_events")
    assert "tenant\\'s-org" in event_alter


def test_namespace_retention_preserves_audit_rows() -> None:
    """A memory-retention policy leaves its audit evidence intact."""
    out = retention_overrides.compute_alters(
        _FakeSettings(),
        namespace_overrides=[
            {"org": "x", "namespace": "y", "retention_days": 90, "warm_days": 0},
        ],
    )
    tables = sorted(t.table for t, _, _ in out)
    assert tables == [
        "loom.agent_events",
        "loom.agent_events_private",
        "loom.chunks",
        "loom.conversations",
        "loom.documents",
        "loom.memory",
        "loom.memory_embeddings",
        "loom.memory_vectors",
        "loom.memory_versions",
    ]


# ----------------------------------------------------------------------
# loom.memory_versions — the memory window reaches a key's version history
# ----------------------------------------------------------------------


def _versions_alter(settings_obj: Any, overrides: list[dict[str, Any]]) -> str | None:
    out = retention_overrides.compute_alters(settings_obj, namespace_overrides=overrides)
    return next((sql for target, sql, _ in out if target.table == "loom.memory_versions"), None)


def test_memory_versions_clause() -> None:
    """The exact clause for a deployment window, an override, and both. The head's
    `coalesce(expires_at, ...)` here would delete a short-lived version alone and
    split a key."""
    override = {"org": "o", "namespace": "n", "retention_days": 7, "warm_days": 0}
    assert _versions_alter(_FakeSettings(retention_memory_days=30), []) == (
        "ALTER TABLE loom.memory_versions MODIFY TTL created_at + INTERVAL 30 DAY DELETE"
    )
    assert _versions_alter(_FakeSettings(), [override]) == (
        "ALTER TABLE loom.memory_versions MODIFY TTL multiIf(org = 'o' AND namespace = 'n', "
        "created_at + INTERVAL 7 DAY, toDateTime('2099-12-31 23:59:59')) DELETE"
    )
    assert _versions_alter(_FakeSettings(retention_memory_days=30), [override]) == (
        "ALTER TABLE loom.memory_versions MODIFY TTL multiIf(org = 'o' AND namespace = 'n', "
        "created_at + INTERVAL 7 DAY, created_at + INTERVAL 30 DAY) DELETE"
    )
    assert _versions_alter(_FakeSettings(), []) is None


def test_memory_versions_is_never_tiered() -> None:
    """Neither the deployment's memory warm age nor a namespace's `warm_days` adds a
    move to the history: with no window the table gets no clause at all."""
    warm = {"org": "o", "namespace": "n", "retention_days": 0, "warm_days": 7}
    assert _versions_alter(_FakeSettings(tiering_memory_warm_days=30), [warm]) is None
    both = {"org": "o", "namespace": "n", "retention_days": 14, "warm_days": 7}
    sql = _versions_alter(_FakeSettings(tiering_memory_warm_days=30), [both])
    assert sql is not None and "TO VOLUME" not in sql and "INTERVAL 14 DAY" in sql
    # The head still tiers.
    out = retention_overrides.compute_alters(_FakeSettings(), namespace_overrides=[warm])
    assert "TO VOLUME" in next(sql for target, sql, _ in out if target.table == "loom.memory")


def test_memory_versions_skipped_under_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under the Postgres authority neither the deployment window nor a namespace's
    `retention_days` composes a clause for the history."""
    from server.core import pg

    override = {"org": "o", "namespace": "n", "retention_days": 7, "warm_days": 7}
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert _versions_alter(_FakeSettings(retention_memory_days=30), [override]) is not None
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert _versions_alter(_FakeSettings(retention_memory_days=30), [override]) is None


# ----------------------------------------------------------------------
# apply — runs ALTERs against a stub CH
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_apply_uses_provided_overrides_without_ch_query() -> None:
    """Passing namespace_overrides explicitly bypasses the CH read
    (test harness path; the boot hook fetches them itself)."""
    ch = _DiffCH({})
    n = await retention_overrides.apply(
        _FakeSettings(retention_audit_log_days=365),
        ch=ch,
        namespace_overrides=[],
        leader=True,
    )
    assert n > 0
    assert any("loom.audit_log" in c for c in ch.execute_calls)


@pytest.mark.asyncio
async def test_apply_per_namespace_emits_alters_for_all_tables() -> None:
    """Namespace retention applies to nine tables and leaves audit rows alone."""
    ch = _DiffCH({})
    n = await retention_overrides.apply(
        _FakeSettings(),
        ch=ch,
        namespace_overrides=[
            {"org": "x", "namespace": "y", "retention_days": 90, "warm_days": 0},
        ],
        leader=True,
    )
    assert n == 9


@pytest.mark.asyncio
async def test_apply_continues_after_one_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A bad ALTER on one table mustn't kill the rest."""

    class FlakyCH(_DiffCH):
        async def execute(self, sql: str, params: Any = None) -> None:
            if "loom.documents" in sql:
                raise RuntimeError("CH refused this one")
            await super().execute(sql, params)

    ch = FlakyCH({})
    with caplog.at_level(logging.ERROR, logger="server.storage.retention_overrides"):
        n = await retention_overrides.apply(
            _FakeSettings(retention_audit_log_days=365, retention_documents_days=180),
            ch=ch,
            namespace_overrides=[],
            leader=True,
        )
    assert n == 1  # audit_log succeeded; documents failed
    assert any("loom.audit_log" in c for c in ch.execute_calls)


# ----------------------------------------------------------------------
# Leader-only, change-detected
# ----------------------------------------------------------------------


class _DiffCH(StubCH):
    """A CH stub that knows each table's current TTL and formats queries
    as the identity, so the comparison is textual."""

    def __init__(self, current: dict[str, str], *, fail_lookup: bool = False) -> None:
        super().__init__()
        self.current = current
        self.fail_lookup = fail_lookup
        self.lookups = 0

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        params = params or {}
        if "formatQuerySingleLine" in sql:
            return {"f": "".join(params[f"q{i}"] for i in range(len(params)))}
        if "system.tables" in sql:
            self.lookups += 1
            if self.fail_lookup:
                raise RuntimeError("Code: 60. DB::Exception: unknown table")
            ttl = self.current.get(params["name"])
            return {
                "engine_full": f"MergeTree ORDER BY x{(' TTL ' + ttl) if ttl else ''} SETTINGS index_granularity = 8192"
            }
        return None


def _planned_ttl(table: str) -> str:
    alters = retention_overrides.compute_alters(
        _FakeSettings(retention_audit_log_days=365, retention_memory_days=30),
        namespace_overrides=[],
    )
    for target, alter_sql, _ in alters:
        if target.table == table:
            return alter_sql.split(" MODIFY TTL ", 1)[1]
    raise AssertionError(table)


@pytest.mark.asyncio
async def test_unchanged_ttl_issues_no_alter_and_changed_ttl_does() -> None:
    settings_obj = _FakeSettings(retention_audit_log_days=365, retention_memory_days=30)
    ch = _DiffCH(
        {"audit_log": _planned_ttl("loom.audit_log"), "memory": "created_at + toIntervalDay(7)"}
    )
    n = await retention_overrides.apply(settings_obj, ch=ch, namespace_overrides=[], leader=True)
    assert n == 2
    # audit_log is skipped; the head's TTL changes and the history gets its own
    assert sorted(c.split(" MODIFY ")[0] for c in ch.execute_calls) == [
        "ALTER TABLE loom.memory",
        "ALTER TABLE loom.memory_versions",
    ]
    assert ch.lookups == len(retention_overrides.TARGETS)  # each table read once


@pytest.mark.asyncio
async def test_apply_zero_state_issues_no_alter_on_tables_without_ttl() -> None:
    """No globals, no per-namespace rows and no TTL on any table: indefinite
    retention, zero ALTERs issued."""
    ch = _DiffCH({})
    n = await retention_overrides.apply(_FakeSettings(), ch=ch, namespace_overrides=[], leader=True)
    assert n == 0
    assert ch.execute_calls == []


@pytest.mark.asyncio
async def test_clearing_the_last_override_removes_the_ttl_it_left() -> None:
    """A namespace that sets retention_days back to 0 (and no global window)
    leaves no desired TTL; the TTL an earlier pass set must go, or its rows
    keep being deleted."""
    left = "multiIf(org = 'o' AND namespace = 'ns1', created_at + toIntervalDay(30), now()) DELETE"
    ch = _DiffCH({"memory": left, "audit_log": left})
    n = await retention_overrides.apply(_FakeSettings(), ch=ch, namespace_overrides=[], leader=True)
    assert n == 2
    assert sorted(ch.execute_calls) == [
        "ALTER TABLE loom.audit_log REMOVE TTL",
        "ALTER TABLE loom.memory REMOVE TTL",
    ]


@pytest.mark.asyncio
async def test_a_table_ttl_is_not_removed_when_its_lookup_fails() -> None:
    """REMOVE TTL on a table without one is an error, so an unreadable
    system.tables row defers the removal to the next pass."""
    ch = _DiffCH({}, fail_lookup=True)
    n = await retention_overrides.apply(_FakeSettings(), ch=ch, namespace_overrides=[], leader=True)
    assert n == 0 and ch.execute_calls == []


@pytest.mark.asyncio
async def test_a_ttl_change_is_sent_whatever_mutations_are_pending() -> None:
    """A metadata-only MODIFY TTL or REMOVE TTL creates no mutation and is never held
    behind recalculations or erasure: a lengthened window takes effect at the next pass."""

    class _Busy(_DiffCH):
        async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
            assert "system.mutations" not in sql
            return await super().query_one(sql, params)

    left = "created_at + toIntervalDay(30) DELETE"
    ch = _Busy({"memory": left, "audit_log": left})
    n = await retention_overrides.apply(_FakeSettings(), ch=ch, namespace_overrides=[], leader=True)
    assert n == 2
    assert ch.execute_calls == [
        "ALTER TABLE loom.audit_log REMOVE TTL",
        "ALTER TABLE loom.memory REMOVE TTL",
    ]


@pytest.mark.asyncio
async def test_an_alter_clickhouse_cannot_assign_yet_waits_for_the_next_pass(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _NotAssigned(_DiffCH):
        async def execute(self, sql: str, params: Any = None) -> None:
            raise RuntimeError("Code: 517. DB::Exception: Metadata on replica is not up to date")

    ch = _NotAssigned({})
    with caplog.at_level(logging.INFO, logger="server.storage.retention_overrides"):
        n = await retention_overrides.apply(
            _FakeSettings(retention_audit_log_days=365), ch=ch, namespace_overrides=[], leader=True
        )
    assert n == 0
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_a_clause_longer_than_one_form_field_is_compared_in_pieces() -> None:
    overrides = [
        {"org": "o" * 2000, "namespace": f"ns{i}", "retention_days": 30, "warm_days": 0}
        for i in range(70)
    ]
    planned = dict(
        (t.table, sql)
        for t, sql, _ in retention_overrides.compute_alters(
            _FakeSettings(), namespace_overrides=overrides
        )
    )["loom.agent_events"]
    assert len(planned) > 128 * 1024
    ch = _DiffCH({"agent_events": planned.split(" MODIFY TTL ", 1)[1]})
    seen: list[dict[str, Any]] = []
    real = ch.query_one

    async def query_one(sql: str, params: Any = None) -> dict[str, Any] | None:
        if "formatQuerySingleLine" in sql:
            seen.append(dict(params))
        return await real(sql, params)

    ch.query_one = query_one  # type: ignore[method-assign]
    assert await retention_overrides.current_ttl_matches(ch, "loom.agent_events", planned)
    assert all(len(v.encode()) <= 64 * 1024 for p in seen for v in p.values())


@pytest.mark.asyncio
async def test_a_ttl_an_overlapping_pass_removed_first_is_not_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _AlreadyRemoved(_DiffCH):
        async def execute(self, sql: str, params: Any = None) -> None:
            raise RuntimeError(
                "Code: 36. DB::Exception: Table doesn't have any table TTL expression, "
                "cannot remove. (BAD_ARGUMENTS)"
            )

    ch = _AlreadyRemoved({"memory": "created_at + toIntervalDay(30) DELETE"})
    with caplog.at_level(logging.INFO, logger="server.storage.retention_overrides"):
        n = await retention_overrides.apply(
            _FakeSettings(), ch=ch, namespace_overrides=[], leader=True
        )
    assert n == 0
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_no_managed_table_has_a_schema_ttl() -> None:
    """apply issues REMOVE TTL on a managed table with no window set, which
    would strip a TTL the schema defines; a schema TTL on one of these tables
    needs retention_overrides to restore it instead."""
    schema = (ROOT / "schemas" / "schema.sql").read_text()
    for target in retention_overrides.TARGETS:
        m = re.search(rf"CREATE TABLE IF NOT EXISTS {re.escape(target.table)}\b.*?;", schema, re.S)
        assert m, target.table
        assert not re.search(r"^\s*TTL\b", m.group(0), re.M), (
            f"{target.table} has a schema TTL that server/storage/retention_overrides.py "
            "would remove when no window is set"
        )


def _engine_full(path: Path, table: str) -> str:
    (row,) = run([], f"SELECT engine_full FROM system.tables WHERE name = '{table}'", path=path)
    return str(row["engine_full"])


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.asyncio
async def test_a_cleared_window_removes_the_ttl_on_real_tables(tmp_path: Path) -> None:
    tables = [t.table.removeprefix("loom.") for t in retention_overrides.TARGETS]
    ch = KeptCH(tmp_path, "SET enable_quantized_codec = 1", *(ddl(t) for t in tables))
    set_ttl = await retention_overrides.apply(
        _FakeSettings(),
        ch=ch,
        namespace_overrides=[{"org": "o", "namespace": "ns1", "retention_days": 30}],
        leader=True,
    )
    # A namespace's retention reaches neither the audit log, the usage events nor the
    # receipt stores.
    global_only = ("audit_log", "memory_usage_events", "read_receipts", "read_receipts_private")
    retained = [t for t in tables if t not in global_only]
    assert set_ttl == len(retained)
    assert all(" TTL " in _engine_full(tmp_path, t) for t in retained)
    assert not [t for t in global_only if " TTL " in _engine_full(tmp_path, t)]

    removed = await retention_overrides.apply(
        _FakeSettings(), ch=ch, namespace_overrides=[], leader=True
    )
    assert removed == len(retained)
    assert not [t for t in tables if " TTL " in _engine_full(tmp_path, t)]

    # an overlapping pass sends the same statement; the text apply matches is ClickHouse's
    with pytest.raises(AssertionError, match=retention_overrides._NO_TTL_TO_REMOVE):
        run(["ALTER TABLE loom.audit_log REMOVE TTL"], "SELECT 1", path=tmp_path)


@pytest.mark.asyncio
async def test_non_leader_issues_nothing() -> None:
    ch = _DiffCH({})
    n = await retention_overrides.apply(
        _FakeSettings(retention_audit_log_days=365), ch=ch, namespace_overrides=[], leader=False
    )
    assert n == 0 and ch.execute_calls == [] and ch.lookups == 0


@pytest.mark.asyncio
async def test_comparison_failure_is_fail_open() -> None:
    ch = _DiffCH({}, fail_lookup=True)
    n = await retention_overrides.apply(
        _FakeSettings(retention_audit_log_days=365), ch=ch, namespace_overrides=[], leader=True
    )
    assert n >= 1 and any("loom.audit_log" in c for c in ch.execute_calls)


@pytest.mark.asyncio
async def test_current_ttl_matches_reads_the_table_and_compares_formatted_forms() -> None:
    ch = _DiffCH({"audit_log": "ts + toIntervalDay(365)"})
    assert (
        await retention_overrides.current_ttl_matches(
            ch, "loom.audit_log", "ALTER TABLE loom.audit_log MODIFY TTL ts + toIntervalDay(365)"
        )
        is True
    )
    assert (
        await retention_overrides.current_ttl_matches(
            ch, "loom.audit_log", "ALTER TABLE loom.audit_log MODIFY TTL ts + toIntervalDay(30)"
        )
        is False
    )
    assert (
        await retention_overrides.current_ttl_matches(
            ch, "loom.memory", "ALTER TABLE loom.memory MODIFY TTL created_at + toIntervalDay(30)"
        )
        is False
    )  # no TTL on the table
    assert (
        await retention_overrides.current_ttl_matches(
            _DiffCH({}, fail_lookup=True), "loom.memory", "ALTER TABLE loom.memory MODIFY TTL x"
        )
        is None
    )


# ----------------------------------------------------------------------
# A MODIFY TTL is a metadata change; the leader reconciles
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_alter_is_issued_metadata_only_by_default() -> None:
    """The executed statement carries materialize_ttl_after_modify = 0
    while the planned SQL (what current_ttl_matches compares) stays bare."""
    settings_obj = _FakeSettings(retention_audit_log_days=365)
    ch = _DiffCH({})
    n = await retention_overrides.apply(settings_obj, ch=ch, namespace_overrides=[], leader=True)
    assert n == 1
    (stmt,) = ch.execute_calls
    assert stmt.endswith(retention_overrides.MATERIALIZE_OFF)
    planned = retention_overrides.compute_alters(settings_obj, namespace_overrides=[])[0][1]
    assert "materialize_ttl_after_modify" not in planned
    assert stmt == planned + retention_overrides.MATERIALIZE_OFF


@pytest.mark.asyncio
async def test_reconcile_worker_applies_as_leader(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.workers import retention_reconcile

    seen: dict[str, Any] = {}

    async def _apply(settings_obj: Any, ch: Any = None, **kw: Any) -> int:
        seen.update(kw)
        return 3

    monkeypatch.setattr(retention_overrides, "apply", _apply)
    out = await retention_reconcile.run_pass()
    assert out.alters_issued == 3
    assert seen == {"leader": True}


def test_register_handler_no_longer_alters_tables() -> None:
    """namespace.register does not re-apply table TTLs inline; the worker owns
    them (an inline re-apply issues a MODIFY TTL mutation per registration)."""
    import inspect

    from server.identity.app import namespace as handler

    src = inspect.getsource(handler.handle_namespace_register)
    assert "retention_overrides" not in src or "0510" in src
    assert "_ro.apply(" not in src


def test_reconcile_worker_is_registered_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.workers import registry

    names = [w.name for w in registry.enabled_workers()]
    assert "retention_reconcile" in names


def test_every_managed_table_reads_its_own_retention_and_tiering_settings() -> None:
    """Each setting pair reaches exactly its managed physical tables; both event
    streams share the agent-events retention and tiering settings, both receipt stores
    the receipts' window, a key's version history follows the memory window and the
    memory vector index the search documents' window, neither with a warm tier. By
    default only the receipts expire."""
    from server.settings import Settings

    assert [t.table for t, _, _ in retention_overrides.compute_alters(Settings())] == [
        "loom.read_receipts",
        "loom.read_receipts_private",
    ]
    shared = {
        "agent_events_private": "agent_events",
        "memory_versions": "memory",
        "memory_vectors": "memory_embeddings",
        "read_receipts_private": "read_receipts",
    }
    for target in retention_overrides.TARGETS:
        leaf = target.table.removeprefix("loom.")
        source = shared.get(leaf, leaf)
        warm = {f"tiering_{source}_warm_days": 7} if target.per_namespace else {}
        fake = _FakeSettings(**{f"retention_{source}_days": 30, **warm})
        plan = retention_overrides.compute_alters(fake)
        expected = {
            "agent_events": ["loom.agent_events", "loom.agent_events_private"],
            "memory": ["loom.memory", "loom.memory_versions"],
            "memory_embeddings": ["loom.memory_embeddings", "loom.memory_vectors"],
            "read_receipts": ["loom.read_receipts", "loom.read_receipts_private"],
        }.get(source, [target.table])
        assert [t.table for t, _, _ in plan] == expected
        assert all(p["retention_global"] == 30 for _, _, p in plan)
        assert [p["tiering_global"] for _, _, p in plan] == [
            0
            if t.table in ("loom.memory_versions", "loom.memory_vectors") or not t.per_namespace
            else 7
            for t, _, _ in plan
        ]


def test_no_ttl_deletes_memory_or_its_vectors_under_the_postgres_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Postgres holds the memory: a namespace's retention still reaches the other
    tables, never ClickHouse's copy of the memory or its search documents."""
    from server.settings import settings

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    out = retention_overrides.compute_alters(
        _FakeSettings(tiering_memory_warm_days=30),
        namespace_overrides=[
            {"org": "o", "namespace": "n", "retention_days": 30, "warm_days": 0},
        ],
    )
    by_table = {target.table: sql for target, sql, _ in out}
    assert "loom.audit_log" not in by_table
    assert "DELETE" not in by_table["loom.memory"] and "TO VOLUME" in by_table["loom.memory"]
    assert (
        "loom.memory_embeddings" not in by_table
        or "DELETE" not in by_table["loom.memory_embeddings"]
    )


def test_postgres_authority_puts_no_ttl_on_the_tables_it_holds(monkeypatch) -> None:
    """Under the Postgres authority a TTL on memory or document rows would delete
    ClickHouse's copy alone, leaving the text in Postgres: neither the global days
    nor a namespace's retention_days reaches those tables. A namespace's retention_days
    leaves the documents' chunks too; the deployment's chunks setting still applies."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    alters = retention_overrides.compute_alters(
        _FakeSettings(
            retention_memory_days=30, retention_documents_days=30, retention_chunks_days=30
        ),
        namespace_overrides=[{"org": "o", "namespace": "n", "retention_days": 7, "warm_days": 0}],
    )
    planned = {target.table: sql for target, sql, _ in alters}
    assert not set(planned) & {
        "loom.memory",
        "loom.memory_versions",
        "loom.memory_embeddings",
        "loom.documents",
    }
    assert "multiIf" not in planned["loom.chunks"]
    assert "INTERVAL 7 DAY" not in planned["loom.chunks"]
    assert "INTERVAL 30 DAY" in planned["loom.chunks"]


def test_a_namespace_retention_leaves_chunks_under_postgres(monkeypatch) -> None:
    """With only a namespace's retention_days set, chunks get no TTL under the Postgres
    authority (their documents stay), and do under ClickHouse's."""
    from server.core import pg

    overrides = [{"org": "o", "namespace": "n", "retention_days": 7, "warm_days": 0}]
    monkeypatch.setattr(pg, "enabled", lambda: False)
    under_ch = retention_overrides.compute_alters(_FakeSettings(), namespace_overrides=overrides)
    assert {"loom.chunks", "loom.documents"} <= {t.table for t, _, _ in under_ch}
    monkeypatch.setattr(pg, "enabled", lambda: True)
    under_pg = retention_overrides.compute_alters(_FakeSettings(), namespace_overrides=overrides)
    assert not {"loom.chunks", "loom.documents"} & {t.table for t, _, _ in under_pg}


@pytest.mark.asyncio
async def test_a_ttl_left_from_the_clickhouse_authority_goes_under_postgres(monkeypatch) -> None:
    """A documents TTL an older build or the ClickHouse authority left, here from a
    namespace's retention_days, is removed under Postgres: left, it would delete the
    rows the heads still serve."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    left = "ingested_at + toIntervalDay(30) DELETE"
    ch = _DiffCH({"documents": left})
    n = await retention_overrides.apply(
        _FakeSettings(),
        ch=ch,
        namespace_overrides=[{"org": "o", "namespace": "n", "retention_days": 30}],
        leader=True,
    )
    assert n >= 1
    documents = [c for c in ch.execute_calls if "loom.documents " in c]
    assert documents == ["ALTER TABLE loom.documents REMOVE TTL"], ch.execute_calls


@pytest.mark.asyncio
async def test_namespace_retention_removes_an_inherited_audit_ttl() -> None:
    ch = _DiffCH({"audit_log": "ts + toIntervalDay(1)"})
    await retention_overrides.apply(
        _FakeSettings(),
        ch=ch,
        leader=True,
        namespace_overrides=[{"org": "o", "namespace": "n", "retention_days": 1}],
    )
    assert "ALTER TABLE loom.audit_log REMOVE TTL" in ch.execute_calls


def test_namespace_tiering_preserves_dedicated_audit_retention() -> None:
    out = retention_overrides.compute_alters(
        _FakeSettings(retention_audit_log_days=365),
        namespace_overrides=[{"org": "o", "namespace": "n", "retention_days": 1, "warm_days": 7}],
    )
    sql = next(sql for target, sql, _ in out if target.table == "loom.audit_log")
    assert "TO VOLUME" in sql and "INTERVAL 7 DAY" in sql
    assert "INTERVAL 365 DAY DELETE" in sql
    assert "INTERVAL 1 DAY" not in sql


# ----------------------------------------------------------------------
# loom.memory_usage_events: one global window
# ----------------------------------------------------------------------

_NAMESPACE_DAYS = [
    {"org": "o", "namespace": "n", "retention_days": 7, "warm_days": 0},
    {"org": "o", "namespace": "w", "retention_days": 0, "warm_days": 3},
]


@pytest.mark.parametrize("postgres", [False, True])
def test_the_usage_events_take_one_global_clause(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """No namespace's retention or warm days reach the table, under either authority,
    nor its log line: its readers sum credits across namespaces under one window."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    for overrides in ([], _NAMESPACE_DAYS):
        alters = retention_overrides.compute_alters(
            _FakeSettings(retention_memory_usage_events_days=365),
            namespace_overrides=overrides,
            org_defaults={"o": 30},
        )
        planned = {target.table: (sql, params) for target, sql, params in alters}
        assert planned["loom.memory_usage_events"] == (
            "ALTER TABLE loom.memory_usage_events MODIFY TTL ts + INTERVAL 365 DAY DELETE",
            {"retention_global": 365, "tiering_global": 0, "overrides": 0},
        )
    alters = retention_overrides.compute_alters(
        _FakeSettings(), namespace_overrides=_NAMESPACE_DAYS
    )
    assert "loom.memory_usage_events" not in {target.table for target, _, _ in alters}


@pytest.mark.parametrize("postgres", [False, True])
def test_both_receipt_stores_take_the_one_global_window(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Both stores expire after `retention_read_receipts_days`, and no namespace's or
    org's retention reaches them: a receipt outlives its namespace's rows, as the record
    of what a read served."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    for overrides in ([], _NAMESPACE_DAYS):
        alters = retention_overrides.compute_alters(
            _FakeSettings(retention_read_receipts_days=190),
            namespace_overrides=overrides,
            org_defaults={"o": 30},
        )
        planned = {target.table: (sql, params) for target, sql, params in alters}
        for table in ("loom.read_receipts", "loom.read_receipts_private"):
            assert planned[table] == (
                f"ALTER TABLE {table} MODIFY TTL ts + INTERVAL 190 DAY DELETE",
                {"retention_global": 190, "tiering_global": 0, "overrides": 0},
            )


def test_the_receipt_window_is_never_forever_or_shorter_than_a_served_to_window() -> None:
    """Fails when the setting accepts fewer days than a copy rule's `served_to` looks back
    over: such a rule would count only the readers whose receipts are still kept, and a
    memory that met the condition would read as not matching."""
    from server.memory.domain.copy_rules import MAX_SERVED_DAYS
    from server.settings.catalog import StorageSettings

    field = StorageSettings.model_fields["retention_read_receipts_days"]
    assert field.default == 190
    bounds = {type(m).__name__: m for m in field.metadata}
    assert bounds["Ge"].ge == MAX_SERVED_DAYS and bounds["Le"].le == 3650


@pytest.mark.asyncio
async def test_a_usage_window_set_to_zero_removes_the_ttl() -> None:
    ch = _DiffCH({"memory_usage_events": "ts + toIntervalDay(365)"})
    await retention_overrides.apply(_FakeSettings(), ch=ch, namespace_overrides=[], leader=True)
    assert ch.execute_calls == ["ALTER TABLE loom.memory_usage_events REMOVE TTL"]


@pytest.mark.asyncio
async def test_a_removed_usage_ttl_comes_back_while_the_window_is_set() -> None:
    """A manual REMOVE TTL does not end the window: the next pass installs it again,
    which is why a rollback sets the setting to 0 on every replica."""
    ch = _DiffCH({})
    await retention_overrides.apply(
        _FakeSettings(retention_memory_usage_events_days=365),
        ch=ch,
        namespace_overrides=[],
        leader=True,
    )
    assert ch.execute_calls == [
        "ALTER TABLE loom.memory_usage_events MODIFY TTL ts + INTERVAL 365 DAY DELETE"
        + retention_overrides.MATERIALIZE_OFF
    ]
