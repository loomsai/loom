"""Operations a collection sets up source workers with: an administrator's profile list
and approval, a member's list of approved profiles, link of their own worker account and
link of that account to a team worker source, the unlink of a reader, a member's read
of what the server behind their own account supports, a member's disconnect of their
own account, and a writer's listing of that account's resources and preview and
registration of a worker source on it."""

from server.knowledge.api.models_worker_setup import (
    WorkerAccountsInput,
    WorkerAccountsOutput,
    WorkerApproveInput,
    WorkerApproveOutput,
    WorkerCapabilitiesInput,
    WorkerCapabilitiesOutput,
    WorkerDisconnectInput,
    WorkerDisconnectOutput,
    WorkerEnrollInput,
    WorkerEnrollOutput,
    WorkerLinkInput,
    WorkerLinkOutput,
    WorkerPreviewInput,
    WorkerPreviewOutput,
    WorkerProfilesInput,
    WorkerProfilesOutput,
    WorkerRegisterInput,
    WorkerRegisterOutput,
    WorkerResourcesInput,
    WorkerResourcesOutput,
    WorkerUnlinkInput,
    WorkerUnlinkOutput,
)
from server.knowledge.app.mcp_worker_setup_accounts import handle_worker_accounts
from server.knowledge.app.mcp_worker_setup_approve import handle_worker_approve
from server.knowledge.app.mcp_worker_setup_capabilities import handle_worker_capabilities
from server.knowledge.app.mcp_worker_setup_disconnect import handle_worker_disconnect
from server.knowledge.app.mcp_worker_setup_enroll import handle_worker_enroll
from server.knowledge.app.mcp_worker_setup_link import handle_worker_link, handle_worker_unlink
from server.knowledge.app.mcp_worker_setup_preview import handle_worker_preview
from server.knowledge.app.mcp_worker_setup_profiles import handle_worker_profiles
from server.knowledge.app.mcp_worker_setup_register import handle_worker_register
from server.knowledge.app.mcp_worker_setup_resources import handle_worker_resources
from server.operations.base import PUBLISHER_WAIT_TIMEOUT_S, Operation, Role

knowledge_source_worker_profiles = Operation(
    name="knowledge.source.worker_profiles",
    input_model=WorkerProfilesInput,
    output_model=WorkerProfilesOutput,
    handler=handle_worker_profiles,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=False,
    maturity="experimental",
)

# Not idempotent: a retry after a lost answer reads `stale`, since the first call moved
# the generation it names.
knowledge_source_worker_approve = Operation(
    name="knowledge.source.worker_approve",
    input_model=WorkerApproveInput,
    output_model=WorkerApproveOutput,
    handler=handle_worker_approve,
    idempotent=False,
    required_role=Role.ADMIN,
    audit=True,
    maturity="experimental",
)

# A viewer, as for `worker_enroll`: it reads only the collection's active approvals
# within the provision and the caller's own account rows. Though it writes nothing, it
# refuses a token whose write scope leaves the namespace out, as the link it serves does:
# a caller who cannot link an account there has no use for the list.
knowledge_source_worker_accounts = Operation(
    name="knowledge.source.worker_accounts",
    input_model=WorkerAccountsInput,
    output_model=WorkerAccountsOutput,
    handler=handle_worker_accounts,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    maturity="experimental",
)

# A viewer, as for the live read the linked account serves: the link writes only the
# caller's own account row. Not idempotent: a retry while the first call still runs
# answers `overloaded`, since that call's challenge is live. `replays=False`: its
# `overloaded` and `timeout` answers ask for a retry, which a stored answer would refuse.
knowledge_source_worker_enroll = Operation(
    name="knowledge.source.worker_enroll",
    input_model=WorkerEnrollInput,
    output_model=WorkerEnrollOutput,
    handler=handle_worker_enroll,
    idempotent=False,
    required_role=Role.VIEWER,
    audit=True,
    maturity="experimental",
    replays=False,
)

# A viewer, as for the live read the link serves: it writes only the caller's own link
# row. Not idempotent: a link written again over an unlink moves its generation.
# `replays=False`: its `overloaded` answer asks for a retry, which a stored answer would
# refuse.
knowledge_source_worker_link = Operation(
    name="knowledge.source.worker_link",
    input_model=WorkerLinkInput,
    output_model=WorkerLinkOutput,
    handler=handle_worker_link,
    idempotent=False,
    required_role=Role.VIEWER,
    audit=True,
    maturity="experimental",
    replays=False,
)

