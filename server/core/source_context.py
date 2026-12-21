"""The registered source whose work runs now, for the ledger's `args['source_id']`.

A sync turn of one source runs inside `for_source`: its ClickHouse statements are
tagged `<operation> <turn id>`, the transport's `<op> <request id>` form, and its worker
ledger rows carry the turn id as `request_id` and the source as `args['source_id']`, so
`cost.summary` joins the turn's query-log CPU to the source. A request handler that
proves a source calls `note`, and its own ledger row carries the source. Request-scoped
and task-scoped, like the query tag.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from server.core import ch

# The prefix of a turn id, which tells a source turn's `request_id` from a request's.
TURN_ID_PREFIX = "st_"


@dataclass(frozen=True)
class SourceTurn:
    source_id: str
    # The query tag's id and the turn's ledger `request_id`: the prefix and 32 hex.
    turn_id: str


_current: ContextVar[SourceTurn | None] = ContextVar("loom_source_turn", default=None)
_noted: ContextVar[str] = ContextVar("loom_source_noted", default="")


@contextmanager
def for_source(source_id: str, *, operation: str) -> Iterator[SourceTurn]:
    """One turn of a source: its statements are tagged `<operation> <turn id>`. Entered
    inside the worker's identity (`set_worker_identity`), which would reset the tag."""
    turn = SourceTurn(source_id, f"{TURN_ID_PREFIX}{uuid.uuid4().hex}")
    token = _current.set(turn)
    try:
        with ch.query_tag(f"{operation} {turn.turn_id}"):
            yield turn
    finally:
        _current.reset(token)


def note(source_id: str) -> None:
    """The source the request in flight proved ('' clears): its ledger row carries it."""
    _noted.set(source_id)


def current() -> SourceTurn | None:
    """The source turn in flight, or None."""
    return _current.get()


def ledger_args() -> dict[str, str]:
    """`{'source_id': ...}` of the turn in flight, else of the request's note; {} for
    work of no source."""
    turn = _current.get()
    source_id = turn.source_id if turn is not None else _noted.get()
    return {"source_id": source_id} if source_id else {}
