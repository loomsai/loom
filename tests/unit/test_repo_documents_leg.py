"""The documents leg of the code ingest pass with a collection as its target
(`server.code.app.index.repo_documents`): where it writes, how a moved target takes the
documents along, what a collection that takes no documents stops, and the creation
dates and `path:` facets each document carries.

The leg runs against the real git repository and the in-memory document store of
`tests.unit.test_repo_documents`, which keeps each namespace's documents apart."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from server.code.app.index import gitrepo
from server.code.domain.index import repo_documents as docs
from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR
from tests.unit.test_repo_documents import (
    _FIRST_DAY,
    _TREE,
    NS,
    OTHER_RID,
    RID,
    World,
    _Budget,
    _uri,
)
from tests.unit.test_repo_documents import world as world

pytestmark = pytest.mark.asyncio

COL = "col-handbook"
# The namespace of a branch that becomes the repository's trunk.
NEXT = "code-handbook-next"
SITE = "https://docs.example.com/{doc_path}"
_MARKDOWN = sorted(p for p in _TREE if p.endswith(".md"))
_ADDRESSES = [_uri(p) for p in _MARKDOWN]


def _in(world: World, ns: str) -> list[str]:
    return sorted(world.space(ns))


async def test_a_collection_target_writes_there_and_nothing_in_the_trunk(world: World) -> None:
    """Fails when the documents of a repository whose option names a collection are
    written into its code namespace, or the head row does not say where they are."""
    world.commit(_TREE)
    world.option(collection=COL)
    result = await world.run()
    assert _in(world, COL) == _ADDRESSES and not world.docs and not result.errors
    assert {ns for _op, ns, _uri in world.where} == {COL}
    doc = world.space(COL)[_uri("README.md")]
    assert doc.tags[:2] == [docs.KIND_TAG, f"repo:{RID}"] and doc.actor == REPO_DOCUMENTS_ACTOR
    assert world.brought == docs.Brought(
        head=world.head,
        count=3,
        digest=world.digest(docs.Options(enabled=True, collection=COL)),
        repo_id=RID,
        namespace=COL,
        dated=True,
    )
    await world.run()
    # settled: one read of the collection's standing, nothing else
    assert world.calls == {"place_refusal": 1} and not world.where


async def test_documents_move_into_the_collection_and_back_in_one_pass_each(
    world: World,
) -> None:
    """Fails when a moved target leaves the documents where they were, writes them before
    the former ones go, or needs a second pass with nothing cut."""
    world.commit(_TREE)
    world.option()
    await world.run()
    assert sorted(world.docs) == _ADDRESSES

    world.option(collection=COL)
    await world.run()
    assert not world.docs and _in(world, COL) == _ADDRESSES
    retires = [w for w in world.where if w[0] == "retire"]
    writes = [w for w in world.where if w[0] == "write"]
    assert {ns for _op, ns, _u in retires} == {NS} and {ns for _op, ns, _u in writes} == {COL}
    assert world.where.index(retires[-1]) < world.where.index(writes[0])
    assert world.brought.namespace == COL and world.brought.leaving == ()

    world.option(collection="")
    await world.run()
    assert sorted(world.docs) == _ADDRESSES and _in(world, COL) == []
    assert world.brought.namespace == "" and world.brought.leaving == ()
    await world.run()
    assert not world.calls


async def test_a_move_cut_midway_keeps_the_collection_to_leave_and_ends_next_pass(
    world: World,
) -> None:
    """Fails when a pass cut while it leaves a collection forgets the collection, so its
    documents stay there for good, or when the next pass does not end the move."""
    world.commit(_TREE)
    world.option(collection=COL)
    await world.run()
    world.option(collection="")
    # the leaving read, then one retirement
    result = await world.run(_Budget(units=2))
    assert result.partial and len(_in(world, COL)) == 2
    assert world.brought.leaving == ((COL, RID),) and world.brought.namespace == ""
    await world.run()
    assert _in(world, COL) == [] and sorted(world.docs) == _ADDRESSES
    assert not world.brought.leaving


async def test_a_target_set_back_before_a_cut_move_ends_leaves_no_document_behind(
    world: World,
) -> None:
    """Fails when a pass cut after it wrote some documents into a collection, before its
    head row named it, lets a target set back to the trunk strand them there."""
    world.commit(_TREE)
    world.option()
    await world.run()
    world.option(collection=COL)
    # the comparison's page, the trunk's page and its three retirements, one write
    result = await world.run(_Budget(units=6))
    assert result.partial and len(_in(world, COL)) == 1 and world.brought.namespace == COL
    world.option(collection="")
    await world.run()
    assert _in(world, COL) == [] and sorted(world.docs) == _ADDRESSES


async def test_another_repositorys_documents_in_the_collection_are_never_read_or_retired(
    world: World,
) -> None:
    world.commit(_TREE)
    theirs = world.leg_document(OTHER_RID, "README.md", ns=COL)
    world.option(collection=COL)
    await world.run()
    world.option(enabled=False)
    await world.run()
    assert _in(world, COL) == [theirs] and not world.docs
    assert world.brought == docs.Brought(
        digest=world.digest(docs.Options(enabled=False)), repo_id=RID
    )


async def test_a_collection_that_takes_no_documents_stops_every_write_and_retirement(
    world: World,
) -> None:
    """Fails when the leg writes into, or retires from, any namespace while the
    collection its option names is deleted, inactive or a person's own, or does not say
    so on the head row and the pass."""
    world.commit(_TREE)
    world.option()
    await world.run()
    world.closed.add(COL)
    world.option(collection=COL)
    result = await world.run()
    assert result.errors == [f"{NS}:documents collection_unavailable"]
    assert not world.where and sorted(world.docs) == _ADDRESSES
    assert world.brought.unavailable == docs.COLLECTION_UNAVAILABLE
    stored = dict(world.state[docs.HEAD_KEY])
    await world.run()
    assert world.state[docs.HEAD_KEY] == stored and not world.where  # said once

    world.closed.clear()
    result = await world.run()
    assert not result.errors and _in(world, COL) == _ADDRESSES and not world.docs
    assert world.brought.unavailable == ""


async def test_a_document_written_before_dates_existed_is_rewritten_once(world: World) -> None:
    """Fails when a stored document with no creation date counts as current, when its
    date is not the commit that added its file, or when the dates are looked up again at
    a pass with nothing to date."""
    world.commit(_TREE)
    world.option()
    await world.run()
    for doc in world.docs.values():
        held = json.loads(doc.metadata)
        del held["source_created_at"]
        doc.metadata = json.dumps(held)
    row = json.loads(world.state[docs.HEAD_KEY]["detail"])
    del row["dated"]
    world.state[docs.HEAD_KEY]["detail"] = json.dumps(row)

    await world.run()
    assert sorted(world.written) == _ADDRESSES and world.calls["first_commits"] == 1
    added = datetime.fromtimestamp(_FIRST_DAY, UTC).isoformat()
    assert {world.metadata(p)["source_created_at"] for p in _MARKDOWN} == {added}
    assert world.brought.dated
    await world.run()
    assert not world.calls


async def test_a_file_the_history_cannot_date_is_not_written_again_for_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a document whose file has no add in the history (a shallow mirror) is
    rewritten, with another history read, at each comparison after the one that looked
    its date up."""

    async def no_add(git_dir: str, head: str, paths: Sequence[str]) -> dict[str, Any]:
        world.calls["first_commits"] += 1
        return {}

    monkeypatch.setattr(gitrepo, "first_commits", no_add)
    world.commit(_TREE)
    world.option()
    await world.run()
    assert sorted(world.written) == _ADDRESSES and world.brought.dated
    assert not [p for p in _MARKDOWN if "source_created_at" in world.metadata(p)]
    world.commit({"src/util.py": "print('still not a document')\n"})
    await world.run()
    assert not world.written and not world.calls["first_commits"]


