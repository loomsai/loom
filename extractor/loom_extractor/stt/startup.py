"""The transcriber's start: `sweep` clears the working directories a stopped process
left, and `check_capabilities` runs a job on the bundled two-speaker clip and stops
the start when a declared capability is not delivered. On the openai_compatible
backend the clip goes through the endpoint, which decides whether word times are
declared."""

from __future__ import annotations

import asyncio
import json
import shutil
import statistics
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from loom_extractor.service import Config, Refused
from loom_extractor.stt import pipeline, scoring, transcript
from loom_extractor.stt.options import JobOptions
from loom_extractor.stt.profiles import Declared, FormatCaps

FIXTURES = Path(__file__).resolve().parent / "fixtures"
CLIP = FIXTURES / "two_speakers_60s.opus"
REFERENCE = FIXTURES / "two_speakers_60s.json"
CLIP_SECONDS = 60.0
SECONDS_TOLERANCE = 0.5
MAX_WORD_ERRORS = 0.35
MIN_SPEAKER_S = 5.0  # each label's turns, for `speakers`
TIME_TOLERANCE_S = 0.5  # word starts against their turn and the reference, for `word_times`


def sweep(work_dir: Path) -> None:
    """Remove every `job-*` entry a stopped process left in `work_dir`; SystemExit
    when the directory is missing or not writable, or holds a `job-*` symlink."""
    if not work_dir.is_dir() or work_dir.is_symlink():
        raise SystemExit(f"LOOM_EXTRACTOR_STT_WORK_DIR ({work_dir}) is not a directory")
    probe = work_dir / ".write-check"
    try:
        probe.touch()
        probe.unlink()
    except OSError as e:
        raise SystemExit(f"LOOM_EXTRACTOR_STT_WORK_DIR ({work_dir}) is not writable") from e
    for entry in sorted(work_dir.glob("job-*")):
        if entry.is_symlink():
            raise SystemExit(f"LOOM_EXTRACTOR_STT_WORK_DIR holds a symbolic link, {entry.name}")
        if entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def _failed(what: str) -> SystemExit:
    return SystemExit(f"the transcriber's startup check failed: {what}")


def _timed_words(turns: Sequence[dict[str, Any]]) -> list[tuple[str, float | None]]:
    return [
        (key, w.get("start"))
        for t in turns
        for w in t.get("words", [])
        if (key := transcript.normalize(w["text"]))
    ]


def _check_speakers(turns: Sequence[dict[str, Any]]) -> None:
    spoken: dict[str, float] = {}
    for t in turns:
        spoken[t["speaker"]] = spoken.get(t["speaker"], 0.0) + t["end"] - t["start"]
    labels = sum(1 for label, s in spoken.items() if label and s >= MIN_SPEAKER_S)
    if labels < 2:
        raise _failed(
            f"speakers is declared but the bundled clip gave {labels} speaker label"
            + ("" if labels == 1 else "s")
        )


def _check_word_times(turns: Sequence[dict[str, Any]], reference: Sequence[dict[str, Any]]) -> None:
    for t in turns:
        starts = [w["start"] for w in t["words"]]
        if any(s is None for s in starts):
            raise _failed("word_times is declared but a word of the bundled clip has no time")
        bounded = all(
            t["start"] - TIME_TOLERANCE_S <= s <= t["end"] + TIME_TOLERANCE_S for s in starts
        )
        if starts != sorted(starts) or not bounded:
            raise _failed("word_times is declared but word times run out of order")
    hyp, ref = _timed_words(turns), _timed_words(reference)
    pairs = scoring.matched([k for k, _ in ref], [k for k, _ in hyp])
    errors = [
        abs(h - r)
        for i, j in pairs
        if (h := hyp[j][1]) is not None and (r := ref[i][1]) is not None
    ]
    if not errors or statistics.median(errors) > TIME_TOLERANCE_S:
        raise _failed("word_times is declared but word times are off the reference")


def _check_confidence(turns: Sequence[dict[str, Any]]) -> None:
    scores = [
        w["confidence"] for t in turns for w in t["words"] if any(c.isalnum() for c in w["text"])
    ]
    if any(s is None or not 0 <= s <= 1 for s in scores) or len(set(scores)) < 2:
        raise _failed("word_confidence is declared but the words are not each scored")


async def _transcribe(
    config: Config, fmt: str, opts: JobOptions, caps: FormatCaps
) -> pipeline.Transcribed:
    assert config.stt is not None
    job = pipeline.Job.create(config.stt.work_dir)
    try:
        shutil.copyfile(CLIP, job.media)
        return await pipeline.run_job(config, job, fmt, opts, caps)
    finally:
        job.remove()


def _origin(url: str) -> str:
    """The endpoint's scheme and host, never its path, which may carry a key."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def check_capabilities(config: Config, declared: Declared) -> Declared:
    """With any format declared: the bundled clip transcribed as the first declared
    format (`audio` when it is), diarized when `speakers` is declared, under the same
    limits as a call; SystemExit naming the first capability it did not deliver. What
    is declared comes back, without `word_times` when a remote endpoint's answer timed
    no word of a region."""
    if not declared.formats:
        return declared
    stt = config.stt
    assert stt is not None
    fmt, caps = next(iter(declared.formats.items()))
    opts = JobOptions("auto", caps.speakers, stt.max_media_seconds, 1.0)
    try:
        done = asyncio.run(_transcribe(config, fmt, opts, caps))
    except Refused as e:
        raise SystemExit(f"the bundled clip was refused: {e.code}") from e
    except pipeline.RemoteUnavailable as e:
        raise _failed(f"{e}, at {_origin(stt.remote_url)}") from None
    except Exception as e:  # any failure of the clip must stop the start, which names it
        raise SystemExit(f"the bundled clip was refused: {type(e).__name__}") from e
    turns = json.loads(done.artifact)["transcript"]["turns"]
    untimed = any(w["start"] is None for t in turns for w in t["words"])
    if stt.backend == "openai_compatible" and caps.word_times and untimed:
        declared = Declared({f: replace(c, word_times=False) for f, c in declared.formats.items()})
        caps = declared.formats[fmt]
    reference = json.loads(REFERENCE.read_text())["turns"]
    if caps.speakers:
        _check_speakers(turns)
    if caps.word_times:
        _check_word_times(turns, reference)
    if caps.word_confidence:
        _check_confidence(turns)
    hyp = scoring.words(" ".join(t["text"] for t in turns))
    ref = scoring.words(" ".join(t["text"] for t in reference))
    if scoring.word_errors(ref, hyp) > MAX_WORD_ERRORS:
        raise _failed("the bundled clip's words are too far from its reference")
    if abs(done.seconds - CLIP_SECONDS) > SECONDS_TOLERANCE:
        raise _failed(f"the bundled clip decoded to {done.seconds:.1f} s, not {CLIP_SECONDS:.0f} s")
    return declared
