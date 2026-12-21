"""The knowledge reports' Postgres table (schemas/pg_migrations/131_knowledge_reports.sql)
and its row codec (server/knowledge/store/pg_reports.py): the table holds the ClickHouse
columns with `person_keys` and `copied_at`, its constraints and partial indexes are the
domain's lists, no trigger is created, and a row written and read back is the row
ClickHouse answers, words with a NUL included. What the statements do to rows is in
tests/integration/test_pg_reports_erasure.py."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any, get_args

import pytest

from server import boot
from server.core import authority_copy, ch, mode_steps, pg
from server.core.errors import ValidationError
from server.erasure.domain.person_keys import person_keys
from server.erasure.domain.scopes import Unfinished
from server.erasure.store import predicates
from server.knowledge.app import reports_boot
from server.knowledge.domain import reports as rules
from server.knowledge.domain.reports import ReportPage
from server.knowledge.store import pg_reports, reports
from server.settings import settings

MIGRATION = Path(__file__).resolve().parents[2] / "schemas/pg_migrations/131_knowledge_reports.sql"
SQL = MIGRATION.read_text()
NOW = datetime(2026, 1, 2, 3, 4, 5, 678_901)


def _row(**cols: Any) -> dict[str, Any]:
    """A report row as the ClickHouse store answers it."""
    row: dict[str, Any] = {
        "org": "o",
        "namespace": "ns",
        "agent": "-",
        "user_id": "U1",
        "session_id": "-",
        "report_id": "r1",
        "version": 2,
        "kind": "incorrect",
        "state": "taken",
        "target_kind": "memory",
        "target_key": "k",
        "target_version": 3,
        "target_sha256": "ab",
        "target_copy": "",
        "problem": "the value is wrong",
        "suggested_correction": "",
        "run_id": "",
        "evidence": ["gap:1"],
        "related": [],
        "reporter": "Ann",
        "assignee": "bob",
        "reason": "",
        "reason_by": "-",
        "resolution_revision": "",
        "resolution_kind": "",
        "resolution_key": "",
        "resolution_agent": "",
        "search": "",
        "resolution_action": "",
        "remove_what": "",
        "actor": "human:bob",
        "written_by": "bob",
        "source_class": "user",
        "created_at": NOW,
        "updated_at": NOW,
    }
    return {**row, **cols}


def _table_body() -> str:
    return SQL.split("CREATE TABLE IF NOT EXISTS loom.knowledge_reports (", 1)[1].split("\n)", 1)[0]


def _check(column: str) -> set[str]:
    """The values a column's CHECK admits."""
    match = re.search(
        rf"\b{column} text[^,]*?CHECK \({column} IN \(([^)]*)\)\)", _table_body(), re.S
    )
    assert match, column
    return set(re.findall(r"'([^']*)'", match.group(1)))


def test_the_table_holds_the_clickhouse_columns_and_the_keys() -> None:
    declared = re.findall(r"^    (\w+) ", _table_body(), re.M)
    assert declared[:-1] == [*rules.COLUMNS, "person_keys", "copied_at"]
    assert declared[-1] == "PRIMARY"
    assert "PRIMARY KEY (org, namespace, report_id)" in SQL


def test_the_migration_creates_no_trigger() -> None:
    # A cell in enforced gets its org triggers from `cell_triggers.ensure`, as every table.
    assert "TRIGGER" not in SQL.upper()


def test_each_check_lists_the_domains_values() -> None:
    assert _check("kind") == set(get_args(rules.ReportKind))
    assert _check("state") == set(get_args(rules.ReportState))
    assert _check("target_kind") == {"", *get_args(rules.TargetKind)}
    assert _check("remove_what") == {"", *get_args(rules.RemoveWhat)}


def test_the_taken_removal_index_writes_its_predicate_as_literals() -> None:
    """The removal requests an admin or an erasure holds taken: a read that names the kind
    and the state as literals can use it under a generic plan."""
    assert "remove" in get_args(rules.ReportKind) and "taken" in get_args(rules.ReportState)
    index = SQL.split("knowledge_reports_taken_removals", 1)[1].split(";", 1)[0]
    assert "(org, namespace, report_id)" in index
    assert index.strip().endswith("WHERE kind = 'remove' AND state = 'taken'")


