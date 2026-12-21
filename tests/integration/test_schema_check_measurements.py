"""What a schema check reads on a live source, measured against the account's own
select: what `system.columns` shows by grant, how each way of granting reads, and how
a view's computed column types read under the type-family comparison. The source is
the test's ClickHouse; each account is read-only and registered as a source for schema
checks only, and each check is attached to a shared memory of its own and run once
through the handlers in the pytest process: one for each account and grant case, and
one for each of the two views.

`MEASURED` holds what the fixtures returned on the build it names, and
`docs/architecture/schema-checks.md` states the same under "Measured". A build that
reads a case differently fails here: measure again, and change the constant and the
page together."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from server.knowledge.api.models_schema_checks import SchemaCheckResult, SchemaCheckRunInput
from tests.integration._schema_checks import MeasuredSource
from tests.integration.test_schema_checks import _Team
from tests.unit.principals import acting_as, principal

pytestmark = [
    pytest.mark.slow,
    pytest.mark.oldest_clickhouse,
    pytest.mark.lite_differs(
        "signs in as another ClickHouse account; chDB runs every statement as one user"
    ),
]

PAGE = Path(__file__).resolve().parents[2] / "docs" / "architecture" / "schema-checks.md"

# Fixture 1: the grants of each account on `t (a UInt64, b String, c DateTime)`.
BY_GRANT = {
    "no_grant": (),
    "select_table": ("GRANT SELECT ON {db}.t TO {account}",),
    "select_column": ("GRANT SELECT(a) ON {db}.t TO {account}",),
    "show_columns": ("GRANT SHOW COLUMNS ON {db}.t TO {account}",),
}
# What the check of each of those accounts declares of `t`, column to type.
BY_GRANT_DECLARED = {"a": "UInt", "b": "String"}

# Fixture 2: the grants of each case on `t (a UInt64, b String)` and on the view
# `v AS SELECT a, b FROM t`.
_ROLE = ("CREATE ROLE {role}", "GRANT SELECT ON {db}.t TO {role}", "GRANT {role} TO {account}")
GRANT_CASES = {
    "direct": ("GRANT SELECT ON {db}.t TO {account}",),
    "default_role": _ROLE,
    "non_default_role": _ROLE,
    "database_wide": ("GRANT SELECT ON {db}.* TO {account}",),
    "columns_cover": ("GRANT SELECT(a, b) ON {db}.t TO {account}",),
    "columns_short": ("GRANT SELECT(a) ON {db}.t TO {account}",),
    "table_revoked": (
        "GRANT SELECT ON {db}.* TO {account}",
        "REVOKE SELECT ON {db}.t FROM {account}",
    ),
    "column_revoked": (
        "GRANT SELECT ON {db}.t TO {account}",
        "REVOKE SELECT(b) ON {db}.t FROM {account}",
    ),
    "view_without_base": ("GRANT SELECT ON {db}.v TO {account}",),
    "view_with_base": (
        "GRANT SELECT ON {db}.v TO {account}",
        "GRANT SELECT ON {db}.t TO {account}",
    ),
}
# Run after the account registered: a registration refuses an account that holds a
# role outside its default roles.
AFTER_REGISTRATION = {"non_default_role": ("ALTER USER {account} DEFAULT ROLE NONE",)}

# Fixture 3: each computed column of the two views over
# `src (n UInt32, i Int32, f Float32, d Decimal(18, 2), s String, ts DateTime, flag UInt8)`
# as (view, column, expression, the declared type a maintainer reads from the expression).
VIEW_COLUMNS = (
    ("totals", "sum_n", "sum(n)", "UInt"),
    ("totals", "sum_i", "sum(i)", "Int"),
    ("totals", "sum_f", "sum(f)", "Float"),
    ("totals", "sum_d", "sum(d)", "Decimal(38, 2)"),
    ("totals", "count_all", "count()", "UInt"),
    ("totals", "count_flagged", "countIf(flag = 1)", "UInt"),
    ("totals", "uniq_s", "uniqExact(s)", "UInt"),
    ("totals", "avg_n", "avg(n)", "Float"),
    ("each_row", "n_plus", "n + 1", "UInt"),
    ("each_row", "n_minus", "n - 1", "Int"),
    ("each_row", "n_times", "n * 2", "UInt"),
    ("each_row", "n_divided", "n / 2", "Float"),
    ("each_row", "n_int_div", "intDiv(n, 2)", "UInt"),
    ("each_row", "if_string", "if(flag = 1, s, '')", "String"),
    ("each_row", "if_number", "if(flag = 1, n, 0)", "UInt"),
    ("each_row", "multi_if", "multiIf(n > 10, 'high', n > 1, 'mid', 'low')", "String"),
    ("each_row", "if_null", "if(flag = 1, n, NULL)", "UInt"),
    ("each_row", "to_date", "toDate(ts)", "DateTime"),
    ("each_row", "start_of_hour", "toStartOfHour(ts)", "DateTime"),
    ("each_row", "yyyymm", "toYYYYMM(ts)", "UInt"),
    ("each_row", "date_diff", "dateDiff('day', ts, now())", "Int"),
)

# ClickHouse's default from 26.12; multiIf over string constants then reads LowCardinality(String).
LOW_CARDINALITY_IFS = "optimize_if_transform_const_strings_to_lowcardinality"

_REFUSED = {"a": "not_granted", "b": "not_granted"}


def _case(
    outcome: str, reason: str | None, can_select: bool, wrong: str | None = None
) -> dict[str, Any]:
    return {"outcome": outcome, "reason": reason, "can_select": can_select, "wrong": wrong}


MEASURED: dict[str, Any] = {
    # `SELECT version()` of the source the fixtures ran on, one node.
    "build": "26.11.14.9",
    "by_grant": {
        "accounts": {
            "no_grant": {
                "table_shown": False,
                "columns_shown": [],
                "check_grant_a": "0",
                "check_grant_a_b": "0",
                "outcome": "unable",
                "reason": "access_refused",
                "findings": _REFUSED,
            },
            "select_table": {
                "table_shown": True,
                "columns_shown": ["a", "b", "c"],
                "check_grant_a": "1",
                "check_grant_a_b": "1",
                "outcome": "passed",
                "reason": None,
                "findings": {},
            },
            "select_column": {
                "table_shown": True,
                "columns_shown": ["a"],
                "check_grant_a": "1",
                "check_grant_a_b": "0",
                "outcome": "unable",
                "reason": "access_refused",
                "findings": _REFUSED,
            },
            "show_columns": {
                "table_shown": True,
                "columns_shown": ["a", "b", "c"],
                "check_grant_a": "0",
                "check_grant_a_b": "0",
                "outcome": "unable",
                "reason": "access_refused",
                "findings": _REFUSED,
            },
        },
        "hidden_read_as_drift": 0,
    },
    "grant_cases": {
        "cases": {
            "direct": _case("passed", None, True),
            "default_role": _case("passed", None, True),
            "non_default_role": _case("unable", "access_refused", False),
            "database_wide": _case("passed", None, True),
            "columns_cover": _case("passed", None, True),
            "columns_short": _case("unable", "access_refused", False),
            "table_revoked": _case("unable", "access_refused", False),
            "column_revoked": _case("unable", "access_refused", False),
            "view_without_base": _case("passed", None, False, "passed"),
            "view_with_base": _case("passed", None, True),
        },
        "wrong": {"access_refused": 0, "drift": 0, "passed": 1},
    },
    "view_columns": {
        "columns": {
            column: {"live_type": live_type, "finding": None}
            for column, live_type in {
                "sum_n": "UInt64",
                "sum_i": "Int64",
                "sum_f": "Float64",
                "sum_d": "Decimal(38, 2)",
                "count_all": "UInt64",
                "count_flagged": "UInt64",
                "uniq_s": "UInt64",
                "avg_n": "Float64",
                "n_plus": "UInt64",
                "n_minus": "Int64",
                "n_times": "UInt64",
                "n_divided": "Float64",
                "n_int_div": "UInt32",
                "if_string": "String",
                "if_number": "UInt32",
                "multi_if": "String",
                "if_null": "Nullable(UInt32)",
                "to_date": "Date",
                "start_of_hour": "DateTime",
                "yyyymm": "UInt32",
                "date_diff": "Int64",
            }.items()
        },
        "wrong_drift": 0,
    },
}


class _Measurement:
    """A team and the source it measures. `register` adds a case's account as a source
    for schema checks only; `check` attaches a check to the case's own shared memory
    and runs it once."""

    def __init__(self, team: _Team, source: MeasuredSource) -> None:
        self.team, self.source = team, source
        self.admin = principal("admin", org=team.org, namespaces=(team.ns,), subject="lead")
        self.runner = principal("writer", org=team.org, namespaces=(team.ns,), subject="runner")

    async def register(self, case: str) -> None:
        from server.knowledge.api.models_query_history import QueryHistoryAddInput
        from server.knowledge.app.query_history_sources import handle_add

        with acting_as(self.admin):
            await handle_add(
                QueryHistoryAddInput(**self.team.base, **self.source.registration(case))
            )

    async def check(
        self, case: str, table: str, declared: dict[str, str], *, source: str | None = None
    ) -> SchemaCheckResult:
        """The result of one run of a check that declares `declared` (column to type)
        of `table`, on the registration `source` or the case's own."""
        from server.knowledge.app.schema_checks import handle_schema_checks_run

        target = self.team.target(f"recipes/{case}")
        sha = await asyncio.to_thread(self.team.remember, target["target_key"])
        objects = [
            {"database": self.source.database, "table": table, "column": column, "type": type_}
            for column, type_ in declared.items()
        ]
        await asyncio.to_thread(
            self.team.call,
            "knowledge.schema_checks.set",
            **target,
            source=source or case,
            objects=objects,
            if_match_sha256=sha,
        )
        with acting_as(self.runner):
            out = await handle_schema_checks_run(SchemaCheckRunInput(**self.team.base, **target))
        return out.result


