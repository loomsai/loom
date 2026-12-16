"""The fold over a skill's recorded acts, on hand-built rows.

Each test names the answer it pins and the defect that fails it. Rows carry the
four columns the fold reads; a hash is one letter repeated, one letter a
revision.
"""

from __future__ import annotations

import json
from itertools import permutations
from typing import Any

import pytest

from server.identity.domain.skill_state import (
    ARCHIVED,
    DRAFT,
    PUBLISHED,
    REJECTED,
    SUPERSEDED,
    UNPUBLISHED,
    WITHDRAWN,
    SkillState,
    fold,
    forked_from_of,
    lineage_of,
    nearest_import,
    serving_ended,
)

H1, H2, H3 = "a" * 64, "b" * 64, "c" * 64


def _row(seq: int, act: str, revision: int, sha: str = "", **carried: Any) -> dict[str, Any]:
    return {"seq": seq, "act": act, "revision": revision, "content_sha256": sha, **carried}


def _served(state: SkillState) -> tuple[int, str] | None:
    return (state.served.revision, state.served.content_sha256) if state.served else None


def _states(state: SkillState) -> dict[int, str]:
    return {number: revision.state for number, revision in state.revisions.items()}


def test_a_skill_with_no_rows_serves_nothing_and_starts_at_one() -> None:
    """Fails when an empty skill serves, holds a revision, or numbers from 0."""
    state = fold([])

    assert state.served is None
    assert (state.latest_revision, state.open_draft) == (0, 0)
    assert (state.next_revision, state.next_seq) == (1, 1)
    assert state.revisions == {}


def test_a_void_revision_is_never_served_counted_or_answered() -> None:
    """Fails when a deleted revision is served, is the latest, or is the open
    draft, with its rows still in the table or already removed."""
    published = [
        _row(1, "save", 1, H1),
        _row(2, "publish", 1, H1),
        _row(3, "save", 2, H2),
        _row(4, "publish", 2, H2),
    ]
    # The served revision is deleted and no archive row was written. Nothing is
    # served while revision 2's publish row is in the table: it decides, and it
    # names a void revision. Once that row is removed these rows fold as the
    # draft delete below does and revision 1 is served, so a delete of the
    # served revision depends on its archive row to keep the skill unserved.
    state = fold([*published, _row(5, "delete", 2, H2)])
    assert state.served is None
    assert (state.latest_revision, state.open_draft) == (1, 0)
    assert _states(state) == {1: WITHDRAWN}

    drafted = [_row(1, "save", 1, H1), _row(2, "publish", 1, H1), _row(3, "save", 2, H2)]
    assert fold(drafted).open_draft == 2
    for rows in (
        [*drafted, _row(4, "delete", 2, H2)],  # the delete row landed, the removal did not
        [*drafted[:2], _row(4, "delete", 2, H2)],  # the revision's rows are gone
    ):
        state = fold(rows)
        assert _served(state) == (1, H1)
        assert (state.latest_revision, state.open_draft) == (1, 0)
        assert _states(state) == {1: PUBLISHED}

    # A delete row with an empty hash voids every revision up to its number.
    whole = [*published, _row(5, "save", 3, H3), _row(6, "delete", 3, "")]
    state = fold(whole)
    assert state.served is None
    assert (state.latest_revision, state.open_draft) == (0, 0)
    assert state.revisions == {}

    # A revision saved after it is not void.
    state = fold([*whole, _row(7, "save", 4, H1)])
    assert state.served is None
    assert (state.latest_revision, state.open_draft) == (4, 4)
    assert _states(state) == {4: DRAFT}


def test_an_unknown_act_or_a_disagreeing_tie_serves_nothing() -> None:
    """Fails when the fold guesses: it serves under an act it does not know, picks
    one of two rows that disagree, or falls back to an older publish row."""
    served = [_row(1, "save", 1, H1), _row(2, "publish", 1, H1), _row(3, "save", 2, H2)]
    assert _served(fold(served)) == (1, H1)

    for deciding in (
        [_row(4, "pause", 1, H1)],  # an act this build does not know
        [_row(4, "Publish", 2, H2)],  # an act is matched exactly
        [_row(4, "publish", 2, H2), _row(4, "publish", 1, H1)],  # two revisions
        [_row(4, "publish", 2, H2), _row(4, "publish", 2, H3)],  # two hashes
        [_row(4, "publish", 2, H2), _row(4, "archive", 1, H1)],  # two acts
        [_row(4, "publish", 2, H2), _row(4, "pause", 2, H2)],
    ):
        state = fold([*served, *deciding])
        assert state.served is None, deciding
        assert state.revisions[1].state == WITHDRAWN, deciding