# A viewer for their own link, an administrator for another reader's: the handler checks
# the role the named reader needs. Idempotent: the answer is the same once no link is
# left, whether or not this call removed it.
knowledge_source_worker_unlink = Operation(
    name="knowledge.source.worker_unlink",
    input_model=WorkerUnlinkInput,
    output_model=WorkerUnlinkOutput,
    handler=handle_worker_unlink,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=True,
    maturity="experimental",
)

# A viewer, as for the enrollment it ends: it revokes only the caller's own account rows.
# Idempotent: once no account is active the answer is the same, and a call that answered
# `pending` is completed by a new call, which asks the worker again.
knowledge_source_worker_disconnect = Operation(
    name="knowledge.source.worker_disconnect",
    input_model=WorkerDisconnectInput,
    output_model=WorkerDisconnectOutput,
    handler=handle_worker_disconnect,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=True,
    maturity="experimental",
)

# A viewer, as for the list of the caller's own accounts: it reads that account through
# the worker and writes nothing, so it is a read and the replay store keeps no answer. Not
# marked as text of a private source: the answer is eight closed words, and the arguments
# are the opaque ids `worker_accounts` answers.
knowledge_source_worker_capabilities = Operation(
    name="knowledge.source.worker_capabilities",
    input_model=WorkerCapabilitiesInput,
    output_model=WorkerCapabilitiesOutput,
    handler=handle_worker_capabilities,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    maturity="experimental",
)

# A writer, as the registration the listing serves: it reads the caller's own account
# through the worker and stores nothing, so a retry is safe. `replays=False`: the
# answer, ids and titles of a private source, is kept nowhere, the replay store included.
knowledge_source_worker_resources = Operation(
    name="knowledge.source.worker_resources",
    input_model=WorkerResourcesInput,
    output_model=WorkerResourcesOutput,
    handler=handle_worker_resources,
    idempotent=True,
    required_role=Role.WRITER,
    audit=False,
    maturity="experimental",
    retains_no_payload=True,
    replays=False,
)

# A writer, as `knowledge.source.add` needs for a source on the caller's own account:
# the preview is the registration's first half and spends the worker's checks, so the
# caller who cannot register gets nothing from it. `replays=False`, so no answer is
# cached: every call runs the proof again, and its evidence is only what it returns. A
# second proof on the same worker in this process answers `overloaded`. Not idempotent:
# its 5xx answers are `retryable: false` and SDKs do not retry it on their own, though it
# writes nothing: a caller previews again when it chooses.
knowledge_source_worker_preview = Operation(
    name="knowledge.source.worker_preview",
    input_model=WorkerPreviewInput,
    output_model=WorkerPreviewOutput,
    handler=handle_worker_preview,
    idempotent=False,
    required_role=Role.WRITER,
    audit=False,
    maturity="experimental",
    client_timeout_s=PUBLISHER_WAIT_TIMEOUT_S,  # the proof runs inline, up to proof_seconds
    replays=False,
)

# Not idempotent: a retry after a lost answer reads `name_taken`, since the first call
# registered the name. A replacement's retry is answered as its first call.
# `replays=False`: its `overloaded` answer asks for a retry, which a stored answer would
# refuse.
knowledge_source_worker_register = Operation(
    name="knowledge.source.worker_register",
    input_model=WorkerRegisterInput,
    output_model=WorkerRegisterOutput,
    handler=handle_worker_register,
    idempotent=False,
    required_role=Role.WRITER,
    audit=True,
    maturity="experimental",
    replays=False,
)

OPERATIONS = [
    knowledge_source_worker_profiles,
    knowledge_source_worker_approve,
    knowledge_source_worker_accounts,
    knowledge_source_worker_enroll,
    knowledge_source_worker_link,
    knowledge_source_worker_unlink,
    knowledge_source_worker_disconnect,
    knowledge_source_worker_capabilities,
    knowledge_source_worker_resources,
    knowledge_source_worker_preview,
    knowledge_source_worker_register,
]
