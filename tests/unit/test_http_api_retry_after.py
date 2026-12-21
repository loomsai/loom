"""The HTTP API reference's `Retry-After` row names every error code whose answer carries
the header.

The codes are read from the source under `server/`, without the router, a service of its
own whose answers the cells page describes. A typed error carries the header when it has
`retry_after_s` (`LoomServerError.headers`): its constructor passes one, or a place that
builds it does. Any other answer carries it when one call holds both a literal code and
the header, or a `retry_after` argument. An answer with no code (a sign-in page, an OAuth
or SCIM error) is not in the row's list.
"""

from __future__ import annotations

import ast
import functools
import re
from dataclasses import dataclass, field

from tests.unit._docs_tables import ROOT, code_spans, table

PAGE = ROOT / "docs" / "reference" / "http-api.md"
_CODE = re.compile(r"[A-Z][A-Z0-9_]{3,}")
_CLASS = re.compile(r"^class (\w+)\(([^)]*)\):", re.MULTILINE)
_HINT = re.compile(r"retry_after|Retry-After")
_HINTS = frozenset({"retry_after", "retry_after_s"})
_BASE = "LoomServerError"


@dataclass
class _Scan:
    """What the source says about retry hints: each typed error class's bases, the code it
    declares and whether its constructor passes a hint on, and each call that carries a
    hint or the header, as the name it calls and the code it names as a literal."""

    bases: dict[str, tuple[str, ...]] = field(default_factory=dict)
    code: dict[str, str] = field(default_factory=dict)
    hinting: set[str] = field(default_factory=set)
    calls: list[tuple[str, str]] = field(default_factory=list)

    def lineage(self, name: str) -> list[str]:
        """`name` and its ancestors below the base error; empty for another class."""
        up = [name] if name in self.bases else []
        for cls in up:
            up += [base for base in self.bases[cls] if base in self.bases and base not in up]
        return up

    def carried(self) -> set[str]:
        """The codes whose answer carries the header."""
        typed = {
            name for name in self.bases if any(cls in self.hinting for cls in self.lineage(name))
        }
        typed |= {name for name, _ in self.calls if name in self.bases}
        codes = {
            next((c for cls in self.lineage(name) if (c := self.code.get(cls))), "")
            for name in typed
        }
        return (codes | {code for name, code in self.calls if name not in self.bases}) - {""}


def _name(node: ast.expr) -> str:
    return node.id if isinstance(node, ast.Name) else getattr(node, "attr", "")


def _hinted(call: ast.Call) -> bool:
    return any(keyword.arg in _HINTS for keyword in call.keywords)


def _sets_header(call: ast.Call) -> bool:
    keys = [key for node in ast.walk(call) if isinstance(node, ast.Dict) for key in node.keys]
    return any(isinstance(key, ast.Constant) and key.value == "Retry-After" for key in keys)


def _literal_code(call: ast.Call) -> str:
    """The code a call names as a literal: a `code` or `error_code` argument, or the
    `"code"` entry of a dictionary it is given."""
    pairs: list[tuple[object, ast.expr | None]] = [(k.arg, k.value) for k in call.keywords]
    for node in ast.walk(call):
        if isinstance(node, ast.Dict):
            pairs += [
                (key.value, value)
                for key, value in zip(node.keys, node.values, strict=True)
                if isinstance(key, ast.Constant)
            ]
    for key, value in pairs:
        if key in ("code", "error_code") and isinstance(value, ast.Constant):
            if isinstance(value.value, str) and _CODE.fullmatch(value.value):
                return value.value
    return ""


def _typed_classes(texts: dict[str, str]) -> dict[str, tuple[str, ...]]:
    """Each module-level class that descends from the base error, with its bases."""
    declared = {
        name: tuple(base.strip().rsplit(".", 1)[-1] for base in bases.split(","))
        for text in texts.values()
        for name, bases in _CLASS.findall(text)
    }
    typed = {_BASE}
    while grown := {name for name, bases in declared.items() if typed & set(bases)} - typed:
        typed |= grown
    return {name: declared[name] for name in typed - {_BASE}}


@functools.cache
def _scan() -> _Scan:
    """One pass: only a file that declares a typed error or names a hint is parsed, and
    no tree is kept."""
    texts = {
        path.as_posix(): path.read_text(encoding="utf-8")
        for path in sorted((ROOT / "server").rglob("*.py"))
        if "router" not in path.relative_to(ROOT).parts
    }
    scan = _Scan(bases=_typed_classes(texts))
    for text in texts.values():
        declares = any(name in scan.bases for name, _ in _CLASS.findall(text))
        if not declares and not _HINT.search(text):
            continue
        header = '"Retry-After"' in text  # only then is a call's whole tree read for it
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.ClassDef) and node.name in scan.bases:
                _read_class(scan, node)
            elif isinstance(node, ast.Call) and (_hinted(node) or (header and _sets_header(node))):
                scan.calls.append((_name(node.func), _literal_code(node)))
    return scan


def _read_class(scan: _Scan, cls: ast.ClassDef) -> None:
    for stmt in cls.body:
        targets = [stmt.target] if isinstance(stmt, ast.AnnAssign) else getattr(stmt, "targets", [])
        value = getattr(stmt, "value", None)
        if [_name(target) for target in targets] == ["code"] and isinstance(value, ast.Constant):
            scan.code[cls.name] = str(value.value)
        if isinstance(stmt, ast.FunctionDef) and stmt.name == "__init__":
            if any(isinstance(n, ast.Call) and _hinted(n) for n in ast.walk(stmt)):
                scan.hinting.add(cls.name)


def _listed() -> set[str]:
    rows = table(PAGE, "## Headers", ["Direction", "Header", "Meaning"])
    (row,) = [row for row in rows if code_spans(row["Header"]) == ["Retry-After"]]
    return {span for span in code_spans(row["Meaning"]) if _CODE.fullmatch(span)}


def test_the_scan_finds_a_code_of_each_kind() -> None:
    """Fails when the scan stops reading one kind of place, so a row cut down to match
    it cannot pass: a hint a constructor passes, one only a place that builds the error
    passes, a header set beside a literal code, and a `retry_after` argument."""
    carried = _scan().carried()
    assert {"OVERLOADED", "POSTGRES_UNAVAILABLE", "MODEL_CALL_DEFERRED"} <= carried
    assert {"AUTH_UNAVAILABLE", "IDEMPOTENT_IN_PROGRESS", "CONFIG_DRIFT"} <= carried


def test_the_retry_after_row_lists_every_code_that_carries_the_header() -> None:
    """Fails when an error gains a retry hint, or loses its last one, and the row of the
    Headers table is not changed with it."""
    carried, listed = _scan().carried(), _listed()
    missing, extra = sorted(carried - listed), sorted(listed - carried)
    assert not missing, f"{PAGE.name}, Retry-After, does not list: {missing}"
    assert not extra, f"{PAGE.name}, Retry-After, lists a code that carries no hint: {extra}"
