"""The governance guard (`server/core/governance_journal.py`): the ClickHouse client and the
Postgres statement logger report every write to it; a governance write outside
`governed_write`, its removal path or `ungoverned`, and a content removal outside its
removal path, are counted with the site that made them and fail `ops.health` for a
platform admin."""

from __future__ import annotations

import asyncio
import types
from collections.abc import Iterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch, governance_journal, pg
from server.core.governance_journal import GovernanceBypass

NOW = datetime(2026, 1, 1)
CENSUS = frozenset({"loom.memory", "loom.documents", "loom.chunks", "pg:loom.memory_current"})


@pytest.fixture(autouse=True)
def counted(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(governance_journal, "_census", CENSUS)
    governance_journal._BYPASS.clear()
    yield
    governance_journal._BYPASS.clear()


def _tables() -> list[str]:
    return [entry["table"] for entry in governance_journal.bypasses()]


def _module(name: str, source: str, **names: Any) -> types.ModuleType:
    """A module named `name` (a server package's, for the site the guard names)."""
    module = types.ModuleType(name)
    module.__dict__.update(names)
    exec(compile(source, f"<{name}>", "exec"), module.__dict__)
    return module


# -- the site -----------------------------------------------------------------------------


def test_the_site_is_the_first_server_frame_outside_core() -> None:
    store = _module(
        "server.core.example_store",
        "def put(rows):\n    governance_journal.observe_insert('loom.namespace_grants', rows)\n",
        governance_journal=governance_journal,
    )
    route = _module(
        "server.identity.app.example_routes",
        "def handler():\n    store.put([{'org': 'acme'}])\n",
        store=store,
    )
    route.handler()
    (entry,) = governance_journal.bypasses()
    assert entry == {
        "kind": "bypass",
        "table": "loom.namespace_grants",
        "field": "",
        "value": "",
        "site": "identity.app.example_routes.handler",
        "count": 1,
    }


def test_with_no_server_frame_the_query_tag_names_the_site() -> None:
    token = ch.query_tag_var.set("worker.example_pass org=acme")
    try:
        governance_journal.observe_pg("UPDATE loom.namespace_invites SET state = 'cancelled'")
    finally:
        ch.query_tag_var.reset(token)
    assert [e["site"] for e in governance_journal.bypasses()] == ["worker.example_pass"]


# -- the client hooks ---------------------------------------------------------------------


async def test_the_clickhouse_client_reports_its_writes(
    strict_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unguarded(sql: str, table: str | None, extra: Any) -> Any:
        return extra

    monkeypatch.setattr(ch, "_guard_statement", unguarded)
    client = SimpleNamespace()
    with pytest.raises(GovernanceBypass):
        await ch.CHClient.insert(client, "loom.namespace_grants", [{"org": "acme"}])  # type: ignore[arg-type]
    with pytest.raises(GovernanceBypass):
        await ch.CHClient.execute(client, "ALTER TABLE loom.blacklist UPDATE hit_count = 1 WHERE 1")  # type: ignore[arg-type]


def test_the_postgres_statement_logger_reports_its_writes(
    strict_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg.request_work, "note_pg_statement", lambda ms: None)
    with pytest.raises(GovernanceBypass):
        pg._note_statement(SimpleNamespace(elapsed=0.001, query="UPDATE loom.org_admins SET x = 1"))


# -- what is counted ----------------------------------------------------------------------


def test_the_guard_logs_only_registered_table_names(caplog: pytest.LogCaptureFixture) -> None:
    with ch.query_tag("worker.example_pass"):
        governance_journal.observe_statement(
            "INSERT INTO loom.namespace_grants SELECT 'sample_org'"
        )
        governance_journal.observe_statement("DELETE FROM loom.memory WHERE org = 'sample_org'")
        governance_journal.observe_pg("DELETE FROM loom.memory_current WHERE org = $1")
        governance_journal._unclassified("loom.unknown_table", "unknown_field", "unknown_value")

    assert "loom.namespace_grants" in caplog.text
    assert "loom.memory " in caplog.text and "pg:loom.memory_current" in caplog.text
    assert "unclassified: <unknown>" in caplog.text
    assert "worker.example_pass" in caplog.text and "sample_org" not in caplog.text
    assert "unknown_table" not in caplog.text
    assert "unknown_field" not in caplog.text
    assert "unknown_value" not in caplog.text
    assert "loom.unknown_table" in _tables()


def test_a_governance_write_outside_its_path_raises_under_strict(strict_guard: None) -> None:
    with pytest.raises(GovernanceBypass):
        governance_journal.observe_insert("loom.namespaces", [{"org": "acme"}])
    with pytest.raises(GovernanceBypass):
        governance_journal.observe_statement("ALTER TABLE loom.blacklist UPDATE hit_count = 1")
    with pytest.raises(GovernanceBypass):
        governance_journal.observe_pg("UPDATE loom.namespace_invites SET state = 'cancelled'")


def test_a_document_tombstone_is_a_removal_and_a_plain_version_is_not(strict_guard: None) -> None:
    governance_journal.observe_insert("loom.documents", [{"superseded_at": None}])
    with pytest.raises(GovernanceBypass):
        governance_journal.observe_insert("loom.documents", [{"superseded_at": NOW}])


def test_hidden_chunks_and_supersessions_are_no_removal(strict_guard: None) -> None:
    governance_journal.observe_insert("loom.chunks", [{"hidden": 1, "chunk_id": "c-1"}])
    governance_journal.observe_insert("loom.chunk_supersessions", [{"chunk_id": "c-1"}])
    assert not governance_journal.bypasses()


def test_a_head_delete_outside_its_removal_path_is_counted() -> None:
    sql = "DELETE FROM loom.memory_current WHERE org = $1 AND id = $2"
    governance_journal.observe_pg(sql)
    with governance_journal.journalled_by("memory.delete"):
        governance_journal.observe_pg(sql)
    assert _tables() == ["pg:loom.memory_current"]


def test_reads_and_other_tables_pass_the_guard(strict_guard: None) -> None:
    governance_journal.observe_statement("SELECT * FROM loom.namespace_grants FINAL")
    governance_journal.observe_statement("ALTER TABLE loom.namespaces ADD COLUMN x UInt8")
    governance_journal.observe_insert("loom.memory", [{"org": "acme"}])
    governance_journal.observe_pg("SELECT * FROM loom.namespaces WHERE org = $1")
    governance_journal.observe_pg("INSERT INTO loom.mirror_deliveries (tbl) VALUES ($1)")


# -- the scopes ---------------------------------------------------------------------------


async def test_a_governed_write_covers_its_own_table_alone(
    strict_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(governance_journal, "outbox_store", lambda: None)

    async def write(table: str) -> None:
        governance_journal.observe_insert(table, [{"org": "acme"}])

    await governance_journal.governed_write(
        "loom.namespace_grants", [{"org": "acme"}], lambda: write("loom.namespace_grants")
    )
    with pytest.raises(GovernanceBypass):
        await governance_journal.governed_write(
            "loom.namespace_grants", [{"org": "acme"}], lambda: write("loom.namespaces")
        )


def test_a_removal_over_every_table_leaves_governance_writes_counted() -> None:
    """A path over every content table ({ALL}) covers removals from the census tables, not
    governance writes; a path that writes governance tables names them."""
    with governance_journal.not_journalled("instance.import"):
        governance_journal.observe_statement("DELETE FROM loom.memory WHERE org = 'acme'")
        governance_journal.observe_insert("loom.namespace_grants", [{"org": "acme"}])
    with governance_journal.not_journalled("erasure.fence"):
        governance_journal.observe_insert("loom.namespace_grants", [{"org": "acme"}])
    assert _tables() == ["loom.namespace_grants"]


def test_ungoverned_covers_governance_tables_and_no_removal() -> None:
    with governance_journal.ungoverned("a copy between stores"):
        governance_journal.observe_insert("loom.namespaces", [{"org": "acme"}])
        governance_journal.observe_statement("DELETE FROM loom.memory WHERE org = 'acme'")
    assert _tables() == ["loom.memory"]


# -- the statement targets ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "found"),
    [
        ("INSERT INTO loom.code_repos SELECT * FROM loom.code_repos", ("loom.code_repos", False)),
        ("ALTER TABLE loom.blacklist UPDATE x = 1 WHERE 1", ("loom.blacklist", False)),
        ("ALTER TABLE loom.memory DELETE WHERE org = 'a'", ("loom.memory", True)),
        ("ALTER TABLE loom.memory DROP PARTITION 'a'", ("loom.memory", True)),
        ("DELETE FROM loom.memory WHERE org = 'a'", ("loom.memory", True)),
        ("TRUNCATE TABLE IF EXISTS loom.memory", ("loom.memory", True)),
        ("/* tag */ DELETE FROM documents WHERE 1", ("loom.documents", True)),
        ("ALTER TABLE loom.memory ADD COLUMN x UInt8", None),
        ("SELECT 1", None),
    ],
)
def test_the_statement_target(sql: str, found: tuple[str, bool] | None) -> None:
    assert governance_journal._ch_target(sql) == found


def test_a_postgres_statement_names_each_table_it_writes() -> None:
    assert governance_journal._pg_targets(
        "WITH gone AS (DELETE FROM loom.memory_current WHERE id = $1) "
        "INSERT INTO loom.principal_group_members (org) VALUES ($2)"
    ) == ("pg:loom.memory_current", "loom.principal_groups")


# -- ops.health ---------------------------------------------------------------------------


@pytest.mark.parametrize("platform_admin", [True, False])
def test_a_bypass_fails_ops_health_for_a_platform_admin(
    monkeypatch: pytest.MonkeyPatch, platform_admin: bool
) -> None:
    from server.auth import authz
    from server.insights.api.models_ops import OpsHealthInput
    from server.insights.app import ops as ops_mod
    from tests.unit.test_ops_health_parts import _CH

    monkeypatch.setattr(ch, "get_client", lambda: _CH(parts=[], failed=[]))
    monkeypatch.setattr(authz, "is_platform_admin", lambda auth: platform_admin)
    governance_journal.observe_insert("loom.namespace_grants", [{"org": "acme"}])
    out = asyncio.run(ops_mod.handle_ops_health(OpsHealthInput(org="acme")))
    checks = {c.name: c for c in out.checks}
    if not platform_admin:
        assert "governance_journal_bypass" not in checks
        return
    check = checks["governance_journal_bypass"]
    assert check.status == "fail" and out.overall == "fail"
    assert [s["table"] for s in check.data["sites"]] == ["loom.namespace_grants"]


def test_a_value_its_rule_does_not_list_fails_ops_health_naming_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import authz
    from server.insights.api.models_ops import OpsHealthInput
    from server.insights.app import ops as ops_mod
    from tests.unit.test_ops_health_parts import _CH

    monkeypatch.setattr(ch, "get_client", lambda: _CH(parts=[], failed=[]))
    monkeypatch.setattr(authz, "is_platform_admin", lambda auth: True)
    governance_journal._unclassified("loom.knowledge_sources", "access", "elsewhere")
    out = asyncio.run(ops_mod.handle_ops_health(OpsHealthInput(org="acme")))
    check = {c.name: c for c in out.checks}["governance_journal_bypass"]
    assert check.status == "fail"
    assert [(s["field"], s["value"]) for s in check.data["sites"]] == [("access", "elsewhere")]
    assert (
        "for a value a per_value field does not list, add it to the field's values with its "
        "effect" in check.repair
    )
