"""Where a search hit's copy came from (`synced_from`): for a hit of a document a
source's worker uploaded or an MCP worker source copied, the source, the document's id
at the host, when the copy was last checked and who uploaded it. The same sync state
says whether the copy's source is syncing, which the hit's use guidance serves.

It is filled from the documents the page of hits already read (`hit_documents`), so it
costs no document read of its own, and one read of the sync state of the sources the
copies name per namespace, in the org and namespace that store the hit's document. An
assigned source's copy is at an address `is_copy_address` accepts in the hit's namespace
and its state is under the source's name there; an MCP worker source's copy is in the
namespace's mirror at an address `resource_address` parses and its state is under the
mirror and the source's id. A page with no such hit reads no state: an imported document
at any other address, one a source's own sync wrote or one a writer declared, is no
worker's copy.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core.datetimes import utc_now
from server.knowledge.api.models_knowledge import _SearchHit, _SyncedFrom
from server.knowledge.app.search import ChunkHit
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.assigned_source import copy_source_id, is_copy_address
from server.knowledge.domain.mcp_identity import resource_address
from server.knowledge.domain.mcp_worker_source import WORKER_COPIES, copied_at
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, json_object
from server.knowledge.store import sources as store
from server.knowledge.store.documents import PageDocument
from server.observability import degradations

log = logging.getLogger(__name__)

# A hit as `knowledge.search` serves it, or a chunk as a search leg ranked it.
type Hit = _SearchHit | ChunkHit


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


@dataclass(frozen=True)
class _Copy[H: Hit]:
    """Where a hit's document that may be a worker's copy is stored, and for an MCP
    worker source's copy the source id and resource digest its address names."""

    hit: H
    namespace: str
    uri: str
    resource: tuple[str, str] | None = None

    def state_name(self, meta: dict[str, Any]) -> str:
        """The name the copy's sync state is kept under in `namespace`: an MCP worker
        source's id in its mirror, an assigned source's name in its namespace."""
        return self.resource[0] if self.resource else _text(meta.get("source_name"))

    def source_id(self) -> str:
        """The id of the source the copy's address names, which its sync state was
        written for."""
        return self.resource[0] if self.resource else copy_source_id(self.uri)

    def synced_at(self, detail: dict[str, Any] | None) -> str:
        """When the copy was last checked, from its source's sync state `detail`: for an
        MCP worker copy when its text last matched the worker's, for an assigned
        source's copy the source's last verified turn."""
        if detail is None:
            return ""
        if self.resource:
            return copied_at(detail, self.resource[1])
        return schedule.turn_state(detail).verified_at


def _copy_of[H: Hit](hit: H) -> _Copy[H] | None:
    """A mirrored hit's mirror row when its address is an MCP worker copy's, an assigned
    source's copy at the hit's own namespace and address, else None. A search hit keeps
    its mirror row as `_stored_at`, a chunk as `stored_at`."""
    if hit.source_class != "imported":
        return None
    stored_at = hit._stored_at if isinstance(hit, _SearchHit) else hit.stored_at
    if stored_at is not None:
        namespace, uri = stored_at
        resource = resource_address(uri)
        return _Copy(hit, namespace, uri, resource) if resource else None
    return _Copy(hit, hit.namespace, hit.source_uri) if is_copy_address(hit.source_uri) else None


