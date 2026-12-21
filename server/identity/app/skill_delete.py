"""`skill.delete`: an administrator deletes one revision of a namespace's skill, or the
whole skill.

A delete is an act recorded before anything is removed. Under the claim every write of
the namespace's skills holds (`skill_save.lease_name`), in this order:

1. The rows of the name are folded. A call that names nothing to void writes nothing.
2. The audit row is written and waited for. A delete without its record does not
   happen: when the row cannot be written the op refuses and nothing has changed.
3. One insert writes the `delete` row, and above it an `archive` row when the call
   stops the skill being served, or deletes the whole of an archived skill. From here
   every read, on every build, treats the revision as void: never served, never the
   open draft, never answered. An older `publish` row never takes the place of a
   deleted one, because the `archive` row decides.
4. One mutation removes the rows the act names, not waited for.

A repeat of the call finds the `delete` row, writes no second audit row and runs step 4
alone: it starts the mutation when rows are left and none is running, and answers
whether the rows are gone. For the whole skill it does the same for each revision
deleted by number (`skill_delete.removals`).

The audit row records names, numbers and hashes (`_audit_subject`): the audit log
outlives the delete, so no text and no note reach it.
"""

from __future__ import annotations

from typing import Any

from server.core import governance_journal, leases
from server.core.ch import own_write_reads
from server.core.datetimes import naive_utc_now_seconds
from server.core.errors import BackendUnavailableError, OverloadedError
from server.identity.api.models_skills import SkillDeleteInput, SkillDeleteOutput
from server.identity.app.skill_save import lease_name
from server.identity.domain import skill_delete
from server.identity.domain.skill_state import ARCHIVE, DELETE, fold
from server.identity.store import skills as repo
from server.memory.app.provenance import writer_actor
from server.observability import audit
from server.settings import settings


def _audit_subject(input: SkillDeleteInput, plan: skill_delete.Planned) -> dict[str, Any]:
    """What the delete's audit row records, never text or a note: the skill, the
    revision asked (0 for the whole skill), how many revisions the call voids, and the
    published revision and its hash when the call removes it."""
    subject: dict[str, Any] = {
        "name": input.name,
        "revision": input.revision,
        "deleted_revisions": plan.voided,
    }
    if plan.unserved is not None:
        subject |= {
            "published_revision": plan.unserved.revision,
            "published_content_sha256": plan.unserved.content_sha256,
        }
    return subject


def _rows(input: SkillDeleteInput, plan: skill_delete.Planned) -> list[dict[str, Any]]:
    """The `delete` row, and above it the `archive` row the plan names. Neither holds
    text."""
    act = {
        "org": input.org,
        "namespace": input.namespace,
        "name": input.name,
        # A skill belongs to its namespace: no row is filed under an agent, a user or
        # a session.
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": writer_actor(),
        "source_class": "asserted",
        "build_commit": settings.build_commit,
        "at": naive_utc_now_seconds(),
    }
    rows = [
        {
            **act,
            "seq": plan.seq,
            "act": DELETE,
            "revision": plan.revision,
            "content_sha256": plan.content_sha256,
        }
    ]
    if plan.archive is not None:
        revision, content_sha256 = plan.archive
        rows.append(
            {
                **act,
                "seq": plan.seq + 1,
                "act": ARCHIVE,
                "revision": revision,
                "content_sha256": content_sha256,
            }
        )
    return rows


async def _record(input: SkillDeleteInput, plan: skill_delete.Planned) -> None:
    """The audit row, then the acts. The audit row is first and waited for, so no skill
    row changes without its record."""
    try:
        await audit.emit_strict(
            "skill.delete",
            org=input.org,
            namespace=input.namespace,
            actor=writer_actor() or "-",
            subject=_audit_subject(input, plan),
        )
    except Exception as e:  # a delete must not land without its record
        raise BackendUnavailableError(
            "the delete could not be recorded; nothing was deleted, retry",
            operation="skill.delete",
        ) from e
    await repo.insert_rows(_rows(input, plan))


async def handle_skill_delete(input: SkillDeleteInput) -> SkillDeleteOutput:
    scope = (input.org, input.namespace, input.name)
    async with leases.holding(
        lease_name(input.org, input.namespace), ttl_s=60, wait_s=5.0, settle_writes=True
    ) as held:
        if not held:
            raise OverloadedError("another skill of this namespace is being written; retry shortly")
        with own_write_reads():
            rows = await repo.skill_acts(*scope)
        plan = skill_delete.planned(fold(rows), input.revision)
        below = plan.seq if plan is not None else skill_delete.recorded_seq(rows, input.revision)
        removals = skill_delete.removals(rows, input.revision, below)
        if plan is not None or removals:
            async with governance_journal.removal(
                "skill.delete",
                org=input.org,
                namespace=input.namespace,
                body={"skill": input.name, "revision": input.revision},
                actor=writer_actor(),
            ):
                if plan is not None:
                    await _record(input, plan)
                for revision, seq in removals:
                    # One mutation per removal: a repeat that finds it running starts no second.
                    if not await repo.removal_unfinished(*scope, seq, revision=revision):
                        await repo.remove_below(
                            *scope, seq, revision=revision, acts=skill_delete.REVISION_ACTS
                        )
    return SkillDeleteOutput(
        deleted_revisions=plan.voided if plan is not None else 0,
        archived=plan is not None and plan.unserved is not None,
        text_removed=not removals,
    )
