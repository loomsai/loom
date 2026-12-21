"""The role a named account holds on a namespace through a live grant made to it.

`direct_roles` answers for a third party, not for the caller: it reads the grants table
and nothing else. A role carried by a group, by `everyone`, by a collection's lineage or
only by a token's claims is not counted, because the server holds no record that the
account would be admitted with it.
"""

from __future__ import annotations

from collections.abc import Iterable

from server.auth import aliases
from server.core.ch import decision_reads, own_write_reads
from server.identity.store import grants as grants_repo
from server.operations.base import Role, grant_rank, rank_role


async def direct_roles(org: str, namespace: str, subjects: Iterable[str]) -> dict[str, Role | None]:
    """The role each of `subjects` holds on (org, namespace) through a live direct
    grant, None for none. One statement reads the namespace's grants, however many
    subjects are asked about. A subject that holds less than writer under its own
    spelling is looked up in the same rows under the account's other spellings, so a
    grant under either counts. A failed alias read leaves the subject's own spelling
    (`aliases.subject_aliases`): toward a refusal, never toward access."""
    wanted = list(dict.fromkeys(s.lower() for s in subjects if s))
    if not wanted:
        return {}
    with own_write_reads():  # a grant made a moment ago, maybe through another replica
        rows = await grants_repo.active_on(org, namespace)
    ranks: dict[str, int] = {}
    for r in rows:
        subject = str(r["subject"]).lower()
        ranks[subject] = max(ranks.get(subject, 0), grant_rank(str(r["role"])))
    held: dict[str, Role | None] = {}
    for subject in wanted:
        role = rank_role(ranks.get(subject, 0))
        if role is None or role < Role.WRITER:
            spellings = aliases.lowered(await aliases.subject_aliases(org, subject))
            role = rank_role(max(ranks.get(s, 0) for s in spellings))
        held[subject] = role
    return held


async def namespace_grants(org: str, namespace: str) -> list[tuple[str, str]]:
    """(subject, role) of every live grant made on (org, namespace) itself, sorted, read as
    `direct_roles` reads them, so a grant made a moment ago through another replica
    counts. As for `direct_roles`, who reads through a group's members, a collection's
    lineage or a token's claims is not in it. A decision statement: the hash that confirms
    a widening is taken over it."""
    with own_write_reads(), decision_reads():
        rows = await grants_repo.active_on(org, namespace)
    return sorted((str(r["subject"]), str(r["role"])) for r in rows)
