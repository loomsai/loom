"""Markdown from a meeting recording's transcript. Pure: no I/O.

A transcript is a list of timed entries (who spoke, from when to when, what they
said). It becomes one `# mm:ss–mm:ss: <first words>` section per stretch of about
five minutes, so the chunker cuts at the minute and a citation of a chunk names
when it was said. Inside a section, one paragraph per speaker turn:
`<speaker>: <text>`. Speaker names are text of the transcript like any other.

The same layout records where each turn sits in that text (`layout_transcript`), so a
turn map (`discussion.TurnMap`) sits beside the text without changing a character of
it. A recognized Meet export keeps its text as exported and gets a map from its time
markers (`drive_export_turn_map`).

A meeting stopped and started has one transcript file per recording, each playing from
0:00 (`merge_transcript_files`). Its cues are laid out on the first file's timeline,
which orders them and heads the sections, while each turn keeps its offsets in its own
file and a speaker run ends where the file changes.
"""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import cast

from server.knowledge.domain.discussion import Participant, Turn, TurnMap, normalize_name

# Seconds of a meeting one section covers before the next one starts.
SECTION_SECONDS = 300  # not a setting: a property of the conversion, the same for every source
# Words of a section's first line its heading repeats.
HEADING_WORDS = 8  # not a setting: a property of the conversion
# The speaker label of a person on a namespace's attribution opt-out list: never tied to a
# participant (`speaker_ref`), so a real participant of that name is not taken for them.
OPTED_OUT_LABEL = "Participant"

# A cue's timing line: `[hh:]mm:ss.ttt --> [hh:]mm:ss.ttt`, then cue settings.
_TIME = r"(?:\d+:)?\d{1,2}:\d{2}[.,]\d{1,3}"
_CUE_TIME = re.compile(rf"^({_TIME})\s+-->\s+({_TIME})")
# A cue line that names its speaker: `Name: text`.
_SPEAKER = re.compile(r"^([^:<>]{1,80}):\s+(.*)$")
# A WebVTT voice span names its speaker: `<v Name>text`. A class holds no blank,
# so a run of tabs is not split between the class and the blanks after it.
_VOICE = re.compile(r"^<v(?:\.[^\s>]*)?\s+([^>]{1,80})>(.*)$")
_TAG = re.compile(r"<[^>]*>")
# A line that would read as Markdown structure (a heading, a quote, a table, a fence,
# a Setext underline, an HTML block) and cut a section where the speaker did not.
_STRUCTURE = re.compile(r"^\s*[#>|=~`<-]")


_DRIVE_TITLE = re.compile(r"## \*\*([^*\r\n]+)\*\*")
_DRIVE_CLOCK = r"([0-9]{2}:[0-5][0-9]:[0-5][0-9])"
_DRIVE_MARKER = re.compile(rf"### {_DRIVE_CLOCK}")
_DRIVE_END = re.compile(rf"### Meeting ended after {_DRIVE_CLOCK} 👋")
_DRIVE_PREFIX = re.compile(r"^(?:\s|[*+][ \t]|[0-9]+[.)][ \t])")
_DRIVE_NOTICE = (
    "*This editable transcript was computer generated and might contain errors. "
    "People can also change the text after it was created.*"
)


@dataclass(frozen=True)
class Entry:
    """One stretch of speech: seconds from the start of the recording."""

    start: float
    end: float
    speaker: str
    text: str


def _seconds(stamp: str) -> float:
    """`[hh:]mm:ss.ttt` as seconds."""
    parts = stamp.replace(",", ".").split(":")
    total = 0.0
    for part in parts:
        total = total * 60 + float(part)
    return total


def _opens_cue(lines: list[str], i: int) -> bool:
    """Whether line `i` starts the next cue: its timing line, or a numeric cue id
    right above one. A cue whose text runs into the next cue ends there."""
    if _CUE_TIME.match(lines[i].strip()):
        return True
    following = i + 1 < len(lines) and _CUE_TIME.match(lines[i + 1].strip())
    return bool(following) and lines[i].strip().isdigit()


