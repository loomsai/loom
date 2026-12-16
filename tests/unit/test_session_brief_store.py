"""The list's reads and the mark write of `server.memory.store.session_briefs`: each
statement filters on its table's sort-key prefix, binds every value, carries a LIMIT and
uses FINAL only for a newest version, and the list's first read leaves the text columns
alone. CH-free."""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.store import session_briefs as repo
from tests.unit.ch_fake import RecordingCH


def _flat(sql: str) -> str:
    return " ".join(sql.split())


def test_marks_for_and_branch_rows_filter_on_the_sort_key_prefix_and_bind_every_value() -> None:
    at = datetime(2026, 1, 2, 3, 4, 5)
    mark = {"brief_key": "work/x", "state": "closed", "actor": "human:a", "at": at, "version": 7}
    branch = {"brief_key": "work/x", "repo": "r", "branch": "main", "first_at": at}
    ch = RecordingCH().on("FROM loom.session_brief_marks", [mark])
    ch.on("FROM loom.session_brief_revisions", [branch])
    keys = ["work/x", "~u~work/y"]
    created = {"work/x": at, "~u~work/y": datetime(2026, 1, 1)}

    assert asyncio.run(repo.marks_for(ch, "o", "ns", keys)) == {"work/x": mark}
    assert asyncio.run(repo.branch_rows(ch, "o", "ns", created)) == [branch]

    marks = ch.statements("FROM loom.session_brief_marks")[0]
    history = ch.statements("FROM loom.session_brief_revisions")[0]
    bound = {"org": "o", "ns": "ns", "keys": keys}
    since = [created[k] for k in keys]
    for stmt, params in (
        (marks, bound | {"lim": 2}),
        (history, bound | {"since": since, "lim": 128}),
    ):
        sql = _flat(stmt.sql)
        where = "WHERE org = {org:String} AND namespace = {ns:String} AND "
        assert where + "brief_key IN {keys:Array(String)}" in sql
        assert sql.endswith("LIMIT {lim:UInt32}")
        assert stmt.params == params
        # every literal is a fixed one: values travel as parameters
        assert set(re.findall(r"'[^']*'", sql)) <= {"''", "'HEAD'"}
    assert "FROM loom.session_brief_marks FINAL" in _flat(marks.sql)
    assert "FINAL" not in history.sql
    assert "GROUP BY brief_key, repo, branch" in _flat(history.sql)
    # each key's revisions count from its head's created_at, before the GROUP BY and LIMIT
    cut = "updated_at >= {since:Array(DateTime64(3))}[indexOf({keys:Array(String)}, brief_key)]"
    assert cut in _flat(history.sql)
    # a tombstone ends an earlier life even when it shares the re-create's millisecond
    assert f"{cut} AND tombstoned_at IS NULL" in _flat(history.sql)
    # a page of keys is bounded however many branches each holds
    asyncio.run(repo.branch_rows(ch, "o", "ns", {f"work/k{i}": at for i in range(80)}))
    assert ch.statements("FROM loom.session_brief_revisions")[-1].params["lim"] == 3200


def test_a_mark_is_written_whole_with_a_version() -> None:
    ch = RecordingCH()
    at = datetime(2026, 1, 2, 3, 4, 5)
    row = {"org": "o", "namespace": "ns", "brief_key": "work/x", "state": "open", "at": at}
    row |= {"actor": "human:a", "agent": "a", "user_id": "-", "session_id": "-"}
    asyncio.run(repo.insert_mark(ch, row))
    [written] = ch.inserted(repo.MARKS)
    assert written == {**row, "version": written["version"]} and written["version"] > 0
    assert list(written) == list(repo.MARK_COLUMNS)
    with pytest.raises(KeyError):  # a mark missing a column is refused, not defaulted
        asyncio.run(repo.insert_mark(ch, {k: v for k, v in row.items() if k != "actor"}))
    assert [c.kind for c in ch.calls] == ["insert"]


# Every filter at once: an owner prefix with two key prefixes, a branch with its repository
# and age, and the closed state.
_EVERY = repo.ListFilters(
    owner_prefix="~u~",
    key_prefixes=("work/", "auto/"),
    project="p",
    agent="a",
    from_session="s",
    repo="org/app",
    branch="main",
    saved_within_days=30,
    state="closed",
)


