"""The run a `loom runs show` reference names: its id, the start of its id as `loom runs`
prints it, or `.` or a directory for your active run there."""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import PurePath
from typing import TYPE_CHECKING, Any

from loom import cli_runs_active
from loom.cli_docs import EXIT_FAILED, EXIT_NEGATIVE, Stop, _escaped
from loom.cli_person import TEXT as PERSON_TEXT
from loom.cli_person import _seconds, table
from loom.cli_run_words import short_home, short_run_ids, state_text
from loom.cli_runs_active import CMD, LISTED, OP, active
from loom.errors import AuthInsufficient, NotFound

if TYPE_CHECKING:
    from loom.agent import Agent
    from loom.fleet import Fleet

GET_OP = "run.get"
# How long ago a run may have closed and still be matched by the start of its id.
SHOW_WINDOW_S = 86_400
# The fewest characters of a run id matched as its start.
SHORTEST_ID = 4
# How many namespaces a whole run id is read in at once.
READ_AT_ONCE = 5
# Every sentence the lookup prints of its own, once.
TEXT: Mapping[str, str] = {
    "first_only": (
        "The start of the id was matched against the first {n} runs read: pass the whole "
        "id, or fewer namespaces with --namespace."
    ),
    "opened": (
        "Opened {run_id}, the one run active or closed in the last day whose id starts with {ref}."
    ),
    "no_run_here": "No active run of yours in {dir}.",
    "ambiguous": "Pass more characters of the id.",
}


async def resolve_run(
    agent: Agent, fleet: Fleet, ref: str, order: Sequence[str]
) -> tuple[str, dict[str, Any]]:
    """The namespace and the `run.get` answer of the run `ref` names. `.` or a directory
    names your active run there; a value of SHORTEST_ID characters or more, the one run
    of the fleet, active or closed in the last day, whose id is `ref` or starts with it,
    named on standard error when its id is longer; any other value, the run with that id
    in the first namespace of `order` that holds one. Raises `Stop` after saying why
    there is none: 1 for no run the caller reads with that id or no run of yours in the
    directory, 2 for a start that names several or a server that does not serve
    `run.active` for a directory."""
    served = (await agent.capabilities()).has(OP)
    if (directory := directory_of(ref)) is not None:
        if not served:
            print(_escaped(PERSON_TEXT["not_served"].format(cmd=CMD, op=OP)), file=sys.stderr)
            raise Stop(EXIT_FAILED)
        return _opened(await _get(agent, *await _run_here(agent, fleet, directory)))
    hit, cut = None, False
    if len(ref) >= SHORTEST_ID and served and fleet.namespaces:
        hit, cut = await _starting(agent, fleet, ref)
    if hit is None:
        return _opened(await _whole_id(agent, ref, order), cut=cut)
    namespace, run_id = hit
    if run_id != ref:
        # A whole id of an older run may be the start of this one's.
        print(_escaped(TEXT["opened"].format(run_id=run_id, ref=ref)), file=sys.stderr)
    if cut:
        # Another run, past the ones read, may start with it too.
        print(TEXT["first_only"].format(n=LISTED), file=sys.stderr)
    return _opened(await _get(agent, namespace, run_id))


def _opened(
    found: tuple[str, dict[str, Any]] | None, *, cut: bool = False
) -> tuple[str, dict[str, Any]]:
    """`found`. For none, `Stop(1)` after saying that no run the caller reads has the id,
    the same for an id that never existed and for a run of a namespace the caller does
    not read; with `cut`, also that the start of the id met only the first runs."""
    if found is not None:
        return found
    print(PERSON_TEXT["no_such_run"], file=sys.stderr)
    if cut:
        print(TEXT["first_only"].format(n=LISTED), file=sys.stderr)
    raise Stop(EXIT_NEGATIVE)


async def _whole_id(
    agent: Agent, run_id: str, order: Sequence[str]
) -> tuple[str, dict[str, Any]] | None:
    """The run `run_id` in the first namespace of `order` that holds it, read
    READ_AT_ONCE namespaces at a time; None when none does. A read that fails raises once
    the reads beside it are done, unless a namespace before it holds the run."""
    for at in range(0, len(order), READ_AT_ONCE):
        reads = [_get(agent, ns, run_id, missing=True) for ns in order[at : at + READ_AT_ONCE]]
        for read in await asyncio.gather(*reads, return_exceptions=True):
            if isinstance(read, BaseException):
                raise read
            if read is not None:
                return read
    return None