async def _states(
    org: str, names: dict[str, set[tuple[str, str]]], digests: dict[str, dict[str, set[str]]]
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """The sync state detail of each `(namespace, name, source id)` that has one, `names`
    being each namespace's (name, source id) pairs; of an MCP worker source's copies map,
    only the entries of `digests` ({namespace: {name: digests}}). A state that cannot be
    read leaves its sources out, so their copies read as never checked."""
    found: dict[tuple[str, str, str], dict[str, Any]] = {}
    for namespace, wanted in names.items():
        entries = {name: {WORKER_COPIES: held} for name, held in digests.get(namespace, {}).items()}
        try:
            states = await store.read_states_by_id(org, namespace, wanted, entries=entries)
        except Exception as e:  # noqa: BLE001 — the hit is the answer; its age is left empty
            degradations.partial("knowledge", "synced_at_unread", e)
            log.warning("sync state unread: %s", type(e).__name__)
            continue
        for (name, source_id), state in states.items():
            found[namespace, name, source_id] = json_object(state["detail"])
    return found


async def _named[H: Hit](
    org: str, hits: Sequence[H], documents: Mapping[tuple[str, str], PageDocument]
) -> list[tuple[_Copy[H], dict[str, Any], dict[str, Any] | None]]:
    """Each of `hits` that reads a copy the sync wrote, with its document's metadata and
    its source's sync state detail (None when the state has no row or was not read): a
    live document of `documents` at the copy's address that the sync wrote and whose
    metadata names the host's document id. The states are read once per namespace that
    stores such a copy (in Postgres mode once more for each further source id a name
    there has, `store.read_states_by_id`), and not at all when there is none."""
    named = [
        (c, meta)
        for h in hits
        if (c := _copy_of(h)) is not None
        and (row := documents.get((c.namespace, c.uri))) is not None
        and row["actor"] == SYNC_WORKER_ACTOR
        and _text((meta := json_object(row["metadata"])).get("source_document_id"))
    ]
    if not named:
        return []
    names: dict[str, set[tuple[str, str]]] = {}
    digests: dict[str, dict[str, set[str]]] = {}
    for c, meta in named:
        if name := c.state_name(meta):
            names.setdefault(c.namespace, set()).add((name, c.source_id()))
            if c.resource:
                digests.setdefault(c.namespace, {}).setdefault(name, set()).add(c.resource[1])
    states = await _states(org, names, digests)
    return [
        (c, meta, states.get((c.namespace, c.state_name(meta), c.source_id()))) for c, meta in named
    ]


def _freshness(copy: _Copy[Any], detail: dict[str, Any] | None, now: datetime) -> str:
    return schedule.source_freshness(
        detail, worker_copy_digest=copy.resource[1] if copy.resource else None, now=now
    )


async def fill(
    org: str, hits: list[_SearchHit], documents: Mapping[tuple[str, str], PageDocument]
) -> None:
    """Set `synced_from` on each of `hits` that reads a copy a source's worker uploaded
    or an MCP worker source copied: a live document the sync wrote whose metadata names
    the host's document id. Each such hit also keeps whether its source is syncing
    (`_source_state`): `unknown` when its state has no row or was not read.
    `documents` holds the page's live documents by the
    `(namespace, source_uri)` that stores each; a document another actor wrote at a
    copy's address is no copy: only the sync's own row says where a copy came from."""
    now = utc_now()
    for c, meta, detail in await _named(org, hits, documents):
        c.hit.synced_from = _SyncedFrom(
            name=_text(meta.get("source_name")),
            document_id=_text(meta.get("source_document_id")),
            synced_at=c.synced_at(detail),
            uploaded_by=_text(meta.get("source_worker_subject")),
        )
        c.hit._source_state = _freshness(c, detail, now)


async def source_states(
    org: str, hits: Sequence[Hit], documents: Mapping[tuple[str, str], PageDocument]
) -> dict[tuple[str, str], str]:
    """Whether the source of each of `hits` that may be a worker's copy is syncing, by
    the `(namespace, source_uri)` that stores the hit's document: what `fill` keeps as
    `_source_state` for a copy the sync wrote, and '' for a hit whose document in
    `documents` is no such copy. A hit that can be no copy has no entry."""
    found = {(c.namespace, c.uri): "" for h in hits if (c := _copy_of(h)) is not None}
    now = utc_now()
    for c, _meta, detail in await _named(org, hits, documents):
        found[c.namespace, c.uri] = _freshness(c, detail, now)
    return found


__all__ = ["Hit", "fill", "source_states"]
