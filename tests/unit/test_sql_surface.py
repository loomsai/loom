"""The SQL surface's views and its scope rows: every view reads through its
definer and admits only the scope rows of the user that sent the statement,
and `loom sql-access` writes whole rows that give a user exactly one scope
through exactly the views its grant names."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.naming import not_reserved_sql
from server.core.paths import MIGRATIONS_DIR
from server.core.schema.journal import sorted_migrations
from server.insights.domain import sql_surface as surface
from tests.unit.ch_fake import RecordingCH, Statement, server_error
from tests.unit.clock_fake import ManualClock
from tests.unit.schema_ddl import ddl

NOW = datetime(2026, 1, 2, tzinfo=UTC)
_VIEW = re.compile(r"CREATE (?:OR REPLACE VIEW|VIEW IF NOT EXISTS) loom\.(sql_v1_\w+)(.*?);", re.S)


def _views() -> dict[str, str]:
    """Each view as the last migration that defines it leaves it."""
    views: dict[str, str] = {}
    for path in sorted_migrations(MIGRATIONS_DIR.glob("*.sql")):
        views.update(_VIEW.findall(path.read_text(encoding="utf-8")))
    return views


def test_the_granted_views_are_the_migrations_views() -> None:
    assert sorted(_views()) == sorted(surface.VIEWS)


@pytest.mark.parametrize("view", surface.VIEWS)
def test_each_view_reads_through_its_definer(view: str) -> None:
    """What each view admits is the integration test's (test_sql_surface_live_ch.py)."""
    body = " ".join(_views()[view].split())
    assert body.startswith("DEFINER = CURRENT_USER SQL SECURITY DEFINER AS"), view


# Each source read once, as a scalar, and the two CTEs over those scalars.
_SCOPE_CTE = re.compile(
    r"WITH \(SELECT groupUniqArray.*?arrayJoin\(restricted_rows\) AS r\)\)\s*SELECT", re.S
)
# Ends with the mirror term: no view shows a mirror's rows, whatever the grant.
_ADMIT = re.compile(
    r"\(\(org, namespace\) IN \(SELECT org, namespace FROM scope\).*?restricted\)"
    + re.escape(f" AND {not_reserved_sql()}"),
    re.S,
)


def test_every_view_scopes_and_excludes_alike() -> None:
    """One changed clause in one view would widen it silently."""
    shapes = set()
    for view, body in _views().items():
        flat = " ".join(body.split())
        cte, admit = _SCOPE_CTE.search(flat), _ADMIT.search(flat)
        assert cte and admit, view
        shapes.add((cte.group(0), admit.group(0)))
    assert len(shapes) == 1, shapes


def test_the_runs_view_scopes_and_excludes_as_every_view() -> None:
    """The runs view ends at the admit clause: no term after it widens or
    narrows what the scope rows admit."""
    views = {name: " ".join(body.split()) for name, body in _views().items()}
    runs, memories = views["sql_v1_runs"], views["sql_v1_memories"]
    for clause in (_SCOPE_CTE, _ADMIT):
        mine, theirs = clause.search(runs), clause.search(memories)
        assert mine and theirs and mine.group(0) == theirs.group(0)
    admit = _ADMIT.search(runs)
    assert admit and runs[admit.end() :] == ""
    assert f"FROM loom.agent_runs FINAL WHERE {admit.group(0)}" in runs


def test_the_runs_view_selects_no_text_of_a_run() -> None:
    """A column of the ledger that holds what a run was asked or answered,
    its metadata, a memory key or a grade's reason never reaches the view."""
    flat = " ".join(_views()["sql_v1_runs"].split())
    selected = flat.split(") SELECT ", 1)[1].split(" FROM loom.agent_runs", 1)[0]
    assert selected == (
        "org, namespace, run_id, agent, user_id, session_id, status, "
        "started_at, completed_at, grade, graded_at, "
        "length(memories_used) AS memories_reported"
    )


def test_a_granted_user_carries_the_views_profile_and_both_profiles_hold_the_same_settings() -> (
    None
):
    statements = surface.profile_sql(surface.Caps(10, 1000, 2000, 4, 8))
    names = [surface.PROFILE, surface.PROFILE_VIEWS]
    assert [s.split("` SETTINGS ", 1)[0] + "`" for s in statements] == [
        f"{verb} `{name}`"
        for name in names
        for verb in ("CREATE SETTINGS PROFILE IF NOT EXISTS", "ALTER SETTINGS PROFILE")
    ]
    assert len({s.split("` SETTINGS ", 1)[1] for s in statements}) == 1
    assert surface.create_user_sql("u", "pw").endswith(
        f"SETTINGS PROFILE '{surface.PROFILE_VIEWS}'"
    )
    # One profile: the user stops carrying the first, which an older build recognises.
    assert surface.profile_user_sql("u") == (
        f"ALTER USER `u` SETTINGS PROFILE '{surface.PROFILE_VIEWS}'"
    )
    ch = _fake(exists=True)
    _grant(ch, lambda user, password: "")
    assert ch.statements(surface.profile_user_sql("acme_bi"), kind="execute")