def _phase_one(
    filters: repo.ListFilters, scope: ReadFilters = WHOLE_NAMESPACE
) -> tuple[str, dict[str, Any]]:
    ch = RecordingCH().on("/* session_brief_list:1 */", [])
    assert asyncio.run(repo.listing(ch, "o", "ns", filters=filters, limit=7, scope=scope)) == []
    [stmt] = ch.calls
    return _flat(stmt.sql), stmt.params


def test_phase_one_names_neither_sections_nor_rendered() -> None:
    for filters in (
        repo.ListFilters(owner_prefix=""),
        _EVERY,
        replace(_EVERY, branch="", state="open"),
        repo.ListFilters(owner_prefix="~u~"),
    ):
        sql, _ = _phase_one(filters)
        assert not re.search(r"\b(sections|rendered)\b", sql), sql


def test_phase_one_binds_exactly_the_parameters_it_writes() -> None:
    for filters in (
        repo.ListFilters(owner_prefix=""),
        _EVERY,
        replace(_EVERY, branch=""),
        replace(_EVERY, repo="", saved_within_days=0),
        replace(_EVERY, owner_prefix="", key_prefixes=(), state="any"),
    ):
        sql, params = _phase_one(filters)
        assert set(re.findall(r"\{(\w+):", sql)) == set(params), filters


def test_every_phase_filters_on_the_sort_key_prefix_and_carries_a_limit() -> None:
    sql, params = _phase_one(_EVERY, ReadFilters(scope="own_user", user_id="u", session_id=None))
    ranges = "(startsWith(brief_key, {p0:String}) OR startsWith(brief_key, {p1:String}))"
    key_prefix = f"WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {ranges}"
    # The heads, the branch's revisions and the marks each read only the requested ranges.
    for table in (
        "loom.session_briefs",
        "loom.session_brief_revisions",
        "loom.session_brief_marks",
    ):
        assert f"FROM {table} {key_prefix}" in sql
    # The newest version of each brief is chosen before a column off the key is filtered.
    assert f"{key_prefix} ORDER BY brief_key, version DESC LIMIT 1 BY brief_key ) AS h" in sql
    assert sql.endswith("ORDER BY h.updated_at DESC LIMIT {lim:UInt32}")
    assert params == {
        "org": "o",
        "ns": "ns",
        "lim": 7,
        "p0": "~u~work/",
        "p1": "~u~auto/",
        "scope_uid": "u",
        "own_len": 3,
        "project": "p",
        "agent": "a",
        "sid": "s",
        "repo": "org/app",
        "days": 30,
        "branch": "main",
        "closed": 1,
    }
    assert set(re.findall(r"'[^']*'", sql)) == {"'~'", "'closed'"}
    # With `branch`, the repository and the age bound that branch's revision.
    assert "AND branch = {branch:String} AND repo = {repo:String}" in sql
    assert "b.branch_at >= now64(3) - toIntervalDay({days:UInt32})" in sql
    assert "h.repo =" not in sql and "h.updated_at >=" not in sql
    # Without key prefixes the owner prefix is the range; a namespace-wide token reads the
    # namespace's whole range.
    owned, owned_params = _phase_one(repo.ListFilters(owner_prefix="~u~"))
    assert "AND namespace = {ns:String} AND (startsWith(brief_key, {p0:String})) " in owned
    assert owned_params["p0"] == "~u~"
    wide, wide_params = _phase_one(repo.ListFilters(owner_prefix=""))
    assert "AND namespace = {ns:String} ORDER BY brief_key, version DESC" in wide
    assert "startsWith" not in wide and "position(" not in wide and "p0" not in wide_params

    ch = RecordingCH().on("/* session_brief_list:2 */", [{"brief_key": "work/x", "sections": "{}"}])
    assert asyncio.run(repo.sections_for(ch, "o", "ns", ["work/x", "work/y"])) == {"work/x": "{}"}
    [stmt] = ch.calls
    assert _flat(stmt.sql).endswith(
        "FROM loom.session_briefs FINAL WHERE org = {org:String} AND namespace = {ns:String}"
        " AND brief_key IN {keys:Array(String)} LIMIT {lim:UInt32}"
    )
    assert stmt.params == {"org": "o", "ns": "ns", "keys": ["work/x", "work/y"], "lim": 2}
    # Phase 3 is marks_for and branch_rows (above); no workstream key, no marks read.
    assert asyncio.run(repo.marks_for(ch, "o", "ns", [])) == {} and len(ch.calls) == 1
