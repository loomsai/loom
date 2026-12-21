"""Every model price lives in one table, `server/observability/cost_accumulator.py`. A rate
written anywhere else in `server/` or `bench/` drifts from it the day the table changes, and
whatever reads the copy (a capped bench run, a reported cost) is then wrong without failing.

The scan flags a name that says it is a rate per token count and holds numbers, a dict of
two or more models' (input, output) rate pairs, and such a name as a key in a bench JSON
file. Caps, budgets and thresholds are not rates, so the name pattern stays narrow."""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterable, Iterator
from typing import Any

from tests.unit.tracked_files import ROOT, tracked

TABLE = "server/observability/cost_accumulator.py"

RATE_NAME = re.compile(
    r"(usd|price|cost|rate)s?_?per_?(1k|k|1m|m|mtok|ktok|million|thousand|token|tokens)\b", re.I
)
# The cheap text checks that pick the files a finding can be in, so only those are parsed:
# a rate name (the text lowercased, which is faster than an ignore-case search), or a tuple
# of two numbers or arithmetic on numbers (a per-million rate written as `3.0 / 1e6`) with a
# decimal point or an exponent somewhere in it.
_RATE_TEXT = re.compile(RATE_NAME.pattern)
_DIGITS = r"\d[\d_]*"
_NUM = rf"-?(?:{_DIGITS}(?:\.(?:{_DIGITS})?)?|\.{_DIGITS})(?:e[-+]?{_DIGITS})?"
_TERM = rf"{_NUM}(?:\s*[-+*/]{{1,2}}\s*{_NUM})*"
_FLOAT_PAIR = re.compile(rf"\((?=[^()]*?(?:\d[.e]|\.\d))\s*{_TERM}\s*,\s*{_TERM}\s*,?\s*\)", re.I)


def _numeric(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, int | float) and not isinstance(node.value, bool)
    if isinstance(node, ast.UnaryOp):
        return _numeric(node.operand)
    if isinstance(node, ast.BinOp):
        return _numeric(node.left) and _numeric(node.right)
    return False