def parse_vtt(text: str) -> list[Entry]:
    """The cues of a WebVTT file, in order. A cue's speaker is its `<v Name>` span,
    or a leading `Name: ` when most of the file's cues start that way (so a line
    like `Note: ...` in a file without speakers stays text). A cue whose timing
    cannot be read is skipped, and so is one with no text."""
    return vtt_entries(text)[0]


def vtt_entries(text: str) -> tuple[list[Entry], int]:
    """`parse_vtt`'s entries, and how many cues it dropped for having no text."""
    lines = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    cues: list[tuple[float, float, str, str]] = []
    blank = 0
    i = 0
    while i < len(lines):
        timing = _CUE_TIME.match(lines[i].strip())
        i += 1
        if timing is None:
            continue
        payload: list[str] = []
        while i < len(lines) and lines[i].strip() and not _opens_cue(lines, i):
            payload.append(lines[i].strip())
            i += 1
        speaker, body = "", " ".join(payload)
        voice = _VOICE.match(body)
        if voice is not None:
            speaker, body = " ".join(voice.group(1).split()), voice.group(2)
        # no tag closes after the last `>`: reading only up to it keeps a run of
        # unclosed `<` from being rescanned from each one
        cut = body.rfind(">") + 1
        body = " ".join(html.unescape(_TAG.sub("", body[:cut]) + body[cut:]).split())
        if body:
            cues.append((_seconds(timing.group(1)), _seconds(timing.group(2)), speaker, body))
        else:
            blank += 1
    unnamed = [c for c in cues if not c[2]]
    prefixed = sum(1 for c in unnamed if _SPEAKER.match(c[3]))
    use_prefix = prefixed * 2 > len(unnamed)
    entries: list[Entry] = []
    for start, end, speaker, body in cues:
        named = _SPEAKER.match(body) if use_prefix and not speaker else None
        if named is not None:
            speaker, body = named.group(1).strip(), named.group(2)
        entries.append(Entry(start, end, speaker, body))
    return entries, blank


def parse_time(stamp: str) -> datetime | None:
    """An RFC 3339 time as the stores report it, in UTC, or None. A time without an
    offset is read as UTC: the stores write `Z`."""
    try:
        t = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    return t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)


def clock(seconds: float) -> str:
    """`mm:ss` from the start; the minutes run past 59 in a long meeting."""
    whole = max(0, int(seconds))
    return f"{whole // 60:02d}:{whole % 60:02d}"


def _line(text: str) -> str:
    """`text` as a paragraph that never reads as Markdown structure."""
    return "\\" + text if _STRUCTURE.match(text) else text


@dataclass(frozen=True, slots=True)
class TranscriptLayout:
    """A transcript's Markdown and where each part of it sits in that text."""

    text: str
    # Per speaker run, in text order: (char_start, char_end, speaker, offset_start_ms,
    # offset_end_ms, the indexes of its entries in the input).
    runs: tuple[tuple[int, int, str, int, int, tuple[int, ...]], ...]
    # Per input entry, the span of its text; (-1, -1) for one dropped as blank.
    entry_spans: tuple[tuple[int, int], ...]


def _sections(entries: Sequence[Entry]) -> list[list[int]]:
    """The indexes of the entries that are not blank, by start, cut into sections of
    SECTION_SECONDS from each section's first start."""
    ordered = sorted(
        (i for i, e in enumerate(entries) if e.text.strip()), key=lambda i: entries[i].start
    )
    sections: list[list[int]] = []
    for i in ordered:
        if sections and entries[i].start - entries[sections[-1][0]].start < SECTION_SECONDS:
            sections[-1].append(i)
        else:
            sections.append([i])
    return sections


