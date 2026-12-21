"""A legal hold on a mirrored source keeps its copies in the namespace's mirror: a
retirement the sync would make there is deferred and recorded with the hold numbers,
and the release leg runs it once the hold is released.

The holds are read as the app reads them (`legal_holds.held_set`, `held_documents`,
`assert_not_held`) from the in-memory hold store of `legal_holds_fake`, whose read of a
mirror answers with its namespace's holds, as the statement does. The deferral record is
written by the real `document_removals.defer_restorable` into a list.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from server.code.app.index.pass_budget import PassBudget
from server.knowledge.app import (
    document_removals,
    hold_release,
    legal_holds,
    removal_audit,
    source_sync,
)
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
)
from tests.unit.legal_holds_fake import NS, ORG, HoldsWorld
from tests.unit.legal_holds_fake import world as world  # the fixture
from tests.unit.test_hold_release_leg import ORG as LEG_ORG
from tests.unit.test_hold_release_leg import Leg, record, run_ns
from tests.unit.test_hold_release_leg import leg as leg  # the fixture

MIRROR = "acl-" + "c3" * 12
COPY = "drive://folder/notes"


def _drive() -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="drive",
        kind="gdrive",
        source_id="id-drive",
        access=MIRRORED_ACCESS,
        mirror=MIRROR,
    )


@pytest.fixture
def mirrored(world: HoldsWorld, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The source's copy in the mirror, the deletes that refuse a held copy as the op
    does, the records and audit rows the deferral writes."""
    world.source("drive", access=MIRRORED_ACCESS, kind="gdrive")
    world.mirrors[MIRROR] = NS
    world.doc(COPY, "drive", ns=MIRROR)
    seen: dict[str, Any] = {"deleted": [], "rows": [], "audits": [], "emitted": []}

    async def delete(input: Any, **_: Any) -> Any:
        await legal_holds.assert_not_held(
            input.org, input.namespace, [input.source_uri], verb="delete"
        )
        seen["deleted"].append((input.namespace, input.source_uri))
        return type("Out", (), {"deleted": True})()

    async def insert(rows: Any, **_: Any) -> None:
        seen["rows"].extend(dict(r) for r in rows)

    async def deferred_uris(org: str, ns: str, *, source_name: str) -> set[str]:
        return {
            r["source_uri"]
            for r in seen["rows"]
            if (r["namespace"], r["source_name"]) == (ns, source_name)
        }

    async def heads(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    async def emit_many(event_type: str, **kw: Any) -> None:
        seen["audits"].append({"event_type": event_type, **kw})

    async def emit(event_type: str, **kw: Any) -> str:
        seen["emitted"].append(event_type)
        return ""

    async def free(src: KnowledgeSource, uri: str) -> bool:
        return True

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(source_sync.writes, "handle_knowledge_delete", delete)
    monkeypatch.setattr(source_sync, "_free", free)
    monkeypatch.setattr(source_sync, "require_current", nothing)
    monkeypatch.setattr(source_sync.audit, "emit", emit)
    monkeypatch.setattr(document_removals.store, "insert", insert)
    monkeypatch.setattr(document_removals, "deferred_uris", deferred_uris)
    monkeypatch.setattr(document_removals.document_state, "head_facts", heads)
    monkeypatch.setattr(removal_audit.audit, "emit_many", emit_many)
    return seen


def _turn() -> source_sync.TurnResult:
    """A complete listing that no longer shows the copy's item, which the store reports
    gone."""

    async def gone(file_id: str) -> bool:
        return True

    now = time.monotonic()
    run = source_sync.Pass(budget=PassBudget(started=now, stop_after=now + 600), left=100)
    # The turn's read of every copy in the source's home, which absence is found in.
    turn = source_sync.TurnResult(copies=[{"source_uri": COPY, "file_id": "f-notes"}])
    asyncio.run(source_sync.retire_absent(_drive(), {}, gone, run, turn))
    return turn


def test_a_held_mirrored_copy_is_kept_and_its_retirement_recorded(
    world: HoldsWorld, mirrored: dict[str, Any]
) -> None:
    """Fails when a hold on a mirrored source leaves its copies in the mirror free, when
    the namespace's document target of the same address holds the mirror's copy, or when
    the kept retirement is not recorded with the hold's number and its audit row."""
    world.seed(3, ("source", "drive"))
    turn = _turn()
    assert mirrored["deleted"] == [] and (turn.removed, turn.deferred) == (0, 1)
    (row,) = mirrored["rows"]
    assert (row["namespace"], row["source_uri"], row["cause"], row["state"]) == (
        MIRROR,
        COPY,
        "store_retired",
        "deferred",
    )
    assert (row["source_name"], row["hold_ids"], row["actor"]) == ("drive", [3], SYNC_WORKER_ACTOR)
    (audit,) = mirrored["audits"]
    assert (audit["event_type"], audit["namespace"]) == ("knowledge.document.deferred", MIRROR)

    # The next turn finds the record and writes no second one.
    assert _turn().deferred == 0 and len(mirrored["rows"]) == 1


def test_a_document_target_of_the_namespace_never_holds_the_mirrors_copy(
    world: HoldsWorld, mirrored: dict[str, Any]
) -> None:
    world.doc(COPY, ns=NS)  # the same address in the namespace, held by its address
    world.seed(4, ("document", COPY))
    turn = _turn()
    assert mirrored["deleted"] == [(MIRROR, COPY)] and turn.removed == 1
    assert mirrored["rows"] == []


def test_with_no_hold_the_mirrored_copy_is_retired(mirrored: dict[str, Any]) -> None:
    assert _turn().removed == 1 and mirrored["deleted"] == [(MIRROR, COPY)]


def test_the_release_retires_the_mirrored_copy_and_marks_the_mirror_changed(leg: Leg) -> None:
    """Fails when the release leg keeps a mirror's record after its namespace's hold is
    released, or when a hold change of the namespace does not mark the mirror's key
    changed, which walks it within a round."""
    leg.add(record(COPY, source="drive"), ns=MIRROR)
    leg.head(COPY, "drive")
    leg.holds[(LEG_ORG, MIRROR)] = HeldSet({"drive": (3,)}, {})
    moved, _ = run_ns(leg, ns=MIRROR)
    assert not moved and leg.state(COPY, MIRROR) == "deferred"

    leg.holds[(LEG_ORG, MIRROR)] = HeldSet({}, {})
    moved, result = run_ns(leg, ns=MIRROR)
    assert moved and result.released == 1 and leg.deletes == [[COPY]]
    assert leg.state(COPY, MIRROR) == "removed"

    # The store answers a mirror's key with its namespace's newest hold version
    # (`holds_versions`): a release since the last round marks the key changed.
    key, since = (LEG_ORG, MIRROR), 1_766_000_000_000_000_000
    released = since + hold_release.SKEW_NS
    walk, changed = hold_release.plan_walk(
        [key], {key: released}, hold_release.Cursor(since=since), started=released + 1
    )
    assert changed == {key} and walk.changed == [key]
    _, unchanged = hold_release.plan_walk(
        [key], {key: since - 2 * hold_release.SKEW_NS}, hold_release.Cursor(since=since), started=1
    )
    assert unchanged == set()
