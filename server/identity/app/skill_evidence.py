"""The runs and memories a skill revision names as what it was built from.

An entry is a kind, a namespace and an id: no text, title or author of the row it names
is read or copied. A save checks that its caller can read every entry
(`unreadable_positions`); a publish checks that every entry still exists (`available`),
with the server's own reach. A read that asks for a revision's evidence answers the
entries its caller may read (`shown`).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from contextlib import nullcontext
from uuid import UUID

from server.core.ch import sequential_reads
from server.identity.api.models_skills import SkillEvidence, SkillEvidenceEntry, SkillNote
from server.identity.domain.skill_decide import Entry
from server.memory.app import id_liveness
from server.operations.base import Role
from server.tasks.app import run as runs

RUN = "run"
MEMORY = "memory"
UNREADABLE = "evidence_unreadable"


def _entry(sent: SkillEvidence) -> Entry | None:
    """The entry as it is stored: a memory's id in its canonical lower-case form, so two
    spellings of one id are one entry. None for a memory id that is no UUID."""
    if sent.kind != MEMORY:
        return sent.kind, sent.namespace, sent.id
    try:
        return sent.kind, sent.namespace, str(UUID(sent.id))
    except ValueError:
        return None


def normalized(entries: Sequence[SkillEvidence]) -> list[Entry]:
    """The entries as `(kind, namespace, id)`, in the order given, each once. An id that
    cannot be a memory's is left out: `unreadable_positions` refuses its save."""
    return list(dict.fromkeys(entry for sent in entries if (entry := _entry(sent)) is not None))


def stored(entries: Sequence[Entry]) -> list[dict[str, str]]:
    """The entries as a row's `origin` holds them."""
    return [{"kind": kind, "namespace": namespace, "id": id} for kind, namespace, id in entries]


async def available(org: str, entries: Sequence[Entry], *, strong: bool) -> dict[Entry, bool]:
    """For each entry, whether its row exists.

    A run exists while the run ledger holds a row of it. A memory exists as
    `id_liveness.live_or_merged` says: live, superseded or expired, or merged by a
    consolidation into a summary that is. One run statement and the bounded reads of
    `live_or_merged`, however many entries. A failed read raises: no entry is answered
    from one. It authorizes nothing. `strong`: read with sequential consistency."""
    run_pairs = {(namespace, id) for kind, namespace, id in entries if kind == RUN}
    memory_pairs = sorted({(namespace, id) for kind, namespace, id in entries if kind == MEMORY})
    with sequential_reads() if strong else nullcontext():
        held = await runs.existing_run_ids(org, run_pairs) if run_pairs else set()
        live = (
            await id_liveness.live_or_merged(org, memory_pairs, strong=strong)
            if memory_pairs
            else {}
        )
    return {
        (kind, namespace, id): (namespace, id) in held if kind == RUN else live[(namespace, id)]
        for kind, namespace, id in entries
    }


async def shown(
    org: str, entries: Sequence[Entry], readable: Collection[str]
) -> list[SkillEvidenceEntry]:
    """The entries of a revision's stored list that are in the namespaces `readable`,
    each with its place in that list, counted from 1, and whether its row exists.

    `readable` is its caller's answer on who may read which namespace. Existence is
    read of the kept entries alone, with sequential consistency, as a publish reads it;
    a list that keeps none reads nothing. A failed read raises."""
    kept = [(at, entry) for at, entry in enumerate(entries, 1) if entry[1] in readable]
    if not kept:
        return []
    exists = await available(org, [entry for _, entry in kept], strong=True)
    return [
        SkillEvidenceEntry(
            position=at, kind=entry[0], namespace=entry[1], id=entry[2], available=exists[entry]
        )
        for at, entry in kept
    ]


async def unreadable_positions(org: str, entries: Sequence[SkillEvidence]) -> list[int]:
    """The positions, counted from 1 in the list as sent, of every entry that names no
    row the caller can read: its namespace is not the caller's to read, its id cannot be
    a memory's, or the row does not exist.

    The role is asked once for each distinct namespace, and existence only of entries in
    namespaces the caller reads, so an answer says nothing of a row the caller cannot
    read."""
    # Lazy: server.auth.authz imports the op modules.
    from server.auth import authz

    reads = {
        namespace: await authz.row_in_scope(org, namespace, Role.VIEWER)
        for namespace in dict.fromkeys(sent.namespace for sent in entries)
    }
    asked = [_entry(sent) if reads[sent.namespace] else None for sent in entries]
    exists = await available(org, [e for e in dict.fromkeys(asked) if e is not None], strong=True)
    return [n for n, entry in enumerate(asked, 1) if entry is None or not exists[entry]]


def unreadable_note(position: int) -> SkillNote:
    """The refusal of one entry. Every cause gives the same note: only the position
    differs."""
    return SkillNote(
        code=UNREADABLE,
        message=(
            f"evidence entry {position} names no row this token can read: it does not "
            "exist, or its namespace is not this token's to read"
        ),
    )
