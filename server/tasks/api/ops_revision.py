"""The `run.revision_runs` and `run.compare_revisions` operation declarations; their
wire models are in `models_revision`."""

from __future__ import annotations

from server.operations.base import Operation, Role
from server.tasks.api.models_revision import (
    RunCompareRevisionsInput,
    RunCompareRevisionsOutput,
    RunRevisionRunsInput,
    RunRevisionRunsOutput,
)
from server.tasks.app.revision_compare import handle_run_compare_revisions
from server.tasks.app.revision_runs import handle_run_revision_runs

run_revision_runs = Operation(
    name="run.revision_runs",
    maturity="experimental",
    input_model=RunRevisionRunsInput,
    output_model=RunRevisionRunsOutput,
    handler=handle_run_revision_runs,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

run_compare_revisions = Operation(
    name="run.compare_revisions",
    maturity="experimental",
    input_model=RunCompareRevisionsInput,
    output_model=RunCompareRevisionsOutput,
    handler=handle_run_compare_revisions,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

OPERATIONS: list[Operation] = [run_revision_runs, run_compare_revisions]