def test_both_profiles_inherit_the_operators_profile_first() -> None:
    # Every later element wins: the pins and caps override the operator's profile.
    caps = surface.Caps(10, 1000, 2000, 4, 8)
    statements = surface.profile_sql(caps, "analyst_work")
    assert len(statements) == 4
    assert all(
        s.split("` SETTINGS ", 1)[1].startswith(f"INHERIT 'analyst_work', {surface.PINNED[0]}")
        for s in statements
    )
    assert not any("INHERIT" in s for s in surface.profile_sql(caps))


def test_a_user_on_either_profile_is_a_sql_user_of_the_surface() -> None:
    from server.insights.store import sql_access as store

    ch = _fake(exists=True)
    assert asyncio.run(store.user_kind("acme_bi", ch=ch)) == "surface"
    (read,) = ch.statements("FROM system.settings_profile_elements")
    assert "inherit_profile IN {p:Array(String)}" in read.sql
    assert read.params["p"] == [surface.PROFILE, surface.PROFILE_VIEWS]


def test_the_profile_lets_a_statement_change_only_harmless_settings() -> None:
    caps = surface.Caps(10, 1000, 2000, 4, 8)
    statements = surface.profile_sql(caps)
    assert statements[0].startswith(f"CREATE SETTINGS PROFILE IF NOT EXISTS `{surface.PROFILE}`")
    assert len(statements) == 4
    for statement in statements:
        listed = statement.split("` SETTINGS ", 1)[1].split(", ")
        changeable = [s.split()[0] for s in listed if s.endswith(" CHANGEABLE_IN_READONLY")]
        assert changeable == ["final", "join_use_nulls", "group_by_use_nulls", "transform_null_in"]
        assert [s for s in listed if not s.endswith("CHANGEABLE_IN_READONLY")] == [
            *surface.PINNED,
            "max_execution_time = 10",
            "max_rows_to_read = 1000",
            "max_memory_usage = 2000",
            "max_threads = 4",
            "max_concurrent_queries_for_user = 8",
        ]
    assert surface.PINNED[0] == "readonly = 1 CONST"
    for pin in (
        "apply_deleted_mask = 1 CONST",
        "use_query_cache = 0 CONST",
        "use_query_condition_cache = 0 CONST",
        "optimize_move_to_prewhere_if_final = 0 CONST",
        "apply_patch_parts = 1 CONST",
        "use_skip_indexes_if_final_exact_mode = 1 CONST",
        "do_not_merge_across_partitions_select_final = 0 CONST",
        "query_plan_filter_push_down = 0 CONST",
        "enable_optimize_predicate_expression = 0 CONST",
        "allow_introspection_functions = 0 CONST",
        "send_logs_level = 'none' CONST",
        *(f"{mode} = 'throw' CONST" for mode in surface.OVERFLOW_MODES),
    ):
        assert pin in surface.PINNED, pin
    assert len(surface.OVERFLOW_MODES) == 11


def test_the_access_rows_are_whole() -> None:
    columns = re.findall(r"^\s+`(\w+)`", ddl("sql_access"), re.M)
    assert tuple(columns) == surface.ACCESS_COLUMNS
    rows = surface.access_rows("u", surface.Scope("o", ("a",)), set(), NOW)
    assert rows == [
        {"user_name": "u", "org": "o", "namespace": "a", "granted": True, "updated_at": NOW}
    ]


def test_a_rescope_revokes_what_the_user_no_longer_reads() -> None:
    held = {("o", "a"), ("o", "b"), ("p", "*")}
    rows = surface.access_rows("u", surface.Scope("o", ("b", "c")), held, NOW)
    assert [(r["org"], r["namespace"], r["granted"]) for r in rows] == [
        ("o", "a", False),
        ("o", "b", True),
        ("o", "c", True),
        ("p", "*", False),
    ]
    revoked = surface.revoke_rows("u", held, NOW)
    assert {(r["org"], r["namespace"]) for r in revoked} == held
    assert not any(r["granted"] for r in revoked)


def test_the_whole_deployment_is_one_row() -> None:
    assert surface.Scope(surface.ALL, ()).rows() == {("*", "*")}


@pytest.mark.parametrize(
    ("scope", "refused"),
    [
        (surface.Scope("o", ("a", "b")), False),
        (surface.Scope("o", ("*",)), False),
        (surface.Scope("*", ()), False),
        (surface.Scope("*", ("a",)), True),
        (surface.Scope("", ("a",)), True),
        (surface.Scope("o", ()), True),
        (surface.Scope("o", ("*", "a")), True),
        (surface.Scope("o", ("",)), True),
    ],
)
def test_a_scope_names_something_to_read(scope: surface.Scope, refused: bool) -> None:
    assert bool(surface.scope_problem(scope)) is refused


@pytest.mark.parametrize(
    ("name", "refused"),
    [
        ("acme_bi", False),
        ("a" * 64, False),
        ("a" * 65, True),
        ("1acme", True),
        ("acme`; DROP USER loom; --", True),
        ("acme-bi", True),
        ("loom", True),
        # The SQL surface's probe user under the Postgres authority, of any deployment.
        ("loom_sql_surface_probe_0123456789abcdef", True),
    ],
)
def test_a_user_name_is_plain_and_not_looms_own(name: str, refused: bool) -> None:
    assert bool(surface.user_name_problem(name, {"loom"})) is refused


