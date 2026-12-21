"""Which rows of a memory write a required regression suite holds.

A row is a candidate when it would be served and its content differs from what its key
serves now. A candidate is held while the required suite that covers its key holds no
satisfied checks for the candidate's exact content, at the suite's current revision.
Nothing here reads a store: the commit function reads the suites before its commit
section and hands the answer in (`server/memory/store/suite_gate.py`)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from server.memory.domain.proposal_review import row_field, row_identity, served_sha256
from server.memory.domain.temporal_sql import SERVED_STATUSES

# (org, namespace, memory_key, content hash): one content of one key.
Pair = tuple[str, str, str, str]
_SATISFIED = "satisfied"
# The 503 of every path that could not read the suites.
SUITES_UNREAD = "the regression suites of the namespace could not be read; nothing was written"


@dataclass(frozen=True)
class Check:
    """What a required suite says about one content of a key it covers: its current
    revision, the state of the content under it and the deciding set's cases by outcome,
    with those whose pinned evidence drifted."""

    suite: str
    revision: int
    state: str
    passed: int = 0
    failed: int = 0
    unavailable: int = 0
    drifted: int = 0


@dataclass(frozen=True)
class SuiteAnswer:
    """One read of the required suites. `answered` holds every pair the read was asked
    about and answered, covered or not; `checks` only the pairs a required suite covers.
    `narrowed`: the request reads below the whole namespace and is served no state."""

    answered: frozenset[Pair] = frozenset()
    checks: Mapping[Pair, Check] = field(default_factory=dict)
    narrowed: bool = False

    @classmethod
    def merged(cls, answers: Iterable[SuiteAnswer]) -> SuiteAnswer:
        answered: set[Pair] = set()
        checks: dict[Pair, Check] = {}
        narrowed = False
        for answer in answers:
            answered |= answer.answered
            checks.update(answer.checks)
            narrowed = narrowed or answer.narrowed
        return cls(frozenset(answered), checks, narrowed)


@dataclass(frozen=True)
class Held:
    """A row a required suite holds, with what the suite says about its content."""

    memory_key: str
    suite: str
    revision: int
    state: str
    passed: int
    failed: int
    unavailable: int
    content_sha256: str
    high: bool
    identity: tuple[str, ...]
    drifted: int = 0

    def wire(self, *, narrowed: bool, value_carried: bool) -> dict[str, Any]:
        """The served entry. A narrowed request reads no state and no counts; the hash
        of a `high` row is served only to a request that carried the row's value."""
        out: dict[str, Any] = {
            "memory_key": self.memory_key,
            "suite": self.suite,
            "revision": self.revision,
            "state": "" if narrowed else self.state,
        }
        if not narrowed:
            out.update(
                passed=self.passed,
                failed=self.failed,
                unavailable=self.unavailable,
                drifted=self.drifted,
            )
        out["content_sha256"] = "" if self.high and not value_carried else self.content_sha256
        return out


def served(row: Any) -> bool:
    """Whether a reader of the key is served this row's content."""
    return (
        row is not None
        and row_field(row, "status") in SERVED_STATUSES
        and row_field(row, "tombstoned_at") is None
        and row_field(row, "redacted_at") is None
    )


def served_hash(row: Any) -> str:
    """The hash of the value the row serves, the one result sets are recorded under:
    never the stored `content_sha256` column."""
    return served_sha256(row)


def newest(rows: Sequence[Any]) -> list[Any]:
    """The newest row of each identity key, in the order the keys first appear: a batch
    may carry a key twice, and only its highest version becomes the head."""
    last: dict[tuple[str, ...], Any] = {}
    for row in rows:
        key = row_identity(row)
        if key not in last or int(row_field(row, "version") or 0) >= int(
            row_field(last[key], "version") or 0
        ):
            last[key] = row
    return list(last.values())


def _pair(row: Any) -> Pair:
    return (
        str(row_field(row, "org")),
        str(row_field(row, "namespace")),
        str(row_field(row, "memory_key")),
        served_hash(row),
    )


def pairs(rows: Sequence[Any]) -> list[Pair]:
    """The pair of each row of `rows` that would be served."""
    return [_pair(row) for row in rows if served(row)]


class Unanswered(Exception):
    """The answer does not name the pair: no read of the suites answered for it."""


def verdict(pair: Pair, answer: SuiteAnswer) -> Check | None:
    """What the answer says about one new content of one key: the check that holds it,
    or None when it passes (no required suite covers the key, or its content is
    `satisfied` at the suite's current revision). A pair the answer does not name
    raises `Unanswered`. The one rule for a memory row and for a shared row."""
    if pair not in answer.answered:
        raise Unanswered
    check = answer.checks.get(pair)
    return None if check is None or check.state == _SATISFIED else check


def hold(pair: Pair, check: Check, *, high: bool, identity: tuple[str, ...]) -> Held:
    """The entry of a pair `verdict` holds, for the row with that identity key."""
    return Held(
        memory_key=pair[2],
        suite=check.suite,
        revision=check.revision,
        state=check.state,
        passed=check.passed,
        failed=check.failed,
        unavailable=check.unavailable,
        content_sha256=pair[3],
        high=high,
        identity=identity,
        drifted=check.drifted,
    )


def held(
    rows: Sequence[Any], current: Mapping[Any, Any], answer: SuiteAnswer
) -> tuple[list[Held], bool]:
    """The rows of `rows` a required suite holds, in batch order, and whether a
    candidate's pair is missing from the answer. `current` holds the heads read for the
    rows' identity keys. A row that serves what its key serves now is never a candidate,
    whatever the answer holds: a pin, a tag or a lock writes no new content."""
    heads = {row_identity(head): head for head in current.values() if head is not None}
    out: list[Held] = []
    unanswered = False
    for row in rows:
        if not served(row):
            continue
        pair = _pair(row)
        head = heads.get(row_identity(row))
        if served(head) and served_hash(head) == pair[3]:
            continue
        try:
            check = verdict(pair, answer)
        except Unanswered:
            unanswered = True
            continue
        if check is not None:
            out.append(
                hold(
                    pair,
                    check,
                    high=str(row_field(row, "sensitivity") or "") == "high",
                    identity=row_identity(row),
                )
            )
    return out, unanswered
