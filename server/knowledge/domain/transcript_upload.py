"""Transcript uploads: a `.transcript.json` or `.vtt` file as the text and turn map a Zoom
transcript gets (`transcripts.layout_transcript`), with the confidence its vendor gave
each word or turn (docs/guides/transcript-uploads.md). Pure: no I/O.

The text is laid out as a Zoom recording's is, so an uploaded transcript and the same
file synced from Zoom read and cite alike. Confidence never changes the text: the words
below the deployment's threshold are reported beside it as spans of the text
(`TurnMap.low_confidence`), each with the moment its first word was said.
"""

from __future__ import annotations

import json
import math
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from server.core.document_formats import TRANSCRIPT_JSON_SUFFIX, media_type_of
from server.knowledge.domain import source_fields
from server.knowledge.domain.discussion import Participant, Turn, TurnMap, strip_passcode
from server.knowledge.domain.extract.artifact import Artifact, Block, Coverage
from server.knowledge.domain.transcripts import (
    Entry,
    TranscriptLayout,
    layout_transcript,
    recording_turn_map,
    speaker_ref,
    vtt_entries,
)

# The format and `ingested_format` of an uploaded transcript, as of a synced one.
FORMAT = "transcript"
PARSER = "loom-transcript"
PARSER_VERSION = "1"
MAX_TURNS = 50_000  # not a setting: wire contract of the upload format
MAX_WORDS_PER_TURN = 5_000  # not a setting: wire contract
MAX_PARTICIPANTS = 1_000  # not a setting: wire contract
MAX_SECONDS = (
    172_800  # not a setting: 48 hours; a larger time is a millisecond value sent as seconds
)
MAX_TITLE_CHARS = 1_024  # not a setting: wire contract
MAX_NAME_CHARS = 200  # not a setting: wire contract, a speaker's or a participant's name
MAX_EMAIL_CHARS = 320  # not a setting: wire contract, the longest address mail systems take
_MILLISECONDS = "start and end are seconds; a value in milliseconds is divided by 1,000"
# How far past the word before it a word is looked for in its turn's text: words a text
# does not hold cost words x reach, never words x text.
_WORD_REACH = 1_000  # not a setting: a vendor's words follow their text closely

Span = tuple[int, int, float, int]  # char_start, char_end, score, offset ms


class TranscriptInvalid(ValueError):
    """An upload that breaks the transcript format: `path: what is wrong`, the field
    first (`turns[3].start: a number of seconds is required`)."""


@dataclass(frozen=True, slots=True)
class UploadWord:
    text: str  # whitespace-collapsed
    start: float | None  # seconds from the recording's start
    # 0 to 1; None when the vendor gave none or the word holds no letter or digit.
    confidence: float | None


@dataclass(frozen=True, slots=True)
class UploadTurn:
    index: int  # its place in the form's `turns`, blank turns counted
    speaker: str
    speaker_email: str  # lower-cased; '' when none
    start: float  # seconds from the recording's start
    end: float
    text: str  # whitespace-collapsed
    confidence: float | None
    words: tuple[UploadWord, ...]


@dataclass(frozen=True, slots=True)
class TranscriptUpload:
    title: str
    started_at: datetime | None  # UTC
    recording_link: str  # passcode-free; '' when none
    participants: tuple[Participant, ...]
    turns: tuple[UploadTurn, ...]  # the turns with text, in file order
    blank_turns: int  # turns dropped for blank text


@dataclass(frozen=True, slots=True)
class Converted:
    text: str
    turn_map: TurnMap
    turns: int  # input turns (a .vtt's cues) with text: Coverage.total and Coverage.extracted
    blank: int  # input turns or cues dropped for blank text: one warning, never coverage


def _invalid(path: str, message: str) -> TranscriptInvalid:
    return TranscriptInvalid(f"{path}: {message}")


