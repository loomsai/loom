"""The `knowledge.legal_hold.*` operation declarations; their wire models are in
`models_legal_holds`. Every op is a namespace admin's: the transport checks admin on
`namespace` (an org admin passes), and `list` checks the rest of the namespaces it
names. No op skips the namespace gate: an org-level gate would refuse an admin whose
role comes from a namespace grant."""

from __future__ import annotations

from server.knowledge.api.models_legal_holds import (
    KnowledgeLegalHoldGetInput,
    KnowledgeLegalHoldGetOutput,
    KnowledgeLegalHoldListInput,
    KnowledgeLegalHoldListOutput,
    KnowledgeLegalHoldPlaceInput,
    KnowledgeLegalHoldPlaceOutput,
    KnowledgeLegalHoldReleaseInput,
    KnowledgeLegalHoldReleaseOutput,
    KnowledgeLegalHoldUpdateInput,
    KnowledgeLegalHoldUpdateOutput,
)
from server.knowledge.app.legal_holds import (
    handle_knowledge_legal_hold_get,
    handle_knowledge_legal_hold_list,
    handle_knowledge_legal_hold_place,
    handle_knowledge_legal_hold_release,
    handle_knowledge_legal_hold_update,
    place_audit_subject,
    release_audit_subject,
    update_audit_subject,
)
from server.operations.base import Operation, Role

# Not idempotent: each call takes the next hold number. The audit subject carries counts
# and the hold id, never the matter or an address: the audit log outlives an erasure.
knowledge_legal_hold_place = Operation(
    name="knowledge.legal_hold.place",
    maturity="experimental",
    input_model=KnowledgeLegalHoldPlaceInput,
    output_model=KnowledgeLegalHoldPlaceOutput,
    handler=handle_knowledge_legal_hold_place,
    idempotent=False,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=place_audit_subject,
)
# Destructive: removing a target lets the documents it preserved be deleted again.
knowledge_legal_hold_update = Operation(
    name="knowledge.legal_hold.update",
    maturity="experimental",
    input_model=KnowledgeLegalHoldUpdateInput,
    output_model=KnowledgeLegalHoldUpdateOutput,
    handler=handle_knowledge_legal_hold_update,
    idempotent=False,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=update_audit_subject,
    destructive=True,
)
knowledge_legal_hold_release = Operation(
    name="knowledge.legal_hold.release",
    maturity="experimental",
    input_model=KnowledgeLegalHoldReleaseInput,
    output_model=KnowledgeLegalHoldReleaseOutput,
    handler=handle_knowledge_legal_hold_release,
    idempotent=False,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=release_audit_subject,
    destructive=True,
)
knowledge_legal_hold_list = Operation(
    name="knowledge.legal_hold.list",
    maturity="experimental",
    input_model=KnowledgeLegalHoldListInput,
    output_model=KnowledgeLegalHoldListOutput,
    handler=handle_knowledge_legal_hold_list,
    idempotent=True,
    required_role=Role.ADMIN,
)
knowledge_legal_hold_get = Operation(
    name="knowledge.legal_hold.get",
    maturity="experimental",
    input_model=KnowledgeLegalHoldGetInput,
    output_model=KnowledgeLegalHoldGetOutput,
    handler=handle_knowledge_legal_hold_get,
    idempotent=True,
    required_role=Role.ADMIN,
)

OPERATIONS: list[Operation] = [
    knowledge_legal_hold_place,
    knowledge_legal_hold_update,
    knowledge_legal_hold_release,
    knowledge_legal_hold_list,
    knowledge_legal_hold_get,
]