@pytest_asyncio.fixture
async def measurement(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Measurement]:
    """The source's database and the team; a test adds the tables, views and accounts
    of its cases. The database, the roles and the accounts are dropped by name."""
    from server.core.ch import get_client
    from server.settings import settings

    monkeypatch.setattr(settings, "tracker_self_service_allow_private_hosts", True)
    store = get_client()
    await store.connect()
    source = MeasuredSource(ch_client)
    try:
        team = await asyncio.to_thread(
            _Team, control_plane_url, mint_test_token, ch_client, "checks-measured"
        )
        yield _Measurement(team, source)
    finally:
        source.drop()
        await store.disconnect()


def _wrong(result: SchemaCheckResult, can_select: bool) -> str | None:
    """Which wrong kind a result is against the account's own select, for a
    declaration whose every object exists with its declared type."""
    if result.outcome == "drift":
        return "drift"
    if result.outcome == "unable" and result.reason == "access_refused" and can_select:
        return "access_refused"
    if result.outcome == "passed" and not can_select:
        return "passed"
    return None


@pytest.mark.asyncio
async def test_what_system_columns_shows_by_grant(measurement: _Measurement) -> None:
    """Fails when an account's visible tables or columns, a `CHECK GRANT` answer, an
    outcome or the count of columns hidden by grant and read as drift differs from
    `MEASURED`."""
    source = measurement.source
    source.table("t", "a UInt64, b String, c DateTime")
    declared = BY_GRANT_DECLARED
    accounts: dict[str, dict[str, Any]] = {}
    hidden_read_as_drift = 0
    for case, grants in BY_GRANT.items():
        source.account(case, *grants)
        await measurement.register(case)
        shown = sorted(
            str(name)
            for (name,) in source.ask(
                case, "SELECT name FROM system.columns WHERE database = '{db}' AND table = 't'"
            )
        )
        result = await measurement.check(case, "t", declared)
        findings = {f.column: f.finding for f in result.findings}
        accounts[case] = {
            "table_shown": bool(
                source.ask(
                    case, "SELECT 1 FROM system.tables WHERE database = '{db}' AND name = 't'"
                )
            ),
            "columns_shown": shown,
            "check_grant_a": str(source.ask(case, "CHECK GRANT SELECT(a) ON {db}.t")[0][0]),
            "check_grant_a_b": str(source.ask(case, "CHECK GRANT SELECT(a, b) ON {db}.t")[0][0]),
            "outcome": result.outcome,
            "reason": result.reason,
            "findings": findings,
        }
        hidden_read_as_drift += sum(
            column not in shown and findings.get(column) in ("column_missing", "table_missing")
            for column in declared
        )
    observed = {"accounts": accounts, "hidden_read_as_drift": hidden_read_as_drift}
    assert observed == MEASURED["by_grant"]


