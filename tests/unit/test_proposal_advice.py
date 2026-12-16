"""The advice on a pending proposal and the reasons for it: `ready` with `accept` emptied
by a blocker, a rejection from the policy's fail limit alone, at least one reason on every
row in one fixed order, and `memory.proposals` computing it for the rows it returns from
what it serves the caller."""

from __future__ import annotations

from datetime import datetime, timedelta
from itertools import product
from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.api.models_proposals import MemoryProposalsInput, MemoryProposalsOutput
from server.memory.app import capture_review, proposals, proposals_ops
from server.memory.domain import proposal_advice
from server.memory.domain.proposal_advice import REASON_TITLES, STALE_AFTER_DAYS, advise
from server.memory.domain.proposal_policy import ProposalPolicy
from tests.unit.ch_fake import RecordingCH
from tests.unit.proposal_history import no_text_history

_NOW = datetime(2026, 3, 1, 12, 0, 0)
_NEW = _NOW - timedelta(days=1)
_OLD = _NOW - timedelta(days=90)
# The codes in the order a row lists them: what decides, what blocks an acceptance, what
# informs.
_ORDER = [
    "policy_ready",
    "policy_reject",
    "contradicts_fact",
    "harm_reported",
    "usage_unread",
    "sensitive",
    "checks_required",
    "policy_unmet",
    "untested",
    "stale",
    "proposal_changed",
    "source_unavailable",
    "same_text_pending",
]
# A row at the pass threshold that nothing blocks.
_READY: dict[str, Any] = {
    "ready": "accept",
    "graded_passes": 2,
    "graded_fails": 0,
    "conflicted": False,
    "harm_count": 0,
    "used_count": 2,
    "sensitivity": "",
    "usage_read": True,
    "created_at": _NEW,
    "now": _NOW,
}
_BLOCKERS = {
    "contradicts_fact": {"conflicted": True},
    "harm_reported": {"harm_count": 1},
    "usage_unread": {"usage_read": False, "used_count": 0},
    "sensitive": {"sensitivity": "high"},
    "checks_required": {"checks_held": True},
}


def _codes(**over: Any) -> tuple[str, list[str]]:
    advice, reasons = advise(**{**_READY, **over})
    return advice, [r.code for r in reasons]


def _every_row() -> list[dict[str, Any]]:
    """Every combination of the inputs a listing can hand the function, and the ones it
    cannot (a row `ready` with no graded run)."""
    return [
        {
            "ready": ready,
            "graded_passes": passes,
            "graded_fails": fails,
            "conflicted": conflicted,
            "harm_count": harm,
            "used_count": used,
            "sensitivity": sensitivity,
            "usage_read": usage_read,
            "created_at": created,
        }
        for ready, passes, fails, conflicted, harm, used, sensitivity, usage_read, created in product(
            ("", "accept", "reject"),
            (0, 2),
            (0, 2),
            (False, True),
            (0, 1),
            (0, 1),
            ("", "low", "high"),
            (True, False),
            (None, _NEW, _OLD),
        )
    ]


def test_every_row_has_a_reason() -> None:
    """Fails when some combination of inputs yields an empty list."""
    for row in _every_row():
        _, codes = _codes(**row)
        assert codes, row


@pytest.mark.parametrize("blocker", sorted(_BLOCKERS))
def test_a_blocker_empties_accept(blocker: str) -> None:
    """Fails when a row at the pass threshold with that blocker still advises `accept`, or
    loses its `policy_ready` reason."""
    assert _codes() == ("accept", ["policy_ready"])
    assert _codes(**_BLOCKERS[blocker]) == ("", ["policy_ready", blocker])


def test_reject_has_one_source() -> None:
    """Fails when anything but `ready == "reject"` advises `reject`, or a blocker removes
    it."""
    for row in _every_row():
        advice, codes = _codes(**row)
        assert (advice == "reject") == (row["ready"] == "reject"), row
        assert ("policy_reject" in codes) == (row["ready"] == "reject"), row
    every_blocker = {k: v for over in _BLOCKERS.values() for k, v in over.items()}
    advice, codes = _codes(ready="reject", graded_passes=0, graded_fails=2, **every_blocker)
    assert advice == "reject"
    assert codes == ["policy_reject", *_BLOCKERS]