def test_a_publish_row_without_a_hash_serves_nothing() -> None:
    """Fails when a publish row that names no bytes is answered as served."""
    rows = [_row(1, "save", 1, H1), _row(2, "publish", 1, "")]

    assert fold(rows).served is None
    assert fold([_row(1, "save", 1, H1), _row(2, "publish", 0, H1)]).served is None


def test_a_later_publish_settles_an_unknown_act_or_a_tie() -> None:
    """Fails when a row the fold could not read keeps the skill unserved after a
    decision with a higher seq."""
    rows = [
        _row(1, "save", 1, H1),
        _row(2, "pause", 1, H1),
        _row(3, "publish", 1, H1),
        _row(3, "archive", 1, H1),
        _row(4, "publish", 1, H1),
    ]

    assert fold(rows[:2]).served is None
    assert fold(rows[:4]).served is None
    state = fold(rows)
    assert _served(state) == (1, H1)
    assert _states(state) == {1: PUBLISHED}


def test_an_agreeing_tie_serves() -> None:
    """Fails when two publish rows of one seq, one revision and one hash are
    refused as a tie."""
    rows = [
        _row(1, "save", 1, H1),
        _row(2, "publish", 1, H1, actor="user:first"),
        _row(2, "publish", 1, H1, actor="user:second"),
    ]

    state = fold(rows)

    assert _served(state) == (1, H1)
    assert _states(state) == {1: PUBLISHED}
    assert state.served is not None and state.served.row is rows[1]  # the first given


def test_a_number_is_never_reused_after_a_delete() -> None:
    """Fails when the next revision or seq is at or below one a deleted row held."""
    # Revision 2 was deleted. Its save row is still in the table, then removed:
    # afterwards only the delete row holds the number.
    for rows in (
        [_row(1, "save", 1, H1), _row(2, "save", 2, H2), _row(3, "delete", 2, H2)],
        [_row(1, "save", 1, H1), _row(3, "delete", 2, H2)],
    ):
        state = fold(rows)
        assert state.latest_revision == 1
        assert (state.next_revision, state.next_seq) == (3, 4)

    # The whole skill was deleted: the delete row carries its highest revision.
    state = fold([_row(9, "delete", 4, "")])
    assert state.latest_revision == 0
    assert (state.next_revision, state.next_seq) == (5, 10)


def test_a_rejected_then_published_revision_is_served() -> None:
    """Fails when an earlier reject outranks a later publish of the same revision."""
    rows = [_row(1, "save", 1, H1), _row(2, "reject", 1, H1), _row(3, "publish", 1, H1)]

    rejected = fold(rows[:2])
    assert rejected.served is None
    assert _states(rejected) == {1: REJECTED}

    state = fold(rows)
    assert _served(state) == (1, H1)
    assert _states(state) == {1: PUBLISHED}
    assert state.open_draft == 0

    # Once archived it reads as a revision that was published, not a rejected one.
    assert _states(fold([*rows, _row(4, "archive", 1, H1)])) == {1: WITHDRAWN}


def test_a_draft_saved_or_rejected_leaves_the_served_revision_served() -> None:
    """Fails when a save or a reject row decides what is served, or a rejected
    revision still reads as the open draft."""
    rows = [
        _row(1, "save", 1, H1),
        _row(2, "publish", 1, H1),
        _row(3, "save", 2, H2),
        _row(4, "reject", 2, H2),
    ]

    drafted = fold(rows[:3])
    assert _served(drafted) == (1, H1)
    assert (drafted.latest_revision, drafted.open_draft) == (2, 2)
    assert _states(drafted) == {1: PUBLISHED, 2: DRAFT}

    rejected = fold(rows)
    assert _served(rejected) == (1, H1)
    assert (rejected.latest_revision, rejected.open_draft) == (2, 0)
    assert _states(rejected) == {1: PUBLISHED, 2: REJECTED}


