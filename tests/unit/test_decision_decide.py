"""The cascade's decide table (`server.memory.domain.lineage.decide`, rules R0-R13 of
docs/architecture/decision-lineage.md): one case per rule, standing rows that are not
served, refused edges, and own and earlier incarnations' edges."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from server.memory.domain import lineage
from server.memory.domain.lineage import DECIDABLE_STATUSES, EdgeView, HeadView, Verdict, decide

NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)
M = "00000000-0000-0000-0000-0000000000a1"
EARLIER = "00000000-0000-0000-0000-0000000000a0"
CASCADE = "decision_cascade:deleted"
PRIVACY = "decision_cascade:privacy:retention"


def head(**over: object) -> HeadView:
    base: dict[str, object] = dict(
        served=True,
        tombstoned=False,
        rejected=False,
        trace="",
        version=7,
        memory_id=M,
        other_writer=False,
    )
    base.update(over)
    return HeadView(**base)  # type: ignore[arg-type]


def edge(**over: object) -> EdgeView:
    base: dict[str, object] = dict(
        state="live",
        cause="",
        kept_by="",
        changed_at=None,
        judged_version=7,
        doc_live=True,
        doc_cause="",
        memory_id=M,
    )
    base.update(over)
    return EdgeView(**base)  # type: ignore[arg-type]


GONE = {"doc_live": False, "doc_cause": "deleted"}
GONE_PRIVATE = {"doc_live": False, "doc_cause": "retention"}


def verdict(h: HeadView | None, edges: list[EdgeView], frozen: str = "") -> Verdict:
    return decide(head=h, frozen=frozen, edges=edges, now=NOW)


def test_decidable_statuses_are_the_served_ones() -> None:
    from server.memory.domain import temporal_sql

    assert DECIDABLE_STATUSES == ("active", "conflicted", "proposed")
    assert tuple(temporal_sql.SERVED_STATUSES) != DECIDABLE_STATUSES


@pytest.mark.parametrize(
    ("name", "h", "edges", "frozen", "want"),
    [
        # R0: a row marked wrong decides by its rejection.
        (
            "R0 purge",
            head(served=False, rejected=True),
            [edge(state="refused", **GONE_PRIVATE)],
            "",
            Verdict("delete", "retention"),
        ),
        (
            "R0 stays",
            head(served=False, rejected=True, version=7),
            [edge(state="refused", **GONE)],
            "",
            Verdict("none"),
        ),
        # R1, R2: no head.
        (
            "R1",
            None,
            [edge(cause="retention", memory_id=EARLIER)],
            "",
            Verdict("delete", "retention"),
        ),
        ("R2", None, [edge(**GONE)], "", Verdict("drop")),
        # R2p: a tombstoned head, marked.
        (
            "R2p",
            head(served=False, tombstoned=True, trace=CASCADE),
            [edge(cause="retention")],
            "",
            Verdict("delete", "retention"),
        ),
        # R3, R3r: the cascade's tombstone, every document live again.
        (
            "R3",
            head(served=False, tombstoned=True, trace=CASCADE),
            [edge(state="retired", cause="deleted", changed_at=NOW - timedelta(days=2))],
            "",
            Verdict("revive", "deleted"),
        ),
        (
            "R3r",
            head(served=False, tombstoned=True, trace=CASCADE, other_writer=True),
            [edge(state="retired", cause="deleted", changed_at=NOW - timedelta(days=2))],
            "",
            Verdict("none"),
        ),
        (
            "R3 too late",
            head(served=False, tombstoned=True, trace=CASCADE),
            [edge(state="retired", cause="deleted", changed_at=NOW - timedelta(days=15))],
            "",
            Verdict("none"),
        ),
        # A privacy tombstone is never revived.
        (
            "no revive of a privacy tombstone",
            head(served=False, tombstoned=True, trace=PRIVACY),
            [edge(state="retired", cause="deleted", changed_at=NOW - timedelta(days=2))],
            "",
            Verdict("none"),
        ),
        # R3p: a retired row whose document was then removed for privacy.
        (
            "R3p",
            head(served=False, tombstoned=True, trace=CASCADE),
            [edge(state="retired", cause="deleted", **GONE_PRIVATE)],
            "",
            Verdict("delete", "retention"),
        ),
        (
            "R3p person tombstone",
            head(served=False, tombstoned=True, trace="memory.delete"),
            [edge(state="kept", kept_by="pinned", **GONE_PRIVATE)],
            "",
            Verdict("delete", "retention"),
        ),
        # R4: a writer's own tombstone drops the live edges.
        (
            "R4",
            head(served=False, tombstoned=True, trace="memory.delete"),
            [edge(**GONE)],
            "",
            Verdict("drop"),
        ),
        # R5: a retire stopped between its tombstone and its edge write.
        (
            "R5",
            head(served=False, tombstoned=True, trace=CASCADE),
            [edge(**GONE)],
            "",
            Verdict("retire", "deleted", memory_write=False),
        ),
        (
            "R5 done",
            head(served=False, tombstoned=True, trace=CASCADE),
            [edge(state="retired", cause="deleted", **GONE)],
            "",
            Verdict("none"),
        ),
        # R7-R13: a served head.
        (
            "R7",
            head(),
            [edge(state="retired", cause="deleted", **GONE)],
            "",
            Verdict("keep", "deleted", "restored"),
        ),
        ("R8", head(), [edge(**GONE)], "pinned", Verdict("keep", "deleted", "pinned")),
        (
            "R8 keep wins over privacy",
            head(),
            [edge(**GONE_PRIVATE)],
            "pinned",
            Verdict("keep", "retention", "pinned"),
        ),
        ("R9", head(), [edge(**GONE_PRIVATE)], "", Verdict("delete", "retention")),
        ("R9 marked", head(), [edge(cause="retention")], "", Verdict("delete", "retention")),
        ("R10", head(), [edge(**GONE)], "", Verdict("retire", "deleted")),
        ("R10 one of two live", head(), [edge(**GONE), edge(doc_live=True)], "", Verdict("none")),
        ("R11", head(), [edge(state="kept", kept_by="pinned")], "", Verdict("release")),
        # A person's restore freezes the row only while an own document is gone.
        (
            "R11 ends a restore's freeze",
            head(),
            [edge(state="kept", cause="deleted", kept_by="restored")],
            "restored",
            Verdict("release"),
        ),
        (
            "R9 once a restore's documents are back under the mark",
            head(),
            [
                edge(state="kept", cause="retention", kept_by="restored"),
                edge(
                    state="kept", cause="retention", kept_by="restored", memory_id=EARLIER, **GONE
                ),
            ],
            "restored",
            Verdict("delete", "retention"),
        ),
        (
            "R8 while one of a restore's documents is gone",
            head(),
            [
                edge(state="kept", cause="retention", kept_by="restored"),
                edge(state="kept", cause="retention", kept_by="restored", **GONE),
                edge(state="kept", cause="retention", kept_by="pinned", memory_id=EARLIER, **GONE),
            ],
            "restored",
            Verdict("keep", "retention", "restored"),
        ),
        ("R13", head(), [edge()], "", Verdict("none")),
        ("R13 unjudged", head(), [edge(judged_version=0)], "", Verdict("none")),
        # A proposed head is served: R7-R10 decide it.
        ("proposed", head(), [edge(**GONE)], "", Verdict("retire", "deleted")),
    ],
)
def test_the_decide_table(
    name: str, h: HeadView | None, edges: list[EdgeView], frozen: str, want: Verdict
) -> None:
    assert verdict(h, edges, frozen) == want, name


@pytest.mark.parametrize(
    ("name", "h", "edges", "want"),
    [
        ("a", head(served=False), [edge(**GONE_PRIVATE)], Verdict("delete", "retention")),
        ("b", head(served=False), [edge(cause="erasure")], Verdict("delete", "erasure")),
        ("c", head(served=False, version=7), [edge(judged_version=0, **GONE)], Verdict("judge")),
        ("d", head(served=False, version=7), [edge(judged_version=7, **GONE)], Verdict("none")),
        ("e", head(served=False), [edge(state="kept", kept_by="pinned")], Verdict("release")),
        ("f", head(served=False, rejected=True), [edge(judged_version=0)], Verdict("judge")),
        ("g", head(served=False, rejected=True), [edge(judged_version=7)], Verdict("none")),
        (
            "h",
            head(served=False, rejected=True),
            [
                edge(state="retired", judged_version=0, **GONE),
                edge(state="kept", judged_version=0, **GONE),
            ],
            Verdict("judge"),
        ),
    ],
)
def test_standing_rows_that_are_not_served(
    name: str, h: HeadView, edges: list[EdgeView], want: Verdict
) -> None:
    assert verdict(h, edges) == want, name


@pytest.mark.parametrize(
    ("name", "h", "edges", "want"),
    [
        (
            "a",
            head(served=False, rejected=True),
            [edge(state="refused", **GONE_PRIVATE)],
            Verdict("delete", "retention"),
        ),
        (
            "b",
            head(served=False, rejected=True),
            [edge(state="refused", cause="erasure")],
            Verdict("delete", "erasure"),
        ),
        ("c", head(served=False, rejected=True), [edge(state="refused", **GONE)], Verdict("none")),
        ("d", None, [edge(state="refused", **GONE, memory_id=EARLIER)], Verdict("none")),
        ("e", head(), [edge(state="refused", **GONE_PRIVATE)], Verdict("delete", "retention")),
        (
            "f",
            head(served=False, rejected=True),
            [edge(**GONE_PRIVATE)],
            Verdict("delete", "retention"),
        ),
        ("g", head(served=False, rejected=True), [edge(state="refused")], Verdict("none")),
    ],
)
def test_refused_edges(name: str, h: HeadView | None, edges: list[EdgeView], want: Verdict) -> None:
    got = verdict(h, edges, frozen="pinned" if name == "e" else "")
    assert got == want, name
    assert got.action != "release", name


def test_a_head_none_with_live_and_kept_edges_is_dropped() -> None:
    # `drop` names the key; the store drops only its live edges.
    assert verdict(None, [edge(**GONE), edge(state="kept", kept_by="pinned", **GONE)]) == Verdict(
        "drop"
    )


@pytest.mark.parametrize(
    ("name", "h", "own", "earlier", "frozen", "want"),
    [
        (
            "a",
            head(),
            [edge()],
            [edge(state="retired", cause="deleted", memory_id=EARLIER, **GONE)],
            "",
            Verdict("none"),
        ),
        (
            "b",
            head(),
            [edge(**GONE)],
            [edge(state="retired", cause="deleted", memory_id=EARLIER, **GONE)],
            "",
            Verdict("retire", "deleted"),
        ),
        (
            "c",
            head(),
            [edge(**GONE_PRIVATE)],
            [edge(state="retired", cause="deleted", memory_id=EARLIER, **GONE)],
            "",
            Verdict("delete", "retention"),
        ),
        (
            "d",
            head(),
            [edge(**GONE)],
            [edge(state="kept", kept_by="restored", memory_id=EARLIER, **GONE)],
            "",
            Verdict("retire", "deleted"),
        ),
        (
            "e",
            head(),
            [edge(**GONE)],
            [edge(state="refused", memory_id=EARLIER, **GONE)],
            "",
            Verdict("retire", "deleted"),
        ),
        (
            "f",
            head(),
            [],
            [edge(state="retired", cause="deleted", memory_id=EARLIER, **GONE)],
            "",
            Verdict("none"),
        ),
        (
            "g",
            head(),
            [edge()],
            [edge(state="retired", cause="deleted", memory_id=EARLIER, **GONE_PRIVATE)],
            "",
            Verdict("delete", "retention"),
        ),
        (
            "h",
            head(),
            [edge()],
            [edge(state="retired", cause="deleted", memory_id=EARLIER, **GONE_PRIVATE)],
            "pinned",
            Verdict("keep", "retention", "pinned"),
        ),
        (
            "i",
            head(),
            [edge()],
            [edge(state="retired", cause="erasure", memory_id=EARLIER, **GONE)],
            "",
            Verdict("delete", "erasure"),
        ),
        (
            "j",
            head(served=False, tombstoned=True, trace=CASCADE),
            [edge(state="retired", cause="deleted", changed_at=NOW - timedelta(days=2))],
            [edge(state="retired", cause="deleted", memory_id=EARLIER, **GONE)],
            "",
            Verdict("revive", "deleted"),
        ),
    ],
)
def test_own_and_earlier_incarnations(
    name: str,
    h: HeadView,
    own: list[EdgeView],
    earlier: list[EdgeView],
    frozen: str,
    want: Verdict,
) -> None:
    assert verdict(h, [*own, *earlier], frozen) == want, name


def test_the_privacy_cause_reads_own_edges_first() -> None:
    own = [edge(**GONE), edge(**GONE_PRIVATE)]
    earlier = [edge(cause="erasure", memory_id=EARLIER)]
    assert lineage.privacy_cause(own, earlier) == "retention"
    assert lineage.privacy_cause([edge(**GONE)], earlier) == "erasure"
    assert lineage.privacy_cause([edge(**GONE)], []) == ""


def test_a_verdict_names_the_first_gone_document_when_no_privacy() -> None:
    edges = [edge(**GONE), replace(edge(**GONE), doc_cause="moved")]
    assert verdict(head(), edges) == Verdict("retire", "deleted")