def test_the_open_indexes_write_the_open_states_as_literals() -> None:
    """A generic plan uses a partial index only when its statement writes the index's
    predicate, so each open index spells the domain's open states."""
    states = set(get_args(rules.ReportState))
    assert set(rules.OPEN_STATES) | rules.FINAL_STATES == states
    assert not set(rules.OPEN_STATES) & rules.FINAL_STATES
    literal = "state IN (" + ", ".join(f"'{s}'" for s in rules.OPEN_STATES) + ")"
    assert re.findall(r"WHERE (state IN \([^)]*\))", SQL) == [literal] * 3


def test_the_keys_hold_every_name_the_user_rule_reads() -> None:
    read = set(re.findall(r"lowerUTF8\((\w+)\)", predicates.REPORT_PERSON))
    assert read == set(rules.PERSON_COLUMNS)


def test_a_rows_keys_are_its_names_folded_under_its_org() -> None:
    row = _row(user_id="Üser", reporter="Ann", assignee="", reason_by="-", written_by="ann")
    assert rules.row_person_keys(row) == ["o/ann", "o/üser"]
    assert person_keys("o", ["", "-", "B", "b"]) == ["o/b"]


def test_a_row_round_trips_as_clickhouse_answers_it() -> None:
    action = rules.resolution_action_text("declined", "", "not mine")
    row = _row(
        problem="nul \x00 here",
        reason="why",
        search='{"op":"memory.search"}',
        kind="remove",
        remove_what="my_words",
        resolution_action=action,
    )
    values = pg_reports.HEADS.values(row)
    stored = dict(zip(pg_reports.HEADS.stored, values, strict=True))
    # The words are JSON text; search and the action are stored as the writer gave them.
    assert stored["problem"] == json.dumps("nul \x00 here") and "\x00" not in stored["problem"]
    assert stored["suggested_correction"] == '""'
    assert stored["search"] == '{"op":"memory.search"}'
    assert stored["resolution_action"] == action and stored["remove_what"] == "my_words"
    assert stored["person_keys"] == ["o/ann", "o/bob", "o/u1"]
    # Cut to the millisecond, as DateTime64(3) holds it.
    assert stored["created_at"].microsecond == 678_000 and stored["created_at"].tzinfo
    # A read selects the ClickHouse columns, never the keys.
    back = pg_reports.HEADS.out({c: stored[c] for c in rules.COLUMNS})
    assert back == {**row, "created_at": NOW.replace(microsecond=678_000)} | {
        "updated_at": NOW.replace(microsecond=678_000)
    }


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("namespace", "a\x00b"),
        ("reporter", "\ud800"),
        ("evidence", ["gap:1", "x\x00"]),
        ("search", "\x00"),
    ],
)
def test_text_postgres_cannot_store_is_refused_naming_its_column(column: str, value: Any) -> None:
    row = _row(**{column: value})
    with pytest.raises(ValidationError, match=f"^{column} holds") as refused:
        pg_reports.refuse_unstorable(row)
    assert refused.value.extra["field"] == column
    assert not pg_reports.copyable(row)


def test_words_postgres_cannot_store_as_text_are_written() -> None:
    row = _row(problem="\x00 é字", reason="\ud800 é")
    pg_reports.refuse_unstorable(row)
    assert pg_reports.copyable(row)
    stored = dict(zip(pg_reports.HEADS.stored, pg_reports.HEADS.values(row), strict=True))
    # A NUL is escaped and the rest kept in UTF-8. Words with a lone surrogate are stored
    # ASCII-escaped, as UTF-8 cannot encode it.
    assert stored["problem"] == '"\\u0000 é字"' and not pg.unstorable(stored["problem"])
    assert stored["reason"] == '"\\ud800 \\u00e9"' and not pg.unstorable(stored["reason"])
    back = pg_reports.HEADS.out(stored)
    assert (back["problem"], back["reason"]) == ("\x00 é字", "\ud800 é")


