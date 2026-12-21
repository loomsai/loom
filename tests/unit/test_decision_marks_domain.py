"""How a change of a decision a document rests on reads on its edge and its decision mark
(`knowledge.domain.decision_marks`), and how a mark stops naming a decision that holds no
row (`marks.scrub_parts`). CH-free."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from server.knowledge.domain import marks
from server.knowledge.domain.decision_marks import (
    DecisionChange,
    Now,
    Seen,
    addresses_in,
    classify,
    plan_document,
)
from server.knowledge.domain.document_links import EdgeFacts
from server.knowledge.domain.marks import Mark, Part
from server.memory.domain.decision_digest import NO_OUTCOME

ORG = "acme"
DOC = ("team-arch", "design/retry.md")
D = "decision:3f9a0c2e7b1d4a55"
D2 = "decision:0011223344556677"
ADDRESS = f"code-shop/{D}"
SUCCESSOR = f"code-shop/{D2}"
CLAIMS, OUTCOME = "c" * 32, "o" * 32
AT = datetime(2026, 12, 1, 12, 0, 0)
CHANGED = datetime(2026, 12, 1, 11, 59, 0)


def _edge(**kw: object) -> EdgeFacts:
    base: dict[str, object] = {
        "edge_id": "e1",
        "kind": "rests_on",
        "target_namespace": "code-shop",
        "target_uri": D,
        "target_key": 7,
        "target_revision": 2,
        "target_sha256": CLAIMS + OUTCOME,
        "target_user_id": "-",
        "state": "live",
        "target_revision_now": 2,
        "declared_by": "frontmatter",
        "row_version": 100,
    }
    return EdgeFacts(**(base | kw))  # type: ignore[arg-type]


def _now(**kw: object) -> Now:
    base: dict[str, object] = {
        "exists": True,
        "live": True,
        "ordinal": 2,
        "claims": CLAIMS,
        "outcome": OUTCOME,
        "success": None,
        "departure": None,
        "successor": "",
        "changed_at": CHANGED,
        "team_live": True,
        "last_user_id": "-",
    }
    return Now(**(base | kw))  # type: ignore[arg-type]


def _plan(edge: EdgeFacts, now: Now, mark: Mark | None = None, *, at: datetime = AT):  # type: ignore[no-untyped-def]
    return plan_document(DOC, [(edge, now)], mark, org=ORG, at=at, checked_at=at)


def test_classify() -> None:
    """Fails when a change of the decision a document saw reads as another kind, when a
    departed key a confirm kept is marked again, or when an outcome reset marks."""
    seen = Seen.of(_edge())
    assert classify(seen, _now()) is None
    assert classify(seen, _now(claims="d" * 32)) == DecisionChange("revised")
    assert classify(seen, _now(outcome="p" * 32, success=True)) == DecisionChange(
        "outcome_recorded", worked=True
    )
    assert classify(seen, _now(outcome=NO_OUTCOME)) is None
    departed = _now(live=False, departure="superseded", successor=SUCCESSOR)
    assert classify(seen, departed) == DecisionChange("superseded", successor=SUCCESSOR)
    assert classify(seen, _now(live=False, departure=None)) == DecisionChange("retired")
    assert classify(seen, _now(live=False, departure="expired")) == DecisionChange("expired")
    assert classify(Seen.of(_edge(state="deleted")), departed) is None


def test_plan_document_opens_updates_returns_and_goes() -> None:
    """Fails when a retry opens another episode, an advance does not update the part in
    place, a decision back at what the document saw does not close `decision_returned`,
    or a decision that holds no row is not closed `decision_gone` with its edge ended and
    its address scrubbed from the mark."""
    revised = _now(claims="d" * 32, ordinal=3)
    opened = _plan(_edge(), revised)
    again = _plan(_edge(), revised)
    assert opened.mark is not None and again.mark is not None
    assert opened.mark[0] is None and opened.mark[1].mark_id == again.mark[1].mark_id
    assert (opened.opened, opened.updated) == (1, 0)
    mark = opened.mark[1]
    (part,) = mark.parts
    assert (part["key"], part["state"], part["change_kind"]) == (ADDRESS, "revised", "revised")
    assert (part["revision_used"], part["revision_now"]) == (2, 3)
    assert part["changed_at"] == marks.iso(CHANGED)
    (w,) = opened.edges.writes
    assert w.fields["state"] == "revised" and w.fields["target_revision_now"] == 3
    edge = _edge(state="revised", target_revision_now=3)
    # nothing differs: nothing to write
    assert _plan(edge, revised, mark).empty
    # superseded: the open part takes the new kind and successor, in place
    gone_by = _now(live=False, departure="superseded", successor=SUCCESSOR, ordinal=4)
    moved = _plan(edge, gone_by, mark)
    assert moved.mark is not None and moved.mark[1].mark_id == mark.mark_id
    assert (moved.opened, moved.updated) == (0, 1)
    (part,) = moved.mark[1].parts
    assert (part["change_kind"], part["state"], part["successor"]) == (
        "superseded",
        "deleted",
        SUCCESSOR,
    )
    assert moved.edges.writes[0].fields["state"] == "deleted"
    # back at the text seen: the part closes decision_returned and the edge goes live
    back = _plan(edge, _now(ordinal=5), mark)
    assert back.mark is not None and back.closed == 1
    assert back.mark[1].parts[0]["how"] == "decision_returned" and not back.mark[1].open
    assert back.edges.writes[0].fields["state"] == "live"
    # no row left: closed decision_gone, the edge ended, then the address scrubbed
    gone = _plan(edge, _now(exists=False, live=False), mark)
    assert gone.gone == {ADDRESS} and gone.edges.writes[0].end
    assert gone.mark is not None and gone.mark[1].parts[0]["how"] == "decision_gone"
    assert gone.mark[1].parts[0]["key"] == ADDRESS  # the close names the part
    assert gone.scrub is not None and gone.scrub[0] is gone.mark[1]
    (scrubbed,) = gone.scrub[1].parts
    assert scrubbed["key"] == "erased:0" and scrubbed["how"] == "decision_gone"
    assert [m[1] for m in gone.moves()] == [gone.mark[1], gone.scrub[1]]


def test_a_gone_successor_is_scrubbed_from_another_part() -> None:
    """Fails when a part whose successor names a decision that holds no row keeps it."""
    superseded = _plan(_edge(), _now(live=False, departure="superseded", successor=SUCCESSOR))
    assert superseded.mark is not None
    mark = superseded.mark[1]
    edge2 = _edge(edge_id="e2", target_uri=D2, row_version=200)
    edge = _edge(state="deleted")
    plan = plan_document(
        DOC,
        [
            (edge, _now(live=False, departure="superseded", successor=SUCCESSOR)),
            (edge2, _now(exists=False, live=False)),
        ],
        mark,
        org=ORG,
        at=AT,
        checked_at=AT,
    )
    assert plan.scrub is not None
    (part,) = plan.scrub[1].parts
    assert part["key"] == ADDRESS and part["successor"] == ""


def test_plan_document_writes_the_edge_user() -> None:
    """Fails when an edge's target_user_id does not follow `edge_user` on a change, a
    return, a key back after a confirm or a change of the key's rows, or when an edge
    already at it is written again."""
    edge = _edge(target_user_id="u1")
    revised = _plan(edge, _now(claims="d" * 32, team_live=True, last_user_id="u1"))
    assert revised.edges.writes[0].fields["target_user_id"] == "-"
    assert revised.mark is not None
    mark = revised.mark[1]
    back = _plan(_edge(state="revised", target_user_id="u1"), _now(), mark)
    assert back.edges.writes[0].fields["target_user_id"] == "-"
    confirmed = _plan(_edge(state="deleted", target_user_id="u1"), _now())
    assert confirmed.mark is None
    assert confirmed.edges.writes[0].fields == {
        "state": "live",
        "target_revision_now": 2,
        "target_user_id": "-",
        "checked_at": AT,
    }
    owner = _plan(edge, _now(team_live=True))
    assert owner.mark is None
    assert owner.edges.writes[0].fields == {"target_user_id": "-", "checked_at": AT}
    alone = _plan(_edge(target_user_id="-"), _now(team_live=False, last_user_id="u1"))
    assert alone.edges.writes[0].fields == {"target_user_id": "u1", "checked_at": AT}
    assert _plan(_edge(target_user_id="u1"), _now(team_live=False, last_user_id="u1")).empty


def test_seen_digest_and_version_never_change() -> None:
    """Fails when an edge version the plan writes moves what the document saw."""
    edge = _edge()
    for now in (
        _now(claims="d" * 32, ordinal=3),
        _now(live=False, departure="retired"),
        _now(exists=False, live=False),
        _now(team_live=False, last_user_id="u9"),
    ):
        for w in _plan(edge, now).edges.writes:
            assert "target_revision" not in w.fields and "target_sha256" not in w.fields


def test_plan_is_empty_when_nothing_differs() -> None:
    """Fails when a same-text re-record, a tag edit or a pin (only the ordinal moved)
    claims a document, or when the open part of a revised decision re-recorded with the
    same text writes its edge."""
    assert _plan(_edge(), _now(ordinal=9)).empty
    revised = _now(claims="d" * 32, ordinal=3)
    opened = _plan(_edge(), revised)
    assert opened.mark is not None
    edge = _edge(state="revised", target_revision_now=3)
    rerecorded = _plan(edge, replace(revised, ordinal=4), opened.mark[1])
    assert rerecorded.mark is not None and not rerecorded.edges.writes
    assert rerecorded.mark[1].parts[0]["revision_now"] == 4


def test_changed_at_stays_when_the_state_has_none() -> None:
    """Fails when a part's change time follows the clock while the state has none, which
    would rewrite the part on every pass."""
    revised = _now(claims="d" * 32, changed_at=None)
    opened = _plan(_edge(), revised)
    assert opened.mark is not None
    assert opened.mark[1].parts[0]["changed_at"] == marks.iso(AT)
    edge = _edge(state="revised")
    assert _plan(edge, revised, opened.mark[1], at=datetime(2026, 12, 2)).empty


def _part(key: str, *, successor: str = "", kind: str = "decision") -> Part:
    p = marks._new_part(
        marks.PartChange(
            key=key,
            kind=kind,
            channel="frontmatter",
            declared="",
            state="revised",
            change_kind="revised",
            commit="",
            author="",
            place=None,
            was=None,
            successor=successor,
        ),
        AT,
    )
    return p


def test_scrub_parts_rewrites_keys_and_successors() -> None:
    """Fails when a scrubbed key is not `erased:<index>`, a successor in `gone` is kept,
    or a mark naming nothing in `gone` comes back as a new object."""
    parts = (_part(f"team-arch/{D2}", successor=ADDRESS), _part(ADDRESS))
    out = marks.scrub_parts(parts, {ADDRESS})
    assert [p["key"] for p in out] == [f"team-arch/{D2}", "erased:1"]
    assert out[0]["successor"] == ""
    assert out[0]["opened_at"] == parts[0]["opened_at"]
    opened = _plan(_edge(), _now(claims="d" * 32))
    assert opened.mark is not None
    assert (
        marks.scrub_addresses(opened.mark[1], {"code-shop/decision:ffffffffffffffff"})
        is (opened.mark[1])
    )


def test_addresses_in_reads_decision_parts_only() -> None:
    """Fails when an `erased:<i>` key, a part of another kind or an address of another
    namespace is read as an address of the namespaces asked."""
    parts = (
        _part(ADDRESS, successor=f"team-arch/{D2}"),
        _part("erased:1"),
        _part(f"code-shop/{D2}", kind="symbol"),
    )
    assert addresses_in(parts, {"code-shop"}) == {ADDRESS}
    assert addresses_in(parts) == {ADDRESS, f"team-arch/{D2}"}