def test_reasons_keep_their_order() -> None:
    """Fails when the order depends on the inputs' order, or `stale` is not last."""
    for row in _every_row():
        _, codes = _codes(**row)
        assert codes == [c for c in _ORDER if c in codes], row
    # The keywords in either order: one answer.
    row = {**_READY, "conflicted": True, "harm_count": 1, "sensitivity": "high"}
    row |= {"used_count": 0, "created_at": _OLD}
    turned = dict(reversed(list(row.items())))
    assert advise(**row) == advise(**turned)
    assert [r.code for r in advise(**row)[1]] == [
        "policy_ready",
        "contradicts_fact",
        "harm_reported",
        "sensitive",
        "stale",
    ]
    assert _codes(ready="", graded_passes=1, used_count=0, created_at=_OLD) == (
        "",
        ["policy_unmet", "stale"],
    )
    assert _codes(ready="", graded_passes=0, used_count=0, created_at=_OLD) == (
        "",
        ["untested", "stale"],
    )


def test_stale_is_fourteen_unused_days_and_moves_no_advice() -> None:
    """Fails when the boundary is off, a used row is stale, or the advice changes."""
    assert STALE_AFTER_DAYS == 14
    unused = {"used_count": 0}
    one_second = timedelta(seconds=1)
    assert "stale" not in _codes(**unused, created_at=_NOW - timedelta(days=13))[1]
    assert "stale" not in _codes(**unused, created_at=_NOW - timedelta(days=14) + one_second)[1]
    assert _codes(**unused, created_at=_NOW - timedelta(days=14)) == (
        "accept",
        ["policy_ready", "stale"],
    )
    assert _codes(used_count=1, created_at=_NOW - timedelta(days=14)) == (
        "accept",
        ["policy_ready"],
    )
    # A row with no readable time, or whose counters were not read, is not called unused.
    assert "stale" not in _codes(**unused, created_at=None)[1]
    assert "stale" not in _codes(**unused, usage_read=False, created_at=_OLD)[1]
    # The label moves no advice: each advice with and without it.
    for over in ({}, {"ready": "reject"}, {"ready": "", "graded_passes": 1}):
        assert _codes(**over, **unused, created_at=_OLD)[0] == _codes(**over)[0]


def test_source_unavailable_blocks_no_advice() -> None:
    """Fails when a source that cannot be read empties `accept`, moves any other advice,
    drops a reason, or is listed anywhere but last."""
    for row in _every_row():
        advice, codes = _codes(**row)
        assert _codes(**row, source_unavailable=True) == (advice, [*codes, "source_unavailable"])
    assert _codes(source_unavailable=True) == ("accept", ["policy_ready", "source_unavailable"])
    assert "source_unavailable" not in proposal_advice._BLOCKERS


def test_proposal_changed_informs_and_blocks_no_advice() -> None:
    """Fails when runs set aside empty `accept`, move any other advice, drop a reason,
    are listed anywhere but after `stale`, or are named on a row with none."""
    for row in _every_row():
        advice, codes = _codes(**row)
        with_it = [c for c in _ORDER if c in codes or c == "proposal_changed"]
        assert _codes(**row, set_aside=3) == (advice, with_it)
        assert _codes(**row, set_aside=0) == (advice, codes)
    assert "proposal_changed" not in proposal_advice._BLOCKERS
    # A row whose every run was set aside: no graded run relied on this text.
    assert _codes(ready="", graded_passes=0, set_aside=2) == ("", ["untested", "proposal_changed"])
    assert _codes(set_aside=1, source_unavailable=True, same_text=True) == (
        "accept",
        ["policy_ready", "proposal_changed", "source_unavailable", "same_text_pending"],
    )