@pytest.mark.parametrize(
    ("acts", "state"),
    [
        ([], UNPUBLISHED),
        ([("save", 1, H1)], UNPUBLISHED),
        # A reject and a delete decide nothing about what is served.
        ([("save", 1, H1), ("reject", 1, H1)], UNPUBLISHED),
        ([("save", 1, H1), ("save", 2, H2), ("delete", 1, H1)], UNPUBLISHED),
        ([("save", 1, H1), ("publish", 1, H1)], PUBLISHED),
        ([("save", 1, H1), ("publish", 1, H1), ("save", 2, H2)], PUBLISHED),
        ([("save", 1, H1), ("publish", 1, H1), ("archive", 1, H1)], ARCHIVED),
        ([("save", 1, H1), ("publish", 1, H1), ("archive", 1, H1), ("save", 2, H2)], ARCHIVED),
        # An act that decides and serves nothing reads as an archive.
        ([("save", 1, H1), ("retire", 1, H1)], ARCHIVED),
        ([("save", 1, H1), ("save", 2, H2), ("publish", 1, H1), ("delete", 1, H1)], ARCHIVED),
    ],
)
def test_the_state_of_a_skill_follows_what_is_served(
    acts: list[tuple[str, int, str]], state: str
) -> None:
    """Fails when a skill reads as published with nothing served, as unpublished after
    an act that stopped it, or as archived when only saves, rejects and deletes exist."""
    rows = [_row(seq, act, revision, sha) for seq, (act, revision, sha) in enumerate(acts, 1)]
    folded = fold(rows)
    assert folded.state == state
    assert (folded.served is not None) == (state == PUBLISHED)


def test_each_revision_reads_its_state_from_the_last_decision_that_names_it() -> None:
    """Fails when an earlier published revision reads as served, or an archive
    leaves a revision published."""
    rows = [
        _row(1, "save", 1, H1),
        _row(2, "publish", 1, H1),
        _row(3, "save", 2, H2),
        _row(4, "publish", 2, H2),
        _row(5, "archive", 2, H2),
        _row(6, "save", 3, H3),
        _row(7, "publish", 3, H3),
    ]

    assert _states(fold(rows[:4])) == {1: SUPERSEDED, 2: PUBLISHED}

    archived = fold(rows[:5])
    assert archived.served is None
    assert _states(archived) == {1: WITHDRAWN, 2: WITHDRAWN}
    assert archived.open_draft == 0

    redrafted = fold(rows[:6])
    assert redrafted.served is None
    assert (redrafted.latest_revision, redrafted.open_draft) == (3, 3)

    republished = fold(rows)
    assert _served(republished) == (3, H3)
    assert _states(republished) == {1: SUPERSEDED, 2: SUPERSEDED, 3: PUBLISHED}


def test_the_latest_revision_is_one_with_its_save_row() -> None:
    """Fails when a number only a decision row holds counts as the latest
    revision or gets a state."""
    state = fold([_row(1, "save", 1, H1), _row(2, "publish", 2, H2)])

    # The deciding row alone says what is served; the body read finds no text.
    assert _served(state) == (2, H2)
    assert (state.latest_revision, state.open_draft) == (1, 1)
    assert _states(state) == {1: DRAFT}
    assert state.next_revision == 3


def test_a_decision_names_a_revision_by_number_and_hash() -> None:
    """Fails when bytes read as published or rejected under a hash they do not have."""
    published = fold([_row(1, "save", 1, H1), _row(2, "publish", 1, H2)])
    assert _served(published) == (1, H2)
    assert _states(published) == {1: DRAFT}

    rejected = fold([_row(1, "save", 1, H1), _row(2, "reject", 1, H2)])
    assert _states(rejected) == {1: DRAFT}
    assert rejected.open_draft == 1


