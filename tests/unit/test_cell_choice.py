"""Which cell a created org goes to (server/router/cell_choice.py): the room rule, its
ties, and the sign-in gate on the registered fingerprints. The locks and the judging of the
locked row run against a real Postgres in tests/integration/test_org_directory_pg.py."""

from __future__ import annotations

from collections import Counter
from typing import Any

from server.router import cell_choice


def _cell(name: str, limit: int | None = None, placed: int = 0, **fields: Any) -> dict[str, Any]:
    return {
        "cell": name,
        "placements_max": limit,
        "placed": placed,
        "current_fp": {"v": 1, "fields": fields},
        "next_fp": None,
    }


def _choose(cells: list[dict[str, Any]], times: int) -> Counter[str]:
    """`times` creates, each placed on the best open cell and counted back into it."""
    chosen: Counter[str] = Counter()
    for _ in range(times):
        room = [
            c for c in cells if c["placements_max"] is None or c["placed"] < c["placements_max"]
        ]
        best = cell_choice.ranked(room)[0]
        next(c for c in cells if c["cell"] == best)["placed"] += 1
        chosen[best] += 1
    return chosen


def _placed(cells: list[dict[str, Any]]) -> tuple[int, ...]:
    return tuple(c["placed"] for c in cells)


def test_limits_100_and_300_split_new_orgs_by_room_until_both_are_full() -> None:
    cells = [_cell("a", 100), _cell("b", 300)]
    _choose(cells, 200)
    # Filling both alike (round-robin, or the first with room) would give 100:100.
    assert _placed(cells) == (50, 150)
    _choose(cells, 200)
    assert _placed(cells) == (100, 300)
    assert cell_choice.ranked([c for c in cells if c["placed"] < c["placements_max"]]) == []


def test_an_unlimited_cell_counts_the_largest_limit_and_takes_the_rest() -> None:
    cells = [_cell("a"), _cell("b")]
    _choose(cells, 400)
    assert _placed(cells) == (200, 200)
    cells = [_cell("a", 100), _cell("b")]
    _choose(cells, 100)
    assert _placed(cells) == (50, 50)
    _choose(cells, 100)
    assert _placed(cells) == (100, 100)
    _choose(cells, 50)
    assert _placed(cells) == (100, 150)  # the limited cell is full


def test_a_fuller_cell_waits_until_the_ratios_meet() -> None:
    cells = [_cell("a", 100, placed=60), _cell("b", 300)]
    _choose(cells, 180)
    assert _placed(cells) == (60, 180)  # 0.6 each
    _choose(cells, 60)
    assert _placed(cells) == (75, 225)


def test_with_no_limit_the_fewest_placements_win_and_ties_go_to_the_lowest_name() -> None:
    cells = [_cell("c", placed=3), _cell("b", placed=2), _cell("a", placed=2)]
    assert cell_choice.ranked(cells) == ["a", "b", "c"]
    assert cell_choice.ranked([_cell("b", 10, 5), _cell("a", 20, 10)]) == ["a", "b"]


def test_only_password_cells_take_created_orgs_and_only_when_the_create_says_so() -> None:
    first, later = _cell("eu-1"), _cell("eu-2")
    idp = _cell("eu-3", oidc_issuer="https://idp.example")
    assert cell_choice.eligible(first, [later, idp], any_cell=True) == [first, later]
    # A create from a first cell of the build before: the first cell only.
    assert cell_choice.eligible(first, [later], any_cell=False) == [first]
    # The first cell signs in through an IdP, in its current or its next value.
    for value in ("current_fp", "next_fp"):
        first_idp = {**first, value: {"v": 1, "fields": {"oidc_issuer": "https://idp.example"}}}
        assert cell_choice.eligible(first_idp, [later], any_cell=True) == [first_idp]
    pending = {**later, "next_fp": {"v": 1, "fields": {"oidc_issuer": "https://idp.example"}}}
    assert cell_choice.eligible(first, [pending], any_cell=True) == [first]
    # A row with no fingerprint yet (a cell before attach/begin) names no issuer.
    assert not cell_choice.signs_in_through_idp({"current_fp": None, "next_fp": None})
