"""The survivor invariant of mined decisions (docs/architecture/decision-lineage.md)
over worlds of documents, each holding one section the fake model mines one decision
from.

The backfill: the extractor mines six documents, their edges are dropped, as a build
without lineage leaves its rows, then each decision is frozen one way or left as it is,
and some documents are deleted, in the order a fixed seed draws. Every frozen decision
whose document is gone gets a `kept` edge with the reason it is frozen, and every other
decision a `live` one.

The cascade: deletes, a move, restores, an older build's delete, privacy removals (of a
live document, of a deleted one, of a held one once released, and of the first document
a key was mined from), pins, a confirm, an unpin and a person's restores, then every
document removed. After each step the cascade runs until a pass does nothing, and four
invariants hold:

1. the served unfrozen decisions are those mined from the live documents, less the keys
   purged for a privacy removal;
2. a frozen decision is served, every own edge of one whose document is gone is `kept`
   with its reason, and every edge with a privacy cause holds no quote;
3. a key with an edge at a document removed for privacy has no row, in any status or
   tombstoned, unless it is served and frozen, and a purged key's edges are `deleted`
   with no quote;
4. a decision a document restore brought back is served under its old id.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import random
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.knowledge.domain.removals import PRIVACY_CAUSES
from server.memory.domain.lineage import DECIDABLE_STATUSES, EXTRACTOR_AGENT
from tests.integration import _lineage as lineage
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "lineage-world"
SEED = 7


@dataclass(frozen=True)
class Document:
    uri: str
    freeze: str  # how its decision is frozen; '' left as the extractor wrote it
    gone: bool  # deleted before the backfill
    kept_by: str  # the reason the frozen rule reads, or ''


# A recorded outcome rewrites the decision's text, so its author is the one who recorded
# it: the frozen rule reads the row as edited before it reads the outcome.
WORLD = (
    Document("world/pinned.md", "pinned", True, "pinned"),
    Document("world/attested.md", "attested", True, "attested"),
    Document("world/edited.md", "edited", True, "edited"),
    Document("world/outcome.md", "outcome", True, "edited"),
    Document("world/plain.md", "", True, ""),
    Document("world/attested-live.md", "attested", False, ""),
)


def _text(i: int) -> str:
    return (
        f"# Service {i}\n\n## Cache {i}\n\n"
        f"Service {i} keeps its cache for {i + 2} minutes. "
        "A longer cache served stale prices during the sale.\n"
    )


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    from server.core.ch import get_client
    from server.settings import Settings, settings

    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("lineage-world")


async def _check(org: str, keys: dict[str, str], step: str) -> list[int]:
    """The invariant over the world after `step`; the edge versions."""
    rows = await lineage.rows(org, NS)
    edges = {e["memory_key"]: e for e in await lineage.edges(org, namespace=NS)}
    assert set(edges) == set(keys.values()), step
    for doc in WORLD:
        key = keys[doc.uri]
        edge = edges[key]
        assert edge["memory_id"] == rows[key]["memory_id"], (step, doc)
        want = ("kept", doc.kept_by, "unknown") if doc.gone and doc.kept_by else ("live", "", "")
        assert (edge["state"], edge["kept_by"], edge["cause"]) == want, (step, doc)
    return [int(e["version"]) for e in edges.values()]


async def test_the_backfill_keeps_exactly_the_frozen_decisions_whose_document_is_gone(
    org: str,
) -> None:
    keys: dict[str, str] = {}
    for i, doc in enumerate(WORLD):
        await lineage.add(org, NS, doc.uri, _text(i))
        (keys[doc.uri],) = await lineage.mine(org, NS, doc.uri)
    await lineage.forget_edges(org)
    rows = await lineage.rows(org, NS)

    steps: list[tuple[str, Callable[[], Awaitable[None]]]] = []
    for doc in WORLD:
        key = keys[doc.uri]
        if doc.freeze:
            steps.append(
                (
                    f"freeze {doc.uri} {doc.freeze}",
                    _bind(lineage.freeze, org, NS, key, rows[key]["memory_id"], doc.freeze),
                )
            )
        if doc.gone:
            steps.append((f"delete {doc.uri}", _bind(lineage.delete, org, NS, doc.uri)))
    random.Random(SEED).shuffle(steps)
    for _name, step in steps:
        await step()
    order = ", ".join(name for name, _ in steps)

    assert await lineage.backfill(org, NS) == len(WORLD), order
    versions = await _check(org, keys, f"backfill after {order}")
    assert await lineage.backfill(org, NS) == 0, order
    assert await _check(org, keys, "a second backfill") == versions


def _bind(call: Callable[..., Awaitable[None]], *args: Any) -> Callable[[], Awaitable[None]]:
    async def bound() -> None:
        await call(*args)

    return bound


@dataclass
class Model:
    """What the cascade steps did, as the invariants read it."""

    key_of: dict[str, str] = field(default_factory=dict)  # document -> the key mined from it
    own: dict[str, str] = field(default_factory=dict)  # key -> its current row's document
    ids: dict[str, str] = field(default_factory=dict)  # key -> its current row's id
    live: set[str] = field(default_factory=set)
    private: set[str] = field(default_factory=set)  # documents removed for privacy
    frozen: dict[str, str] = field(default_factory=dict)  # key -> the reason it is kept
    purged: set[str] = field(default_factory=set)
    restored: set[str] = field(default_factory=set)  # keys a document restore brought back


async def _cascade(org: str) -> None:
    """Cascade passes until one does nothing, as the lineage worker runs them; a purge
    whose versions mutation is still running is done by a later pass."""
    from server.memory.app import decision_cascade

    for _ in range(30):
        await lineage.projected(org, NS)
        counts: Counter[str] = Counter()
        await decision_cascade.cascade_namespace(org, NS, [NS], counts)
        if not +counts:
            return
        await asyncio.sleep(0.5)
    raise AssertionError(f"the cascade never settled: {counts}")


def _served(row: dict[str, Any] | None) -> bool:
    return row is not None and row["tombstoned_at"] is None and row["status"] in DECIDABLE_STATUSES


async def _invariants(org: str, m: Model, step: str) -> None:
    rows = await lineage.rows(org, NS)
    edges: dict[str, list[dict[str, Any]]] = {}
    for e in await lineage.edges(org, namespace=NS):
        edges.setdefault(e["memory_key"], []).append(e)
    # 1
    served = {k for k, r in rows.items() if _served(r)} - set(m.frozen)
    mined = {k for k, uri in m.own.items() if uri in m.live} - set(m.frozen) - m.purged
    assert served == mined, (step, 1)
    # 2
    for key, reason in m.frozen.items():
        row = rows.get(key)
        assert row is not None and _served(row), (step, 2, key)
        if m.own[key] not in m.live:
            own = [e for e in edges[key] if e["memory_id"] == row["memory_id"]]
            assert {(e["state"], e["kept_by"]) for e in own} == {("kept", reason)}, (step, 2, key)
    for e in (e for es in edges.values() for e in es if e["cause"] in PRIVACY_CAUSES):
        assert e["quotes"] == "[]", (step, 2, e["memory_key"], e["source_uri"])
    # 3
    for key, es in edges.items():
        if any(e["state"] != "deleted" and e["source_uri"] in m.private for e in es):
            row = rows.get(key)
            assert row is None or (_served(row) and key in m.frozen), (step, 3, key)
    for key in m.purged:
        assert key not in rows, (step, 3, key)
        assert {(e["state"], e["quotes"]) for e in edges[key]} == {("deleted", "[]")}, (step, 3)
    # 4
    for key in m.restored:
        assert _served(rows.get(key)) and rows[key]["memory_id"] == m.ids[key], (step, 4, key)


def _cascade_steps(org: str, m: Model) -> list[tuple[str, Callable[[], Awaitable[None]]]]:
    """The steps in order, each with its effect on the model."""
    from server.knowledge.api.models_knowledge import KnowledgeMoveInput, KnowledgeRestoreInput
    from server.knowledge.app.move import handle_knowledge_move
    from server.knowledge.app.restore import handle_knowledge_restore
    from server.memory.api.models_crud import MemoryRestoreInput, MemoryUnpinInput
    from server.memory.app.handlers import handle_memory_unpin
    from server.memory.app.restore import handle_memory_restore

    async def mine(uri: str, i: int) -> None:
        await lineage.add(org, NS, uri, _text(i))
        (key,) = await lineage.mine(org, NS, uri)
        m.key_of[uri], m.own[key] = key, uri
        m.ids[key] = (await lineage.rows(org, NS))[key]["memory_id"]
        m.live.add(uri)
        m.purged.discard(key)

    def gone(uri: str) -> None:
        m.live.discard(uri)
        m.restored.discard(m.key_of[uri])

    async def delete(uri: str) -> None:
        await lineage.delete(org, NS, uri)
        gone(uri)

    async def older_delete(uri: str) -> None:
        await lineage.older_build_write(org, NS, uri, deleted=True)
        gone(uri)

    async def move(uri: str) -> None:
        request = KnowledgeMoveInput(
            org=org, namespace=NS, to_namespace="elsewhere", source_uris=[uri]
        )
        with lineage.as_person(org, [NS, "elsewhere"], lineage.ANA):
            assert (await handle_knowledge_move(request)).results[0].moved
        gone(uri)

    async def restore(uri: str, brings_back: int) -> None:
        out = await handle_knowledge_restore(
            KnowledgeRestoreInput(org=org, namespace=NS, source_uri=uri)
        )
        assert out.restored and out.decisions_restored == brings_back, out
        m.live.add(uri)
        key = m.key_of[uri]
        if brings_back:
            m.restored.add(key)
        if m.frozen.get(key) == "restored":
            # A person's restore holds the row only while its document is gone; once it
            # is back, an earlier document's privacy removal purges the key.
            del m.frozen[key]
            if any(m.key_of[u] == key for u in m.private):
                m.purged.add(key)

    async def private(uri: str) -> None:
        await lineage.privacy_remove(org, NS, uri)
        m.private.add(uri)
        gone(uri)
        key = m.key_of[uri]
        if key not in m.frozen:
            m.purged.add(key)

    async def held(uri: str) -> None:
        await lineage.privacy_remove(org, NS, uri, held=True)  # deferred: the document stays

    async def release(uri: str) -> None:
        await lineage.release_privacy(org, NS, uri)
        m.private.add(uri)
        m.purged.add(m.key_of[uri])

    async def freeze(uri: str, how: str) -> None:
        key = m.key_of[uri]
        await lineage.freeze(org, NS, key, m.ids[key], how)
        m.frozen[key] = how

    async def unpin(uri: str) -> None:
        key = m.key_of[uri]
        with lineage.as_person(org, [NS], lineage.ANA):
            out = await handle_memory_unpin(
                MemoryUnpinInput(org=org, namespace=NS, agent=EXTRACTOR_AGENT, memory_key=key)
            )
        assert out.unpinned, out
        del m.frozen[key]
        if m.own[key] in m.private:
            m.purged.add(key)

    async def restore_row(uri: str) -> None:
        key = m.key_of[uri]
        restore = MemoryRestoreInput(
            org=org,
            namespace=NS,
            agent=EXTRACTOR_AGENT,
            user_id="-",
            session_id="-",
            memory_key=key,
        )
        with lineage.as_person(org, [NS], lineage.ANA):
            assert (await handle_memory_restore(restore)).restored
        m.frozen[key] = "restored"

    Step = tuple[str, Callable[[], Awaitable[None]]]

    def step(name: str, call: Callable[..., Awaitable[None]], *args: Any) -> Step:
        return name, _bind(call, *args)

    w = "cascade/"
    return [
        *(step(f"mine {w}{n}", mine, f"{w}{n}", i) for i, n in enumerate(_CASCADE_WORLD)),
        step("delete plain", delete, f"{w}plain.md"),
        step("restore plain", restore, f"{w}plain.md", 1),
        step("an older build deletes plain", older_delete, f"{w}plain.md"),
        step("move moved", move, f"{w}moved.md"),
        step("pin pinned", freeze, f"{w}pinned.md", "pinned"),
        step("delete pinned", delete, f"{w}pinned.md"),
        step("privacy-remove pinned", private, f"{w}pinned.md"),
        step("unpin pinned", unpin, f"{w}pinned.md"),
        step("confirm attested", freeze, f"{w}attested.md", "attested"),
        step("privacy-remove attested", private, f"{w}attested.md"),
        step("privacy-remove private", private, f"{w}private.md"),
        step("delete deleted", delete, f"{w}deleted.md"),
        step("privacy-remove deleted", private, f"{w}deleted.md"),
        step("hold held", held, f"{w}held.md"),
        step("delete held", delete, f"{w}held.md"),
        step("release held", release, f"{w}held.md"),
        step("delete first", delete, f"{w}first.md"),
        step("mine second", mine, f"{w}second.md", _CASCADE_WORLD.index("first.md")),
        step("privacy-remove first", private, f"{w}first.md"),
        step("delete restored", delete, f"{w}restored.md"),
        step("a person restores restored", restore_row, f"{w}restored.md"),
        step("restore restored", restore, f"{w}restored.md", 0),
        step("delete old", delete, f"{w}old.md"),
        step("mine again", mine, f"{w}again.md", _CASCADE_WORLD.index("old.md")),
        step("delete again", delete, f"{w}again.md"),
        step("a person restores again", restore_row, f"{w}again.md"),
        step("privacy-remove old", private, f"{w}old.md"),
        step("restore again", restore, f"{w}again.md", 0),
        # Every document left is removed.
        step("remove second", delete, f"{w}second.md"),
        step("remove restored", delete, f"{w}restored.md"),
        step("remove again", delete, f"{w}again.md"),
    ]


# The documents of the cascade's world, each mined once; `second.md` and `again.md` hold
# the text of `first.md` and `old.md`, so the extractor mines the same key from them.
_CASCADE_WORLD = (
    "plain.md",
    "moved.md",
    "pinned.md",
    "attested.md",
    "private.md",
    "deleted.md",
    "held.md",
    "first.md",
    "restored.md",
    "old.md",
)


async def test_the_cascade_keeps_the_survivor_invariant_after_every_step(org: str) -> None:
    m = Model()
    for name, call in _cascade_steps(org, m):
        await call()
        await _cascade(org)
        await _invariants(org, m, name)
    assert not m.live, m.live
