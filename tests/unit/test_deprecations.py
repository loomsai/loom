"""`DEPRECATIONS` names real ops and fields, and reads without importing the module: each
row is a call with literal arguments that `ast` reads back as the row itself."""

from __future__ import annotations

import ast
from typing import get_args

from server.core.paths import REPO_ROOT
from server.operations.deprecations import DEPRECATIONS, Deprecation, Side, Status
from server.operations.registry import OPERATIONS_BY_NAME

MODULE = REPO_ROOT / "server" / "operations" / "deprecations.py"


def _rows_read_with_ast() -> list[Deprecation]:
    """The `DEPRECATIONS` rows as the module's text holds them, each built from the
    literal arguments of its call; a row that is no such call fails."""
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    (assigned,) = [
        node.value
        for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "DEPRECATIONS"
    ]
    assert isinstance(assigned, ast.Tuple)
    rows = []
    for call in assigned.elts:
        assert isinstance(call, ast.Call) and isinstance(call.func, ast.Name), ast.dump(call)
        assert call.func.id == Deprecation.__name__
        rows.append(
            Deprecation(
                *(ast.literal_eval(a) for a in call.args),
                **{k.arg: ast.literal_eval(k.value) for k in call.keywords if k.arg},
            )
        )
    return rows


def test_every_row_is_a_call_with_literal_arguments() -> None:
    assert _rows_read_with_ast() == list(DEPRECATIONS)


def test_every_row_names_a_served_op_and_one_of_its_fields() -> None:
    for row in DEPRECATIONS:
        op = OPERATIONS_BY_NAME.get(row.op)
        assert op is not None, row
        model = op.input_model if row.side == "input" else op.output_model
        assert row.field == "" or row.field in model.model_fields, row
        assert row.side in get_args(Side) and row.status in get_args(Status), row
        assert row.contract > op.contract and row.instead.endswith("."), row


def test_the_extraction_report_moves_off_knowledge_gets_coverage() -> None:
    (row,) = [r for r in DEPRECATIONS if (r.op, r.field) == ("knowledge.get", "coverage")]
    assert (row.side, row.status) == ("output", "changed")
    assert "extraction" in OPERATIONS_BY_NAME["knowledge.get"].output_model.model_fields