def test_rows_carry_their_columns_through() -> None:
    """Fails when the fold drops a column its caller selected, or answers a
    revision with another act's row."""
    save = _row(1, "save", 1, H1, actor="user:author", contributors=["user:author"])
    publish = _row(2, "publish", 1, H1, actor="user:reviewer", description="d", listed=1)

    state = fold([publish, save])

    assert state.served is not None
    assert state.served.row is publish
    assert state.revisions[1].row is save
    assert (state.revisions[1].revision, state.revisions[1].content_sha256) == (1, H1)


def test_the_answer_does_not_depend_on_the_order_rows_are_given_in() -> None:
    """Fails when two reads of the same rows, returned in different orders, fold
    to different states."""
    rows = [
        _row(1, "save", 1, H1),
        _row(1, "save", 1, H2),  # two saves that took one seq and one number
        _row(2, "publish", 1, H2),
        _row(2, "reject", 1, H2),  # two decisions that took one seq
        _row(3, "archive", 1, H2),
        _row(4, "save", 2, H3),
    ]
    expected = fold(rows)

    assert expected.served is None
    assert _states(expected) == {1: REJECTED, 2: DRAFT}
    assert expected.revisions[1].content_sha256 == H2
    assert (expected.latest_revision, expected.open_draft) == (2, 2)
    for shuffled in permutations(rows):
        assert fold(shuffled) == expected


_SERVING = [_row(1, "save", 1, H1), _row(2, "publish", 1, H1)]


@pytest.mark.parametrize(
    ("later", "ends_at"),
    [
        # Nothing later, a draft, a reject and a repeat of the publish leave it served.
        ([], None),
        ([_row(3, "save", 2, H2), _row(4, "reject", 2, H2)], None),
        ([_row(3, "publish", 1, H1)], None),
        # A publish of another revision or hash, an archive and an unknown act end it.
        ([_row(3, "save", 2, H2), _row(4, "publish", 2, H2)], 4),
        ([_row(3, "publish", 1, H2)], 3),
        ([_row(3, "archive", 0)], 3),
        ([_row(3, "transfer", 1, H1)], 3),
        # A delete that names it, and one with no hash at or above its number.
        ([_row(3, "delete", 1, H1)], 3),
        ([_row(3, "save", 2, H2), _row(4, "delete", 2)], 4),
        ([_row(3, "save", 2, H2), _row(4, "delete", 2, H2)], None),
        # The first of several, by `seq`, whatever order they are given in.
        ([_row(5, "archive", 0), _row(4, "publish", 2, H2)], 4),
        # A row below the deciding `seq` decided nothing then and ends nothing.
        ([_row(1, "archive", 0)], None),
    ],
)
def test_serving_ends_at_the_first_later_row_that_stops_it(
    later: list[dict[str, Any]], ends_at: int | None
) -> None:
    """Fails when the rule disagrees with the fold: the fold of the rows up to and
    including the answered one no longer serves the revision, and the fold of every
    shorter prefix still does."""
    served = fold(_SERVING).served
    assert served is not None

    ended = serving_ended(served, later)

    assert (ended["seq"] if ended else None) == ends_at
    for upto in sorted({row["seq"] for row in later}):
        prefix = _SERVING + [row for row in later if row["seq"] <= upto]
        still = _served(fold(prefix)) == (1, H1)
        assert still == (ends_at is None or upto < ends_at), (upto, prefix)


PLATFORM = {"namespace": "platform", "name": "deploy-notes", "revision": 3, "content_sha256": H1}
DOCS = {"namespace": "docs", "name": "deploy-notes", "revision": 1, "content_sha256": H2}


def _save(seq: int, revision: int, sha: str, source_class: str = "asserted", **origin: Any) -> Any:
    """A `save` row with the two columns a lineage is read from."""
    return _row(seq, "save", revision, sha, source_class=source_class, origin=json.dumps(origin))


def _fork(seq: int, revision: int, sha: str, original: dict[str, Any]) -> Any:
    return _save(seq, revision, sha, "imported", forked_from=original)