async def test_path_facets_and_site_links_follow_the_link_rules(world: World) -> None:
    """Fails when the `path:` facets do not start under the strip prefix, when a change
    of their levels leaves the documents as they were, or when the link is not the
    site's path."""
    world.commit({"docs/src/a/b.md": "# B\n", "docs/src/README.md": "# Home\n"})
    rules = docs.LinkRules(strip_prefix="docs/src/", extension=".html", index_names=("README",))
    world.option(collection=COL, link_template=SITE, link_rules=rules, path_tag_segments=2)
    await world.run()
    placed = world.space(COL)
    page = placed[_uri("docs/src/a/b.md")]
    assert "path:a" in page.tags and not [t for t in page.tags if t.startswith("path:docs")]
    assert json.loads(page.metadata)["source_link"] == "https://docs.example.com/a/b.html"
    assert json.loads(page.metadata)[docs.PATH_SEGMENTS_KEY] == "2"
    home = placed[_uri("docs/src/README.md")]
    assert json.loads(home.metadata)["source_link"] == "https://docs.example.com/index.html"
    assert not [t for t in home.tags if t.startswith("path:")]

    world.option(collection=COL, link_template=SITE, link_rules=rules)
    await world.run()
    assert sorted(world.written) == sorted(placed)
    assert not [t for t in placed[_uri("docs/src/a/b.md")].tags if t.startswith("path:")]
    assert docs.PATH_SEGMENTS_KEY not in json.loads(placed[_uri("docs/src/a/b.md")].metadata)


