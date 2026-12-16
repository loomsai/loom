"""`skill.check` with `from_memories`: a draft's `SKILL.md` built from named memories.

Each memory is named by a namespace and a key and read as its caller reads it: the
caller needs the viewer role on that namespace (`authz.row_in_scope`), and the row is
the one `memory.bulk_get` answers under the wildcard agent inside the request's read
scope (`rows_by_keys`), one read a namespace. A memory that does not exist and one the
caller cannot read give the same note, so an answer says nothing of a row its caller
cannot read. A memory past its expiry gives that note too: `memory.get` reads it as
gone. A row labelled `high` and a row filed under a user fill no draft
(`skill_from_memories.refusal`). One refused memory builds no draft. A token narrowed
to one user or session is refused before the handler, as for every `skill.check`.

The render writes nothing to a skill or a memory. The memories an answered draft
copies are recorded in the exposure ledger under their own namespaces (`note_served`),
as a read that serves them is. No read receipt is noted: composing a draft is not a
session using the memory.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, NamedTuple

from server.core.datetimes import naive_utc_now
from server.identity.api.models_skills import SkillDraftEvidence, SkillMemoryRef, SkillNote
from server.identity.domain import skill_from_memories as template
from server.memory.app.exposure_ledger import record_exposure
from server.operations.base import Role


class Built(NamedTuple):
    """What the named memories give: the text and its evidence, or the refusals."""

    text: str
    evidence: list[SkillDraftEvidence]
    refusals: list[SkillNote]


async def _rows(org: str, refs: Sequence[SkillMemoryRef]) -> dict[tuple[str, str], Any]:
    """The row of each named memory the caller reads, by namespace and key. The role is
    asked once for each namespace and a namespace the caller cannot read is not read."""
    # Lazy: server.auth.authz imports the op modules, and the memory handlers import
    # server.auth.context, which imports authz.
    from server.auth import authz
    from server.memory.app.handlers import rows_by_keys

    keys: dict[str, list[str]] = {}
    for ref in refs:
        keys.setdefault(ref.namespace, []).append(ref.key)
    found: dict[tuple[str, str], Any] = {}
    for namespace, wanted in keys.items():
        if not await authz.row_in_scope(org, namespace, Role.VIEWER):
            continue
        for row in await rows_by_keys(org, namespace, wanted):
            found[(namespace, str(row.memory_key))] = row
    return found


def _refusal(row: Any | None) -> str:
    # A row past `expires_at` reads as gone, as `memory.get` reads it.
    if row is None or (row.expires_at and row.expires_at.replace(tzinfo=None) <= naive_utc_now()):
        return template.NOT_FOUND
    return template.refusal(sensitivity=str(row.sensitivity or ""), user_id=str(row.user_id or ""))


async def build(org: str, refs: Sequence[SkillMemoryRef], *, name: str, description: str) -> Built:
    """The `SKILL.md` built from `refs` in the order given, with one evidence entry a
    memory; or every refusal, and no text, when a memory cannot be used."""
    rows = await _rows(org, refs)
    refused = [
        SkillNote(code=code, message=template.message(code, ref.namespace, ref.key))
        for ref in refs
        if (code := _refusal(rows.get((ref.namespace, ref.key))))
    ]
    if refused:
        return Built("", [], refused)
    used = [(ref, rows[(ref.namespace, ref.key)]) for ref in refs]
    text = template.render(name, description, [(ref.key, row.value) for ref, row in used])
    evidence = [
        SkillDraftEvidence(namespace=ref.namespace, id=str(row.memory_id)) for ref, row in used
    ]
    return Built(text, evidence, [])


def note_served(org: str, refs: Sequence[SkillMemoryRef]) -> None:
    """Record that an answer carried the values of `refs`: one exposure row a
    namespace, under the op that served them."""
    for namespace in dict.fromkeys(ref.namespace for ref in refs):
        record_exposure(
            operation="skill.check",
            org=org,
            namespace=namespace,
            keys=[ref.key for ref in refs if ref.namespace == namespace],
        )
