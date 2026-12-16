"""What a curator pass keeps of a namespace's findings: how many each rule counted.

A key is '<source>.<code>': the source is one of `SOURCES`, the code a finding code, a
check name or a worklist kind the server defines. The value holds no memory key, value,
sample, evidence, user, agent or reason text.
"""

from __future__ import annotations

from dataclasses import dataclass

# The reports a pass counts, in the order their keys are stored.
SOURCES: tuple[str, ...] = ("audit", "validate", "worklist", "knowledge")


@dataclass(frozen=True)
class Counts:
    """The counts of one pass."""

    # Each rule that ran, to its count; a rule with nothing to find holds 0.
    counts: dict[str, int]
    # The severity the report gave each `audit.`, `validate.` and `knowledge.` key; a
    # worklist kind has none.
    severity: dict[str, str]
    # The version of the rule behind each key of `counts`.
    rule_versions: dict[str, int]
    rules_run: list[str]
    # A rule that did not run, or the bare source name of a report that did not answer.
    # None of them has a key in `counts`: a rule that did not run is never stored as 0.
    rules_skipped: list[str]

    @property
    def complete(self) -> bool:
        """No rule was skipped."""
        return not self.rules_skipped