def test_words_keep_their_utf8() -> None:
    """Text Postgres stores is not escaped, so it costs its UTF-8 bytes in a page and a
    TOAST value and reads as itself from psql."""
    words = "é 字 😀 \n"
    values = pg_reports.HEADS.values(_row(problem=words))
    stored = dict(zip(pg_reports.HEADS.stored, values, strict=True))
    assert stored["problem"] == '"é 字 😀 \\n"'
    assert pg_reports.HEADS.out(stored)["problem"] == words


def test_a_count_past_bigint_is_refused_and_not_copied() -> None:
    row = _row(target_version=2**63)
    with pytest.raises(ValidationError, match="^target_version is larger") as refused:
        pg_reports.refuse_unstorable(row)
    assert refused.value.extra["field"] == "target_version"
    assert not pg_reports.copyable(row)
    assert pg_reports.copyable(_row(target_version=2**63 - 1))


def test_an_update_binds_every_column_and_matches_the_version_read() -> None:
    sql = pg_reports.HEADS.update_sql
    n = len(pg_reports.HEADS.stored)
    for i, column in enumerate(pg_reports.HEADS.stored):
        if column not in pg_reports.KEY:
            assert f"{column} = ${i + 1}," in sql or f"{column} = ${i + 1} WHERE" in sql
    assert sql.endswith(
        f"WHERE org = $1 AND namespace = $2 AND report_id = $6 AND version = ${n + 1} RETURNING 1"
    )


def _predicate(index: str) -> str:
    return SQL.split(f"INDEX IF NOT EXISTS {index}", 1)[1].split(";", 1)[0].split("WHERE ", 1)[1]


def test_the_reads_write_each_partial_index_predicate_as_its_literals() -> None:
    """A generic plan uses a partial index only when the statement holds its predicate as
    written: each walk spells the predicate of the index it reads."""
    assert _predicate("knowledge_reports_open") == pg_reports._OPEN
    assert _predicate("knowledge_reports_open_queue") == pg_reports._OPEN
    assert _predicate("knowledge_reports_targeted") == pg_reports._TARGETED
    assert _predicate("knowledge_reports_open_targeted") == (
        f"{pg_reports._OPEN} AND {pg_reports._TARGETED}"
    )
    assert _predicate("knowledge_reports_taken_removals") == pg_reports._TAKEN
    assert _predicate("knowledge_reports_by_assignee") == "assignee <> ''"
    walk = pg_reports._list_walk({"assignee": ("", "bob")}, [], pg_reports._NEWEST_CHANGE)
    assert "assignee <> ''" in walk.where


# The store's functions the census below skips: the ClickHouse-only writer, and those that
# reach the frozen ClickHouse rows.
_FROZEN_ROWS = {
    "insert_version": "the ClickHouse-only writer: `write_version` calls it only there",
    "rewrite_frozen_note": "a copied request's note in its frozen versions",
}
# An argument of each name the store's reads take with no default.
_READ_ARGS: dict[str, Any] = {
    "org": "o",
    "namespace": "ns",
    "namespaces": ["ns"],
    "report_id": "r1",
    "report_ids": ["r1"],
    "pairs": [("ns", "r1")],
    "states": [],
    "kinds": [],
    "target_kind": "memory",
    "target_key": "k",
    "assignee": "",
    "reporter": "",
    "limit": 5,
    "day": date(2026, 1, 2),
    "claims": [("a", "k")],
    "per_claim": 1,
    "erasure_id": "e1",
    "erasure_ids": ["e1"],
    "addresses": ["doc/a.md"],
}


class _NoClickHouse:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"a ClickHouse call under the Postgres authority: {name}")


def test_every_read_of_the_store_answers_from_postgres_with_no_clickhouse_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every reader of the reports goes through `reports`, so this pins that no
    Postgres-authority request path sends a ClickHouse statement naming the table. Fails
    when a read sends one, answers other than its `pg_reports` namesake's rows, or a new
    function of the store is in neither this census nor `_FROZEN_ROWS`."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(ch, "get_client", _NoClickHouse)
    reads = [
        (name, fn)
        for name, fn in inspect.getmembers(reports, inspect.iscoroutinefunction)
        if fn.__module__ == reports.__name__ and not name.startswith("_")
    ]
    assert {name for name, _ in reads} >= set(_FROZEN_ROWS)
    for name, read in reads:
        if name in _FROZEN_ROWS:
            continue
        answer = object()
        monkeypatch.setattr(pg_reports, name, lambda *a, _answer=answer, **kw: _async(_answer))
        params = inspect.signature(read).parameters.values()
        args = {p.name: _READ_ARGS[p.name] for p in params if p.default is p.empty}
        assert asyncio.run(read(**args, ch=_NoClickHouse())) is answer, name


