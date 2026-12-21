"""Where `memory_refusal/` stripes are still taken, as a census.

Under the Postgres authority no send takes them: a delivery's send runs under its delivery
lease, a content send (evidence, chunks, a user correction, a search document no delivery
owes) commits a content delivery row (`server/core/content_deliveries.py`), and
`fence_slots` raises there, since the erasure's refusal step drains no fence. Each place
that still takes them is listed here with when it takes them, so a new one fails until it
is listed: a call of `fence_slots`, `forget_fence` or `erasure_fence`, or of
`refusals.publication` with neither `delivered=True` nor `content=True`.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

_FENCES = {"fence_slots", "forget_fence", "erasure_fence"}

# (file, function) -> when it takes the stripes
FENCED = {
    ("server/memory/store/refusals.py", "publication"): "ClickHouse alone",
    ("server/memory/app/extraction_queue.py", "_insert_rows"): (
        "ClickHouse alone: under Postgres a deferred request is a job"
    ),
    ("server/memory/store/refusals.py", "source_publication"): "ClickHouse alone: a promotion",
    ("server/memory/store/refusals.py", "shared_retirement"): "ClickHouse alone: a retirement",
    ("server/memory/store/summary_sources.py", "_send_fenced"): "ClickHouse alone: a digest",
    ("server/memory/store/write_fence.py", "checked_write"): "ClickHouse alone",
    ("server/memory/app/decision_purge.py", "_purge_group"): "both modes: the forget fence",
    ("server/wiring.py", "wire"): "ClickHouse alone: the erasure's drain (`ConsentPolicy.fence`)",
}


def _takes_stripes(call: ast.Call) -> bool:
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    if name in _FENCES:
        return True
    if name != "publication":
        return False
    given = {k.arg: ast.unparse(k.value) for k in call.keywords}
    delivered = given.get("delivered")
    # `content=not delivered` makes every call one of the two modes.
    return not (delivered == "True" or given.get("content") in ("True", f"not {delivered}"))


def _sites() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in sorted((ROOT / "server").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for call in ast.walk(node):
                if isinstance(call, ast.Call) and _takes_stripes(call):
                    found.add((str(path.relative_to(ROOT)), node.name))
    return found


def test_every_place_that_takes_refusal_stripes_is_listed() -> None:
    found = _sites()
    assert found - FENCED.keys() == set(), "a new place takes memory_refusal stripes"
    assert FENCED.keys() - found == set(), "a listed place no longer takes them"


def test_neither_mode_of_publication_counts_as_taking_stripes() -> None:
    def call(source: str) -> ast.Call:
        node = ast.parse(source).body[0]
        assert isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
        return node.value

    assert not _takes_stripes(call("publication(ch, rows, delivered=True)"))
    assert not _takes_stripes(call("publication(ch, rows, content=True)"))
    assert not _takes_stripes(call("publication(ch, rows, delivered=d, content=not d)"))
    assert _takes_stripes(call("publication(ch, rows, delivered=d)"))
    assert _takes_stripes(call("refusals.publication(ch, rows)"))
