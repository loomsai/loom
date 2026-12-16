"""The kind and state a row of development knowledge carries on `memory.get`,
`memory.get_by_id`, `memory.list`, `memory.search`, `memory.for_file`, `memory.stack`,
`context.pack` and `namespace.worklist`: a requirement, hypothesis or experiment row, and a
decision while it is set aside. The state is read from the row's own tags
(`record_kinds.state_of`), so serving it costs no statement, except on the worklist, which
reads its kind items' tags in one statement.

Its own module, imported by every model that serves it, as `models_trust` is.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict
from typing import Any

from pydantic import BaseModel, SerializerFunctionWrapHandler, model_serializer

from server.memory.domain import record_kinds
from server.memory.domain.record_kinds import Kind, SetAsideReason


class SetAside(BaseModel):
    # Why the row was set aside: priority, constraint, scope, premise or other.
    reason: SetAsideReason
    # The note given when it was set aside, one line of at most 300 characters; '' for none.
    note: str = ""
    # The UTC day it was set aside, YYYY-MM-DD; '' when none was recorded.
    on: str


class KindState(BaseModel):
    # The row's kind: requirement, hypothesis, experiment or decision.
    kind: Kind
    # hypothesis open, supported or refuted; experiment planned or done; decision proposed
    # or decided; '' for a requirement.
    status: str = ""
    # What set a hypothesis's status: an experiment's key, or `writer` for its writer's
    # stated status; '' otherwise.
    status_by: str = ""
    # The UTC day of the assessment that set the status, YYYY-MM-DD; '' when none did.
    status_on: str = ""
    # Present while the row is set aside; the status still holds beside it.
    set_aside: SetAside | None = None

    @classmethod
    def of(cls, state: record_kinds.State) -> KindState:
        aside = state.set_aside
        return cls(
            kind=state.kind,
            status=state.status,
            status_by=state.status_by,
            status_on=state.status_on,
            set_aside=None if aside is None else SetAside(**asdict(aside)),
        )


def kind_state(memory_type: str, tags: Iterable[str]) -> KindState | None:
    """The served field of a row read: None for a row of no kind, and for a decision that
    is not set aside, whose stage `stage` already serves."""
    state = record_kinds.state_of(memory_type, tags)
    if state is None or (state.kind == "decision" and state.set_aside is None):
        return None
    return KindState.of(state)


def without_unset_kind(data: dict[str, Any], row: BaseModel) -> dict[str, Any]:
    """`data`, a dump of `row`, without `kind_state` when `row` leaves it unset."""
    if getattr(row, "kind_state", None) is None:
        data.pop("kind_state", None)
    return data


class KindStateOptional(BaseModel):
    """`kind_state` on a model serving rows of every type, left out of the answer for a row
    of no kind. A model with a serializer of its own calls `without_unset_kind` (or
    `without_unset_trust`, which calls it); list this base last, after every base that
    brings a serializer: pydantic applies the first serializer in the MRO."""

    @model_serializer(mode="wrap")
    def _omit_unset_kind(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return without_unset_kind(handler(self), self)

    # The row's kind and state; left out for a row of no kind and for a decision that is
    # not set aside (its stage is `stage`).
    kind_state: KindState | None = None