async def _async(value: Any) -> Any:
    return value


class _Statements:
    """pg.fetch and pg.fetchval as a walk sends them: `rows` rows a page, each with
    `walked` when given (a fold's count of the rows its walk read), the probe answering
    whether the walk's range goes past its cap."""

    def __init__(self, rows: int, past_cap: bool, walked: int | None) -> None:
        self.rows, self.past_cap, self.walked = rows, past_cap, walked
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.sent.append((sql, args))
        extra = {} if self.walked is None else {"walked": self.walked}
        return [{"report_id": f"r{i}", **extra} for i in range(self.rows)]

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.sent.append((sql, args))
        return 1 if self.past_cap else None


def _walk(
    monkeypatch: pytest.MonkeyPatch,
    rows: int,
    past_cap: bool,
    fold: bool = False,
    walked: int | None = None,
    **kw: Any,
) -> tuple[ReportPage, _Statements]:
    s = _Statements(rows, past_cap, walked)
    monkeypatch.setattr(pg, "fetch", s.fetch)
    monkeypatch.setattr(pg, "fetchval", s.fetchval)
    monkeypatch.setattr(settings, "knowledge_reports_scan_cap", 7)
    filters: dict[str, Any] = {
        "states": [],
        "kinds": [],
        "target_kind": "",
        "target_key": "",
        "assignee": "",
        "reporter": "",
        "limit": 3,
        **kw,
    }
    read = pg_reports.fold_by_target if fold else pg_reports.list_reports
    return asyncio.run(read("o", "ns", **filters)), s


def test_a_walk_reads_at_most_its_cap_and_probes_past_it_only_when_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page reads its index past `knowledge_reports_scan_cap`, or answers a
    short page as complete while its filters dropped rows of a walk that stopped at the
    cap."""
    page, s = _walk(monkeypatch, 1, True, kinds=["missing"])
    [(sql, args), (probe, probe_args)] = s.sent
    assert "FROM loom.knowledge_reports WHERE org = $1 AND namespace = $2 AND TRUE" in sql
    assert "ORDER BY updated_at DESC, report_id LIMIT $3) w WHERE kind = ANY($4::text[])" in sql
    assert args[2] == 7 and args[-1] == 3
    assert probe.endswith("ORDER BY updated_at DESC, report_id LIMIT $3)) w OFFSET $4 LIMIT 1")
    assert probe_args == ("o", "ns", 8, 7) and page.capped
    # A full page needs no probe, nor a short one whose walk holds every filter.
    page, s = _walk(monkeypatch, 3, True, kinds=["missing"])
    assert len(s.sent) == 1 and not page.capped
    page, s = _walk(monkeypatch, 1, True, reporter="ann")
    assert len(s.sent) == 1 and not page.capped
    assert (
        "AND reporter = $3 ORDER BY updated_at DESC, report_id LIMIT $4) w ORDER BY"
        in (s.sent[0][0])
    )


@pytest.mark.parametrize(
    ("filters", "walk"),
    [
        ({"reporter": "ann", "assignee": "bob"}, "reporter = $3 ORDER BY updated_at DESC"),
        ({"assignee": "bob"}, "assignee = $3 AND assignee <> '' ORDER BY updated_at DESC"),
        (
            {"target_kind": "memory", "target_key": "k"},
            "target_kind = $3 AND target_key = $4 ORDER BY updated_at DESC",
        ),
        (
            {"target_key": "k"},
            "target_kind = 'document' AND target_key = $3 ORDER BY updated_at DESC",
        ),
        (
            {"states": ["open", "taken", "needs_evidence"]},
            f"{pg_reports._OPEN} ORDER BY updated_at DESC",
        ),
        ({"states": ["taken"], "oldest_first": True}, f"{pg_reports._OPEN} ORDER BY created_at,"),
        ({"states": ["open", "resolved"]}, "TRUE ORDER BY updated_at DESC"),
    ],
)
def test_a_page_walks_the_index_of_its_most_selective_filter(
    monkeypatch: pytest.MonkeyPatch, filters: dict[str, Any], walk: str
) -> None:
    _, s = _walk(monkeypatch, 3, False, **filters)
    assert f"AND namespace = $2 AND {walk}" in s.sent[0][0]


def test_an_address_named_without_its_kind_reads_each_kind_in_the_index_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The address indexes lead with the kind: a read of both kinds at once would read
    every report at the address and sort them, so each kind is its own ordered read of at
    most the cap, and the page or fold keeps the first `cap` rows of their union."""
    for fold, order in ((False, "updated_at DESC"), (True, "created_at DESC")):
        page, s = _walk(monkeypatch, 0, True, fold=fold, target_key="k", kinds=["missing"])
        [(sql, args), (probe, probe_args)] = s.sent
        for kind in ("document", "memory"):
            read = f"target_kind = '{kind}' AND target_key = $3 ORDER BY {order}, report_id"
            assert f"$2 AND {read} LIMIT $4)" in sql and f"$2 AND {read} LIMIT $4)" in probe
        assert f") ORDER BY {order}, report_id LIMIT $5) " in sql and args[3:5] == (7, 7)
        assert probe.endswith("w OFFSET $5 LIMIT 1") and probe_args == ("o", "ns", "k", 8, 7)
        assert page.capped