def test_a_drawn_password_meets_the_cloud_rules() -> None:
    password = surface.draw_password()
    assert re.search(r"[a-z]", password) and re.search(r"[A-Z]", password)
    assert re.search(r"[0-9]", password) and re.search(r"[^A-Za-z0-9]", password)
    assert len(password) >= 40 and password != surface.draw_password()


def test_a_new_user_is_granted_the_views_alone() -> None:
    assert surface.create_user_sql("acme_bi", "pw'x") == (
        "CREATE USER `acme_bi` IDENTIFIED WITH sha256_password BY 'pw\\'x' "
        f"SETTINGS PROFILE '{surface.PROFILE_VIEWS}'"
    )
    grants = surface.grant_sql("`loom`", "acme_bi", surface.VIEWS)
    assert grants == [f"GRANT SELECT ON `loom`.`{v}` TO `acme_bi`" for v in surface.VIEWS]
    revokes = surface.revoke_sql("`loom`", "acme_bi", ("sql_v1_runs",))
    assert revokes == ["REVOKE SELECT ON `loom`.`sql_v1_runs` FROM `acme_bi`"]


def test_the_views_are_the_five_earlier_ones_and_runs() -> None:
    assert surface.VIEWS == (*surface.EARLIER_VIEWS, "sql_v1_runs")
    assert len(surface.EARLIER_VIEWS) == 5
    assert surface.short_names(surface.VIEWS) == (
        "memories,memory_history,conversations,agent_events,usage_daily,runs"
    )
    # In the surface's order, whatever order they were named in, each once.
    assert surface.views_named(("runs", "memories", "runs")) == (
        ("sql_v1_memories", "sql_v1_runs"),
        "",
    )


@pytest.mark.parametrize("names", [("run",), ("runs", "sql_v1_runs"), ("*",), ("",), ()])
def test_an_unknown_view_name_is_refused(names: tuple[str, ...]) -> None:
    from server.insights.app.sql_access import AccessRefused

    listed = "memories, memory_history, conversations, agent_events, usage_daily, runs"
    views, problem = surface.views_named(names)
    assert views == () and problem.endswith(listed), problem
    # Before any read or statement, for a user that exists and for one that does not.
    for exists in (True, False):
        ch = _fake(exists=exists)
        with pytest.raises(AccessRefused, match=re.escape(listed)):
            _grant(ch, lambda user, password: "", views=names)
        assert ch.calls == []


@pytest.mark.parametrize(
    "argv",
    [
        ["--user", "u", "--org", "o", "--all"],
        ["--user", "u", "--namespaces", "a"],
    ],
)
def test_the_cli_takes_an_org_or_the_whole_deployment(argv: list[str]) -> None:
    import argparse

    from server.cli.sql_access import register_sql_access_cli

    parser = argparse.ArgumentParser()
    register_sql_access_cli(parser.add_subparsers())
    with pytest.raises(SystemExit):
        parser.parse_args(["sql-access", "grant", *argv])


def test_star_is_not_an_org_name() -> None:
    import argparse

    from server.cli.sql_access import _scope, register_sql_access_cli

    parser = argparse.ArgumentParser()
    register_sql_access_cli(parser.add_subparsers())
    args = parser.parse_args(["sql-access", "grant", "--user", "u", "--org", "*"])
    assert surface.scope_problem(_scope(args)) == "name the org"


def test_the_whole_deployment_takes_no_namespaces_from_the_cli() -> None:
    import argparse

    from server.cli.sql_access import _scope, register_sql_access_cli

    parser = argparse.ArgumentParser()
    register_sql_access_cli(parser.add_subparsers())
    args = parser.parse_args(["sql-access", "grant", "--user", "u", "--all", "--namespaces", "a"])
    assert surface.scope_problem(_scope(args)) == "the whole deployment takes no namespaces"


def test_a_grant_never_reaches_a_restricted_namespace_the_views_cannot_leave_out() -> None:
    config = {("o", "code-private"), ("p", "code-private")}
    directory = {("o", "hr")}

    def reach(org: str, *namespaces: str) -> list[tuple[str, str]]:
        return surface.restricted_reach(surface.Scope(org, namespaces), config, directory)

    assert reach("o", "support") == []
    assert reach("o", "hr") == [("o", "hr")]
    assert reach("o", "code-private") == [("o", "code-private")]
    # A wildcard leaves the directory's restricted namespaces to the views.
    assert reach("o", "*") == [("o", "code-private")]
    assert reach("*") == [("o", "code-private"), ("p", "code-private")]


def test_a_later_row_wins_over_a_grant_from_a_clock_ahead() -> None:
    ahead = datetime(2026, 1, 2, 0, 5, tzinfo=UTC)
    assert surface.next_version(NOW, ahead) == ahead + timedelta(milliseconds=1)
    assert surface.next_version(NOW, None) == NOW
    # ClickHouse hands DateTime64 back naive; it is UTC.
    assert surface.next_version(NOW, ahead.replace(tzinfo=None)) > ahead


