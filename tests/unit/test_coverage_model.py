"""The coverage block of an answer about the past: complete exactly when no gap is
listed, closed lists for kinds, levels and reasons, and one summary line that always
ends with the two standing sentences."""

from __future__ import annotations

import re
import typing
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from server.core.past_time import (
    CLOCK_MARGIN_S,
    KIND_LEVELS,
    Gap,
    Instants,
    KindCoverage,
    ValidBasis,
    build_coverage,
    kind_coverage,
    record_bound_ns,
    settle_seconds,
    summary_sentence,
)
from server.core.read_envelope import Coverage

K = datetime(2026, 3, 4, 10, 0, 0, tzinfo=UTC)
V = datetime(2026, 1, 7, 0, 0, 0, tzinfo=UTC)
RETAINED = datetime(2025, 11, 2, 8, 30, tzinfo=UTC)
STANDING = (
    " Content removed on request or by a retention window is not returned."
    " Access is checked as of now."
)
MEMORY = KindCoverage(kind="memory", level="exact", retained_from=RETAINED)


def _record(settled: bool = True) -> Instants:
    return Instants("record", record_bound_ns(K), settled=settled)


def _build(
    instants: Instants,
    gaps: list[Gap],
    *,
    kinds: list[KindCoverage] | None = None,
    todays: list[str] | None = None,
    retention_days: int | None = None,
    valid_basis: ValidBasis | None = None,
) -> Coverage:
    return build_coverage(
        instants,
        namespace="team-a",
        kinds=[MEMORY] if kinds is None else kinds,
        gaps=gaps,
        todays=todays or [],
        retention_days=retention_days,
        valid_basis=valid_basis,
    )


def test_complete_iff_no_gap() -> None:
    """`complete` follows `gaps` and nothing else: fails when a listed gap leaves the
    answer complete, or when today's ranking or an unsettled read makes it incomplete."""
    whole = _build(_record(settled=False), [], todays=["ranking", "vectors", "access"])
    assert whole.complete and whole.gaps == []
    assert not whole.precision.settled
    for reason in (
        "before_retained_history",
        "retention_window",
        "not_recorded",
        "pending",
        "cut",
        "date_not_stated",
        "below_precision",
        "todays",
    ):
        part = _build(_record(), [Gap(kind="memory", reason=reason)])  # type: ignore[arg-type]
        assert not part.complete and "incomplete: " in part.summary, reason


def test_the_block_carries_the_instants_and_the_precision_read_on() -> None:
    """Fails when the block names another instant than the read used, or a precision
    other than the settle window in force."""
    both = Instants("both", record_bound_ns(K), V, settled=False)
    block = _build(both, [], retention_days=90, valid_basis=ValidBasis(stated=2, first_write=1))
    assert (block.clock, block.known_as_of, block.as_of) == ("both", K, V)
    assert block.record_defaulted is False and block.namespace == "team-a"
    assert block.precision.model_dump() == {
        "record_clock": "server_stamp_ns",
        "tolerance_s": CLOCK_MARGIN_S,
        "settle_s": settle_seconds(),
        "documents_s": 1,
        "settled": False,
    }
    assert block.retention_days == 90
    assert block.valid_basis is not None
    assert block.valid_basis.model_dump() == {"stated": 2, "anchor": 0, "first_write": 1}
    held_now = _build(Instants("world", record_bound_ns(K), V, record_defaulted=True), [])
    assert held_now.record_defaulted and held_now.valid_basis is None


def test_unknown_reason_kind_or_level_refused() -> None:
    """The three lists are closed: a value outside one fails validation, so a block
    cannot carry a reason, kind or level a reader has no meaning for."""
    with pytest.raises(ValidationError):
        Gap(kind="memory", reason="unknown")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Gap(kind="emails", reason="cut")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        KindCoverage(kind="emails", level="exact")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        KindCoverage(kind="memory", level="partial")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Gap(kind="memory", reason="date_not_stated", count=-1)
    for kind in (
        "memory",
        "shared",
        "documents",
        "skills",
        "guides",
        "receipts",
        "graph",
        "conversations",
        "code",
        "tracker",
    ):
        for level in ("exact", "identified", "today_only", "none"):
            assert KindCoverage(kind=kind, level=level).level == level  # type: ignore[arg-type]


def test_summary_ends_with_the_two_standing_sentences() -> None:
    """Every summary ends with the two fixed sentences, whatever the clock, the kinds
    and the gaps: fails when a shape of the block drops or reorders them."""
    documents = KindCoverage(kind="documents", level="identified")
    graph = KindCoverage(kind="graph", level="today_only")
    shapes = [
        _build(_record(), []),
        _build(_record(), [], kinds=[]),
        _build(_record(), [], kinds=[KindCoverage(kind="memory", level="exact")]),
        _build(Instants("world", record_bound_ns(K), V, record_defaulted=True), []),
        _build(Instants("both", record_bound_ns(K), V), [Gap(kind="memory", reason="pending")]),
        _build(_record(), [], kinds=[MEMORY, documents, graph], todays=["ranking", "access"]),
        _build(_record(), [Gap(kind="documents", reason="cut")], kinds=[documents]),
    ]
    for block in shapes:
        assert block.summary.endswith(STANDING), block.summary
        assert block.summary.count("Access is checked as of now.") == 1
    assert shapes[1].summary.startswith("Memory as recorded at 2026-03-04 10:00:00 UTC")
    assert " in namespace team-a: complete." in shapes[2].summary


