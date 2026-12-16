"""Static lint: a SELECT alias must not shadow a column the same query filters on.

ClickHouse resolves identifiers in WHERE / PREWHERE / HAVING against SELECT
aliases before table columns (`prefer_column_name_to_alias = 0`, the
default). So

    SELECT toString(memory_id) AS memory_id ... WHERE memory_id IN {ids:Array(UUID)}

compares the String alias to UUIDs and matches nothing, silently, with
green unit tests — the stub client cannot see what ClickHouse resolves.

This test walks every string constant under server/ that looks like SQL
and fails when an expression alias `AS name` (an alias whose left side is
not the bare column `name`) co-occurs with `name` used as a filter operand
at the same SELECT level and UNION side; a leading WITH counts on every unbracketed
side, as ClickHouse applies it to each. Aliases that merely rename an aggregate over the
same column (`sum(x) AS x`) are exempt: the aggregate's inner identifier
resolves to the column and the alias is never a filter operand.

The same resolution applies inside the select list:

    SELECT toString(value_json) AS value, value AS value_text FROM loom.memory

reads the alias for `value_text`, not the column. The filter lint reads WHERE and
PREWHERE only, and it reads an f-string without its placeholders, so it sees neither a
select item that reads an alias nor an alias whose expression is a placeholder.
`select_list_shadows` reads the select list: it fails when an alias named as a column of
the statement's table, whose expression is not that bare column, is read under its bare
name by another item of the same list. It runs over the constants as written and over the
module constants of the store packages as rendered, where a statement built from
fragments is whole.
"""

from __future__ import annotations

import ast
import importlib
import pkgutil
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server"

# `<expr> AS name` where <expr> is a function call, a query parameter, a string or a
# number, i.e. anything whose type or value can differ from the column `name`.
_EXPR_ALIAS = re.compile(
    r"(?:\)|\{[A-Za-z_][A-Za-z0-9_]*:[A-Za-z0-9_() ,]+\}|'[^']*'|(?<![A-Za-z0-9_])\d+)"
    r"\s+AS\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE,
)
_SQL_HINT = re.compile(r"\bSELECT\b.*\bFROM\b", re.IGNORECASE | re.DOTALL)


def _split_subqueries(stmt: str) -> list[str]:
    """Return the statement with each nested `( SELECT ... )` replaced by a
    placeholder, followed by every nested block (recursively flattened). An
    outer WHERE that filters a subquery's alias is a column reference, not a
    shadow, so each level is linted on its own."""
    out: list[str] = []
    flat = []
    i = 0
    n = len(stmt)
    while i < n:
        if stmt[i] == "(" and re.match(r"\(\s*(?:SELECT|WITH)\b", stmt[i:], re.IGNORECASE):
            depth = 0
            j = i
            while j < n:
                if stmt[j] == "(":
                    depth += 1
                elif stmt[j] == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            inner = stmt[i + 1 : j]
            out.extend(_split_subqueries(inner))
            flat.append(" __SUBQ__ ")
            i = j + 1
            continue
        flat.append(stmt[i])
        i += 1
    return ["".join(flat), *out]


def _where_clause(sql: str) -> str:
    """The WHERE / PREWHERE text of one flat statement (HAVING is excluded:
    filtering an aggregate alias there is the intended use of aliases)."""
    m = re.search(r"\b(WHERE|PREWHERE)\b", sql, re.IGNORECASE)
    if not m:
        return ""
    tail = sql[m.end() :]
    stop = re.search(
        r"\b(GROUP\s+BY|HAVING|ORDER\s+BY|LIMIT|SETTINGS|UNION|FORMAT)\b", tail, re.IGNORECASE
    )
    return tail[: stop.start()] if stop else tail


def _filter_operand(where: str, name: str) -> bool:
    """`name IN {`, `name = {`, `name IN (`, `name = 'lit'` inside the WHERE text."""
    return (
        re.search(
            rf"(?<![A-Za-z0-9_.]){re.escape(name)}\s*"
            rf"(?:=|!=|<>|<=|>=|<|>|\bIN\b|\bNOT\s+IN\b)\s*[\({{'\d]",
            where,
            re.IGNORECASE,
        )
        is not None
    )