@pytest.mark.asyncio
async def test_grant_cases_and_their_outcomes(measurement: _Measurement) -> None:
    """Fails when a case's outcome, reason or own select, or the count of wrong
    `access_refused`, wrong `drift` or wrong `passed` results, differs from
    `MEASURED`."""
    source = measurement.source
    source.table("t", "a UInt64, b String")
    source.view("v", f"SELECT a, b FROM {source.database}.t")
    declared = {"a": "UInt", "b": "String"}
    cases: dict[str, dict[str, Any]] = {}
    for case, grants in GRANT_CASES.items():
        table = "v" if case.startswith("view_") else "t"
        source.account(case, *grants)
        await measurement.register(case)
        source.alter(case, *AFTER_REGISTRATION.get(case, ()))
        result = await measurement.check(case, table, declared)
        can_select = source.can_select(case, table, list(declared))
        cases[case] = {
            "outcome": result.outcome,
            "reason": result.reason,
            "can_select": can_select,
            "wrong": _wrong(result, can_select),
        }
    counted = Counter(c["wrong"] for c in cases.values())
    observed = {
        "cases": cases,
        "wrong": {kind: counted[kind] for kind in ("access_refused", "drift", "passed")},
    }
    assert observed == MEASURED["grant_cases"]


@pytest.mark.asyncio
async def test_view_column_types_under_the_family_comparison(
    measurement: _Measurement, ch_client: Any
) -> None:
    """Fails when a computed column's live type or finding, or the count of columns
    that read `type_changed`, differs from `MEASURED`."""
    source = measurement.source
    source.table(
        "src", "n UInt32, i Int32, f Float32, d Decimal(18, 2), s String, ts DateTime, flag UInt8"
    )
    views = sorted({view for view, *_ in VIEW_COLUMNS})
    for view in views:
        select = ", ".join(
            f"{expr} AS {column}" for v, column, expr, _ in VIEW_COLUMNS if v == view
        )
        source.view(view, f"SELECT {select} FROM {source.database}.src")
    source.account(
        "views",
        "GRANT SELECT ON {db}.src TO {account}",
        *(f"GRANT SELECT ON {{db}}.{view} TO {{account}}" for view in views),
    )
    await measurement.register("views")
    findings: dict[str, str] = {}
    for view in views:
        declared = {column: type_ for v, column, _, type_ in VIEW_COLUMNS if v == view}
        result = await measurement.check(view, view, declared, source="views")
        # A run whose read of the source failed is `unable` with no finding: it measures no column.
        assert result.outcome != "unable", result.reason
        assert source.can_select("views", view, list(declared))
        findings |= {f.column: f.finding for f in result.findings}
    live = dict(
        ch_client.query(
            "SELECT name, type FROM system.columns "
            "WHERE database = {db:String} AND table IN {views:Array(String)}",
            parameters={"db": source.database, "views": views},
        ).result_rows
    )
    columns = {
        column: {"live_type": live[column], "finding": findings.get(column)}
        for _, column, _, _ in VIEW_COLUMNS
    }
    observed = {
        "columns": columns,
        "wrong_drift": sum(c["finding"] == "type_changed" for c in columns.values()),
    }
    measured = MEASURED["view_columns"]
    if ch_client.query(
        "SELECT 1 FROM system.settings WHERE name = {name:String} AND value = '1'",
        parameters={"name": LOW_CARDINALITY_IFS},
    ).result_rows:
        multi_if = {"live_type": "LowCardinality(String)", "finding": None}
        measured = {**measured, "columns": {**measured["columns"], "multi_if": multi_if}}
    assert observed == measured


