"""The state of a regression suite's checks for many contents of memory keys at once,
as a listing reads it for the rows it returns and an accept for the rows it decides,
and for many contents of documents.

`for_keys` answers, for each `(memory_key, content_sha256)` asked, the suite that covers
the key, its current revision, whether it is required, and the state and counts of the
set that decides: the
state `knowledge.suites.results` answers for that key and hash, from the same function
(`server/knowledge/domain/suite_state.py`) over the same deciding set. It reads what the
suites cover, then, only when a key is covered, the counts of the covered keys' sets:
no case id and no case text. `for_documents` answers the same for
`(source_uri, content_sha256)` pairs, over the suites' document selections and the sets
recorded for documents. A case whose pinned evidence drifted is left out of the
deciding set's counts as `results` leaves it out (`server/knowledge/app/suite_pins.py`):
when a key is covered, one more read of the suites finds the pins of the covering
revisions, and when a case drifted the counts statement reads the deciding set's case
ids too. Nothing here checks a role: the caller's op does."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field

from server.core.repo_base import _CHClient
from server.knowledge.app import suite_pins, suite_stores
from server.knowledge.domain import suite_state, suites

_NO_SET = suite_state.Counts(0, 0, 0)


@dataclass(frozen=True)
class Checks:
    """The checks of one content of a memory key or of a document: the suite that
    covers it, its current revision, the state of the content under it, the deciding
    set's cases by outcome (zeros without one), whether the suite is required, and the
    current revision's cases whose pinned evidence drifted, left out of those counts.
    `drifted` is counted with no deciding set too: a run before the publish that pins
    the current evidence would be spent."""

    suite: str
    revision: int
    state: suite_state.State
    passed: int
    failed: int
    unavailable: int
    required: bool
    drifted: int = 0


async def for_keys(
    org: str,
    namespace: str,
    contents: Collection[tuple[str, str]],
    *,
    required_only: bool = False,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], Checks]:
    """The checks of each `(memory_key, content_sha256)` of `contents` whose key a suite
    of the namespace covers; a key no suite covers has no entry. A key is asked once per
    content: two proposals of one key each read their own state. One statement when no
    key is covered; else one more for the pins of the covering revisions, one read a
    kind and batch of their pinned items when a revision holds a pin, and one counts
    statement per slice of keys. With `required_only` a key whose suite is not required
    has no entry either, and no pins or counts are read for it."""
    return await _checks(org, namespace, contents, "memory", required_only, ch)


async def for_documents(
    org: str,
    namespace: str,
    contents: Collection[tuple[str, str]],
    *,
    required_only: bool = False,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], Checks]:
    """The checks of each `(source_uri, content_sha256)` of `contents` whose address a
    suite of the namespace covers, as `for_keys` answers them for memory keys: an
    address no suite covers has no entry, and with `required_only` neither has one
    whose suite is not required, for which no counts are read. An address is a
    document's `source_uri` exactly as it is stored."""
    return await _checks(org, namespace, contents, "document", required_only, ch)


async def _checks(
    org: str,
    namespace: str,
    contents: Collection[tuple[str, str]],
    kind: str,
    required_only: bool,
    ch: _CHClient | None,
) -> dict[tuple[str, str], Checks]:
    """`for_keys` (`kind` `memory`) and `for_documents` (`document`): the suites'
    selection of that kind decides which suite covers a key, and only the sets recorded
    for that kind are counted."""
    if not contents:
        return {}
    heads = await suite_stores.selections(org, namespace, ch=ch)
    covered = suites.coverage_of(heads, kind)
    revisions = {str(h["suite"]): int(h["revision"]) for h in heads}
    required = {str(h["suite"]) for h in heads if h["required"]}
    suite_of = {
        key: suite
        for key in {key for key, _ in contents}
        if (suite := covered.suite_for(key)) is not None
        and (suite in required or not required_only)
    }
    if not suite_of:
        return {}
    drift = await suite_pins.drift_by_suite(
        org, namespace, {suite: revisions[suite] for suite in set(suite_of.values())}, ch=ch
    )
    # Each covered key's groups under its suite, by content hash and revision. A set
    # recorded under a suite that no longer covers the key says nothing about it.
    groups: dict[str, dict[tuple[str, int], suite_state.Counts]] = {}
    for row in await suite_stores.newest_counts(
        org, namespace, list(suite_of), target_kind=kind, cases=bool(drift), ch=ch
    ):
        key = str(row["memory_key"])
        suite = str(row["suite"])
        if suite != suite_of[key]:
            continue
        group = (str(row["content_sha256"]), int(row["suite_revision"]))
        # Drift is of the current revision's cases; a set at an earlier one decides nothing.
        drifted = drift.get(suite, frozenset()) if group[1] == revisions[suite] else frozenset()
        groups.setdefault(key, {})[group] = suite_state.deciding_counts(row, drifted)
    out: dict[tuple[str, str], Checks] = {}
    for key, sha in contents:
        suite = suite_of.get(key)
        if suite is None:
            continue
        of_key = groups.get(key, {})
        deciding = of_key.get((sha, revisions[suite]))
        counts = deciding or _NO_SET
        out[(key, sha)] = Checks(
            suite=suite,
            revision=revisions[suite],
            state=suite_state.state(deciding, other_set=len(of_key) > (deciding is not None)),
            passed=counts.passed,
            failed=counts.failed,
            unavailable=counts.unavailable,
            required=suite in required,
            drifted=len(drift.get(suite, ())),
        )
    return out


@dataclass(frozen=True)
class Cover:
    """The memory keys the required suites of one namespace cover, by the selections
    of their current revisions. False when the namespace has no required suite."""

    covered: suites.Coverage = field(default_factory=lambda: suites.coverage(()))
    required: frozenset[str] = frozenset()

    def covers(self, memory_key: str) -> bool:
        """Whether the suite that covers `memory_key` is required."""
        return self.covered.suite_for(memory_key) in self.required

    def __bool__(self) -> bool:
        return bool(self.required)


async def required_cover(org: str, namespace: str, *, ch: _CHClient | None = None) -> Cover:
    """Which memory keys of the namespace a required suite covers, from the one
    selections statement `for_keys` reads. No counts are read: the answer says a key is
    covered, never whether a content of it is checked."""
    heads = await suite_stores.selections(org, namespace, ch=ch)
    return Cover(
        suites.coverage((h["suite"], h["memory_keys"], h["memory_key_prefixes"]) for h in heads),
        frozenset(str(h["suite"]) for h in heads if h["required"]),
    )
