"""Where a memory applies (`fact_scope`): the scope its tags give it, whether a request's
line of work is inside it (`in_line`), and the ClickHouse twins of both, checked on the
same rows."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.memory.domain import fact_scope
from server.memory.domain.fact_scope import ServeLine
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

REPO = "0123456789"
MINE = "aaaaaaaaaaaaaaaa"
THEIRS = "bbbbbbbbbbbbbbbb"
BRANCH_TAGS = ["scope:branch", "branch:feat/x", f"repo:{REPO}"]

# (key, tags, session_id): one row per case the predicate tells apart.
ROWS: list[tuple[str, list[str], str]] = [
    ("everywhere", [], "-"),
    ("session_own", ["scope:session"], "S-ABC"),
    ("session_lineage_tag", ["scope:session", "lineage:s-abc"], "s-later"),
    ("session_other", ["scope:session"], "s-other"),
    ("branch_on", BRANCH_TAGS, "s-other"),
    ("branch_on_after_merge", BRANCH_TAGS, "s-other"),
    ("branch_other_repo", ["scope:branch", "branch:feat/x", "repo:9999999999"], "s-abc"),
    ("branch_other_branch", ["scope:branch", "branch:feat/y", f"repo:{REPO}"], "s-abc"),
    ("branch_without_tags", ["scope:branch"], "s-abc"),
    ("person_mine", ["scope:person", f"person:{MINE}"], "-"),
    ("person_theirs", ["scope:person", f"person:{THEIRS}"], "-"),
    # Session wins over branch, branch over person.
    ("session_over_branch", ["scope:session", *BRANCH_TAGS], "s-other"),
    ("branch_over_person", ["scope:branch", "scope:person", f"person:{MINE}"], "s-abc"),
    # Tags are matched as stored.
    ("upper_case_tag", ["Scope:Session"], "s-other"),
]

# When each row was written: every row on the 1st, but one branch row after its branch
# merged on the 5th.
WRITTEN: dict[str, datetime] = {"branch_on_after_merge": datetime(2026, 12, 10, 9, 0)}
FIRST = datetime(2026, 12, 1, 9, 0)
MERGED = datetime(2026, 12, 5, 9, 0)

LINES: dict[str, ServeLine] = {
    "none": ServeLine(),
    "full": ServeLine(lineage="s-abc", repo=REPO, branch="feat/x", person=MINE),
    # The branch merged: its rows written by then have ended.
    "merged": ServeLine(
        lineage="s-abc", repo=REPO, branch="feat/x", person=MINE, branch_merged_at=MERGED
    ),
    # A branch with no repository names no branch.
    "branch_without_repo": ServeLine(lineage="s-xyz", branch="feat/x"),
    "theirs": ServeLine(person=THEIRS),
}

# The rows each line serves.
SERVED: dict[str, set[str]] = {
    "none": {"everywhere", "upper_case_tag"},
    "full": {
        "everywhere",
        "session_own",
        "session_lineage_tag",
        "branch_on",
        "branch_on_after_merge",
        "person_mine",
        "upper_case_tag",
    },
    "merged": {
        "everywhere",
        "session_own",
        "session_lineage_tag",
        "branch_on_after_merge",
        "person_mine",
        "upper_case_tag",
    },
    "branch_without_repo": {"everywhere", "upper_case_tag"},
    "theirs": {"everywhere", "person_theirs", "upper_case_tag"},
}


@pytest.mark.parametrize("line", LINES)
def test_in_line_truth_table(line: str) -> None:
    served = {
        key
        for key, tags, session in ROWS
        if fact_scope.in_line(tags, session, LINES[line], created_at=WRITTEN.get(key, FIRST))
    }
    assert served == SERVED[line]


def test_merged_branch_term() -> None:
    line = LINES["merged"]
    # A row written at the merge has ended; one whose time is not known is served.
    assert not fact_scope.in_line(BRANCH_TAGS, "-", line, created_at=MERGED)
    assert fact_scope.in_line(BRANCH_TAGS, "-", line)
    assert fact_scope.in_line_params(line)["fs_merged_at"] == MERGED
    # A branch that has not merged: every row is after the epoch.
    assert fact_scope.in_line_params(LINES["full"])["fs_merged_at"] == datetime(1970, 1, 1)


def test_scope_of_by_precedence() -> None:
    assert fact_scope.fact_scope_of([]) == "everywhere"
    assert fact_scope.fact_scope_of(["scope:person", "scope:session"]) == "session"
    assert fact_scope.fact_scope_of(["scope:person", "scope:branch"]) == "branch"
    assert fact_scope.fact_scope_of(["x", "scope:person"]) == "person"
    assert fact_scope.fact_scope_of(["scope:Session"]) == "everywhere"
    assert fact_scope.wire_of(BRANCH_TAGS) == ("branch", "feat/x")
    # The branch rides only on a branch row.
    assert fact_scope.wire_of(["scope:session", "branch:feat/x"]) == ("session", "")
    assert fact_scope.wire_of(["branch:feat/x"]) == ("everywhere", "")


def test_kept_tags() -> None:
    tags = ["topic", "scope:session", "lineage:s-abc", *BRANCH_TAGS, "scope:person", "person:ab"]
    assert fact_scope.kept_tags(tags) == ["topic", "lineage:s-abc", "branch:feat/x", f"repo:{REPO}"]
    assert not fact_scope.is_scoped(fact_scope.kept_tags(tags))


@pytest.mark.parametrize(
    ("raw", "branch"),
    [
        ("feat/x", "feat/x"),
        ("  Feat/X ", "feat/x"),
        ("release-1.2+fix_3", "release-1.2+fix_3"),
        ("a" * 200, "a" * 200),
        ("a" * 201, ""),
        ("feat x", ""),
        ("feat~1", ""),
        ("", ""),
        (None, ""),
    ],
)
def test_normalize_branch(raw: object, branch: str) -> None:
    assert fact_scope.normalize_branch(raw) == branch


def test_person_tag_is_org_salted() -> None:
    tag = fact_scope.person_tag("acme", "human:Dana@example.com")
    assert tag.startswith("person:") and len(tag) == len("person:") + 16
    assert tag == fact_scope.person_tag("acme", "human:dana@example.com")
    assert tag != fact_scope.person_tag("other-org", "human:dana@example.com")
    assert "dana" not in tag


def test_in_line_params_leave_out_a_branch_without_a_repository() -> None:
    params = fact_scope.in_line_params(LINES["branch_without_repo"])
    assert (params["fs_branch"], params["fs_branch_tag"]) == ("", "branch:")
    full = fact_scope.in_line_params(LINES["full"])
    assert full["fs_branch_tag"] == "branch:feat/x" and full["fs_repo_tag"] == f"repo:{REPO}"


def _rows_sql() -> list[str]:
    def literal(v: Any) -> str:
        if isinstance(v, list):
            return "[" + ", ".join(literal(x) for x in v) + "]"
        return "'" + str(v) + "'"

    values = ", ".join(
        f"({literal(k)}, {literal(t)}, {literal(s)}, {literal(WRITTEN.get(k, FIRST))})"
        for k, t, s in ROWS
    )
    return [
        ddl("memory"),
        f"INSERT INTO loom.memory (memory_key, tags, session_id, created_at) VALUES {values}",
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("line", LINES)
def test_sql_twin_matches(line: str) -> None:
    rows = run(
        _rows_sql(),
        f"SELECT memory_key FROM loom.memory AS m WHERE {fact_scope.in_line_sql('m.')}",
        fact_scope.in_line_params(LINES[line]),
    )
    assert {r["memory_key"] for r in rows} == SERVED[line]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_applies_ended_sql_twin() -> None:
    """`applies="ended"` lists the session rows of the lineages that ended and the branch
    rows written by the time their branch merged."""
    ended = ["s-abc", "s-other"]
    merged = [(f"repo:{REPO}", "branch:feat/x", MERGED)]
    rows = run(
        _rows_sql(),
        f"SELECT memory_key, {fact_scope.applies_sql('ended')} AS ended FROM loom.memory",
        {"fs_ended_lineages": ended, "fs_merged": merged},
    )

    def want(tags: list[str], session: str, written: datetime) -> bool:
        scope = fact_scope.fact_scope_of(tags)
        if scope == "session":
            return fact_scope.lineage_of(tags, session) in ended
        if scope == "branch":
            return any(r in tags and b in tags and written <= at for r, b, at in merged)
        return False

    got = {r["memory_key"]: bool(r["ended"]) for r in rows}
    assert got == {k: want(t, s, WRITTEN.get(k, FIRST)) for k, t, s in ROWS}
    assert got["branch_on"] and not got["branch_on_after_merge"]
    assert got["session_own"] and got["session_lineage_tag"] and got["session_over_branch"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_applies_and_scoped_sql_twins() -> None:
    sql = ", ".join(
        [
            "memory_key",
            f"{fact_scope.SCOPED_SQL} AS scoped",
            *(f"{fact_scope.applies_sql(v)} AS {v}" for v in ("session", "branch", "person")),
        ]
    )
    rows = run(_rows_sql(), f"SELECT {sql} FROM loom.memory")
    for r in rows:
        tags = next(t for k, t, _ in ROWS if k == r["memory_key"])
        assert bool(r["scoped"]) == fact_scope.is_scoped(tags)
        for value in ("session", "branch", "person"):
            assert bool(r[value]) == (fact_scope.fact_scope_of(tags) == value), r


def test_scope_tags_branch_without_branch_tag_is_session() -> None:
    """A branch fact needs the capture's branch and repository; without them (the default
    branch, a detached HEAD) it holds for the session."""
    line = ["branch:feat/x", f"repo:{REPO}", "lineage:abc"]
    assert fact_scope.scope_tags("branch", line) == ["scope:branch"]
    assert fact_scope.scope_tags("branch", [f"repo:{REPO}"]) == ["scope:session"]
    assert fact_scope.scope_tags("branch", ["branch:feat/x"]) == ["scope:session"]
    assert fact_scope.scope_tags("session", line) == ["scope:session"]
    assert fact_scope.scope_tags("", line) == fact_scope.scope_tags("everywhere", line) == []


def test_scope_key_reads_only_the_scope_tags() -> None:
    lineage = ["scope:session", "lineage:abc", "topic"]
    assert fact_scope.scope_key(lineage, "S-1") == ("session", "abc")
    assert fact_scope.scope_key(["scope:session"], "S-Ä1") == ("session", "s-Ä1")
    assert fact_scope.scope_key(BRANCH_TAGS, "s") == ("branch", REPO, "feat/x")
    assert fact_scope.scope_key(["scope:person", f"person:{MINE}"], "s") == ("person", MINE)
    assert fact_scope.scope_key(["branch:feat/x", "lineage:abc"], "s") == fact_scope.EVERYWHERE_KEY
    for _, tags, session in ROWS + SCOPE_ROWS:
        subset = fact_scope.scope_tag_subset(tags)
        assert fact_scope.scope_key(subset, session) == fact_scope.scope_key(tags, session)


# (key, tags, session_id): the cases `scope_id` tells apart beyond `ROWS`.
SCOPE_ROWS: list[tuple[str, list[str], str]] = [
    ("two_repos", ["scope:branch", "repo:1111111111", "repo:2222222222", "branch:b"], "s"),
    ("empty_lineage", ["scope:session", "lineage:"], "S-1"),
    ("lineage_with_bar", ["scope:session", "lineage:a|b"], "s"),
    ("upper_ascii_session", ["scope:session"], "S-UPPER"),
    ("non_ascii_session", ["scope:session"], "S-ÄÖ-é"),
    ("person_without_tag", ["scope:person"], "s"),
    ("provenance_only", ["branch:feat/x", "lineage:abc", f"repo:{REPO}", "topic"], "s"),
]


def _scope_rows_sql() -> list[str]:
    def literal(v: Any) -> str:
        if isinstance(v, list):
            return "[" + ", ".join(literal(x) for x in v) + "]"
        return "'" + str(v) + "'"

    values = ", ".join(
        f"({literal(k)}, {literal(t)}, {literal(s)})" for k, t, s in ROWS + SCOPE_ROWS
    )
    return [
        ddl("memory"),
        f"INSERT INTO loom.memory (memory_key, tags, session_id) VALUES {values}",
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_scope_id_sql_twin() -> None:
    rows = run(
        _scope_rows_sql(),
        f"SELECT memory_key, {fact_scope.scope_id_sql('m.')} AS sid FROM loom.memory AS m",
    )
    want = {k: fact_scope.scope_id(t, s) for k, t, s in ROWS + SCOPE_ROWS}
    assert {r["memory_key"]: r["sid"] for r in rows} == want
    # The peer predicate is the same comparison, bound to the write's scope id.
    for key in ("session_lineage_tag", "branch_on", "everywhere"):
        tags, session = next((t, s) for k, t, s in ROWS if k == key)
        write = fact_scope.scope_key(tags, session)
        peers = run(
            _scope_rows_sql(),
            f"SELECT memory_key FROM loom.memory AS m WHERE {fact_scope.peer_sql('m.')}",
            fact_scope.peer_params(write),
        )
        assert {r["memory_key"] for r in peers} == {
            k for k, v in want.items() if v == "|".join(write)
        }


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_scope_tags_sql_twin() -> None:
    rows = run(
        _scope_rows_sql(),
        f"SELECT memory_key, {fact_scope.scope_tags_sql('m.')} AS st FROM loom.memory AS m",
    )
    want = {k: fact_scope.scope_tag_subset(t) for k, t, _ in ROWS + SCOPE_ROWS}
    assert {r["memory_key"]: list(r["st"]) for r in rows} == want
