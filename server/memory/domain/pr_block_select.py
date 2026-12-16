"""Which decisions a pull request's Loom block shows. Pure.

A decision read for the block is shown, kept private, or left to another PR of its run.
`private_reason` is the one privacy rule for a decision row: a row kept for one person,
session or branch, or of sensitivity medium or high, never reaches a public description.
The text the block would serve is judged, and placed by its files, on the row of the
identity that wrote it (`writer_row`, `served_privacy`). `assign` gives each decision of
a run with several PRs to one of them (`owners` for every candidate of a request at
once), and `select` orders and caps what the block shows (at most `MAX_SHOWN`, decided
before proposed past the cap, newest first, shown oldest first), keeping every entry of
the sent block that is still current or whose decision could not be read.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal, NamedTuple

from server.memory.domain import fact_scope
from server.memory.domain.pr_block import MAX_RUN_LINES, MAX_SHOWN, BlockEntry, Found, SentEntry

PER_RUN: Final = 50  # not a setting: a run's newest decisions the block reads
ELSEWHERE_PRS_MAX: Final = 10  # not a setting: the other PRs an answer names

Privacy = Literal["private", "sensitive"]
RemovedWhy = Literal["superseded", "retired", "expired", "private"]
RunsFrom = Literal["linked", "run", "block", "branch"]


class KeyRowFacts(NamedTuple):
    """One decision row at a key, as `records.key_row_facts` reads it."""

    memory_key: str
    agent: str
    user_id: str
    session_id: str
    tags: tuple[str, ...]
    sensitivity: str
    files: tuple[str, ...]
    live: bool  # alive now, as the upstream rule reads a row (`upstream.alive`)


@dataclass(frozen=True, slots=True)
class Candidate:
    """A current decision read for the call."""

    key: str
    namespace: str
    run_id: str  # "" for a sent-block key read by key
    made_at: datetime  # naive UTC
    entry: BlockEntry
    files: tuple[str, ...]
    privacy: Privacy | None
    in_block: bool  # its key is in the sent block's marker


@dataclass(frozen=True, slots=True)
class Departed:
    """A sent-block key whose decision left."""

    key: str
    why: RemovedWhy
    successor_line: str  # "" unless superseded by a decision the block may show


@dataclass(frozen=True, slots=True)
class Selection:
    shown: tuple[Candidate, ...]  # in render order
    kept_raw: tuple[SentEntry, ...]  # sent entries kept word for word
    run_ids: tuple[str, ...]  # Loom-Run lines and the footer, in order
    more: int
    withheld: tuple[Candidate, ...]  # kept private, in read order
    elsewhere_count: int
    elsewhere_prs: tuple[int, ...]
    removed: tuple[Departed, ...]  # in the sent marker's order


def private_reason(row: KeyRowFacts) -> Privacy | None:
    """Why the block may not show this row: "private" for a row kept for a person, session
    or branch (user_id or session_id not '-', or a scope tag), "sensitive" for sensitivity
    medium or high; None when it may."""
    if (row.user_id or "-") != "-" or (row.session_id or "-") != "-":
        return "private"
    if fact_scope.is_scoped(row.tags):
        return "private"
    if row.sensitivity in ("medium", "high"):
        return "sensitive"
    return None


def showable_sql(alias: str = "") -> str:
    """The ClickHouse twin of `private_reason(row) is None` over `loom.memory`'s columns,
    prefixed with `alias` when given: team scope ('' read as '-'), no scope tag,
    sensitivity neither medium nor high. tests/unit/test_pr_block_select.py checks both on
    the same rows."""
    a = f"{alias}." if alias else ""
    return (
        f"({a}user_id IN ('-', '') AND {a}session_id IN ('-', '')"
        f" AND NOT {fact_scope.scoped_sql(a)}"
        f" AND {a}sensitivity NOT IN ('medium', 'high'))"
    )


# Holds no `{` or `}`: concatenate it into a statement or interpolate it into an f-string,
# never bind it as a parameter.
SHOWABLE_SQL: Final = showable_sql()


def writer_row(
    writer: tuple[str, str, str] | None, rows: Sequence[KeyRowFacts]
) -> KeyRowFacts | None:
    """The live row of the identity that wrote the record a key serves (`writer`: agent,
    user_id, session_id); None when no writer is known or it holds no live row. A key has
    one active record whatever identity wrote it last, so only this row speaks for the
    text: its privacy and its files. Another identity's row at the key says nothing of it."""
    return next((r for r in rows if r.live and (r.agent, r.user_id, r.session_id) == writer), None)


