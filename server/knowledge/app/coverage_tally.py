"""The readable copies one answer's reads left out, counted for its coverage.

An op that answers with coverage opens one tally around its reads (`collect`); every
read under it, in the tasks it starts too, adds the addresses it withheld for a reason
(`add_withheld`), and the answer counts each address once a reason
(`Tally.counts`). Outside an open tally a read counts nothing, and a statement that only
counts is not sent (`counting`). Only what the caller could read is added: a copy whose
access list excludes the caller is counted nowhere.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from server.core.read_envelope import WithheldReason

# A withheld copy: its namespace and address.
Address = tuple[str, str]


@dataclass
class Tally:
    """The addresses an answer's reads withheld, by reason."""

    withheld: dict[WithheldReason, set[Address]] = field(default_factory=dict)

    def counts(self) -> dict[WithheldReason, int]:
        """How many distinct addresses were withheld, by reason; a reason with none is
        left out."""
        return {reason: len(held) for reason, held in self.withheld.items() if held}


_tally: ContextVar[Tally | None] = ContextVar("loom_coverage_tally", default=None)


@contextmanager
def collect(tally: Tally | None = None) -> Iterator[Tally]:
    """Count what the reads inside the block withhold into `tally`, a new one when None,
    and yield it: an answer whose reads run apart counts them into one tally. A task
    started inside shares it: a task copies the context, and the tally is one object."""
    tally = Tally() if tally is None else tally
    token = _tally.set(tally)
    try:
        yield tally
    finally:
        _tally.reset(token)


def counting() -> bool:
    """Whether a tally is open: what a read withholds is counted."""
    return _tally.get() is not None


def add_withheld(reason: WithheldReason, addresses: Iterable[Address]) -> None:
    """Count `addresses` withheld for `reason`; nothing without an open tally."""
    tally = _tally.get()
    if tally is not None:
        tally.withheld.setdefault(reason, set()).update(addresses)


def withheld() -> dict[WithheldReason, int]:
    """The open tally's counts so far; {} without one."""
    tally = _tally.get()
    return tally.counts() if tally is not None else {}