def _tables(section: str) -> list[dict[str, list[str]]]:
    """Each table of `section` in page order, as its body rows keyed by the first
    cell, a case's name without its backticks."""
    tables: list[dict[str, list[str]]] = []
    for block in re.findall(r"(?:^\|.*\n)+", section, flags=re.MULTILINE):
        rows = [
            [cell.strip() for cell in line.strip("|").split("|")] for line in block.splitlines()
        ]
        tables.append({re.sub(r"^`([^`]*)`$", r"\1", row[0]): row[1:] for row in rows[2:]})
    return tables


def _outcome(case: dict[str, Any]) -> str:
    reason = f", `{case['reason']}`" if case["reason"] else ""
    return f"`{case['outcome']}`{reason}"


def test_the_page_states_what_was_measured() -> None:
    """Fails when the page's "Measured" section does not name every case of
    `MEASURED` with what the constant holds for it, or states a count the constant
    does not hold."""
    text = PAGE.read_text(encoding="utf-8")
    section = text.split("\n## Measured\n", 1)[1].split("\n## ", 1)[0]
    assert f"ClickHouse {MEASURED['build']}" in section
    by_grant, grant_cases, view_columns, counts = _tables(section)

    yes_no = {True: "yes", False: "no"}
    granted = {"1": "granted", "0": "refused"}
    assert by_grant == {
        case: [
            yes_no[seen["table_shown"]],
            ", ".join(f"`{c}`" for c in seen["columns_shown"]) or "none",
            granted[seen["check_grant_a"]],
            granted[seen["check_grant_a_b"]],
            _outcome(seen),
        ]
        for case, seen in MEASURED["by_grant"]["accounts"].items()
    }
    select = {True: "succeeds", False: "access denied"}
    assert {case: row[1:] for case, row in grant_cases.items()} == {
        case: [
            _outcome(seen),
            select[seen["can_select"]],
            f"wrong `{seen['wrong']}`" if seen["wrong"] else "no",
        ]
        for case, seen in MEASURED["grant_cases"]["cases"].items()
    }
    computed = MEASURED["view_columns"]["columns"]
    assert view_columns == {
        column: [
            f"`{expression}`",
            f"`{declared}`",
            f"`{computed[column]['live_type']}`",
            f"`{computed[column]['finding']}`" if computed[column]["finding"] else "as declared",
        ]
        for _, column, expression, declared in VIEW_COLUMNS
    }
    wrong = MEASURED["grant_cases"]["wrong"]
    declared_by_grant = len(BY_GRANT_DECLARED) * len(MEASURED["by_grant"]["accounts"])
    of_cases = f"of {len(MEASURED['grant_cases']['cases'])}"
    assert counts == {
        "Declared columns hidden by grant and read as drift": [
            f"{MEASURED['by_grant']['hidden_read_as_drift']} of {declared_by_grant}"
        ],
        "Grant cases that read a wrong `access_refused`": [f"{wrong['access_refused']} {of_cases}"],
        "Grant cases that read a wrong `drift`": [f"{wrong['drift']} {of_cases}"],
        "Grant cases that read a wrong `passed`": [f"{wrong['passed']} {of_cases}"],
        "Computed columns that read a wrong `drift`": [
            f"{MEASURED['view_columns']['wrong_drift']} of {len(computed)}"
        ],
    }