def _fake(
    *,
    exists: bool,
    held: list[dict[str, Any]] | None = None,
    cls: type[RecordingCH] = RecordingCH,
    views: tuple[str, ...] = surface.EARLIER_VIEWS,
) -> RecordingCH:
    """`views` is what `system.grants` answers for the user at every read."""
    ch = cls()
    ch.on("FROM loom.namespaces FINAL", [])
    ch.on("FROM system.users", [{"n": int(exists)}])
    ch.on("FROM system.settings_profile_elements", [{"n": int(exists)}])
    ch.on("FROM loom.sql_access FINAL", held or [])
    ch.on("FROM system.grants", [{"user_name": "acme_bi", "table": view} for view in views])
    return ch


def _grant(
    ch: RecordingCH, check: Any, *, rotate: bool = False, views: tuple[str, ...] | None = None
) -> Any:
    from server.insights.app import sql_access

    scope = surface.Scope("o", ("a",))
    return asyncio.run(
        sql_access.grant("acme_bi", scope, login_check=check, rotate=rotate, views=views, ch=ch)
    )


def _executed(ch: RecordingCH) -> list[str]:
    """Each statement sent, by its first two words."""
    return [
        " ".join(s.sql.split()[:2]) if s.kind == "execute" else "INSERT"
        for s in ch.calls
        if s.kind in ("execute", "insert")
    ]


def _changes(ch: RecordingCH, verb: str) -> list[str]:
    """The views `verb` (GRANT or REVOKE) named, in the order sent."""
    sent = [s.sql for s in ch.statements(f"{verb} SELECT ON", kind="execute")]
    return [sql.split("`")[1] for sql in sent]


class _FailingInsertCH(RecordingCH):
    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        raise RuntimeError("insert refused")


