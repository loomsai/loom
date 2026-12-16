"""Exhaustive model: once an org is suspended, no worker pass writes its work past the stop
wait.

Mechanism modelled: the org registry's cell copy (`loom.orgs`) and its fail-closed stale
bound S, plus the delete job's stop wait. One tick is real time.
  registry:  the suspension reaches the cell's copy at tick C; a read whose snapshot is at
             or after C sees 'suspended'. The router's directory row changed up to SYNC
             ticks earlier (the sync worker applies it to the cell's copy later).
  process:   holds the org's state in memory. A read is sent at tick s, takes its snapshot
             at some tick in [s, a] and its answer arrives at tick a in [s+1, s+DELTA]; a
             read may also never be sent (a failed read). On the answer the process sets
             its state and its freshness time to s, the tick it SENT the read
             (`cell._read_and_apply`). A pass started at tick p takes the org's work only
             when, at p, its state is 'active' and p - freshness <= S
             (`org_registry.work_refused`); past S it takes nothing (`cell.gate_reason`).
             A joining process takes nothing before its first answer. Every process runs
             a build that checks.
  pass:      a pass spans orgs, so it starts whatever this org's state, and checks the org
             once, when it starts. Two kinds, deadlines DW_SHORT and DW_LONG: a pass
             started at p writes up to p + its deadline. D = DW_LONG. A long pass started
             at the last tick a check admits the org is the latest writer, and the model
             checks that one. A check before each item (`org_registry.takes_work`) only
             stops a pass sooner, so the bound needs only the check at the start.
  job:       reads the cell's copy the same way and starts its stop wait at the tick its
             answer showing 'suspended' arrived (never earlier than C); its residue count
             starts at that tick + S + D.
Guarantee: no pass writes the org's work at or after the residue count's tick.
Variants that must fail: freshness from the answer's arrival, a process serving past S
(fail open), a wait read from the router's directory instead of the cell's copy, a wait
without S, a wait without D, D taken from the shorter pass kind, and a process of a build
that never checks the registry.
"""

from __future__ import annotations

import pytest

C, S, DW_SHORT, DW_LONG, DELTA, SYNC = 3, 2, 1, 3, 2, 1
D = DW_LONG
H = C + DELTA + S + D + 3  # horizon: past every residue count tick

BROKEN = (
    "fresh_from_arrival",
    "fail_open",
    "router_directory",
    "no_stale_wait",
    "no_deadline_wait",
    "shorter_kind",
    "unchecked_process",
)

# A process: (active, fresh, inflight, ready); inflight is None or (sent, snap, arrive).
Proc = tuple[bool, int, tuple[int, int, int] | None, bool]


def _reads(t: int) -> list[tuple[int, int]]:
    """(snapshot, arrival) choices for a read sent at tick t."""
    return [(snap, arr) for arr in range(t + 1, t + DELTA + 1) for snap in range(t, arr + 1)]


def _step(variant: str, i: int, proc: Proc, t: int, final: int) -> list[Proc] | None:
    """The process's next states after tick t, or None when a pass it starts at t takes
    the org's work and writes at or after `final`."""
    active, fresh, inflight, ready = proc
    if inflight is not None and inflight[2] == t:
        sent, snap, _ = inflight
        active = snap < C
        fresh = t if variant == "fresh_from_arrival" else sent
        inflight, ready = None, True
    unchecked = variant == "unchecked_process" and i == 1
    stale_ok = variant == "fail_open" or t - fresh <= S
    if (unchecked or (ready and active and stale_ok)) and t + DW_LONG >= final:
        return None
    choices: list[Proc] = [(active, fresh, inflight, ready)]
    if inflight is None:
        choices += [(active, fresh, (t, s, a), ready) for s, a in _reads(t)]
    return choices


def _explore(variant: str) -> bool:
    """Whether the guarantee holds for every interleaving of two processes."""
    seen = C - SYNC if variant == "router_directory" else C
    wait = {"no_stale_wait": D, "no_deadline_wait": S, "shorter_kind": S + DW_SHORT}.get(
        variant, S + D
    )
    for final in [obs + wait for obs in range(seen, seen + DELTA + 1)]:
        start: tuple[Proc, Proc] = ((True, 0, None, True), (True, 0, None, False))
        frontier = {start}  # the first process serves, the second joins
        for t in range(H + 1):
            nxt: set[tuple[Proc, Proc]] = set()
            for procs in frontier:
                options = [_step(variant, i, p, t, final) for i, p in enumerate(procs)]
                first, second = options
                if first is None or second is None:
                    return False
                nxt.update((a, b) for a in first for b in second)
            frontier = nxt
    return True


def test_the_stop_wait_admits_no_late_pass() -> None:
    assert _explore("correct")


@pytest.mark.parametrize("variant", BROKEN)
def test_each_broken_variant_breaks_the_guarantee(variant: str) -> None:
    assert not _explore(variant)
