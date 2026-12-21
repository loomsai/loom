"""Operations over the wire models in `server.memory.api.models_instructions`."""

from __future__ import annotations

from typing import Any

from server.memory.api.models_instructions import (
    InstructionsPlanInput,
    InstructionsPlanOutput,
    InstructionsSyncInput,
    InstructionsSyncOutput,
)
from server.memory.app.instructions import handle_instructions_sync, normalise_repo
from server.memory.app.instructions_plan import handle_instructions_plan
from server.operations.base import Operation, Role


def _sync_audit_subject(
    input: InstructionsSyncInput, out: InstructionsSyncOutput
) -> dict[str, Any]:
    """Counts only: `loom.audit_log` outlives erasures, so it never holds the markers or
    the remote URL (which may carry a credential)."""
    return {
        "repo": normalise_repo(input.repo),
        "commit": input.commit,
        "markers": len(input.markers),
        "declined": len(input.declined),
        "kept": len(input.kept),
        "undeclined": len(input.undeclined),
        "applied": out.applied,
        "rows": out.present + out.declined + out.kept + out.undeclined,
    }


# The handler authorizes each namespace it records in, at WRITER, and resolves markers only
# there: the op names no single namespace for the transport to check (`row_scoped`). The
# transport asks only for VIEWER, so a token that reads but writes nowhere (a CI key given
# viewer) is answered `not_writable` naming the namespace, not refused before the handler.
# No stored answer (`replays`): the handler admits the caller on each namespace the call
# lists and notes no single one a repeat could be checked on, so a repeat runs and is
# admitted again. A reference equal to the stored one is not written twice.
memory_instructions_sync = Operation(
    name="memory.instructions_sync",
    input_model=InstructionsSyncInput,
    output_model=InstructionsSyncOutput,
    handler=handle_instructions_sync,
    idempotent=True,
    replays=False,
    required_role=Role.VIEWER,
    maturity="experimental",
    audit=True,
    writes=True,
    audit_subject=_sync_audit_subject,
    skip_namespace_authz=True,
    row_scoped=True,  # The handler authorizes each namespace it names
)


# A read: the plan writes nothing, and the client applies its edits. It carries the
# working tree's instruction files (`session_content`), so it is never audited. The handler
# authorizes each namespace it reads, at VIEWER (`row_scoped`).
memory_instructions_plan = Operation(
    name="memory.instructions_plan",
    input_model=InstructionsPlanInput,
    output_model=InstructionsPlanOutput,
    handler=handle_instructions_plan,
    idempotent=True,
    required_role=Role.VIEWER,
    maturity="experimental",
    audit=False,
    writes=False,
    session_content=True,
    skip_namespace_authz=True,
    row_scoped=True,  # The handler authorizes each namespace it names
)