def _speaker_runs(
    entries: Sequence[Entry], section: list[int], files: Sequence[int] | None
) -> list[list[int]]:
    """The section's entries cut into runs of one speaker, a run also ending where the
    recording file changes."""
    runs: list[list[int]] = []
    for i in section:
        last = runs[-1][0] if runs else -1
        if (
            runs
            and entries[last].speaker == entries[i].speaker
            and (files is None or files[last] == files[i])
        ):
            runs[-1].append(i)
        else:
            runs.append([i])
    return runs


def layout_transcript(
    entries: Sequence[Entry], files: Sequence[int] | None = None
) -> TranscriptLayout:
    """The transcript's sections in time order, each a `# mm:ss–mm:ss: <first words>`
    heading then one paragraph per run of one speaker (`<speaker>: <texts>`), with the
    span of every run and entry in that text. `files`: each entry's 1-based recording
    file, where a run also ends; None for one file."""
    parts: list[str] = []
    pos = 0

    def put(s: str) -> int:
        nonlocal pos
        start = pos
        parts.append(s)
        pos += len(s)
        return start

    runs: list[tuple[int, int, str, int, int, tuple[int, ...]]] = []
    spans = [(-1, -1)] * len(entries)
    for n, section in enumerate(_sections(entries)):
        first = entries[section[0]]
        if n:
            put("\n\n")
        words = " ".join(first.text.split()[:HEADING_WORDS])
        put(f"# {clock(first.start)}–{clock(max(entries[i].end for i in section))}: {words}")
        for run in _speaker_runs(entries, section, files):
            speaker = entries[run[0]].speaker
            said = " ".join(entries[i].text for i in run)
            body = f"{speaker}: {said}" if speaker else said
            para = _line(body)
            put("\n\n")
            start = put(para)
            cursor = start + len(para) - len(body) + (len(speaker) + 2 if speaker else 0)
            for i in run:
                spans[i] = (cursor, cursor + len(entries[i].text))
                cursor += len(entries[i].text) + 1
            runs.append(
                (
                    start,
                    start + len(para),
                    speaker,
                    round(entries[run[0]].start * 1000),
                    round(max(entries[i].end for i in run) * 1000),
                    tuple(run),
                )
            )
    return TranscriptLayout("".join(parts), tuple(runs), tuple(spans))


def transcript_markdown(entries: list[Entry]) -> str:
    """The transcript's sections, in time order; '' when it has no entry."""
    return layout_transcript(entries).text


_OPTED_OUT_KEY = normalize_name(OPTED_OUT_LABEL)


def speaker_ref(speaker: str, participants: Sequence[Participant]) -> int:
    """The index of the one participant whose name is the speaker's, -1 for none or
    several: a name never decides between two people. The opt-out label ties no one."""
    key = normalize_name(speaker)
    if key == _OPTED_OUT_KEY:
        return -1
    found = [i for i, p in enumerate(participants) if key and normalize_name(p.name) == key]
    return found[0] if len(found) == 1 else -1


def _turns(
    layout: TranscriptLayout,
    *,
    recording_start: datetime | None,
    participants: Sequence[Participant],
    files: Sequence[int] | None = None,
    file_shifts_ms: Sequence[int] = (),
) -> tuple[Turn, ...]:
    """A turn per speaker run: the whole paragraph, its first entry's start and its
    latest end, counted from the start of the run's own recording file; said at the
    first file's start plus the run's start on that file's timeline, when known."""
    turns = []
    for n, (char_start, char_end, speaker, start_ms, end_ms, indexes) in enumerate(layout.runs, 1):
        file = files[indexes[0]] if files is not None else 1
        shift = file_shifts_ms[file - 1] if file_shifts_ms else 0
        turns.append(
            Turn(
                turn_id=n,
                speaker=speaker,
                speaker_ref=speaker_ref(speaker, participants),
                offset_start_ms=start_ms - shift,
                offset_end_ms=end_ms - shift,
                said_at=(
                    recording_start + timedelta(milliseconds=start_ms)
                    if recording_start is not None
                    else None
                ),
                char_start=char_start,
                char_end=char_end,
                permalink="",
                asr_confidence=None,
                recording_file=file,
            )
        )
    return tuple(turns)