def _object(value: object, path: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise _invalid(path, "an object is required")
    return value


def _list(value: object, path: str, *, limit: int) -> list[Any]:
    """A list of at most `limit` items; [] for none."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > limit:
        raise _invalid(path, f"a list of at most {limit:,} items is required")
    return value


def _text(value: object, path: str, *, limit: int | None = None, required: bool = False) -> str:
    """A string with every run of whitespace one space, the ends trimmed; '' for none
    when not `required`."""
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise _invalid(path, "a string is required")
    if limit is not None and len(value) > limit:
        raise _invalid(path, f"at most {limit:,} characters")
    return " ".join(value.split())


def _number(value: object) -> float | None:
    """`value` as a finite number; None for anything else (a bool, or an integer past a
    float's range, included)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _seconds(value: object, path: str) -> float:
    seconds = _number(value)
    if seconds is None or seconds < 0:
        raise _invalid(path, "a number of seconds from 0 is required")
    if seconds > MAX_SECONDS:
        raise _invalid(path, _MILLISECONDS)
    return seconds


def _confidence(value: object, path: str) -> float | None:
    if value is None:
        return None
    score = _number(value)
    if score is None or not 0 <= score <= 1:
        raise _invalid(path, "a confidence from 0 to 1, or null, is required")
    return score


def _word(value: object, path: str) -> UploadWord:
    w = _object(value, path)
    text = _text(w.get("text"), f"{path}.text", required=True)
    start = None if w.get("start") is None else _seconds(w["start"], f"{path}.start")
    if w.get("end") is not None:
        _seconds(w["end"], f"{path}.end")
    score = _confidence(w.get("confidence"), f"{path}.confidence")
    # Punctuation a vendor scores as a word is no word a listener can check.
    return UploadWord(text, start, score if any(c.isalnum() for c in text) else None)


def _turn(value: object, index: int) -> UploadTurn:
    path = f"turns[{index}]"
    t = _object(value, path)
    start = _seconds(t.get("start"), f"{path}.start")
    end = _seconds(t.get("end"), f"{path}.end")
    if end < start:
        raise _invalid(f"{path}.end", "the end is before the start")
    words = _list(t.get("words"), f"{path}.words", limit=MAX_WORDS_PER_TURN)
    return UploadTurn(
        index=index,
        speaker=_text(t.get("speaker"), f"{path}.speaker", limit=MAX_NAME_CHARS),
        speaker_email=_text(
            t.get("speaker_email"), f"{path}.speaker_email", limit=MAX_EMAIL_CHARS
        ).lower(),
        start=start,
        end=end,
        text=_text(t.get("text"), f"{path}.text", required=True),
        confidence=_confidence(t.get("confidence"), f"{path}.confidence"),
        words=tuple(_word(w, f"{path}.words[{j}]") for j, w in enumerate(words)),
    )


def participant_of(value: object, path: str) -> Participant:
    """A participant `{name, email}` of the upload form; TranscriptInvalid names `path`."""
    p = _object(value, path)
    name = _text(p.get("name"), f"{path}.name", limit=MAX_NAME_CHARS, required=True)
    if not name:
        raise _invalid(f"{path}.name", f"a name of 1 to {MAX_NAME_CHARS} characters is required")
    email = _text(p.get("email"), f"{path}.email", limit=MAX_EMAIL_CHARS).lower()
    return Participant(name, email, "")


def started_at_of(value: object) -> datetime | None:
    """The upload form's `started_at` in UTC, or None for none."""
    if value is None:
        return None
    stored = source_fields.stored_date(value) if isinstance(value, str) else None
    if stored is None:
        raise _invalid(
            "started_at",
            "an RFC 3339 time with an offset, such as 2026-11-03T14:00:00Z, from 1970 up to "
            "2100, is required",
        )
    return datetime.fromisoformat(stored)


def recording_link_of(value: object) -> str:
    """The upload form's `recording_link`, passcode-free; '' for none."""
    link = _text(value, "recording_link", limit=source_fields.MAX_LINK_CHARS)
    if link and source_fields.display_link(link) is None:
        raise _invalid("recording_link", "an https link with a host and no user name is required")
    return strip_passcode(link)


def parse_transcript_json(data: bytes) -> TranscriptUpload:
    """A `.transcript.json` file (docs/guides/transcript-uploads.md): UTF-8 JSON, a byte
    order mark allowed, read by `transcript_of`. TranscriptInvalid names the first field
    that breaks the format."""
    try:
        doc = json.loads(data.decode("utf-8-sig"))
    except UnicodeDecodeError as e:
        raise _invalid("file", "UTF-8 text is required") from e
    except json.JSONDecodeError as e:
        raise _invalid("file", f"not JSON ({e.msg}, line {e.lineno} column {e.colno})") from e
    except ValueError as e:  # an integer of more digits than Python converts
        limit = sys.get_int_max_str_digits()
        raise _invalid("file", f"a number of more than {limit:,} digits is not read") from e
    except RecursionError as e:
        raise _invalid("file", "a JSON object nested this deep is not read") from e
    if not isinstance(doc, dict):
        raise _invalid("file", "a JSON object is required")
    return transcript_of(doc)


def dumps(upload: TranscriptUpload) -> bytes:
    """`upload` in the `.transcript.json` form, which `parse_transcript_json` reads back as
    the same turns, people, start and link: how the server stores a transcriber's
    transcript."""
    started = upload.started_at
    if started is not None and started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    doc = {
        "title": upload.title,
        "started_at": None if started is None else started.isoformat(),
        "recording_link": upload.recording_link,
        "participants": [{"name": p.name, "email": p.email} for p in upload.participants],
        "turns": [
            {
                "speaker": t.speaker,
                "speaker_email": t.speaker_email,
                "start": t.start,
                "end": t.end,
                "text": t.text,
                "confidence": t.confidence,
                "words": [
                    {"text": w.text, "start": w.start, "confidence": w.confidence} for w in t.words
                ],
            }
            for t in upload.turns
        ],
    }
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode()


def transcript_of(doc: Mapping[str, Any]) -> TranscriptUpload:
    """A decoded transcript in the upload form (an uploaded file's, or a transcriber's
    artifact's `transcript`), keys it does not name ignored. TranscriptInvalid names the
    first field that breaks the format."""
    raw = _list(doc.get("turns"), "turns", limit=MAX_TURNS)
    if not raw:
        raise _invalid("turns", f"a list of 1 to {MAX_TURNS:,} turns is required")
    turns = [_turn(t, i) for i, t in enumerate(raw)]
    people = _list(doc.get("participants"), "participants", limit=MAX_PARTICIPANTS)
    spoken = tuple(t for t in turns if t.text)
    return TranscriptUpload(
        title=_text(doc.get("title"), "title", limit=MAX_TITLE_CHARS),
        started_at=started_at_of(doc.get("started_at")),
        recording_link=recording_link_of(doc.get("recording_link")),
        participants=tuple(participant_of(p, f"participants[{i}]") for i, p in enumerate(people)),
        turns=spoken,
        blank_turns=len(turns) - len(spoken),
    )


def _people(upload: TranscriptUpload) -> tuple[Participant, ...]:
    """The file's participants, then a participant for each speaker email they do not
    list: an address the file names is one of the map's speaker keys."""
    people = list(upload.participants)
    known = {p.email for p in people if p.email}
    for t in upload.turns:
        if t.speaker_email and t.speaker_email not in known:
            known.add(t.speaker_email)
            people.append(Participant(t.speaker, t.speaker_email, ""))
    return tuple(people)


def _speaker_ref(turn: UploadTurn, people: Sequence[Participant]) -> int:
    """The participant a turn's speaker is: by its email (`_people` lists every one), else
    by its name when one participant alone has it."""
    if turn.speaker_email:
        return next(i for i, p in enumerate(people) if p.email == turn.speaker_email)
    return speaker_ref(turn.speaker, people)


def _confidence_of(run: Sequence[UploadTurn]) -> float | None:
    """A turn's confidence: the mean of its scored words, else the mean of its entries'
    own scores weighted by their text's length; None when nothing in it is scored."""
    scores = [w.confidence for t in run for w in t.words if w.confidence is not None]
    if scores:
        return sum(scores) / len(scores)
    weighted = [(t.confidence, len(t.text)) for t in run if t.confidence is not None]
    chars = sum(n for _, n in weighted)
    return sum(score * n for score, n in weighted) / chars if chars else None


def _placed(text: str, words: Sequence[UploadWord]) -> Iterator[tuple[UploadWord, int, int]]:
    """Each of `words` found in `text` after the word before it, with its span there: as
    written, else ignoring case. `re.IGNORECASE` maps one char to one, so the span stays on
    `text`, which a case-folded copy would not (`len("ß".casefold()) == 2`). A word found
    neither way within `_WORD_REACH` chars (`STRASSE` for `Straße`) is skipped, never
    guessed, and the next one is looked for from the same place."""
    cursor = 0
    for w in words:
        if not w.text:
            continue
        stop = cursor + _WORD_REACH + len(w.text)
        at = text.find(w.text, cursor, stop)
        if at >= 0:
            start, end = at, at + len(w.text)
        elif m := re.compile(re.escape(w.text), re.IGNORECASE).search(text, cursor, stop):
            start, end = m.span()
        else:
            continue
        cursor = end
        yield w, start, end


def _merged(spans: Sequence[Span], text: str) -> tuple[Span, ...]:
    """`spans`, sorted, with those separated only by whitespace joined: the lowest score
    and the first one's offset."""
    out: list[Span] = []
    for start, end, score, at in spans:
        if out and not text[out[-1][1] : start].strip():
            first, last, low, said = out[-1]
            out[-1] = (first, max(last, end), min(low, score), said)
        else:
            out.append((start, end, score, at))
    return tuple(out)


def low_confidence(
    layout: TranscriptLayout, upload: TranscriptUpload, *, threshold: float
) -> tuple[Span, ...]:
    """(char_start, char_end, score, offset ms) of what was heard below `threshold`, in
    the text's order: each scored word placed in its turn's text (`_placed`), at its own
    start or its turn's; a turn with no scored word whose own score is below it, over its
    whole text at its start. Spans with only whitespace between them are one."""
    found: list[Span] = []
    for i, t in enumerate(upload.turns):
        base, end = layout.entry_spans[i]
        at = round(t.start * 1000)
        if any(w.confidence is not None for w in t.words):
            found += [
                (base + a, base + b, w.confidence, at if w.start is None else round(w.start * 1000))
                for w, a, b in _placed(t.text, t.words)
                if w.confidence is not None and w.confidence < threshold
            ]
        elif t.confidence is not None and t.confidence < threshold:
            found.append((base, end, t.confidence, at))
    return _merged(sorted(found), layout.text)


def upload_turn_map(
    upload: TranscriptUpload, *, threshold: float, diarized: bool = False
) -> Converted:
    """An uploaded transcript's text, laid out as a Zoom recording's, and its turn map at
    `turn` precision from one recording file: said at `started_at` plus each offset when
    the file gives a start, each turn's confidence, and its low-confidence spans below
    `threshold`. `diarized`: the labels are a transcriber's (`Speaker 1`), which name no
    one, so no turn is tied to a participant, even one of that name."""
    layout = layout_transcript([Entry(t.start, t.end, t.speaker, t.text) for t in upload.turns])
    people = _people(upload)
    started = upload.started_at
    turns = tuple(
        Turn(
            turn_id=n,
            speaker=speaker,
            speaker_ref=-1 if diarized else _speaker_ref(upload.turns[members[0]], people),
            offset_start_ms=start_ms,
            offset_end_ms=end_ms,
            said_at=started + timedelta(milliseconds=start_ms) if started is not None else None,
            char_start=char_start,
            char_end=char_end,
            permalink="",
            asr_confidence=_confidence_of([upload.turns[i] for i in members]),
            recording_file=1,
        )
        for n, (char_start, char_end, speaker, start_ms, end_ms, members) in enumerate(
            layout.runs, 1
        )
    )
    scored = any(
        t.confidence is not None or any(w.confidence is not None for w in t.words)
        for t in upload.turns
    )
    turn_map = TurnMap(
        kind="meeting",
        item_type="meeting_transcript",
        item_time=started,
        time_precision="turn",
        recording_start=started,
        recording_link=upload.recording_link,
        topic="",
        participants=people,
        turns=turns,
        low_confidence=low_confidence(layout, upload, threshold=threshold),
        confidence_available=scored,
        recording_files=1,
    )
    return Converted(layout.text, turn_map, turns=len(upload.turns), blank=upload.blank_turns)


def vtt_turn_map(data: bytes) -> Converted:
    """A WebVTT file's text and turn map, as a Zoom recording's transcript gets them
    (`recording_turn_map`, AC-T7): no recording start, no confidence."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise _invalid("file", "UTF-8 text is required") from e
    entries, blank = vtt_entries(text)
    content, turn_map = recording_turn_map(entries, recording_start=None, item_time=None)
    return Converted(content, turn_map, turns=len(entries), blank=blank)


def _is_vtt(name: str, media_type: str) -> bool:
    """WebVTT by its name or media type, as `document_formats.format_of` reads them: a
    `.transcript.json` name is the JSON form whatever its media type."""
    folded = name.casefold()
    if folded.endswith(TRANSCRIPT_JSON_SUFFIX):
        return False
    return folded.endswith(".vtt") or media_type_of(media_type) == "text/vtt"


def convert(data: bytes, *, name: str, media_type: str, threshold: float) -> tuple[Converted, str]:
    """An uploaded transcript's text and turn map, and the title the file gives ('' for
    none): WebVTT for a `.vtt` name or a `text/vtt` media type, the JSON form otherwise.
    TranscriptInvalid names what breaks the format."""
    if _is_vtt(name, media_type):
        return vtt_turn_map(data), ""
    upload = parse_transcript_json(data)
    return upload_turn_map(upload, threshold=threshold), upload.title


def artifact(c: Converted) -> Artifact:
    """The extraction record of a converted transcript: a heading block per section and
    a paragraph block per speaker turn, which render back to its text; every turn with
    text covered, and one warning for the blank ones dropped."""
    blocks: list[Block] = []
    heading: Block | None = None
    for n, part in enumerate(c.text.split("\n\n") if c.text else ()):
        if part.startswith("# "):
            heading = Block(f"b{n}", "heading", part[2:], depth=1)
            blocks.append(heading)
        elif heading is None:
            blocks.append(Block(f"b{n}", "paragraph", part))
        else:
            path = (heading.text,)
            blocks.append(Block(f"b{n}", "paragraph", part, section_path=path, parent=heading.id))
    blank = f"{c.blank:,} blank {'turn' if c.blank == 1 else 'turns'} dropped"
    return Artifact(
        format=FORMAT,
        parser=PARSER,
        parser_version=PARSER_VERSION,
        blocks=tuple(blocks),
        coverage=Coverage(unit="turns", total=c.turns, extracted=c.turns),
        warnings=(blank,) if c.blank else (),
    )


__all__ = [
    "FORMAT",
    "MAX_PARTICIPANTS",
    "MAX_SECONDS",
    "MAX_TURNS",
    "MAX_WORDS_PER_TURN",
    "Converted",
    "TranscriptInvalid",
    "TranscriptUpload",
    "UploadTurn",
    "UploadWord",
    "artifact",
    "convert",
    "low_confidence",
    "parse_transcript_json",
    "participant_of",
    "recording_link_of",
    "started_at_of",
    "transcript_of",
    "upload_turn_map",
    "vtt_turn_map",
]
