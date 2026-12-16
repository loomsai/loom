"""The wire fixture the worker package's tests read is the turn ops' own schemas.

The worker package never imports the server, so its tests validate what the sync engine
sends against `source_worker/tests/fixtures/worker_ops.json`: the JSON Schema of each
op's input and output, without titles and descriptions. This test fails when that file
differs from the op models. Regenerate it for an intended change to an op:
``LOOM_UPDATE_WORKER_OPS_FIXTURE=1 python -m pytest tests/unit/test_source_worker_wire_fixture.py``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from server.knowledge.api.ops_source_worker import OPERATIONS

_FIXTURE = Path(__file__).parents[2] / "source_worker" / "tests" / "fixtures" / "worker_ops.json"


def _wire(schema: Any) -> Any:
    """`schema` without its prose: a schema's `title` and `description` are strings, and
    a property of either name is an object."""
    if isinstance(schema, list):
        return [_wire(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    return {
        key: _wire(value)
        for key, value in schema.items()
        if not (key in ("title", "description") and isinstance(value, str))
    }


def _schemas() -> str:
    schemas = {
        op.name: {
            "input": _wire(op.input_model.model_json_schema()),
            "output": _wire(op.output_model.model_json_schema()),
        }
        for op in OPERATIONS
    }
    return json.dumps(schemas, indent=2, sort_keys=True) + "\n"


def test_the_worker_wire_fixture_is_the_turn_ops_schemas() -> None:
    expected = _schemas()
    if os.environ.get("LOOM_UPDATE_WORKER_OPS_FIXTURE") == "1":
        _FIXTURE.write_text(expected)
    assert _FIXTURE.read_text() == expected, (
        "source_worker/tests/fixtures/worker_ops.json differs from the turn ops' models; "
        "regenerate it with LOOM_UPDATE_WORKER_OPS_FIXTURE=1"
    )
