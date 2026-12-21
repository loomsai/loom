"""Exhaustive model: a search that overlays the revisions ClickHouse may not hold yet serves
every write answered before it started, and nothing of a key erased before it started.

The mechanism modelled, each step atomic, on self-managed replicas. Two writers commit
versions 1 then 2 of one key; a commit sets the head, writes the revision, stages its
vectors and an owed delivery, and answers. ClickHouse has two replicas: an insert lands on
either, and a fetch later copies its part to the other. A publication lane claims an owed
delivery and sends it, then either confirms it (visible on both replicas: the delivery
settles and takes its staged vectors) or, past its budget, settles it and leaves an
unconfirmed marker in the same statement, which keeps the staged vectors, or, in the
`stageless_marked_clear` variant, may take them too (a build that keeps no stage for a
marker). A sweep deletes a marker, and the staged vectors it kept, once a confirm shows its
version on both replicas.
An eraser, in one transaction that waits out a lane's pass, deletes the head, the revisions,
the deliveries, the staged vectors and the markers, then the rows on both replicas. A
search, started at any step: the gap read (a statement on the owed deliveries and the marked
revisions, then, when there were any, one on their revisions and their markers, of which it
overlays those whose staged vectors are still there), then a read of ClickHouse, then the
merge (the newest version of both) and the validation against the head, which drops a
version that is not the head. The read is of either replica, or, when a revision either
statement saw marked has no staged vectors left at the second, one that a confirm of the
marked rows on every replica precedes.

Guarantees: a search started after a write answered serves that version or a newer one,
validation dropping it only for a revision committed during the search (`MISSED`); a
search started after an erasure finished serves nothing of the key (`ERASED`), with and
without `stageless_marked_clear`. Variants that must fail: a gap read that neither reads
nor confirms the marked revisions (`gap_skips_markers`); with marked clears that may take
the stage, a search that confirms no marked revision it cannot score
(`unscored_unconfirmed`), or whose second statement reads no marker
(`journal_skips_markers`); a sweep that deletes a marker before both replicas show its
version (`early_sweep`), a settle past the budget with no marker
(`settle_without_marker`), a confirm that asks the insert's replica only
(`confirm_one_replica`), and the replica read before the gap read (`replica_first`).

Runs under `python3 -I tests/unit/test_search_overlay_model.py` as well as under pytest.
"""

from __future__ import annotations

from typing import NamedTuple

MISSED = "a write answered before the search started was not served"
ERASED = "a key erased before the search started was served"

# Each broken variant, and the guarantee it must break.
BROKEN = {
    "gap_skips_markers": MISSED,
    "unscored_unconfirmed": MISSED,
    "journal_skips_markers": MISSED,
    "early_sweep": MISSED,
    "settle_without_marker": MISSED,
    "confirm_one_replica": MISSED,
    "replica_first": MISSED,
}
# The variants whose marked clear may take the staged vectors with it.
STAGELESS = {"stageless_marked_clear", "unscored_unconfirmed", "journal_skips_markers"}

NONE: frozenset[int] = frozenset()


class State(NamedTuple):
    written: int = 0  # versions committed so far
    head: int | None = None
    revisions: frozenset[int] = NONE
    owed: frozenset[int] = NONE  # deliveries not settled
    staged: frozenset[int] = NONE  # versions with staged vectors
    marked: frozenset[int] = NONE  # unconfirmed markers
    replica_a: frozenset[int] = NONE
    replica_b: frozenset[int] = NONE
    lane: tuple[int, str] | None = None  # the version a lane sent, and the replica it landed on
    erasure: int = 0  # 0 none, 1 Postgres done, 2 ClickHouse done
    step: int = 0  # the search's: 0 not started, 1-3 reading, 4 merging, 5 done
    must: int | None = None  # the version answered when the search started
    after_erasure: bool = False  # the search started after an erasure finished
    due: frozenset[int] = NONE  # the owed deliveries and marked revisions the gap read saw
    marked_seen: frozenset[int] = NONE  # the marked revisions among them
    gap: frozenset[int] = NONE
    confirm: bool = False  # the search confirms the markers before its read
    read: frozenset[int] = NONE
    served: int | str | None = None


def _on_both(s: State, version: int) -> bool:
    return version in s.replica_a and version in s.replica_b


def _writes(s: State) -> list[State]:
    if s.written == 2 or s.erasure:
        return []
    v = s.written + 1
    return [
        s._replace(
            written=v,
            head=v,
            revisions=s.revisions | {v},
            owed=s.owed | {v},
            staged=s.staged | {v},
        )
    ]


def _replication(s: State) -> list[State]:
    out = [s._replace(replica_b=s.replica_b | {v}) for v in s.replica_a - s.replica_b]
    return out + [s._replace(replica_a=s.replica_a | {v}) for v in s.replica_b - s.replica_a]