def _numbers(node: ast.AST) -> bool:
    """A numeric literal, or a non-empty container of them."""
    if isinstance(node, ast.Tuple | ast.List | ast.Set):
        return bool(node.elts) and all(_numbers(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        return bool(node.values) and all(_numbers(v) for v in node.values)
    return _numeric(node)


def _rate_pair(node: ast.AST) -> bool:
    """Two numeric literals or arithmetic on them, with a float in either: an input and an
    output rate."""
    return (
        isinstance(node, ast.Tuple)
        and len(node.elts) == 2
        and all(_numeric(e) for e in node.elts)
        and any(
            isinstance(n, ast.Constant) and isinstance(n.value, float)
            for e in node.elts
            for n in ast.walk(e)
        )
    )


def _key(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _target(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else None


def price_literals(source: str, path: str) -> list[str]:
    """An `Assign`, `AnnAssign`, keyword or dict key whose name matches RATE_NAME and whose
    value is a numeric literal or a container of numeric literals; or a dict literal
    with two or more string keys whose every value is a 2-tuple of numeric literals (an
    input and output rate pair). Each finding is `path:line name`."""
    found = []
    for node in ast.walk(ast.parse(source)):
        named: list[tuple[str | None, ast.AST]] = []
        if isinstance(node, ast.Assign):
            named = [(_target(t), node.value) for t in node.targets]
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            named = [(_target(node.target), node.value)]
        elif isinstance(node, ast.keyword):
            named = [(node.arg, node.value)]
        elif isinstance(node, ast.Dict):
            named = [(_key(k), v) for k, v in zip(node.keys, node.values, strict=True)]
            keys = [_key(k) for k in node.keys]
            if len(keys) >= 2 and all(keys) and all(_rate_pair(v) for v in node.values):
                found.append(f"{path}:{node.lineno} a dict of rate pairs keyed {keys[0]!r}")
        for name, value in named:
            if name and RATE_NAME.search(name) and _numbers(value):
                found.append(f"{path}:{getattr(node, 'lineno', value.lineno)} {name}")
    return found


def json_price_keys(data: Any, path: str) -> list[str]:
    """A key matching RATE_NAME anywhere in the document, as `path: key`."""
    if isinstance(data, dict):
        own = [f"{path}: {k}" for k in data if RATE_NAME.search(k)]
        return own + [f for v in data.values() for f in json_price_keys(v, path)]
    if isinstance(data, list):
        return [f for v in data for f in json_price_keys(v, path)]
    return []


def _sources(files: Iterable[str]) -> Iterator[tuple[str, str]]:
    """Each Python file of `files` but the table that a finding can be in."""
    for rel in files:
        if rel.endswith(".py") and rel != TABLE:
            text = (ROOT / rel).read_text(encoding="utf-8")
            if _RATE_TEXT.search(text.lower()) or _FLOAT_PAIR.search(text):
                yield rel, text


def test_a_rate_constant_a_rate_pair_table_and_a_json_rate_key_are_found() -> None:
    assert price_literals("EMBED_USD_PER_MTOK = 0.13\n", "a.py") == ["a.py:1 EMBED_USD_PER_MTOK"]
    assert price_literals('P = {"m-a": (0.1, 0.2), "m-b": (0.3, 0.4)}\n', "a.py") == [
        "a.py:1 a dict of rate pairs keyed 'm-a'"
    ]
    per_million = 'P = {"m-a": (3.0 / 1e6, 15.0 / 1e6), "m-b": (0.8 / 1e6, 4.0 / 1e6)}\n'
    assert price_literals(per_million, "a.py") == ["a.py:1 a dict of rate pairs keyed 'm-a'"]
    assert price_literals('meter(usd_per_mtok={"input": 3.0, "output": 15.0})\n', "a.py") == [
        "a.py:1 usd_per_mtok"
    ]
    assert price_literals("class C:\n    cost_per_1k: float = 0.002\n", "a.py") == [
        "a.py:2 cost_per_1k"
    ]
    assert json_price_keys({"usd_per_mtok": {"input": 3.0}}, "f.json") == ["f.json: usd_per_mtok"]
    assert json_price_keys({"cases": [{"price_per_token": 1}]}, "f.json") == [
        "f.json: price_per_token"
    ]


def test_thresholds_caps_sizes_and_integer_ranges_are_not_rates() -> None:
    for source in (
        '{"m": 0.87}\n',  # a similarity floor per model
        '{"m": 512}\n',  # a size per model
        "daily_cost_cap_usd: float = 1.0\n",
        "CORRECTION_MAX_USD = 2.0\n",
        'RANGES = {"retention_days": (0, 65535), "warm_days": (0, 65535)}\n',
        'ONE = {"m-a": (0.1, 0.2)}\n',  # one pair is not a table of models
        'USD_PER_MTOK = table["m"]\n',  # read from the table, not written
    ):
        assert price_literals(source, "a.py") == [], source
    assert json_price_keys({"thresholds": {"cost_cap_usd": 2.0}}, "f.json") == []


def test_the_text_check_keeps_every_file_a_finding_can_be_in() -> None:
    for source in (
        "EMBED_USD_PER_MTOK = 0.13",
        'P = {"a": (3, 0.5), "b": (1e-3, 2)}',
        'P = {"a": ( .5 , 1., ), "b": (0.0, 0.0)}',
        'P = {"a": (3.0 / 1e6, 15 / 1_000_000), "b": (2 * 1e-7, 1 / 2)}',
        'P = {"a": (3 / 1e6, -15e-6), "b": (1, 2)}',
    ):
        assert _RATE_TEXT.search(source.lower()) or _FLOAT_PAIR.search(source), source
    assert not _FLOAT_PAIR.search('RANGES = {"a": (0, 65535), "b": (1 + 1, 2 // 3)}')


def test_every_price_is_in_the_one_table() -> None:
    # The files git tracks: a checkout that ran a benchmark holds downloaded corpora and
    # run output under bench/, which are not the repository's.
    files = tracked("server", "bench")
    found = [f for rel, text in _sources(files) for f in price_literals(text, rel)]
    for rel in files:
        if rel.startswith("bench/") and rel.endswith(".json"):
            found += json_price_keys(json.loads((ROOT / rel).read_text(encoding="utf-8")), rel)
    assert not found, (
        f"a model price outside {TABLE}; read it from there (turn_cost_usd, embed_cost_usd, "
        f"token_rates_per_1k) instead of copying it: {found}"
    )
