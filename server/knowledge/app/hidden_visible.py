"""A person's choice of the hidden passages every reader of a document is served.

`knowledge.update_metadata hidden_visible` names passage hashes (or `all_current`): those
passages are served, still labelled, and the chunks cut from them are searched. The
chunks are re-flagged by a copy of the revision (`chunks.copy_revision` with flags); the
row records the choice, who made it and when, and every detected passage the document
held then (`hidden_reviewed`), so a passage that arrives later reads as new.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from server.auth import machines
from server.core.ch import get_client
from server.core.errors import OverloadedError, ValidationError
from server.knowledge.app import document_rules
from server.knowledge.domain import hidden_text, mark_notes
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store.documents import DocumentRow

_PASSAGE = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class VisibleEdit:
    # hidden_visible, hidden_visible_by, hidden_visible_at, hidden_reviewed; {} when the
    # list and the reviewed set stay as stored
    fields: dict[str, Any]
    flags: chunks_repo.ChunkFlags | None  # the revision's chunk flags when any changes
    visible: tuple[str, ...]


async def require_person_on_fleet() -> None:
    """403 `person_only` unless a person sets `hidden_visible` over HTTP, then 503
    `rollout_incomplete` until every live replica runs the migration that stores it."""
    document_rules.require_person("hidden_visible")
    await require_fleet()


async def require_fleet() -> None:
    """503 `rollout_incomplete` until every live replica runs `HIDDEN_VISIBLE_MIGRATION`:
    an older replica drops a person's choice and publishes a recheck as a new revision."""
    if not await machines.fleet_at(get_client(), hidden_text.HIDDEN_VISIBLE_MIGRATION):
        raise OverloadedError(
            mark_notes.refusal_text("rollout_incomplete"),
            retry_after_s=30,
            reason="rollout_incomplete",
        )


def _chosen(asked: list[str], detected: set[str]) -> set[str]:
    """The passages `asked` names, each one of `detected`: 422 `hidden_visible_too_many`
    past `VISIBLE_MAX` entries, else `hidden_passage_unknown` naming the first that is not."""
    if len(asked) > hidden_text.VISIBLE_MAX:
        raise ValidationError(
            mark_notes.refusal_text("hidden_visible_too_many", limit=hidden_text.VISIBLE_MAX),
            reason="hidden_visible_too_many",
            limit=hidden_text.VISIBLE_MAX,
        )
    for i, h in enumerate(asked):
        if not _PASSAGE.fullmatch(h) or h not in detected:
            raise ValidationError(
                mark_notes.refusal_text("hidden_passage_unknown", index=i),
                reason="hidden_passage_unknown",
                index=i,
            )
    return set(asked)


def plan_visible(
    head: DocumentRow,
    asked: list[str] | Literal["all_current"],
    chunks: Sequence[chunks_repo.RevisionChunk],
    *,
    by: str,
    at: datetime,
) -> VisibleEdit:
    """The edit `asked` makes of `head`, whose served chunks, read with their text, are
    `chunks`: each entry a detected passage `head` holds now (422 `hidden_passage_unknown`
    naming the first that is not), `all_current` every one. Spans that do not verify hold
    no passage. A chunk is served only once every passage it may hold is shown
    (`hidden_text.reflagged`). Pure."""
    spans = hidden_text.row_spans(head)
    detected = {s.passage_sha256 for s in spans if s.reason in hidden_text.DETECTED}
    chosen = detected if asked == "all_current" else _chosen(asked, detected)
    visible = tuple(sorted(chosen))
    reviewed = sorted(detected)
    stored = [(c.content, hidden_text.ChunkMark(c.reason, c.passage, c.hidden)) for c in chunks]
    marks = hidden_text.reflagged(head.content, spans, stored, visible)
    changed = any(m.hidden != c.hidden for m, c in zip(marks, chunks, strict=True))
    flags = (
        chunks_repo.ChunkFlags(
            idx=tuple(c.chunk_idx for c in chunks),
            reason=tuple(m.reason for m in marks),
            passage=tuple(m.passage for m in marks),
            hidden=tuple(m.hidden for m in marks),
        )
        if changed
        else None
    )
    if list(visible) == list(head.hidden_visible) and reviewed == list(head.hidden_reviewed):
        return VisibleEdit({}, flags, visible)
    fields = {
        "hidden_visible": list(visible),
        "hidden_visible_by": by,
        "hidden_visible_at": at,
        "hidden_reviewed": reviewed,
    }
    return VisibleEdit(fields, flags, visible)