def served_privacy(row: KeyRowFacts | None) -> Privacy | None:
    """Whether the block may show the record a key serves, judged on its writer's live row
    (`writer_row`). No such row is "private": the text is never shown on another row's
    say, and no older text is shown in its place."""
    return "private" if row is None else private_reason(row)


class PathIndex(NamedTuple):
    """A PR's changed paths, indexed once, so that whether a decision's files meet them
    costs a few set lookups a file whatever the PR's size."""

    exact: frozenset[str]
    dirs: frozenset[str]  # each directory holding a path: `a` and `a/b` for `a/b/c.py`
    tails: frozenset[str]  # each tail of a path after a `/`: `b/c.py` and `c.py`


def index_paths(paths: Iterable[str]) -> PathIndex:
    exact = frozenset(paths)
    cuts = [(p, i) for p in exact for i in _slashes(p)]
    return PathIndex(
        exact, frozenset(p[:i] for p, i in cuts), frozenset(p[i + 1 :] for p, i in cuts)
    )


def _slashes(path: str) -> Iterator[int]:
    i = path.find("/")
    while i >= 0:
        yield i
        i = path.find("/", i + 1)


def meets(files: Iterable[str], paths: PathIndex) -> bool:
    """A decision's `files` entry names one of the PR's changed paths: the same path, a
    directory holding it (`dir`, `dir/`, `dir/*`, `dir/**`), a tail of it after a `/` (a
    bare file name or a shorter relative path), or an absolute path that ends in it, as
    memory.for_file matches."""
    for f in files:
        d = f.rstrip("*").rstrip("/")
        if f in paths.exact or (d and d in paths.dirs) or f in paths.tails:
            return True
        # An absolute path ends in a changed path that has a directory.
        if f.startswith("/") and any(
            "/" in t and t in paths.exact for t in (f[i + 1 :] for i in _slashes(f))
        ):
            return True
    return False


def assign(
    c: Candidate,
    pr: int,
    run_prs: Sequence[tuple[int, datetime]],
    paths: Mapping[int, PathIndex],
    complete: Set[int],
) -> int:
    """The PR a decision of its run belongs to, so that each decision of a run with several
    PRs belongs to one of them, whichever PR is asked. `run_prs` is the run's PRs in link
    order; `paths` the changed paths known for a PR (an open PR's from its client, a merged
    PR's from PR history; a PR with none known is absent); `complete` the PRs whose known
    paths are their whole list.

    1. Its files meet the asked PR's known paths: the asked PR (a hit counts on a partial
       list too).
    2. The run reported no PR but the asked one: the asked PR.
    3. Its files miss the asked PR's known paths and those are the PR's whole list: the
       first other PR of the run whose known paths its files meet, else the link-order
       choice among the other PRs.
    4. Otherwise (no files, the asked PR's paths unknown or known only in part, where a
       miss proves nothing): the first PR linked after the decision was recorded, else the
       run's latest PR."""
    mine = paths.get(pr) if pr > 0 else None
    if c.files and mine is not None and meets(c.files, mine):
        return pr
    others = [(n, at) for n, at in run_prs if n != pr]
    if not others:
        return pr
    if c.files and mine is not None and pr in complete:
        for n, _ in others:
            if (known := paths.get(n)) is not None and meets(c.files, known):
                return n
        return _by_link_order(c, others)
    return _by_link_order(c, run_prs)


