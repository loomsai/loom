"""Each table's predicate for one tracker namespace: the repositories bound for the item
tables, the declared containers and values for the restricted ones, a table the audience
does not reach refused by name, and every value bound as a parameter, never written into
the text."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from server.settings import settings
from server.tracker.domain.columns import INSTANCES
from server.tracker.domain.namespaces import TrackerNamespace
from server.tracker.domain.scope import (
    AUDIENCE_MAX,
    CONTAINER_TABLES,
    RESTRICTED_ONLY,
    Audience,
    Reach,
    bugs_scope,
    reach,
    scope_digest,
    scope_sql,
)

C = "splitByChar('#', source_id)[1]"


def _ns(
    repos: tuple[str, ...] = ("acme/widgets",),
    *,
    restricted: bool = True,
    containers: tuple[str, ...] = (),
    values: tuple[str, ...] = (),
) -> TrackerNamespace:
    return TrackerNamespace(
        org="acme",
        namespace="tracker-widgets",
        repos=repos,
        restricted=restricted,
        audience_declared=bool(containers or values),
        aud_containers=containers,
        aud_values=values,
    )


@pytest.fixture(autouse=True)
def _incident_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings, "tracker_restricted_repos_json", json.dumps({"incident": "acme/incidents"})
    )


def test_a_standard_namespace_reads_the_public_items_of_its_repositories_only() -> None:
    std = _ns(restricted=False)
    for table in ("github_issues", "github_prs"):
        clause = scope_sql(std, table)
        assert clause.sql == f"is_private = 0 AND {C} IN {{scope_repos:Array(String)}}"
        assert clause.params == {"scope_repos": ["acme/widgets"]} and clause.admits
    for table in sorted(RESTRICTED_ONLY):
        clause = scope_sql(std, table, audience_column=True)
        assert not clause.admits and clause.lacking == (f"audience:{table}",)


def test_a_restricted_namespace_reads_private_items_only_in_its_declared_containers() -> None:
    clause = scope_sql(_ns(containers=("acme/widgets",)), "github_issues", alias="i")
    assert clause.sql == (
        "splitByChar('#', i.source_id)[1] IN {scope_repos:Array(String)}"
        " AND (i.is_private = 0 OR splitByChar('#', i.source_id)[1] IN"
        " {scope_containers:Array(String)})"
    )
    assert clause.params == {"scope_repos": ["acme/widgets"], "scope_containers": ["acme/widgets"]}


@pytest.mark.parametrize("table", sorted(CONTAINER_TABLES))
def test_a_container_table_reads_declared_containers_and_values_where_the_column_is_real(
    table: str,
) -> None:
    ns = _ns(containers=("acme/cases",), values=("billing",))
    assert scope_sql(ns, table).sql == f"({C} IN {{scope_containers:Array(String)}})"
    both = scope_sql(ns, table, audience_column=True)
    assert both.sql == (
        f"({C} IN {{scope_containers:Array(String)}} OR audience IN {{scope_values:Array(String)}})"
    )
    assert both.params == {"scope_containers": ["acme/cases"], "scope_values": ["billing"]}
    # values alone, on a table without the column, reach nothing: refused, not empty
    refused = scope_sql(_ns(values=("billing",)), table)
    assert not refused.admits and refused.lacking == (f"audience:{table}",) and refused.sql == ""


def test_the_lifecycle_table_is_read_whole_through_the_incident_repository() -> None:
    assert scope_sql(_ns(containers=("acme/incidents",)), "slack_incidents").sql == "1"
    by_value = scope_sql(_ns(values=("billing",)), "slack_incidents", audience_column=True)
    assert by_value.sql == "audience IN {scope_values:Array(String)}"
    assert not scope_sql(_ns(containers=("acme/widgets",)), "slack_incidents").admits


def test_the_instances_table_is_read_only_by_audience_values() -> None:
    ns = _ns(containers=("acme/incidents",), values=("billing",))
    assert scope_sql(ns, INSTANCES, audience_column=True).params == {"scope_values": ["billing"]}
    assert not scope_sql(ns, INSTANCES).admits


def test_no_repository_container_or_value_is_ever_part_of_the_text() -> None:
    ns = _ns(("acme/zz-repo",), containers=("zz-sentinel/c1",), values=("zz-sentinel-v",))
    for table in ("github_issues", *sorted(RESTRICTED_ONLY)):
        clause = scope_sql(ns, table, audience_column=True)
        assert "zz-" not in clause.sql
    assert "zz-" not in bugs_scope(ns, audience_column=True).sql


def test_the_reach_says_what_admits_each_table_and_the_clause_follows_it() -> None:
    containers, values = ("acme/incidents",), ("billing",)
    cases = [
        ("support_cases", containers, values, False, Reach(containers=True)),
        ("support_cases", containers, values, True, Reach(containers=True, values=True)),
        ("support_cases", (), values, True, Reach(values=True)),
        ("support_cases", (), values, False, Reach()),
        ("slack_incidents", containers, values, False, Reach(whole=True)),
        ("slack_incidents", ("acme/widgets",), values, True, Reach(values=True)),
        (INSTANCES, containers, values, False, Reach()),
        (INSTANCES, containers, values, True, Reach(values=True)),
    ]
    for table, cs, vs, column, expected in cases:
        assert reach(table, cs, vs, audience_column=column) == expected, (table, cs, column)
        clause = scope_sql(_ns(containers=cs, values=vs), table, audience_column=column)
        assert clause.admits == expected.covered, (table, cs, column)


def test_the_bug_view_reads_each_class_as_its_own_table_does() -> None:
    std = bugs_scope(_ns(restricted=False))
    assert std.sql == f"source = 'github_issue' AND {C} IN {{scope_repos:Array(String)}}"
    priv = bugs_scope(_ns(containers=("acme/widgets", "acme/cases"), values=("b",)))
    assert "source = 'github_issue_private'" in priv.sql and "audience" not in priv.sql
    assert "source IN ('core_incident', 'support_case')" in priv.sql
    assert set(priv.params) == {"scope_repos", "scope_containers"}
    with_values = bugs_scope(_ns(values=("b",)), audience_column=True)
    assert "audience IN {scope_values:Array(String)}" in with_values.sql


def test_an_audience_is_normalised_and_refuses_an_entry_by_position_only() -> None:
    a = Audience(containers=[" acme/b ", "acme/a", "", "acme/b"], values=["x", " x "])
    assert a.containers == ["acme/a", "acme/b"] and a.values == ["x"]
    with pytest.raises(ValidationError) as e:
        Audience(containers=["acme/ok", "acme/has#hash"])
    (error,) = e.value.errors()
    assert "entry 1 is not a container" in error["msg"] and "has#hash" not in error["msg"]
    with pytest.raises(ValidationError, match="at least one container or value"):
        Audience(containers=["  "])
    with pytest.raises(ValidationError):
        Audience(values=["v"] * (AUDIENCE_MAX + 1))
    with pytest.raises(ValidationError):
        Audience.model_validate({"containers": ["acme/a"], "other": 1})


def test_the_digest_changes_with_the_repositories_and_the_audience_only() -> None:
    one = Audience(containers=["acme/a"])
    base = scope_digest(["acme/w"], True, one)
    assert len(base) == 16
    assert scope_digest(["acme/w"], True, Audience(containers=[" acme/a"])) == base
    assert scope_digest(["acme/w"], True, Audience(containers=["acme/b"])) != base
    assert scope_digest(["acme/w", "acme/x"], True, one) != base
    assert scope_digest(["acme/w"], True, None) != base
