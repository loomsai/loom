"""Legal holds as values: labels, targets, the held set, rows of an unknown state or kind,
the confirm hash and the SQL fragments' shape."""

from __future__ import annotations

from datetime import datetime

import pytest

from server.core.errors import ValidationError
from server.knowledge.domain import legal_holds as d
from server.knowledge.domain.legal_holds import (
    HeldSet,
    Hold,
    HoldsUnreadable,
    Target,
    held_set_of,
    hold_from_row,
    hold_label,
    normalized_targets,
    parse_hold_label,
    placer_name,
    source_names_of,
    unreadable_message,
    would_run_sha256,
)

T = datetime(2026, 12, 3, 9, 30)


def _row(**kw: object) -> dict[str, object]:
    row: dict[str, object] = {
        "org": "acme",
        "namespace": "legal",
        "hold_no": 7,
        "state": "active",
        "reason": "Matter 2026-14",
        "targets": [("source", "a", "id-a"), ("document", "docs://x", "")],
        "placed_by": "human:ana@acme.com",
        "placed_at": T,
        "updated_by": "human:ana@acme.com",
        "updated_at": T,
        "released_by": "",
        "released_at": None,
        "erased_at": None,
        "version": 3,
    }
    row.update(kw)
    return row


def _hold(no: int, *targets: tuple[str, str], state: str = "active") -> Hold:
    return hold_from_row(_row(hold_no=no, state=state, targets=[(k, v, "") for k, v in targets]))


def test_labels_round_trip() -> None:
    assert hold_label(7) == "H-7"
    assert parse_hold_label("H-7") == parse_hold_label(" h-7 ") == 7
    for bad in ("H-0", "H-07", "7", "H-", "H-1234567890", "X-7"):
        with pytest.raises(ValueError):
            parse_hold_label(bad)


def test_a_row_reads_as_a_hold() -> None:
    hold = hold_from_row(_row())
    assert hold.label == "H-7"
    assert hold.targets == (Target("source", "a", "id-a"), Target("document", "docs://x", ""))


def test_a_row_this_build_cannot_read_is_unreadable_never_no_hold() -> None:
    with pytest.raises(HoldsUnreadable):
        hold_from_row(_row(state="suspended"))
    with pytest.raises(HoldsUnreadable):
        hold_from_row(_row(targets=[("channel", "x", "")]))


def test_targets_are_normalized_and_deduplicated() -> None:
    got = normalized_targets(
        [("source", " Weekly-Planning"), ("source", "weekly-planning"), ("document", " docs://x ")]
    )
    assert [t.key() for t in got] == ["source:weekly-planning", "document:docs://x"]
    with pytest.raises(ValidationError):
        normalized_targets([("channel", "x")])
    with pytest.raises(ValidationError):
        normalized_targets([("document", "  ")])


def test_the_held_set_covers_by_any_source_tag_or_address() -> None:
    held = held_set_of([_hold(7, ("source", "a")), _hold(9, ("source", "a"), ("document", "u"))])
    assert held.covers({"b", "a"}, "v") == (7, 9)
    assert held.covers("a", "v") == (7, 9)
    assert held.covers(None, "u") == (9,)
    assert held.covers({"b"}, "v") == ()
    assert held.has_sources() and not held.empty()
    assert held.source_tags() == ["source:a"]
    assert HeldSet({}, {}).empty()


def test_a_released_hold_holds_nothing() -> None:
    with pytest.raises(ValueError):
        held_set_of([_hold(7, ("source", "a"), state="released")])


def test_source_names_and_placer() -> None:
    assert source_names_of(["source:a", "team", "source:b"]) == {"a", "b"}
    assert placer_name("human:ana@acme.com") == "ana@acme.com"


def test_the_hash_changes_with_what_runs_and_what_is_let_go() -> None:
    def h(
        label: str = "H-7", keys: tuple[str, ...] = ("k1",), counts: dict[str, int] | None = None
    ) -> str:
        return would_run_sha256(
            label,
            list(keys),
            groups=(),
            counts=counts if counts is not None else {"retention": 3},
            erasures=[],
            still_held=[],
            truncated=False,
        )

    base = h()
    assert len(base) == 64 and base == h(keys=("k1",))
    assert base != h(label="H-8")
    assert base != h(keys=("k2",))
    assert base != h(counts={"retention": 4})
    assert h(keys=("a", "b")) == h(keys=("b", "a"))


def test_unreadable_messages_name_what_did_not_happen() -> None:
    assert "nothing was deleted" in unreadable_message("delete")
    assert "nothing was moved" in unreadable_message("move")
    with pytest.raises(KeyError):
        unreadable_message("archive")


def test_the_sql_reads_the_head_and_fails_on_an_unknown_kind() -> None:
    assert "loom.documents FINAL" in d.HELD_DOCUMENTS_SQL
    assert "throwIf(t.kind NOT IN ('source', 'document')" in d.HELD_TARGETS_SQL
    assert "{held_ns:Array(String)}" in d.HELD_DOCUMENTS_SQL
    for fragment in (d.HELD_DOCUMENTS_SQL, d.released_sql(), d.covered_sql()):
        assert "ALTER" not in fragment and "DELETE" not in fragment