@pytest.mark.parametrize(
    "filters",
    [{"reporter": "ann"}, {"assignee": "bob"}, {"target_key": "k"}, {"kinds": ["remove"]}],
)
def test_a_page_in_an_order_its_walk_does_not_read_is_refused(
    monkeypatch: pytest.MonkeyPatch, filters: dict[str, Any]
) -> None:
    """A page holds the first rows of its walk: a walk in another order would serve rows
    that are not the first of the page's order, so only the open reports are read oldest
    filed first."""
    with pytest.raises(ValueError, match="no walk of the reports reads"):
        _walk(monkeypatch, 3, False, oldest_first=True, **filters)


def test_a_fold_walks_targeted_rows_and_always_says_whether_it_stopped_at_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, s = _walk(monkeypatch, 0, True, fold=True)
    [(sql, args), (probe, _)] = s.sent
    assert f"AND namespace = $2 AND {pg_reports._TARGETED} ORDER BY created_at DESC" in sql
    assert "GROUP BY 1, 2, 3, 4, 5, 6, 7" in sql and args[2] == 7 and page.capped
    assert f"AND {pg_reports._TARGETED} ORDER BY created_at DESC, report_id LIMIT $3)) w" in probe
    page, s = _walk(monkeypatch, 0, False, fold=True, states=list(rules.OPEN_STATES))
    assert f"{pg_reports._OPEN} AND {pg_reports._TARGETED} ORDER BY" in s.sent[0][0]
    assert not page.capped


@pytest.mark.parametrize(("walked", "probed"), [(6, False), (7, True)])
def test_a_fold_probes_its_cap_only_when_its_walk_read_the_cap(
    monkeypatch: pytest.MonkeyPatch, walked: int, probed: bool
) -> None:
    """Fails when a fold whose walk read fewer rows than the cap sends the probe, or one
    that read the cap answers as complete, or serves the walk's size as a column."""
    page, s = _walk(monkeypatch, 2, True, fold=True, walked=walked)
    assert "count(*) OVER () AS walked FROM (SELECT" in s.sent[0][0]
    assert len(s.sent) == 1 + probed and page.capped is probed
    assert page.rows == [{"report_id": "r0"}, {"report_id": "r1"}]