async def _get(
    agent: Agent, namespace: str, run_id: str, *, missing: bool = False
) -> tuple[str, dict[str, Any]] | None:
    """`run.get` of the run in `namespace`, None when it holds none. With `missing`, a
    namespace the caller cannot read holds none too; a refusal the server calls retryable,
    such as a role check that could not run, raises."""
    try:
        answer: dict[str, Any] = await agent.call(
            GET_OP, {"namespace": namespace, "run_id": run_id}
        )
    except (AuthInsufficient, NotFound) as e:
        if not missing or e.retryable:
            raise
        return None
    found = answer.get("found") and isinstance(answer.get("run"), Mapping)
    return (namespace, answer) if found else None


def directory_of(ref: str) -> PurePath | None:
    """The real path of the directory `ref` names, `.` or another; None for a run id."""
    if ref == "." or os.path.isdir(ref):
        return PurePath(os.path.realpath(ref))
    return None


async def _run_here(agent: Agent, fleet: Fleet, directory: PurePath) -> tuple[str, str]:
    """The namespace and id of your active run whose worktree is `directory` or the
    nearest directory above it. `Stop(1)` for none."""
    answer = await active(agent, fleet, mine=True, limit=LISTED)
    found = run_at([r for r in answer.get("runs") or [] if isinstance(r, Mapping)], directory)
    if found is None:
        print(_escaped(TEXT["no_run_here"].format(dir=short_home(str(directory)))), file=sys.stderr)
        raise Stop(EXIT_NEGATIVE)
    return found


def run_at(rows: Sequence[Mapping[str, Any]], directory: PurePath) -> tuple[str, str] | None:
    """The namespace and id of the run of yours among `rows` whose worktree is `directory`
    or the nearest directory above it, the most recently active of several there; None
    for none. Worktrees are compared part by part: ~/wt/api holds ~/wt/api/server, never
    ~/wt/api-2."""
    # (the worktree's depth, the last activity) of the best run so far, and the run.
    best: tuple[tuple[int, float], tuple[str, str]] | None = None
    for row in rows:
        if row.get("own") is not True or not row.get("cwd"):
            continue
        worktree = PurePath(os.path.realpath(str(row["cwd"])))
        if not directory.is_relative_to(worktree):
            continue
        rank = (len(worktree.parts), _seconds(row.get("last_activity_at")) or 0.0)
        if best is None or rank > best[0]:
            best = rank, (str(row["namespace"]), str(row["run_id"]))
    return None if best is None else best[1]


async def _starting(agent: Agent, fleet: Fleet, ref: str) -> tuple[tuple[str, str] | None, bool]:
    """The namespace and id of the one run of the fleet, active or closed in the last day,
    whose id is `ref` or starts with it, None for none; and whether the read was cut at
    LISTED runs with no id equal to `ref`, so a run past them may start with it too. Runs
    you see only the presence of are left out: they cannot be opened. A fleet whose every
    namespace refuses the read holds none, unless the server calls a refusal retryable.
    `Stop(2)` after naming the runs when several match."""
    try:
        answer = await active(agent, fleet, closed_within_seconds=SHOW_WINDOW_S, limit=LISTED)
    except AuthInsufficient as e:
        if e.retryable:
            raise
        return None, False
    rows = [
        r for r in answer.get("runs") or [] if isinstance(r, Mapping) and not r.get("presence_only")
    ]
    exact = [r for r in rows if r.get("run_id") == ref]
    found = exact or [r for r in rows if str(r.get("run_id") or "").startswith(ref)]
    cut = bool(answer.get("truncated")) and not exact
    if len(found) == 1:
        return (str(found[0]["namespace"]), str(found[0]["run_id"])), cut
    if not found:
        return None, cut
    now = cli_runs_active.clock().timestamp()
    shorts = short_run_ids(str(r["run_id"]) for r in found)
    matches = [
        (
            shorts[str(r["run_id"])],
            state_text(r, own=r.get("own") is True, now=now),
            str(r.get("branch") or "-"),
        )
        for r in found
    ]
    for text in table(("RUN", "STATE", "BRANCH"), [list(map(_escaped, m)) for m in matches]):
        print(text, file=sys.stderr)
    print(TEXT["ambiguous"], file=sys.stderr)
    raise Stop(EXIT_FAILED)