_BRACKET_UNION_OR_SELECT = re.compile(
    r"[()]|\bUNION\s+(?:ALL|DISTINCT)\b|\bSELECT\b", re.IGNORECASE
)
# Comments, then strings and quoted identifiers; a block comment is read unnested.
_COMMENT_OR_LITERAL = re.compile(
    r"--[^\n]*|#[^\n]*|/\*.*?\*/|'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`|\"(?:[^\"\\]|\\.)*\"",
    re.DOTALL,
)


def _blank(text: str, *, literals: bool) -> str:
    """`text` with its comments, and with `literals` its strings and quoted identifiers
    too, blanked at the same length."""
    return _COMMENT_OR_LITERAL.sub(
        lambda m: m.group(0) if m.group(0)[0] in "'`\"" and not literals else " " * len(m.group(0)),
        text,
    )


def _union_sides(level: str) -> list[str]:
    """The sides of the UNIONs outside any bracket of `level`. Each side resolves its WHERE
    against its own SELECT list, and the text before the first side's SELECT (a WITH) is
    carried onto each later side, as ClickHouse applies that WITH to every side."""
    # Brackets, UNIONs and SELECTs inside a string are text.
    masked = _blank(level, literals=True)
    sides: list[str] = []
    depth = start = 0
    select = -1  # where the first side's own SELECT starts
    for m in _BRACKET_UNION_OR_SELECT.finditer(masked):
        if m.group(0) == "(":
            depth += 1
        elif m.group(0) == ")":
            depth -= 1
        elif depth > 0:
            continue
        elif m.group(0).upper() == "SELECT":
            if select < 0:
                select = m.start()
        else:
            sides.append(level[start : m.start()])
            start = m.end()
    first, *rest = [*sides, level[start:]]
    head = first[:select] if 0 <= select < len(first) else first
    return [first, *(head + side for side in rest)]


def _statements(sql: str) -> list[str]:
    """`sql` without its comments, split on the semicolons outside a string; each statement
    is linted alone."""
    text = _blank(sql, literals=False)
    cuts = [i for i, c in enumerate(_blank(sql, literals=True)) if c == ";"]
    pieces = (text[a + 1 : b] for a, b in zip([-1, *cuts], [*cuts, len(text)], strict=True))
    return [s for s in pieces if s.strip()]


def shadowed_aliases(sql: str) -> list[str]:
    """Aliases in `sql` that shadow a column the same SELECT level filters on."""
    hits: list[str] = []
    for stmt in _statements(sql):
        if not _SQL_HINT.search(stmt):
            continue
        for level in _split_subqueries(stmt):
            for side in _union_sides(level):
                if not re.search(r"\bSELECT\b", side, re.IGNORECASE):
                    continue
                where = _where_clause(side)
                if not where:
                    continue
                for m in _EXPR_ALIAS.finditer(side):
                    alias = m.group(1)
                    if _filter_operand(where, alias):
                        hits.append(alias)
    return hits


