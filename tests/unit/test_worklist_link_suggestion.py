"""The worklist's `link_suggestion` kind: listed after the proposals, read by the
suggestion list for every reader of the namespace, and settled by a writer. Its entries
name the suggestion's id, the key it is listed under and a label in the relation's
words; they hold no text of either row, nor the model's reason or quote, and a
suggestion the caller may not be shown is counted, never named."""

from __future__ import annotations

from datetime import timedelta

from server.memory.app import link_suggestions
from server.memory.app import worklist as worklist_app
from server.memory.domain import link_suggestions as domain
from server.memory.domain.worklist import (
    KINDS,
    LINK_SUGGESTION,
    NARROWED_BELOW_ADMIN,
    Caller,
    Entry,
)
from tests.unit.test_suggestions_list import (  # noqa: F401 — `world` is a fixture
    AT,
    NS,
    ORG,
    World,
    head,
    stored,
    world,
)

VIEWER = Caller("viewer", "ana")


def test_kind_is_listed_after_proposal() -> None:
    names = [k.kind for k in KINDS]
    assert names[names.index("proposal") + 1] == LINK_SUGGESTION
    kind = KINDS[names.index(LINK_SUGGESTION)]
    assert (kind.settle_op, kind.settle_role, kind.row, kind.listing_role) == (
        "memory.suggestion_decide",
        "writer",
        False,
        "viewer",
    )
    assert worklist_app.LISTERS[LINK_SUGGESTION] is link_suggestions.waiting_for_worklist
    # Who sees a held row's suggestions is the caller's, not its role's: one read is shared
    # by one caller's calls alone, and a stored count is shown to every reader.
    assert LINK_SUGGESTION not in worklist_app.ANY_CALLER
    assert LINK_SUGGESTION not in NARROWED_BELOW_ADMIN


async def test_lister_entries_hold_no_text(world: World) -> None:  # noqa: F811
    run = head("m-1", "bench/run", value="SECRET run text")
    hyp = head("m-2", "hyp:cache", value="SECRET claim text")
    gone = head("m-3", "hyp:gone")
    world.add(run, hyp)
    world.rows = [
        stored(run, hyp, 0, relation="supports", reason="SECRET reason", quote="SECRET quote"),
        stored(run, None, 1, suggested_kind="experiment", suggested_status="done"),
        # Its target was deleted: counted, never named.
        stored(run, gone, 2),
    ]
    total, capped, entries = await link_suggestions.waiting_for_worklist(ORG, NS, 10, VIEWER)
    # The page, its count and its ends: the hypothesis end lacks its kind, yet nothing an
    # entry does not carry is read, such as the kind suggestions `memory.suggestions` names.
    assert [name for name, _ in world.reads] == ["page", "count", "heads"]
    assert (total, capped) == (3, False)
    assert entries == [
        Entry(
            kind=LINK_SUGGESTION,
            target_kind="memory",
            target_key="bench/run",
            agent="-",
            ref=r["id"],
            revision=None,
            state="pending",
            label=label,
            waiting_since=AT - timedelta(minutes=n),
        )
        for n, (r, label) in enumerate(
            zip(world.rows[:2], ["supports hyp:cache", "experiment (done)"], strict=True)
        )
    ]
    assert "SECRET" not in repr(entries) and "hyp:gone" not in repr(entries)
    # At most `limit` entries, and a count alone reads no page.
    assert len((await link_suggestions.waiting_for_worklist(ORG, NS, 1, VIEWER))[2]) == 1
    world.reads.clear()
    assert await link_suggestions.waiting_for_worklist(ORG, NS, 0, VIEWER) == (3, False, [])
    assert [name for name, _ in world.reads] == ["count"]


async def test_label_words(world: World) -> None:  # noqa: F811
    row = head("m-1", "bench/run")
    other = head("m-2", "dec:cache")
    world.add(row, other)
    words = {
        "depends_on": "rests on",
        "derived_from": "comes from",
        "supports": "supports",
        "refutes": "refutes",
        "tests": "tests",
        "supersedes": "replaces",
    }
    assert set(words) == set(domain.LINK_RELATIONS)
    world.rows = [
        stored(row, other, n, relation=relation, **ends)
        for n, (relation, ends) in enumerate(
            (r, ends) for r in words for ends in ({}, {"ends": ("dec:cache", "bench/run")})
        )
    ]
    world.rows += [
        stored(row, None, 20, suggested_kind="experiment", suggested_status="planned"),
        stored(row, None, 21, suggested_kind="requirement"),
    ]
    _, _, entries = await link_suggestions.waiting_for_worklist(ORG, NS, 100, VIEWER)
    assert [e.label for e in entries] == [
        label
        for word in words.values()
        for label in (f"{word} dec:cache", f"dec:cache {word} this")
    ] + ["experiment (planned)", "requirement"]
