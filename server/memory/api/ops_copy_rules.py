"""A namespace's copy rules: saved criteria for copying memories from another namespace
of the org. A person saves one; the destination's viewers list them, its writers preview
what one would propose, and its owner runs it, as does a service account once the owner
consented to a schedule."""

from server.memory.api.models_copy_rules import (
    MemoryCopyRuleDeleteInput,
    MemoryCopyRuleDeleteOutput,
    MemoryCopyRuleListInput,
    MemoryCopyRuleListOutput,
    MemoryCopyRuleRunInput,
    MemoryCopyRuleRunOutput,
    MemoryCopyRuleSetInput,
    MemoryCopyRuleSetOutput,
)
from server.memory.app.copy_rules import (
    handle_copy_rule_delete,
    handle_copy_rule_list,
    handle_copy_rule_run,
    handle_copy_rule_set,
    run_audit_subject,
)
from server.operations.base import Operation, Role

memory_copy_rule_set = Operation(
    name="memory.copy_rule.set",
    maturity="experimental",
    input_model=MemoryCopyRuleSetInput,
    output_model=MemoryCopyRuleSetOutput,
    handler=handle_copy_rule_set,
    # A retry of a save that landed finds its own body stored and writes nothing.
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
)
memory_copy_rule_list = Operation(
    name="memory.copy_rule.list",
    maturity="experimental",
    input_model=MemoryCopyRuleListInput,
    output_model=MemoryCopyRuleListOutput,
    handler=handle_copy_rule_list,
    idempotent=True,
    required_role=Role.VIEWER,
)
memory_copy_rule_delete = Operation(
    name="memory.copy_rule.delete",
    maturity="experimental",
    input_model=MemoryCopyRuleDeleteInput,
    output_model=MemoryCopyRuleDeleteOutput,
    handler=handle_copy_rule_delete,
    # A repeat finds the tombstone and answers `deleted: false`.
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
)
memory_copy_rule_run = Operation(
    name="memory.copy_rule.run",
    maturity="experimental",
    input_model=MemoryCopyRuleRunInput,
    output_model=MemoryCopyRuleRunOutput,
    handler=handle_copy_rule_run,
    # Not idempotent: a repeat finds the first call's proposals, answers `applied: 0` and
    # replaces the rule's last run with its own, so neither the repeat's answer nor the
    # rule's last run says what the first call proposed. A resend under the same
    # idempotency key gets the first call's answer.
    idempotent=False,
    required_role=Role.WRITER,
    # The counts, and for a run that wrote the key, id and hash of each proposal.
    audit=True,
    audit_subject=run_audit_subject,
)
OPERATIONS = [
    memory_copy_rule_set,
    memory_copy_rule_list,
    memory_copy_rule_delete,
    memory_copy_rule_run,
]