def _sql_constants(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _SQL_HINT.search(node.value):
                out.append((node.lineno, node.value))
        elif isinstance(node, ast.JoinedStr):
            # f-strings: lint the literal parts joined, placeholders elided.
            text = "".join(
                v.value
                for v in node.values
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
            )
            if _SQL_HINT.search(text):
                out.append((node.lineno, text))
    return out


def test_no_select_alias_shadows_a_filtered_column() -> None:
    offenders: list[str] = []
    for path in sorted(SERVER.rglob("*.py")):
        for lineno, sql in _sql_constants(path):
            for alias in shadowed_aliases(sql):
                offenders.append(f"{path.relative_to(ROOT)}:{lineno}: alias `{alias}`")
    assert not offenders, (
        "A SELECT alias shadows a column the same SELECT filters on; ClickHouse "
        "resolves WHERE/HAVING against the alias and the filter silently matches "
        "nothing. Rename the alias (`AS mid`).\n" + "\n".join(offenders)
    )


def test_detector_catches_the_fold_back_shape() -> None:
    sql = """
        SELECT toString(memory_id) AS memory_id, org
        FROM loom.memory FINAL
        WHERE org IN {orgs:Array(String)} AND memory_id IN {ids:Array(UUID)}
    """
    assert shadowed_aliases(sql) == ["memory_id"]


def test_detector_catches_the_parameter_alias_shape() -> None:
    sql = "SELECT {org:String} AS org, path FROM loom.code_edges WHERE org = {org:String}"
    assert shadowed_aliases(sql) == ["org"]


def test_detector_catches_the_literal_alias_shape() -> None:
    sql = "SELECT units, '' AS scope_value, 0 AS user_id FROM t WHERE scope_value = {ns:String}"
    assert shadowed_aliases(sql) == ["scope_value"]
    assert shadowed_aliases(sql.replace("scope_value = ", "user_id = ")) == ["user_id"]


_SPEND_SHAPE = (
    "SELECT org, scope, cost_usd AS cost FROM loom.agent_spend_hourly WHERE scope = 'n' "
    "UNION ALL SELECT org, 't' AS scope, upstream_cost_usd AS cost FROM loom.agent_events "
    "WHERE org = {org:String}"
)
_OPENED = "WITH 'x' AS scope SELECT v FROM t UNION ALL SELECT v FROM t WHERE scope = 'n'"
_BRACKETED = (
    "SELECT 'x' AS scope FROM ((SELECT scope FROM t) UNION ALL (SELECT scope FROM t)) "
    "WHERE scope = 'n'"
)


@pytest.mark.parametrize(
    ("sql", "shadowed"),
    [
        pytest.param(_SPEND_SHAPE, [], id="alias-on-the-other-side"),
        pytest.param(_SPEND_SHAPE.replace("org = {org", "scope = {org"), ["scope"], id="same-side"),
        pytest.param(_SPEND_SHAPE.replace("UNION ALL", "UNION DISTINCT"), [], id="distinct"),
        # A leading WITH applies to every side, wherever the statement starts.
        pytest.param(_OPENED, ["scope"], id="with-on-every-side"),
        pytest.param(f"INSERT INTO d {_OPENED}", ["scope"], id="with-after-insert"),
        pytest.param(f"SELECT * FROM ({_OPENED})", ["scope"], id="with-in-a-bracket"),
        pytest.param(
            "WITH spend AS (WITH 1 AS one SELECT v FROM t), 'x' AS scope SELECT v FROM spend "
            "UNION ALL SELECT v FROM t WHERE scope = 'n'",
            ["scope"],
            id="cte-before-the-carried-alias",
        ),
        pytest.param(
            "WITH 'SELECT' AS label, 0 AS units SELECT units FROM t "
            "UNION ALL SELECT units FROM t WHERE units > 0",
            ["units"],
            id="select-in-a-with-string",
        ),
        pytest.param(
            _OPENED.replace("WITH ", "WITH /* SELECT */ "), ["scope"], id="select-in-a-comment"
        ),
        # A UNION inside a bracket is one operand of the outer SELECT.
        pytest.param(_BRACKETED, ["scope"], id="union-in-a-bracket"),
        pytest.param(_BRACKETED.replace("'x'", "')'"), ["scope"], id="bracket-in-a-string"),
        # Inside a bracket that opens with WITH, each side is read alone too.
        pytest.param(
            "SELECT * FROM (WITH 1 AS one SELECT scope FROM t WHERE scope = 'n' "
            "UNION ALL SELECT 't' AS scope FROM t)",
            [],
            id="sides-of-a-with-bracket",
        ),
        pytest.param(
            "SELECT * FROM (WITH 1 AS one SELECT v FROM t WHERE scope = 'n' "
            "UNION ALL SELECT 2 AS v FROM t WHERE v = 2)",
            ["v"],
            id="shadow-in-a-with-bracket",
        ),
    ],
)
def test_detector_reads_each_side_of_a_union_alone(sql: str, shadowed: list[str]) -> None:
    assert shadowed_aliases(sql) == shadowed


@pytest.mark.parametrize(
    ("sql", "shadowed"),
    [
        # A comment is no SQL: it carries no alias and ends no statement.
        pytest.param(
            "-- 'x' AS scope\nSELECT v FROM t UNION ALL SELECT v FROM t WHERE scope = 'n'",
            [],
            id="alias-in-a-line-comment",
        ),
        pytest.param(
            "/* 'x' AS scope */ SELECT v FROM t UNION ALL SELECT v FROM t WHERE scope = 'n'",
            [],
            id="alias-in-a-block-comment",
        ),
        pytest.param(
            "-- the rollup; the ledger's tail\n" + _SPEND_SHAPE,
            [],
            id="semicolon-and-quote-in-a-comment",
        ),
        pytest.param(
            _OPENED.replace(
                " SELECT v FROM t UNION", " -- the mark; its floor\nSELECT v FROM t UNION"
            ),
            ["scope"],
            id="semicolon-in-a-with-comment",
        ),
        # A backslash-escaped quote does not end its string.
        pytest.param(
            "SELECT replaceAll(x, '\\'', '') AS x2, '--' AS sep, concat('a', toString(id)) AS id "
            "FROM t WHERE id = 'a1'",
            ["id"],
            id="escaped-quote",
        ),
        pytest.param(
            "SELECT ';' AS c, toString(id) AS id FROM t WHERE id = 'a'",
            ["id"],
            id="semicolon-in-a-string",
        ),
        pytest.param(
            "SELECT v AS `a--b`, toString(v) AS scope FROM t WHERE scope = 'n'",
            ["scope"],
            id="comment-marker-in-a-quoted-identifier",
        ),
    ],
)
def test_detector_reads_comments_strings_and_identifiers_as_text(
    sql: str, shadowed: list[str]
) -> None:
    assert shadowed_aliases(sql) == shadowed


@pytest.mark.parametrize(
    "mention",
    ["-- no UNION ALL\n", "/* UNION ALL */ ", "# UNION ALL\n", "'a UNION ALL b' AS label, "],
)
def test_a_union_named_in_a_comment_or_a_string_splits_nothing(mention: str) -> None:
    assert shadowed_aliases(
        f"SELECT {mention}toString(memory_id) AS memory_id FROM loom.memory "
        "WHERE memory_id IN {ids:Array(UUID)}"
    ) == ["memory_id"]


def test_detector_accepts_the_renamed_alias_and_aggregates() -> None:
    assert (
        shadowed_aliases(
            "SELECT toString(memory_id) AS mid FROM loom.memory WHERE memory_id IN {ids:Array(UUID)}"
        )
        == []
    )
    assert (
        shadowed_aliases(
            "SELECT memory_id, sum(recall_count) AS recall_count FROM loom.memory_usage_totals "
            "WHERE memory_id IN {ids:Array(UUID)} GROUP BY memory_id HAVING recall_count > 0"
        )
        == []
    )
    # Alias present, but never used as a filter operand: fine.
    assert (
        shadowed_aliases(
            "SELECT toString(memory_id) AS memory_id FROM loom.memory WHERE org = {org:String}"
        )
        == []
    )


_TABLE_DDL = re.compile(r"CREATE TABLE IF NOT EXISTS \w+\.(\w+)\n\((.*?)\n\)\n", re.DOTALL)
_ITEM_ALIAS = re.compile(r"^(.*?)\bAS\s+([A-Za-z_][A-Za-z0-9_]*)\s*$", re.DOTALL | re.IGNORECASE)


def _table_columns() -> dict[str, set[str]]:
    """The columns of each table of `schemas/schema.sql`, by table name."""
    schema = (ROOT / "schemas" / "schema.sql").read_text(encoding="utf-8")
    return {
        m.group(1): set(re.findall(r"^\s+`(\w+)`", m.group(2), re.MULTILINE))
        for m in _TABLE_DDL.finditer(schema)
    }


_COLUMNS = _table_columns()


def _outside_brackets(text: str, word: str) -> int:
    """Where the first `word` outside any bracket of `text` starts; -1 for none."""
    depth = 0
    for m in re.finditer(rf"[()]|\b{word}\b", text, re.IGNORECASE):
        if m.group(0) == "(":
            depth += 1
        elif m.group(0) == ")":
            depth -= 1
        elif depth == 0:
            return m.start()
    return -1


def _select_items(select_list: str) -> list[str]:
    """The items of a select list: its text cut at the commas outside any bracket."""
    items: list[str] = []
    depth = start = 0
    for i, c in enumerate(select_list):
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == "," and depth == 0:
            items.append(select_list[start:i])
            start = i + 1
    return [*items, select_list[start:]]


def _read_by_another_item(alias: str, own: str, others: list[str]) -> bool:
    """Whether an item of `others` reads the bare name `alias`, whose own expression is
    `own`. An alias that is `toString` of its column may be read through `toString`:
    the text of a text is the same text."""
    if re.fullmatch(rf"toString\(\s*{alias}\s*\)", own):
        others = [re.sub(rf"toString\(\s*{alias}\s*\)", " ", item) for item in others]
    read = re.compile(rf"(?<![A-Za-z0-9_.]){alias}(?![A-Za-z0-9_(])")
    return any(read.search(item) for item in others)


def select_list_shadows(sql: str) -> list[str]:
    """Aliases in `sql` named as a column of the statement's table that another item of
    the same select list reads under the bare name. A column named by its table
    (`memory.value`) is no such read."""
    hits: list[str] = []
    for stmt in _statements(sql):
        if not _SQL_HINT.search(stmt):
            continue
        for level in _split_subqueries(stmt):
            for side in _union_sides(level):
                masked = _blank(side, literals=True)
                begin = _outside_brackets(masked, "SELECT")
                end = _outside_brackets(masked, "FROM")
                table = re.match(r"FROM\s+(?:\w+\.)?(\w+)", masked[end:], re.IGNORECASE)
                columns = _COLUMNS.get(table.group(1), set()) if table else set()
                if begin < 0 or end < begin or not columns:
                    continue
                parsed = [
                    (_ITEM_ALIAS.match(item), item)
                    for item in _select_items(masked[begin + len("SELECT") : end])
                ]
                # What each item reads: its expression, without the alias it defines.
                bodies = [m.group(1) if m else item for m, item in parsed]
                for i, (m, _) in enumerate(parsed):
                    if m is None:
                        continue
                    own, alias = m.group(1).strip(), m.group(2)
                    if alias not in columns or re.fullmatch(rf"(?:\w+\.)?{alias}", own):
                        continue
                    if _read_by_another_item(alias, own, bodies[:i] + bodies[i + 1 :]):
                        hits.append(alias)
    return hits


def _rendered_store_constants() -> list[tuple[str, str]]:
    """Every module-level string of the store packages that looks like SQL, as
    `(module.NAME, text)`: a statement assembled from fragments, whole."""
    import server

    out: list[tuple[str, str]] = []
    for info in pkgutil.walk_packages(server.__path__, "server."):
        if ".store" not in info.name:
            continue
        for name, value in vars(importlib.import_module(info.name)).items():
            if isinstance(value, str) and _SQL_HINT.search(value):
                out.append((f"{info.name}.{name}", value))
    return out


# A rendered constant whose item reads an alias and means it, with the reason.
_MEANS_THE_ALIAS = {
    ("server.memory.store.past_time._VERSIONS_NAMED_TEXT_SQL", "value_json"): (
        "the served value reads the text of the JSON column, which the alias is for a "
        "version the caller names; any other version is served empty, as its alias is"
    ),
}


def test_no_select_item_reads_an_alias_named_as_a_column() -> None:
    offenders: set[str] = set()
    for path in sorted(SERVER.rglob("*.py")):
        for lineno, sql in _sql_constants(path):
            for alias in select_list_shadows(sql):
                offenders.add(f"{path.relative_to(ROOT)}:{lineno}: alias `{alias}`")
    meant: set[tuple[str, str]] = set()
    for constant, sql in _rendered_store_constants():
        for alias in select_list_shadows(sql):
            if (constant, alias) in _MEANS_THE_ALIAS:
                meant.add((constant, alias))
            else:
                offenders.add(f"{constant}: alias `{alias}`")
    assert meant == set(_MEANS_THE_ALIAS), "an entry of _MEANS_THE_ALIAS names no such read"
    assert not offenders, (
        "A select item reads the bare name of a column that another item of the same "
        "list defines as an alias; ClickHouse reads the alias there. Name the column by "
        "its table (`memory.value`).\n" + "\n".join(sorted(offenders))
    )


@pytest.mark.parametrize(
    ("sql", "shadowed"),
    [
        pytest.param(
            "SELECT memory_key, toString(value_json) AS value, value AS value_text "
            "FROM loom.memory FINAL",
            ["value"],
            id="the-stored-text-beside-the-served-value",
        ),
        pytest.param(
            "SELECT if(version = 7, lower(value), '') AS value, "
            "if(version = 7, value, '') AS value_text FROM loom.memory_versions FINAL",
            ["value"],
            id="read-inside-a-function",
        ),
        pytest.param(
            "SELECT value AS value_text, lower(value) AS value FROM loom.memory",
            ["value"],
            id="read-before-the-alias",
        ),
        pytest.param(
            "SELECT argMax(provenance, last_seen) AS provenance, max(last_seen) AS last_seen "
            "FROM loom.entity_triples GROUP BY subject",
            ["last_seen"],
            id="an-aggregate-read-inside-another",
        ),
        pytest.param(
            "SELECT toString(value_json) AS value, memory.value AS value_text FROM loom.memory",
            [],
            id="the-column-named-by-its-table",
        ),
        pytest.param(
            "SELECT lower(value) AS value, memory_key FROM loom.memory WHERE value != ''",
            [],
            id="read-by-no-other-item",
        ),
        # The alias is the text of its column, and the other item reads that text.
        pytest.param(
            "SELECT toString(value_json) AS value_json, "
            "length(toString(value_json)) AS size FROM loom.memory",
            [],
            id="the-text-of-a-text",
        ),
        pytest.param(
            "SELECT toString(value_json) AS value_json, value_json.day AS day FROM loom.memory",
            ["value_json"],
            id="the-text-read-as-the-column",
        ),
        # No column of the table has the alias's name: the read means the alias.
        pytest.param(
            "SELECT count() AS n, n / 2 AS half FROM loom.memory",
            [],
            id="an-alias-that-is-no-column",
        ),
        pytest.param(
            "SELECT lower(value) AS value, value AS value_text FROM (SELECT value FROM loom.memory)",
            [],
            id="a-subquery-has-no-known-columns",
        ),
    ],
)
def test_select_list_detector_shapes(sql: str, shadowed: list[str]) -> None:
    assert select_list_shadows(sql) == shadowed


def test_select_list_detector_catches_the_projections_without_the_table_name() -> None:
    """Fails when the scan no longer flags the FINAL projection or the past-time read
    of named versions once their stored text is read under the bare name `value`."""
    from server.memory.store import past_time, sql

    named = past_time._VERSIONS_NAMED_TEXT_SQL
    assert select_list_shadows(sql._MEMORY_FINAL_PROJECTION) == []
    assert "value" not in select_list_shadows(named)
    assert select_list_shadows(sql._MEMORY_FINAL_PROJECTION.replace("memory.value", "value")) == [
        "value"
    ]
    assert "value" in select_list_shadows(named.replace("memory_versions.value", "value"))


# `FROM t FINAL AS x` is a syntax error on ClickHouse 26.x ("failed at position
# … (AS)"): the alias goes before the modifier — `FROM t AS x FINAL`. A
# default-off worker's statements are never run against a server by other
# unit tests, so this lint scans the source.
_FINAL_BEFORE_ALIAS = re.compile(r"\bFINAL\s+AS\s+[A-Za-z_]", re.IGNORECASE)


def test_final_comes_after_the_table_alias() -> None:
    offenders: list[str] = []
    for path in sorted(SERVER.rglob("*.py")):
        for lineno, sql in _sql_constants(path):
            if _FINAL_BEFORE_ALIAS.search(sql):
                offenders.append(f"{path.relative_to(ROOT)}:{lineno}")
    assert not offenders, (
        "`FROM t FINAL AS x` does not parse on ClickHouse 26.x; write `FROM t AS x FINAL`.\n"
        + "\n".join(offenders)
    )


def test_final_detector_shapes() -> None:
    assert _FINAL_BEFORE_ALIAS.search("SELECT 1 FROM loom.memory FINAL AS m WHERE 1")
    assert not _FINAL_BEFORE_ALIAS.search("SELECT 1 FROM loom.memory AS m FINAL WHERE 1")
    assert not _FINAL_BEFORE_ALIAS.search("SELECT 1 FROM loom.memory FINAL WHERE 1")
