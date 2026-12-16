"""`insights.sql_access`: the SQL users whose scope rows cover one namespace,
each once with its views; views ClickHouse would not show are null and said so,
never an empty list; any other failed read fails the call."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.schema.preflight import ACCESS_DENIED
from server.insights.api.models_sql_access import InsightsSqlAccessInput, InsightsSqlAccessOutput
from server.insights.app import sql_access
from server.insights.domain import sql_surface as surface
from server.insights.store import sql_access as store
from tests.unit.ch_fake import RecordingCH, server_error
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

AT = datetime(2026, 1, 2, tzinfo=UTC)
ORG, NS = "acme", "alice-home"
CLASSIFICATION, SCOPE, GRANTS = (
    "FROM loom.namespaces FINAL",
    "FROM loom.sql_access FINAL",
    "FROM system.grants",
)


def _covering(*users: str, scope: str = "namespace") -> list[dict[str, Any]]:
    return [{"user_name": user, "scope": scope, "at": AT} for user in users]


def _held(**views: tuple[str, ...]) -> list[dict[str, Any]]:
    """What `system.grants` answers: one row for each view a user holds."""
    return [
        {"user_name": user, "table": f"sql_v1_{view}"}
        for user, held in views.items()
        for view in held
    ]


def _fake(
    monkeypatch: pytest.MonkeyPatch,
    covering: list[dict[str, Any]],
    held: list[dict[str, Any]],
    restricted: tuple[tuple[str, str], ...] = (),
    *,
    failing: tuple[str, Exception] | None = None,
) -> RecordingCH:
    """The three reads' answers; the read whose text holds `failing[0]` raises instead."""
    ch = RecordingCH()
    if failing:
        read, error = failing

        def refuse(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            raise error

        ch.on(read, refuse)
    ch.on(CLASSIFICATION, [{"org": org, "namespace": ns} for org, ns in restricted])
    ch.on(SCOPE, covering)
    ch.on(GRANTS, held)
    return ch.install(monkeypatch)


def _call() -> InsightsSqlAccessOutput:
    asked = InsightsSqlAccessInput(org=ORG, namespace=NS)
    return asyncio.run(sql_access.handle_insights_sql_access(asked))


@pytest.fixture(autouse=True)
def _no_code_repos(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.insights.app.sql_access.config_entries", list)


def test_one_grant_is_listed_with_its_user_views_and_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _fake(monkeypatch, _covering("lead"), _held(lead=("runs",)))
    answer = _call()
    assert answer.model_dump() == {
        "grants": [{"user": "lead", "views": ["runs"], "scope": "namespace", "updated_at": AT}],
        "total": 1,
        "truncated": False,
        "views_unread": False,
        "restricted": False,
        "restricted_in_configuration_only": False,
        "statement": "1 SQL user is granted this namespace and reads it through runs.",
    }
    # Three reads, in order: the classification, the scope rows, the listed users' views.
    assert [next(r for r in (CLASSIFICATION, SCOPE, GRANTS) if r in s.sql) for s in ch.calls] == [
        CLASSIFICATION,
        SCOPE,
        GRANTS,
    ]
    (scope,) = ch.statements(SCOPE)
    assert scope.params == {"org": ORG, "ns": NS, "n": surface.LISTED_USERS + 1}
    (grants,) = ch.statements(GRANTS)
    assert grants.params["users"] == ["lead"]


def test_unreadable_grants_answer_null_views_never_an_empty_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refusal = server_error("Not enough privileges", ACCESS_DENIED)
    _fake(monkeypatch, _covering("lead", "ops"), [], failing=(GRANTS, refusal))
    answer = _call()
    assert answer.views_unread is True
    assert [(g.user, g.views) for g in answer.grants] == [("lead", None), ("ops", None)]
    assert answer.total == 2
    assert answer.statement == (
        "2 SQL users are granted this namespace; their views could not be read."
    )


@pytest.mark.parametrize("read", [CLASSIFICATION, SCOPE, GRANTS])
def test_any_other_failure_of_a_read_fails_the_call(
    monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    failure = server_error("Memory limit exceeded", 241)
    _fake(monkeypatch, _covering("lead"), _held(lead=("runs",)), failing=(read, failure))
    with pytest.raises(Exception, match="Memory limit exceeded"):
        _call()


def test_a_restricted_namespace_answers_no_grants_and_reads_no_scope_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _fake(monkeypatch, _covering("lead"), _held(lead=("runs",)), restricted=((ORG, NS),))
    answer = _call()
    assert answer.restricted is True and answer.grants == [] and answer.total == 0
    assert answer.statement == surface.access_statement(restricted=True)
    assert not ch.statements(SCOPE) and not ch.statements(GRANTS)


def test_a_namespace_restricted_in_configuration_only_lists_its_grants_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sql_access, "config_restricted", lambda: {(ORG, NS)})
    _fake(monkeypatch, _covering("lead"), _held(lead=("memories", "runs")))
    answer = _call()
    assert answer.restricted is False and answer.restricted_in_configuration_only is True
    assert [(g.user, g.views) for g in answer.grants] == [("lead", ["memories", "runs"])]
    assert answer.statement == (
        "1 SQL user is granted this namespace and reads it through memories, runs. "
        "The server's repository configuration restricts this namespace, "
        "and the SQL views still serve it."
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_user_with_two_covering_rows_is_listed_once_with_the_widest_scope() -> None:
    def row(user: str, org: str, ns: str, granted: int, second: int) -> str:
        at = f"2026-01-02 00:00:{second:02d}.000"
        return f"('{user}', '{org}', '{ns}', {granted}, '{at}')"

    rows = [
        row("lead", ORG, NS, 1, 1),
        row("lead", ORG, "*", 1, 2),
        row("ops", ORG, "*", 1, 1),
        row("ops", "*", "*", 1, 3),
        row("one", ORG, NS, 1, 4),
        # The views admit a row whose org is `*` whatever namespace it names.
        row("stray", "*", "bob-home", 1, 5),
        # A revoked row covers nothing, whatever it named.
        row("gone", ORG, NS, 1, 1),
        row("gone", ORG, NS, 0, 2),
        # Rows of other namespaces and other organisations are never read back.
        row("elsewhere", ORG, "bob-home", 1, 1),
        row("elsewhere", "zeta", NS, 1, 1),
        row("elsewhere", "zeta", "*", 1, 1),
    ]
    ch = LocalCH(ddl("sql_access"), "INSERT INTO loom.sql_access VALUES " + ", ".join(rows))
    listed = asyncio.run(store.covering(ORG, NS, ch=ch))
    assert [(r["user_name"], r["scope"], r["at"]) for r in listed] == [
        ("lead", "organization", "2026-01-02 00:00:02.000"),
        ("one", "namespace", "2026-01-02 00:00:04.000"),
        ("ops", "deployment", "2026-01-02 00:00:03.000"),
        ("stray", "deployment", "2026-01-02 00:00:05.000"),
    ]


def test_a_user_with_a_scope_row_and_no_view_is_listed_with_no_views(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake(monkeypatch, _covering("lead", "idle"), _held(lead=("runs",)))
    answer = _call()
    assert [(g.user, g.views) for g in answer.grants] == [("lead", ["runs"]), ("idle", [])]
    assert answer.views_unread is False

    _fake(monkeypatch, _covering("idle"), [])
    assert _call().statement == (
        "1 SQL user is granted this namespace and holds no view, so it reads nothing."
    )


def test_a_namespace_with_no_grant_reads_no_views(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _fake(monkeypatch, [], [])
    answer = _call()
    assert answer.grants == [] and answer.total == 0 and answer.views_unread is False
    assert answer.statement == "No SQL user is granted this namespace."
    assert not ch.statements(GRANTS)


def test_the_list_stops_at_the_cap_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    users = [f"u{n:04d}" for n in range(surface.LISTED_USERS + 1)]
    ch = _fake(monkeypatch, _covering(*users), _held(u0000=("runs",)))
    answer = _call()
    assert answer.truncated is True and answer.total == surface.LISTED_USERS
    assert [g.user for g in answer.grants] == users[:-1]
    # The user past the cap is not asked about either.
    assert ch.statements(GRANTS)[0].params["users"] == users[:-1]
    assert answer.statement.endswith(" The list stops at 500 SQL users; more are granted.")


def test_a_caller_who_does_not_administer_the_namespace_sees_no_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def member(org: str, namespace: str, role: Any, *, hides_answer: bool) -> bool:
        assert (org, namespace, role.name, hides_answer) == (ORG, NS, "ADMIN", False)
        return False

    monkeypatch.setattr("server.auth.authz.row_in_scope", member)
    _fake(monkeypatch, _covering("lead"), _held(lead=("runs",)))
    answer = _call()
    assert [(g.user, g.views, g.scope) for g in answer.grants] == [(None, ["runs"], "namespace")]
    assert "lead" not in answer.model_dump_json()


def test_the_statement_says_each_state() -> None:
    say = surface.access_statement
    granted = "granted this namespace"
    assert say(restricted=True, users=3, views=("sql_v1_runs",), truncated=True) == (
        "This namespace is restricted: the SQL views leave it out, so no SQL user reads it."
    )
    assert say() == "No SQL user is granted this namespace."
    assert say(users=1, views=("sql_v1_runs",)) == (
        f"1 SQL user is {granted} and reads it through runs."
    )
    assert say(users=3, views=("sql_v1_memories", "sql_v1_runs")) == (
        f"3 SQL users are {granted} and read it through memories, runs."
    )
    assert say(users=1) == f"1 SQL user is {granted} and holds no view, so it reads nothing."
    assert say(users=2) == f"2 SQL users are {granted} and hold no view, so they read nothing."
    assert say(users=1, views=None) == f"1 SQL user is {granted}; its views could not be read."
    assert say(users=2, views=None) == (
        f"2 SQL users are {granted}; their views could not be read."
    )
    stops = " The list stops at 500 SQL users; more are granted."
    configured = (
        " The server's repository configuration restricts this namespace, "
        "and the SQL views still serve it."
    )
    assert say(users=500, views=("sql_v1_runs",), truncated=True, config_only=True) == (
        f"500 SQL users are {granted} and read it through runs.{stops}{configured}"
    )
    assert say(config_only=True) == f"No SQL user is granted this namespace.{configured}"
    assert say(users=500, views=None, truncated=True) == (
        f"500 SQL users are {granted}; their views could not be read.{stops}"
    )