def transcript_markdown_with_turns(entries: list[Entry]) -> tuple[str, list[Turn]]:
    """`transcript_markdown(entries)` and its turns, with offsets and no time of day."""
    layout = layout_transcript(entries)
    return layout.text, list(_turns(layout, recording_start=None, participants=()))


@dataclass(frozen=True, slots=True)
class MergedTranscript:
    """The cues of a meeting's transcript files on the first file's timeline."""

    recording_start: datetime | None  # the first file's
    entries: list[Entry]
    files: tuple[int, ...] | None  # each entry's 1-based file, by recording start; None: one
    shifts_ms: tuple[int, ...]  # per file, ms from the first file's start to its own


def merge_transcript_files(
    files: Sequence[tuple[datetime | None, list[Entry]]],
) -> MergedTranscript:
    """One file's cues as they are; several files', each with its recording start, ordered
    by start (ties in the given order), numbered from 1 in that order, and shifted onto
    the first file's timeline. ValueError for several files when one has no start."""
    if len(files) == 1:
        start, entries = files[0]
        return MergedTranscript(start, list(entries), None, ())
    if any(start is None for start, _ in files):
        raise ValueError("every file of a merged transcript needs its recording start")
    ordered = sorted(files, key=lambda f: cast(datetime, f[0]))
    first = cast(datetime, ordered[0][0])
    shifts = tuple(
        round((cast(datetime, start) - first).total_seconds() * 1000) for start, _ in ordered
    )
    merged: list[Entry] = []
    numbers: list[int] = []
    for n, ((_, entries), shift) in enumerate(zip(ordered, shifts, strict=True), 1):
        merged += [
            Entry(e.start + shift / 1000, e.end + shift / 1000, e.speaker, e.text) for e in entries
        ]
        numbers += [n] * len(entries)
    return MergedTranscript(first, merged, tuple(numbers), shifts)


def recording_turn_map(
    entries: list[Entry],
    *,
    recording_start: datetime | None,
    item_time: datetime | None,
    topic: str = "",
    participants: Sequence[Participant] = (),
    recording_link: str = "",
    files: Sequence[int] | None = None,
    file_shifts_ms: Sequence[int] = (),
) -> tuple[str, TurnMap]:
    """A recording's transcript (`transcript_markdown`) and its turn map, at `turn`
    precision. `files` and `file_shifts_ms` (`merge_transcript_files`) place each turn in
    its own recording file and count the files, a file with no cues among them; without
    them the transcript is one file."""
    layout = layout_transcript(entries, files)
    turns = _turns(
        layout,
        recording_start=recording_start,
        participants=participants,
        files=files,
        file_shifts_ms=file_shifts_ms,
    )
    return layout.text, TurnMap(
        kind="meeting",
        item_type="meeting_transcript",
        item_time=item_time,
        time_precision="turn",
        recording_start=recording_start,
        recording_link=recording_link,
        topic=topic,
        participants=tuple(participants),
        turns=turns,
        low_confidence=(),
        confidence_available=False,
        recording_files=len(file_shifts_ms) or 1,
    )


