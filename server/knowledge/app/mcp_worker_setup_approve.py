"""Set or revoke a collection's approval of one provisioned worker profile."""

from server.knowledge.api.models_worker_setup import WorkerApproveInput, WorkerApproveOutput
from server.knowledge.app.mcp_worker_approval import (
    ApprovalChange,
    WorkerApprovalStale,
    WorkerSetupRefused,
    WorkerSetupUnavailable,
    apply_worker_approval,
)
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.store import pg_mcp_worker_approvals as approvals


async def handle_worker_approve(input: WorkerApproveInput) -> WorkerApproveOutput:
    expected = int(input.expected_generation)
    modes = 0
    for mode in input.modes:
        modes |= approvals.MODE_BITS[mode]
    key = approvals.ApprovalKey(input.org, input.namespace, input.worker_id, input.profile_digest)
    change = ApprovalChange(key, expected, modes, input.team_access)
    try:
        saved = await apply_worker_approval(change, routes=current_routes())
    except WorkerSetupUnavailable:
        return WorkerApproveOutput(status="unavailable")
    except WorkerApprovalStale:
        return WorkerApproveOutput(status="stale")
    except WorkerSetupRefused:
        return WorkerApproveOutput(status="denied")
    return WorkerApproveOutput(status="ok", approval_generation=str(saved.generation))
