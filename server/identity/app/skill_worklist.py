"""The skill drafts of one namespace that wait for an admin's decision, as the
namespace's worklist lists them to its writers."""

from __future__ import annotations

from server.core.ch import own_write_reads
from server.core.datetimes import to_naive_utc
from server.core.errors import LoomServerError
from server.identity.app.skills import listed_row
from server.identity.domain.skill_drafts import by_skill
from server.identity.store import skills as repo
from server.memory.domain.worklist import Caller, Entry


async def waiting_drafts(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's skills whose latest revision is a draft, the oldest save first,
    then by name: the whole count, and at most `limit` of them. Each skill is taken as a
    writer of the namespace lists it (`listed_row`), which the kind's listing role
    already asked of the caller. The read has no cap, so the count is exact. A draft
    with no save time fails the kind: the time of the read would be served as a fact."""
    # A draft just saved or just decided is seen, on any replica.
    with own_write_reads():
        acts = await repo.namespace_acts(org, [namespace])
    drafts = []
    for (_, name), rows in by_skill(acts).items():
        row = listed_row(namespace, name, rows, writer=True)
        if row is None or row.open_draft is None:
            continue
        if row.open_draft.saved_at is None:
            raise LoomServerError(f"the draft of skill {name} has no save time")
        drafts.append((to_naive_utc(row.open_draft.saved_at), name, row.open_draft.revision))
    drafts.sort()
    entries = [
        Entry(
            kind="skill_draft",
            target_kind="skill",
            target_key=name,
            agent="-",
            # With the revision, what the settling op takes.
            ref=name,
            revision=revision,
            state="draft",
            label=name,
            waiting_since=saved_at,
        )
        for saved_at, name, revision in drafts[:limit]
    ]
    return len(drafts), False, entries
