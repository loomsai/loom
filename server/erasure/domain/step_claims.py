"""The holder an erasure step names when it takes a claim, and the failure of a step that
found one taken, which the saga judges by who holds it. Pure."""

from __future__ import annotations

from server.core.errors import BackendUnavailableError

# What a step's holder starts with (`erasure/<erasure_id>/<process>`). Any other holder is
# a process's own (`leases.default_holder`, `<host>:<pid>:<nonce>`), and a host name holds
# no `/`, so it never starts this way.
_PREFIX = "erasure/"


def step_holder(saga: str, process: str) -> str:
    """The holder of a claim a step of `saga` (the erasure id; '' outside a saga) takes
    from `process`."""
    return f"{_PREFIX}{saga}/{process}"


class StepClaimBusy(BackendUnavailableError):
    """A claim an erasure step needs stayed taken past the step's wait, judged by
    `holder`, who held it at the step's last read. `by_erasure`: another erasure's step
    holds it, for as long as its own statements run. `same_saga`: that step is another
    run of this step's own saga, still working, so the run that raised leaves the saga's
    row to it. With no holder, no one claim is named: a user's documents step raises it
    when document writes stored the user's name again after its last rewrite, and the
    saga counts the attempt."""

    def __init__(self, message: str, *, holder: str | None, saga: str) -> None:
        super().__init__(message)
        self.by_erasure = bool(holder and holder.startswith(_PREFIX))
        self.same_saga = bool(saga and holder and holder.startswith(step_holder(saga, "")))