@pytest.fixture(autouse=True)
def _no_code_repos(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.insights.app.sql_access.config_entries", list)


def test_the_restricted_config_is_read_before_the_registry_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CLI process never reads the code registry: the check must not need it."""
    from server.code.domain.index import repos
    from server.insights.app import sql_access

    # The real accessor, not the autouse stand-in; the registry never read.
    monkeypatch.setattr(sql_access, "config_entries", repos.config_entries)
    monkeypatch.setattr(repos.settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    entries = [
        {
            "org": "acme",
            "namespace": "code-private",
            "repo": "acme/private",
            "classification": "restricted",
        },
        {"org": "acme", "namespace": "code-open", "repo": "acme/open"},
    ]
    monkeypatch.setattr(repos.settings, "code_repos_json", json.dumps(entries))
    with pytest.raises(repos.RegistryUnread):
        repos.configured_repos()
    assert sql_access.config_restricted() == {("acme", "code-private")}


def test_a_new_user_exists_before_its_scope_and_is_granted_last() -> None:
    ch = _fake(exists=False)
    done = _grant(ch, lambda user, password: "")
    assert done.created and done.password
    steps = [s for s in _executed(ch) if not s.endswith("SETTINGS")]
    assert steps == ["CREATE USER", "INSERT", *["GRANT SELECT"] * len(surface.EARLIER_VIEWS)]
    assert [r["granted"] for r in ch.inserted("sql_access")] == [True]
    # Nothing to take from a user made a moment ago, and nobody else's grant to read back.
    assert not ch.statements("REVOKE ") and not ch.statements("FROM system.grants")


def test_a_grant_names_only_the_views_asked_for() -> None:
    ch = _fake(exists=False)
    done = _grant(ch, lambda user, password: "", views=("runs",))
    assert done.views == ("sql_v1_runs",)
    assert _changes(ch, "GRANT") == ["sql_v1_runs"]
    ch = _fake(exists=True, views=("sql_v1_memories", "sql_v1_runs"))
    done = _grant(ch, lambda user, password: "", views=("runs", "memories"))
    assert done.views == ("sql_v1_memories", "sql_v1_runs")
    assert _changes(ch, "GRANT") == ["sql_v1_memories", "sql_v1_runs"]


def test_no_views_flag_grants_a_new_user_the_five_earlier_views() -> None:
    ch = _fake(exists=False)
    done = _grant(ch, lambda user, password: "")
    assert done.views == surface.EARLIER_VIEWS
    assert _changes(ch, "GRANT") == list(surface.EARLIER_VIEWS)
    assert "sql_v1_runs" not in _changes(ch, "GRANT")


@pytest.mark.parametrize("rotate", [False, True])
def test_a_rescope_or_a_rotate_without_views_keeps_a_runs_only_user_on_runs(rotate: bool) -> None:
    ch = _fake(exists=True, views=("sql_v1_runs",))
    done = _grant(ch, lambda user, password: "", rotate=rotate)
    assert done.views == ("sql_v1_runs",) and bool(done.password) is rotate
    assert _changes(ch, "GRANT") == ["sql_v1_runs"]
    assert _changes(ch, "REVOKE") == list(surface.EARLIER_VIEWS)


class _NoGrantsReadCH(RecordingCH):
    """ClickHouse refusing the command's user the read of `system.grants`."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        if "FROM system.grants" in sql:
            self.calls.append(Statement("query_all", sql, dict(params or {})))
            raise server_error("loom: Not enough privileges.", 497)
        return await super().query_all(sql, params, **kw)


@pytest.mark.parametrize("unread", [True, False])
def test_no_views_flag_is_refused_when_the_users_views_cannot_be_read(unread: bool) -> None:
    """The command never guesses a view set: a user whose views ClickHouse will
    not show, or that holds none, is refused before any statement changes access."""
    from server.insights.app.sql_access import AccessRefused

    ch = _fake(exists=True, views=(), cls=_NoGrantsReadCH if unread else RecordingCH)
    wanted = "could not be read: name them with --views" if unread else "holds no view: .*--views"
    with pytest.raises(AccessRefused, match=wanted) as refused:
        _grant(ch, lambda user, password: "", rotate=True)
    assert _executed(ch) == []
    if unread:
        assert "run GRANT SELECT ON system.grants TO" in str(refused.value)


def test_a_rescope_revokes_then_writes_the_scope_then_grants() -> None:
    ch = _fake(exists=True, views=("sql_v1_runs",))
    _grant(ch, lambda user, password: "", views=("runs",))
    steps = [s for s in _executed(ch) if not s.endswith("SETTINGS")]
    assert steps == ["ALTER USER", *["REVOKE SELECT"] * 5, "INSERT", "GRANT SELECT"]
    assert _changes(ch, "REVOKE") == list(surface.EARLIER_VIEWS)
    # The views are read once, after the last grant: with --views nothing is read before.
    reads = [i for i, s in enumerate(ch.calls) if "FROM system.grants" in s.sql]
    assert reads == [len(ch.calls) - 1]


@pytest.mark.parametrize(
    ("held", "said", "taken"),
    [
        (("sql_v1_memories", "sql_v1_runs"), "held memories,runs, not runs", ["sql_v1_memories"]),
        ((), "held no view, not runs", []),
    ],
)
def test_a_read_back_that_differs_fails_the_grant(
    held: tuple[str, ...], said: str, taken: list[str]
) -> None:
    """Another grant ran meanwhile. A view it left that this one did not name
    would be read over this command's scope: it is taken away before the refusal."""
    from server.insights.app.sql_access import AccessRefused

    ch = _fake(exists=True, views=held)
    with pytest.raises(AccessRefused, match=f"{said}: .* --views runs") as refused:
        _grant(ch, lambda user, password: "", views=("runs",))
    read = next(i for i, s in enumerate(ch.calls) if "FROM system.grants" in s.sql)
    after = [s.sql for s in ch.calls[read + 1 :]]
    assert after == [f"REVOKE SELECT ON loom.`{view}` FROM `acme_bi`" for view in taken]
    assert ("did not name were taken away" in str(refused.value)) is bool(taken)


def test_a_refused_read_back_says_the_views_are_set_and_what_to_grant() -> None:
    from server.insights.app.sql_access import AccessRefused

    ch = _fake(exists=True, cls=_NoGrantsReadCH)
    refusal = "views are set to runs but could not be read back"
    with pytest.raises(AccessRefused, match=refusal) as refused:
        _grant(ch, lambda user, password: "", views=("runs",))
    assert "run GRANT SELECT ON system.grants TO" in str(refused.value)
    assert _changes(ch, "GRANT") == ["sql_v1_runs"]


class _RefusedCH(RecordingCH):
    """ClickHouse refusing every statement that starts with `refuses`."""

    refuses = "REVOKE"

    async def execute(self, sql: str, *args: Any, **kw: Any) -> None:
        if sql.startswith(self.refuses):
            raise server_error("loom: Not enough privileges.", 497)
        await super().execute(sql, *args, **kw)


def test_a_failed_revoke_leaves_the_scope_rows_unchanged() -> None:
    from server.insights.app.sql_access import AccessRefused

    ch = _fake(exists=True, cls=_RefusedCH)
    with pytest.raises(AccessRefused, match="WITH GRANT OPTION") as refused:
        _grant(ch, lambda user, password: "", views=("runs",))
    # The first view it would lose, and the statement that lets the command take it.
    assert "run GRANT SELECT ON loom.sql_v1_memories TO `" in str(refused.value)
    assert not ch.inserted("sql_access") and not ch.statements("GRANT ", kind="execute")


class _RefusedRunsCH(_RefusedCH):
    refuses = "GRANT SELECT ON loom.`sql_v1_runs`"


def test_a_grant_that_fails_leaves_only_views_and_namespaces_it_named() -> None:
    """A view the user keeps is read over the scope the command named from the
    scope write on, as when the command succeeds. A grant refused after that write
    leaves no view and no namespace the command did not name."""
    from server.insights.app.sql_access import AccessRefused

    before = [{"org": "o", "namespace": "old", "granted": True, "updated_at": NOW}]
    ch = _fake(exists=True, held=before, views=("sql_v1_memories",), cls=_RefusedRunsCH)
    with pytest.raises(AccessRefused, match="sql_v1_runs could not be granted"):
        _grant(ch, lambda user, password: "", views=("memories", "runs"))
    rows = {(r["org"], r["namespace"]): r["granted"] for r in ch.inserted("sql_access")}
    assert rows == {("o", "a"): True, ("o", "old"): False}
    assert _changes(ch, "GRANT") == ["sql_v1_memories"]
    assert set(_changes(ch, "REVOKE")) == set(surface.VIEWS) - {"sql_v1_memories", "sql_v1_runs"}


def test_the_documented_adoption_query_leaves_out_every_run_id_the_server_keeps() -> None:
    """A run id only the server writes is no run an agent began: the query the
    reference page prints must leave each such shape out and keep a caller's id."""
    from server.tasks.domain import session_runs

    page = MIGRATIONS_DIR.parents[1] / "docs" / "reference" / "sql-surface.md"
    blocks = re.findall(r"```sql\n(.*?)```", page.read_text(encoding="utf-8"), re.S)
    (query,) = [block for block in blocks if "countIf(grade = 'pass')" in block]
    patterns = re.findall(r"NOT match\(run_id, '([^']+)'\)", query)

    def counted(run_id: str) -> bool:
        return not any(re.search(pattern, run_id) for pattern in patterns)

    kept_by_the_server = [
        session_runs.session_run_id("o", "subject", "session"),
        session_runs.pass_run_id(1_700_000_000),
        session_runs.request_run_id(1_700_000_000),
    ]
    assert [run_id for run_id in kept_by_the_server if counted(run_id)] == []
    # A caller's id that only resembles a reserved shape is a run an agent began.
    for run_id in ("r1", "cur-17", "curq-x", "mcp-short", "0f8fad5b-d9cb-469f-a165-70867728950e"):
        assert counted(run_id), run_id


def test_a_scope_write_that_fails_after_the_revoke_leaves_fewer_views() -> None:
    ch = _fake(exists=True, cls=_FailingInsertCH)
    with pytest.raises(RuntimeError, match="insert refused"):
        _grant(ch, lambda user, password: "", views=("runs",))
    assert _changes(ch, "REVOKE") == list(surface.EARLIER_VIEWS)
    assert not ch.inserted("sql_access") and not ch.statements("GRANT ", kind="execute")


def test_views_of_answers_each_user_in_the_surfaces_order() -> None:
    from server.insights.store import sql_access as store

    ch = RecordingCH().on(
        "FROM system.grants",
        [
            {"user_name": "lead", "table": "sql_v1_runs"},
            {"user_name": "bi", "table": "sql_v1_runs"},
            {"user_name": "bi", "table": "sql_v1_memories"},
        ],
    )
    held = asyncio.run(store.views_of(["bi", "lead", "bare"], ch=ch))
    assert held == {"bi": ("sql_v1_memories", "sql_v1_runs"), "lead": ("sql_v1_runs",), "bare": ()}
    (read,) = ch.statements("FROM system.grants")
    assert read.params == {
        "users": ["bi", "lead", "bare"],
        "db": "loom",
        "views": list(surface.VIEWS),
    }
    assert "access_type = 'SELECT'" in read.sql and "NOT is_partial_revoke" in read.sql


def test_a_login_that_reads_the_system_tables_drops_the_user() -> None:
    from server.insights.app.sql_access import AccessRefused

    ch = _fake(exists=False)
    with pytest.raises(AccessRefused, match="was dropped: it can read system.processes"):
        _grant(ch, lambda user, password: "it can read system.processes")
    assert not ch.inserted("sql_access")
    assert not ch.statements("GRANT ")
    assert ch.statements("DROP USER IF EXISTS `acme_bi`")


def test_an_unchecked_rotation_leaves_the_users_scope_and_grants() -> None:
    from server.insights.app.sql_access import AccessRefused, LoginUnchecked

    def unchecked(user: str, password: str) -> str:
        raise LoginUnchecked("could not log in as it: timed out")

    ch = _fake(exists=True)
    with pytest.raises(AccessRefused, match="could not be checked; .* --rotate"):
        _grant(ch, unchecked, rotate=True)
    assert ch.statements("ALTER USER `acme_bi`")
    assert not ch.inserted("sql_access") and not ch.statements("DROP USER")


def test_an_unchecked_new_user_is_dropped() -> None:
    from server.insights.app.sql_access import AccessRefused, LoginUnchecked

    def unchecked(user: str, password: str) -> str:
        raise LoginUnchecked("could not log in as it: timed out")

    ch = _fake(exists=False)
    with pytest.raises(AccessRefused, match="was dropped"):
        _grant(ch, unchecked)
    assert ch.statements("DROP USER IF EXISTS `acme_bi`") and not ch.inserted("sql_access")


def test_a_revocation_outranks_rows_a_clock_ahead_wrote() -> None:
    from server.insights.app import sql_access

    ahead = datetime(2099, 1, 1, tzinfo=UTC)
    ch = _fake(
        exists=True, held=[{"org": "o", "namespace": "a", "granted": True, "updated_at": ahead}]
    )
    done = asyncio.run(sql_access.revoke("acme_bi", ch=ch))
    assert done.held == {("o", "a")} and done.dropped
    (row,) = ch.inserted("sql_access")
    assert row["granted"] is False and row["updated_at"] > ahead
    assert ch.statements("DROP USER IF EXISTS `acme_bi`")


def test_a_revocation_takes_the_scope_from_a_name_another_user_holds() -> None:
    from server.insights.app import sql_access

    ch = RecordingCH()
    ch.on(
        "FROM loom.sql_access FINAL",
        [{"org": "o", "namespace": "a", "granted": True, "updated_at": NOW}],
    )
    ch.on("FROM system.users", [{"n": 1}])
    ch.on("FROM system.settings_profile_elements", [{"n": 0}])
    with pytest.raises(sql_access.AccessRefused, match="scope rows are revoked"):
        asyncio.run(sql_access.revoke("acme_bi", ch=ch))
    assert [r["granted"] for r in ch.inserted("sql_access")] == [False]
    assert not ch.statements("DROP USER")


def test_a_failure_after_a_new_password_says_to_rotate() -> None:
    from server.insights.app.sql_access import AccessRefused

    ch = _fake(exists=False, cls=_FailingInsertCH)
    with pytest.raises(
        AccessRefused,
        match="new password but the grant did not finish; "
        "run grant again with --rotate --views memories,runs$",
    ):
        _grant(ch, lambda user, password: "", views=("runs", "memories"))
    assert ch.statements("CREATE USER `acme_bi`") and not ch.statements("GRANT ")


def test_list_names_any_grant_the_code_repo_configuration_now_restricts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse

    from server.cli import sql_access as cli

    rows = [
        {"user_name": "acme_bi", "org": "acme", "namespace": "support", "updated_at": NOW},
        {"user_name": "acme_bi", "org": "acme", "namespace": "repo", "updated_at": NOW},
    ]
    views = {"acme_bi": ("sql_v1_runs",)}
    monkeypatch.setattr(cli, "_connected", lambda work, **_declared: (rows, views))
    monkeypatch.setattr(
        "server.insights.app.sql_access.config_restricted", lambda: {("acme", "repo")}
    )
    assert cli._cmd_list(argparse.Namespace()) == cli.REFUSED
    err = capsys.readouterr().err
    assert "reaches acme/repo" in err and "support" not in err

    monkeypatch.setattr("server.insights.app.sql_access.config_restricted", set)
    assert cli._cmd_list(argparse.Namespace()) == 0


@pytest.mark.parametrize(
    ("views", "column"),
    [
        ({"lead": ("sql_v1_runs",)}, "runs"),
        ({"lead": surface.EARLIER_VIEWS}, "memories,memory_history,conversations,"),
        ({"lead": ()}, ""),
        (None, "views not read"),
    ],
)
def test_list_prints_each_users_views_or_that_they_were_not_read(
    views: dict[str, tuple[str, ...]] | None,
    column: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An empty fourth column says the user holds no view: it is never printed
    for a user whose views ClickHouse would not show."""
    import argparse

    from server.cli import sql_access as cli

    rows = [{"user_name": "lead", "org": "acme", "namespace": "alice-home", "updated_at": NOW}]
    monkeypatch.setattr(cli, "_connected", lambda work, **_declared: (rows, views))
    assert cli._cmd_list(argparse.Namespace()) == 0
    (line,) = capsys.readouterr().out.splitlines()
    cells = line.strip(" ").split("\t")
    assert cells[:2] == ["lead", "acme/alice-home"] and len(cells) == 4
    assert cells[3].startswith(column) and bool(cells[3]) is bool(column)


def test_listed_answers_no_views_only_when_clickhouse_refuses_the_read() -> None:
    from server.insights.app import sql_access

    scope_rows = [{"user_name": "lead", "org": "acme", "namespace": "n", "updated_at": NOW}]
    ch = _fake(exists=True, held=scope_rows, cls=_NoGrantsReadCH)
    assert asyncio.run(sql_access.listed(ch=ch)) == (scope_rows, None)
    ch = _fake(exists=True, held=scope_rows, views=())
    assert asyncio.run(sql_access.listed(ch=ch)) == (scope_rows, {"lead": ()})


def test_grant_prints_the_views_beside_the_namespaces(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse

    from server.cli import sql_access as cli
    from server.insights.app.sql_access import Granted

    def connected(work: Any, **_declared: object) -> Any:
        rows = {("acme", "alice-home"), ("acme", "bob-home")}
        return Granted("lead", True, "pw", rows, ("sql_v1_runs",))

    monkeypatch.setattr(cli, "_connected", connected)
    parser = argparse.ArgumentParser()
    cli.register_sql_access_cli(parser.add_subparsers())
    argv = ["sql-access", "grant", "--user", "lead", "--org", "acme"]
    args = parser.parse_args([*argv, "--namespaces", "alice-home,bob-home", "--views", "runs, "])
    assert cli._views(args) == ("runs",)
    assert cli._views(parser.parse_args(argv)) is None
    assert cli._views(parser.parse_args([*argv, "--views", ""])) == ()
    assert cli._cmd_grant(args) == 0
    out = capsys.readouterr().out
    assert "✓ lead created; it reads acme/alice-home, acme/bob-home through runs" in out


class _Login:
    """clickhouse_connect.get_client as the login check calls it: `fails` auth
    failures first, then a client whose read of system.processes raises `read`
    (or answers when it is None)."""

    def __init__(self, fails: int, read: Exception | None) -> None:
        self.fails, self.read, self.calls = fails, read, 0

    def __call__(self, **kw: Any) -> Any:
        self.calls += 1
        if self.calls <= self.fails:
            raise RuntimeError("Code: 516. DB::Exception: Authentication failed")
        login = self

        class _Client:
            def query(self, sql: str) -> None:
                assert sql == "SELECT count() FROM system.processes"
                if login.read is not None:
                    raise login.read

            def close(self) -> None:
                pass

        return _Client()


def _check(monkeypatch: pytest.MonkeyPatch, login: _Login) -> str:
    import clickhouse_connect

    from server.cli.sql_access import _login_check

    monkeypatch.setattr(clickhouse_connect, "get_client", login)
    monkeypatch.setattr("time.sleep", lambda s: None)
    return _login_check("acme_bi", "pw")


def test_the_login_check_waits_for_a_replica_to_see_the_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    denied = RuntimeError("Code: 497. DB::Exception: Not enough privileges")
    login = _Login(fails=2, read=denied)
    assert _check(monkeypatch, login) == "" and login.calls == 3


def test_a_login_that_never_lands_is_unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.insights.app.sql_access import LoginUnchecked
    from server.insights.store.sql_access import LOGIN_ATTEMPTS

    login = _Login(fails=LOGIN_ATTEMPTS, read=None)
    with pytest.raises(LoginUnchecked, match="could not log in as it"):
        _check(monkeypatch, login)
    assert login.calls == LOGIN_ATTEMPTS


def test_a_login_stops_at_its_deadline_and_bounds_each_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal that comes past LOGIN_WITHIN_S is raised with no other try, and each try's
    requests wait no longer than what is left of it."""
    import time

    import clickhouse_connect

    from server.insights.store.sql_access import LOGIN_WITHIN_S, log_in

    clock = ManualClock()
    timeouts: list[tuple[float, float]] = []

    def refused(**kw: Any) -> Any:
        timeouts.append((kw["connect_timeout"], kw["send_receive_timeout"]))
        clock.advance(20)  # a slow refusal
        raise RuntimeError("Code: 516. DB::Exception: Authentication failed")

    monkeypatch.setattr(clickhouse_connect, "get_client", refused)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    with pytest.raises(RuntimeError, match="Authentication failed"):
        log_in("acme_bi", "pw")
    # The second refusal comes at 41 s, past the 30 s.
    assert LOGIN_WITHIN_S == 30 and timeouts == [(10, 30), (9, 9)] and clock.sleeps == [1]


def test_a_login_that_reads_system_processes_is_unsafe(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "it can read system.processes" in _check(monkeypatch, _Login(fails=0, read=None))


def test_a_read_that_fails_otherwise_is_unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.insights.app.sql_access import LoginUnchecked

    timeout = RuntimeError("Code: 159. DB::Exception: Timeout exceeded")
    with pytest.raises(LoginUnchecked, match="could not read as it"):
        _check(monkeypatch, _Login(fails=0, read=timeout))


_WINDOW = "AND ts >= toStartOfDay(now(), 'UTC') - INTERVAL 31 DAY"
_LEDGER = {"sql_v1_agent_events", "sql_v1_usage_daily"}


@pytest.mark.parametrize("view", surface.VIEWS)
def test_the_ledger_views_read_their_window_and_no_other_view_has_one(view: str) -> None:
    """A caller's filter runs on what a sealed view returns, so the window that
    bounds a ledger read must sit in the view's own WHERE, right after the admit
    clause."""
    flat = " ".join(_views()[view].split())
    admits = list(_ADMIT.finditer(flat))
    assert admits, view
    after = flat[admits[-1].end() :].lstrip()
    if view in _LEDGER:
        assert len(admits) == 3, "both physical branches and the outer scope stay bounded"
        assert all(flat[a.end() :].lstrip().startswith(_WINDOW) for a in admits), view
        rest = after[len(_WINDOW) :].strip()
        if view == "sql_v1_usage_daily":
            assert rest == ") GROUP BY day, org, namespace, agent, operation, kind", (view, rest)
        else:
            assert rest == "", (view, rest)
    else:
        assert "INTERVAL" not in flat, view


def test_the_daily_usage_columns_are_the_documented_ones() -> None:
    """A v1 view only gains columns: nothing may slip into the contract."""
    columns = re.findall(r"^\s+`(\w+)`", ddl("sql_v1_usage_daily"), re.M)
    assert columns == [
        "day",
        "org",
        "namespace",
        "agent",
        "operation",
        "kind",
        "ops",
        "errors",
        "input_tokens",
        "output_tokens",
        "embedding_tokens",
        "llm_calls",
        "upstream_cost_usd",
        "bytes_written",
        "latency_sum_ms",
        "latency_p50_ms",
        "latency_p95_ms",
    ]


def test_the_cli_prints_why_a_login_check_could_not_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The app's refusal names no caught error; the operator who ran the command reads
    the cause on the next line."""
    import argparse

    from server.cli import sql_access as cli
    from server.insights.app.sql_access import AccessRefused, LoginUnchecked

    def refused(work: Any, **_declared: object) -> Any:
        cause = LoginUnchecked("could not log in as it: Code: 516. Authentication failed")
        raise AccessRefused("acme_bi was dropped: its login could not be checked") from cause

    monkeypatch.setattr(cli, "_connected", refused)
    args = argparse.Namespace(
        user="acme_bi", org="o", namespaces="a", all=False, rotate=False, views=None
    )
    assert cli._cmd_grant(args) == cli.REFUSED
    err = capsys.readouterr().err
    assert "its login could not be checked" in err
    assert "could not log in as it: Code: 516" in err