async def test_a_held_document_in_a_collection_left_keeps_the_pair_until_released(
    world: World,
) -> None:
    """Fails when a legal hold on a document of a collection the target left drops the
    collection from the head row, or when a released hold does not let the next pass
    retire it."""
    world.commit(_TREE)
    world.option(collection=COL)
    await world.run()
    held = _uri("README.md")
    world.holds_in.add((COL, held))
    world.holds_versions[COL] = 5
    world.option(collection="")
    result = await world.run()
    assert _in(world, COL) == [held] and sorted(world.docs) == _ADDRESSES
    assert world.brought.leaving == ((COL, RID),) and world.brought.holds_version == 5
    assert result.repo_documents_deferred == 1 and (COL, held) in world.deferrals_in
    await world.run()
    assert not world.where  # the hold keeps it: no comparison

    world.holds_in.clear()
    world.holds_versions[COL] = 6
    await world.run()
    assert _in(world, COL) == [] and not world.brought.leaving
    assert world.brought.holds_version == 0


async def test_turning_it_off_takes_the_documents_out_of_the_collection(world: World) -> None:
    world.commit(_TREE)
    world.option(collection=COL)
    await world.run()
    world.option(enabled=False, collection=COL)
    await world.run()
    assert _in(world, COL) == [] and not world.docs
    assert (world.brought.namespace, world.brought.leaving) == ("", ())
    # the commit that waits is read for in every namespace the comparison read
    assert (COL, docs.address_prefix(RID)) in world.owed_reads


def _trunk_option(world: World, **kw: Any) -> None:
    """Hand the trunk to another branch of the same remote, whose option is `kw`: the
    world's entry is a former trunk from then on."""
    world.members = [dataclasses.replace(world.cfg, namespace=NEXT), world.cfg]
    options = docs.Options(enabled=True, **kw)
    world.states.setdefault(NEXT, {})[docs.STATE_KEY] = {"value": "on", "detail": options.detail()}


async def test_a_former_trunk_leaves_the_new_trunks_documents_in_a_shared_collection(
    world: World,
) -> None:
    """Fails when an entry that stopped being the trunk, still leaving a collection after
    a cut pass, retires the documents the new trunk's pass wrote at the same addresses
    there, or keeps the collection on its list once the new trunk's head row names it."""
    world.commit(_TREE)
    world.option(collection=COL)
    await world.run()
    world.members = [dataclasses.replace(world.cfg, namespace=NEXT), world.cfg]
    # the leaving read, then one retirement
    result = await world.run(_Budget(units=2))
    assert result.partial and world.brought.leaving == ((COL, RID),)
    left = _in(world, COL)
    assert len(left) == 2

    # The new trunk's option writes there too: before its head row names the collection,
    # the former trunk's pass leaves it alone.
    _trunk_option(world, collection=COL)
    await world.run()
    assert _in(world, COL) == left and world.brought.leaving == ((COL, RID),)

    # The new trunk's pass wrote every file there, at the addresses the former one used.
    for path in _MARKDOWN:
        world.leg_document(RID, path, ns=COL)
    there = docs.Brought(head=world.head, count=3, repo_id=RID, namespace=COL, dated=True)
    world.states[NEXT][docs.HEAD_KEY] = {"value": there.head, "detail": there.detail()}
    await world.run()
    assert _in(world, COL) == _ADDRESSES and world.brought.leaving == ()
    assert not [w for w in world.where if w[1] == COL]


async def test_a_former_trunk_leaves_a_collection_the_new_trunk_named_but_never_wrote(
    world: World,
) -> None:
    """Fails when the former trunk's documents stay for good in a collection the new
    trunk's option named for a while and left before its pass wrote there."""
    world.commit(_TREE)
    world.option(collection=COL)
    await world.run()
    _trunk_option(world, collection=COL)
    await world.run()
    assert _in(world, COL) == _ADDRESSES and world.brought.leaving == ((COL, RID),)
    _trunk_option(world)
    await world.run()
    assert _in(world, COL) == [] and world.brought.leaving == ()
