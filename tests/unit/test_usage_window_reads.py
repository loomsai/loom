"""Every statement in server/ that reads loom.memory_usage_events counts by the usage
window (`server/memory/store/usage.py::USAGE_WINDOW`), or is listed here with why it
needs none. Under retention_memory_usage_events_days a TTL deletes rows by age, and a
sum outside the window would depend on which parts have merged."""

from __future__ import annotations

import ast
import re
from pathlib import Path

from server.memory.store.usage import USAGE_WINDOW

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server"
TABLE = "loom.memory_usage_events"

# Statements that read the table without the window, by (file, function): why.
UNWINDOWED = {
    ("server/erasure/store/steps_ledgers.py", "usage_label_namespaces"): (
        "erasure finds the namespaces holding a user's labels: it addresses rows, every "
        "one the TTL has left"
    ),
    ("server/memory/workers/usage_fold.py", "_derive_acted_watermark"): (
        "the newest acted event, a stream position, not a sum"
    ),
    ("server/memory/store/curator.py", "<module>"): (
        "_USED_SQL reads 30 days on ts, inside the window: the setting refuses 1-30"
    ),
}

_REF = re.compile(rf"\b(FROM|JOIN)\s+{re.escape(TABLE)}\b")


def _constants(tree: ast.Module) -> dict[str, str]:
    """The module's top-level string constants, by name."""
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            if isinstance(node.value.value, str):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        out[target.id] = node.value.value
    return out


def _text(node: ast.AST, names: dict[str, str]) -> str | None:
    """A literal's text, an f-string's with each name it interpolates resolved where it
    is a known constant (the table, the window)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant):
                parts.append(str(v.value))
            elif isinstance(v, ast.FormattedValue) and isinstance(v.value, ast.Name):
                parts.append(names.get(v.value.id, "{" + v.value.id + "}"))
            elif isinstance(v, ast.FormattedValue):
                parts.append("{" + ast.unparse(v.value) + "}")
        return "".join(parts)
    return None


def _reads() -> list[tuple[str, str, str]]:
    """(file, function, statement) of every string in server/ that reads the table."""
    known = {"USAGE_WINDOW": USAGE_WINDOW}
    found: list[tuple[str, str, str]] = []
    for path in sorted(SERVER.rglob("*.py")):
        rel = str(path.relative_to(ROOT))
        tree = ast.parse(path.read_text())
        names = {**_constants(tree), **known}

        def visit(node: ast.AST, func: str, rel: str = rel, names: dict[str, str] = names) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                func = node.name
            text = _text(node, names)
            if text is not None:
                if _REF.search(text):
                    found.append((rel, func, text))
                return
            for child in ast.iter_child_nodes(node):
                visit(child, func)

        visit(tree, "<module>")
    return found


def test_every_read_of_the_usage_events_is_windowed_or_listed() -> None:
    unlisted = [
        f"{rel}::{func}"
        for rel, func, text in _reads()
        if USAGE_WINDOW not in text and (rel, func) not in UNWINDOWED
    ]
    assert not unlisted, (
        f"a read of {TABLE} must AND usage.USAGE_WINDOW, or be listed in UNWINDOWED with "
        f"its reason: {unlisted}"
    )


def test_the_census_finds_the_readers_through_their_constants() -> None:
    """The retraction reads name the table through `usage_credit.TABLE`."""
    sites = {(rel, func) for rel, func, _ in _reads()}
    assert {
        ("server/memory/store/usage_credit.py", "net_credit_sql"),
        ("server/memory/store/usage_credit.py", "run_has_labels"),
        ("server/memory/workers/usage_fold.py", "<module>"),
        ("server/memory/app/search/payload.py", "<module>"),
        ("server/memory/store/usage.py", "rejection_count"),
    } <= sites
    assert set(UNWINDOWED) <= sites
