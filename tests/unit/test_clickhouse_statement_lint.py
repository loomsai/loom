"""No statement under server/ turns ClickHouse's query cache or query condition cache on.

The query cache serves a stored result to a later statement of the same text, across
scopes and writes. The condition cache can record granules as matching no row, so a
decision statement turns it off (`ch.decision_settings()`), which a statement, a
settings mapping or a traffic class's JSON settings that set it to 1 would undo. Setting
either to 0 passes.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

from tests.unit.sql_strings import literals

CACHE_SETTINGS = (
    "use_query_cache",
    "enable_reads_from_query_cache",
    "enable_writes_to_query_cache",
    "use_query_condition_cache",
)
_NAME = re.compile(r"\b(?:" + "|".join(CACHE_SETTINGS) + r")\b")
# In SQL text, a SETTINGS clause or a profile constraint: `name = value [CONST|MIN|...]`.
# In JSON text, such as the default of `ch_settings_by_traffic_class`: `"name": value`.
_SET = re.compile(
    r"\b(?P<name>" + "|".join(CACHE_SETTINGS) + r')(?:\s*=|"\s*:)\s*(?P<value>[^\s,)}]+)'
)
_OFF = {"0", "false", "'0'", '"0"'}


@dataclass(frozen=True)
class Hit:
    path: str
    line: int
    name: str
    value: str


def _off(node: ast.expr | None) -> bool:
    """Whether a value node is 0, False or "0". Anything else, a name or a call among
    them, is a value the lint cannot read, so it counts as on."""
    return isinstance(node, ast.Constant) and node.value in (0, False, "0")


def cache_settings_turned_on(path: Path, text: str) -> list[Hit]:
    """Every place in a module's code that sets one of CACHE_SETTINGS to a value other
    than 0 or false: a string (or f-string) whose SQL or JSON text sets it, a dict entry,
    a keyword argument and a call's (name, value) arguments. A comment or a docstring is
    not code."""
    if not _NAME.search(text):
        return []  # every form spells a name out
    tree = ast.parse(text)
    hits = [
        Hit(path.as_posix(), literal.line, match["name"], match["value"])
        for literal in literals(tree)
        for match in _SET.finditer(literal.text)
        if match["value"].lower() not in _OFF
    ]
    for node in ast.walk(tree):
        named: list[tuple[ast.AST, ast.expr | None, ast.expr | None]] = []
        if isinstance(node, ast.Dict):
            named = [(node, key, value) for key, value in zip(node.keys, node.values, strict=True)]
        elif isinstance(node, ast.keyword) and node.arg in CACHE_SETTINGS:
            named = [(node.value, ast.Constant(node.arg), node.value)]
        elif isinstance(node, ast.Call) and len(node.args) >= 2:
            named = [(node, node.args[0], node.args[1])]
        for at, key, value in named:
            if isinstance(key, ast.Constant) and key.value in CACHE_SETTINGS and not _off(value):
                shown = ast.unparse(value) if value is not None else ""
                hits.append(Hit(path.as_posix(), getattr(at, "lineno", 0), key.value, shown))
    return sorted(hits, key=lambda h: (h.line, h.name))


def test_no_statement_turns_a_query_cache_on() -> None:
    """Fails on any module under server/ that sets a query cache setting to a value
    other than 0, in SQL text, a settings mapping, a keyword or a setting call."""
    hits = [
        h
        for p in sorted(Path("server").rglob("*.py"))
        for h in cache_settings_turned_on(p, p.read_text())
    ]
    assert hits == [], "\n".join(f"{h.path}:{h.line} sets {h.name} = {h.value}" for h in hits)


def test_the_lint_reads_each_form() -> None:
    """Fails when a form that turns a cache on goes unseen, or one that turns it off is
    reported."""
    module = (
        'q = "SELECT 1 SETTINGS use_query_cache = 1"\n'
        'f(settings={"use_query_condition_cache": 1})\n'
        "g(use_query_cache=True)\n"
        'ok = "SELECT 1 SETTINGS use_query_cache = 0"\n'
        'const = "use_query_cache = 0 CONST"\n'
        'h(settings={"use_query_cache": flag})\n'
        'client.set_client_setting("enable_writes_to_query_cache", 1)\n'
        'sql = f"SELECT {cols} FROM t SETTINGS enable_reads_from_query_cache = true"\n'
        'off = {"use_query_condition_cache": 0, "use_query_cache": "0"}\n'
        "k(use_query_condition_cache=0, use_query_cache=False)\n"
        'client.set_client_setting("use_query_condition_cache", 0)\n'
        'traffic = \'{"interactive": {"priority": 2, "use_query_cache": 1}}\'\n'
        'quiet = \'{"background": {"use_query_cache": 0, "use_query_condition_cache": "0"}}\'\n'
    )
    assert [(h.line, h.name) for h in cache_settings_turned_on(Path("m.py"), module)] == [
        (1, "use_query_cache"),
        (2, "use_query_condition_cache"),
        (3, "use_query_cache"),
        (6, "use_query_cache"),
        (7, "enable_writes_to_query_cache"),
        (8, "enable_reads_from_query_cache"),
        (12, "use_query_cache"),
    ]


def test_a_docstring_or_a_comment_is_not_read() -> None:
    module = (
        '"""Never send use_query_cache = 1."""\n'
        "def f():\n"
        '    """use_query_condition_cache = 1 would undo a decision read."""\n'
        "    # use_query_cache = 1\n"
        "    return 1\n"
    )
    assert cache_settings_turned_on(Path("m.py"), module) == []


def test_the_two_names_are_told_apart() -> None:
    """`use_query_cache` is not a prefix match of `use_query_condition_cache`: each name
    is reported as itself."""
    hits = cache_settings_turned_on(Path("m.py"), 'q = "SETTINGS use_query_condition_cache = 1"\n')
    assert [h.name for h in hits] == ["use_query_condition_cache"]