def _lane(s: State, variant: str | None) -> list[State]:
    if s.lane is None:
        if s.erasure == 1:  # the eraser's transaction holds the lane off
            return []
        return [
            sent
            for v in sorted(s.owed)
            for sent in (
                s._replace(lane=(v, "a"), replica_a=s.replica_a | {v}),
                s._replace(lane=(v, "b"), replica_b=s.replica_b | {v}),
            )
        ]
    v, replica = s.lane
    out = []
    if variant == "confirm_one_replica":
        confirmed = v in (s.replica_a if replica == "a" else s.replica_b)
    else:
        confirmed = _on_both(s, v)
    if confirmed:
        out.append(s._replace(lane=None, owed=s.owed - {v}, staged=s.staged - {v}))
    if not _on_both(s, v):  # the budget may pass first
        if variant == "settle_without_marker":
            out.append(s._replace(lane=None, owed=s.owed - {v}, staged=s.staged - {v}))
        else:
            marked = s._replace(lane=None, owed=s.owed - {v}, marked=s.marked | {v})
            out.append(marked)
            if variant in STAGELESS:
                out.append(marked._replace(staged=s.staged - {v}))
    return out


def _sweep(s: State, variant: str | None) -> list[State]:
    return [
        s._replace(marked=s.marked - {v}, staged=s.staged - {v})
        for v in sorted(s.marked)
        if variant == "early_sweep" or _on_both(s, v)
    ]


def _eraser(s: State, variant: str | None) -> list[State]:
    if s.written == 0:
        return []
    if s.erasure == 0 and s.lane is None:
        erased = s._replace(head=None, revisions=NONE, owed=NONE, staged=NONE, marked=NONE)
        return [erased._replace(erasure=1)]
    if s.erasure == 1:
        return [s._replace(replica_a=NONE, replica_b=NONE, erasure=2)]
    return []


def _search(s: State, variant: str | None) -> list[State]:
    if s.step == 0:
        return [s._replace(step=1, must=s.written or None, after_erasure=s.erasure == 2)]
    if s.step in (1, 2, 3):
        reads = ("deliveries", "journal", "replica")
        if variant == "replica_first":
            reads = ("replica", "deliveries", "journal")
        read = reads[s.step - 1]
        if read == "deliveries":
            marked = NONE if variant == "gap_skips_markers" else s.marked
            return [s._replace(step=s.step + 1, due=s.owed | marked, marked_seen=marked)]
        if read == "journal":
            if not s.due:  # sent only for a gap
                return [s._replace(step=s.step + 1)]
            gap = s.due & s.revisions & s.staged
            marked = s.marked_seen
            if variant != "journal_skips_markers":  # each revision's marker, read again
                marked |= s.due & s.marked
            # A marked revision with nothing staged to score is confirmed instead.
            confirm = bool(marked - s.staged) and variant != "unscored_unconfirmed"
            return [s._replace(step=s.step + 1, gap=gap, confirm=confirm)]
        if s.confirm:
            return [s._replace(step=s.step + 1, read=s.replica_a | s.replica_b)]
        return [
            s._replace(step=s.step + 1, read=s.replica_a),
            s._replace(step=s.step + 1, read=s.replica_b),
        ]
    if s.step == 4:
        candidates = s.gap | s.read
        served: int | str | None = max(candidates) if candidates else None
        if served is not None and served != s.head:
            newer = s.head is not None and s.head > served and (s.must is None or s.head > s.must)
            served = "dropped for a newer revision" if newer else None
        return [s._replace(step=5, served=served)]
    return []


def _steps(s: State, variant: str | None, with_eraser: bool) -> list[State]:
    out = _writes(s) + _replication(s) + _lane(s, variant) + _sweep(s, variant)
    if with_eraser:
        out += _eraser(s, variant)
    return out + _search(s, variant)


def _broken(s: State) -> str | None:
    """The guarantee a finished search breaks, if any."""
    if s.after_erasure and s.served is not None:
        return ERASED
    if s.after_erasure or s.must is None or s.erasure or s.served == "dropped for a newer revision":
        return None
    if s.served is None or (isinstance(s.served, int) and s.served < s.must):
        return MISSED
    return None


def explore(variant: str | None) -> set[str]:
    """Every guarantee some interleaving breaks, with and without an eraser."""
    broken: set[str] = set()
    for with_eraser in (False, True):
        start = State()
        seen = {start}
        stack = [start]
        while stack:
            s = stack.pop()
            steps = _steps(s, variant, with_eraser)
            if not steps and s.step == 5 and (bad := _broken(s)):
                broken.add(bad)
            for nxt in steps:
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
    return broken


def test_the_overlay_keeps_its_guarantees() -> None:
    assert explore(None) == set()
    assert explore("stageless_marked_clear") == set()


def test_each_broken_variant_breaks_its_guarantee() -> None:
    for variant, guarantee in BROKEN.items():
        assert guarantee in explore(variant), variant


if __name__ == "__main__":
    test_the_overlay_keeps_its_guarantees()
    test_each_broken_variant_breaks_its_guarantee()
    print("search overlay model: the guarantees hold, and each broken variant fails")
