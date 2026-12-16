"""The workflow expression evaluator answers as GitHub does for the operators the
workflows here use, and names where it does not."""

from __future__ import annotations

import pytest

from tests.unit.workflow_expressions import expression_value

OUTPUTS = {("lite", "outputs.engine_published"): "false", ("lite", "result"): "failure"}
INPUTS = {"inputs.release": True, "github.event_name": "push", "inputs.dry_run": None}
CONTEXT = {"N": lambda job, field: OUTPUTS[job, field], "C": INPUTS.__getitem__}


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        # `&&` and `||` answer one of their operands, not a bool.
        ("${{ inputs.release && '--release' || '' }}", "--release"),
        ("${{ inputs.dry_run && 'x' || 'y' }}", "y"),
        ("inputs.dry_run && 'x'", None),
        # needs.X.result and needs.X.outputs.Y read through N.
        ("needs.lite.outputs.engine_published == 'false'", True),
        # A lite that did not succeed answers false and never reads the output, which the
        # strict lookup would refuse.
        ("needs.lite.result == 'success' && needs.lite.outputs.unlisted", False),
        # `!=` stays a comparison; a lone `!` negates.
        ("github.event_name != 'workflow_dispatch'", True),
        ("!cancelled() && !inputs.dry_run", True),
    ],
)
def test_an_expression_answers_its_value(expression: str, value: object) -> None:
    assert expression_value(expression, CONTEXT) == value


def test_a_negated_comparison_differs_from_github() -> None:
    # GitHub reads `!a == b` as `(!a) == b`, false here; Python's `not` binds looser.
    assert expression_value("!inputs.release == 'x'", CONTEXT) is True


def test_a_loose_comparison_differs_from_github() -> None:
    # GitHub's `==` coerces null and '' to 0, so this is true there; Python's is strict.
    assert expression_value("inputs.dry_run == ''", CONTEXT) is False
