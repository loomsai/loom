"""The live sources a `knowledge.search` names and what the answer says of each."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from server.core.input_bounds import ClosedModel


class LiveSourceRef(ClosedModel):
    """One connected source, by the namespace that holds it and its name."""

    # The namespace the source is registered in; `@me` is the end user's personal
    # collection. One the request does not read answers as a missing source.
    namespace: str = Field(min_length=1, max_length=256)
    # The source's name in that namespace, as `knowledge.source.list` shows it.
    name: str = Field(min_length=1, max_length=255)


class LiveSourceOutcome(BaseModel):
    """What happened to one named source, with the names as the request wrote them."""

    model_config = ConfigDict(extra="forbid")

    namespace: str
    name: str
    # `searched`: the source answered, with `hits` of its results in the section (0 =
    # it had none). `skipped`: Loom does not search it for this caller (`reason`).
    # `cut_off`: it was not asked, or its answer was dropped (`reason`). `unavailable`:
    # the search could not be made or confirmed; no cause is given. `rate_limited`: the
    # source's upstream budget refused the call, or the upstream answered with a rate
    # limit; no call is retried within the request. `not_found`: no such source in a
    # namespace the request reads.
    status: Literal["searched", "skipped", "unavailable", "rate_limited", "cut_off", "not_found"]
    # How many of the section's `results` came from this source.
    hits: int = Field(default=0, ge=0)
    # With `skipped`: `kind` (not a source with a live search), `owner` (another
    # person's connection), `inactive` (removed or not connected), `limit` (more
    # searchable sources were named than the deployment searches, or too many live
    # searches of the org were running). With `cut_off`: `hits` (earlier sources filled
    # the answer), `time` (this source was not searched or its hits not confirmed
    # before the time limit; other sources' hits may still be served). Empty otherwise.
    reason: Literal["", "kind", "owner", "inactive", "limit", "hits", "time"] = ""


class KnowledgeLiveHit(BaseModel):
    """One result a named source returned for this request; Loom stores none of it."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=1024)
    title: str = Field(max_length=1024)
    url: str = Field(min_length=1, max_length=4096)
    provider: Literal["gdrive", "notion", "linear"]
    # An excerpt of at most 200 characters; empty when the source gave none.
    content: str = Field(default="", max_length=200)
    # The source the hit came from, as the request named it.
    source: LiveSourceRef


class KnowledgeLiveResults(BaseModel):
    """The answer to a request's `live_sources`: the hits and one outcome per source."""

    model_config = ConfigDict(extra="forbid")

    # The hits, grouped by source in the request's order.
    results: list[KnowledgeLiveHit] = Field(default_factory=list)
    # One outcome per named source, in the request's order.
    sources: list[LiveSourceOutcome] = Field(default_factory=list, max_length=3)
    # Why no source was searched, when every outcome is `unavailable` for the request's
    # own sake: `not_declared` (the client did not declare session protection),
    # `not_served` (this deployment or this token serves no live search). Empty
    # otherwise.
    reason: Literal["", "not_declared", "not_served"] = ""
