"""A meeting's or chat's text as a speaker erasure reads and writes it: turns read back
from a transcript stored with no turn map (or a turnless `section` map), and the text,
map and title with one person's turns removed (docs/architecture/speaker-erasure.md), or
with their turns relabelled for an attribution opt-out. Pure: no I/O."""

from __future__ import annotations

import bisect
import dataclasses
import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime

from server.knowledge.domain.discussion import Participant, Turn, TurnMap, normalize_name
from server.knowledge.domain.transcripts import (
    HEADING_WORDS,
    OPTED_OUT_LABEL,
    is_drive_transcript_markdown,
)

PLACEHOLDER = "[A turn was removed]"  # names no one
NEUTRAL_TITLE = "Meeting · {:%Y-%m-%d %H:%M} UTC"
# The writer of a rewritten document whose writer is no source (an upload).
SPEAKER_ERASURE_ACTOR = "process:erasure"
# `transcripts.layout_transcript`'s section heading.
_HEADING = re.compile(r"^# (\d+:\d{2})–(\d+:\d{2}): ?(.*)$")
_DRIVE_TITLE = re.compile(r"## \*\*([^*\r\n]+)\*\*")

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


@dataclass(frozen=True, slots=True)
class Rewrite:
    text: str
    turn_map: TurnMap
    title: str
    turns_removed: int
    participants_removed: int
    retitled: bool


# (start, end, replacement) over the original text; disjoint.
_Edit = tuple[int, int, str]


def _paragraphs(text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _SPAN.finditer(text)]


def _widened(text: str, turns: Sequence[Turn], i: int) -> tuple[int, int]:
    """Turn `i`'s paragraph: its range widened to the blank lines around it (or the
    text's ends), never past a neighbouring turn."""
    turn = turns[i]
    start = text.rfind("\n\n", 0, turn.char_start)
    start = 0 if start < 0 else start + 2
    end = text.find("\n\n", turn.char_end)
    end = len(text) if end < 0 else end
    if i > 0:
        start = max(start, turns[i - 1].char_end)
    if i + 1 < len(turns):
        end = min(end, turns[i + 1].char_start)
    return min(start, turn.char_start), max(end, turn.char_end)


def _first_words(text: str, turn: Turn) -> str:
    body = text[turn.char_start : turn.char_end]
    head = f"{turn.speaker}: "
    body = body[len(head) :] if turn.speaker and body.startswith(head) else body
    return " ".join(body.split()[:HEADING_WORDS])


def _heading_edits(
    text: str,
    turns: Sequence[Turn],
    removed: Collection[int],
    paras: Sequence[tuple[int, int]],
    placeholder: str,
) -> list[_Edit]:
    """Each section heading over a removed turn, rebuilt from its first kept turn's
    first words, or the placeholder when the section keeps none (no edit with no
    placeholder: `_bare_headings` cuts that heading)."""
    headings = [(a, b, m) for a, b in paras if (m := _HEADING.match(text[a:b]))]
    edits: list[_Edit] = []
    for n, (a, b, m) in enumerate(headings):
        until = headings[n + 1][0] if n + 1 < len(headings) else len(text)
        inside = [t for t in turns if a < t.char_start < until]
        if not any(t.turn_id in removed for t in inside):
            continue
        kept = next((t for t in inside if t.turn_id not in removed), None)
        if kept is None and not placeholder:
            continue
        words = _first_words(text, kept) if kept is not None else placeholder
        edits.append((a, b, f"# {m.group(1)}–{m.group(2)}: {words}"))
    return edits


