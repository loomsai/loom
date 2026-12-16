"""Turns read back from a transcript's text, for a transcript stored with no turn map
(a writer that kept none, before the backfill reached it) or with a turnless `section`
map. Pure: no I/O."""

from __future__ import annotations

import re

from server.knowledge.domain.discussion import Turn, TurnMap

# A paragraph of a text whose paragraphs are separated by blank lines, as a span.
_SPAN = re.compile(r"[^\n](?:.|\n(?!\n))*")
# `<label>: <text>`, as `transcripts.transcript_markdown` writes a speaker's paragraph.
_PARAGRAPH = re.compile(r"^([^:<>]{1,80}):\s+(.*)$", re.S)


def paragraph_turn_map(text: str) -> TurnMap | None:
    """A `section` map with one turn per `<label>: <text>` paragraph, its char range the
    whole paragraph, with no participants or times; None when no paragraph has a label."""
    turns: list[Turn] = []
    for m in _SPAN.finditer(text):
        found = _PARAGRAPH.match(m.group())
        if found is None or not found.group(1).strip():
            continue
        turns.append(
            Turn(
                turn_id=len(turns) + 1,
                speaker=found.group(1),
                speaker_ref=-1,
                offset_start_ms=None,
                offset_end_ms=None,
                said_at=None,
                char_start=m.start(),
                char_end=m.end(),
                permalink="",
                asr_confidence=None,
            )
        )
    if not turns:
        return None
    return TurnMap(
        kind="meeting",
        item_type="meeting_transcript",
        item_time=None,
        time_precision="section",
        recording_start=None,
        recording_link="",
        topic="",
        participants=(),
        turns=tuple(turns),
        low_confidence=(),
        confidence_available=False,
    )


__all__ = ["paragraph_turn_map"]
