"""Wire models of upstream notes: what a read says about a row whose upstream changed
after the row was written or last confirmed (`server.memory.domain.upstream`)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

Relation = Literal["depends_on", "derived_from"]
ChangeKind = Literal["revised", "superseded", "retired", "expired"]


class SuccessorRef(BaseModel):
    """The live row that replaced a superseded or retired upstream row."""

    key: str
    memory_id: str
    agent: str
    user_id: str
    session_id: str


class KeepCallArguments(BaseModel):
    """The `memory.link` arguments that re-affirm one edge of the served row."""

    # The served row's namespace, so the call settles the edge where the row lives.
    namespace: str
    # The served row's key: the edge's dependent end.
    from_key: str
    # The upstream key, whole even where a printed label cut it.
    to_key: str
    relation: Relation
    reaffirm: Literal[True] = True
    # The key of the row that replaced the upstream, when that is another key: the call
    # moves the edge there.
    successor_key: str | None = None


class KeepCall(BaseModel):
    """A ready memory.link call that keeps the served row resting on its upstream.

    Send `op` and `arguments` as `loom_op` takes them, unchanged."""

    op: Literal["memory.link"] = "memory.link"
    arguments: KeepCallArguments


class UpstreamChange(BaseModel):
    """One changed upstream row on one edge of the row a read served."""

    # The changed upstream row: its key, id and writer identity.
    key: str
    memory_id: str
    agent: str
    user_id: str
    session_id: str
    # The edge's relation, from the served row to `key`.
    relation: Relation
    # revised: the row now holds another claim; superseded or retired: it left, naming its
    # successor when one is live and readable; expired: its expiry or stated end passed.
    change: ChangeKind
    changed_at: datetime
    # Who made the change; null for retired and expired, which name no writer.
    changed_by: str | None = None
    successor: SuccessorRef | None = None
    # The note's reference time: when the served row last stood behind its upstream (the
    # edge's write, the first write of its current text, or its attestation).
    since: datetime
    # The upstream version the served row stood behind, its write time and writer; null
    # for a row that was not live then. For a history read, never to print.
    version_then: str | None = None
    version_then_at: datetime | None = None
    version_then_by: str | None = None
    # The upstream row's current version.
    version_now: str | None = None
    # Other live rows at the served row's key, in the caller's read scope, written by
    # someone else, with an open note on the same edge: writing the edge again settles
    # theirs too.
    also_settles_other_writers: int = 0
    # The call that keeps the served row resting on this upstream, on the newest change of
    # each edge; null on the edge's other changes, which the one call settles too.
    keep_call: KeepCall | None = None


class SettledRow(BaseModel):
    """A row whose note a write cleared."""

    memory_id: str
    agent: str
    user_id: str
    session_id: str


class SettledNote(BaseModel):
    """An upstream change a write cleared on one edge, with every row it cleared it on."""

    upstream_key: str
    relation: Relation
    change: ChangeKind
    changed_at: datetime
    rows: list[SettledRow]


class NotLive(BaseModel):
    """An upstream key an edge was written to that has memory history but no live row."""

    key: str
    # The key of the live row that replaced it; null when nothing did.
    successor_key: str | None = None


class UpstreamFlag(BaseModel):
    """The newest upstream change of a search hit."""

    key: str
    change: ChangeKind
    changed_at: datetime
    # How many other upstreams of the row changed too.
    more: int = 0
