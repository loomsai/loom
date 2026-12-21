"""Wire models of upstream notes: what a read says about a row whose upstream changed
after the row was written or last confirmed (`server.memory.domain.upstream`)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, SerializerFunctionWrapHandler, model_serializer

from server.core.content_tag import CONTENT
from server.memory.domain.record_kinds import SetAsideReason

Relation = Literal["depends_on", "derived_from"]
ChangeKind = Literal[
    "revised", "superseded", "retired", "expired", "refuted", "set_aside", "reinstated"
]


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


class UpstreamCause(BaseModel):
    """What made an upstream row refuted or set aside."""

    # experiment: an experiment's evidence refuted it; writer: its writer stated it refuted;
    # set_aside: it was set aside.
    kind: Literal["experiment", "writer", "set_aside"]
    # The experiment's key, for kind experiment; '' otherwise.
    experiment_key: str = ""
    # Why it was set aside, for kind set_aside: priority, constraint, scope, premise or other.
    reason: SetAsideReason | None = None
    # The note it was set aside with; '' for none.
    note: Annotated[str, CONTENT] = ""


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
    # successor when one is live and readable; expired: its expiry or stated end passed;
    # refuted: the hypothesis was refuted; set_aside: the row was set aside; reinstated: it
    # is no longer refuted or set aside, and the served row is set aside with reason
    # premise and this row's key as its note.
    change: ChangeKind
    changed_at: datetime
    # Who made the change; null for retired and expired, which name no writer.
    changed_by: str | None = None
    # Under refuted and set_aside, what refuted the row or why it was set aside; absent
    # under every other change.
    cause: UpstreamCause | None = None
    successor: SuccessorRef | None = None
    # The note's reference time: when the served row last stood behind its upstream (the
    # edge's write, the first write of its current text, its attestation, or when it was
    # set aside or refuted). Under refuted and set_aside, the state's own reference time:
    # the latest of the edge's term (the end of its write's second when it carries no
    # declaration or was written again since, else its declaration when the row's writer
    # made it, else the epoch, since a state that began before another person's edge
    # still counts) and the other times, each counted only from the declaration on.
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

    @model_serializer(mode="wrap")
    def _omit_unset_cause(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # A change with no cause answers the JSON a server without causes answers.
        data: dict[str, Any] = handler(self)
        if self.cause is None:
            data.pop("cause", None)
        return data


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
