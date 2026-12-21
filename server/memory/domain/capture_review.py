"""Which proposals are session memories waiting for their writer's review (captures), and
which of a writer's waiting captures a capture batch rejects.

A capture is a proposal the session capture extracted: `source_class` `extracted` and a
session id. Rule (c) of `memory.proposal_decide` (a writer keeps or drops the session
memories it wrote, in a namespace that is its own) and the `mine` listing reach captures
only, never the namespace-wide proposals another rule holds for a person. `source_class`
is server-stamped and both terms are columns, so the SQL twin scans no array.

A capture over a key that already holds a fact, at the key or at a sibling key of its
base key, waits beside it under its own sibling key (`sibling_key`), and its
`conflict_with` names the rows it would replace. A keep of it replaces (supersedes) its
writer's own live rows under the same base key and flags the rest (`split_peers`). A row
of another scope key (`fact_scope.scope_key`) is neither replaced nor flagged: the key is
shared, the scope is not.

A capture waits until its writer decides it, with two limits (`to_reject`). One that was
offered to its writer for review and then left `memory_capture_proposal_ttl_days` is
dropped (`expired`), and the oldest offered past the writer's
`memory_capture_proposal_cap` are dropped too (`backlog`). The clock is `updated_at`,
which every content write and a reopen move to now, so a reopened capture waits a whole
TTL again. A capture that was never offered never expires; past `CEILING_FACTOR` times
the cap the oldest of all go, offered or not, so a writer who is never offered a review
still has a bounded queue."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from server.memory.domain import fact_scope
from server.memory.domain.extracted_facts import KEY_MAX_LEN
from server.memory.domain.lock import refuses_cross_key_retirement
from server.memory.domain.proposal_review import row_field
from server.memory.domain.temporal_sql import LIVE_STATUSES, VALUE_STATUSES

# Holds no `{` or `}`: concatenate it into a statement, never bind it as a parameter.
CAPTURE_SQL = "(source_class = 'extracted' AND session_id != '-')"
# A proposal the actor bound as `viewer` is shown outside its own namespace: not a
# capture, or a capture it wrote (`server.memory.app.capture_review.visible_to`). Every
# listing and count of proposals that hides the captures of other writers takes it.
VISIBLE_PROPOSAL_SQL = f"(NOT {CAPTURE_SQL} OR actor = {{viewer:String}})"

# The rejection reasons the expiry rule writes on a capture left waiting: past its time
# (`expired`) or past the writer's cap (`backlog`). Neither is the writer's decision, so
# a text dropped for either is proposed again when a later session says it.
EXPIRED = "expired"
BACKLOG = "backlog"
NOT_DECIDED_REASONS = (EXPIRED, BACKLOG)

# Past this many times the cap, the oldest of a writer's waiting captures go, offered or not.
CEILING_FACTOR = 3
# Who an expiry's audit row names: the server's pass, never the writer's own drop.
PROCESS_ACTOR = "process:capture_review"
# How far ahead `expiring` looks: a waiting capture the expiry rule drops within this many
# days.
EXPIRING_WITHIN_DAYS = 3  # not a setting: the wire field is named `expiring_3d`
DAY_SECONDS = 86_400  # not a setting: a unit


def is_capture(row: Any) -> bool:
    """The Python twin of `CAPTURE_SQL`, for a row object or a mapping."""
    session = str(row_field(row, "session_id") or "-")
    return row_field(row, "source_class") == "extracted" and session != "-"


# The suffix a sibling key ends with: `_r` and 6 hex digits of the value's hash. A
# statement that matches it binds it as a parameter (`fact_ids_by_keys`).
SIBLING_SUFFIX = r"_r[0-9a-f]{6}$"
_SIBLING = re.compile(SIBLING_SUFFIX)
_SUFFIX_LEN = len("_r") + 6
# How many `superseded_by` links a retired peer is followed to the row that replaced it:
# one per sibling of the same held row kept in a later round.
HOPS = 3


def base_key(key: str) -> str:
    """The key a sibling key was made from, as far as it fits beside the suffix: `key`
    without its sibling suffix, cut so a suffix fits within the extractor's key length.
    A key and each of its siblings share one base key.

    So keys that share their first 56 characters (`KEY_MAX_LEN` less the suffix) share
    one base key too: `_disambiguate_key`'s `<key[:62]>_2` beside a 64-character key is
    one, and a keep of a capture over either replaces its writer's row at the other when
    its `conflict_with` names that row."""
    return _SIBLING.sub("", key)[: KEY_MAX_LEN - _SUFFIX_LEN].rstrip("_")


def is_sibling(key: str, base: str) -> bool:
    """Whether `key` is a sibling key of the base key `base`: `base`, `_r` and 6 hex
    digits, as `fact_ids_by_keys` matches it."""
    return _SIBLING.search(key) is not None and _SIBLING.sub("", key) == base


def sibling_key(key: str, value_sha: str) -> str:
    """The key a capture over a held `key` is stored under: its base key and the first 6
    hex digits of the value's hash (`value_sha`). One text always gets the same sibling,
    so a repeat of it folds into the waiting row."""
    return f"{base_key(key)}_r{value_sha[:6]}"


def split_peers(row: Any, heads: Mapping[str, Any]) -> tuple[list[Any], list[Any], list[str]]:
    """What keeping the capture `row` does to each row its `conflict_with` names, given
    those rows' current versions in `heads` (memory id -> row, `peer_heads`).

    Returns `(gone, edit_only, flagged)`:
    - `gone`: the live rows `row`'s writer wrote under the same base key; the keep
      supersedes them.
    - `edit_only`: such rows that no retirement may take (pinned, locked, a definition);
      they are revised with the kept text instead, and the keep flags them.
    - `flagged`: the ids the keep flags as conflicting beside it: `edit_only`'s, and
      every other live or waiting peer (another writer's, another key's).

    A peer of another scope key than `row`'s is in none of them.

    A retired peer stands for the row its `superseded_by` chain ends at (at most `HOPS`
    links, which `heads` must hold), so a sibling kept after another replaces the first.
    The row at the end counts only when it is the writer's under the base key, and is
    never flagged: the capture was never judged against it."""
    writer = str(row_field(row, "actor") or "")
    base = base_key(str(row_field(row, "memory_key") or ""))
    scope = _scope(row)
    gone: dict[str, Any] = {}
    edit_only: dict[str, Any] = {}
    flagged: list[str] = []
    for peer_id in row_field(row, "conflict_with") or []:
        head, hops = _chain_end(str(peer_id), heads)
        if head is None or _scope(head) != scope:
            continue
        memory_id = str(row_field(head, "memory_id"))
        if _replaceable(head, writer, base):
            if row_field(head, "pinned") or refuses_cross_key_retirement(head):
                edit_only.setdefault(memory_id, head)
                flagged.append(memory_id)
            else:
                gone.setdefault(memory_id, head)
        elif hops == 0:
            flagged.append(memory_id)
    flagged = list(dict.fromkeys(flagged))
    return list(gone.values()), list(edit_only.values()), flagged


def live_peers(row: Any, heads: Mapping[str, Any]) -> list[str]:
    """The ids of `row`'s `conflict_with` whose current version in `heads` is live or
    waiting and of `row`'s scope key: what an accept that replaces nothing flags beside
    it. A retired peer, one of another scope, or one `heads` does not hold, is left as it
    is."""
    ids = dict.fromkeys(str(p) for p in row_field(row, "conflict_with") or [] if p)
    scope = _scope(row)
    return [
        i
        for i in ids
        if i in heads and _status(heads[i]) in VALUE_STATUSES and _scope(heads[i]) == scope
    ]


def _chain_end(peer_id: str, heads: Mapping[str, Any]) -> tuple[Any, int]:
    """The row a peer stands for: the peer itself while it is live or waiting, else the
    row its `superseded_by` links lead to within `HOPS`, with the links followed. None
    when the chain leaves `heads` or ends at no live or waiting row."""
    head, hops = heads.get(peer_id), 0
    while head is not None and _status(head) not in VALUE_STATUSES and hops < HOPS:
        head, hops = heads.get(str(row_field(head, "superseded_by") or "")), hops + 1
    if head is None or _status(head) not in VALUE_STATUSES:
        return None, hops
    return head, hops


def _replaceable(head: Any, writer: str, base: str) -> bool:
    """Whether a keep replaces `head`: a live row `writer` wrote under the base key."""
    return (
        _status(head) in LIVE_STATUSES
        and str(row_field(head, "actor") or "") == writer
        and base_key(str(row_field(head, "memory_key") or "")) == base
    )


def _status(row: Any) -> str:
    return str(row_field(row, "status") or "")


def _scope(row: Any) -> tuple[str, ...]:
    return fact_scope.scope_key(
        row_field(row, "tags") or (), str(row_field(row, "session_id") or "")
    )


def epoch_seconds(at: datetime | None) -> int:
    """`at` in epoch seconds, a naive time read as UTC (ClickHouse's convention); 0 for
    None, a time before every row."""
    if at is None:
        return 0
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return int(at.timestamp())


@dataclass(frozen=True, slots=True)
class Queued:
    """One waiting capture of a writer: its key, its stored content hash, and its
    `updated_at` in epoch seconds (the expiry clock)."""

    key: str
    sha: str
    at: int


def to_reject(
    queue: Sequence[Queued],
    total: int,
    *,
    now: int,
    offered_before: int,
    ttl_days: int,
    cap: int,
    n_new: int,
) -> list[tuple[Queued, str]]:
    """Which of a writer's waiting captures a capture batch rejects, and why, oldest
    first.

    `queue` is the oldest-written part of all `total` of them, sorted by `at`. A capture
    was offered when it was last written before `offered_before`, the latest offer made
    in an earlier session (0 for none; a later instant counts as now). Offered captures
    older than the TTL go first (`expired`), then the oldest offered ones past `cap`
    (`backlog`). Then, if the queue would still pass `CEILING_FACTOR` x `cap` once the
    batch's `n_new` facts land, the oldest of all go (`backlog`), offered or not.

    Because `queue` is sorted by `at`, each step takes a prefix of what is left, so the
    answer is always a prefix of `queue`."""
    offered_before = min(offered_before, now)
    offered = [q for q in queue if q.at < offered_before]
    too_old = now - ttl_days * DAY_SECONDS
    expired = [q for q in offered if q.at < too_old]
    picks = [(q, EXPIRED) for q in expired]

    still_offered = offered[len(expired) :]
    over_cap = max(0, len(still_offered) - cap)
    picks += [(q, BACKLOG) for q in still_offered[:over_cap]]

    # `n_new` counts the batch's facts, an upper bound on the rows it adds (a repeat or a
    # revision adds none), so at the ceiling a batch may reject a few more than needed.
    over_ceiling = max(0, total - len(picks) + n_new - CEILING_FACTOR * cap)
    oldest_left = queue[len(picks) : len(picks) + over_ceiling]
    picks += [(q, BACKLOG) for q in oldest_left]
    return picks


def one_key_each(rows: Sequence[Queued]) -> list[list[Queued]]:
    """`rows` cut into consecutive groups in which no key repeats, so one decision call
    names each key once: two sessions may each hold a capture under the same key."""
    groups: list[list[Queued]] = []
    keys_in_group: set[str] = set()
    for row in rows:
        if not groups or row.key in keys_in_group:
            groups.append([])
            keys_in_group = set()
        groups[-1].append(row)
        keys_in_group.add(row.key)
    return groups


def expiring_before(offered_before: int, *, now: int, ttl_days: int) -> int:
    """The epoch second before which a waiting capture last written is dropped by the
    expiry rule within `EXPIRING_WITHIN_DAYS`: it was offered (written before
    `offered_before`, a later instant counting as now) and reaches the TTL within those
    days. 0 when nothing was offered. `memory.proposals` counts (`expiring_3d`) and marks
    (`expiring`) the captures written before it."""
    reaches_ttl_soon = now - (ttl_days - EXPIRING_WITHIN_DAYS) * DAY_SECONDS
    return max(0, min(offered_before, now, reaches_ttl_soon))