def test_summary_example() -> None:
    """The sentence grammar, word for word."""
    assert _build(_record(), []).summary == (
        "Memory as recorded at 2026-03-04 10:00:00 UTC in namespace team-a: complete from "
        "2025-11-02. Content removed on request or by a retention window is not returned. "
        "Access is checked as of now."
    )
    documents = KindCoverage(kind="documents", level="identified")
    graph = KindCoverage(kind="graph", level="today_only")
    assert summary_sentence(
        clock="world",
        known_as_of=K,
        as_of=V,
        namespace="team-a",
        kinds=[MEMORY, documents, graph],
        gaps=[],
        todays=["ranking", "vectors", "access"],
    ) == (
        "Memory about 2026-01-07 00:00:00 UTC as held now in namespace team-a: complete from "
        "2025-11-02. Documents: identified. Graph: today only. Ranking and vectors are today's."
        + STANDING
    )
    # An answer that names no namespace (an id that resolves to none) leaves the clause out.
    assert summary_sentence(
        clock="record", known_as_of=K, as_of=None, namespace="", kinds=[], gaps=[], todays=[]
    ) == ("Memory as recorded at 2026-03-04 10:00:00 UTC: complete." + STANDING)
    assert summary_sentence(
        clock="both",
        known_as_of=K,
        as_of=V,
        namespace="team-a",
        kinds=[documents],
        gaps=[
            Gap(kind="documents", reason="before_retained_history"),
            Gap(kind="documents", reason="retention_window"),
            Gap(kind="documents", reason="not_recorded"),
            Gap(kind="documents", reason="pending"),
            Gap(kind="documents", reason="cut"),
            Gap(kind="documents", reason="date_not_stated", count=3),
            Gap(kind="documents", reason="below_precision"),
            Gap(kind="documents", reason="todays"),
        ],
        todays=["title", "tags", "ranking"],
    ) == (
        "Documents about 2026-01-07 00:00:00 UTC as recorded at 2026-03-04 10:00:00 UTC in "
        "namespace team-a: incomplete: the time asked is before retained history; a retention "
        "window removed content; history of this kind is not recorded; writes near the time "
        "asked may still arrive; the answer was cut at its bound; 3 items have no stated date; "
        "the time asked is finer than the recorded precision; today's state stands in for part "
        "of the content. Title, tags and ranking are today's." + STANDING
    )


def test_kind_levels_come_from_one_table() -> None:
    """One table gives each kind its level and the reason of a level that is not exact:
    it names every kind once, a content read's memory entry is built from it, and the
    table of the feature page is its copy. Fails when a kind is added without a level,
    when a level other than exact has no reason, or when the page and the code differ."""
    kinds = typing.get_args(typing.get_type_hints(KindCoverage)["kind"])
    assert tuple(KIND_LEVELS) == kinds
    for kind, (level, reason) in KIND_LEVELS.items():
        assert (reason is None) == (level == "exact"), kind
        built = kind_coverage(kind, retained_from=RETAINED if kind == "memory" else None)
        assert (built.kind, built.level, built.reason) == (kind, level, reason)
    assert kind_coverage("memory", retained_from=RETAINED) == MEMORY
    assert KIND_LEVELS["graph"] == ("today_only", "the graph is read as projected today")
    from server.core.paths import REPO_ROOT

    page = REPO_ROOT / "docs" / "features" / "memory" / "past-time-reads.md"
    section = page.read_text().split("## What can be answered", 1)[1].split("\n## ", 1)[0]
    rows = re.findall(r"^\| `(\w+)`\s*\| `(\w+)`\s*\|([^|]*)\|$", section, flags=re.M)
    assert {kind: (level, why.strip() or None) for kind, level, why in rows} == KIND_LEVELS
    assert [kind for kind, _, _ in rows] == list(KIND_LEVELS)


def test_the_sentence_names_no_kind_a_read_of_the_past_does_not_read() -> None:
    """A block that names every kind states in its sentence only the further kinds a
    read of the past reads: "Receipts: none." would read as a namespace that holds no
    receipts. The kinds stay in `kinds`. Fails when a kind at `none` is in the sentence."""
    kinds = [kind_coverage("memory", retained_from=RETAINED)]
    kinds += [kind_coverage(kind) for kind in KIND_LEVELS if kind != "memory"]
    block = _build(_record(), [], kinds=kinds)
    assert [k.kind for k in block.kinds] == list(KIND_LEVELS)
    assert block.summary == (
        "Memory as recorded at 2026-03-04 10:00:00 UTC in namespace team-a: complete from "
        "2025-11-02. Shared copies: complete. Documents: identified. Skills: exact. Guides: "
        "exact. Graph: today only." + STANDING
    )


def test_a_time_before_retained_history_says_where_the_history_starts() -> None:
    """The sentence of an answer for a time before the retained history names the day
    the history starts when the block states it, and keeps its words when it does not."""
    gap = [Gap(kind="memory", reason="before_retained_history")]
    assert _build(_record(), gap).summary.startswith(
        "Memory as recorded at 2026-03-04 10:00:00 UTC in namespace team-a: incomplete: the "
        "time asked is before retained history, which starts 2025-11-02."
    )
    undated = _build(_record(), gap, kinds=[KindCoverage(kind="memory", level="exact")])
    assert "incomplete: the time asked is before retained history." in undated.summary