def is_drive_transcript_markdown(text: str) -> bool:
    """Recognize the observed English export layout without rewriting its text.

    Time headings are coarse source points, not utterance intervals. A match
    interprets content and establishes no producer, identity or access authority.
    """
    paragraphs = text.replace("\r\n", "\n").rstrip("\n").split("\n\n")
    if len(paragraphs) < 8 or any(not p or "\n" in p or "\r" in p for p in paragraphs):
        return False
    title = _DRIVE_TITLE.fullmatch(paragraphs[0])
    if (
        title is None
        or not title.group(1).strip()
        or paragraphs[1] != "# **Attendees**"
        or _STRUCTURE.match(paragraphs[2])
        or _DRIVE_PREFIX.match(paragraphs[2])
        or paragraphs[3] != "# **Transcript**"
        or paragraphs[-1] != _DRIVE_NOTICE
    ):
        return False
    footer = _DRIVE_END.fullmatch(paragraphs[-2])
    if footer is None:
        return False
    previous = ""
    has_turn = False
    for paragraph in paragraphs[4:-2]:
        marker = _DRIVE_MARKER.fullmatch(paragraph)
        if marker is not None:
            stamp = marker.group(1)
            if stamp <= previous or (previous and not has_turn):
                return False
            previous, has_turn = stamp, False
        else:
            speaker = _SPEAKER.fullmatch(paragraph)
            if (
                not previous
                or speaker is None
                or _STRUCTURE.match(paragraph)
                or _DRIVE_PREFIX.match(paragraph)
                or any(char in speaker.group(1) for char in "*`[]")
                or not speaker.group(2).strip()
            ):
                return False
            has_turn = True
    return bool(previous and has_turn and footer.group(1) >= previous)


# A paragraph of a text whose paragraphs are separated by blank lines, as a span.
_PARAGRAPH = re.compile(r"[^\n](?:.|\n(?!\n))*")


def drive_export_turn_map(text: str, *, item_time: datetime | None = None) -> TurnMap | None:
    """The `marker` map of a recognized Meet export (`is_drive_transcript_markdown`): its
    title as the topic, its attendees as participants, a turn per `Speaker: text`
    paragraph at the time marker above it, with no end time. None for any other text,
    and for one with a carriage return, whose spans the detector does not see."""
    if "\r" in text or not is_drive_transcript_markdown(text):
        return None
    paras = [(m.start(), m.end()) for m in _PARAGRAPH.finditer(text)]
    title = _DRIVE_TITLE.fullmatch(text[paras[0][0] : paras[0][1]])
    attendees = text[paras[2][0] : paras[2][1]]
    participants: dict[str, Participant] = {}
    for name in (n.strip() for n in attendees.split(",")):
        if name:
            participants.setdefault(normalize_name(name), Participant(name, "", ""))
    people = tuple(participants.values())
    turns: list[Turn] = []
    marker_ms = 0
    for start, end in paras[4:-2]:
        paragraph = text[start:end]
        if marker := _DRIVE_MARKER.fullmatch(paragraph):
            marker_ms = round(_seconds(marker.group(1)) * 1000)
        elif speaker := _SPEAKER.fullmatch(paragraph):
            label = speaker.group(1).strip()
            turns.append(
                Turn(
                    turn_id=len(turns) + 1,
                    speaker=label,
                    speaker_ref=speaker_ref(label, people),
                    offset_start_ms=marker_ms,
                    offset_end_ms=None,
                    said_at=None,
                    char_start=start,
                    char_end=end,
                    permalink="",
                    asr_confidence=None,
                )
            )
    return TurnMap(
        kind="meeting",
        item_type="meeting_transcript",
        item_time=item_time,
        time_precision="marker",
        recording_start=None,
        recording_link="",
        topic=title.group(1).strip() if title else "",
        participants=people,
        turns=tuple(turns),
        low_confidence=(),
        confidence_available=False,
    )


__all__ = [
    "Entry",
    "HEADING_WORDS",
    "OPTED_OUT_LABEL",
    "SECTION_SECONDS",
    "MergedTranscript",
    "TranscriptLayout",
    "clock",
    "drive_export_turn_map",
    "is_drive_transcript_markdown",
    "layout_transcript",
    "merge_transcript_files",
    "parse_time",
    "parse_vtt",
    "recording_turn_map",
    "speaker_ref",
    "transcript_markdown",
    "transcript_markdown_with_turns",
    "vtt_entries",
]
