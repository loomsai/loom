"""Every read-only op of the surface census has a parity vector, and every vector is a
call its op accepts with the answer the op gives, or the refusal the op gives where the test
deployment cannot hold what the op reads; a read above the viewer floor is refused at the
role gate, since every leg reads with a viewer token (`tests/read_parity.py`)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport.gates import ROLE_REFUSAL_CODE
from tests.read_parity import IDENTITY, ROOT, resolves, vectors

CENSUS = ROOT / "tests" / "unit" / "new_op_roles.json"
VECTORS = vectors()
ANSWERED = {"op", "request", "answer", "volatile"}
REFUSED = {"op", "request", "refusal"}


def _names(model: Any) -> set[str]:
    """The keys a model's JSON holds: each field's alias, else its name."""
    return {f.serialization_alias or f.alias or name for name, f in model.model_fields.items()}


def test_every_read_only_census_op_has_a_vector() -> None:
    census = json.loads(CENSUS.read_text(encoding="utf-8"))
    read_only = {
        row["op"]
        for row in census
        if (op := OPERATIONS_BY_NAME.get(row["op"])) is not None and op.read_only
    }
    assert sorted(read_only - VECTORS.keys()) == []


@pytest.mark.parametrize("stem", list(VECTORS))
def test_the_vector_is_a_call_its_op_answers(stem: str) -> None:
    vector = VECTORS[stem]
    assert vector.keys() in (ANSWERED, REFUSED), sorted(vector)
    assert vector["op"] == stem
    op = OPERATIONS_BY_NAME.get(stem)
    assert op is not None, f"{stem} is not a registered op"
    if not op.read_only:
        assert op.idempotent and op.required_role > Role.VIEWER, f"{stem} is not a read"
        assert vector.get("refusal", {}).get("code") == ROLE_REFUSAL_CODE, (
            f"{stem} needs more than a viewer: its vector is the role gate's refusal"
        )

    request = vector["request"]
    op.input_model.model_validate(request)
    assert sorted(request.keys() - _names(op.input_model)) == []
    declared = IDENTITY.keys() & _names(op.input_model)
    assert {k: request.get(k) for k in declared} == {k: IDENTITY[k] for k in declared}

    if "refusal" in vector:
        refusal = vector["refusal"]
        assert refusal.keys() == {"status", "code", "why"}
        assert 400 <= refusal["status"] < 600 and refusal["code"] and refusal["why"].strip()
        return
    answer = vector["answer"]
    op.output_model.model_validate(answer)
    assert sorted(answer.keys() - _names(op.output_model)) == []
    assert [p for p in vector["volatile"] if not resolves(answer, p)] == []