def _bare_headings(
    turn_map: TurnMap, removed: Collection[int], paras: Sequence[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Each paragraph outside every turn (a section or day heading) whose section, up to
    the next such paragraph, holds turns and keeps none of them."""
    out: list[tuple[int, int]] = []
    heading: tuple[int, int] | None = None
    turned = kept = False
    for a, b in paras:
        inside = turn_map.overlapping(a, b)
        if inside:
            turned = True
            kept = kept or any(t.turn_id not in removed for t in inside)
            continue
        if heading is not None and turned and not kept:
            out.append(heading)
        heading, turned, kept = (a, b), False, False
    if heading is not None and turned and not kept:
        out.append(heading)
    return out


def _cut_edits(text: str, spans: Sequence[tuple[int, int]]) -> list[_Edit]:
    """`spans` cut out: each run of them (apart by blank space only) goes with the blank
    space after it, or before it at the end of the text, so no empty paragraph is left."""
    runs: list[list[int]] = []
    for start, end in sorted(spans):
        if runs and not text[runs[-1][1] : start].strip():
            runs[-1][1] = max(runs[-1][1], end)
        else:
            runs.append([start, end])
    edits: list[_Edit] = []
    for start, end in runs:
        after = len(text) - len(text[end:].lstrip())
        if after < len(text):
            edits.append((start, after, ""))
        else:
            edits.append((len(text[:start].rstrip()), len(text), ""))
    return edits


def _drive_edits(
    text: str,
    paras: Sequence[tuple[int, int]],
    gone: Collection[str],
    title: str | None,
    empty: str = PLACEHOLDER,
) -> list[_Edit]:
    """A Meet export's Attendees without the removed names (`empty` when none is left),
    and its title paragraph with the new title."""
    edits: list[_Edit] = []
    if title is not None and _DRIVE_TITLE.fullmatch(text[paras[0][0] : paras[0][1]]):
        edits.append((paras[0][0], paras[0][1], f"## **{title}**"))
    a, b = paras[2]
    names = [n.strip() for n in text[a:b].split(",")]
    kept = [n for n in names if n and normalize_name(n) not in gone]
    if len(kept) != len([n for n in names if n]):
        edits.append((a, b, ", ".join(kept) or empty))
    return edits


def _apply(text: str, edits: Sequence[_Edit]) -> tuple[str, Callable[[int], int | None]]:
    """The text with `edits` applied, and where an original position lands in it (None
    for one inside an edited range)."""
    ordered = sorted(edits)
    out: list[str] = []
    pos = 0
    for start, end, repl in ordered:
        out += [text[pos:start], repl]
        pos = end
    out.append(text[pos:])
    starts = [e[0] for e in ordered]
    deltas: list[int] = []
    total = 0
    for start, end, repl in ordered:
        total += len(repl) - (end - start)
        deltas.append(total)

    def moved(at: int) -> int | None:
        i = bisect.bisect_right(starts, at) - 1
        if i >= 0 and ordered[i][0] < at < ordered[i][1]:
            return None
        if i >= 0 and at == ordered[i][0]:
            return at + (deltas[i - 1] if i > 0 else 0)
        return at + (deltas[i] if i >= 0 else 0)

    return "".join(out), moved


def _remapped(
    turn_map: TurnMap,
    removed: Collection[int],
    gone: Collection[int],
    moved: Callable[[int], int | None],
    spans: dict[int, int],
    topic: str,
    placeholder: str,
) -> TurnMap:
    index = {
        old: new
        for new, old in enumerate(i for i in range(len(turn_map.participants)) if i not in gone)
    }
    turns: list[Turn] = []
    for t in turn_map.turns:
        if t.turn_id in removed:
            if not placeholder:
                continue
            start = spans[t.turn_id]
            turns.append(
                dataclasses.replace(
                    t,
                    speaker="",
                    speaker_ref=-1,
                    permalink="",
                    char_start=start,
                    char_end=start + len(placeholder),
                )
            )
            continue
        at, to = moved(t.char_start), moved(t.char_end)
        turns.append(
            dataclasses.replace(
                t,
                speaker_ref=index.get(t.speaker_ref, -1),
                char_start=t.char_start if at is None else at,
                char_end=t.char_end if to is None else to,
            )
        )
    low = []
    for a, b, score, offset in turn_map.low_confidence:
        na, nb = moved(a), moved(b)
        if na is not None and nb is not None and nb - na == b - a:
            low.append((na, nb, score, offset))
    people: tuple[Participant, ...] = tuple(
        p for i, p in enumerate(turn_map.participants) if i not in gone
    )
    return dataclasses.replace(
        turn_map, participants=people, turns=tuple(turns), low_confidence=tuple(low), topic=topic
    )


def remove_turns(
    text: str,
    turn_map: TurnMap,
    title: str,
    *,
    turn_ids: Collection[int],
    participants: Collection[int],
    retitle_at: datetime | None,
    placeholder: str = PLACEHOLDER,
) -> Rewrite:
    """The text, map and title with the turns `turn_ids` and the participants
    `participants` (indexes) removed: each removed turn's paragraph reads `placeholder`,
    a section heading over one is rebuilt from the section's first kept turn, a Meet
    export's Attendees lose the removed names, and with `retitle_at` the title reads
    NEUTRAL_TITLE and the topic is cleared. An empty `placeholder` cuts each removed
    turn, and each heading whose section keeps no turn, with its blank line, and leaves
    the removed turns out of the map; the kept turns keep their ids. Idempotent on its
    own output."""
    removed = {t.turn_id for t in turn_map.turns if t.turn_id in set(turn_ids)}
    gone = {i for i in participants if 0 <= i < len(turn_map.participants)}
    new_title = NEUTRAL_TITLE.format(retitle_at) if retitle_at is not None else title
    turns = turn_map.turns
    paras = _paragraphs(text)
    edits: list[_Edit] = []
    cuts: list[_Edit] = []
    if placeholder:
        for i, t in enumerate(turns):
            if t.turn_id in removed:
                start, end = _widened(text, turns, i)
                edits.append((start, end, placeholder))
    elif removed:
        spans = [(t.char_start, t.char_end) for t in turns if t.turn_id in removed]
        cuts = _cut_edits(text, spans + _bare_headings(turn_map, removed, paras))
        edits += cuts
    edits += _heading_edits(text, turns, removed, paras, placeholder)
    if is_drive_transcript_markdown(text):
        names = {normalize_name(turn_map.participants[i].name) for i in gone}
        drive = _drive_edits(text, paras, names, new_title if retitle_at is not None else None)
        # a paragraph cut whole takes no edit of its own
        edits += [e for e in drive if not any(a < e[1] and e[0] < b for a, b, _ in cuts)]
    new_text, moved = _apply(text, edits)
    marks = {}
    for i, t in enumerate(turns):
        if t.turn_id in removed and placeholder:
            at = moved(_widened(text, turns, i)[0])
            marks[t.turn_id] = 0 if at is None else at
    topic = "" if retitle_at is not None else turn_map.topic
    return Rewrite(
        text=new_text,
        turn_map=_remapped(turn_map, removed, gone, moved, marks, topic, placeholder),
        title=new_title,
        turns_removed=sum(1 for t in turns if t.turn_id in removed and t.speaker),
        participants_removed=len(gone),
        retitled=retitle_at is not None,
    )


def relabel_turns(
    text: str,
    turn_map: TurnMap,
    title: str,
    *,
    turn_ids: Collection[int],
    participants: Collection[int],
    label: str = OPTED_OUT_LABEL,
) -> Rewrite:
    """The text and map with the turns `turn_ids` read as `label` and the participants
    `participants` (indexes) removed: each such turn's leading `<speaker>: ` reads
    `<label>: `, its speaker is `label` and it is tied to no participant; the other
    turns keep their participants by their new indexes, and a Meet export's Attendees
    lose the removed names. The title, the topic and every turn's words are unchanged.
    `turns_removed` counts the turns relabelled. Idempotent on its own output."""
    wanted = set(turn_ids)
    relabelled = {t.turn_id for t in turn_map.turns if t.turn_id in wanted}
    gone = {i for i in participants if 0 <= i < len(turn_map.participants)}
    edits: list[_Edit] = []
    for t in turn_map.turns:
        head = f"{t.speaker}: "
        if t.turn_id in relabelled and t.speaker and t.speaker != label:
            if text.startswith(head, t.char_start):
                edits.append((t.char_start, t.char_start + len(t.speaker), label))
    if gone and is_drive_transcript_markdown(text):
        names = {normalize_name(turn_map.participants[i].name) for i in gone}
        edits += _drive_edits(text, _paragraphs(text), names, None, label)
    new_text, moved = _apply(text, edits)
    remapped = _remapped(turn_map, (), gone, moved, {}, turn_map.topic, "")
    turns = tuple(
        dataclasses.replace(t, speaker=label, speaker_ref=-1) if t.turn_id in relabelled else t
        for t in remapped.turns
    )
    return Rewrite(
        text=new_text,
        turn_map=dataclasses.replace(remapped, turns=turns),
        title=title,
        turns_removed=sum(
            1 for t in turn_map.turns if t.turn_id in relabelled and t.speaker != label
        ),
        participants_removed=len(gone),
        retitled=False,
    )


def neutral_title_time(turn_map: TurnMap, fallback: datetime) -> datetime:
    """The time a neutral title shows: the recording's start, else the item's time,
    else `fallback`."""
    return turn_map.recording_start or turn_map.item_time or fallback


__all__ = [
    "NEUTRAL_TITLE",
    "PLACEHOLDER",
    "SPEAKER_ERASURE_ACTOR",
    "Rewrite",
    "neutral_title_time",
    "paragraph_turn_map",
    "relabel_turns",
    "remove_turns",
]