def test_lineage_survives_a_plain_save() -> None:
    """Fails when a save of the writer's own text over a fork, or a decision on it,
    loses the fork's lineage, or a revision below the fork gains it."""
    state = fold(
        [
            _save(1, 1, H1),
            _fork(2, 2, H2, PLATFORM),
            _row(3, "publish", 2, H2),
            # A save stores its own `origin`: the lineage is read from the fork's row.
            _save(4, 3, H3, source={"repo": "example.test/notes"}),
        ]
    )

    assert lineage_of(state, 1) is None
    assert lineage_of(state, 2) == PLATFORM
    assert lineage_of(state, 3) == PLATFORM
    assert lineage_of(state, 9) is None


def test_an_import_from_elsewhere_ends_the_lineage() -> None:
    """Fails when a save that declares its text imported from elsewhere keeps the
    lineage of the fork below it, or a row with no `origin` breaks the read."""
    state = fold(
        [
            _fork(1, 1, H1, PLATFORM),
            _save(2, 2, H2, "imported", source={"repo": "example.test/other"}),
            _row(3, "save", 3, H3, source_class="imported", origin=""),
            _save(4, 4, H1),
        ]
    )

    assert lineage_of(state, 1) == PLATFORM
    assert [lineage_of(state, number) for number in (2, 3, 4)] == [None, None, None]


def test_lineage_goes_with_a_deleted_fork_revision() -> None:
    """Fails when a save over a deleted fork still names the original the deleted
    revision was forked from."""
    rows = [_save(1, 1, H1), _fork(2, 2, H2, PLATFORM), _save(3, 3, H3)]
    assert lineage_of(fold(rows), 3) == PLATFORM

    state = fold([*rows, _row(4, "delete", 2, H2)])

    assert lineage_of(state, 2) is None
    assert lineage_of(state, 3) is None


def test_forking_again_replaces_the_lineage() -> None:
    """Fails when a second fork leaves the first fork's original on the revisions at
    or above it, or changes the lineage of the revisions below it."""
    state = fold(
        [
            _fork(1, 1, H1, PLATFORM),
            _save(2, 2, H2),
            _fork(3, 3, H2, DOCS),
            _save(4, 4, H3),
        ]
    )

    found = [lineage_of(state, number) for number in (1, 2, 3, 4)]
    assert found == [PLATFORM, PLATFORM, DOCS, DOCS]


def test_nearest_import_is_the_highest_imported_save_at_or_below() -> None:
    """Fails when the row that decides a lineage is not the highest imported save at
    or below the revision asked: a save above it, a plain save, a deleted fork
    revision, or any row for a revision that is void or was never saved."""
    rows = [
        _fork(1, 1, H1, PLATFORM),
        _save(2, 2, H2),
        _fork(3, 3, H2, DOCS),
        _save(4, 4, H3),
        _save(5, 5, H1, "imported", source={"repo": "example.test/other"}),
    ]
    state = fold(rows)

    found = [nearest_import(state, number) for number in (1, 2, 3, 4, 5, 6)]
    assert [held.revision if held else 0 for held in found] == [1, 1, 3, 3, 5, 0]
    assert found[3] is state.revisions[3] and found[3].row["seq"] == 3
    # A deleted fork revision is not it: the import below it decides again.
    deleted = fold([*rows, _row(6, "delete", 3, H2)])
    below = nearest_import(deleted, 4)
    assert below is not None and below.revision == 1
    assert nearest_import(deleted, 3) is None
    assert nearest_import(fold([_save(1, 1, H1), _save(2, 2, H2)]), 2) is None


def test_a_stored_origin_names_a_fork_only_with_its_four_values() -> None:
    """Fails when an `origin` with no `forked_from`, an empty one, or one that lacks
    the namespace, the name, the revision or the hash is read as a lineage, or a
    whole one is not."""
    assert forked_from_of(json.dumps({"forked_from": PLATFORM})) == PLATFORM
    assert forked_from_of("") is None
    assert forked_from_of("{}") is None
    assert forked_from_of(json.dumps({"source": {"repo": "example.test/notes"}})) is None
    assert forked_from_of(json.dumps({"forked_from": "platform/deploy-notes"})) is None
    for key in PLATFORM:
        partial = {k: v for k, v in PLATFORM.items() if k != key}
        assert forked_from_of(json.dumps({"forked_from": partial})) is None, key