def owners(
    candidates: Iterable[Candidate],
    pr: int,
    run_prs: Mapping[str, Sequence[tuple[int, datetime]]],
    paths: Mapping[int, Sequence[str]],
    complete: Set[int],
) -> dict[str, int]:
    """The PR each candidate belongs to (`assign`), by key, with each PR's known paths
    indexed once. It does not depend on what the block has room for, so one call serves
    every `select` of a request."""
    index = {n: index_paths(p) for n, p in paths.items() if p}
    return {c.key: assign(c, pr, run_prs.get(c.run_id, ()), index, complete) for c in candidates}


def _by_link_order(c: Candidate, prs: Sequence[tuple[int, datetime]]) -> int:
    """The first of `prs` linked at or after the decision was recorded, else the last."""
    return next((n for n, at in prs if at >= c.made_at), prs[-1][0])


def select(
    candidates: Sequence[Candidate],
    departed: Mapping[str, Departed],
    found: Found | None,
    unresolved: Set[str],
    *,
    pr: int,
    owner: Mapping[str, int],
    run_order: Sequence[str],
    room: int = MAX_SHOWN,
) -> Selection:
    """What the block for PR `pr` shows. `candidates` are the current decisions read, one a
    key, in read order; `departed` the sent keys whose decision left; `unresolved` the sent
    keys no read resolved, kept word for word; `owner` the PR each candidate belongs to
    (`owners`); `room` the entries the block may show (lowered by the description's
    length).

    A candidate the sent block shows is this block's wherever it belongs; another is only
    when it belongs to `pr`, else it counts in `elsewhere`, private or not, so that each
    decision is counted in one block. Of this block's candidates, a private one counts in
    `withheld` and, when the sent block shows it, is removed. Sent entries are never cut by
    `room`: they are already public, and dropping one would be a removal no reason names."""
    marker = list(found.keys) if found else []
    sent = {e.key: e for e in found.entries} if found else {}
    kept_raw = tuple(sent[k] for k in marker if k in unresolved and k in sent)
    withheld: list[Candidate] = []
    private_removed: dict[str, Departed] = {}
    kept: list[Candidate] = []
    new: list[Candidate] = []
    elsewhere: Counter[int] = Counter()
    for c in candidates:
        if not c.in_block and (n := owner[c.key]) != pr:
            elsewhere[n] += 1
        elif c.privacy is not None:
            withheld.append(c)
            if c.in_block:
                private_removed[c.key] = Departed(c.key, "private", "")
        elif c.in_block:
            kept.append(c)
        else:
            new.append(c)
    slots = max(0, room - len(kept_raw) - len(kept))
    ranked = sorted(
        new,
        key=lambda c: (
            c.entry.stage != "decided",
            -c.made_at.replace(tzinfo=UTC).timestamp(),
            c.key,
        ),
    )
    chosen = ranked[:slots]
    shown = tuple(sorted([*kept, *chosen], key=lambda c: (c.made_at, c.key)))
    sent_runs = list(found.run_ids) if found else []
    runs = list(dict.fromkeys([*sent_runs, *run_order]))
    if shown or kept_raw:
        named = {c.run_id for c in shown}
        runs = [r for r in runs if r in sent_runs or r in named]
    return Selection(
        shown=shown,
        kept_raw=kept_raw,
        run_ids=tuple(runs[:MAX_RUN_LINES]),
        more=len(ranked) - len(chosen),
        withheld=tuple(withheld),
        elsewhere_count=sum(elsewhere.values()),
        elsewhere_prs=tuple(sorted(elsewhere)[:ELSEWHERE_PRS_MAX]),
        removed=tuple(r for k in marker if (r := private_removed.get(k) or departed.get(k))),
    )