def test_every_code_has_a_title_that_fits() -> None:
    """Fails when a code has no title or a title exceeds 30 characters."""
    assert list(REASON_TITLES) == _ORDER
    for code, title in REASON_TITLES.items():
        assert title.strip() == title and 0 < len(title) <= 30, code
    assert str(STALE_AFTER_DAYS) in REASON_TITLES["stale"]
    for row in _every_row():
        for reason in advise(**row, now=_NOW)[1]:
            assert reason.title == REASON_TITLES[reason.code]


_OLD_TEXT = "2026-01-01 00:00:00"
_IN_SCOPE, _OUT_OF_SCOPE = (f"00000000-0000-0000-0000-00000000000{i}" for i in (7, 8))


def _located(mid: str, key: str, **over: Any) -> dict[str, Any]:
    """A row as the locate statement answers it."""
    return {
        "memory_key": key,
        "mid": mid,
        "version": 1,
        "content_sha256": "ab" * 32,
        "agent": "a",
        "actor": "human:alice",
        "memory_type": "lesson",
        "sensitivity": "",
        "tags": [],
        "created": _OLD_TEXT,
        "conflict_with": [],
    } | over


_ROWS = [
    _located(f"00000000-0000-0000-0000-00000000000{i}", key)
    for i, key in enumerate(("one", "two", "three"), start=1)
]
_PASSED = proposals.GradedCounts(passes=2)


@pytest.fixture
def listing(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Runs the handler over located `rows` at `_NOW`: every key passed twice, the usage
    counters as `usage` answers them (an exception fails that read), the ids in
    `visible` in the caller's scope, and every peer a row names live, so an accept flags
    it."""

    async def _policy(*_a: Any, **_k: Any) -> ProposalPolicy:
        return ProposalPolicy(min_passes=2)

    async def _graded(
        _ch: Any, _org: str, _ns: str, keys: list[str], _scope: Any, **_k: Any
    ) -> Any:
        return dict.fromkeys(keys, _PASSED)

    monkeypatch.setattr(proposals, "policy_for", _policy)
    monkeypatch.setattr(proposals, "graded_counts", _graded)
    no_text_history(monkeypatch)
    monkeypatch.setattr(proposals_ops, "_now", lambda: _NOW)

    async def _peer_heads(_org: str, _ns: str, rows: list[Any], **_k: Any) -> dict[str, Any]:
        named = {str(i) for r in rows for i in r.get("conflict_with") or []}
        live = {"status": "active", "tags": [], "user_id": "u", "session_id": ""}
        return {i: SimpleNamespace(memory_id=i, **live) for i in named}

    monkeypatch.setattr(capture_review, "peer_heads", _peer_heads)

    async def read(
        rows: list[dict[str, Any]],
        *,
        usage: list[dict[str, Any]] | Exception | None = None,
        scope: ReadFilters = WHOLE_NAMESPACE,
        visible: tuple[str, ...] = (),
        **asked: Any,
    ) -> MemoryProposalsOutput:
        def _usage(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
            if isinstance(usage, Exception):
                raise usage
            return usage or []

        ch = (
            RecordingCH()
            # No two keys hold one text.
            .on("groupArraySorted", [])
            .on("count()", [{"n": len(rows)}])
            .on("FROM loom.memory_usage_totals", _usage)
            # Every located pair is read, with no text: a pair the fetch does not
            # answer is a row the listing reports as not read.
            .on(
                "{pairs:Array(Tuple(UUID, UInt64))}",
                lambda _sql, params: [
                    {"mid": mid, "version": version, "preview": ""}
                    for mid, version in params["pairs"]
                ],
            )
            # The conflicts' scope check (`ids_in_scope`).
            .on("{ids:Array(UUID)}", [{"mid": i} for i in visible])
            # No regression suite covers a key.
            .on("FROM loom.knowledge_suites ", [])
            .on("FROM loom.memory FINAL", rows)
        )
        monkeypatch.setattr(proposals_ops, "get_client", lambda: ch)
        monkeypatch.setattr(proposals_ops, "request_scope", lambda: scope)
        return await proposals_ops.handle_memory_proposals(
            MemoryProposalsInput(org="o", namespace="n", **asked)
        )

    return read


async def test_unread_usage_is_not_zero_usage(
    listing: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the row advises `accept` or carries no `usage_unread`."""
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        proposals_ops.degradations, "partial", lambda op, effect, _e: noted.append((op, effect))
    )
    out = await listing(_ROWS[:1], usage=RuntimeError("usage totals unreadable"))
    [row] = out.proposals
    assert noted == [("memory.proposals", "usage_unread")]
    assert (row.ready, row.advice) == ("accept", "")
    # The counters show 0, and the row, two months old, is not called unused.
    assert (row.used_count, row.harm_count) == (0, 0)
    assert [(r.code, r.title) for r in row.advice_reasons] == [
        ("policy_ready", REASON_TITLES["policy_ready"]),
        ("usage_unread", REASON_TITLES["usage_unread"]),
    ]

    # The same row with its counters read as none: advised, and stale.
    out = await listing(_ROWS[:1])
    [row] = out.proposals
    assert row.advice == "accept"
    assert [r.code for r in row.advice_reasons] == ["policy_ready", "stale"]

    # A harm report read from the counters blocks; a use ends the wait.
    mid = _ROWS[0]["mid"]
    out = await listing(_ROWS[:1], usage=[{"mid": mid, "used": 3, "harm": 1}])
    [row] = out.proposals
    assert (row.ready, row.advice) == ("accept", "")
    assert [r.code for r in row.advice_reasons] == ["policy_ready", "harm_reported"]


