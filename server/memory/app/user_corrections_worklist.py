"""The worklist's `user_contradicted` kind: the memories two or more people said are
wrong in sessions that were served them, at the revision they still hold, with nobody's
correction dismissed since. One entry per row; it holds no text of the memory or of the
corrections."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.memory.domain.worklist import Caller, Entry
from server.memory.store import reads
from server.memory.store import user_corrections as store
from server.memory.store.rows import version_time

KIND = "user_contradicted"
# Q8 answers at most this many rows: past it, the count is a floor.
# not a setting: it repeats Q8's LIMIT, and the answer says when a read reaches it
_CONTRADICTED_ROWS = 2000


async def contradicted_by_users(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The served rows that hold a revision two or more authors contradicted, the newest
    correction first: their count, whether the read stopped at its cap, and at most
    `limit` entries, each waiting since its first correction."""
    rows = await store.contradicted(org, namespace)
    # (key, hash) -> author -> their newest correction of that revision
    authors: dict[tuple[str, str], dict[str, datetime]] = {}
    first: dict[tuple[str, str], datetime] = {}
    for r in rows:
        said = (str(r["memory_key"]), str(r["memory_sha256"]))
        authors.setdefault(said, {})[str(r["author"])] = r["last_at"]
        first[said] = min(first.get(said, r["first_at"]), r["first_at"])
    wanted = [said for said, who in authors.items() if len(who) >= 2]
    if not wanted:
        return 0, len(rows) >= _CONTRADICTED_ROWS, []
    heads = {
        (str(h["memory_key"]), h["content_sha256"]): h
        for h in await reads.served_heads_holding(org, namespace, wanted)
    }
    # The revisions each row may hold, newest correction first: a pair goes to the row that
    # stores its hash, else to its key's row that stores none (keyed ''), so that row is
    # judged once for all of them.
    claims: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for said in wanted:
        holder = said if said[1] and said in heads else (said[0], "")
        claims.setdefault(holder, []).append(said)
    live = [
        (heads[holder], since)
        for holder, said in claims.items()
        if holder in heads
        and (since := _waiting_since(heads[holder], said, authors, first)) is not None
    ]
    entries = [
        Entry(
            kind=KIND,
            target_kind="memory",
            target_key=str(head["memory_key"]),
            agent=str(head["agent"]),
            ref=str(head["memory_id"]),
            revision=None,
            state="open",
            label=str(head["memory_key"]),
            waiting_since=since,
        )
        for head, since in live[:limit]
    ]
    return len(live), len(rows) >= _CONTRADICTED_ROWS, entries


def _waiting_since(
    head: dict[str, Any],
    said: list[tuple[str, str]],
    authors: dict[tuple[str, str], dict[str, datetime]],
    first: dict[tuple[str, str], datetime],
) -> datetime | None:
    """Since when the served row `head` waits as holding the revisions `said`: the first
    of their corrections. A row that stores no hash holds them only when two of their
    authors corrected it after it was written, as a mark matches it by time
    (`contradicted_date`); None when it does not."""
    if head["content_sha256"]:
        return first[said[0]]
    written = version_time(int(head["version"]))
    who = {author for s in said for author, at in authors[s].items() if written <= at}
    since = [first[s] for s in said if written <= max(authors[s].values())]
    return min(since) if len(who) >= 2 else None
