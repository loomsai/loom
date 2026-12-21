"""Tracker item ids: the stable id over Loom's own namespace, the older public and private
forms, and every form a reader binds for an item, in Python and in ClickHouse."""

from __future__ import annotations

import hashlib
import random
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest

from server.tracker.domain import contract as rc
from server.tracker.domain.item_ids import (
    EARLIER_MAX,
    TRACKER_ITEM_NS,
    end_forms_sql,
    end_id_sql,
    end_in_sql,
    forms_sql,
    id_forms,
    item_id,
    item_id_function_sql,
    item_id_sql,
    legacy_id,
    legacy_ids,
)
from tests.unit import clickhouse_local

ISSUE, CHANGE = "acme/widgets#5", "acme/widgets#6"


def test_the_namespace_is_loom_s_own() -> None:
    assert uuid5(NAMESPACE_URL, "loom:tracker-item") == TRACKER_ITEM_NS


def test_the_ids_are_the_pinned_values() -> None:
    assert item_id("issue", ISSUE) == UUID("cb52fb6b-d51b-5dd4-85f7-89099f9591fe")
    assert legacy_ids("issue", ISSUE) == (
        UUID("472ca94e-c1a7-5e75-b3ef-e654aa87fc9b"),
        UUID("0dbb63bb-0e08-5022-abfd-3d74e9796be7"),
    )
    assert item_id("change", CHANGE) == UUID("4eb621ee-80b6-542c-b418-fac45301ca47")
    # the older form of an incident or a case, which has no private twin
    assert legacy_id("core_incident", "acme/incidents#7") == uuid5(
        UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8"), "core_incident:acme/incidents#7"
    )


def test_the_forms_of_an_item() -> None:
    row = legacy_ids("issue", ISSUE)[1]
    forms = id_forms("issue", row_id=row, upstream_key="", source_id=ISSUE)
    assert forms == {item_id("issue", ISSUE), *legacy_ids("issue", ISSUE)}
    # an upstream id adds the id that follows it; the source_id form stays
    stable = id_forms("issue", row_id=None, upstream_key="I_kw42", source_id=ISSUE)
    assert stable == {
        item_id("issue", "I_kw42"),
        item_id("issue", ISSUE),
        *legacy_ids("issue", ISSUE),
    }
    # a row id no formula gives is bound too
    odd = UUID(int=7)
    assert odd in id_forms("change", row_id=odd, upstream_key="", source_id=CHANGE)


def test_earlier_source_ids_add_their_forms_up_to_the_cap() -> None:
    earlier = [f"acme/old#{n}" for n in range(EARLIER_MAX + 3)]
    forms = id_forms("issue", row_id=None, upstream_key="", source_id=ISSUE, earlier=earlier)
    assert len(forms) == 3 + 3 * EARLIER_MAX
    assert {item_id("issue", "acme/old#0"), *legacy_ids("issue", "acme/old#0")} <= forms
    assert item_id("issue", earlier[EARLIER_MAX]) not in forms


def test_the_dns_uuid5_expression_keeps_its_text() -> None:
    """Views and mapped trackers render ids with it: the default namespace's text stays."""
    text = rc.uuid5_sql("name")
    assert hashlib.sha256(text.encode()).hexdigest() == (
        "ecbc8db858679a6c9f7c0904539976dcf4f2c7bdadeb83847c8226e192d7a6e6"
    )
    assert rc.uuid5_sql("name", namespace_hex=TRACKER_ITEM_NS.hex) == text.replace(
        "6ba7b8109dad11d180b400c04fd430c8", TRACKER_ITEM_NS.hex
    )


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="no clickhouse binary")
def test_the_sql_forms_equal_the_python_ones() -> None:
    sid = "s"
    (row,) = clickhouse_local.run(
        [],
        f"SELECT toString({item_id_sql('issue', sid)}) AS new,"
        f" arrayMap(x -> toString(x), {forms_sql(sid)}) AS forms"
        " FROM (SELECT {sid:String} AS s)",
        {"sid": ISSUE},
    )
    assert row["new"] == str(item_id("issue", ISSUE))
    assert row["forms"] == [
        str(u)
        for family in ("issue", "change")
        for u in (item_id(family, ISSUE), *legacy_ids(family, ISSUE))
    ]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="no clickhouse binary")
def test_the_item_id_function_equals_the_python_id() -> None:
    """A team's views derive item ids with `loom_item_id`: it gives `item_id` exactly."""
    rng = random.Random(7)
    keys = [f"acme/r{rng.randrange(10**6)}#{rng.randrange(10**9)}" for _ in range(100)]
    keys += ["", "I_kwDOAbc123", "9c4e2f10-7d1a-4b3e-8a55-1f2e3d4c5b6a", "acmé/ü#1"]
    rows = clickhouse_local.run(
        [item_id_function_sql()],
        "SELECT k, toString(loom_item_id('issue', k)) AS issue,"
        " toString(loom_item_id('change', k)) AS change"
        " FROM (SELECT arrayJoin({keys:Array(String)}) AS k)",
        {"keys": keys},
    )
    assert {r["k"]: (r["issue"], r["change"]) for r in rows} == {
        k: (str(item_id("issue", k)), str(item_id("change", k))) for k in keys
    }


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="no clickhouse binary")
def test_an_edge_end_is_the_item_id_over_its_ref_whatever_its_visibility() -> None:
    """A mapped edge end of an issue or PR type, `_private` or not, is the item id over its
    reference; an end of another type keeps the older formula."""
    types = [
        "github_issue",
        "github_issue_private",
        "github_pr",
        "github_pr_private",
        "support_case",
    ]
    rows = clickhouse_local.run(
        [],
        f"SELECT t, toString({end_id_sql('t', 'r')}) AS id"
        " FROM (SELECT arrayJoin({types:Array(String)}) AS t, {ref:String} AS r)",
        {"types": types, "ref": ISSUE},
    )
    assert {r["t"]: r["id"] for r in rows} == {
        "github_issue": str(item_id("issue", ISSUE)),
        "github_issue_private": str(item_id("issue", ISSUE)),
        "github_pr": str(item_id("change", ISSUE)),
        "github_pr_private": str(item_id("change", ISSUE)),
        "support_case": str(legacy_id("support_case", ISSUE)),
    }


def test_an_item_row_answers_an_edge_end_under_its_source_id_form_where_ids_follow_upstream() -> (
    None
):
    """An edge row names its ends by `source_id`, so a row whose id may follow
    `upstream_id` is compared under its `source_id` form too; a row whose id cannot, or
    one of another table, under its id alone."""
    form = item_id_sql("issue", "source_id")
    assert end_forms_sql("github_issues", upstream=True) == f"arrayDistinct([id, {form}])"
    assert end_forms_sql("github_issues", upstream=False) == "[id]"
    assert end_forms_sql("support_cases", upstream=True) == "[id]"
    # one `IN` over both forms, so the subquery's set is built once
    assert end_in_sql("github_prs", "SELECT x", upstream=True) == (
        f"arrayExists(form -> form IN (SELECT x), [id, {item_id_sql('change', 'source_id')}])"
    )
    assert end_in_sql("github_prs", "SELECT x", upstream=False) == "id IN (SELECT x)"