async def test_advice_is_computed_for_the_returned_page_only(
    listing: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row beyond `limit` or a row `only` dropped is advised, or `count_only`
    advises any."""
    advised: list[str] = []

    def _counting(**row: Any) -> Any:
        advised.append(row["ready"])
        return advise(**row)

    monkeypatch.setattr(proposal_advice, "advise", _counting)
    out = await listing(_ROWS, limit=2)
    assert out.total == 3 and len(out.proposals) == 2 and len(advised) == 2
    assert all(p.advice == "accept" and p.advice_reasons for p in out.proposals)

    advised.clear()
    out = await listing(_ROWS, count_only=True)
    assert (out.total, out.proposals, advised) == (3, [], [])


async def test_a_blocked_row_stays_in_the_ready_listing(listing: Any) -> None:
    """Fails when `only="ready"` filters on the advice and not on `ready`."""
    rows = [_located(_ROWS[0]["mid"], "one", sensitivity="high"), _ROWS[1]]
    out = await listing(rows, only="ready")
    assert [(p.memory_key, p.ready, p.advice) for p in out.proposals] == [
        ("one", "accept", ""),
        ("two", "accept", "accept"),
    ]
    assert [r.code for r in out.proposals[0].advice_reasons] == [
        "policy_ready",
        "sensitive",
        "stale",
    ]


async def test_a_narrowed_caller_reads_no_reason_for_a_conflict_outside_its_scope(
    listing: Any,
) -> None:
    """Fails when the advice is computed before the conflicts are cut to the caller's
    scope: `contradicts_fact` would say that a row the caller cannot read exists."""
    own_user = ReadFilters(scope="own_user", user_id="u", session_id=None)
    hidden = _located(_ROWS[0]["mid"], "one", conflict_with=[_OUT_OF_SCOPE])
    shown = _located(_ROWS[1]["mid"], "two", conflict_with=[_IN_SCOPE, _OUT_OF_SCOPE])
    out = await listing([hidden, shown], scope=own_user, visible=(_IN_SCOPE,))
    assert {p.memory_key: (p.conflict_with, p.advice) for p in out.proposals} == {
        "one": ([], "accept"),
        "two": ([_IN_SCOPE], ""),
    }
    by_key = {p.memory_key: [r.code for r in p.advice_reasons] for p in out.proposals}
    assert by_key == {
        "one": ["policy_ready", "stale"],
        "two": ["policy_ready", "contradicts_fact", "stale"],
    }

    # The whole namespace reads both conflicts and both rows blocked.
    out = await listing([hidden, shown])
    assert [p.advice for p in out.proposals] == ["", ""]
