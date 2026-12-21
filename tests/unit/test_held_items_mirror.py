"""`knowledge.source.held` on a mirrored source: the held rows live in the namespace's live
mirror, which the registry row does not name and the handler looks up, and the list, a
release and a purge admit only the documents the caller may read now. An item of a
document it may not read is left out with no count, and named by id it answers as an
unknown id does; a check that cannot run refuses and writes nothing."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import NotFoundError, OverloadedError
from server.knowledge.api.models_held import KnowledgeSourceHeldInput
from server.knowledge.app import held_items as app
from server.knowledge.app.source_access import ReadPlan
from tests.unit.held_items_world import MIRROR, URI, World, mirrored, row

OTHER = "kb://acme/board.md"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World().install(monkeypatch)
    w.src = mirrored()
    w.mirror = MIRROR
    w.readable = {URI}

    async def prepare(org: str, namespaces: list[str], **_: Any) -> ReadPlan:
        w.log.append(("prepare", namespaces))
        return w.plan

    async def admitted(plan: ReadPlan, namespace: str, copies: list[tuple[str, str]]) -> Any:
        w.log.append(("admitted", (namespace, copies)))
        return [
            SimpleNamespace(candidate={"namespace": m, "source_uri": u})
            for m, u in copies
            if u in w.readable
        ]

    monkeypatch.setattr(app.source_access, "prepare", prepare)
    monkeypatch.setattr(app.source_documents, "admitted_copies", admitted)
    return w


def call(**over: Any) -> Any:
    body = {"org": "acme", "namespace": "docs", "name": "wiki", **over}
    return app.handle_knowledge_source_held(KnowledgeSourceHeldInput(**body))


async def test_the_list_reads_the_mirror_and_leaves_out_what_the_caller_may_not_read(
    world: World,
) -> None:
    world.pages = [[row(1, namespace=MIRROR), row(2, uri=OTHER, namespace=MIRROR)]]
    world.labels = {URI: {"revision": 2, "title": "Runbook"}, OTHER: {"revision": 2}}
    out = await call()
    assert [i.source_uri for i in out.items] == [URI]
    assert world.events("mirrors_of") == [["docs"]]
    assert world.events("listed")[0][0] == MIRROR
    # The source's own namespace is checked, its mirror's copies admitted.
    assert world.events("prepare") == [["docs"]]
    assert world.events("admitted") == [("docs", [(MIRROR, OTHER), (MIRROR, URI)])]


async def test_a_release_reads_the_item_in_the_mirror(world: World) -> None:
    held = row(1, namespace=MIRROR)
    world.rows = {held["item_id"]: held}
    out = await call(action="release", item_id=held["item_id"], confirm=held["item_id"])
    assert world.events("item") == [(MIRROR, "wiki", held["item_id"])]
    assert out.state == "released"


async def test_a_check_that_cannot_run_lists_nothing(world: World) -> None:
    world.plan.failed = True
    world.pages = [[row(1)]]
    world.labels = {URI: {"revision": 2}}
    with pytest.raises(OverloadedError) as caught:
        await call()
    assert caught.value.to_detail()["retry_after_s"] == 30


@pytest.mark.parametrize("action", ["release", "purge"])
async def test_an_unreadable_item_answers_as_an_unknown_id_and_writes_nothing(
    world: World, action: str
) -> None:
    hidden = row(2, uri=OTHER)
    world.rows = {hidden["item_id"]: hidden}
    with pytest.raises(NotFoundError) as unreadable:
        await call(action=action, item_id=hidden["item_id"], confirm=hidden["item_id"])
    world.rows = {}
    with pytest.raises(NotFoundError) as unknown:
        await call(action=action, item_id=hidden["item_id"], confirm=hidden["item_id"])
    assert unreadable.value.to_detail() == unknown.value.to_detail()
    assert world.events("insert") == world.events("audit") == world.events("removal") == []


@pytest.mark.parametrize("action", ["release", "purge"])
async def test_a_failed_check_on_a_release_or_purge_refuses_and_writes_nothing(
    world: World, action: str
) -> None:
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.plan.unread = True
    with pytest.raises(OverloadedError):
        await call(action=action, item_id=held["item_id"], confirm=held["item_id"])
    assert world.events("insert") == world.events("audit") == []


async def test_a_mirrored_source_with_no_mirror_holds_nothing(world: World) -> None:
    world.mirror = ""
    out = await call()
    assert out.items == [] and world.events("listed") == []
    with pytest.raises(NotFoundError):
        await call(action="release", item_id=row(1)["item_id"])
    assert world.events("item") == []
