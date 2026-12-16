"""`skill.fork`: the published revision of another namespace's skill becomes the next
draft revision of this namespace's skill of the same name.

A fork is a save whose files the server read. The caller needs VIEWER on the namespace
that holds the original and WRITER on the namespace the fork is saved to. The original
is the revision served when the call reads it: an open draft is never copied. The
files read are hashed again and must give the served hash, so the copy holds the
original's bytes or nothing is written. The write is `skill_save.save_files`: the
target namespace's rules, its claim and its row builder, with `source_class`
`imported` and an `origin` of `{"forked_from": {namespace, name, revision,
content_sha256}}`. Nothing else of the original is copied: not its declared source, its
authors, its notes, its history or its usage.

Every original that cannot be forked answers one 404 in the same words, so a caller
learns no name, state or namespace it cannot read.

The audit row (`fork_audit_subject`) names the fork and never the original: the
target's audit log is read by people who may not read the original's namespace.
"""

from __future__ import annotations

import asyncio
from typing import Any

from server.core.ch import sequential_reads
from server.core.errors import LoomServerError, NotFoundError, ValidationError
from server.identity.api.models_skills import (
    SkillFile,
    SkillForkedFrom,
    SkillForkInput,
    SkillForkOutput,
)
from server.identity.app.skill_save import refuse_label, refuse_user_bound, save_files
from server.identity.app.skills import notes
from server.identity.domain.skill_drafts import NOTE_CHARS_MAX
from server.identity.domain.skill_format import (
    SKILL_FILE,
    content_sha256,
    original_namespace_findings,
)
from server.identity.domain.skill_state import (
    FORKED_FROM,
    IMPORTED,
    PUBLISHED,
    SkillState,
    fold,
    lineage_of,
)
from server.identity.store import skills as repo
from server.operations.base import Role

# What a second fork compares with the lineage the target holds: the original's
# revision number may differ while its bytes do not.
_SAME_ORIGINAL = ("namespace", "name", "content_sha256")


def _missing(input: SkillForkInput) -> NotFoundError:
    """The one answer of every original that cannot be forked. It echoes the request
    and says nothing of what the server holds."""
    return NotFoundError(
        f"No published skill {input.name} in {input.from_namespace} that this token reads. "
        "It may not exist, may have no published revision, may be in a namespace this "
        "token cannot read, or may be a built-in skill, which is not forked."
    )


async def _original(input: SkillForkInput) -> tuple[SkillForkedFrom, list[tuple[str, str]]]:
    """The original's served revision and its files, `SKILL.md` first. Sequential: an
    archive or a newer publish another replica wrote decides what is served."""
    with sequential_reads():
        rows = await repo.skill_acts(input.org, input.from_namespace, input.name)
        state = fold(rows)
        saved = state.revisions.get(state.served.revision) if state.served else None
        if saved is None or saved.state != PUBLISHED:
            raise _missing(input)
        # By the `save` row's place, number and hash: the text copied is the text the
        # fold named, whatever is saved or published meanwhile.
        body = await repo.body(
            input.org,
            input.from_namespace,
            input.name,
            int(saved.row["seq"]),
            saved.revision,
            saved.content_sha256,
        )
    if body is None:
        raise _missing(input)
    files = [(SKILL_FILE, str(body["content"])), *sorted(body["files"].items())]
    if content_sha256(files) != saved.content_sha256:
        # Stored rows are never rewritten, so a retry reads the same bytes: damage, not
        # a conflict.
        raise LoomServerError(
            "the stored files of the published revision do not give its recorded hash; "
            "nothing was written"
        )
    original = SkillForkedFrom(
        namespace=input.from_namespace,
        name=input.name,
        revision=saved.revision,
        content_sha256=saved.content_sha256,
    )
    return original, files


async def handle_skill_fork(input: SkillForkInput) -> SkillForkOutput:
    # Lazy: server.auth pulls in authz, which imports the op modules.
    from server.auth.authz import row_in_scope
    from server.auth.context import current_auth

    refuse_user_bound(current_auth())
    if input.from_namespace == input.namespace:
        raise ValidationError(
            "`from_namespace` is the namespace the fork is saved to; a fork copies a skill "
            "of another namespace"
        )
    refuse_label("note", input.note, NOTE_CHARS_MAX)
    # The transport checked WRITER on `namespace`; the original's namespace is checked
    # here, and a caller who may not read it is answered as for a missing skill.
    if not await row_in_scope(input.org, input.from_namespace, Role.VIEWER):
        raise _missing(input)
    original, files = await _original(input)
    recorded = original.model_dump()

    def unchanged(state: SkillState) -> bool:
        """The target's latest revision already records this original: nothing to
        write. Equal bytes saved by hand record none, so a fork over them writes."""
        lineage = lineage_of(state, state.latest_revision)
        return lineage is not None and all(lineage.get(k) == recorded[k] for k in _SAME_ORIGINAL)

    # Off the event loop, as the package check is: it reads every line of the files.
    named = await asyncio.to_thread(original_namespace_findings, files, input.from_namespace)
    saved = await save_files(
        input.org,
        input.namespace,
        [SkillFile(path=path, text=text) for path, text in files],
        expected_revision=input.expected_revision,
        note=input.note,
        origin={FORKED_FROM: recorded},
        # Set here, never by the body: the caller did not write the text.
        source_class=IMPORTED,
        unchanged=unchanged,
    )
    answer = saved.model_dump()
    answer["findings"] = [*saved.findings, *notes(named)]
    return SkillForkOutput(**answer, forked_from=original)


def fork_audit_subject(input: SkillForkInput, response: dict[str, Any]) -> dict[str, Any]:
    """What a fork's audit row records: the fork's namespace, name, revision and hash,
    whether the call stored it, and that it is a fork. Never the original's namespace
    or its revision."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "name": input.name,
        "revision": int(response["revision"]),
        "content_sha256": str(response["content_sha256"]),
        "written": bool(response["written"]),
        "conflict": bool(response["conflict"]),
        "forked": True,
    }