@pytest.mark.parametrize(("walked", "past_cap", "probed"), [(6, True, False), (7, False, True)])
def test_the_reported_targets_count_at_most_the_cap_and_say_when_more_are_open(
    monkeypatch: pytest.MonkeyPatch, walked: int, past_cap: bool, probed: bool
) -> None:
    """Fails when the count of open reports by target reads past
    `knowledge_reports_scan_cap`, serves the walk's size as a column, or answers a read
    that stopped at the cap as complete."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return [{"target_kind": "memory", "reports": walked, "walked": walked}]

    async def fetchval(sql: str, *args: Any) -> Any:
        sent.append((sql, args))
        return 1 if past_cap else None

    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg, "fetchval", fetchval)
    monkeypatch.setattr(settings, "knowledge_reports_scan_cap", 7)
    page = asyncio.run(pg_reports.open_on_targets("o", "ns", 3))
    assert page.rows == [{"target_kind": "memory", "reports": walked}]
    assert sent[0] == (pg_reports._OPEN_ON_TARGETS, ("o", "ns", 3, 7))
    walk = f"{pg_reports._ON_TARGETS.where} ORDER BY created_at DESC, report_id LIMIT $4) w"
    assert walk in sent[0][0]
    assert [args for _, args in sent[1:]] == ([("o", "ns", 8, 7)] if probed else [])
    assert page.capped is (probed and past_cap)


def test_a_filter_no_row_can_hold_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    page, s = _walk(monkeypatch, 3, True, reporter="a\x00b")
    assert page == ReportPage([]) and s.sent == []


STEP = "heads_copied:knowledge_reports"
MIB = 1024 * 1024


class _CopyConn:
    def __init__(self) -> None:
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.sent.append((sql, args))
        return f"INSERT 0 {len(args[0])}"


def test_the_copy_pages_by_rows_and_bytes_and_leaves_what_postgres_cannot_hold(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A page is the next keys cut at PAGE_BYTES (a larger report a page alone), read
    FINAL over their key range; a report holding text Postgres cannot store outside its
    words, or a count past bigint, is left in ClickHouse and logged by its key, and the
    walk's end logs the count. The cursor is the page's last key as a step records it
    (`mode_steps.cursor`)."""
    keys = [
        (("o", "ns", "r1"), 1),
        (("o", "ns", "r2"), 9 * MIB),
        (("o", "ns", "r3"), 9 * MIB),
    ]
    rows = [
        _row(report_id="r1", problem="a\x00b"),
        _row(report_id="r2", target_key="k\x00"),
        _row(report_id="r2b", target_version=2**63),
    ]
    asked: list[Any] = []

    async def head_keys(ch: Any, frozen: Any, after: Any) -> list[Any]:
        assert frozen == reports.FROZEN
        asked.append(("keys", after))
        return keys if len(asked) == 1 else []

    async def head_rows(ch: Any, frozen: Any, first: Any, last: Any) -> list[dict[str, Any]]:
        asked.append(("rows", first[2], last[2]))
        return rows

    monkeypatch.setattr(mode_steps, "head_keys", head_keys)
    monkeypatch.setattr(mode_steps, "head_rows", head_rows)
    step = reports_boot.mode_step(None, Unfinished(orgs=frozenset({"o"})))
    assert step.clear is None and step.read_ahead
    with caplog.at_level("WARNING", logger="loom.mode_steps"):
        page = asyncio.run(step.page(None))
        assert asked == [("keys", ("", "", "")), ("rows", "r1", "r2")]
        assert page.last == mode_steps.cursor(["o", "ns", "r2"])
        conn = _CopyConn()
        assert page.insert is not None and asyncio.run(page.insert(conn)) == 1
        [(sql, args)] = conn.sent
        stored = pg_reports.HEADS.stored
        assert sql == pg_reports.HEADS.copy_sql and args[stored.index("report_id")] == ["r1"]
        assert json.loads(args[stored.index("problem")][0]) == "a\x00b"
        end = asyncio.run(step.page(page.last))
        assert end == mode_steps.Page(None, None) and asked[-1] == ("keys", ("o", "ns", "r2"))
    assert [r.getMessage() for r in caplog.records] == [
        *(
            f"reports copy: report {('o', 'ns', rid)!r} holds text Postgres cannot store or a"
            " number past bigint; left in ClickHouse"
            for rid in ("r2", "r2b")
        ),
        "reports copy: 2 report(s) Postgres cannot store left in ClickHouse",
    ]


def test_the_copy_is_a_first_boot_step_after_the_schema_checks_copy() -> None:
    steps = list(boot.MODE_STEPS)
    assert steps.index(STEP) == steps.index("heads_copied:knowledge_schema_checks") + 1
    assert authority_copy.TABLE_CLASSES["knowledge_reports"] == "empty by design"
