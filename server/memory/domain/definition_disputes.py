"""The names a namespace's current definitions disagree on. Pure.

A claim is a live namespace-wide `definition` row under a `definition/` key, with valid
names and not labelled `high`, shared or not. A dispute is two or more claims that hold a
name and whose text is not all equal: the folded `body` when it is a string, else the
served hash of the whole value. Case, spacing, aliases and any other field make none.

A claim may declare the scope it applies to: its value's `applies_to`, an object of
`team`, `product`, the period `effective_from` to `effective_to` (calendar days, both
inclusive, either end open) and a `note` that gives the reason. Two claims are separated
when both declare `team` or both declare `product` with different values, or when both
declare a period and the two share no day. A dispute whose differing claims are all
separated reads as `alternatives`: definitions for different teams, products or periods,
with none to correct. The note separates nothing. A declared scope that is not valid
(`_read_scope`) declares nothing at all, and its claim says so.

An administrator may record that two claims both apply. The record holds the content hash
each claim served when it was made, and counts for the pair only while both claims still
serve that hash: an edit to either leaves the pair open again. A dispute whose differing
claims are each separated or so recorded, with at least one pair recorded, reads as
`allowed`.

An administrator may instead confirm that two claims disagree. That record holds the same
two hashes and counts on the same terms, prefers neither claim and lets neither stand: a
dispute whose open pairs are each allowed or confirmed, with at least one confirmed, reads
as `confirmed`.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import date, datetime
from itertools import combinations
from typing import Any, Literal

from server.core.hashing import served_content_sha256
from server.memory.domain.definition_check import liveness_lapse
from server.memory.domain.definitions import (
    DEFINITION_KEY_PREFIX,
    definition_names,
    fold_name,
    written_names,
)
from server.memory.domain.memory_types import DEFINITION
from server.memory.domain.sensitivity import HIGH

# The keys of `applies_to` that are compared by value, in the order a claim serves them.
SCOPE_KEYS = ("team", "product")
# The first and the last day of the period a definition applies in, served after them.
PERIOD_KEYS = ("effective_from", "effective_to")
# The reviewer's reason, served last and never compared.
NOTE_KEY = "note"
# The longest team, product or date that is read, in characters as written.
SCOPE_VALUE_CHARS = 64
# The longest note that is read, in characters as written.
SCOPE_NOTE_CHARS = 500
_READ_KEYS = frozenset((*SCOPE_KEYS, *PERIOD_KEYS, NOTE_KEY))
# A calendar day as a period's end writes it.
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# A period: its first and its last day, None for an end that is open.
Period = tuple[date | None, date | None]

# A dispute's states. `suspected`: its definitions may contradict each other.
State = Literal["suspected", "alternatives", "allowed", "confirmed"]
SUSPECTED: State = "suspected"
ALTERNATIVES: State = "alternatives"
ALLOWED: State = "allowed"
# An administrator looked and recorded that the definitions disagree.
CONFIRMED: State = "confirmed"
# The states that record that a dispute's definitions both stand: nothing waits for a
# person. A state outside this set, one added later included, is unresolved.
BOTH_STAND: frozenset[State] = frozenset({ALTERNATIVES, ALLOWED})


@dataclass(frozen=True)
class Claim:
    memory_key: str
    memory_id: str
    version: int
    # The hash `memory.promote` takes as `approved_sha256`.
    content_sha256: str
    term: str  # as written
    aliases: tuple[str, ...]  # as written
    body: str | None  # None when the value's `body` is not a string
    names: frozenset[str]  # folded
    # What two claims are compared on: the folded body, or the hash of a value without one.
    text: tuple[str, str]
    # The scope the definition declares, as served: each key its `applies_to` holds, in
    # the order `team`, `product`, `effective_from`, `effective_to`, `note`, with the value
    # as written, trimmed. Empty when it declares none or declares a scope that is not valid.
    applies_to: tuple[tuple[str, str], ...]
    # Each of `SCOPE_KEYS` it declares, with the value folded as a name is: what two
    # scopes are compared on by value.
    scope: tuple[tuple[str, str], ...]
    # The head's writer (`human:<subject>` or `process:<subject>`), how its content
    # entered memory, and the resource it was lifted from ('' when none), as stored.
    actor: str
    source_class: str
    source_resource_id: str
    # The period it declares; None when it declares neither end.
    period: Period | None = None
    # Its value holds an `applies_to` that is not valid: it declares nothing.
    applies_to_invalid: bool = False


@dataclass(frozen=True)
class Dispute:
    names: tuple[str, ...]  # folded, sorted: every name exactly these claims hold
    claims: tuple[Claim, ...]  # two or more, by key


# What an administrator recorded about two definitions: that both apply, or that they
# disagree.
Decision = Literal["allow", "confirm"]


@dataclass(frozen=True)
class PairException:
    """A recorded decision about the definitions under two keys, with the content hash
    each one served when it was recorded."""

    memory_key_a: str  # sorts before memory_key_b
    memory_key_b: str
    content_sha256_a: str
    content_sha256_b: str
    allowed_at: datetime
    allowed_by: str
    reason: str
    decision: Decision = "allow"


def recorded_decision(content: tuple[str, str], confirmed: tuple[str, str]) -> Decision | None:
    """What a row of the pair table decides about two definitions, from its two content
    hashes and its two confirmed hashes: an allow holds both content hashes and no
    confirmed hash, a confirmation both confirmed hashes and no content hash. Any other
    row decides nothing: one without hashes is an exception by key, and one that holds
    some of both kinds is read as nothing."""
    if all(content) and not any(confirmed):
        return "allow"
    if all(confirmed) and not any(content):
        return "confirm"
    return None


def pair_of(key: str, other: str) -> tuple[str, str]:
    """Two keys in the order an exception stores them."""
    return (key, other) if key < other else (other, key)


def holds(exception: PairException, claims: Mapping[str, Claim]) -> bool:
    """Whether the decision counts for its pair among `claims` (by key): both keys are
    claims that serve the hash it recorded. An empty hash is the hash of no text, so a
    pair recorded without hashes decides nothing."""
    a, b = claims.get(exception.memory_key_a), claims.get(exception.memory_key_b)
    if a is None or b is None:
        return False
    return (a.content_sha256, b.content_sha256) == (
        exception.content_sha256_a,
        exception.content_sha256_b,
    )


def claim_of(
    *,
    memory_key: str,
    memory_id: str,
    version: int,
    memory_type: str,
    value: Any,
    sensitivity: str,
    status: str,
    invalid_at: datetime | None,
    expires_at: datetime | None,
    valid_to: datetime | None,
    actor: str,
    source_class: str,
    source_resource_id: str,
    now: datetime,
) -> Claim | None:
    """The claim a namespace-wide row's head makes, or None when it makes none: another
    type or key prefix, not live (`liveness_lapse`, as `memory.promote` judges it),
    labelled `high`, or no valid names. The times are naive UTC."""
    if memory_type != DEFINITION or not memory_key.startswith(DEFINITION_KEY_PREFIX):
        return None
    if sensitivity == HIGH:
        return None
    live = liveness_lapse(
        status=status, invalid_at=invalid_at, expires_at=expires_at, valid_to=valid_to, now=now
    )
    names = definition_names(value) if live is None else None
    if names is None:
        return None
    term, *aliases = written_names(value)
    body = value.get("body")
    sha256 = served_content_sha256(value)
    declared = _read_scope(value.get("applies_to"))
    return Claim(
        memory_key=memory_key,
        memory_id=memory_id,
        version=version,
        content_sha256=sha256,
        term=term,
        aliases=tuple(aliases),
        body=body if isinstance(body, str) else None,
        names=frozenset(names),
        text=("body", fold_name(body)) if isinstance(body, str) else ("value", sha256),
        applies_to=declared.served,
        scope=declared.compared,
        actor=actor,
        source_class=source_class,
        source_resource_id=source_resource_id,
        period=declared.period,
        applies_to_invalid=not declared.valid,
    )


@dataclass(frozen=True)
class _Scope:
    """What one `applies_to` declares."""

    served: tuple[tuple[str, str], ...] = ()  # `Claim.applies_to`
    compared: tuple[tuple[str, str], ...] = ()  # `Claim.scope`
    period: Period | None = None
    valid: bool = True


_NOTHING = _Scope()
_NOT_VALID = _Scope(valid=False)


def _read_scope(applies_to: Any) -> _Scope:
    """The scope an `applies_to` declares. None declares nothing. A declared one is not
    valid, and then declares nothing at all, when it is not an object of `team`,
    `product`, `effective_from`, `effective_to` and `note` alone, each a string of at
    most `SCOPE_VALUE_CHARS` characters (`SCOPE_NOTE_CHARS` for the note), when a date is
    no calendar day written `YYYY-MM-DD`, or when the period ends before it starts: a
    misspelled key separates nothing. A blank value (a team or product that folds to
    nothing, a date or note that is empty once trimmed) declares nothing for its key
    only."""
    if applies_to is None:
        return _NOTHING
    if not isinstance(applies_to, dict) or not _READ_KEYS.issuperset(applies_to):
        return _NOT_VALID
    for key, value in applies_to.items():
        longest = SCOPE_NOTE_CHARS if key == NOTE_KEY else SCOPE_VALUE_CHARS
        if not isinstance(value, str) or len(value) > longest:
            return _NOT_VALID
    served: list[tuple[str, str]] = []
    compared: list[tuple[str, str]] = []
    for key in SCOPE_KEYS:
        written = applies_to.get(key, "")
        if folded := fold_name(written):
            served.append((key, written.strip()))
            compared.append((key, folded))
    days: list[date | None] = []
    for key in PERIOD_KEYS:
        written = applies_to.get(key, "").strip()
        day = _day(written) if written else None
        if written and day is None:
            return _NOT_VALID
        if written:
            served.append((key, written))
        days.append(day)
    first, last = days
    if first is not None and last is not None and last < first:
        return _NOT_VALID
    if note := applies_to.get(NOTE_KEY, "").strip():
        served.append((NOTE_KEY, note))
    period = (first, last) if first is not None or last is not None else None
    return _Scope(tuple(served), tuple(compared), period)


def _day(written: str) -> date | None:
    """The calendar day `written` names as `YYYY-MM-DD`, or None when it names none."""
    if _DAY.fullmatch(written) is None:
        return None
    try:
        return date.fromisoformat(written)
    except ValueError:  # the right shape and no day of the calendar, as 2025-02-30
        return None


def _ends_before(one: Period, other: Period) -> bool:
    """Whether `one` has a last day and `other` a first day that comes after it."""
    last, first = one[1], other[0]
    return last is not None and first is not None and last < first


def separated(a: Claim, b: Claim) -> bool:
    """Whether both claims declare one scope key with different values, or both declare
    a period and the two share no day. A key or a period only one of them declares
    separates nothing, and an open end reaches every day on its side."""
    theirs = dict(b.scope)
    if any(key in theirs and theirs[key] != value for key, value in a.scope):
        return True
    if a.period is None or b.period is None:
        return False
    return _ends_before(a.period, b.period) or _ends_before(b.period, a.period)


def dispute_state(
    claims: Sequence[Claim],
    *,
    checks: int,
    allowed: Set[tuple[str, str]] = frozenset(),
    confirmed: Set[tuple[str, str]] = frozenset(),
) -> tuple[State, int]:
    """A dispute's state and the pair checks it took, at most `checks`. `allowed` holds
    the key pairs (`pair_of`) a current decision lets both apply, `confirmed` the ones a
    current confirmation covers. `SUSPECTED` at the first two of `claims` whose text
    differs that are neither separated, allowed nor confirmed, and when `checks` end
    before the last pair is looked at. Otherwise `CONFIRMED` when a differing pair that
    nothing separates is confirmed, `ALLOWED` when one is allowed and none confirmed, and
    `ALTERNATIVES` when every differing pair is separated."""
    spent = 0
    excepted = disagreed = False
    for a, b in combinations(claims, 2):
        if spent == checks:
            return SUSPECTED, spent
        spent += 1
        if a.text == b.text or separated(a, b):
            continue
        pair = pair_of(a.memory_key, b.memory_key)
        if pair in allowed:
            excepted = True
        elif pair in confirmed:
            disagreed = True
        else:
            return SUSPECTED, spent
    if disagreed:
        return CONFIRMED, spent
    return (ALLOWED if excepted else ALTERNATIVES), spent


def name_groups(
    held: Mapping[str, Set[str]], *, only: str | None = None
) -> list[tuple[tuple[str, ...], tuple[str, ...]]]:
    """The folded names two or more keys of `held` (key to its names) hold, as
    `(names, keys)`, both sorted: names the same keys hold are one group, and the groups
    come in the order of their first name. `only` keeps the group that holds that name."""
    holders: dict[str, set[str]] = {}
    for key, names in held.items():
        for name in names:
            holders.setdefault(name, set()).add(key)
    groups: dict[frozenset[str], list[str]] = {}
    for name in sorted(holders):
        if len(holders[name]) > 1:
            groups.setdefault(frozenset(holders[name]), []).append(name)
    return [
        (tuple(names), tuple(sorted(keys)))
        for keys, names in groups.items()
        if only is None or only in names
    ]


def dispute_candidates(claims: Iterable[Claim], *, only: str | None = None) -> list[Dispute]:
    """The disputes among `claims` (one per key), by first name: each group of
    `name_groups` whose claims do not all hold the same text. No claim is preferred."""
    by_key = {c.memory_key: c for c in claims}
    out: list[Dispute] = []
    for names, keys in name_groups({k: c.names for k, c in by_key.items()}, only=only):
        held = tuple(by_key[k] for k in keys)
        if len({c.text for c in held}) > 1:
            out.append(Dispute(names=names, claims=held))
    return out
